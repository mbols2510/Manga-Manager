"""Auto-added aliases: official manga (pending, blocked) and "no official version yet" manga (still processed)."""
from __future__ import annotations

import logging

import re

from .comicinfo import stripped_title
from .preferred import detect_rank

log = logging.getLogger(__name__)


def load_dashboard_aliases(cfg, history) -> None:
    """Copy the aliases kept in the database into the config object the pipeline reads."""
    cfg.dashboard_aliases = history.aliases()
    cfg.dashboard_ranks = history.alias_ranks()
    watch = getattr(history, "watch_titles", None)
    cfg.dashboard_watch = set(watch()) if watch else set()
    hidden = getattr(history, "hidden_titles", None)
    cfg.dashboard_hidden = set(hidden()) if hidden else set()


def _names(values) -> set[str]:
    return {str(v).strip().casefold() for v in values if str(v).strip()}


_RANK_SUFFIX = re.compile(r"[\s\-–—:]*\b(?:official|uncensored)(?:\s+uncensored)?\s*$", re.I)


def base_key(title: str) -> str:
    """Loose key without tags and a trailing "- Uncensored" / "Official": "X - Uncensored" and "X (Official)" -> "x"."""
    return stripped_title(_RANK_SUFFIX.sub("", title.strip()))


def covered_keys(cfg, mangas) -> set[str]:
    """Titles that already have an official / uncensored version: the Kavita series an alias points to, and the
    base name of every official / uncensored title (an alias with a source type, or a Suwayomi manga named so)."""
    out = {base_key(v) for v in cfg.all_aliases().values() if v.strip()}
    for title in cfg.all_aliases():
        if detect_rank(title) or cfg.dashboard_ranks.get(title.casefold(), 0):
            out.add(base_key(title))
    out.update(base_key(m.title) for m in mangas if detect_rank(m.title))
    return out - {""}


def sync_aliases(cfg, history, mangas) -> list[str]:
    """Add every manga of the official category (pending) and of the no-official categories (watch) to the aliases.

    Nothing existing is changed, so a manga is never added twice: an alias set by hand (or in config.yml) wins, and
    a manga that is in the official category as well is only added there, and a manga whose official / uncensored version
    already exists (an alias points to its Kavita series, or a '- Uncensored' title with the same name) is not listed. A "no official yet" entry that nobody
    edited goes away again when its manga leaves those categories or gets an (Official) / (Uncensored) title.
    Returns the titles added.
    """
    official = (cfg.official_library or "").strip().casefold()
    watch_cats = _names(cfg.no_official_categories)
    if not official and not watch_cats:
        return []
    load_dashboard_aliases(cfg, history)
    added, seen, wanted = [], set(), set()
    mangas = list(mangas)
    covered = covered_keys(cfg, mangas)
    for manga in mangas:
        title, key = manga.title.strip(), manga.title.strip().casefold()
        if not title or key in seen:
            continue
        seen.add(key)
        cats = _names(manga.categories)
        if official and official in cats:
            if key in cfg.dashboard_watch:           # was a "no official yet" entry: now it is official, so it waits
                if not cfg.dry_run and history.promote_watch(manga.title):
                    added.append(manga.title)
                    log.info("%r moved from the no-official list to the official one (pending Kavita source)", manga.title)
                continue
            if cfg.has_alias(manga.title):
                continue
            kind = "official"
        elif watch_cats & cats and detect_rank(manga.title) == 0 and base_key(manga.title) not in covered \
                and key not in cfg.dashboard_hidden:
            wanted.add(key)
            if cfg.has_alias(manga.title):
                continue
            kind = "watch"
        else:
            continue
        if cfg.dry_run:
            log.info("[dry-run] would add %r to the aliases (%s)", manga.title, kind)
        elif history.add_auto_alias(manga.title, rank=1 if kind == "official" else 0, watch=kind == "watch"):
            added.append(manga.title)
            if kind == "official":
                log.info("Auto-added %r from %s to the aliases: set its Kavita source on the Aliases page "
                         "(nothing is moved until then)", manga.title, cfg.official_library)
            else:
                log.info("Auto-added %r to the aliases as 'no official version yet' (it is still processed)", manga.title)
    prune = getattr(history, "delete_watch", None)
    if prune and not cfg.dry_run and seen:       # an empty Suwayomi answer must never wipe the list
        stale = sorted(cfg.dashboard_watch - wanted)
        if stale and prune(stale):
            log.info("Removed %d manga from the no-official list (left the category or became official)", len(stale))
    load_dashboard_aliases(cfg, history)
    return added
