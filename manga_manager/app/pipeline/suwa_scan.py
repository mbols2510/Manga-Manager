"""Manga Manager's own Suwayomi library scan: check every manga's source for new chapters and queue the downloads.

Suwayomi's `updateLibrary` cannot leave one source out, so each manga is fetched on its own. Filing what was
downloaded stays the normal pipeline's job.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from ..models import Run
from ..runner import TRIGGER
from ..tools.kv import KV
from .aliases import load_alias_book
from .comicinfo import chapter_key, chapter_label_fast
from .config import load_config
from .engine import Deps
from .matching import KavitaIndex, KSeries

log = logging.getLogger(__name__)
JOB = "suwayomi-scan"
MAX_STRIKES = 3      # failed scans in a row before a source is paused
_EMPTY = {"disabled": {}, "strikes": {}, "errors": {}, "last": {}, "unqueued": {}}
_UNSAFE = re.compile(r'["*/:<>?\\|\x00-\x1f\x7f]')


def _folder_name(title: str) -> str:
    """The download folder Suwayomi makes for a title."""
    return _UNSAFE.sub("_", title.strip(". "))


def _number_key(number: float) -> str:
    return chapter_key(str(round(number, 3)))     # Suwayomi keeps single floats: 2.1 arrives as 2.0999999


def _numbers_in(extensions, folder) -> set[str]:
    """Blocking."""
    if not folder.is_dir():
        return set()
    return {chapter_key(chapter_label_fast(f)) for f in folder.iterdir()
            if f.suffix.lower() in extensions and f.is_file()}


def _skip(manga: dict, flags: dict[int, dict], server: dict) -> bool:
    """Suwayomi's own rules for leaving a manga out of a library update."""
    mine = [c["id"] for c in manga["categories"]] or [0]       # 0 is the Default category
    in_update = {flags.get(c, {}).get("in_update") for c in mine}
    if "EXCLUDE" in in_update:
        return True
    if any(f["in_update"] == "INCLUDE" for f in flags.values()) and "INCLUDE" not in in_update:
        return True
    has_chapters = manga["chapter_count"] > 0
    return bool((server.get("excludeNotStarted") and has_chapters and not manga["started"])
                or (server.get("excludeCompleted") and manga["status"] == "COMPLETED")
                or (server.get("excludeUnreadChapters") and manga["unread"] > 0)
                or (manga["update_strategy"] == "ONLY_FETCH_ONCE" and has_chapters))


class ScanEngine:
    def __init__(self, deps: Deps):
        self.d = deps
        self.kv = KV(deps.sessionmaker, "suwayomi")
        self.progress: dict | None = None      # {done, total, current} while a scan runs
        self._stop = False
        self._requested: dict = {}

    # ------------------------------------------------------------------ state
    async def state(self) -> dict:
        return {**copy.deepcopy(_EMPTY), **await self.kv.get("state", {})}

    async def _change(self, fn) -> None:
        def apply(stored):
            state = {**copy.deepcopy(_EMPTY), **(stored or {})}
            fn(state)
            return state
        await self.kv.update("state", apply, {})

    async def set_source(self, source_id: str, on: bool) -> None:
        def fn(state):
            if on:
                for key in ("disabled", "strikes", "errors"):
                    state[key].pop(source_id, None)
            else:
                state["disabled"][source_id] = "you"
        await self._change(fn)
        if not on:
            ids = {m["id"] for m in await self.d.suwayomi.library() if m["source_id"] == source_id}
            items = (await self.d.suwayomi.queue())["items"]
            await self.d.suwayomi.dequeue([i["chapter_id"] for i in items if i["manga_id"] in ids])

    async def enable(self, on: bool) -> None:
        """Take over Suwayomi's update timer and auto-download, or give them back."""
        suwa = self.d.suwayomi
        saved = await self.kv.get("saved")
        if on:
            if saved is None:      # never replace the owner's values with our own zeroes
                current = await suwa.server_settings()
                await self.kv.set("saved", {k: current[k] for k in ("globalUpdateInterval", "autoDownloadNewChapters")})
            await suwa.set_server_settings(globalUpdateInterval=0.0, autoDownloadNewChapters=False)
        elif saved is not None:
            await suwa.set_server_settings(**saved)
            await self.kv.delete("saved")
        await self.d.settings.set_many({"suwayomi.scan_enabled": on})

    # ------------------------------------------------------------------ job
    def request(self, source_id: str | None = None, manga_id: int | None = None) -> None:
        """Narrow the next manual run of the job ("Scan now" for one source or one manga)."""
        self._requested = {"source_id": source_id, "manga_id": manga_id}

    async def job(self) -> dict:
        scope = self._requested if TRIGGER.get() == "manual" else {}
        if scope:
            self._requested = {}
        return await self.run(**scope)

    async def gate(self) -> str | None:
        if not await self.d.settings.get("suwayomi.scan_enabled"):
            return "Suwayomi scanning is off"
        if not self.d.suwayomi.configured:
            return "Suwayomi is not configured"
        hours = min(max(await self.d.settings.get("suwayomi.scan_interval_hours"), 1), 168)
        async with self.d.sessionmaker() as s:
            newest = (await s.execute(select(func.max(Run.started_at)).where(Run.job == JOB))).scalar_one()
        if newest and datetime.now(timezone.utc) - newest < timedelta(hours=hours):
            return "not due yet"
        return None

    def stop(self) -> None:
        self._stop = True

    # ------------------------------------------------------------------ scan
    async def run(self, source_id: str | None = None, manga_id: int | None = None) -> dict:
        self._stop = False
        self.progress = {"done": 0, "total": 0, "current": ""}
        try:
            return await self._run(source_id, manga_id)
        except Exception as exc:
            error = str(exc)
            await self._change(lambda state: state.update(
                last={"at": datetime.now(timezone.utc).isoformat(), "error": error}))
            raise
        finally:
            self.progress = None

    async def _run(self, source_id: str | None, manga_id: int | None) -> dict:
        suwa = self.d.suwayomi
        await suwa.ping()
        # Everything that can fail is read first: a fetched chapter is not "new" a second time.
        server = await suwa.server_settings()
        flags = {f["id"]: f for f in await suwa.category_flags()}
        cfg = await load_config(self.d.settings, self.d.sessionmaker, self.d.data_dir)
        book = await load_alias_book(self.d.sessionmaker, cfg)
        kavita = KavitaIndex([KSeries.from_dto(d) for d in await self.d.kavita.all_series()])
        state = await self.state()
        await self._retry_unqueued(state)

        groups: dict[str, list[dict]] = {}
        for m in await suwa.scan_library():
            if m["source_id"] in state["disabled"]:
                continue
            if manga_id is not None:
                if m["id"] != manga_id:
                    continue
            elif (source_id is not None and m["source_id"] != source_id) or _skip(m, flags, server):
                continue
            groups.setdefault(m["source_id"], []).append(m)

        count = {"scanned": 0, "failed": 0, "new": 0, "queued": 0}
        ok: dict[str, int] = {}
        errors: dict[str, str] = {}
        names: dict[str, str] = {}
        down: list[Exception] = []
        self.progress["total"] = sum(map(len, groups.values()))
        limit = asyncio.Semaphore(max(1, server.get("maxSourcesInParallel") or 1))

        async def one(sid: str, manga: dict) -> None:
            self.progress["current"] = manga["title"]
            try:
                found = await suwa.fetch_chapters(manga["id"])
            except Exception as exc:  # noqa: BLE001 - one manga must not end the scan
                try:
                    await suwa.ping()
                except Exception as gone:  # noqa: BLE001 - not the source's fault
                    down.append(gone)
                    return
                log.warning("Scan: %s (%s): %s", manga["title"], manga["source"], exc)
                count["failed"] += 1
                errors[sid] = f"{manga['title']}: {exc}"[:300]
                return
            count["scanned"] += 1
            ok[sid] = ok.get(sid, 0) + 1
            new = sorted((c for c in found if c["id"] not in manga["chapter_ids"]), key=lambda c: c["number"])
            count["new"] += len(new)
            if new:
                count["queued"] += await self._queue(sid, manga, new, flags, cfg, book, kavita)

        async def source(sid: str, mangas: list[dict]) -> None:
            async with limit:
                for manga in mangas:
                    if self._stop or down or sid in (await self.state())["disabled"]:
                        return
                    names[sid] = manga["source"] or sid
                    await one(sid, manga)
                    self.progress["done"] += 1

        await asyncio.gather(*(source(sid, mangas) for sid, mangas in groups.items()))
        if down:
            raise down[0]

        paused: list[str] = []

        def finish(state):
            for sid in names:
                if sid in state["disabled"]:
                    continue
                if sid in errors:
                    state["errors"][sid] = errors[sid]
                elif manga_id is None:
                    state["errors"].pop(sid, None)
                if ok.get(sid):
                    state["strikes"].pop(sid, None)
                elif sid in errors and manga_id is None and not self._stop:
                    state["strikes"][sid] = state["strikes"].get(sid, 0) + 1
                    if state["strikes"][sid] >= MAX_STRIKES:
                        state["disabled"][sid] = "auto"
                        paused.append(sid)
            state["last"] = {"at": datetime.now(timezone.utc).isoformat(), **count, "stopped": self._stop,
                             "source_id": source_id, "manga_id": manga_id}

        await self._change(finish)
        for sid in paused:
            await self._notify(names[sid], errors[sid])
        message = (f"{count['scanned']} manga checked, {count['new']} new chapter(s), {count['queued']} queued, "
                   f"{count['failed']} failed" + (", stopped" if self._stop else ""))
        return {"message": message, **count, "stopped": self._stop}

    async def _queue(self, sid, manga, new, flags, cfg, book, kavita) -> int:
        """Queue the new chapters that Kavita lacks. Returns how many."""
        if any(flags.get(c["id"], {}).get("in_download") == "EXCLUDE"
               for c in manga["categories"] or [{"id": 0}]):
            return 0
        title = manga["title"]
        library = cfg.library_for_category([c["name"] for c in manga["categories"]])
        if library is not None and book.source_rank(title) == 0:
            alias = book.kavita_name_for(title)
            existing = kavita.find(library.kavita_library_id, alias) if alias else None
            existing = existing or kavita.find(library.kavita_library_id, title, folder_name=_folder_name(title))
            folder = existing.folder_name if existing and existing.folder_name else _folder_name(title)
            try:
                have = await asyncio.to_thread(_numbers_in, cfg.extensions, library.path / folder)
            except OSError as exc:      # rather download twice than miss a chapter
                log.warning("Scan: cannot read %s: %s", library.path / folder, exc)
                have = set()
            new = [c for c in new if c["number"] < 0 or _number_key(c["number"]) not in have]
        ids = [c["id"] for c in new]
        if not ids or sid in (await self.state())["disabled"]:
            return 0
        try:
            await self.d.suwayomi.enqueue_downloads(ids)
        except Exception as exc:  # noqa: BLE001 - kept: the next scan would not see them as new
            log.warning("Scan: %s: could not queue %d chapter(s), trying again next scan: %s", title, len(ids), exc)
            await self._change(lambda state: state["unqueued"].update({str(i): sid for i in ids}))
            return 0
        return len(ids)

    async def _retry_unqueued(self, state: dict) -> None:
        waiting = {i: sid for i, sid in state["unqueued"].items() if sid not in state["disabled"]}
        if not waiting:
            return
        try:
            await self.d.suwayomi.enqueue_downloads([int(i) for i in waiting])
        except Exception as exc:  # noqa: BLE001 - e.g. a chapter that is gone: one try, or it would block for ever
            log.warning("Scan: could not queue %d chapter(s) from an earlier scan: %s", len(waiting), exc)
        await self._change(lambda s: s.update(unqueued={i: v for i, v in s["unqueued"].items() if i not in waiting}))

    async def _notify(self, source: str, error: str) -> None:
        message = {"title": "Source paused",
                   "message": f"{source} failed {MAX_STRIKES} scans in a row and is no longer scanned. "
                              f"Last error: {error}", "tags": ["warning"]}
        topic = await self.d.settings.get("notify.ntfy_topic")
        await self.d.outbox.enqueue_raw(channel="ntfy", target=topic, message=message)
        await self.d.outbox.enqueue_raw(channel="discord", target="discord", message=message)
        if self.d.on_outbox:
            self.d.on_outbox()
