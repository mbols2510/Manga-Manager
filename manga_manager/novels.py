"""Light novels (3.6.0, work in progress): file epub files into their own Kavita libraries.

Another app downloads the epubs and drops them in one input folder per library:

    <input>/<Series>/<file>.epub  ->  <Kavita library folder>/<Series>/<file>.epub

Novels have no aliases and no Suwayomi cover: the series name is the folder name and Kavita makes the cover
from the epub. A folder is only touched once nothing in it has changed for `paths.settle_seconds`.
"""
from __future__ import annotations

import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, NovelLibrary
from .kavita import KavitaClient, KavitaIndex, KavitaSeries
from .kavita_scans import ScanCoordinator

log = logging.getLogger(__name__)
EPUB = ".epub"


@dataclass
class NovelUpdate:
    title: str
    library: NovelLibrary
    files: list[str]                       # file names moved
    destination: Path
    is_new: bool
    replaced: list[str] = field(default_factory=list)   # same file name was already there (overwritten)
    kavita_series: KavitaSeries | None = None
    history_id: int | None = None

    @property
    def chapters(self) -> list[str]:
        """Shown like chapters on the dashboard: the file names without .epub."""
        return [Path(f).stem for f in self.files]

    @property
    def replaced_chapters(self) -> list[str]:
        return [Path(f).stem for f in self.replaced]


def safe_name(name: str) -> str:
    """A folder name that is safe on the library volume (no path separators or reserved characters)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name).strip(" .")
    return re.sub(r"\s+", " ", cleaned)


class NovelMover:
    def __init__(self, cfg: Config, kavita: KavitaClient, history, notifier, sleep=time.sleep, now=time.time):
        self.cfg, self.kavita, self.history, self.notifier = cfg, kavita, history, notifier
        self.sleep, self.now = sleep, now

    def run(self, errors: list[str] | None = None) -> list[NovelUpdate]:
        """One pass over every novel library. Returns what was moved."""
        errors = errors if errors is not None else []
        if not self.cfg.novels_enabled or not self.cfg.novel_libraries:
            return []
        updates: list[NovelUpdate] = []
        index = None
        for lib in self.cfg.novel_libraries:
            if not lib.input_dir.is_dir():
                log.warning("Novel input folder %s (%s) does not exist (check the volume mount)", lib.input_dir, lib.label)
                continue
            for series_dir in sorted(p for p in lib.input_dir.iterdir() if p.is_dir()):
                try:
                    if index is None:
                        index = KavitaIndex(self.kavita.all_series())
                    item = self._move_series(lib, series_dir, index)
                except Exception as exc:  # keep going with the other series
                    log.exception("Failed to process novel folder %s", series_dir)
                    errors.append(f"{series_dir.name}: {exc}")
                    continue
                if item:
                    updates.append(item)
        if updates:
            self._scan(updates, index)
            self._record_and_notify(updates)
        self._link_series()
        return updates

    def _link_series(self) -> None:
        """Give earlier novel updates their Kavita series once Kavita has it (the dashboard shows its cover)."""
        try:
            missing = self.history.novel_updates_without_series()
            if not missing:
                return
            index = KavitaIndex(self.kavita.all_series())
            for row in missing:
                folder = Path(row["destination"]).name if row.get("destination") else None
                found = index.find(row["kavita_library_id"], row["title"], folder_name=folder)
                if found:
                    self.history.set_kavita_series(row["id"], found.id)
        except Exception as exc:   # only the cover and link are missing until the next run
            log.warning("Could not link novel updates to their Kavita series: %s", exc)

    def _ready_files(self, series_dir: Path) -> list[Path] | None:
        """The epub files of the folder, or None while anything in it is still being written."""
        files, newest = [], 0.0
        for f in series_dir.rglob("*"):
            if f.is_file():
                newest = max(newest, f.stat().st_mtime)
                if f.suffix.lower() == EPUB and f.parent == series_dir:
                    files.append(f)
        if not files:
            return []
        if self.now() - newest < self.cfg.settle_seconds:
            log.info("Novel folder %s is still changing, waiting", series_dir.name)
            return None
        return sorted(files, key=lambda p: p.name)

    def _move_series(self, lib: NovelLibrary, series_dir: Path, index: KavitaIndex) -> NovelUpdate | None:
        files = self._ready_files(series_dir)
        if not files:
            return None
        title = series_dir.name
        folder = safe_name(title) or "Unnamed"
        existing = index.find(lib.kavita_library_id, title, folder_name=folder)
        destination = lib.path / (existing.folder_name if existing and existing.folder_name else folder)
        replaced = [f.name for f in files if (destination / f.name).exists()]
        if self.cfg.dry_run:
            log.info("[dry-run] would move %d epub(s) of %s into %s", len(files), title, destination)
            return None
        destination.mkdir(parents=True, exist_ok=True)
        for f in files:
            tmp = destination / (f.name + ".part")
            shutil.move(str(f), tmp)
            tmp.replace(destination / f.name)       # same-volume rename: Kavita never sees half a file
        try:
            series_dir.rmdir()
        except OSError:
            pass                                   # other files are left for the downloader
        log.info("Moved %d epub(s) of %s into %s (%s)", len(files), title, destination,
                 "new series" if existing is None else "existing series")
        return NovelUpdate(title=title, library=lib, files=[f.name for f in files], destination=destination,
                           is_new=existing is None, replaced=replaced, kavita_series=existing)

    def _scan(self, updates: list[NovelUpdate], index: KavitaIndex) -> None:
        sizes: dict[int, int] = {}
        for s in index.series:
            sizes[s.library_id] = sizes.get(s.library_id, 0) + 1
        coord = ScanCoordinator(
            self.kavita, sleep=self.sleep, scan_delay=self.cfg.scan_delay, bulk_enabled=False,
            bulk_threshold=self.cfg.scan_bulk_threshold, library_sizes=sizes,
            poll_interval=self.cfg.scan_poll_interval, wait_timeout=self.cfg.scan_wait_timeout,
            dry_run=self.cfg.dry_run)
        for u in updates:
            if u.is_new or u.kavita_series is None:
                coord.request_library(u.library.kavita_library_id, "new novel")
            else:
                coord.request_series(u.kavita_series.library_id, u.kavita_series.id, u.title)
        coord.flush()
        for attempt in range(3):                # a new series can take a moment to show up; its cover is needed below
            fresh = KavitaIndex(self.kavita.all_series())
            for u in updates:
                if u.kavita_series is None:
                    u.kavita_series = fresh.find(u.library.kavita_library_id, u.title, folder_name=u.destination.name)
            if attempt == 2 or self.cfg.dry_run or all(u.kavita_series for u in updates):
                break
            self.sleep(5)

    def _record_and_notify(self, updates: list[NovelUpdate]) -> None:
        for u in updates:
            s = u.kavita_series
            try:
                u.history_id = self.history.add_update(
                    title=u.title, category=u.library.label, is_new=u.is_new, chapters=u.chapters, source="epub",
                    kavita_series_id=s.id if s else None, kavita_library_id=u.library.kavita_library_id,
                    replaced=u.replaced_chapters, destination=str(u.destination), media="novel")
            except Exception as exc:
                log.warning("Could not record the novel update for %s: %s", u.title, exc)
        for u in updates:
            # the "id" the notifiers build the cover link from is the Kavita series (they use kcover/<id>.png)
            self.notifier.send(title=u.title, is_new=u.is_new, category=u.library.label, chapters=u.chapters,
                               replaced=u.replaced_chapters,
                               suwayomi_id=u.kavita_series.id if u.kavita_series else None)
