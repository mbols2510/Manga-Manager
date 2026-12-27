"""New series waiting for approval: the panel on Updates, Approve, and "No, already in Kavita" (an alias)."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from ..pipeline.approvals import Approvals
from ..pipeline.similar import similar_series
from ..services import aliases
from .render import render
from .session import Session, admin_write, require_admin_session

router = APIRouter(prefix="/approvals", include_in_schema=False)


async def waiting(request: Request) -> list[dict]:
    """What the panel and the nav count show: nothing while approval is switched off."""
    if not await request.app.state.settings_store.get("pipeline.approve_new"):
        return []
    return await Approvals(request.app.state.sessionmaker).pending()


async def _entry(request: Request, manga_id: int) -> dict:
    for entry in await waiting(request):
        if entry["id"] == manga_id:
            return entry
    raise HTTPException(404, "That series is not waiting (any more). Reload the page.")


async def _series(request: Request, entry: dict) -> list[dict]:
    kavita = request.app.state.kavita
    try:
        return [s for s in await kavita.all_series()
                if s.get("name") and s.get("libraryId") == entry["kavita_library_id"]]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not read the series from Kavita: {exc}") from None


async def _decided(request: Request, message: str):
    """Start a run for what was just let through and answer with the panel that is left."""
    service = request.app.state.pipeline
    service.pipeline.scanner.reset_skips()
    service.trigger("pipeline")
    resp = await render(request, "_approvals.html", approvals=await waiting(request))
    resp.headers["HX-Trigger"] = f'{{"mm-toast": "{message}", "approvals-changed": true}}'
    return resp


@router.get("")
async def panel(request: Request, _: Session = Depends(require_admin_session)):
    return await render(request, "_approvals.html", approvals=await waiting(request))


@router.get("/badge")
async def badge(request: Request, _: Session = Depends(require_admin_session)):
    return await render(request, "_badge.html", count=len(await waiting(request)), badge_url="/approvals/badge",
                        badge_event="approvals-changed", badge_what="waiting for you")


@router.post("/{manga_id:int}/approve")
async def approve(manga_id: int, request: Request, _: Session = Depends(admin_write)):
    await _entry(request, manga_id)
    await Approvals(request.app.state.sessionmaker).approve(manga_id)
    return await _decided(request, "Approved. It is filed on the next run.")


@router.get("/{manga_id:int}/alias")
async def alias_form(manga_id: int, request: Request, _: Session = Depends(require_admin_session)):
    entry = await _entry(request, manga_id)
    series = await _series(request, entry)
    best = [c["name"] for c in await asyncio.to_thread(similar_series, entry["title"], series)]
    rest = sorted({s["name"] for s in series} - set(best), key=str.casefold)
    return await render(request, "_approval_alias.html", a=entry, names=best + rest)


@router.post("/{manga_id:int}/alias")
async def alias_save(manga_id: int, request: Request, kavita_name: str = Form(""),
                     sess: Session = Depends(admin_write)):
    entry = await _entry(request, manga_id)
    wanted = " ".join(kavita_name.split()).casefold()
    name = next((s["name"] for s in await _series(request, entry)
                 if " ".join(s["name"].split()).casefold() == wanted), None)
    if name is None:
        raise HTTPException(422, "Pick a series from the list.")
    try:
        await aliases.save_alias(request.app.state.sessionmaker, suwayomi_title=entry["title"], kavita_name=name,
                                 user=sess.user.username)
    except aliases.AliasError as exc:
        raise HTTPException(422, str(exc)) from None
    await Approvals(request.app.state.sessionmaker).forget(manga_id)
    return await _decided(request, "Alias saved. It is filed on the next run.")
