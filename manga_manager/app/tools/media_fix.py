"""Repair a CBZ that Kavita lists under "Media Issues": every page is re-saved as a real PNG.

Kavita rejects pages with an extension (or content) it cannot handle. The fix keeps `ComicInfo.xml` as it is, turns every
image page into PNG (name kept, extension `.png`, so the reading order is unchanged) and drops everything else
(Thumbs.db, text files, `__MACOSX` ...). Nothing is written in place: the result goes to a temp file next to the CBZ and is
swapped in by the caller (see `media_issues.py`), which keeps the original in the trash.

Blocking code: call it through asyncio.to_thread.
"""
from __future__ import annotations

import io
import logging
import re
import posixpath
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageFile

log = logging.getLogger(__name__)

COMICINFO = "comicinfo.xml"
# A page with one of these extensions is a page even when it cannot be read: repairing must not silently lose it.
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".apng", ".gif", ".webp", ".bmp", ".dib", ".tif", ".tiff",
                    ".avif", ".heic", ".heif", ".jxl", ".jp2", ".j2k", ".ico", ".tga", ".ppm", ".pgm", ".pbm"}
PNG_MODES = {"1", "L", "LA", "P", "RGB", "RGBA", "I;16"}
ARCHIVE_EXTENSIONS = {".cbz", ".zip"}


class RepairError(Exception):
    """The CBZ cannot be repaired (the original is left alone)."""


@dataclass
class RepairReport:
    converted: int = 0                 # pages re-saved as PNG
    kept: int = 0                      # pages that already were real PNGs, copied byte for byte
    dropped: list[str] = field(default_factory=list)       # non-image entries that were left out
    renamed: list[tuple[str, str]] = field(default_factory=list)   # (old name, new name) for converted pages
    comicinfo: bool = False

    @property
    def pages(self) -> int:
        return self.converted + self.kept

    def summary(self) -> str:
        bits = [f"{self.pages} page(s)", f"{self.converted} converted to PNG"]
        if self.dropped:
            bits.append(f"{len(self.dropped)} non-image file(s) dropped")
        return ", ".join(bits)


def is_comicinfo(name: str) -> bool:
    return posixpath.basename(name.replace("\\", "/")).lower() == COMICINFO


def _to_png(data: bytes) -> tuple[bytes, str | None]:
    """(PNG bytes, detected source format). Raises when `data` is not an image Pillow can read."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        img = Image.open(io.BytesIO(data))
        source = img.format
        if getattr(img, "n_frames", 1) > 1:
            img.seek(0)                                    # animated GIF/WebP/APNG: the first frame is the page
        img.load()
    if img.mode not in PNG_MODES:
        img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
    elif img.mode == "P" and "transparency" in img.info:
        img = img.convert("RGBA")
    out = io.BytesIO()
    img.save(out, "PNG", compress_level=6)
    return out.getvalue(), source


def _png_name(name: str, taken: set[str]) -> str:
    folder, base = posixpath.split(name.replace("\\", "/"))
    stem = posixpath.splitext(base)[0]
    candidate = posixpath.join(folder, f"{stem}.png")
    n = 1
    while candidate.lower() in taken:
        candidate = posixpath.join(folder, f"{stem}__{n}.png")
        n += 1
    return candidate


def repair_cbz(src: Path, dst: Path) -> RepairReport:
    """Write the repaired copy of `src` to `dst`. Raises RepairError (and leaves no `dst`) when it cannot be done:
    not a zip, an image page that cannot be decoded, or no page left at all."""
    report = RepairReport()
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    try:
        with zipfile.ZipFile(src) as zin:
            entries = [i for i in zin.infolist() if not i.is_dir()]
            taken: set[str] = {i.filename.lower() for i in entries if is_comicinfo(i.filename)}
            plan: list[tuple[zipfile.ZipInfo, str]] = []
            for info in sorted(entries, key=lambda i: i.filename):
                name = info.filename.replace("\\", "/")
                if is_comicinfo(name):
                    plan.append((info, "comicinfo"))
                    continue
                if name.startswith("__MACOSX/") or posixpath.basename(name).startswith("._"):
                    report.dropped.append(name)
                    continue
                plan.append((info, "page"))
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_STORED) as zout:
                for info, kind in plan:
                    name = info.filename.replace("\\", "/")
                    data = zin.read(info)
                    if kind == "comicinfo":
                        zout.writestr(zipfile.ZipInfo(name, date_time=info.date_time), data, zipfile.ZIP_DEFLATED)
                        report.comicinfo = True
                        continue
                    ext = posixpath.splitext(name)[1].lower()
                    try:
                        png, source = _to_png(data)
                    except Exception as exc:  # noqa: BLE001 - Pillow raises many different errors for bad data
                        if ext in IMAGE_EXTENSIONS:
                            raise RepairError(f"page {name} cannot be decoded: {re.sub(r' ?<_io[^>]*>', '', str(exc)).strip()}") from exc
                        report.dropped.append(name)
                        continue
                    if ext == ".png" and source == "PNG":
                        out_name = name
                        zout.writestr(zipfile.ZipInfo(out_name, date_time=info.date_time), data, zipfile.ZIP_STORED)
                        taken.add(out_name.lower())
                        report.kept += 1
                        continue
                    out_name = _png_name(name, taken)
                    taken.add(out_name.lower())
                    zout.writestr(zipfile.ZipInfo(out_name, date_time=info.date_time), png, zipfile.ZIP_STORED)
                    report.converted += 1
                    report.renamed.append((name, out_name))
        if report.pages == 0:
            raise RepairError("no image page left after the repair")
        check(dst, report)
    except RepairError:
        dst.unlink(missing_ok=True)
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        dst.unlink(missing_ok=True)
        raise RepairError(f"cannot read the archive: {exc}") from exc
    return report


def check(path: Path, report: RepairReport) -> None:
    """The repaired file must open as a zip with the expected pages and no unsupported entry."""
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            raise RepairError(f"repaired archive is corrupt at {bad}")
        pages = [i.filename for i in z.infolist() if not i.is_dir() and not is_comicinfo(i.filename)]
        if len(pages) != report.pages:
            raise RepairError(f"repaired archive has {len(pages)} page(s), expected {report.pages}")
        odd = [p for p in pages if posixpath.splitext(p)[1].lower() != ".png"]
        if odd:
            raise RepairError(f"repaired archive still holds non-PNG entries: {odd[:3]}")
