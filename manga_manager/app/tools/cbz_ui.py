"""CBZ editor pages: /tools/cbz. Viewers can look and download, admins upload, edit and remove."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from ..ui.render import render
from .cbz_pages import tool_page
from ..ui.session import Session, admin_write, csrf_protect, require_login
from . import archive
from .cbz import CBZ_MIMETYPE, CbzError, CbzStore

router = APIRouter(prefix="/tools/cbz", include_in_schema=False)

BULK_TYPES = {"set": "Set to", "number": "Number in order", "regex": "Find and replace"}


def store(request: Request) -> CbzStore:
    return request.app.state.cbz


def toast(message: str, kind: str = "ok", **events) -> dict:
    return {"HX-Trigger": json.dumps({"cbz-changed": True, "mm-toast": {"message": message, "kind": kind}, **events})}


async def _max_bytes(request: Request) -> int:
    return max(1, int(await request.app.state.settings_store.get("cbz.max_upload_mb"))) * 1024 * 1024


def _fail(exc: CbzError):
    from fastapi import HTTPException
    return HTTPException(exc.status, str(exc))


async def _run(fn, *a):
    try:
        return await asyncio.to_thread(fn, *a)
    except CbzError as exc:
        raise _fail(exc) from None


@router.get("")
async def page(request: Request, _: Session = Depends(require_login)):
    return await tool_page(request, "cbz.html", "cbz", "CBZ editor",
                        files=await _run(store(request).list),
                        max_mb=(await _max_bytes(request)) // (1024 * 1024))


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


@router.get("/f/{file_id}")
async def edit_form(file_id: str, request: Request, _: Session = Depends(require_login)):
    info = await _run(store(request).describe, file_id)
    return await render(request, "_cbz_edit.html", f=info, fields=archive.SIMPLE_FIELDS)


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
    return Response(status_code=204, headers={
        "HX-Trigger": json.dumps({"cbz-changed": True, "mm-saved": True,
                                  "mm-toast": f"Saved {len(changes)} change{'s' if len(changes) != 1 else ''}"})})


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
    return FileResponse(p, media_type=CBZ_MIMETYPE, filename=p.name)


@router.post("/download")
async def download_many(request: Request):
    await csrf_protect(request, await require_login(request))
    form = await request.form()
    tmp = await _run(store(request).zip_selected, list(form.getlist("ids")))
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
    try:
        result = await asyncio.to_thread(store(request).bulk, ids, ops, mode == "preview")
    except CbzError as exc:
        return await render(request, "_cbz_bulk_result.html", status_code=422, error=str(exc), preview=[])
    if mode == "apply":
        return Response(status_code=204, headers={
            "HX-Trigger": json.dumps({"cbz-changed": True, "mm-saved": True,
                                      "mm-toast": f"Updated {sum(1 for r in result if r)} file(s)"})})
    return await render(request, "_cbz_bulk_result.html", preview=result, error="")
