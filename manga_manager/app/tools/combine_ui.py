"""Combine CBZ pages: /tools/combine. Everyone logged in can look; only admins scan-and-approve."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ..ui.render import render
from .cbz_pages import tool_page
from ..ui.session import Session, admin_write, require_login
from .combine import CombineBusy, CombineService
from .combine_merge import CombineError

router = APIRouter(prefix="/tools/combine", include_in_schema=False)


def svc(request: Request) -> CombineService:
    return request.app.state.combine


def _trigger(**events) -> dict:
    return {"HX-Trigger": json.dumps(events)}


async def _page_ctx(request: Request) -> dict:
    s = svc(request)
    groups = [g for g in s.listing() if g.kind != "manual"]
    return {"groups": groups, "ready": sum(1 for g in groups if g.ready), "libraries": await s.libraries(),
            "state": s.state, "history": await s.history()}


@router.get("")
async def page(request: Request, _: Session = Depends(require_login)):
    return await tool_page(request, "combine.html", "combine", "Combine CBZ", **await _page_ctx(request))


@router.get("/groups")
async def groups(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_combine_groups.html", **await _page_ctx(request))


@router.post("/scan")
async def scan(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    lib = str(form.get("library_id") or "")
    try:
        out = await svc(request).scan(int(lib) if lib.isdigit() else None)
    except CombineError as exc:
        raise HTTPException(400, str(exc)) from None
    resp = await render(request, "_combine_groups.html", **await _page_ctx(request))
    resp.headers.update(_trigger(**{"mm-toast": f"Found {out['groups']} chapter group{'s' if out['groups'] != 1 else ''}"}))
    return resp


@router.post("/approve")
async def approve(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    s = svc(request)
    ids = list(dict.fromkeys(form.getlist("ids")))
    if form.get("all"):
        ids = [g.id for g in s.listing() if g.ready and g.kind != "manual"]
    if not ids:
        raise HTTPException(400, "Nothing is ready to combine")
    unknown = [i for i in ids if i not in s.groups]
    if unknown:
        raise HTTPException(400, "These groups are no longer listed; scan again")
    try:
        s.start(ids)
    except CombineBusy as exc:
        raise HTTPException(409, str(exc)) from None
    return await render(request, "_combine_progress.html", state=s.state, results=[])


@router.get("/progress")
async def progress(request: Request, _: Session = Depends(require_login)):
    s = svc(request)
    resp = await render(request, "_combine_progress.html", state=s.state, results=[])
    if not s.state["running"] and request.headers.get("hx-request") and request.query_params.get("was") == "1":
        resp.headers.update(_trigger(**{"combine-changed": True, "mm-toast": s.state["message"] or "Done"}))
    return resp


# ------------------------------------------------------------------ manual
@router.get("/manual/folders")
async def manual_folders(request: Request, library_id: int = 0, _: Session = Depends(require_login)):
    s = svc(request)
    try:
        lib = await s.library(library_id)
    except CombineError:
        return Response("")
    return await render(request, "_combine_folders.html", folders=await s.series_folders(lib), lib=lib)


@router.get("/manual/files")
async def manual_files(request: Request, library_id: int = 0, rel: str = "", _: Session = Depends(require_login)):
    s = svc(request)
    try:
        lib = await s.library(library_id)
        files = await s.folder_files(lib, rel)
    except CombineError as exc:
        raise HTTPException(400, str(exc)) from None
    return await render(request, "_combine_files.html", files=files, lib=lib, rel=rel)


@router.post("/manual/preview")
async def manual_preview(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    try:
        g = await svc(request).manual_group(int(form.get("library_id") or 0), str(form.get("rel") or ""),
                                            [str(n) for n in form.getlist("files")], str(form.get("dest") or ""),
                                            str(form.get("number") or ""))
    except (CombineError, ValueError) as exc:
        return await render(request, "_combine_card.html", status_code=422, g=None, error=str(exc))
    return await render(request, "_combine_card.html", g=g, error="", manual=True)
