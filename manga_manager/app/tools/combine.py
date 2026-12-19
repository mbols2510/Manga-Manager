"""Combine CBZ: detect chapters split into parts, preview them, merge on approval.

The service keeps the last scan in memory (groups are cheap to find again); nothing is trusted from the browser
except a group id. Every apply re-checks the files, so a stale preview can only be refused, never acted on.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sqlalchemy import select

from ..models import Library, Run
from ..pipeline import progress
from ..pipeline.matching import KSeries
from ..pipeline.scans import ScanCoordinator
from ..pipeline.store import PipelineStore
from . import combine_detect as det
from .combine_merge import CombineError, MergeResult, merge

log = logging.getLogger(__name__)
MAX_SELECTED = 12


class CombineBusy(Exception):
    pass


def derive_dest(names: list[str]) -> str:
    """A result name for hand-picked files: the first name with the part marker taken out, if there is one."""
    stem = names[0][:-4] if names and names[0].lower().endswith(".cbz") else (names[0] if names else "")
    sp = det.split_label(stem)
    if sp is None:
        return f"{stem} (combined).cbz"
    _kind, base, _idx, pre, post = sp
    return f"{pre}{base}{post}.cbz"


class CombineService:
    def __init__(self, sessionmaker, kavita, settings, data_dir, runner=None, *, sleep=asyncio.sleep):
        self.sm, self.kavita, self.settings = sessionmaker, kavita, settings
        self.data_dir = Path(data_dir)
        self.runner = runner
        self.sleep = sleep
        self.store = PipelineStore(sessionmaker)
        self.groups: dict[str, det.Group] = {}
        self.scanned_at: dict[int, float] = {}
        self.lock = asyncio.Lock()
        self.state = {"running": False, "total": 0, "done": 0, "current": "", "message": ""}
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ libraries and paths
    async def libraries(self) -> list[Library]:
        async with self.sm() as s:
            rows = (await s.execute(select(Library).where(Library.type == "manga", Library.enabled.is_(True))
                                    .order_by(Library.name))).scalars()
            libs = list(rows)
        # isdir on a network share can stall: keep it off the event loop, and all libraries in parallel
        ok = await asyncio.gather(*(asyncio.to_thread(os.path.isdir, l.path) for l in libs))
        return [l for l, present in zip(libs, ok) if present]

    async def library(self, library_id: int) -> Library:
        for l in await self.libraries():
            if l.id == library_id:
                return l
        raise CombineError("Unknown or unavailable library")

    @staticmethod
    def resolve_dir(lib: Library, rel: str) -> str:
        root = os.path.realpath(lib.path)
        if os.path.isabs(rel) or "\x00" in rel:
            raise CombineError("Not a folder of this library")
        target = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath([root, target]) != root or not os.path.isdir(target):
            raise CombineError("Not a folder of this library")
        return target

    # ------------------------------------------------------------ scan
    async def scan(self, library_id: int | None = None) -> dict:
        libs = [l for l in await self.libraries() if library_id in (None, l.id)]
        if library_id is not None and not libs:
            raise CombineError("Unknown or unavailable library")
        found = 0
        for lib in libs:
            groups = await asyncio.to_thread(det.detect_library, lib.path, library_id=lib.id, library_name=lib.name,
                                             kavita_library_id=lib.kavita_library_id)
            old = {i: g for i, g in self.groups.items() if g.library_id == lib.id}
            for i in old:                   # keep what was already merged on the page until the next scan
                del self.groups[i]
            for g in groups:
                self.groups[g.id] = g
            self.scanned_at[lib.id] = time.time()
            found += len(groups)
        return {"libraries": len(libs), "groups": found}

    def listing(self) -> list[det.Group]:
        return sorted(self.groups.values(),
                      key=lambda g: (g.library_name.lower(), det.natural_key(g.series_name),
                                     det.natural_key(g.dest_name)))

    # ------------------------------------------------------------ manual selection
    async def series_folders(self, lib: Library) -> list[str]:
        root = os.path.realpath(lib.path)
        dirs = await asyncio.to_thread(det.series_dirs, root)
        return [os.path.relpath(d, root) for d in dirs]

    async def folder_files(self, lib: Library, rel: str) -> list[str]:
        folder = self.resolve_dir(lib, rel)
        return await asyncio.to_thread(lambda: sorted(
            (e.name for e in os.scandir(folder) if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".cbz")),
            key=det.natural_key))

    async def manual_group(self, library_id: int, rel: str, names: list[str], dest_name: str | None = None,
                           number: str | None = None) -> det.Group:
        lib = await self.library(library_id)
        folder = self.resolve_dir(lib, rel)
        names = list(names)
        if not 2 <= len(names) <= MAX_SELECTED:
            raise CombineError(f"Pick between 2 and {MAX_SELECTED} files")
        if len(set(names)) != len(names):
            raise CombineError("A file was picked twice")
        parts = []
        for i, n in enumerate(names, 1):
            if n != os.path.basename(n) or not n.lower().endswith(".cbz") or n.startswith("."):
                raise CombineError(f"{n!r} is not a .cbz file of this folder")
            try:
                st = os.lstat(os.path.join(folder, n))
            except OSError:
                raise CombineError(f"{n} does not exist") from None
            parts.append(det.Part(n, os.path.join(folder, n), st.st_size, st.st_mtime_ns, i))
        dest = (dest_name or "").strip() or derive_dest(names)
        if not dest.lower().endswith(".cbz"):
            dest += ".cbz"
        sp = det.split_label(dest[:-4]) or None
        wl = det.whole_label(dest[:-4])
        num = (number or "").strip() or (wl or (sp[1] if sp else "") or "")
        num = str(int(num)) if num.isdigit() else num
        result_metadata = json.dumps([dest, num])
        preview_id = f"manual-{det.group_id(folder, names, result_metadata)}"
        g = det.Group(id=preview_id, library_id=lib.id, library_name=lib.name,
                      kavita_library_id=lib.kavita_library_id, series_dir=folder, series_name=Path(folder).name,
                      base=num, kind="manual", parts=parts, dest_name=dest, number=num)
        if not num:
            g.blocked.append("enter the chapter number of the result")
        await asyncio.to_thread(det.check_group, g, os.path.realpath(lib.path))
        self.groups[g.id] = g
        return g

    # ------------------------------------------------------------ apply
    def start(self, ids: list[str]) -> None:
        """Merge in the background; the page polls `state`."""
        if self.state["running"] or self.lock.locked():
            raise CombineBusy("A merge is already running")
        self.state.update(running=True, total=len(ids), done=0, current="", message="")
        self._task = asyncio.create_task(self._apply_safely(ids), name="combine-apply")

    async def _apply_safely(self, ids):
        try:
            await self.apply(ids)
        except Exception as exc:  # noqa: BLE001
            log.exception("combine failed")
            self.state["message"] = str(exc)
        finally:
            self.state.update(running=False, current="")

    async def apply(self, ids: list[str]) -> list[dict]:
        """Merge each group in order. Returns one result dict per id: {id, ok, message, ...}."""
        pipeline_lock = self.runner.lock_for("pipeline") if self.runner and "pipeline" in self.runner.jobs else None
        if self.lock.locked():
            raise CombineBusy("A merge is already running")
        async with self.lock:
            if pipeline_lock is not None and pipeline_lock.locked():
                raise CombineBusy("The move pipeline is running; try again in a minute")
            self.state.update(running=True, total=len(ids), done=0)
            results, scans = [], ScanBatch()
            started = datetime.now(timezone.utc)
            for gid in ids:
                g = self.groups.get(gid)
                if g is None:
                    results.append({"id": gid, "ok": False, "message": "Unknown group; scan again"})
                    continue
                self.state["current"] = g.dest_name
                res = await self._apply_one(g, scans)
                results.append(res)
                self.state["done"] += 1
            await self._rescan(scans)
            await self._record(started, results)
            self.state["message"] = f"{sum(r['ok'] for r in results)} of {len(results)} merged"
            return results

    async def _apply_one(self, g: det.Group, scans: "ScanBatch") -> dict:
        lib = None
        try:
            lib = await self.library(g.library_id)
        except CombineError as exc:
            g.state, g.outcome = "failed", str(exc)
            return {"id": g.id, "ok": False, "message": str(exc)}
        if g.blocked:
            g.outcome = "; ".join(g.blocked)
            return {"id": g.id, "ok": False, "message": "Refused: " + g.outcome}
        series = await self._find_series(lib, g)
        carry = []
        if series is not None:
            snap = await progress.snapshot(self.kavita, series.id, [(p.name, g.dest_name) for p in g.parts])
            if snap:
                carry = [progress.carry_entry(g.dest_name, sum(e["pages_read"] for e in snap),
                                              sum(e["old_pages"] for e in snap))]
        try:
            result: MergeResult = await asyncio.to_thread(merge, g, os.path.realpath(lib.path), self.data_dir)
        except (CombineError, OSError, ValueError) as exc:
            log.warning("combine %s failed: %s", g.dest_name, exc)
            g.state, g.outcome = "failed", str(exc)
            return {"id": g.id, "ok": False, "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - zipfile and friends
            log.exception("combine %s crashed", g.dest_name)
            g.state, g.outcome = "failed", f"{type(exc).__name__}: {exc}"
            return {"id": g.id, "ok": False, "message": g.outcome}
        for t in result.trashed:
            try:
                await self.store.add_trash(original=Path(t["original"]), trash_path=Path(t["trash_path"]),
                                           size=t["size"], series_id=series.id if series else None,
                                           series_name=g.series_name, library_id=lib.id,
                                           reason=f"combined into {g.dest_name}")
            except Exception:  # noqa: BLE001 - the files are safe in the trash folder either way
                log.exception("could not record %s in the trash table", t["original"])
        if series is not None and carry and carry[0]["pages_read"] > 0:
            await self.store.add_carry(run_id=None, library_id=series.library_id, series_id=series.id,
                                       series_name=series.name, entries=carry)
        if series is not None:
            scans.series.setdefault(series.library_id, {})[series.id] = series.name
        elif lib.kavita_library_id is not None:
            scans.libraries.add(lib.kavita_library_id)
        g.state, g.outcome = "done", f"{result.pages} pages in {g.dest_name}"
        return {"id": g.id, "ok": True, "message": g.outcome, "dest": g.dest_name, "pages": result.pages,
                "trashed": [Path(t["original"]).name for t in result.trashed]}

    async def _find_series(self, lib: Library, g: det.Group) -> KSeries | None:
        if lib.kavita_library_id is None or not getattr(self.kavita, "configured", False):
            return None
        try:
            self.kavita.cache.invalidate("kavita:series")
            all_series = [KSeries.from_dto(d) for d in await self.kavita.all_series()]
        except Exception as exc:  # noqa: BLE001
            log.warning("Kavita series lookup failed: %s", exc)
            return None
        rel = PurePosixPath(Path(os.path.relpath(g.series_dir, os.path.realpath(lib.path))).as_posix())
        mine = [s for s in all_series if s.library_id == lib.kavita_library_id]
        for s in mine:
            fp = PurePosixPath((s.folder_path or "").replace("\\", "/"))
            if fp.parts[-len(rel.parts):] == rel.parts and rel.parts:
                return s
        return None

    async def _rescan(self, scans: "ScanBatch") -> None:
        if not (scans.series or scans.libraries) or not getattr(self.kavita, "configured", False):
            return
        cfg = await self.settings.all()
        coord = ScanCoordinator(self.kavita, sleep=self.sleep, scan_delay=cfg["kavita.scan_delay"],
                                bulk_enabled=False, poll_interval=cfg["kavita.scan_poll_interval"],
                                wait_timeout=cfg["kavita.scan_wait_timeout"])
        for lib_id in scans.libraries:
            coord.request_library(lib_id, "combined chapters")
        for lib_id, series in scans.series.items():
            for sid, name in series.items():
                coord.request_series(lib_id, sid, name)
        try:
            await coord.flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("Kavita rescan after combine failed: %s", exc)

    async def _record(self, started, results: list[dict]) -> None:
        ok = sum(1 for r in results if r["ok"])
        async with self.sm() as s, s.begin():
            s.add(Run(job="combine", started_at=started, finished_at=datetime.now(timezone.utc),
                      status="ok" if ok == len(results) else "error",
                      message=f"{ok} of {len(results)} chapters combined", details={"results": results}))

    async def history(self, limit: int = 10) -> list[Run]:
        async with self.sm() as s:
            return list((await s.execute(select(Run).where(Run.job == "combine").order_by(Run.id.desc())
                                         .limit(limit))).scalars())


class ScanBatch:
    def __init__(self):
        self.series: dict[int, dict[int, str]] = {}
        self.libraries: set[int] = set()
