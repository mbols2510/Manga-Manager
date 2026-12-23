"""Helpers for reading ComicInfo.xml from CBZ files and for fuzzy title matching."""
from __future__ import annotations

import copy
import logging
import os
import re
import struct
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

log = logging.getLogger(__name__)


@dataclass
class ComicInfo:
    series: str | None = None
    number: str | None = None
    title: str | None = None


MAX_COMICINFO = 2 * 1024 * 1024


def _read_capped(zf, name: str) -> bytes:
    """ComicInfo.xml is tiny; refuse anything big or with a DTD (entity expansion)."""
    if zf.getinfo(name).file_size > MAX_COMICINFO:
        raise ElementTree.ParseError("ComicInfo.xml is too large")
    data = zf.read(name)
    if b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        raise ElementTree.ParseError("DTD / entities not allowed")
    return data


def read_comicinfo(path: Path) -> ComicInfo:
    """Read Series/Number/Title from ComicInfo.xml inside a CBZ. Never raises."""
    try:
        with zipfile.ZipFile(path) as zf:
            name = next((n for n in zf.namelist() if n.lower().rsplit("/", 1)[-1] == "comicinfo.xml"), None)
            if not name:
                return ComicInfo()
            root = ElementTree.fromstring(_read_capped(zf, name))
    except (zipfile.BadZipFile, ElementTree.ParseError, OSError, KeyError) as exc:
        log.warning("Could not read ComicInfo.xml from %s: %s", path.name, exc)
        return ComicInfo()

    def text(tag: str) -> str | None:
        el = root.find(tag)
        return el.text.strip() if el is not None and el.text and el.text.strip() else None

    return ComicInfo(series=text("Series"), number=text("Number"), title=text("Title"))


_CHAPTER_IN_NAME = re.compile(r"(?<![a-z])(?:ch(?:apter)?\.?\s*)(\d+(?:\.\d+)?)", re.IGNORECASE)
_ANY_NUMBER = re.compile(r"(\d+(?:\.\d+)?)")


def chapter_label(path: Path) -> str:
    """Best effort chapter number: ComicInfo <Number>, else parsed from the filename."""
    info = read_comicinfo(path)
    if info.number:
        return info.number
    stem = path.stem
    m = _CHAPTER_IN_NAME.search(stem) or _ANY_NUMBER.search(stem.split("_", 1)[-1])
    return m.group(1) if m else stem


def chapter_label_fast(path: Path) -> str:
    """Chapter number from the file name ("..._Chapter 12.cbz"), ComicInfo only as fallback.

    Used for the chapters already in a Kavita folder, which can be hundreds of files on
    a network share: opening every archive would make each run slow.
    """
    m = _CHAPTER_IN_NAME.search(path.stem)
    return m.group(1) if m else chapter_label(path)


def chapter_key(label: str) -> str:
    """Comparable form of a chapter label: "7", "7.0" and "007" are the same chapter."""
    try:
        n = float(label)
        return str(int(n)) if n.is_integer() else repr(n)
    except (TypeError, ValueError):
        return str(label).strip().casefold()


def chapter_sort_key(label: str) -> tuple[int, float, str]:
    try:
        return (0, float(label), label)
    except ValueError:
        return (1, 0.0, label.lower())


def normalize_title(title: str | None) -> str:
    """Loose comparison key: lower-case, accents stripped, only letters/digits.

    Mirrors the cleanTitle() logic of the old n8n workflow, but keeps non-latin
    letters (Japanese/Korean titles) instead of throwing them away.
    """
    if not title:
        return ""
    kept, base = [], ""
    for c in unicodedata.normalize("NFKD", title):
        if unicodedata.combining(c):
            # Drop accents on Latin letters (é -> e) but keep marks that change meaning
            # elsewhere, e.g. Japanese dakuten (だ must not become た).
            if base and ord(base) < 0x250:
                continue
        else:
            base = c
        kept.append(c)
    text = unicodedata.normalize("NFC", "".join(kept))
    return "".join(c for c in text.casefold() if c.isalnum())


# Bracketed decorations sources add to titles: (Official), [English], 〘Official〙, 【Mature】 ...
_BRACKETS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}|〘[^〘〙]*〙|【[^【】]*】|〔[^〔〕]*〕|「[^「」]*」|『[^『』]*』")


def stripped_title(title: str | None) -> str:
    """Loose key with all bracketed decorations removed.

    "Governess of a Tyrant (Official)" and "Governess of a Tyrant" give the same key.
    Only used as a last matching step, and only when it points to a single title.
    """
    if not title:
        return ""
    previous = None
    text = unicodedata.normalize("NFKC", title)
    while previous != text:  # handles nested brackets
        previous, text = text, _BRACKETS.sub(" ", text)
    key = normalize_title(text)
    return key or normalize_title(title)


_LOCAL_HEADER = struct.Struct("<4s5H3L2H")        # local file header, 30 bytes
_CHUNK = 1024 * 1024


def _comicinfo_name(zf: zipfile.ZipFile) -> str | None:
    return next((n for n in zf.namelist() if n.lower().rsplit("/", 1)[-1] == "comicinfo.xml"), None)


def _with_series(zf: zipfile.ZipFile, name: str, series: str) -> bytes | None:
    """New ComicInfo.xml bytes carrying `series`, or None when it already does."""
    root = ElementTree.fromstring(_read_capped(zf, name))
    el = root.find("Series")
    if el is not None and (el.text or "").strip() == series:
        return None
    if el is None:
        el = ElementTree.SubElement(root, "Series")
    el.text = series
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ElementTree.tostring(root, encoding="utf-8")


def _raw_entry(src_fp, info: zipfile.ZipInfo) -> int:
    """Position of an entry's compressed data in the archive; checks the local header belongs to the entry."""
    src_fp.seek(info.header_offset)
    head = src_fp.read(_LOCAL_HEADER.size)
    fields = _LOCAL_HEADER.unpack(head)
    if fields[0] != b"PK\x03\x04":
        raise zipfile.BadZipFile(f"bad local header for {info.filename}")
    name = src_fp.read(fields[9])
    flags = fields[2]
    if name != info.filename.encode("utf-8" if flags & 0x800 else "cp437"):
        raise zipfile.BadZipFile(f"local header name mismatch for {info.filename}")
    return info.header_offset + _LOCAL_HEADER.size + fields[9] + fields[10]


def _strip_zip64_extra(extra: bytes) -> bytes:
    out, i = b"", 0
    while i + 4 <= len(extra):
        tag, size = struct.unpack("<HH", extra[i:i + 4])
        if tag != 0x0001:
            out += extra[i:i + 4 + size]
        i += 4 + size
    return out


def copy_with_series(src: Path, dst: Path, series: str) -> bool:
    """Copy a CBZ to `dst` in ONE streaming pass, setting <Series> in ComicInfo.xml on the way.

    Every other entry is copied as the raw compressed bytes (no decompress, no recompress, no CRC pass), only the
    ComicInfo entry is rewritten. Returns True when `dst` was written with the new name; False (and `dst` not
    written) when there is nothing to change: no ComicInfo.xml, or it already has this series. Raises on a
    damaged source or a copy that fails its cheap verification (central directory readable, same entries and
    sizes, the rewritten entry's CRC); the caller removes `dst`.
    """
    with zipfile.ZipFile(src) as zf:
        name = _comicinfo_name(zf)
        if not name:
            return False
        new_xml = _with_series(zf, name, series)
        if new_xml is None:
            return False
        infos = zf.infolist()
        with open(src, "rb") as src_fp, open(dst, "wb") as dst_fp, zipfile.ZipFile(dst_fp, "w") as out:
            for info in infos:
                if info.filename == name:
                    ninfo = zipfile.ZipInfo(info.filename, info.date_time)
                    ninfo.external_attr, ninfo.create_system = info.external_attr, info.create_system
                    out.writestr(ninfo, new_xml, compress_type=info.compress_type or zipfile.ZIP_DEFLATED)
                    continue
                data_at = _raw_entry(src_fp, info)
                ninfo = copy.copy(info)
                ninfo.flag_bits &= ~0x08               # sizes and CRC go into the header, no data descriptor
                ninfo.extra = _strip_zip64_extra(info.extra)
                ninfo.header_offset = dst_fp.tell()
                dst_fp.write(ninfo.FileHeader(info.file_size > zipfile.ZIP64_LIMIT
                                              or info.compress_size > zipfile.ZIP64_LIMIT))
                src_fp.seek(data_at)
                left = info.compress_size
                while left:
                    chunk = src_fp.read(min(_CHUNK, left))
                    if not chunk:
                        raise zipfile.BadZipFile(f"{info.filename} is truncated")
                    dst_fp.write(chunk)
                    left -= len(chunk)
                out.filelist.append(ninfo)
                out.NameToInfo[ninfo.filename] = ninfo
                out.start_dir = dst_fp.tell()
        _verify_copy(dst, infos, name)
    return True


def _verify_copy(dst: Path, source_infos: list[zipfile.ZipInfo], rewritten: str) -> None:
    """Cheap check of a rewritten archive: readable central directory, same entries and sizes, the rewritten
    entry decompresses with a good CRC. (The other entries are byte copies, a full CRC pass is not repeated.)"""
    with zipfile.ZipFile(dst) as chk:
        got = chk.infolist()
        if [i.filename for i in got] != [i.filename for i in source_infos]:
            raise zipfile.BadZipFile("rebuilt archive lists different entries")
        for a, b in zip(source_infos, got):
            if a.filename != rewritten and (a.CRC, a.compress_size, a.file_size) != (b.CRC, b.compress_size, b.file_size):
                raise zipfile.BadZipFile(f"rebuilt archive differs at {a.filename}")
        chk.read(rewritten)


def set_series_name(path: Path, series: str) -> bool:
    """Rewrite <Series> in a CBZ's ComicInfo.xml in place. Returns True when the file was changed.

    One streaming pass into a temp file next to the original (raw copy of the other entries, see
    copy_with_series), a cheap verification, then an atomic swap.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        if not copy_with_series(path, tmp, series):
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, path)
        return True
    except (zipfile.BadZipFile, ElementTree.ParseError, OSError, struct.error) as exc:
        log.warning("Could not update the series name in %s: %s", path.name, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
