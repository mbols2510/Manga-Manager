"""Idle fast-path: find manga folders with finished downloads using os.scandir only, before any API call.

3.x walked every manga folder recursively (rglob + stat) each run. Here one scandir per source and per manga
folder is enough, and a folder whose directory mtime has not changed and that already settled is served from a
cache. Folders that were evaluated and skipped (unknown manga, pending alias, ...) are remembered and not looked
at again until they change or `recheck_seconds` has passed, so a permanently skipped folder does not keep the
pipeline from being idle.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class FolderInfo:
    path: Path
    source: str
    newest: float                                    # newest mtime of the folder or anything directly in it
    files: list[tuple[str, float]] = field(default_factory=list)   # (name, mtime) of archives
    signature: tuple = ()

    @property
    def name(self) -> str:
        return self.path.name


@dataclass
class ScanResult:
    ready: list[FolderInfo] = field(default_factory=list)     # at least one finished archive, folder is quiet
    waiting: list[FolderInfo] = field(default_factory=list)   # still being written to (wait_for_whole_manga)
    folders_seen: int = 0
    cache_hits: int = 0
    skipped_remembered: int = 0

    @property
    def idle(self) -> bool:
        return not self.ready


class DownloadScanner:
    def __init__(self, root: Path, extensions: tuple[str, ...], settle_seconds: int, wait_for_whole_manga: bool,
                 recheck_seconds: int = 3600, clock: Callable[[], float] = time.time):
        self.root, self.extensions = root, tuple(extensions)
        self.settle, self.wait_whole = settle_seconds, wait_for_whole_manga
        self.recheck, self.clock = recheck_seconds, clock
        self._cache: dict[Path, tuple[int, FolderInfo]] = {}
        self._skipped: dict[Path, tuple[tuple, float]] = {}

    def configure(self, root: Path, extensions: tuple[str, ...], settle: int, wait_whole: bool, recheck: int) -> None:
        self.root, self.extensions, self.settle, self.wait_whole, self.recheck = root, tuple(extensions), settle, \
            wait_whole, recheck

    def mark_skipped(self, folder: FolderInfo) -> None:
        self._skipped[folder.path] = (folder.signature, self.clock() + self.recheck)

    def reset_skips(self) -> None:
        self._skipped.clear()

    def forget(self, path: Path) -> None:
        self._skipped.pop(path, None)
        self._cache.pop(path, None)

    def _read(self, source: str, path: Path, dir_mtime_ns: int) -> FolderInfo:
        newest = dir_mtime_ns / 1e9
        files: list[tuple[str, float]] = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    mtime = e.stat().st_mtime
                    newest = max(newest, mtime)       # subfolder mtimes count: page folders of a running download
                    if e.is_file() and os.path.splitext(e.name)[1].lower() in self.extensions:
                        files.append((e.name, mtime))
                except OSError:                       # removed while we looked
                    continue
        files.sort()
        signature = (dir_mtime_ns, tuple(files))
        return FolderInfo(path, source, newest, files, signature)

    def scan(self, include_skipped: bool = False) -> ScanResult:
        res = ScanResult()
        if not self.root.is_dir():
            raise FileNotFoundError(f"Download folder {self.root} does not exist (check the volume mount)")
        now = self.clock()
        live: set[Path] = set()
        with os.scandir(self.root) as sources:
            for src in sorted((e for e in sources if e.is_dir()), key=lambda e: e.name):
                with os.scandir(src.path) as mangas:
                    for m in sorted((e for e in mangas if e.is_dir()), key=lambda e: e.name):
                        path = Path(m.path)
                        live.add(path)
                        res.folders_seen += 1
                        try:
                            mtime_ns = m.stat().st_mtime_ns
                        except OSError:
                            continue
                        cached = self._cache.get(path)
                        if cached and cached[0] == mtime_ns and now - cached[1].newest >= self.settle:
                            info = cached[1]
                            res.cache_hits += 1
                        else:
                            try:
                                info = self._read(src.name, path, mtime_ns)
                            except OSError:
                                continue
                            self._cache[path] = (mtime_ns, info)
                        if not info.files:
                            continue
                        skip = self._skipped.get(path)
                        if skip and not include_skipped:
                            if skip[0] == info.signature and now < skip[1]:
                                res.skipped_remembered += 1
                                continue
                            del self._skipped[path]
                        if self.wait_whole and now - info.newest < self.settle:
                            res.waiting.append(info)
                        elif any(now - mtime >= self.settle for _, mtime in info.files):
                            res.ready.append(info)
        for gone in set(self._cache) - live:
            self._cache.pop(gone, None)
            self._skipped.pop(gone, None)
        return res

    def ready_names(self, info: FolderInfo, ignore_settle: bool = False) -> list[Path]:
        """Archives of the folder that finished downloading (untouched for settle_seconds)."""
        cutoff = self.clock() - (0 if ignore_settle else self.settle)
        return [info.path / n for n, mtime in info.files if ignore_settle or mtime <= cutoff]
