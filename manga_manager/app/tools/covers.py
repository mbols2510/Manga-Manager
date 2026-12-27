"""Covers: which Suwayomi manga gives each Kavita series its cover, and the monthly refresh.

A series' link is automatic (title matching, a normal entry before an official one), a chosen manga, or unhooked.
Links affect covers only, never aliases or where chapters go. The monthly refresh is on for series whose cover
manga-manager has set before; for the others the user switches it on. State: `tool_state`, namespace "covers".
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from ..categories import glob_matches
from ..pipeline.aliases import AliasBook, load_alias_book
from ..pipeline.config import load_config
from ..pipeline.covers import CoverStore
from ..pipeline.matching import KSeries, SuwaManga, SuwayomiIndex, normalize_title
from ..pipeline.store import PipelineStore
from .kv import KV

log = logging.getLogger(__name__)

EVERY = timedelta(days=30)
NAMESPACE = "covers"


def automatic(series: KSeries, book: AliasBook, mangas: list[SuwaManga], official_category: str) -> SuwaManga | None:
    """Every alias pointing at the series plus the title matches; a normal entry wins over an official one."""
    aliased = [title for title, name in book.forward.values() if name and name.casefold() == series.name.casefold()]
    names = [*aliased, series.name, series.localized_name, series.original_name, series.folder_name]
    index = SuwayomiIndex(mangas)
    found: list[SuwaManga] = []
    for title in filter(None, names):
        key = normalize_title(title)
        found += [m for m in mangas if key and normalize_title(m.title) == key and m not in found]
    if not found:
        hit = index.find(*names)
        return hit

    def official(m: SuwaManga) -> bool:
        return bool(book.source_rank(m.title)) or (
            bool(official_category) and any(glob_matches(official_category, c) for c in m.categories))

    return next((m for m in found if not official(m)), found[0])


def pick(series: KSeries, link: dict | None, book: AliasBook, mangas: list[SuwaManga],
         official_category: str) -> SuwaManga | None:
    link = link or {}
    if link.get("unhooked"):
        return None
    if link.get("manga_id") is not None:
        return next((m for m in mangas if m.id == link["manga_id"]), None)
    return automatic(series, book, mangas, official_category)


def file_source(link: dict | None, manga_id: int) -> int | None:
    link = link or {}
    if link.get("unhooked"):
        return None
    return link["manga_id"] if link.get("manga_id") is not None else manga_id


def find_mangas(mangas: list[SuwaManga], text: str, limit: int = 15) -> list[SuwaManga]:
    """Manga whose title or source holds every word of `text` (casefold); empty text finds nothing."""
    words = text.casefold().split()
    if not words:
        return []
    hits = [m for m in mangas if all(w in f"{m.title} {m.source}".casefold() for w in words)]
    return hits[:limit]


async def load_links(sessionmaker) -> dict[int, dict]:
    return {int(k): v for k, v in (await KV(sessionmaker, NAMESPACE).get("links", {}) or {}).items()}


class Covers:
    def __init__(self, *, sessionmaker, suwayomi, kavita, settings, data_dir):
        self.sm, self.suwayomi, self.kavita, self.settings = sessionmaker, suwayomi, kavita, settings
        self.data_dir = data_dir
        self.store = PipelineStore(sessionmaker)
        self.kv = KV(sessionmaker, NAMESPACE)
        self.lock = asyncio.Lock()
        self.running = False

    async def _load(self):
        cfg = await load_config(self.settings, self.sm, self.data_dir)
        libraries = {l.kavita_library_id for l in cfg.libraries if l.type == "manga"}
        self.kavita.cache.invalidate("kavita:series")
        series = [KSeries.from_dto(x) for x in await self.kavita.all_series()]
        mangas = [SuwaManga.from_dict(x) for x in await self.suwayomi.library()]
        book = await load_alias_book(self.sm, cfg)
        return cfg, [s for s in series if s.library_id in libraries], mangas, book

    async def _rows(self, cfg, series, mangas, book) -> list[dict]:
        links, set_before = await load_links(self.sm), await self.store.cover_series_ids()
        rows = []
        for s in sorted(series, key=lambda s: s.name.casefold()):
            link = links.get(s.id) or {}
            manga = pick(s, link, book, mangas, cfg.official_library)
            how = ("unhooked" if link.get("unhooked") else "auto" if link.get("manga_id") is None
                   else "chosen" if manga else "missing")
            monthly = link.get("monthly")
            rows.append({"id": s.id, "series": s, "name": s.name, "manga": manga, "how": how,
                         "monthly": s.id in set_before if monthly is None else bool(monthly)})
        return rows

    async def rows(self) -> list[dict]:
        return await self._rows(*await self._load())

    async def mangas(self) -> list[SuwaManga]:
        return [SuwaManga.from_dict(x) for x in await self.suwayomi.library()]

    async def save(self, series_id: int, **changes) -> None:
        """manga_id (None = automatic), unhooked, monthly."""
        def apply(links):
            links = dict(links or {})
            link = {**links.get(str(series_id), {}), **changes}
            if changes.get("manga_id") is not None:
                link["unhooked"] = False
            links[str(series_id)] = link
            return links
        await self.kv.update("links", apply, {})

    async def _pin(self, series_id: int, row: dict, only: int | None) -> bool:
        """Just before an upload: False when the user changed the link during the run. Writes the monthly flag if
        unset, because the upload record must not switch a series on."""
        link = (await load_links(self.sm)).get(series_id) or {}
        chosen = row["manga"].id if row["how"] == "chosen" else None
        if link.get("unhooked") or link.get("manga_id") != chosen or (only is None and link.get("monthly") is False):
            return False
        if link.get("monthly") is None:
            await self.save(series_id, monthly=row["monthly"])
        return True

    async def file_source(self, series_id: int | None, manga_id: int) -> int | None:
        """The manga whose image goes into the series folder when chapters are moved; None writes nothing."""
        return file_source((await load_links(self.sm)).get(series_id), manga_id)

    async def result(self) -> dict:
        return await self.kv.get("result") or {"checked": None, "set": 0, "failed": [], "error": None}

    async def run(self, only: int | None = None, force: bool = False) -> dict:
        """Upload the linked cover of every switched-on series (or of `only`), when it changed or `force`."""
        async with self.lock:
            self.running = True
            try:
                result = await self._run(only, force)
            except Exception as exc:  # noqa: BLE001 - shown on the page
                log.exception("cover refresh failed")
                result = {"set": 0, "failed": [], "error": str(exc)}
            finally:
                self.running = False
            result["checked"] = datetime.now(timezone.utc).isoformat()
            if only is None:
                await self.kv.set("result", result)
                if not result["error"]:           # a failed run is tried again, not in a month
                    await self.kv.set("succeeded", result["checked"])
        return result

    async def _run(self, only: int | None, force: bool) -> dict:
        cfg, series, mangas, book = await self._load()
        if not cfg.covers_enabled:
            return {"set": 0, "failed": [], "error": "Updating covers is switched off under Settings > Covers"}
        store = CoverStore(cfg.thumbnails, self.suwayomi)
        done, failed = 0, []
        for row in await self._rows(cfg, series, mangas, book):
            sid, manga = row["id"], row["manga"]
            if (only is not None and sid != only) or (only is None and not row["monthly"]) or row["how"] == "unhooked":
                continue
            try:
                if manga is None:
                    raise LookupError("no Suwayomi manga is linked" if row["how"] == "auto"
                                      else "the chosen manga is no longer in the Suwayomi library")
                cover = await store.get(manga.id)
                if cover is None:
                    raise LookupError("Suwayomi has no cover for it")
                if not force and await self.store.cover_uploaded(sid, manga.id, cover.mtime):
                    continue
                if not await self._pin(sid, row, only):
                    continue
                await self.kavita.upload_series_cover(sid, cover.read(), lock=cfg.covers_lock, mime=cover.mime)
                await self.store.record_cover_upload(sid, manga.id, cover.mtime)
                self.kavita.cache.invalidate(f"tools:cover:{sid}")
                done += 1
            except Exception as exc:  # noqa: BLE001 - one series must not stop the run
                log.warning("Could not set cover for %s: %s", row["name"], exc)
                failed.append({"id": sid, "name": row["name"], "why": str(exc)})
        return {"set": done, "failed": failed, "error": None}

    async def due(self, now: datetime | None = None) -> bool:
        cfg = await self.settings.all()
        if not (cfg["covers.enabled"] and cfg["covers.monthly"]):
            return False
        now = now or datetime.now(timezone.utc)
        last = await self.kv.get("succeeded") or await self.kv.get("since")
        if not last:
            await self.kv.set("since", now.isoformat())
            return False
        return now - datetime.fromisoformat(last) >= EVERY
