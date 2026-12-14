"""Atomic file moves and trash handling (blocking; call through asyncio.to_thread).

A chapter is first copied (or renamed, on the same filesystem) to a temporary name inside the destination
folder and only then swapped into place with os.replace, so the old chapter is never missing and Kavita never
sees a half-written file (the temp name has no archive extension). The source is removed last.
"""
from __future__ import annotations

import errno
import os
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

TMP_SUFFIX = ".mmtmp"


@dataclass
class MoveResult:
    src: Path
    dst: Path
    size: int
    overwritten: bool = False


def tmp_name(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}{TMP_SUFFIX}")


def same_device(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def atomic_move(src: Path, dst: Path, backup: "callable | None" = None) -> MoveResult:
    """Move src to dst. `backup(dst)` is called (if dst exists) before it is replaced, to keep a copy of the old
    file; it must not remove it. Raises on failure with src untouched and no temp file left behind."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_name(dst)
    size = src.stat().st_size
    renamed = False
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
            shutil.copy2(src, tmp)
        if not renamed and tmp.stat().st_size != size:
            raise OSError(f"copy of {src.name} is {tmp.stat().st_size} bytes, expected {size}")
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
    return MoveResult(src, dst, size, overwritten)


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
