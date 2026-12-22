"""CBZ editor pages: /tools/cbz. Viewers can look and download, admins upload, edit and remove."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from ..ui.render import render
from .cbz_pages import tool_page
from ..ui.session import Session, admin_write, csrf_protect, require_login
from ..pipeline.moves import to_trash
from . import archive
from .cbz import CBZ_MIMETYPE, MAX_BULK_FILES, CbzError, CbzStore
from .combine import ScanBatch
from .combine_merge import CombineError
from .doubles import CBZ_REPLACED

router = APIRouter(prefix="/tools/cbz", include_in_schema=False)

BULK_TYPES = {"set": "Set to", "number": "Number in order", "regex": "Find and replace"}


def store(request: Request) -> CbzStore:
    return request.app.state.cbz


@contextmanager
def _applying(request: Request):
    state = request.app.state
    state.cbz_applying = getattr(state, "cbz_applying", 0) + 1
    try:
        yield
    finally:
        state.cbz_applying -= 1


def toast(message: str, kind: str = "ok", **events) -> dict:
    return {"HX-Trigger": json.dumps({"cbz-changed": True, "mm-toast": {"message": message, "kind": kind}, **events})}


async def _max_bytes(request: Request) -> int:
    return max(1, int(await request.app.state.settings_store.get("cbz.max_upload_mb"))) * 1024 * 1024


def _fail(exc: CbzError):
    return HTTPException(exc.status, str(exc))


async def _run(fn, *a):
    try:
        return await asyncio.to_thread(fn, *a)
    except CbzError as exc:
        raise _fail(exc) from None


@router.get("")
async def page(request: Request, mode: str = "edit", sess: Session = Depends(require_login)):
    mode = mode if mode in ("edit", "parts", "series") else "edit"
    # A fresh page starts empty; htmx refreshes use /list. Viewers never remove anything.
    if (mode == "edit" and sess.user.role == "admin" and request.headers.get("hx-request") != "true"
            and not getattr(request.app.state, "cbz_applying", 0)):
        await _run(store(request).clear)
    ctx = {"mode": mode, "libraries": await _libraries(request)}
    if mode == "edit":
        ctx.update(files=await _run(store(request).list),
                   max_mb=(await _max_bytes(request)) // (1024 * 1024))
    elif mode == "parts":
        from .combine_ui import _page_ctx
        ctx.update(await _page_ctx(request))
    return await tool_page(request, "cbz.html", "cbz", "CBZ tools", **ctx)


@router.get("/list")
async def listing(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_cbz_list.html", files=await _run(store(request).list))


@router.post("/upload")
async def upload(request: Request, files: list[UploadFile] = File(default=[]), _: Session = Depends(admin_write)):
    limit = await _max_bytes(request)
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > limit + 1024 * 1024:
        raise _fail(CbzError(f"Upload is larger than the {limit // (1024 * 1024)} MB limit", 413))
    if not files:
        raise _fail(CbzError("No files were sent"))
    results, written = [], 0
    for f in files:
        info, written = await asyncio.to_thread(store(request).add, f.filename or "", f.file, limit, written)
        results.append(info)
        if written > limit:
            break
    bad = [r for r in results if r.get("error")]
    ok = len(results) - len(bad)
    msg = f"Added {ok} file{'s' if ok != 1 else ''}" + (f"; skipped {len(bad)}" if bad else "")
    resp = await render(request, "_cbz_list.html", files=await _run(store(request).list), problems=bad)
    resp.headers.update(toast(msg, "error" if bad and not ok else "ok"))
    return resp


# ------------------------------------------------------------------ pick from a library (same idea as Combine CBZ)
async def _libraries(request: Request):
    return await request.app.state.combine.libraries()


@router.get("/library/folders")
async def library_folders(request: Request, library_id: int = 0, _: Session = Depends(require_login)):
    combine = request.app.state.combine
    try:
        lib = await combine.library(library_id)
    except CombineError:
        return Response("")
    return await render(request, "_cbz_lib_folders.html", folders=await combine.series_folders(lib), lib=lib)


@router.get("/library/files")
async def library_files(request: Request, library_id: int = 0, rel: str = "", _: Session = Depends(require_login)):
    combine = request.app.state.combine
    try:
        lib = await combine.library(library_id)
        files = await combine.folder_files(lib, rel)
    except CombineError as exc:
        raise _fail(CbzError(str(exc))) from None
    return await render(request, "_cbz_lib_files.html", files=files, lib=lib, rel=rel)


@router.post("/library/add")
async def library_add(request: Request, _: Session = Depends(admin_write)):
    """Copy the ticked library files into the editor. The library is only read."""
    form = await request.form()
    combine = request.app.state.combine
    names = list(dict.fromkeys(str(n) for n in form.getlist("files")))
    if not names:
        raise _fail(CbzError("Tick at least one file first"))
    if len(names) > MAX_BULK_FILES:
        raise _fail(CbzError("Too many files"))
    try:
        lib = await combine.library(int(form.get("library_id") or 0))
        rel = str(form.get("rel") or "")
        folder = combine.resolve_dir(lib, rel)
    except (CombineError, ValueError) as exc:
        raise _fail(CbzError(str(exc))) from None
    limit = await _max_bytes(request)
    results = []
    for n in names:
        if n != os.path.basename(n) or not n.lower().endswith(".cbz") or n.startswith("."):
            results.append({"name": n, "error": "Not a .cbz file of this folder"})
            continue
        origin = {"library_id": lib.id, "rel": rel}
        results.append(await asyncio.to_thread(store(request).add_from_library, Path(folder) / n, origin, limit))
    bad = [r for r in results if r.get("error")]
    ok = len(results) - len(bad)
    resp = await render(request, "_cbz_list.html", files=await _run(store(request).list), problems=bad)
    resp.headers.update(toast(f"Added {ok} file{'s' if ok != 1 else ''} from {lib.name}" + (f"; skipped {len(bad)}" if bad else ""),
                              "error" if bad and not ok else "ok"))
    return resp


def _replace_in_library(src: Path, target: Path, data_dir: Path) -> tuple[Path, int]:
    """Back the library file up to the trash (a hard link when possible), then swap the edited copy in atomically."""
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.mmtmp")
    try:
        shutil.copyfile(src, tmp)
        trashed, size = to_trash(target, data_dir, copy=True)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return trashed, size


async def _save_to_library(request: Request, file_id: str, scans: ScanBatch, found: dict):
    """Replace the library file this one was copied from with the edited copy. The old file goes to the trash
    (Doubles > Trash restores it). Refused when the library file changed since it was picked."""
    combine = request.app.state.combine
    cbz = store(request)
    origin = await _run(cbz.origin, file_id)
    if not origin:
        raise _fail(CbzError("This file did not come from a library, so there is nothing to save back to"))
    pipeline_lock = request.app.state.runner.lock_for("pipeline")
    if pipeline_lock.locked() or combine.lock.locked():
        busy = "The move pipeline is running" if pipeline_lock.locked() else "A merge is running"
        raise _fail(CbzError(f"{busy}; try again in a minute", 409))
    async with combine.lock:
        try:
            lib = await combine.library(int(origin["library_id"]))
            folder = combine.resolve_dir(lib, origin["rel"])
        except CombineError as exc:
            raise _fail(CbzError(str(exc))) from None
        target = Path(folder) / origin["name"]
        try:
            st = target.lstat()
        except OSError:
            raise _fail(CbzError("The original is no longer in the library", 409)) from None
        if not stat.S_ISREG(st.st_mode) or (st.st_size, st.st_mtime_ns) != (origin["size"], origin["mtime_ns"]):
            raise _fail(CbzError("The file changed in the library since you picked it. Remove it here and pick it again", 409))
        src = await _run(cbz.path, file_id)
        data_dir = Path(request.app.state.settings.data_dir)
        try:
            trashed, size = await asyncio.to_thread(_replace_in_library, src, target, data_dir)
        except OSError as exc:
            raise _fail(CbzError(f"Could not write to the library: {exc.strerror or exc}", 500)) from None
        if folder not in found:      # one Kavita lookup per series folder, not per file
            found[folder] = await combine._find_series(lib, SimpleNamespace(series_dir=folder))
        series = found[folder]
        await request.app.state.pipeline.pipeline.store.add_trash(
            original=target, trash_path=trashed, size=size, series_id=series.id if series else None,
            series_name=series.name if series else Path(folder).name,
            library_id=lib.kavita_library_id, reason=CBZ_REPLACED)
        new = target.stat()
        await _run(cbz.set_origin, file_id, {**origin, "size": new.st_size, "mtime_ns": new.st_mtime_ns})
        await _run(cbz.set_dirty, file_id, False)
    if series:
        scans.series.setdefault(series.library_id, {})[series.id] = series.name
    elif lib.kavita_library_id is not None:
        scans.libraries.add(lib.kavita_library_id)
    return lib


async def _save_all(request: Request, ids: list[str]) -> tuple[int, str]:
    """Write the edited library picks among `ids` back. -> (files saved, first problem). One rescan per series."""
    scans, saved, problem, found = ScanBatch(), 0, "", {}
    for file_id in ids:
        cbz = store(request)
        if not (cbz.is_dirty(file_id) and await _run(cbz.origin, file_id)):
            continue
        try:
            await _save_to_library(request, file_id, scans, found)
            saved += 1
        except HTTPException as exc:
            problem = problem or str(exc.detail)
    _rescan_later(request, scans)
    return saved, problem


def _rescan_later(request: Request, scans: ScanBatch) -> None:
    tasks = request.app.state.bg_tasks
    task = asyncio.create_task(request.app.state.combine._rescan(scans))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _saved_message(done: str, saved: int, problem: str) -> dict:
    """The toast after an edit: what was written to the library, and what stayed only in the editor."""
    message = done + (f". Saved to the library: {saved}; the old files are in the trash" if saved else "")
    if problem:
        message += f". Not saved to the library: {problem}"
    return {"HX-Trigger": json.dumps({"cbz-changed": True, "mm-saved": True,
                                      "mm-toast": {"message": message, "kind": "error" if problem else "ok"}})}


@router.post("/f/{file_id}/save-back")
async def save_back(file_id: str, request: Request, _: Session = Depends(admin_write)):
    scans = ScanBatch()
    lib = await _save_to_library(request, file_id, scans, {})
    _rescan_later(request, scans)
    return Response(status_code=204, headers=toast(f"Saved to {lib.name}. The old file is in the trash"))


@router.get("/f/{file_id}")
async def edit_form(file_id: str, request: Request, _: Session = Depends(require_login)):
    info = await _run(store(request).describe, file_id)
    basics = ("Series", "Title", "Volume", "Number", "Summary")
    credits = ("Writer", "Penciller", "Inker", "Colorist", "Letterer", "CoverArtist", "Editor", "Translator")
    other = [field for field in archive.SIMPLE_FIELDS if field not in basics and field not in credits]
    return await render(request, "_cbz_edit.html", f=info, basics=basics, credits=credits, other=other,
                        from_library=bool(await _run(store(request).origin, file_id)))


@router.post("/f/{file_id}")
async def save(file_id: str, request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    info = await _run(store(request).describe, file_id)
    if info["error"]:
        raise _fail(CbzError(info["error"]))
    changes = {k: str(form.get(f"f_{k}") or "").strip() for k in archive.SIMPLE_FIELDS if f"f_{k}" in form}
    changes = {k: v for k, v in changes.items() if info["fields"].get(k, "") != v}
    if changes:
        await _run(store(request).edit, file_id, changes)
    with _applying(request):
        saved, problem = await _save_all(request, [file_id])
    return Response(status_code=204, headers=_saved_message(
        f"Saved {len(changes)} change{'s' if len(changes) != 1 else ''}", saved, problem))


@router.delete("/f/{file_id}")
async def remove(file_id: str, request: Request, _: Session = Depends(admin_write)):
    await _run(store(request).remove, file_id)
    return Response(status_code=204, headers=toast("Removed"))


@router.post("/remove")
async def remove_many(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    ids = form.getlist("ids")
    if form.get("all"):
        await _run(store(request).clear)
    else:
        for i in ids:
            await _run(store(request).remove, i)
    return Response(status_code=204, headers=toast("Removed"))


@router.get("/f/{file_id}/download")
async def download_one(file_id: str, request: Request, _: Session = Depends(require_login)):
    p: Path = await _run(store(request).path, file_id)
    if not await _run(store(request).origin, file_id):     # a library pick stays unsaved until it is in the library
        await _run(store(request).set_dirty, file_id, False)
    return FileResponse(p, media_type=CBZ_MIMETYPE, filename=p.name)


@router.post("/download")
async def download_many(request: Request):
    await csrf_protect(request, await require_login(request))
    form = await request.form()
    ids = list(form.getlist("ids"))
    tmp = await _run(store(request).zip_selected, ids)
    for i in ids:
        if not await _run(store(request).origin, i):
            await _run(store(request).set_dirty, i, False)
    return FileResponse(tmp, media_type="application/zip", filename="edited-cbz.zip",
                        background=BackgroundTask(lambda: os.path.exists(tmp) and os.unlink(tmp)))


# ------------------------------------------------------------------ bulk
def parse_ops(form) -> list[dict]:
    ops = []
    for i in range(0, 40):
        typ = form.get(f"op-{i}-type")
        if not typ:
            continue
        op = {"type": typ, "field": form.get(f"op-{i}-field") or ""}
        if typ == "set":
            op["value"] = form.get(f"op-{i}-value") or ""
        elif typ == "number":
            op.update(start=form.get(f"op-{i}-start") or "1", step=form.get(f"op-{i}-step") or "1",
                      pad=form.get(f"op-{i}-pad") or "0")
        elif typ == "regex":
            op.update(find=form.get(f"op-{i}-find") or "", replace=form.get(f"op-{i}-replace") or "",
                      ignore_case=bool(form.get(f"op-{i}-icase")))
        ops.append(op)
    return ops


@router.post("/bulk/form")
async def bulk_form(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    ids = list(dict.fromkeys(form.getlist("ids")))
    if not ids:
        raise _fail(CbzError("Tick at least one file first"))
    return await render(request, "_cbz_bulk.html", ids=ids, fields=archive.SIMPLE_FIELDS, types=BULK_TYPES)


@router.post("/bulk/{mode}")
async def bulk_run(mode: str, request: Request, _: Session = Depends(admin_write)):
    if mode not in ("preview", "apply"):
        return Response(status_code=404)
    form = await request.form()
    ids = list(dict.fromkeys(form.getlist("ids")))
    ops = parse_ops(form)
    if not ops:
        raise _fail(CbzError("Add at least one operation"))
    with _applying(request) if mode == "apply" else nullcontext():
        try:
            result = await asyncio.to_thread(store(request).bulk, ids, ops, mode == "preview")
        except CbzError as exc:
            return await render(request, "_cbz_bulk_result.html", status_code=422, error=str(exc), preview=[])
        if mode == "apply":
            saved, problem = await _save_all(request, [r["id"] for r in result])
    if mode == "apply":
        return Response(status_code=204, headers=_saved_message(
            f"Updated {sum(1 for r in result if r['changed'])} file(s)", saved, problem))
    return await render(request, "_cbz_bulk_result.html", preview=result, error="")
