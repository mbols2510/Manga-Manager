"""Find chapters that were split into parts (1.1 + 1.2, 1a + 1b, "1 Part 1" + "1 Part 2") in library folders.

Detection is by file name only (cheap on a network share); archives are opened afterwards, and only for the
candidate groups, to count pages and check them. Blocking code; call it through asyncio.to_thread.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import archive

MAX_PARTS = 12
MAX_PAGES = 4000
MAX_DEPTH = 3
MAX_GROUPS = 500
MAX_TOTAL_BYTES = 8 * 1024 ** 3
JUNK = {"thumbs.db", ".ds_store", "desktop.ini"}

_CH = r"(?:ch(?:apter)?|c)\.?\s*"
# (kind, regex). Each yields base, part and the span of the whole label inside the stem.
_DECIMAL = re.compile(rf"(?<![\d.])(?P<label>(?P<base>\d+)\.(?P<part>\d{{1,2}}))(?![\d.])")
_LETTER = re.compile(rf"(?<![\w.])(?P<label>(?P<base>\d+)(?P<part>[a-z]))(?![a-z\d])", re.I)
_WORD = re.compile(r"(?<![\d.])(?P<label>(?P<base>\d+)[\s_.\-]*(?:part|pt)\.?\s*(?P<part>\d{1,2}))(?!\d)", re.I)
_CH_PREFIXED = re.compile(rf"\b{_CH}(?=\d)", re.I)


@dataclass
class Part:
    name: str
    path: str
    size: int
    mtime_ns: int
    index: int
    pages: int | None = None
    ignored: int = 0          # non-image entries that would not be carried over
    problem: str | None = None


@dataclass
class Group:
    id: str
    library_id: int
    library_name: str
    kavita_library_id: int | None
    series_dir: str
    series_name: str
    base: str                 # "1"
    kind: str                 # decimal | letter | word | manual
    parts: list[Part]
    dest_name: str
    number: str               # ComicInfo Number of the result
    blocked: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    state: str = "new"        # new | done | failed
    outcome: str = ""

    @property
    def ready(self) -> bool:
        return not self.blocked and self.state == "new"

    @property
    def total_pages(self) -> int:
        return sum(p.pages or 0 for p in self.parts)


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def group_id(series_dir: str, names: list[str], dest: str) -> str:
    return hashlib.sha1("\0".join([series_dir, dest, *names]).encode()).hexdigest()[:16]


def split_label(stem: str):
    """-> (kind, base, part_index, prefix, suffix) for a file stem that looks like one part of a chapter, else None.
    prefix/suffix surround the label, so prefix + base + suffix is the name of the whole chapter."""
    for kind, rx in (("word", _WORD), ("decimal", _DECIMAL), ("letter", _LETTER)):
        matches = list(rx.finditer(stem))
        if kind == "decimal" and len(matches) > 1:   # several numbers (volume, year): only one after "ch"/"chapter"
            matches = [m for m in matches if re.search(rf"{_CH}$", stem[:m.start()], re.I)]
        if len(matches) != 1:
            continue
        m = matches[0]
        part = m.group("part")
        idx = ord(part.lower()) - 96 if kind == "letter" else int(part)
        return kind, m.group("base"), idx, stem[:m.start()], stem[m.end():]
    return None


def whole_label(stem: str):
    """Base chapter number of a name with no part marker ("Series - Chapter 1"), or None."""
    m = re.search(rf"{_CH}(\d+)(?![\d.])", stem, re.I)
    return m.group(1) if m else None


def _scan_dir(path: str, depth: int, out: list[str]) -> None:
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    if any(e.is_file(follow_symlinks=False) and e.name.lower().endswith(".cbz") for e in entries):
        out.append(path)
    if depth < MAX_DEPTH:
        for e in entries:
            if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                _scan_dir(e.path, depth + 1, out)


def series_dirs(root: str) -> list[str]:
    out: list[str] = []
    _scan_dir(root, 0, out)
    return sorted(out, key=natural_key)


def candidates(folder: str) -> list[tuple[str, dict]]:
    """Name-only candidate groups in one folder: [(key, info)] with info = {kind, base, names, idx, ...}."""
    try:
        files = sorted((e.name for e in os.scandir(folder)
                        if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".cbz")), key=natural_key)
    except OSError:
        return []
    wholes = {}
    buckets: dict[tuple, dict] = {}
    for name in files:
        stem = name[:-4]
        sp = split_label(stem)
        if sp is None:
            w = whole_label(stem)
            if w is not None:
                wholes.setdefault(int(w), name)
            continue
        kind, base, idx, pre, post = sp
        key = (kind, int(base), pre, post)
        b = buckets.setdefault(key, {"kind": kind, "base": base, "pre": pre, "post": post, "files": {}, "dupes": []})
        if idx in b["files"]:
            b["dupes"].append(name)
        b["files"].setdefault(idx, name)
    out = []
    for key, b in buckets.items():
        if len(b["files"]) < 2 and not (b["files"] and b["dupes"]):
            continue
        b["whole"] = wholes.get(key[1])
        out.append((key, b))
    return out


def inspect_part(path: str, root: str) -> tuple[int, int, str | None, dict]:
    """(pages, ignored, problem, comicinfo fields) for one part. Never raises."""
    try:
        st = os.lstat(path)
    except OSError as e:
        return 0, 0, f"cannot read: {e.strerror or e}", {}
    if not stat.S_ISREG(st.st_mode):
        return 0, 0, "is not a regular file (symlink?)", {}
    real = os.path.realpath(path)
    if os.path.commonpath([real, os.path.realpath(root)]) != os.path.realpath(root):
        return 0, 0, "is outside the library folder", {}
    try:
        with zipfile.ZipFile(path) as zf:
            archive.check_archive(zf)
            pages = ignored = 0
            for i in zf.infolist():
                if i.is_dir():
                    continue
                base = os.path.basename(i.filename).lower()
                if base == "comicinfo.xml":
                    continue
                if os.path.splitext(base)[1] in archive.IMAGE_EXTS:
                    pages += 1
                elif base not in JUNK:
                    ignored += 1
            entry = archive.find_entry(zf)
            info: dict = {}
            if entry is not None:
                try:
                    info = archive.fields_of(archive.parse_xml(archive.read_entry(zf, entry)))
                except (archive.ET.ParseError, archive.UnsafeArchive) as e:
                    return pages, ignored, f"ComicInfo.xml is unusable: {e}", {}
    except zipfile.BadZipFile:
        return 0, 0, "is not a valid zip archive", {}
    except archive.UnsafeArchive as e:
        return 0, 0, f"is unsafe: {e}", {}
    except OSError as e:
        return 0, 0, f"cannot read: {e.strerror or e}", {}
    if pages == 0:
        return 0, ignored, "has no images", info
    return pages, ignored, None, info


def check_group(g: Group, root: str, *, whole: str | None = None, existing: set[str] | None = None) -> None:
    """Fill page counts and the reasons a group cannot be merged (g.blocked) or deserves a look (g.notes)."""
    folder = Path(g.series_dir)
    existing = existing if existing is not None else {e.name for e in os.scandir(folder)}
    infos = []
    if len(g.parts) < 2:
        g.blocked.append("needs at least two parts")
    if len(g.parts) > MAX_PARTS:
        g.blocked.append(f"more than {MAX_PARTS} parts")
    names = [p.name for p in g.parts]
    if len(set(names)) != len(names):
        g.blocked.append("the same file is listed twice")
    for p in g.parts:
        pages, ignored, problem, info = inspect_part(p.path, root)
        p.pages, p.ignored = pages, ignored
        p.problem = problem
        if problem:
            g.blocked.append(f"{p.name} {problem}")
        infos.append(info)
        if ignored:
            g.notes.append(f"{p.name}: {ignored} file(s) that are not images will not be carried over")
    if g.total_pages > MAX_PAGES:
        g.blocked.append(f"{g.total_pages} pages is more than the {MAX_PAGES} page limit")
    total = sum(p.size for p in g.parts)
    if total > MAX_TOTAL_BYTES:
        g.blocked.append("the parts are larger than 8 GB together")
    for k in ("Series", "Volume"):
        values = {i.get(k, "") for i in infos if i.get(k, "")}
        if len(values) > 1:
            g.blocked.append(f"the parts disagree on ComicInfo {k}: " + ", ".join(sorted(values)))
    if any(not i for i in infos) and any(infos):
        g.notes.append("some parts have no ComicInfo; the result uses the first part that has one")
    dest = g.dest_name
    if not dest.lower().endswith(".cbz") or "/" in dest or "\\" in dest or dest.startswith(".") or "\x00" in dest:
        g.blocked.append("the result name is not a plain .cbz file name")
    elif dest in existing and dest not in names:
        g.blocked.append(f"{dest} already exists")
    elif dest in names:
        g.blocked.append("the result would overwrite one of its own parts")
    if whole and whole != dest and whole not in names:
        g.blocked.append(f"chapter {g.number} already exists as {whole}")
    try:
        free = os.statvfs(folder).f_bavail * os.statvfs(folder).f_frsize
        if free < total * 1.1 + 64 * 1024 * 1024:
            g.blocked.append("not enough free disk space to build the merged file")
    except OSError:
        pass
    g.notes = list(dict.fromkeys(g.notes))


def detect_folder(folder: str, root: str, *, library_id: int, library_name: str, kavita_library_id: int | None
                  ) -> list[Group]:
    groups: list[Group] = []
    existing = set()
    try:
        existing = {e.name for e in os.scandir(folder)}
    except OSError:
        return groups
    for (kind, _base, pre, post), b in candidates(folder):
        idxs = sorted(b["files"])
        names = [b["files"][i] for i in idxs]
        parts = []
        for i in idxs:
            p = os.path.join(folder, b["files"][i])
            try:
                st = os.stat(p)
            except OSError:
                continue
            parts.append(Part(b["files"][i], p, st.st_size, st.st_mtime_ns, i))
        base = b["base"]
        dest = f"{pre}{base}{post}.cbz"
        g = Group(id=group_id(folder, names, dest), library_id=library_id, library_name=library_name,
                  kavita_library_id=kavita_library_id, series_dir=folder, series_name=Path(folder).name,
                  base=base, kind=kind, parts=parts, dest_name=dest, number=str(int(base)))
        if idxs != list(range(1, len(idxs) + 1)):
            missing = sorted(set(range(1, max(idxs) + 1)) - set(idxs))
            g.blocked.append("parts are not 1..%d in a row%s" % (
                max(idxs), (" (missing " + ", ".join(str(m) for m in missing) + ")") if missing else ""))
        for d in b["dupes"]:
            g.blocked.append(f"{d} has the same part number as another file")
        if kind == "letter" and len(idxs) > 26:
            g.blocked.append("too many lettered parts")
        check_group(g, root, whole=b.get("whole"), existing=existing)
        groups.append(g)
        if len(groups) >= MAX_GROUPS:
            break
    return groups


def detect_library(root: str, *, library_id: int, library_name: str, kavita_library_id: int | None,
                   limit: int = MAX_GROUPS) -> list[Group]:
    groups: list[Group] = []
    for folder in series_dirs(root):
        groups += detect_folder(folder, root, library_id=library_id, library_name=library_name,
                                kavita_library_id=kavita_library_id)
        if len(groups) >= limit:
            break
    return groups[:limit]
