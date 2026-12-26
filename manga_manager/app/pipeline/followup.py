"""Deferred follow-up: everything that waits on Kavita's scans, so the pipeline run (and its lock) is done as soon
as the files are moved and the scans are queued.

* link newly created series to their update rows (poll Kavita until they show up)
* restore read progress from the persisted `carries`
* upload covers; alias sync + cover housekeeping every `housekeeping_minutes`

It runs as its own job on a short interval and is a pure DB check when nothing is pending (no API call).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import progress
from .aliases import load_alias_book, sync_aliases
from .covers import CoverStore
from .engine import Pipeline
from .matching import KavitaIndex, KSeries, SuwaManga, SuwayomiIndex
from ..tools.covers import load_links, pick

log = logging.getLogger(__name__)
MAX_CARRY_ATTEMPTS = 30


class FollowUp:
    def __init__(self, pipeline: Pipeline):
        self.p = pipeline
        self.d = pipeline.d
        self.store = pipeline.store
        self.progress: dict | None = None

    async def run(self, *, force_housekeeping: bool = False) -> dict:
        try:
            return await self._run(force_housekeeping=force_housekeeping)
        finally:
            self.progress = None

    async def _run(self, *, force_housekeeping: bool) -> dict:
        p, d = self.p, self.d
        cfg = await p._config()
        carries = await self.store.pending_carries()
        unlinked = await self.store.unlinked_new_series()
        every = cfg.housekeeping_minutes * 60
        housekeeping = force_housekeeping or p.last_housekeeping is None or \
            (every > 0 and time.monotonic() - p.last_housekeeping >= every)
        covers = cfg.covers_enabled and (p.covers_due or housekeeping)
        if not (carries or unlinked or covers or housekeeping):
            return {"idle": True, "message": "idle"}
        out = {"linked": 0, "carried": 0, "covers": 0, "errors": []}
        if carries or unlinked:   # routine housekeeping alone is not worth a progress bar
            self.progress = {"stage": "Follow-up", "done": 0, "total": len(carries), "current": ""}

        if carries or unlinked or p.covers_due:
            await progress.wait_for_scans(d.kavita, d.sleep, cfg.scan_poll_interval, cfg.scan_wait_timeout)
        if unlinked:
            out["linked"] = await self._link_new_series(cfg, unlinked)
        for done, c in enumerate(carries):
            self.progress = {"stage": "Follow-up", "done": done, "total": len(carries), "current": c.series_name or ""}
            try:
                n, left = await progress.restore(d.kavita, c.kavita_series_id, c.kavita_library_id,
                                                 list(c.chapters_read), d.sleep)
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not carry read progress for %s: %s", c.series_name, exc)
                n, left = 0, list(c.chapters_read)
            out["carried"] += n
            attempts = c.attempts + 1
            status = "done" if not left else "failed" if attempts >= MAX_CARRY_ATTEMPTS else "pending"
            await self.store.update_carry(c.id, entries=left, status=status, attempts=attempts)
            if status == "failed":
                log.warning("Gave up carrying read progress over for %s (%d chapter(s))", c.series_name, len(left))
        if covers or housekeeping:
            suwa = SuwayomiIndex([SuwaManga.from_dict(x) for x in await d.suwayomi.library()])
            if housekeeping:
                try:
                    await sync_aliases(d.sessionmaker, cfg, suwa.mangas)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Could not sync the official aliases: %s", exc)
            if covers:
                d.kavita.cache.invalidate("kavita:series")
                index = KavitaIndex([KSeries.from_dto(x) for x in await d.kavita.all_series()])
                book = await load_alias_book(d.sessionmaker, cfg)
                out["covers"] = await self.fix_covers(cfg, book, index, suwa, out["errors"])
            p.covers_due = False
        if housekeeping:
            p.last_housekeeping = time.monotonic()
        out["message"] = (f"{out['linked']} series linked, {out['carried']} read progress carried, "
                          f"{out['covers']} cover(s) set, {len(out['errors'])} error(s)")
        return out

    async def _link_new_series(self, cfg, unlinked) -> int:
        d = self.d
        poll = 15
        attempts = max(1, -(-cfg.new_series_timeout // poll))
        pending = list(unlinked)
        linked = 0
        for n in range(attempts):
            d.kavita.cache.invalidate("kavita:series")
            index = KavitaIndex([KSeries.from_dto(x) for x in await d.kavita.all_series()])
            for u in list(pending):
                lib = cfg.library_by_id(u.library_id)
                if lib is None:
                    pending.remove(u)
                    continue
                found = index.find(lib.kavita_library_id, u.title, folder_name=Path(u.destination or "").name)
                if found:
                    await self.store.set_kavita_series(u.id, found.id)
                    pending.remove(u)
                    linked += 1
            if not pending:
                break
            await d.sleep(poll)
        for u in pending:
            log.info("%s did not show up in Kavita within %ss; trying again later", u.title, cfg.new_series_timeout)
        return linked

    async def fix_covers(self, cfg, book, index: KavitaIndex, suwa: SuwayomiIndex, errors: list[str]) -> int:
        """Give every unlocked series in the mapped libraries its Suwayomi cover."""
        store = CoverStore(cfg.thumbnails, self.d.suwayomi)
        configured = {l.kavita_library_id for l in cfg.libraries if l.type == "manga"}
        count = unmatched = 0
        links = await load_links(self.d.sessionmaker)
        for series in index.series:
            if series.library_id not in configured:
                continue
            library = cfg.library_by_kavita_id(series.library_id)
            needs_upload = not series.cover_locked
            needs_file = cfg.covers_write_file and library is not None and bool(series.folder_name)
            if not needs_upload and not needs_file:
                continue
            link = links.get(series.id)
            if link and link.get("unhooked"):
                continue
            m = pick(series, link, book, suwa.mangas, cfg.official_library)
            if m is None:
                unmatched += 1
                continue
            cover = await store.get(m.id)
            if cover is None:
                log.warning("No thumbnail available for %s (Suwayomi id %s)", series.name, m.id)
                continue
            if needs_file:
                await store.write_cover_file(m.id, library.path / series.folder_name, cfg.covers_file_name)
            if not needs_upload:
                continue
            mtime = cover.mtime
            if not cfg.covers_lock and await self.store.cover_uploaded(series.id, m.id, mtime):
                continue    # unlocked covers: only re-upload when the thumbnail changed
            try:
                method = await self.d.kavita.upload_series_cover(series.id, cover.read(), lock=cfg.covers_lock,
                                                                 mime=cover.mime)
                log.info("Cover set for %s (Kavita %s, via %s upload)", series.name, series.id, method)
                await self.store.record_cover_upload(series.id, m.id, mtime)
                count += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not set cover for %s: %s", series.name, exc)
                errors.append(f"cover {series.name}: {exc}")
        if unmatched:
            log.info("%d unlocked Kavita series have no Suwayomi counterpart (left untouched)", unmatched)
        return count
