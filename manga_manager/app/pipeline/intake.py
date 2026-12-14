"""Intake engine for light novels and fanfiction: files another app drops in a library's intake folder are filed
into the library's Kavita folder, Kavita is scanned and the update is recorded and announced.

One engine serves both library types (the `libraries` table decides: type novel / fanfic with an intake_path):

* novel   `<intake>/<Series>/*.epub`                          -> `<library>/<Series>/*.epub`
* fanfic  `<intake>/[<folder>/]*.html` (AO3 "Download -> HTML", as saved by AO3-track-reader-V2) are converted to
          a valid EPUB with the metadata read from the HTML and filed as `<library>/<Series or work>/[NN - ]<title>.epub`;
          ready-made `.epub` files (the tracker's own output) are filed like novels.

Rules shared by both:
* a folder (or a loose file) is only touched once nothing in it changed for `pipeline.settle_seconds` and no
  in-progress file (.part, .tmp, .crdownload, ...) is in it;
* files are written to `<name>.part` in the destination and renamed into place, so Kavita never sees a half file;
* the destination folder of a series Kavita already knows is reused; the same file name is overwritten, the old
  file kept in the trash (restorable);
* converted HTML originals are kept in `<intake>/.converted/`; files that cannot be used go to `<intake>/.failed/`;
* new series -> library scan, existing -> series scan; the update (media "novel") is recorded and a notification
  queued on the library's topic. Nothing is touched when no intake folder has anything ready (no API call).
"""
from __future__ import annotations

import asyncio
import logging
import errno
import os
import shutil
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import ao3
from .config import LibraryRule, PipelineConfig, load_config
from .matching import KavitaIndex, KSeries
from .moves import to_trash, unique_in
from .scans import ScanCoordinator
from .store import PipelineStore

log = logging.getLogger(__name__)
PART = ".part"
TEMP_SUFFIXES = (".part", ".tmp", ".temp", ".crdownload", ".download", ".partial", ".mmtmp")
EPUB, HTML = ".epub", (".html", ".htm")
SKIP_DIRS = {".converted", ".failed", "@eaDir", "#recycle"}


def is_temp(path: Path) -> bool:
    return path.name.lower().endswith(TEMP_SUFFIXES) or path.name.startswith(".")


@dataclass
class Source:
    path: Path
    kind: str                       # epub | html
    group: str                      # the folder it came from ("" for a loose file)
    mtime: float = 0.0


@dataclass
class Unit:
    """A folder (or one loose file) that is ready to be filed."""
    library: LibraryRule
    name: str
    folder: Path | None
    sources: list[Source] = field(default_factory=list)


@dataclass
class Filing:
    """What lands in one destination folder: several sources can belong to one series."""
    series: str
    folder: str                                          # destination folder name
    files: list[tuple[Source, str, bytes | None]] = field(default_factory=list)   # (source, file name, converted)


@dataclass
class IntakeScan:
    ready: list[Unit] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    folders_seen: int = 0


def scan_inbox(lib: LibraryRule, settle: float, now: float) -> IntakeScan:
    """Blocking, scandir only. Ready = has usable files and the newest change is `settle` seconds old."""
    out = IntakeScan()
    root = lib.intake_path
    if root is None or not root.is_dir():
        return out
    wanted = (EPUB,) if lib.type == "novel" else (EPUB, *HTML)
    for entry in sorted(os.scandir(root), key=lambda e: e.name.casefold()):
        path = Path(entry.path)
        if entry.name in SKIP_DIRS or entry.name.startswith("."):
            continue
        if entry.is_dir(follow_symlinks=False):
            out.folders_seen += 1
            files, newest, busy = [], entry.stat().st_mtime, False
            for dirpath, _dirs, names in os.walk(path):
                for n in names:
                    f = Path(dirpath, n)
                    try:
                        newest = max(newest, f.stat().st_mtime)
                    except OSError:
                        continue
                    if is_temp(f):
                        busy = True
                    elif Path(dirpath) == path and f.suffix.lower() in wanted:
                        files.append(Source(f, "epub" if f.suffix.lower() == EPUB else "html", entry.name,
                                            f.stat().st_mtime))
            if not files:
                continue
            if busy or now - newest < settle:
                out.waiting.append(entry.name)
                continue
            out.ready.append(Unit(lib, entry.name, path, sorted(files, key=lambda s: s.path.name.casefold())))
        elif lib.type == "fanfic" and entry.is_file() and path.suffix.lower() in wanted and not is_temp(path):
            out.folders_seen += 1
            mtime = entry.stat().st_mtime
            if now - mtime < settle:
                out.waiting.append(entry.name)
                continue
            out.ready.append(Unit(lib, path.stem, None,
                                  [Source(path, "epub" if path.suffix.lower() == EPUB else "html", "", mtime)]))
    return out


def looks_like_epub(path: Path) -> str | None:
    """None when the file is a usable EPUB, otherwise why not."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "META-INF/container.xml" not in names:
                return "no META-INF/container.xml: not an EPUB"
            if zf.testzip() is not None:
                return "the archive is damaged"
    except (zipfile.BadZipFile, OSError) as exc:
        return f"not a readable zip file ({exc})"
    return None


@dataclass
class Result:
    library: LibraryRule
    series: str
    dest: Path
    is_new: bool
    names: list[str]
    replaced: list[str]
    existing: KSeries | None
    moves: list[dict]
    converted: int
    update_id: int | None = None


class IntakeEngine:
    def __init__(self, deps, *, clock: Callable[[], float] = time.time):
        self.d = deps
        self.store = PipelineStore(deps.sessionmaker)
        self.clock = clock

    async def has_ready(self) -> bool:
        """True when some intake folder has a settled file (a DB read and scandir; no API call)."""
        cfg, libs = await self._libraries()
        return any(s.ready for s in await self._scan(cfg, libs))

    # ------------------------------------------------------------------ scan
    async def _libraries(self) -> tuple[PipelineConfig, list[LibraryRule]]:
        cfg = await load_config(self.d.settings, self.d.sessionmaker, self.d.data_dir)
        libs = [l for l in cfg.libraries if l.type in ("novel", "fanfic") and l.intake_path is not None]
        return cfg, libs

    async def _scan(self, cfg: PipelineConfig, libs: list[LibraryRule]) -> list[IntakeScan]:
        now = self.clock()
        return [await asyncio.to_thread(scan_inbox, l, cfg.settle_seconds, now) for l in libs]

    # ------------------------------------------------------------------ run
    async def run(self, *, dry_run: bool = False) -> dict:
        cfg, libs = await self._libraries()
        scans = await self._scan(cfg, libs)
        waiting = [n for s in scans for n in s.waiting]
        units = [u for s in scans for u in s.ready]
        if not units:
            return {"idle": True, "moved": 0, "waiting": waiting, "libraries": len(libs),
                    "message": f"idle: {len(libs)} intake folder(s)" + (f", {len(waiting)} still changing"
                                                                          if waiting else "")}
        if dry_run:
            return await self.preview(cfg=cfg, scans=scans)
        index = KavitaIndex([KSeries.from_dto(x) for x in await self.d.kavita.all_series()])
        out = {"moved": 0, "new": 0, "files": 0, "converted": 0, "waiting": waiting, "errors": [], "scans": [],
               "titles": []}
        results: list[Result] = []
        for unit in units:
            try:
                results += await self._file_unit(unit, cfg, index, out)
            except Exception as exc:  # noqa: BLE001 - one folder never stops the run
                log.exception("Intake failed for %s", unit.name)
                out["errors"].append(f"{unit.name}: {exc}")
        if results:
            out["scans"] = await self._scan_kavita(results, cfg, index)
            await self._link_and_notify(results, cfg)
            if self.d.on_followup:
                self.d.on_followup()
            if self.d.on_outbox:
                self.d.on_outbox()
        out["moved"] = len(results)
        out["new"] = sum(r.is_new for r in results)
        out["files"] = sum(len(r.names) for r in results)
        out["converted"] = sum(r.converted for r in results)
        out["titles"] = [r.series for r in results]
        out["message"] = (f"{out['files']} file(s) filed for {len(results)} series ({out['new']} new, "
                          f"{out['converted']} converted), {len(waiting)} waiting, {len(out['errors'])} error(s)")
        return out

    async def preview(self, *, cfg: PipelineConfig | None = None, scans: list[IntakeScan] | None = None) -> dict:
        """What the next intake run would file and convert. Reads files, changes nothing, makes no API call
        except reading Kavita's series list to know which series exist."""
        if cfg is None:
            cfg, libs = await self._libraries()
            scans = await self._scan(cfg, libs)
        units = [u for s in scans for u in s.ready]
        index = None
        if units and self.d.kavita.configured:
            try:
                index = KavitaIndex([KSeries.from_dto(x) for x in await self.d.kavita.all_series()])
            except Exception as exc:  # noqa: BLE001
                log.warning("Intake preview without Kavita's series list: %s", exc)
        items = []
        for unit in units:
            try:
                filings, bad = await self._plan(unit, index)
            except Exception as exc:  # noqa: BLE001
                items.append({"library": unit.library.name, "folder": unit.name, "action": "skip",
                              "reason": str(exc), "files": []})
                continue
            for f in filings:
                dest = unit.library.path / self._dest_name(unit.library, f, index)
                existing = self._existing(unit.library, f, index)
                items.append({"library": unit.library.name, "folder": unit.name, "action": "move",
                              "title": f.series, "destination": str(dest), "new_series": existing is None,
                              "files": [n for _s, n, _b in f.files],
                              "converted": [n for s, n, _b in f.files if s.kind == "html"],
                              "replaced": [n for _s, n, _b in f.files if (dest / n).exists()]})
            for src, why in bad:
                items.append({"library": unit.library.name, "folder": unit.name, "action": "skip",
                              "reason": f"{src.path.name}: {why}", "files": [src.path.name]})
        for name in [n for s in scans for n in s.waiting]:
            items.append({"library": None, "folder": name, "action": "wait", "files": [],
                          "reason": f"still changing (less than {cfg.settle_seconds}s old)"})
        moves = [i for i in items if i["action"] == "move"]
        return {"dry_run": True, "items": items, "would_move": len(moves),
                "would_skip": len([i for i in items if i["action"] == "skip"]),
                "waiting": len([i for i in items if i["action"] == "wait"]), "idle": not moves,
                "message": f"{len(moves)} would be filed"}

    # ------------------------------------------------------------------ planning
    @staticmethod
    def _existing(lib: LibraryRule, f: Filing, index: KavitaIndex | None) -> KSeries | None:
        if index is None or lib.kavita_library_id is None:
            return None
        return index.find(lib.kavita_library_id, f.series, folder_name=f.folder)

    def _dest_name(self, lib: LibraryRule, f: Filing, index: KavitaIndex | None) -> str:
        existing = self._existing(lib, f, index)
        return existing.folder_name if existing and existing.folder_name else f.folder

    async def _plan(self, unit: Unit, index: KavitaIndex | None) -> tuple[list[Filing], list[tuple[Source, str]]]:
        """Group the unit's files by destination series. Returns (filings, [(unusable source, reason)])."""
        filings: dict[str, Filing] = {}
        bad: list[tuple[Source, str]] = []
        fallback = ao3.safe_name(unit.name, "Unnamed")
        for src in unit.sources:
            if src.kind == "epub":
                why = await asyncio.to_thread(looks_like_epub, src.path)
                if why:
                    bad.append((src, why))
                    continue
                series, folder, name, data = unit.name, fallback, src.path.name, None
            else:
                try:
                    raw = await asyncio.to_thread(src.path.read_bytes)
                    work, data = await asyncio.to_thread(ao3.convert_html, raw)
                except (ao3.Ao3Error, OSError) as exc:
                    bad.append((src, str(exc)))
                    continue
                target = ao3.book_path(Path("."), work, fallback=src.path.stem)
                series = work.series[0] if work.series else work.title
                folder, name = target.parent.name, target.name
            key = folder.casefold()
            filings.setdefault(key, Filing(series, folder)).files.append((src, name, data))
        return list(filings.values()), bad

    # ------------------------------------------------------------------ filing
    async def _file_unit(self, unit: Unit, cfg: PipelineConfig, index: KavitaIndex, out: dict) -> list[Result]:
        lib = unit.library
        filings, bad = await self._plan(unit, index)
        for src, why in bad:
            await asyncio.to_thread(self._quarantine, lib, src.path)
            out["errors"].append(f"{src.path.name}: {why} (moved to .failed)")
        results = []
        for f in filings:
            existing = self._existing(lib, f, index)
            dest = lib.path / (existing.folder_name if existing and existing.folder_name else f.folder)
            names, replaced, moves, converted = [], [], [], 0
            for src, name, data in f.files:
                target = dest / name
                backup = []
                try:
                    res = await asyncio.to_thread(self._write, src, target, data, backup, cfg)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Could not file %s", src.path)
                    out["errors"].append(f"{src.path.name}: {exc}")
                    continue
                names.append(name)
                if res["overwritten"]:
                    replaced.append(name)
                if data is not None:
                    converted += 1
                    await asyncio.to_thread(self._archive_original, lib, src.path)
                else:
                    entry = {"kind": "move", "label": Path(name).stem, "src": str(src.path), "dst": str(target),
                             "size": res["size"], "trash_id": None}
                    if backup:
                        path, size = backup[0]
                        entry["trash_id"] = await self.store.add_trash(
                            original=target, trash_path=path, size=size, series_id=existing.id if existing else None,
                            series_name=f.series, library_id=lib.kavita_library_id, reason="overwritten by intake")
                    moves.append(entry)
                if data is not None and backup:
                    path, size = backup[0]
                    await self.store.add_trash(original=target, trash_path=path, size=size,
                                               series_id=existing.id if existing else None, series_name=f.series,
                                               library_id=lib.kavita_library_id, reason="overwritten by intake")
            if not names:
                continue
            log.info("Intake: %d file(s) of %s -> %s (%s)", len(names), f.series, dest,
                     "existing" if existing else "new series")
            res_ = Result(lib, f.series, dest, existing is None, names, replaced, existing, moves, converted)
            kinds = {s.kind for s, *_ in f.files}
            res_.update_id = await self.store.add_update(
                library_id=lib.id, title=f.series, media="novel", is_new=existing is None,
                chapters=[Path(n).stem for n in names], source="ao3" if "html" in kinds else "epub",
                kavita_series_id=existing.id if existing else None, destination=str(dest),
                replaced=[Path(n).stem for n in replaced], moves=moves)
            results.append(res_)
        if unit.folder is not None:
            await asyncio.to_thread(self._rmdir_if_empty, unit.folder)
        return results

    @staticmethod
    def _write(src: Source, target: Path, data: bytes | None, backup: list, cfg: PipelineConfig) -> dict:
        """Blocking. `<name>.part` in the destination, then an atomic rename; the source is removed last."""
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + PART)
        size = 0
        try:
            if data is not None:
                with open(part, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                size = len(data)
            else:
                size = src.path.stat().st_size
                try:
                    os.rename(src.path, part)
                except OSError as exc:      # EXDEV: another mount, even when st_dev matches
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.copy2(src.path, part)
                    if part.stat().st_size != size:
                        raise OSError(f"copy of {src.path.name} is {part.stat().st_size} bytes, expected {size}")
            overwritten = target.exists()
            if overwritten:
                backup.append(to_trash(target, cfg.data_dir, copy=True))
            os.replace(part, target)
        except BaseException:
            if data is None and not src.path.exists() and part.exists():
                os.rename(part, src.path)         # same-device rename: put the source back
            else:
                part.unlink(missing_ok=True)
            raise
        if data is None and src.path.exists():
            src.path.unlink(missing_ok=True)
        return {"size": size, "overwritten": overwritten}

    @staticmethod
    def _archive_original(lib: LibraryRule, path: Path) -> None:
        """A converted HTML file is kept (the epub is derived data); it leaves the intake folder."""
        folder = lib.intake_path / ".converted"
        folder.mkdir(exist_ok=True)
        shutil.move(str(path), unique_in(folder, path.name))

    @staticmethod
    def _quarantine(lib: LibraryRule, path: Path) -> None:
        folder = lib.intake_path / ".failed"
        folder.mkdir(exist_ok=True)
        shutil.move(str(path), unique_in(folder, path.name))

    @staticmethod
    def _rmdir_if_empty(folder: Path) -> None:
        try:
            folder.rmdir()
        except OSError:
            pass             # something else is in there: left for whoever put it there

    # ------------------------------------------------------------------ scan + notify
    async def _scan_kavita(self, results: list[Result], cfg: PipelineConfig, index: KavitaIndex) -> list[str]:
        sizes: dict[int, int] = {}
        for s in index.series:
            sizes[s.library_id] = sizes.get(s.library_id, 0) + 1
        coord = ScanCoordinator(self.d.kavita, sleep=self.d.sleep, scan_delay=cfg.scan_delay, bulk_enabled=False,
                                library_sizes=sizes, poll_interval=cfg.scan_poll_interval,
                                wait_timeout=cfg.scan_wait_timeout)
        for r in results:
            if r.library.kavita_library_id is None:
                continue
            if r.is_new or r.existing is None:
                coord.request_library(r.library.kavita_library_id, "new novel")
            else:
                coord.request_series(r.existing.library_id, r.existing.id, r.series)
        return await coord.flush()

    async def _link_and_notify(self, results: list[Result], cfg: PipelineConfig) -> None:
        """A new series needs a moment to show up in Kavita; its id gives the notification a cover."""
        pending = [r for r in results if r.existing is None and r.library.kavita_library_id is not None]
        for attempt in range(3):
            if not pending:
                break
            self.d.kavita.cache.invalidate("kavita:series")
            fresh = KavitaIndex([KSeries.from_dto(x) for x in await self.d.kavita.all_series()])
            for r in list(pending):
                found = fresh.find(r.library.kavita_library_id, r.series, folder_name=r.dest.name)
                if found:
                    r.existing = found
                    if r.update_id:
                        await self.store.set_kavita_series(r.update_id, found.id)
                    pending.remove(r)
            if pending and attempt < 2:
                await self.d.sleep(5)
        for r in results:
            await self.d.outbox.enqueue_update(
                title=r.series, is_new=r.is_new, category=r.library.label, chapters=[Path(n).stem for n in r.names],
                suwayomi_id=None, replaced=[Path(n).stem for n in r.replaced], duplicates=[], media="novel",
                topic=r.library.notify_topic, kavita_series_id=r.existing.id if r.existing else None)
