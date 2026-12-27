"""Covers: Suwayomi's own thumbnail files, used as they are (ported from 3.x)."""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))
_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif"}


def sniff_mime(head: bytes) -> str:
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return "application/octet-stream"


@dataclass
class Cover:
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
    def __init__(self, thumbnails: Path, suwayomi=None):
        self.thumbnails = thumbnails
        self.suwayomi = suwayomi

    def find(self, manga_id: int) -> Cover | None:
        if not self.thumbnails.is_dir():
            return None
        for candidate in self.thumbnails.glob(f"{manga_id}.*"):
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

    async def fetch(self, manga_id: int) -> Cover | None:
        if self.suwayomi is None:
            return None
        raw = await self.suwayomi.download_thumbnail(manga_id)
        if not raw:
            return None
        mime = sniff_mime(raw[:16])
        return Cover(mime, data=raw) if mime != "application/octet-stream" else None

    async def get(self, manga_id: int) -> Cover | None:
        return self.find(manga_id) or await self.fetch(manga_id)

    async def write_cover_file(self, manga_id: int, series_folder: Path, file_name: str = "cover.png") -> bool:
        """Place cover.<ext> in the series folder (only if none of cover.* exists yet)."""
        cover = await self.get(manga_id)
        if cover is None or not series_folder.is_dir():
            return False
        stem = Path(file_name).stem
        if any(p.is_file() and p.stem.lower() == stem.lower() for p in series_folder.iterdir()):
            return False
        dest = series_folder / (stem + cover.suffix)
        try:
            if cover.path is not None:
                shutil.copyfile(cover.path, dest)
            else:
                dest.write_bytes(cover.read())
            return True
        except OSError as exc:
            log.warning("Could not write %s: %s", dest, exc)
            return False
