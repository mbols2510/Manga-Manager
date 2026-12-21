"""Combine CBZ pages: /tools/combine. Everyone logged in can look; only admins scan-and-approve."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response

from ..ui.render import render
from .cbz_pages import tool_page
from ..ui.session import Session, admin_write, require_login
from .combine import CombineBusy, CombineService
from . import combine_series as series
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
    return RedirectResponse("/tools/cbz?mode=parts", status_code=307)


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


# ------------------------------------------------------------------ combine series
# Fragments for the "Combine series" panel: the panel itself, the series cards, the existing covers, the plan.
async def _series_panel_ctx(request: Request) -> dict:
    return {"libraries": await svc(request).libraries(), "state": svc(request).state}


@router.get("/series")
async def series_panel(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_series_panel.html", **await _series_panel_ctx(request))


@router.get("/series/list")
async def series_list(request: Request, library_id: int = 0, _: Session = Depends(require_login)):
    s = svc(request)
    try:
        lib = await s.library(library_id)
    except CombineError:
        return Response("")
    return await render(request, "_series_pick.html", cards=await series.series_cards(s, lib), lib=lib)


@router.get("/series/covers")
async def series_covers(request: Request, library_id: int = 0, rel: list[str] = Query(default=[]),
                        _: Session = Depends(require_login)):
    s = svc(request)
    try:
        lib = await s.library(library_id)
        covers = await series.folder_covers(s, lib, list(dict.fromkeys(rel))[:series.MAX_SOURCES])
    except CombineError as exc:
        raise HTTPException(400, str(exc)) from None
    return await render(request, "_series_covers.html", covers=covers, picked=len(rel))


@router.get("/series/cover-file")
async def series_cover_file(request: Request, library_id: int = 0, path: str = "", _: Session = Depends(require_login)):
    s = svc(request)
    try:
        lib = await s.library(library_id)
        data = await asyncio.to_thread(series.read_cover_file, s, lib, path)
        data, ext = await asyncio.to_thread(series.check_cover, data)
    except CombineError:
        return Response(status_code=404)
    mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[ext]
    return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=300"})


def _series_form(form) -> tuple[int, str, list[series.SeriesSource]]:
    rels, vols = [str(r) for r in form.getlist("rel")], [str(v) for v in form.getlist("volume")]
    if len(rels) != len(vols):
        raise CombineError("Every picked series needs a volume number")
    lib = str(form.get("library_id") or "")
    if not lib.isdigit():
        raise CombineError("Choose a library")
    return int(lib), str(form.get("target") or ""), [series.SeriesSource(r, v) for r, v in zip(rels, vols)]


def _grouped(plan: series.SeriesPlan) -> list[dict]:
    out: dict[str, dict] = {}
    for it in plan.items:
        g = out.setdefault(it.volume, {"volume": it.volume, "source": it.source_rel, "files": []})
        g["files"].append(it)
    return [out[k] for k in sorted(out, key=int)]


def _cover_choice(form) -> str | None:
    """What the user chose as the cover, in words (None when nothing): an uploaded file or one of the existing covers."""
    upload, pick = form.get("cover"), str(form.get("cover_from") or "")
    if upload is not None and getattr(upload, "filename", ""):
        return f"uploaded image {upload.filename}"
    if pick.startswith("kavita:"):
        return "the Kavita cover of a picked series"
    if pick.startswith("file:"):
        return "existing file " + pick[5:].replace("\\", "/").rsplit("/", 1)[-1]
    return None


@router.post("/series/preview")
async def series_preview(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    try:
        lib_id, target, sources = _series_form(form)
        plan = await series.plan_series(svc(request), lib_id, target, sources)
    except CombineError as exc:
        return await render(request, "_series_plan.html", status_code=422, plan=None, groups=[], error=str(exc))
    cover = _cover_choice(form)
    if cover is None:
        plan.blocked.append("Choose a cover: pick one of the existing covers or upload an image (step 3)")
    return await render(request, "_series_plan.html", status_code=200 if plan.ready else 422, plan=plan,
                        groups=_grouped(plan), error="", lib=await svc(request).library(lib_id), cover=cover)


async def _kavita_cover(request: Request, lib, sources: list[series.SeriesSource], sid: str) -> bytes:
    """Bytes of the Kavita cover of one of the picked series (never an arbitrary Kavita id)."""
    s = svc(request)
    known = await series.kavita_series(s, lib, [x.rel for x in sources])
    if not sid.isdigit() or int(sid) not in {k.id for k in known.values()}:
        raise CombineError("That cover does not belong to a picked series")
    resp = await s.kavita.request("GET", "/api/image/series-cover", params={"seriesId": int(sid), "apiKey": s.kavita.api_key})
    return resp.content


@router.post("/series/apply")
async def series_apply(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    s = svc(request)
    try:
        lib_id, target, sources = _series_form(form)
        plan = await series.plan_series(s, lib_id, target, sources)
    except CombineError as exc:
        raise HTTPException(400, str(exc)) from None
    if not plan.ready:
        raise HTTPException(400, "Refused: " + "; ".join(plan.blocked))
    upload, pick = form.get("cover"), str(form.get("cover_from") or "")
    try:
        lib = await s.library(lib_id)
        if upload is not None and getattr(upload, "filename", ""):
            data = await upload.read(series.MAX_COVER_BYTES + 1)
        elif pick.startswith("kavita:"):
            data = await _kavita_cover(request, lib, sources, pick[7:])
        elif pick.startswith("file:"):
            data = await asyncio.to_thread(series.read_cover_file, s, lib, pick[5:], [x.rel for x in sources])
        else:
            raise CombineError("A cover is required: upload an image or pick one of the existing covers")
        data, ext = await asyncio.to_thread(series.check_cover, data)
    except CombineError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        series.start_series(s, plan, data, ext, None)
    except CombineBusy as exc:
        raise HTTPException(409, str(exc)) from None
    return await render(request, "_combine_progress.html", state=s.state, results=[])
