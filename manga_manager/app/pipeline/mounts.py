"""Which mount a folder lives on. Two bind mounts of one share (for example /suwayomi/downloads and /manga, both
from the same NFS export) report the same st_dev, yet rename() between them fails with EXDEV, so every chapter is
copied. /proc/self/mountinfo tells them apart."""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

LAYOUT_HINT = ("Mount the parent share once (for example /mnt/nas/books:/nas) and keep the Suwayomi downloads and the "
               "libraries below it; then moves are instant renames instead of copies over the network.")


def _unescape(field: str) -> str:
    return field.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def read_mountinfo(text: str | None = None) -> list[tuple[int, str, str]]:
    """[(mount id, mount point, fs type)] from /proc/self/mountinfo (empty where it does not exist)."""
    if text is None:
        try:
            text = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return []
    out = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        parts = left.split()
        if not sep or len(parts) < 5:
            continue
        try:
            out.append((int(parts[0]), _unescape(parts[4]), right.split()[0]))
        except (ValueError, IndexError):
            continue
    return out


def mount_of(path: str | os.PathLike, mounts: list[tuple[int, str, str]] | None = None) -> tuple[int, str, str] | None:
    """The mount (id, point, fstype) a path is on: the longest mount point that is a prefix; later entries win a tie
    (a mount stacked over another one)."""
    mounts = read_mountinfo() if mounts is None else mounts
    real = os.path.realpath(path)
    best = None
    for m in mounts:
        point = m[1]
        if real == point or real.startswith(point.rstrip("/") + "/"):
            if best is None or len(point) >= len(best[1]):
                best = m
    return best


def different_mounts(a: str | os.PathLike, b: str | os.PathLike,
                     mounts: list[tuple[int, str, str]] | None = None) -> bool | None:
    """True when a rename from a to b would cross a mount boundary. None when it cannot be told."""
    mounts = read_mountinfo() if mounts is None else mounts
    ma, mb = mount_of(a, mounts), mount_of(b, mounts)
    if ma is not None and mb is not None and ma[0] != mb[0]:
        return True
    try:
        return os.stat(a).st_dev != os.stat(b).st_dev
    except OSError:
        return None


_warned: set[tuple[str, str]] = set()


def warn_layout(downloads: Path, libraries: list[tuple[str, Path]]) -> list[str]:
    """Log (once per pair and process) every library that sits on another mount than the downloads folder.
    Returns the messages (also for the caller to show)."""
    msgs = []
    mounts = read_mountinfo()
    for name, path in libraries:
        try:
            if not downloads.exists() or not path.exists():
                continue
            diff = different_mounts(downloads, path, mounts)
        except OSError:
            continue
        if diff:
            md, ml = mount_of(downloads, mounts), mount_of(path, mounts)
            msg = (f"Library {name!r} ({path}) is on another mount than the downloads ({downloads}): "
                   f"{ml[1] if ml else '?'} vs {md[1] if md else '?'}"
                   f"{' (' + ml[2] + ')' if ml and md and ml[2] == md[2] else ''}. Moves cannot rename, "
                   f"every chapter is copied. {LAYOUT_HINT}")
            msgs.append(msg)
            if (str(downloads), str(path)) not in _warned:
                _warned.add((str(downloads), str(path)))
                log.warning(msg)
    return msgs
