"""Doubles tab: Kavita chapters that have more than one file. Keep one, trash the rest (restorable), settle them in
bulk with safety checks, and send a weekly digest through the notification outbox.

Ported from the 3.x tools/double_chapters.py. State: `tool_state` namespace "dc" (the last scan result and digest
bookkeeping); trashed files are rows of the shared `trash` table (the same trash the pipeline uses), so undo and
the retention job see one trash. Everything is async; file work runs in threads.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from ..clients.kavita import KavitaError
from ..models import Library, TrashItem
from ..pipeline import preferred
from ..pipeline.comicinfo import chapter_key, chapter_label_fast
from ..pipeline.moves import atomic_move, to_trash
from ..pipeline.scans import wait_until_free
from .kv import KV, audit
from .settings import int_ids

log = logging.getLogger(__name__)

ADD_MANY_THRESHOLD = 10          # series count that bumps the digest to "warning" priority
WEB_SCAN_WAIT = 30               # seconds a web request waits for Kavita to finish another scan
MAX_DIGEST_BYTES = 3800          # ntfy rejects messages over 4096 bytes
SCAN_CONCURRENCY = 6
EXTENSIONS = (".cbz", ".cbr", ".zip", ".rar", ".7z", ".epub", ".pdf")

# Matches "official" but NOT "unofficial".
_OFFICIAL_RE = re.compile(r"(?<!un)official", re.IGNORECASE)


class Busy(ValueError):
    """Another operation is running, or the reviewed plan has changed."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- paths
@dataclass
class LibMap:
    """One mapped Kavita library: where this container sees it (libraries table) and where Kavita does."""
    kavita_library_id: int
    name: str
    root: str
    kavita_folders: list[str] = field(default_factory=list)


def _under(path: str, root: str) -> bool:
    root = os.path.normpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class PathMapper:
    def __init__(self, libs: list[LibMap]):
        self.libs = {l.kavita_library_id: l for l in libs}

    def to_local(self, path: str, library_id: int | None) -> str:
        """Kavita's path of a file as this container sees it (unchanged when it is already local or unknown)."""
        if not isinstance(path, str) or not path:
            raise ValueError("File path is missing")
        path = os.path.normpath(path)
        lib = self.libs.get(library_id)
        if lib is None or _under(path, lib.root):
            return path
        for folder in lib.kavita_folders:
            if _under(path, folder):
                return os.path.normpath(os.path.join(lib.root, os.path.relpath(path, os.path.normpath(folder))))
        return path

    def root_for(self, library_id: int | None) -> str | None:
        lib = self.libs.get(library_id)
        return lib.root if lib else None

    def is_safe(self, local: str, library_id: int | None) -> bool:
        """True only for a path inside the library folder the file belongs to (symlinks resolved)."""
        root = self.root_for(library_id)
        if not root:
            return False
        root, target = os.path.realpath(root), os.path.realpath(local)
        try:
            return os.path.commonpath([root, target]) == root
        except ValueError:
            return False


# --------------------------------------------------------------------------- chapters
def _get(d: dict, *keys: str, default=None):
    """Case/spelling tolerant dict lookup (Kavita has shuffled field names between versions)."""
    for k in keys:
        if k in d:
            return d[k]
        for real in d:
            if real.lower() == k.lower():
                return d[real]
    return default


def normalize_chapters(chapters: list[dict]) -> list[dict]:
    """Kavita's chapter DTOs as the small dicts the tab stores."""
    out = []
    for chap in chapters:
        files = _get(chap, "files", default=[]) or []
        out.append({
            "id": _get(chap, "id"), "number": _get(chap, "number", default="") or "",
            "range": _get(chap, "range", default="") or "",
            "title": _get(chap, "title", "titleName", default="") or "",
            "isSpecial": bool(_get(chap, "isSpecial", default=False)),
            "sortOrder": _get(chap, "sortOrder", default=0), "volumeId": _get(chap, "volumeId"),
            "files": [{"id": _get(f, "id"), "filePath": _get(f, "filePath"), "bytes": _get(f, "bytes", default=0),
                       "pages": _get(f, "pages", default=0), "format": _get(f, "format")} for f in files]})
    return out


def enrich_chapter(chapter: dict, mapper: PathMapper, library_id: int | None) -> dict:
    """Add on-disk info to each file and flag the newest / largest / official one. Blocking."""
    for f in chapter["files"]:
        local = mapper.to_local(f["filePath"], library_id)
        f["localPath"] = local
        try:
            f["modifiedAt"] = datetime.fromtimestamp(os.stat(local).st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            f["modifiedAt"] = None
        f["isOfficial"] = bool(_OFFICIAL_RE.search(os.path.basename(f["filePath"])))
    files = chapter["files"]
    if files:
        newest = max((f for f in files if f["modifiedAt"]), key=lambda f: f["modifiedAt"], default=None)
        largest = max(files, key=lambda f: f["bytes"] or 0)
        for f in files:
            f["isNewest"] = newest is not None and f["id"] == newest["id"]
            f["isLargest"] = f["id"] == largest["id"]
        files.sort(key=lambda f: f["modifiedAt"] or "", reverse=True)
        files.sort(key=lambda f: f["isOfficial"], reverse=True)
    return chapter


def drop_missing_files(chapters: list[dict], mapper: PathMapper, library_id: int | None) -> int:
    """Remove from each chapter the files that are gone from the disk (Kavita has not rescanned since the user deleted
    the extra copy). Only a path inside the mapped library folder counts as gone; one that cannot be judged (library
    not mapped, path outside the folder) is left alone, so the bulk safety checks still report it. Returns how many
    files were dropped. Blocking."""
    dropped = 0
    for c in chapters:
        kept = []
        for f in c["files"]:
            try:
                local = mapper.to_local(f["filePath"], library_id)
                gone = mapper.is_safe(local, library_id) and not os.path.isfile(local)
            except (ValueError, TypeError, OSError):
                gone = False
            if gone:
                dropped += 1
            else:
                kept.append(f)
        c["files"] = kept
    return dropped


def find_doubles(chapters: list[dict], mapper: PathMapper, library_id: int | None,
                 require_different_size: bool = False, stats: dict | None = None) -> list[dict]:
    """Chapters with more than one file ON DISK (optionally only when the sizes differ), enriched. Blocking.
    `stats["missing"]` is set to the number of files Kavita lists that no longer exist on the disk."""
    normal = normalize_chapters(chapters)
    missing = drop_missing_files(normal, mapper, library_id)
    if stats is not None:
        stats["missing"] = missing
    dups = [c for c in normal if len(c["files"]) > 1]
    if require_different_size:
        dups = [c for c in dups if len({f["bytes"] for f in c["files"]}) > 1]
    return [enrich_chapter(c, mapper, library_id) for c in dups]


class Refusal(ValueError):
    """A chapter that is not processed automatically, with the exact reason.

    `code` is stable (tests, UI, logs); `overridable` says whether an admin may process it anyway by choosing the
    file to keep by hand (page-share rules only: never an empty file, a path outside the library folder, a missing
    or shared file); `threshold` is the setting value that caused it (src.min_page_pct), when one did."""

    def __init__(self, code: str, message: str, *, overridable: bool = False, threshold: int | None = None,
                 detail: str = ""):
        super().__init__(message)
        self.code, self.overridable, self.threshold, self.detail = code, overridable, threshold, detail

    def as_dict(self) -> dict:
        return {"code": self.code, "reason": str(self), "overridable": self.overridable,
                "threshold": self.threshold, "detail": self.detail}


def _pct(a: int, b: int) -> int:
    return int(a * 100 / b) if b else 100


def choose_keep(files: list[dict], keep_file_id=None, min_page_pct: int = 60, force: bool = False) -> tuple[dict, str]:
    """Which file of a double to keep: official (newest official), else the newest that is not "unofficial", else the
    newest; `keep_file_id` overrides.

    Raises Refusal when keeping that file could lose the better copy: an empty file (never overridable), or a file
    with less than `min_page_pct` percent of the bytes or pages of another copy (the Settings > Preferred sources >
    "Minimum page share"; 0 turns this check off; an official file is exempt). An explicit choice skips the share checks but never keeps an
    empty file; `force` (an admin's "Process anyway") skips them too. `files` must be enriched (isOfficial, isNewest)."""
    keep = next((f for f in files if f.get("isOfficial")), None)
    reason = "Official (newest official when several exist)"
    if keep is None:
        best = max(preferred.chapter_rank(os.path.basename(f.get("filePath") or "")) for f in files)
        ranked = [f for f in files if preferred.chapter_rank(os.path.basename(f.get("filePath") or "")) == best]
        keep = next((f for f in ranked if f.get("isNewest")), None) or max(
            ranked, key=lambda f: f.get("modifiedAt") or "")
        reason = "Newest available file" if len(ranked) == len(files) else "Newest file that is not marked unofficial"
    if keep_file_id is not None and keep_file_id != keep["id"]:
        keep = next((f for f in files if f["id"] == keep_file_id), None)
        if keep is None:
            raise Refusal("bad_choice", "Selected file does not belong to this chapter")
        reason = "Selected in preview"
    # A truncated or empty copy must never win by date: the better copy would be trashed and, after the
    # retention period, deleted for good.
    name = os.path.basename(keep.get("filePath") or "") or "the file"
    if not keep["bytes"]:
        raise Refusal("empty_keep", f"The file to keep ({name}) is empty; review manually", detail=name)
    others = [f for f in files if f["id"] != keep["id"]]
    if force:
        reason = "Processed anyway (chosen by an admin)"
    elif reason != "Selected in preview" and not keep.get("isOfficial") and min_page_pct > 0:
        biggest = max(f["bytes"] or 0 for f in others)
        if keep["bytes"] * 100 < biggest * min_page_pct:
            raise Refusal("much_smaller", f"The file to keep ({name}) is only {_pct(keep['bytes'], biggest)}% of the "
                          f"size of another copy; the minimum is {min_page_pct}% (Settings > Preferred sources)",
                          overridable=True, threshold=min_page_pct, detail=name)
        pages = [f["pages"] for f in others if isinstance(f.get("pages"), int)]
        if isinstance(keep.get("pages"), int) and pages and keep["pages"] * 100 < max(pages) * min_page_pct:
            raise Refusal("fewer_pages", f"The file to keep ({name}) has {keep['pages']} pages, only "
                          f"{_pct(keep['pages'], max(pages))}% of another copy's {max(pages)}; the minimum is "
                          f"{min_page_pct}% (Settings > Preferred sources)",
                          overridable=True, threshold=min_page_pct, detail=name)
    return keep, reason


# --------------------------------------------------------------------------- digest
def _chapter_value(c: dict) -> float | None:
    # `number` first: real Kavita bumps sortOrder of a multi-file chapter (chapter 1 with two files -> 1.1)
    for key in ("number", "sortOrder"):
        try:
            return float(c.get(key))
        except (TypeError, ValueError):
            continue
    return None


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def compress_chapters(chapters: list[dict]) -> str:
    """`ch 12–14, 20`: runs of consecutive whole chapters become ranges, the rest stay single."""
    nums = sorted({_chapter_value(c) for c in chapters if _chapter_value(c) is not None})
    named = sorted({str(c.get("title") or c.get("range") or c.get("number") or "").strip()
                    for c in chapters if _chapter_value(c) is None} - {""})
    parts: list[str] = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j].is_integer() and nums[j + 1].is_integer() and nums[j + 1] - nums[j] == 1:
            j += 1
        parts.append(_fmt_num(nums[i]) if i == j else f"{_fmt_num(nums[i])}–{_fmt_num(nums[j])}")
        i = j + 1
    parts += named
    if not parts:
        return f"{len(chapters)} chapter(s)"
    return "ch " + ", ".join(parts) if nums else ", ".join(parts)


def snapshot_keys(series: list[dict]) -> list[str]:
    return sorted(f"{s.get('id')}:{c.get('id')}" for s in series for c in s.get("chapters", []))


def truncate_lines(header: str, lines: list[str], footer_fmt: str = "…and {n} more", limit: int = MAX_DIGEST_BYTES) -> str:
    """Join lines under a header without going over ntfy's size limit."""
    text = header + "\n".join(lines)
    if len(text.encode()) <= limit:
        return text
    keep, size = [], len(header.encode()) + 40
    for line in lines:
        size += len(line.encode()) + 1
        if size > limit:
            break
        keep.append(line)
    return header + "\n".join(keep) + "\n" + footer_fmt.format(n=len(lines) - len(keep))


def build_digest(series: list[dict], previous_snapshot: list[str] | None, dashboard_url: str = "",
                 library_names: dict[Any, str] | None = None) -> dict:
    """Format the weekly ntfy digest. Pure: returns title, message, tags, priority and actions."""
    library_names = library_names or {}
    series = sorted(series, key=lambda s: (s.get("name") or "").lower())
    chapter_total = sum(len(s.get("chapters", [])) for s in series)
    current = set(snapshot_keys(series))

    delta = ""
    if previous_snapshot is not None:
        prev = set(previous_snapshot)
        added, fixed = len(current - prev), len(prev - current)
        delta = "No change since last week" if not (added or fixed) else f"+{added} new · −{fixed} fixed since last week"

    if not series:
        title = "✅ Double chapters · all clean"
        message = "No chapters with more than one file. The library looks tidy."
        if delta:
            message += f"\n\n{delta}"
        tags, priority = ["white_check_mark"], 2
    else:
        count = len(series)
        title = f"📚 Weekly double chapters · {count} series"
        header = f"**{count} series · {chapter_total} chapter{'s' if chapter_total != 1 else ''}** with more than one file\n"
        if delta:
            header += f"\n{delta}\n"
        header += "\n"
        groups: dict[Any, list[dict]] = {}
        for s in series:
            groups.setdefault(s.get("libraryId"), []).append(s)
        lines: list[str] = []
        for lib_id, members in sorted(groups.items(), key=lambda kv: str(library_names.get(kv[0], kv[0]) or "")):
            if len(groups) > 1 or lib_id in library_names:
                label = library_names.get(lib_id) or (f"Library {lib_id}" if lib_id is not None else "Other")
                lines.append(f"\n**{label}** ({len(members)})" if lines else f"**{label}** ({len(members)})")
            for s in members:
                lines.append(f"- {s.get('name')} · {compress_chapters(s['chapters'])}")
        message = truncate_lines(header, lines, "…and {n} more lines")
        tags, priority = (["warning"], 4) if count >= ADD_MANY_THRESHOLD else (["books"], 3)

    actions: list[dict] = []
    base = (dashboard_url or "").rstrip("/")
    if base:
        actions = [{"action": "view", "label": "Open dashboard", "url": f"{base}/tools/doubles"}]
    return {"title": title, "message": message, "tags": tags, "priority": priority, "actions": actions}


def iso_week(now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"{y}-W{w:02d}"


def digest_due(now: datetime, weekday: int, hour: int, last_week: str | None) -> bool:
    """Due once per ISO week (Mon-Sun) at weekday/hour; a missed one is sent at the next check."""
    return last_week != iso_week(now) and (now.weekday(), now.hour) >= (weekday, hour)


# Trash reason of a file the CBZ editor replaced: restoring it swaps the two files.
CBZ_REPLACED = "replaced by the CBZ editor"


# --------------------------------------------------------------------------- service
class Doubles:
    def __init__(self, *, sessionmaker, kavita, settings, store, outbox, data_dir: str | Path, runner=None,
                 sleep=asyncio.sleep, on_outbox=None):
        self.sm, self.kavita, self.settings = sessionmaker, kavita, settings
        self.store, self.outbox, self.data_dir = store, outbox, Path(data_dir)
        self.runner, self.sleep, self.on_outbox = runner, sleep, on_outbox
        self.kv = KV(sessionmaker, "dc")
        self.lock = asyncio.Lock()          # the stored scan result: read-modify-write
        self.scanning = False
        self.scan_done = self.scan_total = 0
        self.last_error: str | None = None
        self._tasks: set[asyncio.Task] = set()
        from .doubles_bulk import BulkProcessor
        self.bulk = BulkProcessor(self)

    # -- settings / paths ---------------------------------------------------------
    @property
    def trash_dir(self) -> Path:
        return self.data_dir / "trash"

    def is_in_trash(self, path: str) -> bool:
        root, target = os.path.realpath(self.trash_dir), os.path.realpath(path)
        return target.startswith(root + os.sep)

    async def libraries(self) -> list[LibMap]:
        """Mapped manga libraries (the libraries table), narrowed by `dc.library_ids` when that is set."""
        async with self.sm() as s:
            rows = list((await s.execute(select(Library).where(
                Library.enabled.is_(True), Library.type == "manga", Library.kavita_library_id.is_not(None))
                .order_by(Library.id))).scalars())
        wanted = set(int_ids(await self.settings.get("dc.library_ids")))
        folders: dict[int, list[str]] = {}
        if self.kavita.configured:
            try:
                folders = {l["id"]: l["folders"] for l in await self.kavita.libraries()}
            except Exception:  # noqa: BLE001 - paths under the library folder map without Kavita's folder list
                pass
        return [LibMap(r.kavita_library_id, r.name, r.path, folders.get(r.kavita_library_id, []))
                for r in rows if not wanted or r.kavita_library_id in wanted]

    async def mapper(self) -> PathMapper:
        return PathMapper(await self.libraries())

    # -- state ------------------------------------------------------------------
    async def load_series(self) -> dict:
        return await self.kv.get("series", {}) or {}

    async def meta(self) -> dict:
        return await self.kv.get("meta", {}) or {}

    async def update_meta(self, **kw) -> None:
        await self.kv.update("meta", lambda m: {**(m or {}), **kw}, {})

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self, timeout: float = 60) -> None:
        """Wait for background work (rescans after a fix). Tests and shutdown. A task that does not finish within `timeout`
        seconds raises with where each pending task is stuck (it is not cancelled), instead of hanging the caller until an
        outer timeout."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks:
            _, pending = await asyncio.wait(list(self._tasks), timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            if pending:
                where = []
                for task in pending:
                    frames = [f"{f.f_code.co_filename.rsplit('/', 1)[-1]}:{f.f_lineno} {f.f_code.co_name}"
                              for f in task.get_stack(limit=6)]
                    where.append(f"{task.get_name()}: " + (" <- ".join(reversed(frames)) or "no frame"))
                raise TimeoutError(f"{len(where)} background task(s) still running after {timeout}s:\n" + "\n".join(where))
            await asyncio.sleep(0)         # let the done callbacks remove the finished tasks

    # -- scanning ---------------------------------------------------------------
    async def run_scan(self) -> dict:
        if self.scanning or self.bulk.running:
            return {"idle": True, "message": "a scan or bulk operation is already running"}
        self.scanning, self.last_error = True, None
        self.scan_done = self.scan_total = 0
        try:
            libs = await self.libraries()
            mapper = PathMapper(libs)
            if not libs:
                raise KavitaError("No manga library is mapped yet (Libraries page), so there is nothing to check.")
            ids = {l.kavita_library_id for l in libs}
            require = bool(await self.settings.get("dc.require_different_size"))
            todo = [s for s in await self.kavita.all_series() if s.get("libraryId") in ids and s.get("id") is not None]
            self.scan_total = len(todo)
            previous = await self.load_series()
            sem = asyncio.Semaphore(SCAN_CONCURRENCY)
            failed = 0
            stale: list[tuple[int, int | None]] = []      # series Kavita lists files for that are gone from the disk

            async def check(s):
                nonlocal failed
                sid = s["id"]
                try:
                    async with sem:
                        chapters = await self.kavita.series_chapters(sid)
                    stats: dict = {}
                    dups = await asyncio.to_thread(find_doubles, chapters, mapper, s.get("libraryId"), require, stats)
                    if stats.get("missing"):
                        stale.append((sid, s.get("libraryId")))
                except Exception as exc:  # noqa: BLE001 - one bad series must not stop the scan
                    log.warning("Skipping series %s (%s): %s", sid, s.get("name"), exc)
                    failed += 1
                    return previous.get(str(sid))      # a hiccup must not make a flagged series vanish
                finally:
                    self.scan_done += 1
                if not dups:
                    return None
                return {"id": sid, "name": s.get("name"), "libraryId": s.get("libraryId"), "chapters": dups}

            found = await asyncio.gather(*(check(s) for s in todo))
            if todo and failed == len(todo):
                raise KavitaError("Kavita returned no chapters for any series")
            results = {str(r["id"]): r for r in found if r}
            async with self.lock:
                await self.kv.set("series", results)
                await self.update_meta(lastScan=now_iso())
            if stale:
                # Kavita still lists files that were deleted by hand: the disk wins above, and Kavita is told to rescan
                log.info("Doubles: %d series list files that are gone from the disk; asking Kavita to rescan them",
                         len(stale))
                self.spawn(self._rescan_stale(stale))
            return {"message": f"{len(results)} series with double chapters", "series": len(results),
                    "chapters": sum(len(r["chapters"]) for r in results.values()), "failed": failed,
                    "stale": len(stale)}
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            raise
        finally:
            self.scanning = False

    async def _rescan_stale(self, stale: list[tuple[int, int | None]]) -> None:
        delay = int(await self.settings.get("kavita.scan_delay") or 0)
        for i, (sid, lib) in enumerate(stale):
            if i and delay:
                await self.sleep(delay)
            try:
                await self.rescan_series(sid, lib)
            except Exception as exc:  # noqa: BLE001
                log.warning("Doubles: Kavita rescan of series %s failed: %s", sid, exc)

    async def recheck_series(self, series_id: int, library_id: int | None) -> dict:
        """The per-entry Recheck: re-read the series from Kavita and the disk (a file deleted by hand is dropped), ask
        Kavita for a rescan when it still lists files that are gone, and update or remove the entry.
        Returns {"found": bool, "missing": n, "rescanned": bool}."""
        out = await self.refresh_series(series_id, library_id, rescan_if_stale=True)
        return out or {"found": False, "missing": 0, "rescanned": False}

    async def refresh_series(self, series_id: int, library_id: int | None, *, rescan_if_stale: bool = False):
        """Re-read one series after a fix or restore, and update (or drop) its entry."""
        mapper = await self.mapper()
        stats: dict = {}
        try:
            chapters = await self.kavita.series_chapters(series_id)
            dups = await asyncio.to_thread(find_doubles, chapters, mapper, library_id,
                                           bool(await self.settings.get("dc.require_different_size")), stats)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not refresh series %s: %s", series_id, exc)
            return None
        rescanned = False
        if rescan_if_stale and stats.get("missing"):
            try:
                rescanned = await self.rescan_series(series_id, library_id, max_wait=WEB_SCAN_WAIT)
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not ask Kavita to rescan series %s: %s", series_id, exc)

        def apply(series):
            series = series or {}
            key = str(series_id)
            if dups:
                series.setdefault(key, {"name": None, "libraryId": library_id}).update({"id": series_id, "chapters": dups})
            else:
                series.pop(key, None)
            return series
        async with self.lock:
            await self.kv.update("series", apply, {})
        return {"found": bool(dups), "missing": stats.get("missing", 0), "rescanned": rescanned}

    async def chapter_reviews(self, series: dict) -> dict[int, dict]:
        """Return the bulk recommendation or refusal for each chapter in the comparison view."""
        from .doubles_bulk import chapter_plan
        mapper, pct = await self.mapper(), await self.bulk.min_page_pct()

        def check():
            out = {}
            for c in series.get("chapters", []):
                try:
                    out[c["id"]] = {"plan": chapter_plan(series, c, mapper, None, pct)}
                except Refusal as exc:
                    out[c["id"]] = {"refusal": exc.as_dict()}
                except (OSError, KeyError, TypeError, ValueError):
                    pass
            return out
        return await asyncio.to_thread(check)

    # -- trash helpers ------------------------------------------------------------
    async def trash_file(self, local: str, *, series_id, series_name, library_id, reason: str) -> dict:
        path, size = await asyncio.to_thread(to_trash, Path(local), self.data_dir)
        tid = await self.store.add_trash(original=Path(local), trash_path=path, size=size, series_id=series_id,
                                         series_name=series_name, library_id=library_id, reason=reason)
        return {"id": tid, "originalPath": local, "trashPath": str(path), "seriesId": series_id,
                "seriesName": series_name, "libraryId": library_id, "size": size}

    # -- remediation ------------------------------------------------------------
    async def remediate_chapter(self, series_id: int, chapter_id: int, keep_file_id: int, *, actor: str = "system",
                                _bulk: bool = False) -> dict:
        """Move every file but `keep_file_id` to the trash. Kavita is rescanned by the caller, once per batch."""
        if self.scanning or (self.bulk.running and not _bulk):
            raise Busy("A scan or bulk operation is running. Wait for it to finish.")
        mapper = await self.mapper()
        async with self.lock:
            all_series = await self.load_series()
            key = str(series_id)
            series = all_series.get(key)
            if not series:
                raise ValueError("Series not currently flagged as having duplicates")
            lib_id = series.get("libraryId")
            chapter = next((c for c in series["chapters"] if c["id"] == chapter_id), None)
            if not chapter:
                raise ValueError("Chapter not found in current scan results")
            kept = next((f for f in chapter["files"] if f["id"] == keep_file_id), None)
            if kept is None:
                raise ValueError("keepFileId does not match any file on this chapter")
            keep_path = mapper.to_local(kept["filePath"], lib_id)
            if not mapper.is_safe(keep_path, lib_id) or not await asyncio.to_thread(os.path.isfile, keep_path):
                raise ValueError("The file to keep is missing or outside the library folder. Use Recheck on this series.")
            if not await asyncio.to_thread(os.path.getsize, keep_path):
                raise ValueError("The file to keep is empty; keep the other copy instead")

            moved, remaining = [], [kept]
            for f in chapter["files"]:
                if f["id"] == keep_file_id:
                    continue
                local = mapper.to_local(f["filePath"], lib_id)
                if not mapper.is_safe(local, lib_id):
                    log.error("Refusing to touch path outside the library folder: %s", local)
                    remaining.append(f)
                    continue
                if not await asyncio.to_thread(os.path.exists, local):
                    log.warning("File no longer exists on disk, skipping: %s", local)
                    continue
                entry = await self.trash_file(local, series_id=series_id, series_name=series.get("name"),
                                              library_id=lib_id, reason="double chapter")
                entry.update(chapterId=chapter_id, size=f["bytes"])
                moved.append(entry)

            if len(remaining) > 1:
                chapter["files"] = remaining
            else:
                series["chapters"] = [c for c in series["chapters"] if c["id"] != chapter_id]
            if not series["chapters"]:
                all_series.pop(key, None)
            await self.kv.set("series", all_series)
        if moved:
            await audit(self.sm, actor, "doubles.trash", series.get("name"),
                        {"series_id": series_id, "chapter_id": chapter_id, "files": [m["originalPath"] for m in moved]})
        return {"moved": moved, "libraryId": lib_id, "expectedPages": kept.get("pages")}

    async def rescan_series(self, series_id: int, library_id: int | None, *, max_wait: int | None = None) -> bool:
        """Rescan one series once Kavita is not busy with another scan (web requests pass a short `max_wait`)."""
        cfg = await self.settings.all()
        timeout = cfg["kavita.scan_wait_timeout"]
        await wait_until_free(getattr(self.kavita, "is_scan_busy", None), f"series {series_id}", sleep=self.sleep,
                              poll_interval=cfg["kavita.scan_poll_interval"],
                              wait_timeout=timeout if max_wait is None else min(max_wait, timeout))
        if library_id is None:
            return False
        await self.kavita.scan_series(library_id, series_id)
        return True

    async def reconcile_read_status(self, series_id: int, chapters: list[dict]) -> None:
        """After a rescan, re-mark fixed chapters as read when the new page count broke their progress."""
        for item in chapters:
            chapter_id, expected = item.get("chapterId"), item.get("expectedPages")
            if chapter_id is None:
                continue
            chapter = None
            for attempt in range(10):
                try:
                    candidate = next((c for c in await self.kavita.series_chapters(series_id)
                                      if c.get("id") == chapter_id), None)
                except KavitaError as exc:
                    log.warning("Could not fetch chapter %s to reconcile read status: %s", chapter_id, exc)
                    break
                if candidate is not None and (expected is None or candidate.get("pages") == expected):
                    chapter = candidate
                    break
                if attempt < 9:
                    await self.sleep(1.5)
            if chapter is None:
                continue
            pages, read = chapter.get("pages"), chapter.get("pagesRead")
            if read and pages and 0 < read != pages:
                try:
                    await self.kavita.mark_chapter_read(series_id, chapter_id)
                except KavitaError as exc:
                    log.warning("Failed to mark chapter %s as read: %s", chapter_id, exc)

    async def after_fix(self, series_id: int, library_id: int | None, chapters: list[dict]) -> None:
        try:
            await self.rescan_series(series_id, library_id, max_wait=WEB_SCAN_WAIT)
            await self.reconcile_read_status(series_id, chapters)
        except Exception:  # noqa: BLE001 - the files are already settled; Kavita catches up on its next scan
            log.exception("Kavita refresh after fixing series %s failed", series_id)

    # -- trash ------------------------------------------------------------------
    async def trash_list(self) -> list[dict]:
        days = int(await self.settings.get("dc.trash_retention_days") or 0)
        async with self.sm() as s:
            rows = list((await s.execute(select(TrashItem).where(TrashItem.restored_at.is_(None))
                                         .order_by(TrashItem.deleted_at.desc()))).scalars())
        return [{"id": r.id, "originalPath": r.original_path, "trashPath": r.trash_path, "seriesId": r.series_id,
                 "seriesName": r.series_name, "libraryId": r.library_id, "size": r.size, "reason": r.reason,
                 "deletedAt": r.deleted_at.isoformat(),
                 "expiresAt": (r.deleted_at + timedelta(days=days)).isoformat() if days > 0 else None} for r in rows]

    async def restore_trash(self, trash_id: str, *, actor: str = "system") -> dict:
        item = await self.store.get_trash(trash_id)
        if item is None or item.restored_at is not None:
            raise ValueError("Unknown trash entry")
        original, trashed = Path(item.original_path), Path(item.trash_path)
        mapper = await self.mapper()
        swap = item.reason == CBZ_REPLACED
        inside = self._in_any_library(mapper, str(original)) or (swap and await self._in_app_library(original))
        if not (inside and self.is_in_trash(str(trashed))):
            raise ValueError("Trash entry points outside the library or trash folder")
        if original.exists() and not swap:
            raise ValueError("A file already exists at the original location")
        if not trashed.exists():
            raise ValueError("The trashed file is gone")
        if swap and original.exists():
            # the edited file stays restorable: it takes the original's place in the trash
            current, size = await asyncio.to_thread(to_trash, original, self.data_dir, copy=True)
            await self.store.add_trash(original=original, trash_path=current, size=size, series_id=item.series_id,
                                       series_name=item.series_name, library_id=item.library_id, reason=CBZ_REPLACED)
        await asyncio.to_thread(atomic_move, trashed, original)
        await self.store.mark_restored(trash_id)
        await asyncio.to_thread(self.sweep_empty_batches)
        await audit(self.sm, actor, "doubles.restore", item.series_name, {"file": str(original)})
        if item.series_id is not None:
            await self.after_fix_quiet(item.series_id, item.library_id)
        return {"id": item.id, "originalPath": str(original)}

    async def _in_app_library(self, path: Path) -> bool:
        """The CBZ editor also works on libraries that are not linked to Kavita."""
        async with self.sm() as s:
            roots = list((await s.execute(select(Library.path).where(Library.enabled.is_(True)))).scalars())
        target = os.path.realpath(path)
        return any(target.startswith(os.path.realpath(r) + os.sep) for r in roots)

    @staticmethod
    def _in_any_library(mapper: PathMapper, local: str) -> bool:
        return any(mapper.is_safe(local, lib_id) for lib_id in mapper.libs)

    async def after_fix_quiet(self, series_id: int, library_id: int | None) -> None:
        try:
            await self.rescan_series(series_id, library_id, max_wait=WEB_SCAN_WAIT)
        except Exception:  # noqa: BLE001
            pass
        await self.refresh_series(series_id, library_id)

    def sweep_empty_batches(self, min_age: float = 60) -> int:
        """Remove the empty timestamp folders (one per move batch) that purging or restoring leaves in the trash.
        os.rmdir only ever removes an empty folder, and only direct children of the trash root are looked at."""
        removed = 0
        try:
            entries = [e for e in os.scandir(self.trash_dir) if e.is_dir(follow_symlinks=False)]
        except OSError:
            return 0
        now = time.time()
        for e in entries:
            try:
                if now - e.stat().st_mtime < min_age:
                    continue               # a batch that is being filled right now
                os.rmdir(e.path)
                removed += 1
            except OSError:
                pass                       # not empty (or busy): leave it
        return removed

    async def purge_trash(self, ids: list[str], *, actor: str = "system") -> int:
        purged = 0
        for tid in ids:
            item = await self.store.get_trash(tid)
            if item is None:
                continue
            if not self.is_in_trash(item.trash_path):
                log.warning("Not purging %s: outside the trash folder", item.trash_path)
                continue
            try:
                await asyncio.to_thread(Path(item.trash_path).unlink, True)
            except OSError as exc:
                log.warning("Could not purge %s: %s", item.trash_path, exc)
                continue
            async with self.sm() as s, s.begin():
                await s.execute(delete(TrashItem).where(TrashItem.id == tid))
            purged += 1
        # a manual purge just emptied these folders, so their mtime is "now": don't apply the age guard
        await asyncio.to_thread(self.sweep_empty_batches, 0 if actor != "system" else 60)
        if purged:
            await audit(self.sm, actor, "doubles.purge", None, {"count": purged})
        return purged

    async def purge_all(self, *, actor: str = "system") -> int:
        return await self.purge_trash([t["id"] for t in await self.trash_list()], actor=actor)

    async def purge_expired_trash(self) -> dict:
        days = int(await self.settings.get("dc.trash_retention_days") or 0)
        if days <= 0:
            return {"idle": True, "message": "retention is off"}
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.sm() as s:
            expired = [r for r in (await s.execute(select(TrashItem.id).where(
                TrashItem.restored_at.is_(None), TrashItem.deleted_at <= cutoff))).scalars()]
        purged = await self.purge_trash(expired, actor="system") if expired else 0
        return {"idle": not purged, "message": f"{purged} trashed file(s) older than {days} days purged",
                "purged": purged}

    # -- digest -----------------------------------------------------------------
    async def library_names(self) -> dict[int, str]:
        try:
            return {l["id"]: l["name"] for l in await self.kavita.libraries(wait=1.5)}
        except Exception:  # noqa: BLE001
            return {}

    async def digest(self, previous: list[str] | None = None) -> dict:
        cfg = await self.settings.all()
        return build_digest(list((await self.load_series()).values()), previous,
                            cfg["notify.dashboard_url"], await self.library_names())

    async def send_digest(self, force: bool = False) -> dict:
        """Queue the digest. `force` (the test button) ignores the 'nothing found' rule, delivers right away and
        leaves the week and snapshot alone."""
        cfg = await self.settings.all()
        series = list((await self.load_series()).values())
        if not series and not (force or cfg["dc.notify_always"]):
            return {"queued": False, "reason": "nothing found and 'also send when nothing is found' is off"}
        meta = await self.meta()
        digest = build_digest(series, meta.get("lastDigestSnapshot"), cfg["notify.dashboard_url"],
                              await self.library_names())
        base = cfg["notify.dashboard_url"].rstrip("/")
        message = {**digest, "click": f"{base}/tools/doubles" if base else ""}
        oid = await self.outbox.enqueue_raw(channel="ntfy", target=cfg["dc.topic"] or "Double_Chapters",
                                            message=message)
        if oid is None:
            return {"queued": False, "reason": "no ntfy server is set (Settings, Notifications)"}
        await audit(self.sm, "system", "doubles.digest", digest["title"], {"forced": force})
        if force:
            out = await self.outbox.deliver_due()
            if out["sent"] == 0:
                from ..models import Outbox
                async with self.sm() as s:
                    row = await s.get(Outbox, oid)
                return {"queued": True, "sent": False, "error": row.last_error if row else "not delivered"}
            return {"queued": True, "sent": True}
        if self.on_outbox:
            self.on_outbox()
        return {"queued": True}

    async def notify_tick(self) -> dict:
        """Frequent check: send this week's digest once it is due and a scan has finished."""
        cfg = await self.settings.all()
        if not (cfg["dc.notify_enabled"] and cfg["notify.ntfy_url"]):
            return {"idle": True, "message": "digest is off or ntfy is not set"}
        meta = await self.meta()
        now = datetime.now().astimezone()
        if not (digest_due(now, int(cfg["dc.notify_weekday"]), int(cfg["dc.notify_hour"]), meta.get("lastDigestWeek"))
                and meta.get("lastScan") and not self.scanning):
            return {"idle": True, "message": "not due"}
        sent = await self.send_digest()
        await self.update_meta(lastDigestWeek=iso_week(now),
                               lastDigestSnapshot=snapshot_keys(list((await self.load_series()).values())))
        log.info("Weekly double-chapters digest handled for %s", iso_week(now))
        return {"message": f"digest for {iso_week(now)}: " + ("queued" if sent.get("queued") else sent.get("reason", "skipped"))}

    # -- views ------------------------------------------------------------------
    async def status(self, series_count: int | None = None) -> dict:
        cfg, meta = await asyncio.gather(self.settings.all(), self.meta())
        if series_count is None:
            series_count = len(await self.load_series())
        return {"lastScan": meta.get("lastScan"), "scanning": self.scanning, "scanDone": self.scan_done,
                "scanTotal": self.scan_total, "lastError": self.last_error,
                "seriesWithDuplicates": series_count,
                "scanIntervalMinutes": int(cfg["dc.scan_interval_minutes"]),
                "trashRetentionDays": int(cfg["dc.trash_retention_days"]),
                "ntfyConfigured": bool(cfg["notify.ntfy_url"]), "digestEnabled": bool(cfg["dc.notify_enabled"]),
                "digestWeekday": int(cfg["dc.notify_weekday"]), "digestHour": int(cfg["dc.notify_hour"]),
                "lastDigestWeek": meta.get("lastDigestWeek"), "autoResolve": bool(cfg["dc.auto_resolve"]),
                "kavitaConfigured": self.kavita.configured, "bulk": self.bulk.status()}

    # -- auto-resolve at move time (the pipeline's after_move hook) -----------------
    async def auto_resolve(self, item) -> dict:
        """After a manga was moved: settle the chapters Kavita would see twice (same number, another file name).
        Same policy and safety checks as 'Process all'; anything refused stays for review. `item` is the
        pipeline's Processed."""
        if not item.duplicates or not bool(await self.settings.get("dc.auto_resolve")):
            return {"resolved": 0, "refused": []}
        library = item.library
        mapper = PathMapper([LibMap(library.kavita_library_id or -1, library.name, str(library.path))])
        lib_id = library.kavita_library_id or -1
        series_id = item.kavita_series.id if item.kavita_series else None
        wanted = {chapter_key(label) for label in item.duplicates}
        dest = Path(item.destination)
        groups = await asyncio.to_thread(_group_files, dest, wanted)
        out = {"resolved": 0, "refused": []}
        for key, files in groups.items():
            if len(files) < 2:
                continue
            try:
                chapter = await asyncio.to_thread(_files_as_chapter, files, mapper, lib_id)
                keep, _reason = choose_keep(chapter["files"])
                if any(not mapper.is_safe(f["localPath"], lib_id) for f in chapter["files"]):
                    raise ValueError("A file is outside the library folder")
            except (ValueError, OSError) as exc:
                out["refused"].append({"chapter": key, "reason": str(exc)})
                await audit(self.sm, "system", "doubles.auto_resolve_refused", item.display_title,
                            {"chapter": key, "reason": str(exc)})
                continue
            trashed = []
            for f in chapter["files"]:
                if f["id"] == keep["id"]:
                    continue
                entry = await self.trash_file(f["localPath"], series_id=series_id, series_name=item.display_title,
                                              library_id=library.kavita_library_id,
                                              reason="auto-resolved double chapter")
                trashed.append(entry["originalPath"])
                await self.store.forget_sources(str(dest), [Path(f["localPath"]).name])
            out["resolved"] += 1
            await audit(self.sm, "system", "doubles.auto_resolve", item.display_title,
                        {"chapter": key, "kept": keep["filePath"], "trashed": trashed})
        return out


def _group_files(folder: Path, wanted: set[str]) -> dict[str, list[Path]]:
    """Files per chapter; a part 2, another volume or season or an extra with the same number is its own group, and
    a file whose name is not a plain chapter name stands alone."""
    groups: dict[tuple, list[Path]] = {}
    if not folder.is_dir():
        return groups
    for f in sorted(folder.iterdir()):
        if f.is_file() and f.suffix.lower() in EXTENSIONS:
            key = chapter_key(chapter_label_fast(f))
            if key in wanted:
                groups.setdefault((key, preferred.identity(f.name) or f.name), []).append(f)
    out: dict[str, list[Path]] = {}
    for (key, what), files in groups.items():
        out[key if len(groups) == 1 else f"{key} {what}"] = files
    return out


def _files_as_chapter(files: list[Path], mapper: PathMapper, lib_id: int) -> dict:
    """Same-chapter files on disk as an enriched chapter, so the Process-all policy applies unchanged. Blocking."""
    chapter = {"id": 0, "files": [{"id": i, "filePath": str(f), "bytes": f.stat().st_size,
                                   "pages": preferred.count_pages(f)} for i, f in enumerate(files)]}
    return enrich_chapter(chapter, mapper, lib_id)
