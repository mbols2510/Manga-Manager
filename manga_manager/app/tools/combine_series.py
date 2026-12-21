"""Combine separate series into one: every source series becomes one volume of a new series folder.

The user picks series folders of one library, gives each a volume number and names the new series. Chapters keep
their own numbers; files are renamed `<name> Vol 01 Ch 001.cbz` and get ComicInfo Series / Volume / Number. Nothing is
trusted from the browser except library id, folder names and the cover; every folder goes through
`CombineService.resolve_dir`.

Order of events (a failure leaves the library as it was):
 1. the plan is rebuilt and must have no blocking reason
 2. every chapter is rewritten into the new folder under a temporary name, then renamed into place
 3. the cover is validated and saved as cover.<ext>
 4. the originals go to the shared trash; if one cannot, they are put back and the new folder is removed
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from ..models import Run
from ..pipeline.matching import KSeries
from ..pipeline.moves import TMP_SUFFIX, atomic_move, to_trash
from . import archive
from . import combine_detect as det
from .combine import CombineBusy, CombineService, ScanBatch
from .combine_merge import MAX_ENTRY_BYTES, STORED_EXTS, CombineError

log = logging.getLogger(__name__)
MAX_COVER_BYTES = 20 * 1024 * 1024
MAX_COVER_PIXELS = 100_000_000
MAX_SOURCES = 60
NAME_MAX = 100
NOT_CBZ = {".cbr", ".rar", ".cb7", ".7z", ".epub", ".pdf", ".zip", ".cbt", ".tar"}
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
_NUMBER = re.compile(r"^\d{1,4}(\.\d{1,3})?$")
_BAD_NAME = re.compile(r'[<>:"|?*\\/\x00-\x1f]')


@dataclass
class SeriesSource:
    rel: str
    volume: str


@dataclass
class PlanItem:
    src_path: str
    dest_name: str
    volume: str
    chapter: str
    source_rel: str
    size: int = 0
    mtime_ns: int = 0

    @property
    def src_name(self) -> str:
        return os.path.basename(self.src_path)


@dataclass
class SeriesPlan:
    library_id: int
    target_name: str
    items: list[PlanItem] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    cover: str = ""
    sources: list[SeriesSource] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.blocked and bool(self.items)


@dataclass
class SeriesCard:
    rel: str
    name: str
    chapters: int
    problem: str = ""
    kavita_id: int | None = None


# ------------------------------------------------------------------ small helpers
def check_target_name(name: str) -> str:
    """The folder name for the new series, or a CombineError saying what is wrong with it."""
    name = (name or "").strip()
    if not name:
        raise CombineError("Give the new series a name")
    if len(name) > NAME_MAX:
        raise CombineError(f"The name is longer than {NAME_MAX} characters")
    if _BAD_NAME.search(name) or ".." in name or name.startswith(".") or name.endswith((".", " ")):
        raise CombineError("The name cannot contain / \\ : * ? \" < > | or '..', or start with a dot")
    return name


def check_volume(volume: str) -> str:
    v = (volume or "").strip()
    if not v.isdigit() or not 1 <= int(v) <= 999:
        raise CombineError(f"Volume {volume!r} is not a number from 1 to 999")
    return str(int(v))


def chapter_label(n: str) -> str:
    whole, _, dec = n.partition(".")
    return f"{int(whole):03d}" + (f".{dec}" if dec else "")


def dest_filename(name: str, volume: str, chapter: str) -> str:
    return f"{name} Vol {int(volume):02d} Ch {chapter_label(chapter)}.cbz"


def _chapter_of(path: str) -> str | None:
    """Chapter number of one file: ComicInfo Number, else the number the file name carries."""
    number = ""
    try:
        number = archive.read_info(path)["fields"].get("Number", "").strip()
    except Exception:  # noqa: BLE001 - a broken archive is reported by apply, the name may still tell the number
        pass
    if _NUMBER.match(number):
        return number
    stem = os.path.basename(path)[:-4]
    sp = det.split_label(stem)
    guess = det.whole_label(stem) or (sp[1] if sp else None)
    return guess if guess and _NUMBER.match(guess) else None


def _folder_files(folder: str) -> tuple[list[str], list[str]]:
    """(cbz names in natural order, other book files that are not CBZ)."""
    cbz, other = [], []
    for e in os.scandir(folder):
        if not e.is_file(follow_symlinks=False) or e.name.startswith("."):
            continue
        low = e.name.lower()
        if low.endswith(".cbz"):
            cbz.append(e.name)
        elif os.path.splitext(low)[1] in NOT_CBZ:
            other.append(e.name)
    return sorted(cbz, key=det.natural_key), sorted(other, key=det.natural_key)


def check_cover(data: bytes) -> tuple[bytes, str]:
    """Validate cover bytes and return (bytes to store, extension). Raises CombineError with a plain message."""
    from PIL import Image
    if not data:
        raise CombineError("The cover file is empty")
    if len(data) > MAX_COVER_BYTES:
        raise CombineError(f"The cover is larger than {MAX_COVER_BYTES // 1024 // 1024} MB")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt, size = img.format, img.size
            if size[0] * size[1] > MAX_COVER_PIXELS:
                raise CombineError("The cover has too many pixels")
            img.verify()
        if fmt in ("JPEG", "PNG", "WEBP"):
            return data, {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[fmt]
        with Image.open(io.BytesIO(data)) as img:        # GIF, BMP, AVIF ...: store as PNG
            out = io.BytesIO()
            img.convert("RGBA" if "A" in img.getbands() else "RGB").save(out, "PNG")
        return out.getvalue(), "png"
    except CombineError:
        raise
    except Exception:  # noqa: BLE001 - Pillow raises many kinds for broken or non-image data
        raise CombineError("The cover is not a readable image") from None


# ------------------------------------------------------------------ cards
async def series_cards(svc: CombineService, lib) -> list[SeriesCard]:
    """One card per series folder of the library: cover id (if Kavita knows it), chapter count, why it cannot be used."""
    rels = await svc.series_folders(lib)
    root = os.path.realpath(lib.path)

    def inspect() -> list[tuple[str, int, str]]:
        out = []
        for rel in rels:
            try:
                cbz, other = _folder_files(os.path.join(root, rel))
            except OSError:
                out.append((rel, 0, "Cannot read this folder"))
                continue
            problem = ""
            if not cbz:
                problem = "No CBZ chapters"
            elif other:
                problem = "Also holds " + ", ".join(sorted({os.path.splitext(n)[1][1:].upper() for n in other})) + \
                          " files; only CBZ can be combined"
            out.append((rel, len(cbz), problem))
        return out
    found = await asyncio.to_thread(inspect)
    known = await kavita_series(svc, lib, [r for r, _, _ in found])
    return [SeriesCard(rel, known[rel].name if rel in known else PurePosixPath(rel.replace("\\", "/")).name,
                       n, problem, known[rel].id if rel in known else None) for rel, n, problem in found]


async def kavita_series(svc: CombineService, lib, rels: list[str]) -> dict[str, KSeries]:
    """Kavita series of the given folders (matched on the end of the folder path); empty when Kavita is not reachable."""
    if lib.kavita_library_id is None or not getattr(svc.kavita, "configured", False):
        return {}
    try:
        all_series = [KSeries.from_dto(d) for d in await svc.kavita.all_series()]
    except Exception as exc:  # noqa: BLE001
        log.warning("Kavita series lookup failed: %s", exc)
        return {}
    mine = [(s, PurePosixPath((s.folder_path or "").replace("\\", "/")).parts) for s in all_series
            if s.library_id == lib.kavita_library_id]
    out = {}
    for rel in rels:
        parts = PurePosixPath(rel.replace("\\", "/")).parts
        for s, fp in mine:
            if parts and fp[-len(parts):] == parts:
                out[rel] = s
                break
    return out


async def folder_covers(svc: CombineService, lib, rels: list[str]) -> list[dict]:
    """Existing covers of the picked series: the Kavita cover and image files lying in the series folder."""
    known = await kavita_series(svc, lib, rels)
    root = os.path.realpath(lib.path)

    def scan() -> list[dict]:
        out = []
        for rel in rels:
            folder = svc.resolve_dir(lib, rel)
            name = PurePosixPath(rel.replace("\\", "/")).name
            if rel in known:
                out.append({"value": f"kavita:{known[rel].id}", "src": f"/tools/cover/{known[rel].id}",
                            "label": f"{name} (Kavita cover)"})
            for e in sorted(os.scandir(folder), key=lambda x: det.natural_key(x.name)):
                if (e.is_file(follow_symlinks=False) and os.path.splitext(e.name)[1].lower() in COVER_EXTS
                        and not e.name.startswith(".")
                        and re.match(r"(cover|folder|poster|thumb|front)", e.name, re.I)):
                    path = os.path.relpath(os.path.join(folder, e.name), root)
                    out.append({"value": f"file:{path}", "label": f"{name}: {e.name}",
                                "src": f"/tools/combine/series/cover-file?library_id={lib.id}&path={_q(path)}"})
        return out
    return await asyncio.to_thread(scan)


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


def read_cover_file(svc: CombineService, lib, path: str, allowed_rels: list[str] | None = None) -> bytes:
    """Bytes of an image that lies directly in a series folder of the library. `allowed_rels` limits the folders."""
    rel = path.replace("\\", "/")
    folder_rel, name = os.path.split(rel)
    if not name or name.startswith(".") or os.path.splitext(name)[1].lower() not in COVER_EXTS:
        raise CombineError("Not an image file")
    if allowed_rels is not None and folder_rel not in [r.replace("\\", "/") for r in allowed_rels]:
        raise CombineError("That cover does not belong to a picked series")
    full = os.path.join(svc.resolve_dir(lib, folder_rel), name)
    root = os.path.realpath(lib.path)
    if os.path.islink(full) or not os.path.isfile(full) or os.path.commonpath([root, os.path.realpath(full)]) != root:
        raise CombineError("Not an image file of this library")
    if os.path.getsize(full) > MAX_COVER_BYTES:
        raise CombineError(f"The cover is larger than {MAX_COVER_BYTES // 1024 // 1024} MB")
    with open(full, "rb") as fh:
        return fh.read()


# ------------------------------------------------------------------ plan
async def plan_series(svc: CombineService, library_id: int, target_name: str,
                      sources: list[SeriesSource]) -> SeriesPlan:
    lib = await svc.library(library_id)
    plan = SeriesPlan(library_id, (target_name or "").strip(), sources=list(sources))
    try:
        plan.target_name = check_target_name(target_name)
    except CombineError as exc:
        plan.blocked.append(str(exc))
    root = os.path.realpath(lib.path)
    if plan.blocked == [] and os.path.lexists(os.path.join(root, plan.target_name)):
        plan.blocked.append(f"A folder named {plan.target_name!r} already exists in {lib.name}")
    if len(sources) < 2:
        plan.blocked.append("Pick at least two series")
    if len(sources) > MAX_SOURCES:
        plan.blocked.append(f"Pick at most {MAX_SOURCES} series")
        return plan
    rels = [s.rel for s in sources]
    if len(set(rels)) != len(rels):
        plan.blocked.append("A series was picked twice")

    def build() -> None:
        used: dict[str, str] = {}
        names: dict[str, str] = {}
        for src in sources:
            label = PurePosixPath(src.rel.replace("\\", "/")).name or src.rel
            try:
                vol = check_volume(src.volume)
            except CombineError as exc:
                plan.blocked.append(f"{label}: {exc}")
                continue
            if vol in used and used[vol] != src.rel:
                plan.blocked.append(f"Volume {vol} is set for both {used[vol]} and {label}")
                continue
            used[vol] = label
            try:
                folder = svc.resolve_dir(lib, src.rel)
                cbz, other = _folder_files(folder)
            except (CombineError, OSError):
                plan.blocked.append(f"{label} is not a series folder of this library")
                continue
            if not cbz:
                plan.blocked.append(f"{label} has no CBZ chapters")
                continue
            if other:
                plan.blocked.append(f"{label} also holds non-CBZ files ({', '.join(other[:3])}); only CBZ can be combined")
                continue
            for fn in cbz:
                path = os.path.join(folder, fn)
                ch = _chapter_of(path)
                if ch is None and len(cbz) == 1:
                    ch = "1"        # a one-shot: its only file is chapter 1
                if ch is None:
                    plan.blocked.append(f"{label}: no chapter number found for {fn}")
                    continue
                dest = dest_filename(plan.target_name or "x", vol, ch)
                if dest.lower() in names:
                    plan.blocked.append(f"{fn} and {names[dest.lower()]} would both become {dest}")
                    continue
                names[dest.lower()] = f"{label}/{fn}"
                st = os.stat(path)
                plan.items.append(PlanItem(path, dest, vol, ch, src.rel, st.st_size, st.st_mtime_ns))
    await asyncio.to_thread(build)
    plan.items.sort(key=lambda i: (int(i.volume), det.natural_key(i.chapter)))
    return plan


# ------------------------------------------------------------------ apply (blocking part)
def _rewrite(src: str, dst: Path, name: str, volume: str, number: str) -> None:
    """Copy a CBZ with its ComicInfo replaced by one carrying Series, Volume and Number."""
    with zipfile.ZipFile(src) as zin:
        archive.check_archive(zin)
        entry = archive.find_entry(zin)
        try:
            root = archive.parse_xml(archive.read_entry(zin, entry)) if entry is not None else None
        except ET.ParseError:
            root = None
        root = ET.Element("ComicInfo") if root is None else root
        archive.apply_changes(root, {"Series": name, "Volume": volume, "Number": number})
        with zipfile.ZipFile(dst, "w", allowZip64=True) as zout:
            for info in zin.infolist():
                if info.is_dir() or (entry is not None and info.filename == entry.filename):
                    continue
                new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                ext = os.path.splitext(info.filename)[1].lower()
                new.compress_type = zipfile.ZIP_STORED if ext in STORED_EXTS else zipfile.ZIP_DEFLATED
                copied = 0
                with zin.open(info) as r, zout.open(new, "w", force_zip64=True) as w:
                    while chunk := r.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > MAX_ENTRY_BYTES:
                            raise CombineError(f"{info.filename} in {os.path.basename(src)} is unreasonably large")
                        w.write(chunk)
            zout.writestr("ComicInfo.xml", archive.to_xml(root), compress_type=zipfile.ZIP_DEFLATED)


def _verify(path: Path, name: str, volume: str, number: str) -> None:
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad is not None:
                raise CombineError(f"verification failed: {bad} is corrupt in {path.name}")
            entry = archive.find_entry(z)
            fields = archive.fields_of(archive.parse_xml(archive.read_entry(z, entry))) if entry else {}
    except zipfile.BadZipFile as exc:
        raise CombineError(f"verification failed: {exc}") from None
    if (fields.get("Series"), fields.get("Volume"), fields.get("Number")) != (name, volume, number):
        raise CombineError(f"verification failed: ComicInfo of {path.name} does not match")


def _build(plan: SeriesPlan, root: str, data_dir: Path, cover: bytes, cover_ext: str, progress) -> list[dict]:
    target = Path(root) / plan.target_name
    try:
        target.mkdir()
    except FileExistsError:
        raise CombineError(f"A folder named {plan.target_name!r} already exists") from None
    trashed: list[dict] = []
    keep = False                            # True when a rollback failed: the new folder may hold the only copy
    try:
        for it in plan.items:               # the sources must still be the ones that were previewed
            try:
                st = os.stat(it.src_path)
            except OSError as e:
                raise CombineError(f"{os.path.basename(it.src_path)} is gone ({e.strerror})") from None
            if it.size and (st.st_size != it.size or st.st_mtime_ns != it.mtime_ns):
                raise CombineError(f"{os.path.basename(it.src_path)} changed since the preview")
        for it in plan.items:
            progress(it.dest_name)
            tmp = target / f".{it.dest_name}.{uuid.uuid4().hex[:8]}{TMP_SUFFIX}"
            try:
                _rewrite(it.src_path, tmp, plan.target_name, str(int(it.volume)), it.chapter)
                _verify(tmp, plan.target_name, str(int(it.volume)), it.chapter)
                os.replace(tmp, target / it.dest_name)
            finally:
                tmp.unlink(missing_ok=True)
        (target / f"cover.{cover_ext}").write_bytes(cover)
        try:
            for it in plan.items:
                tp, size = to_trash(Path(it.src_path), data_dir)
                trashed.append({"original": it.src_path, "trash_path": str(tp), "size": size, "series": it.source_rel})
        except BaseException as exc:
            problems = []
            for t in reversed(trashed):
                try:
                    atomic_move(Path(t["trash_path"]), Path(t["original"]))
                except Exception:  # noqa: BLE001
                    problems.append(Path(t["original"]).name)
            trashed.clear()
            msg = f"could not move a chapter to the trash ({exc}); nothing was changed"
            if problems:
                msg += "; but could not restore: " + ", ".join(problems)
                keep = True
            raise CombineError(msg) from exc
    except BaseException:
        if not keep:
            shutil.rmtree(target, ignore_errors=True)
        raise
    return trashed


# ------------------------------------------------------------------ apply
async def apply_series(svc: CombineService, plan: SeriesPlan, cover: bytes | None, cover_ext: str = "",
                       cover_from: str | None = None) -> dict:
    """Build the new series. Returns {ok, message, dest}; nothing is touched unless everything checks out first."""
    fail = lambda msg: {"ok": False, "message": msg, "dest": ""}   # noqa: E731
    if svc.lock.locked():
        raise CombineBusy("A merge is already running")
    async with svc.lock:
        pipeline_lock = svc.runner.lock_for("pipeline") if svc.runner and "pipeline" in svc.runner.jobs else None
        if pipeline_lock is not None and pipeline_lock.locked():
            raise CombineBusy("The move pipeline is running; try again in a minute")
        if not plan.ready:
            return fail("Refused: " + "; ".join(plan.blocked or ["nothing to combine"]))
        try:
            lib = await svc.library(plan.library_id)
            if cover is None and cover_from:
                cover = await asyncio.to_thread(read_cover_file, svc, lib, cover_from, [s.rel for s in plan.sources])
            if not cover:
                return fail("A cover is required: upload an image or pick one of the existing covers")
            cover, cover_ext = await asyncio.to_thread(check_cover, cover)
        except CombineError as exc:
            return fail(str(exc))
        started = datetime.now(timezone.utc)
        total = len(plan.items)
        svc.state.update(running=True, total=total, done=0, current="", message="")

        def say(name: str) -> None:
            svc.state["done"] = min(total, svc.state["done"] + 1) if svc.state["current"] else 0
            svc.state["current"] = name
        try:
            trashed = await asyncio.to_thread(_build, plan, os.path.realpath(lib.path), svc.data_dir, cover,
                                              cover_ext, say)
        except (CombineError, OSError, ValueError, zipfile.BadZipFile, archive.UnsafeArchive) as exc:
            log.warning("combine series %s failed: %s", plan.target_name, exc)
            return fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("combine series %s crashed", plan.target_name)
            return fail(f"{type(exc).__name__}: {exc}")
        finally:
            svc.state.update(running=False, current="")
        for t in trashed:
            try:
                await svc.store.add_trash(original=Path(t["original"]), trash_path=Path(t["trash_path"]),
                                          size=t["size"], series_id=None, series_name=PurePosixPath(
                                              t["series"].replace("\\", "/")).name, library_id=lib.id,
                                          reason=f"combined into {plan.target_name}")
            except Exception:  # noqa: BLE001 - the files are safe in the trash folder either way
                log.exception("could not record %s in the trash table", t["original"])
        scans = ScanBatch()
        if lib.kavita_library_id is not None:
            scans.libraries.add(lib.kavita_library_id)
        await svc._rescan(scans)
        message = f"{len(plan.sources)} series combined into {plan.target_name} ({len(plan.items)} chapters)"
        svc.state["message"] = message
        async with svc.sm() as s, s.begin():
            s.add(Run(job="combine", started_at=started, finished_at=datetime.now(timezone.utc), status="ok",
                      message=message, details={"results": [{"id": plan.target_name, "ok": True, "message": message}]}))
        return {"ok": True, "message": message, "dest": plan.target_name}


def start_series(svc: CombineService, plan: SeriesPlan, cover: bytes | None, cover_ext: str,
                 cover_from: str | None) -> None:
    """Run apply_series in the background; the page polls `svc.state` like every other combine."""
    if svc.state["running"] or svc.lock.locked():
        raise CombineBusy("A merge is already running")
    svc.state.update(running=True, total=len(plan.items), done=0, current="", message="")

    async def run():
        try:
            res = await apply_series(svc, plan, cover, cover_ext, cover_from)
            svc.state["message"] = res["message"]
        except Exception as exc:  # noqa: BLE001
            log.exception("combine series failed")
            svc.state["message"] = str(exc)
        finally:
            svc.state.update(running=False, current="")
    svc._task = asyncio.create_task(run(), name="combine-series")
