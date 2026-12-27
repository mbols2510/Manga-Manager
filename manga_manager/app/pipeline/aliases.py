"""Aliases (Suwayomi title -> Kavita series name) and the auto-added official / "no official yet" entries."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..models import Alias, AliasHidden
from ..categories import glob_matches
from .comicinfo import stripped_title
from .preferred import detect_rank

log = logging.getLogger(__name__)


def title_key(title: str) -> str:
    """Lookup key of a Suwayomi title. Saved aliases have their spaces collapsed, Suwayomi's titles may not."""
    return " ".join(title.split()).casefold()


@dataclass
class AliasBook:
    """Snapshot of the alias table for one run."""
    forward: dict[str, tuple[str, str]] = field(default_factory=dict)   # title_key -> (title, kavita name)
    ranks: dict[str, int] = field(default_factory=dict)                 # title_key -> source type
    watch: set[str] = field(default_factory=set)
    hidden: set[str] = field(default_factory=set)
    src_enabled: bool = True
    src_auto_detect: bool = True

    def kavita_name_for(self, title: str) -> str | None:
        hit = self.forward.get(title_key(title))
        return hit[1] if hit else None

    def suwayomi_title_for(self, kavita_name: str) -> str | None:
        wanted = kavita_name.casefold()
        return next((t for t, v in self.forward.values() if v and v.casefold() == wanted), None)

    def has_alias(self, title: str) -> bool:
        return title_key(title) in self.forward

    def alias_pending(self, title: str) -> bool:
        """Auto-added official alias whose Kavita source is still empty: nothing is moved for it."""
        hit = self.forward.get(title_key(title))
        return hit is not None and not hit[1].strip() and title_key(title) not in self.watch

    def source_rank(self, title: str) -> int:
        if not self.src_enabled:
            return 0
        explicit = self.ranks.get(title_key(title), 0)
        if explicit:
            return explicit
        return detect_rank(title) if self.src_auto_detect else 0

    def display_title(self, title: str, kavita_name: str | None = None) -> str:
        return kavita_name or self.kavita_name_for(title) or title


async def load_alias_book(sm: async_sessionmaker, cfg) -> AliasBook:
    async with sm() as s:
        rows = list((await s.execute(select(Alias))).scalars())
        hidden = {r.title_key for r in (await s.execute(select(AliasHidden))).scalars()}
    book = AliasBook(src_enabled=cfg.src_enabled, src_auto_detect=cfg.src_auto_detect, hidden=hidden)
    for r in sorted(rows, key=lambda r: bool(r.kavita_name.strip())):     # of two spellings the filled one wins
        key = title_key(r.suwayomi_title)
        book.forward[key] = (r.suwayomi_title, r.kavita_name)
        if r.rank:
            book.ranks[key] = r.rank
        if r.watch and not r.kavita_name:
            book.watch.add(key)
        elif r.kavita_name.strip():
            book.watch.discard(key)
    return book


async def add_auto_alias(sm, title: str, rank: int = 0, watch: bool = False) -> bool:
    async with sm() as s, s.begin():
        res = await s.execute(insert(Alias).values(suwayomi_title=title, kavita_name="", rank=rank, watch=watch,
                                                   updated_by="auto").on_conflict_do_nothing().returning(Alias.id))
        return res.first() is not None


async def promote_watch(sm, title: str) -> bool:
    async with sm() as s, s.begin():
        res = await s.execute(update(Alias).where(func.lower(Alias.suwayomi_title) == title.casefold(),
                                                  Alias.watch.is_(True), Alias.kavita_name == "")
                              .values(watch=False, rank=1))
        return res.rowcount > 0


async def delete_watch(sm, keys: list[str]) -> int:
    if not keys:
        return 0
    async with sm() as s, s.begin():
        res = await s.execute(delete(Alias).where(Alias.watch.is_(True), Alias.kavita_name == "",
                                                  func.lower(Alias.suwayomi_title).in_(keys)))
        return res.rowcount


_RANK_SUFFIX = re.compile(r"[\s\-–—:]*\b(?:official|uncensored)(?:\s+uncensored)?\s*$", re.I)


def base_key(title: str) -> str:
    """Loose key without tags and a trailing "- Uncensored" / "Official"."""
    return stripped_title(_RANK_SUFFIX.sub("", title.strip()))


def _names(values) -> set[str]:
    return {str(v).strip().casefold() for v in values if str(v).strip()}


def covered_keys(book: AliasBook, mangas) -> set[str]:
    out = {base_key(v) for _, v in book.forward.values() if v.strip()}
    for title, _ in book.forward.values():
        if detect_rank(title) or book.ranks.get(title_key(title), 0):
            out.add(base_key(title))
    out.update(base_key(m.title) for m in mangas if detect_rank(m.title))
    return out - {""}


async def sync_aliases(sm, cfg, mangas, dry_run: bool = False) -> list[str]:
    """Add every manga of the official category (pending) and of the no-official categories (watch) to the
    aliases. Nothing existing is changed; untouched "no official yet" entries go away when the manga leaves
    those categories or gets an (Official)/(Uncensored) title. Returns the titles added."""
    official = (cfg.official_library or "").strip()
    watch_cats = [c for c in cfg.no_official_categories if str(c).strip()]
    if not official and not watch_cats:
        return []
    book = await load_alias_book(sm, cfg)
    added, seen, wanted = [], set(), set()
    mangas = list(mangas)
    covered = covered_keys(book, mangas)
    for manga in mangas:
        title, key = manga.title.strip(), title_key(manga.title)
        if not title or key in seen:
            continue
        seen.add(key)
        cats = [c for c in manga.categories if c and c.strip()]
        if official and any(glob_matches(official, c) for c in cats):
            if key in book.watch:
                if not dry_run and await promote_watch(sm, manga.title):
                    added.append(manga.title)
                continue
            if book.has_alias(manga.title):
                continue
            kind = "official"
        elif any(glob_matches(w, c) for w in watch_cats for c in cats) and detect_rank(manga.title) == 0 and base_key(manga.title) not in covered \
                and key not in book.hidden:
            wanted.add(key)
            if book.has_alias(manga.title):
                continue
            kind = "watch"
        else:
            continue
        if dry_run:
            log.info("[dry-run] would add %r to the aliases (%s)", manga.title, kind)
        elif await add_auto_alias(sm, manga.title, rank=1 if kind == "official" else 0, watch=kind == "watch"):
            added.append(manga.title)
            log.info("Auto-added %r to the aliases (%s)", manga.title, kind)
    if not dry_run and seen:   # an empty Suwayomi answer must never wipe the list
        stale = sorted(book.forward[k][0].casefold() for k in book.watch - wanted)   # as stored
        if stale and await delete_watch(sm, stale):
            log.info("Removed %d manga from the no-official list", len(stale))
    return added
