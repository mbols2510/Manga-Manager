"""Manga Manager's own Suwayomi library scan: check every manga's source for new chapters and queue the downloads.

Suwayomi's `updateLibrary` cannot leave one source out, so each manga is fetched on its own. Filing what was
downloaded stays the normal pipeline's job.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from datetime import datetime, timezone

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
RETRY_AFTER = 900    # seconds the schedule waits after a run of its own that failed
# unqueued: {chapter id: source id} still to queue. baseline: {manga id: chapter ids before a fetch that failed}, as
# Suwayomi may have stored new chapters before the error. last_full: when the last scan of everything finished.
_EMPTY = {"disabled": {}, "strikes": {}, "errors": {}, "last": {}, "last_full": None, "unqueued": {}, "baseline": {}}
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


def due(last: datetime, now: datetime, hours: int) -> bool:
    """Scans are due on clock times (container TZ), not `hours` after the last one ended, so they never drift."""
    def slot(t: datetime) -> int:
        return int((t.astimezone().replace(tzinfo=None) - datetime(1970, 1, 1)).total_seconds() // (hours * 3600))
    return slot(now) > slot(last)


class ScanEngine:
    def __init__(self, deps: Deps):
        self.d = deps
        self.kv = KV(deps.sessionmaker, "suwayomi")
        self.progress: dict | None = None      # {done, total, current} while a scan runs
        self._stop = False
        self._requested: dict = {}
        self._enabling = asyncio.Lock()
        self._failed_at: float | None = None   # monotonic time the last scheduled run failed
        self.busy = lambda: False              # set to the runner's "is the job running"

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
            items = [i for i in (await self.d.suwayomi.queue())["items"]
                     if i["manga_id"] in ids and i["state"] != "FINISHED"]
            # kept first: a dequeue that times out may still have happened
            await self.keep([i["chapter_id"] for i in items], source_id)
            await self.d.suwayomi.dequeue([i["chapter_id"] for i in items])

    async def keep(self, chapter_ids: list[int], source_id: str) -> None:
        """Remember chapters for a later scan: it would not see them as new."""
        await self._change(lambda state: state["unqueued"].update({str(i): source_id for i in chapter_ids}))

    async def forget(self, chapter_ids: list[int]) -> None:
        """Drop kept chapters: queued after all, or removed by hand."""
        gone = {str(i) for i in chapter_ids}
        await self._change(lambda state: state.update(
            unqueued={i: v for i, v in state["unqueued"].items() if i not in gone}))

    async def enable(self, on: bool) -> None:
        """Take over Suwayomi's update timer and auto-download, or give them back."""
        async with self._enabling:
            await self._enable(on)

    async def _enable(self, on: bool) -> None:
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
    def request(self, source_id: str | None = None, manga_id: int | None = None) -> bool:
        """Narrow the next manual run of the job ("Scan now" for one source or one manga). False while a scan runs."""
        if self.progress is not None or self.busy():
            return False
        self._requested = {"source_id": source_id, "manga_id": manga_id}
        return True

    async def job(self) -> dict:
        scope, self._requested = self._requested, {}
        scheduled = TRIGGER.get() != "manual"
        try:
            return await self.run(**({} if scheduled else scope))
        except Exception:
            if scheduled:
                self._failed_at = time.monotonic()
            raise

    async def gate(self) -> str | None:
        if not await self.d.settings.get("suwayomi.scan_enabled"):
            return "Suwayomi scanning is off"
        if not self.d.suwayomi.configured:
            return "Suwayomi is not configured"
        hours = min(max(await self.d.settings.get("suwayomi.scan_interval_hours"), 1), 168)
        last = (await self.state())["last_full"]
        if last and not due(datetime.fromisoformat(last), datetime.now(timezone.utc), hours):
            return "not due yet"
        if self._failed_at is not None and time.monotonic() - self._failed_at < RETRY_AFTER:
            return "waiting after a failed scan"
        try:    # a due scan is retried every tick: do not record a failed run each time
            await self.d.suwayomi.ping()
            await self.d.kavita.ping()
        except Exception as exc:  # noqa: BLE001
            return f"offline: {exc}"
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
        library = await suwa.scan_library()
        state = await self.state()
        await self._retry_unqueued(state, library)

        groups: dict[str, list[dict]] = {}
        for m in library:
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
            key = str(manga["id"])
            try:
                found = await suwa.fetch_chapters(manga["id"])
            except Exception as exc:  # noqa: BLE001
                before = sorted(manga["chapter_ids"])
                await self._change(lambda state: state["baseline"].setdefault(key, before))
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
            baseline = (await self.state())["baseline"].get(key)
            known = manga["chapter_ids"] if baseline is None else set(baseline)
            new = sorted((c for c in found if c["id"] not in known), key=lambda c: c["number"])
            count["new"] += len(new)
            if new:
                try:
                    count["queued"] += await self._queue(sid, manga, new, flags, cfg, book, kavita)
                except Exception:
                    await self.keep([c["id"] for c in new], sid)
                    raise
            if baseline is not None:
                await self._change(lambda state: state["baseline"].pop(key, None))

        async def source(sid: str, mangas: list[dict]) -> None:
            async with limit:
                for manga in mangas:
                    try:    # nothing may escape: the job's lock would be released while other sources still work
                        if self._stop or down or sid in (await self.state())["disabled"]:
                            return
                        names[sid] = manga["source"] or sid
                        self.progress["current"] = manga["title"]
                        await one(sid, manga)
                    except Exception:  # noqa: BLE001
                        log.exception("Scan: %s (%s) failed", manga["title"], manga["source"])
                        count["failed"] += 1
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
            if source_id is None and manga_id is None:
                state["last_full"] = state["last"]["at"]

        await self._change(finish)
        for sid in paused:
            await self._notify(names[sid], errors[sid])
        message = (f"{count['scanned']} manga checked, {count['new']} new chapter(s), {count['queued']} queued, "
                   f"{count['failed']} failed" + (", stopped" if self._stop else ""))
        return {"message": message, **count, "stopped": self._stop}

    async def _queue(self, sid, manga, new, flags, cfg, book, kavita) -> int:
        """Queue the new chapters that Kavita lacks. Returns how many."""
        mine = [c["id"] for c in manga["categories"]] or [0]
        in_download = {flags.get(c, {}).get("in_download") for c in mine}
        if "EXCLUDE" in in_download:
            return 0
        if any(f["in_download"] == "INCLUDE" for f in flags.values()) and "INCLUDE" not in in_download:
            return 0
        new = [c for c in new if not c.get("downloaded")]     # enqueueing one only makes the call time out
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
        if not ids:
            return 0
        if sid in (await self.state())["disabled"]:
            await self.keep(ids, sid)
            return 0
        try:
            await self.d.suwayomi.enqueue_downloads(ids)
        except Exception as exc:  # noqa: BLE001 - kept: the next scan would not see them as new
            log.warning("Scan: %s: could not queue %d chapter(s), trying again next scan: %s", title, len(ids), exc)
            await self.keep(ids, sid)
            return 0
        return len(ids)

    async def _retry_unqueued(self, state: dict, library: list[dict]) -> None:
        """Queue what earlier scans kept. Chapters Suwayomi no longer has or has downloaded are forgotten,
        failures are kept."""
        exists = {str(i) for m in library for i in m["chapter_ids"] - m["downloaded_ids"]}
        done = {i for i in state["unqueued"] if i not in exists}
        batches: dict[str, list[str]] = {}
        for i, sid in state["unqueued"].items():
            if i in exists and sid not in state["disabled"]:
                batches.setdefault(sid, []).append(i)
        for ids in batches.values():
            try:
                await self.d.suwayomi.enqueue_downloads([int(i) for i in ids])
                done.update(ids)
            except Exception as exc:  # noqa: BLE001
                log.warning("Scan: could not queue %d chapter(s) from an earlier scan: %s", len(ids), exc)
        if done:
            await self.forget(list(done))

    async def _notify(self, source: str, error: str) -> None:
        message = {"title": "Source paused",
                   "message": f"{source} failed {MAX_STRIKES} scans in a row and is no longer scanned. "
                              f"Last error: {error}", "tags": ["warning"]}
        topic = await self.d.settings.get("notify.ntfy_topic")
        await self.d.outbox.enqueue_raw(channel="ntfy", target=topic, message=message)
        await self.d.outbox.enqueue_raw(channel="discord", target="discord", message=message)
        if self.d.on_outbox:
            self.d.on_outbox()
