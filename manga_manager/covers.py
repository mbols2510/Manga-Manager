"""Covers: read Suwayomi's own thumbnail files, as they are.

Nothing is converted, copied or cached any more (before 3.6.0 every thumbnail became a PNG in
<data>/thumbnails and optionally a second copy in a thumbnail-export folder). The dashboard, the ntfy
icon, the Discord card, the optional cover.png file and the Kavita cover upload all use the file in
Suwayomi's thumbnails folder. Only when that file is missing is the image asked from Suwayomi's API,
and that answer is used straight away and not stored.
"""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from .suwayomi import SuwayomiClient

log = logging.getLogger(__name__)

_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))
_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}


def sniff_mime(head: bytes) -> str:
    """Image type from the first bytes of a file (Suwayomi's file extension is not always right)."""
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


@dataclass
class Cover:
    """One cover: a file on disk (path) or, when Suwayomi had to be asked, the bytes."""
    mime: str
    path: Path | None = None
    data: bytes | None = None

    @property
    def suffix(self) -> str:
        return _SUFFIX.get(self.mime, ".img")

    @property
    def mtime(self) -> float:
        return self.path.stat().st_mtime if self.path else 0.0

    def read(self) -> bytes:
        return self.data if self.data is not None else self.path.read_bytes()


class CoverStore:
    def __init__(self, suwayomi_thumbnails: Path, suwayomi: SuwayomiClient | None = None, dry_run: bool = False):
        self.suwayomi_thumbnails = suwayomi_thumbnails
        self.suwayomi = suwayomi
        self.dry_run = dry_run

    def find(self, manga_id: int) -> Cover | None:
        """The thumbnail file Suwayomi stored for this manga, or None."""
        if not self.suwayomi_thumbnails.is_dir():
            return None
        for candidate in self.suwayomi_thumbnails.glob(f"{manga_id}.*"):
            if candidate.is_file() and candidate.stem == str(manga_id):
                try:
                    with candidate.open("rb") as fh:
                        mime = sniff_mime(fh.read(16))
                except OSError as exc:
                    log.warning("Could not read %s: %s", candidate, exc)
                    continue
                if mime != "application/octet-stream":
                    return Cover(mime, path=candidate)
                log.warning("%s is not a known image type", candidate)
        return None

    def fetch(self, manga_id: int) -> Cover | None:
        """Suwayomi's own API, for a manga whose thumbnail file is missing. Not stored."""
        if self.suwayomi is None:
            return None
        raw = self.suwayomi.download_thumbnail(manga_id)
        if not raw:
            return None
        mime = sniff_mime(raw[:16])
        return Cover(mime, data=raw) if mime != "application/octet-stream" else None

    def get(self, manga_id: int) -> Cover | None:
        return self.find(manga_id) or self.fetch(manga_id)

    def write_cover_file(self, manga_id: int, series_folder: Path, file_name: str = "cover.png") -> bool:
        """Place cover.<ext> in the series folder (only if none of cover.* exists yet)."""
        cover = self.get(manga_id)
        if cover is None or not series_folder.is_dir():
            return False
        stem = Path(file_name).stem
        if any(p.is_file() and p.stem.lower() == stem.lower() for p in series_folder.iterdir()):
            return False
        dest = series_folder / (stem + cover.suffix)
        if self.dry_run:
            log.info("[dry-run] would write %s", dest)
            return True
        try:
            if cover.path is not None:
                shutil.copyfile(cover.path, dest)
            else:
                dest.write_bytes(cover.read())
            log.info("Wrote %s", dest)
            return True
        except OSError as exc:
            log.warning("Could not write %s: %s", dest, exc)
            return False
