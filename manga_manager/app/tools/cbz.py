"""CBZ editor core: a scratch folder of uploaded archives, ComicInfo edits and bulk operations.

Uploads live in <data>/cbz-scratch (wiped the first time it is used after a start); nothing on the user's machine or
in the libraries is touched. All methods here block; the routes call them through asyncio.to_thread.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import BinaryIO

from . import archive

log = logging.getLogger(__name__)

ID_RE = re.compile(r"[0-9a-f]{32}")
MAX_BULK_FILES = 2000
MAX_OPS = 20
MAX_REGEX_CHARS = 500
CBZ_MIMETYPE = "application/vnd.comicbook+zip"


class CbzError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def safe_name(name: str) -> str:
    """A plain file name: no directories, no control or reserved characters, bounded length."""
    name = os.path.basename((name or "").replace("\\", "/")).strip().lstrip(".") or "file.cbz"
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    stem, ext = os.path.splitext(name)
    return stem[:150] + ext[:10]


def fmt_number(d: Decimal, pad: int) -> str:
    s = format(d.normalize(), "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        return whole.zfill(pad) + "." + frac
    return s.zfill(pad)


def plan_bulk(files: list[dict], ops: list[dict]) -> dict[str, dict]:
    """{id: {field: new_value}} applying ops in order on top of the current values."""
    state = {f["id"]: dict(f["fields"]) for f in files}
    for op in ops:
        fld, typ = op.get("field"), op.get("type")
        if fld not in archive.SIMPLE_FIELDS:
            raise CbzError(f"Unknown field: {fld}")
        if typ == "set":
            value = str(op.get("value") or "")
            for s in state.values():
                s[fld] = value
        elif typ == "number":
            try:
                cur, step = Decimal(str(op.get("start") or "1")), Decimal(str(op.get("step") or "1"))
                pad = int(op.get("pad") or 0)
            except (InvalidOperation, ValueError):
                raise CbzError("Start, step and zero-pad must be numbers") from None
            if not (cur.is_finite() and step.is_finite()) or abs(cur) > 10 ** 9 or abs(step) > 10 ** 9:
                raise CbzError("Start and step are out of range")
            if not 0 <= pad <= 12:
                raise CbzError("Zero-pad must be between 0 and 12")
            for f in files:   # already in natural filename order
                state[f["id"]][fld] = fmt_number(cur, pad)
                cur += step
        elif typ == "regex":
            find = op.get("find")
            if not find:
                raise CbzError("Regex 'find' is empty")
            if len(find) > MAX_REGEX_CHARS:
                raise CbzError("Regex is too long")
            try:
                rx = re.compile(find, re.I if op.get("ignore_case") else 0)
            except re.error as e:
                raise CbzError(f"Invalid regex: {e}") from None
            repl = str(op.get("replace") or "")
            for s in state.values():
                try:
                    s[fld] = rx.sub(repl, s.get(fld, ""))
                except (re.error, IndexError) as e:
                    raise CbzError(f"Invalid replacement: {e}") from None
        else:
            raise CbzError(f"Unknown operation: {typ}")
    out = {}
    for f in files:
        before, after = f["fields"], state[f["id"]]
        out[f["id"]] = {k: v for k, v in after.items() if before.get(k, "") != v}
    return out


class CbzStore:
    def __init__(self, scratch: Path):
        self.scratch = Path(scratch)
        self._ready = False

    def _init(self) -> Path:
        if not self._ready:
            shutil.rmtree(self.scratch, ignore_errors=True)
            self.scratch.mkdir(parents=True, exist_ok=True)
            self._ready = True
        return self.scratch

    def path(self, file_id: str) -> Path:
        if not ID_RE.fullmatch(file_id or ""):
            raise CbzError("Unknown file", 404)
        d = self._init() / file_id
        files = list(d.glob("*")) if d.is_dir() else []
        if not files:
            raise CbzError("Unknown file", 404)
        return files[0]

    def describe(self, file_id: str) -> dict:
        p = self.path(file_id)
        return {"id": file_id, "name": p.name, "size": p.stat().st_size, **archive.read_info(str(p))}

    # -- files picked from a library: remembered by id so "save back" knows where they came from -------------
    def _origin_file(self, file_id: str) -> Path:
        return self._init() / ".origins" / f"{file_id}.json"

    def origin(self, file_id: str) -> dict | None:
        """{library_id, rel, name, size, mtime_ns} of a file copied from a library, else None."""
        self.path(file_id)
        try:
            return json.loads(self._origin_file(file_id).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def set_origin(self, file_id: str, origin: dict) -> None:
        f = self._origin_file(file_id)
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps(origin), "utf-8")

    # -- edited but not yet saved to the library or downloaded ----------------------------------------------
    def set_dirty(self, file_id: str, dirty: bool) -> None:
        f = self._init() / ".dirty" / file_id
        self.path(file_id)
        if dirty:
            f.parent.mkdir(exist_ok=True)
            f.touch()
        else:
            f.unlink(missing_ok=True)

    def is_dirty(self, file_id: str) -> bool:
        return (self._init() / ".dirty" / file_id).is_file()

    def add_from_library(self, src: Path, origin: dict, limit: int) -> dict:
        """Copy one library .cbz into the scratch folder (the original is only read). -> info or {'name','error'}."""
        name = safe_name(src.name)
        try:
            st = src.stat()
        except OSError:
            return {"name": name, "error": "The file is no longer in the library"}
        if st.st_size > limit:
            return {"name": name, "error": f"Over the {limit // (1024 * 1024)} MB limit (Settings > CBZ editor)"}
        file_id = uuid.uuid4().hex
        d = self._init() / file_id
        d.mkdir(parents=True)
        try:
            shutil.copyfile(src, d / name)
        except OSError as e:
            shutil.rmtree(d, ignore_errors=True)
            return {"name": name, "error": f"Could not read the file: {e.strerror or e}"}
        if not zipfile.is_zipfile(d / name):
            shutil.rmtree(d, ignore_errors=True)
            return {"name": name, "error": "Not a valid CBZ/zip file"}
        info = self.describe(file_id)
        if info["error"] and "ComicInfo.xml is invalid" not in info["error"]:
            shutil.rmtree(d, ignore_errors=True)
            return {"name": name, "error": info["error"]}
        self.set_origin(file_id, {**origin, "name": src.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
        return info

    def list(self) -> list[dict]:
        out = []
        for d in self._init().iterdir():
            if d.is_dir() and ID_RE.fullmatch(d.name):
                try:
                    info = self.describe(d.name)
                    info["from_library"] = self._origin_file(d.name).is_file()
                    info["dirty"] = self.is_dirty(d.name)
                    out.append(info)
                except CbzError:
                    pass
        out.sort(key=lambda f: natural_key(f["name"]))
        return out

    def add(self, filename: str, stream: BinaryIO, limit: int, written: int = 0) -> tuple[dict, int]:
        """Store one upload. Returns (info or {'name','error'}, total bytes written so far in this request)."""
        name = safe_name(filename)
        file_id = uuid.uuid4().hex
        d = self._init() / file_id
        d.mkdir(parents=True)
        dest = d / name
        too_big = False
        with dest.open("wb") as out:
            while chunk := stream.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    too_big = True
                    break
                out.write(chunk)
        if too_big:
            shutil.rmtree(d, ignore_errors=True)
            return {"name": name, "error": f"Over the {limit // (1024 * 1024)} MB upload limit"}, written
        if not zipfile.is_zipfile(dest):
            shutil.rmtree(d, ignore_errors=True)
            return {"name": name, "error": "Not a valid CBZ/zip file"}, written
        info = self.describe(file_id)
        if info["error"] and "ComicInfo.xml is invalid" not in info["error"]:
            shutil.rmtree(d, ignore_errors=True)   # unsafe or corrupt archives are not kept
            return {"name": name, "error": info["error"]}, written
        return info, written

    def remove(self, file_id: str) -> None:
        self.path(file_id)
        shutil.rmtree(self.scratch / file_id, ignore_errors=True)
        self._origin_file(file_id).unlink(missing_ok=True)
        (self.scratch / ".dirty" / file_id).unlink(missing_ok=True)

    def clear(self) -> None:
        for d in self._init().iterdir():
            shutil.rmtree(d, ignore_errors=True)

    def edit(self, file_id: str, changes: dict) -> dict:
        self._write(self.path(file_id), changes)
        self.set_dirty(file_id, True)
        return self.describe(file_id)

    @staticmethod
    def _write(path: Path, changes: dict) -> None:
        try:
            archive.write_info(str(path), changes)
        except (ValueError, archive.ET.ParseError, zipfile.BadZipFile, archive.UnsafeArchive) as e:
            raise CbzError(f"Could not update {path.name}: {e}") from e
        except OSError as e:
            log.exception("Could not rewrite %s", path)
            raise CbzError(f"Could not update {path.name}: {e.strerror or e}", 500) from e

    def bulk(self, ids: list[str], ops: list[dict], preview: bool) -> list[dict]:
        if len(ids) > MAX_BULK_FILES or len(ops) > MAX_OPS:
            raise CbzError("Too many files or operations")
        files = [self.describe(i) for i in dict.fromkeys(ids)]
        files.sort(key=lambda f: natural_key(f["name"]))
        bad = [f["name"] for f in files if f["error"]]
        if bad and not preview:
            raise CbzError("Cannot edit invalid files: " + ", ".join(bad))
        changes = plan_bulk(files, ops)
        if preview:
            return [{"id": f["id"], "name": f["name"], "error": f["error"],
                     "changes": [{"field": k, "old": f["fields"].get(k, ""), "new": v}
                                 for k, v in changes[f["id"]].items()]} for f in files]
        for f in files:
            if changes[f["id"]]:
                self._write(self.path(f["id"]), changes[f["id"]])
                self.set_dirty(f["id"], True)
        return [{**self.describe(f["id"]), "changed": bool(changes[f["id"]])} for f in files]

    def zip_selected(self, ids: list[str]) -> Path:
        """A zip of the chosen archives in the scratch folder; the caller deletes it."""
        if not ids:
            raise CbzError("Pick at least one file")
        if len(ids) > MAX_BULK_FILES:
            raise CbzError("Too many files")
        paths = [self.path(i) for i in dict.fromkeys(ids)]
        fd, tmp = tempfile.mkstemp(suffix=".zip", dir=self._init())
        os.close(fd)
        used: set[str] = set()
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for p in paths:
                    name, n = p.name, 1
                    while name in used:
                        name = f"{p.stem} ({n}){p.suffix}"
                        n += 1
                    used.add(name)
                    z.write(p, name)
        except BaseException:
            os.unlink(tmp)
            raise
        return Path(tmp)
