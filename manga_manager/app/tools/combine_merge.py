"""Build one chapter archive out of its parts, verify it, and swap it in. Blocking; call via asyncio.to_thread.

Order of events (so that a crash leaves the library whole):
 1. every part is re-checked (signature unchanged since the preview, archive safe)
 2. the merged archive is written next to the parts under a temporary name Kavita ignores
 3. it is verified: zip CRCs, page count, page order by CRC against the parts, ComicInfo Number and PageCount
 4. it is linked into place under its final name (never overwriting an existing file)
 5. the parts go to the shared trash; if one cannot, everything is rolled back
"""
from __future__ import annotations

import logging
import os
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..pipeline.moves import TMP_SUFFIX, atomic_move, to_trash
from . import archive
from .combine_detect import Group, check_group, natural_key

log = logging.getLogger(__name__)
MAX_ENTRY_BYTES = 512 * 1024 * 1024
STORED_EXTS = archive.IMAGE_EXTS - {".bmp", ".tif", ".tiff"}   # already compressed; the rest is deflated


class CombineError(Exception):
    pass


@dataclass
class MergeResult:
    dest: Path
    pages: int
    size: int
    trashed: list[dict] = field(default_factory=list)   # {original, trash_path, size}


def page_entries(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """The images of an archive in reading order (natural order of their paths, as Kavita sorts them)."""
    pages = [i for i in zf.infolist() if not i.is_dir()
             and os.path.splitext(i.filename)[1].lower() in archive.IMAGE_EXTS
             and os.path.basename(i.filename).lower() != "comicinfo.xml"]
    return sorted(pages, key=lambda i: natural_key(i.filename.replace("\\", "/")))


def merged_comicinfo(parts_info: list[ET.Element | None], number: str, pages: int) -> bytes:
    """ComicInfo of the result: the first part's, with Number and PageCount rebuilt and the stale page list dropped."""
    root = next((r for r in parts_info if r is not None), None)
    root = ET.Element("ComicInfo") if root is None else root
    changes = {"Number": number, "PageCount": str(pages)}
    titles = {(r.findtext("Title") or "").strip() for r in parts_info if r is not None}
    if len(titles) > 1:
        changes["Title"] = ""        # "... (Part 1)" would be wrong for the whole chapter
    archive.apply_changes(root, changes)
    for el in root.findall("Pages"):
        root.remove(el)
    return archive.to_xml(root)


def merge(g: Group, root: str, data_dir: Path, *, trash: Callable[[Path, Path], tuple[Path, int]] = to_trash,
          progress: Callable[[str], None] | None = None) -> MergeResult:
    say = progress or (lambda _m: None)
    folder = Path(g.series_dir)
    dest = folder / g.dest_name
    # ---- 1. re-check
    for p in g.parts:
        try:
            st = os.stat(p.path)
        except OSError as e:
            raise CombineError(f"{p.name} is gone ({e.strerror})") from None
        if st.st_size != p.size or st.st_mtime_ns != p.mtime_ns:
            raise CombineError(f"{p.name} changed since the preview; scan again")
    fresh = Group(**{**g.__dict__, "blocked": [], "notes": []})
    check_group(fresh, root)
    if fresh.blocked:
        raise CombineError("; ".join(fresh.blocked))
    if dest.exists():
        raise CombineError(f"{dest.name} already exists")

    tmp = folder / f".{g.dest_name}.{uuid.uuid4().hex[:8]}{TMP_SUFFIX}"
    expected: list[int] = []          # CRC of every page, in the new order
    infos: list[ET.Element | None] = []
    total_pages = 0
    try:
        # ---- 2. write
        say("Writing the merged archive")
        digits = max(3, len(str(fresh.total_pages)))
        with zipfile.ZipFile(tmp, "w", allowZip64=True) as zout:
            n = 0
            for part in g.parts:
                with zipfile.ZipFile(part.path) as zin:
                    archive.check_archive(zin)
                    entry = archive.find_entry(zin)
                    infos.append(archive.parse_xml(archive.read_entry(zin, entry)) if entry is not None else None)
                    for info in page_entries(zin):
                        n += 1
                        ext = os.path.splitext(info.filename)[1].lower()
                        new = zipfile.ZipInfo(f"{n:0{digits}d}{ext}", date_time=info.date_time)
                        new.compress_type = zipfile.ZIP_STORED if ext in STORED_EXTS else zipfile.ZIP_DEFLATED
                        copied = 0
                        with zin.open(info) as src, zout.open(new, "w", force_zip64=True) as dst:
                            while chunk := src.read(1024 * 1024):
                                copied += len(chunk)
                                if copied > MAX_ENTRY_BYTES:
                                    raise CombineError(f"{info.filename} in {part.name} is unreasonably large")
                                dst.write(chunk)
                        expected.append(info.CRC)
            total_pages = n
            xml = merged_comicinfo(infos, g.number, total_pages)
            zout.writestr("ComicInfo.xml", xml, compress_type=zipfile.ZIP_DEFLATED)
        # ---- 3. verify
        say("Verifying the merged archive")
        verify(tmp, expected, g.number)
        size = tmp.stat().st_size
        # ---- 4. into place, never over an existing file
        try:
            os.link(tmp, dest)
            tmp.unlink()
        except FileExistsError:
            raise CombineError(f"{dest.name} appeared in the meantime") from None
        except OSError:
            if dest.exists():
                raise CombineError(f"{dest.name} appeared in the meantime") from None
            os.replace(tmp, dest)        # file systems without hard links
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # ---- 5. originals to the trash, all or nothing
    result = MergeResult(dest, total_pages, size)
    say("Moving the parts to the trash")
    try:
        for p in g.parts:
            tp, tsize = trash(Path(p.path), data_dir)
            result.trashed.append({"original": p.path, "trash_path": str(tp), "size": tsize})
    except BaseException as exc:
        problems = rollback(result, dest)
        msg = f"could not move {Path(p.path).name} to the trash ({exc}); nothing was changed"
        if problems:
            msg += "; but rollback failed for: " + ", ".join(problems)
        raise CombineError(msg) from exc
    return result


def rollback(result: MergeResult, dest: Path) -> list[str]:
    """Undo a half-done swap: put trashed parts back and drop the merged file. Returns what could not be restored."""
    failed = []
    for t in reversed(result.trashed):
        try:
            atomic_move(Path(t["trash_path"]), Path(t["original"]))
        except Exception as exc:  # noqa: BLE001
            log.error("rollback: could not restore %s: %s", t["original"], exc)
            failed.append(Path(t["original"]).name)
    if not failed:
        dest.unlink(missing_ok=True)
    result.trashed.clear()
    return failed


def verify(path: Path, expected_crcs: list[int], number: str) -> None:
    try:
        with zipfile.ZipFile(path) as z:
            archive.check_archive(z)
            bad = z.testzip()
            if bad is not None:
                raise CombineError(f"verification failed: {bad} is corrupt")
            pages = page_entries(z)
            if len(pages) != len(expected_crcs):
                raise CombineError(f"verification failed: {len(pages)} pages, expected {len(expected_crcs)}")
            if [i.CRC for i in pages] != expected_crcs:
                raise CombineError("verification failed: pages are not in the expected order")
            entry = archive.find_entry(z)
            if entry is None:
                raise CombineError("verification failed: ComicInfo.xml is missing")
            fields = archive.fields_of(archive.parse_xml(archive.read_entry(z, entry)))
    except zipfile.BadZipFile as exc:
        raise CombineError(f"verification failed: {exc}") from None
    if fields.get("Number") != number or fields.get("PageCount") != str(len(expected_crcs)):
        raise CombineError("verification failed: ComicInfo does not match the archive")
