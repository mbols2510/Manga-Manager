"""Aliases page: cover cards, tabs, official / No-official-yet, hide, move chapters (reprocess), preferred preview."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..services import aliases as svc
from .render import render
from .session import Session, admin_write, csrf_protect, require_login

router = APIRouter(prefix="/aliases", include_in_schema=False)


def _err(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


@router.get("")
async def aliases_page(request: Request, _: Session = Depends(require_login)):
    values = await request.app.state.settings_store.all()
    return await render(
        request, "aliases.html", active="aliases", page_title="Aliases",
        blur=list(values["ui.blur_categories"]), mature=list(values["ui.mature_categories"]),
        official_only=bool((values["pipeline.official_library"] or "").strip() or values["pipeline.no_official_categories"]))


@router.get("/data")
async def data(request: Request, sess: Session = Depends(require_login)):
    state = await svc.alias_state(request.app.state.sessionmaker)
    return JSONResponse({**state, "can_edit": sess.user.role == "admin"})


@router.get("/suggestions")
async def suggestions(request: Request, _: Session = Depends(require_login)):
    try:
        return JSONResponse(await svc.suggestions(request.app))
    except Exception as exc:  # noqa: BLE001 - the form still works with typed names
        return JSONResponse({"suwayomi": [], "kavita": [], "manga": [], "error": str(exc)})


@router.get("/similar")
async def similar(title: str, request: Request, _: Session = Depends(require_login)):
    """Kavita series that look like this Suwayomi title (decorations stripped), best first."""
    from ..pipeline.similar import similar_series
    kav = request.app.state.kavita
    if not kav.configured or not title.strip():
        return JSONResponse({"items": []})
    try:
        series = [s for s in await kav.all_series() if s.get("name")]
        libs = {l["id"]: l["name"] for l in await kav.libraries()}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"items": [], "error": str(exc)})
    return JSONResponse({"items": await asyncio.to_thread(similar_series, title, series, libs)})


async def _write(request: Request, sess: Session, action):
    try:
        await action(request.app.state.sessionmaker, await _body(request), sess.user.username)
    except svc.AliasError as exc:
        return _err(str(exc), exc.status)
    return await data(request, sess)


@router.post("/save")
async def save(request: Request, sess: Session = Depends(admin_write)):
    async def go(sm, b, user):
        await svc.save_alias(sm, suwayomi_title=b.get("suwayomi_title"), kavita_name=b.get("kavita_name"),
                             rank=b.get("rank"), previous=b.get("previous"), user=user)
    return await _write(request, sess, go)


@router.post("/delete")
async def delete(request: Request, sess: Session = Depends(admin_write)):
    async def go(sm, b, user):
        await svc.delete_alias(sm, b.get("suwayomi_title") or "")
    return await _write(request, sess, go)


@router.post("/hide")
async def hide(request: Request, sess: Session = Depends(admin_write)):
    async def go(sm, b, user):
        await svc.set_hidden(sm, b.get("suwayomi_title"), True)
    return await _write(request, sess, go)


@router.post("/unhide")
async def unhide(request: Request, sess: Session = Depends(admin_write)):
    async def go(sm, b, user):
        await svc.set_hidden(sm, b.get("suwayomi_title"), False)
    return await _write(request, sess, go)


@router.post("/reprocess")
async def reprocess(request: Request, sess: Session = Depends(admin_write)):
    from ..pipeline import services
    b = await _body(request)
    try:
        title = svc.clean_title(b.get("suwayomi_title"))
    except svc.AliasError as exc:
        return _err(str(exc))
    if not title:
        return _err("Which alias?")
    apply = bool(b.get("apply"))
    if apply and request.app.state.runner.is_running("pipeline"):
        return _err("A run is moving files right now. Try again in a minute.", 409)
    try:
        return JSONResponse(await services.reprocess_alias(request.app.state.pipeline.pipeline, title, apply=apply))
    except Exception as exc:  # noqa: BLE001
        return _err(f"Reprocessing failed: {exc}", 500)


@router.post("/preferred-preview")
async def preferred_preview(request: Request, _: Session = Depends(csrf_protect)):
    from ..pipeline import services
    try:
        title = svc.clean_title((await _body(request)).get("suwayomi_title"))
    except svc.AliasError as exc:
        return _err(str(exc))
    if not title:
        return _err("Which title?")
    try:
        return JSONResponse(await services.preview_preferred(request.app.state.pipeline.pipeline, title))
    except Exception as exc:  # noqa: BLE001
        return _err(f"Preview failed: {exc}", 500)
