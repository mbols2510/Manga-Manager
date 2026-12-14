"""Atomic file moves and trash handling (blocking; call through asyncio.to_thread).

A chapter is first copied (or renamed, on the same filesystem) to a temporary name inside the destination
folder and only then swapped into place with os.replace, so the old chapter is never missing and Kavita never
sees a half-written file (the temp name has no archive extension). The source is removed last.
"""
from __future__ import annotations

import errno
import logging
import os
import shutil
import struct
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .comicinfo import copy_with_series, set_series_name

log = logging.getLogger(__name__)

TMP_SUFFIX = ".mmtmp"


@dataclass
class MoveResult:
    src: Path
    dst: Path
    size: int                       # bytes of the file as it now is in the destination
    overwritten: bool = False
    method: str = "rename"          # rename | copy | copy+align (one streaming pass: copy with the new series name)
    aligned: bool = False           # the series name was written while moving
    seconds: float = 0.0            # moving (rename, or copy incl. the rewrite)
    align_seconds: float = 0.0      # separate rewrite after a rename (0 for copy+align: it is part of `seconds`)
    bytes_copied: int = 0


@dataclass
class MoveStats:
    """Totals over the files of one batch, for the run summary and the logs. Thread-safe enough: updated under
    the GIL by `add` only."""
    files: int = 0
    renamed: int = 0
    copied: int = 0
    aligned: int = 0
    bytes_copied: int = 0
    move_seconds: float = 0.0       # summed over files (with several workers more than the wall time)
    align_seconds: float = 0.0
    wall_seconds: float = 0.0

    def add(self, r: MoveResult) -> None:
        self.files += 1
        self.renamed += r.method == "rename"
        self.copied += r.method != "rename"
        self.aligned += r.aligned
        self.bytes_copied += r.bytes_copied
        self.move_seconds += r.seconds
        self.align_seconds += r.align_seconds

    @property
    def copy_mb_s(self) -> float | None:
        """Copy throughput of one stream (bytes copied / seconds spent copying), None when nothing was copied."""
        return self.bytes_copied / 1e6 / self.move_seconds if self.bytes_copied and self.move_seconds else None

    def merge(self, other: "MoveStats") -> None:
        for f in ("files", "renamed", "copied", "aligned", "bytes_copied", "move_seconds", "align_seconds",
                  "wall_seconds"):
            setattr(self, f, getattr(self, f) + getattr(other, f))

    def as_dict(self) -> dict:
        mbs = self.copy_mb_s
        return {"files": self.files, "renamed": self.renamed, "copied": self.copied, "aligned": self.aligned,
                "copied_mb": round(self.bytes_copied / 1e6, 1), "copy_mb_s": round(mbs, 1) if mbs else None,
                "move_seconds": round(self.move_seconds, 2), "align_seconds": round(self.align_seconds, 2),
                "wall_seconds": round(self.wall_seconds, 2)}

    def describe(self) -> str:
        mbs = self.copy_mb_s
        bits = [f"{self.files} file(s): {self.renamed} renamed, {self.copied} copied"]
        if self.bytes_copied:
            bits.append(f"{self.bytes_copied / 1e6:.0f} MB at {mbs:.1f} MB/s per stream")
        bits.append(f"align {self.align_seconds:.1f}s" + (f" ({self.aligned} done while copying)" if self.aligned else ""))
        bits.append(f"{self.wall_seconds:.1f}s wall")
        return ", ".join(bits)


def tmp_name(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}{TMP_SUFFIX}")


def same_device(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def atomic_move(src: Path, dst: Path, backup: "callable | None" = None, series_name: str | None = None) -> MoveResult:
    """Move src to dst. `backup(dst)` is called (if dst exists) before it is replaced, to keep a copy of the old
    file; it must not remove it. Raises on failure with src untouched and no temp file left behind.

    `series_name`: ComicInfo <Series> the file must carry when it lands (a failure to write it is logged and the
    file lands unchanged). When the move has to copy (another mount) this is done in the same single pass, not
    as a second read of the copy; after a rename it is a rewrite of the temp file.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_name(dst)
    size = src.stat().st_size
    renamed = aligned = False
    t0 = time.monotonic()
    align_seconds = 0.0
    try:
        try:
            # st_dev alone is not enough: two bind mounts / volumes of one host filesystem share a st_dev but
            # rename() across them still fails with EXDEV (seen with the trash in /data and a library volume)
            os.rename(src, tmp)
            renamed = True
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
        if not renamed:
            if series_name:
                try:
                    aligned = copy_with_series(src, tmp, series_name)
                except (zipfile.BadZipFile, ElementTree.ParseError, OSError, struct.error) as exc:
                    log.warning("Could not set the series name while copying %s (%s); copying it unchanged",
                                src.name, exc)
                    tmp.unlink(missing_ok=True)
            if not aligned:
                shutil.copy2(src, tmp)
                if tmp.stat().st_size != size:
                    raise OSError(f"copy of {src.name} is {tmp.stat().st_size} bytes, expected {size}")
        seconds = time.monotonic() - t0
        if renamed and series_name:
            a0 = time.monotonic()
            aligned = set_series_name(tmp, series_name)
            align_seconds = time.monotonic() - a0
        overwritten = dst.exists()
        if overwritten and backup is not None:
            backup(dst)
        os.replace(tmp, dst)
    except BaseException:
        if renamed and tmp.exists() and not src.exists():
            os.rename(tmp, src)
        else:
            tmp.unlink(missing_ok=True)
        raise
    if not renamed:
        src.unlink(missing_ok=True)
    final = size if not aligned else dst.stat().st_size
    return MoveResult(src, dst, final, overwritten, "rename" if renamed else ("copy+align" if aligned else "copy"),
                      aligned, seconds, align_seconds, 0 if renamed else size)


def unique_in(folder: Path, name: str) -> Path:
    dest = folder / name
    i = 1
    stem, suffix = Path(name).stem, Path(name).suffix
    while dest.exists():
        dest = folder / f"{stem}__{i}{suffix}"
        i += 1
    return dest


def trash_batch(data_dir: Path) -> Path:
    batch = data_dir / "trash" / time.strftime("%Y%m%dT%H%M%S")
    batch.mkdir(parents=True, exist_ok=True)
    return batch


def to_trash(source: Path, data_dir: Path, *, copy: bool = False) -> tuple[Path, int]:
    """Move (or copy, for a backup of a file about to be overwritten) a file into the trash. -> (path, size)."""
    dest = unique_in(trash_batch(data_dir), source.name)
    size = source.stat().st_size
    if copy:
        try:
            os.link(source, dest)           # free on the same filesystem; the source is replaced, not edited
        except OSError:
            shutil.copy2(source, dest)
    else:
        shutil.move(str(source), dest)
    return dest, size
