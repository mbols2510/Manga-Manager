"""New series waiting for approval: the panel on Updates, Approve, and "No, already in Kavita" (an alias)."""
from __future__ import annotations

import asyncio
import json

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


async def _entry(request: Request, manga_id: int) -> dict | None:
    return next((e for e in await waiting(request) if e["id"] == manga_id), None)


async def _panel(request: Request, message: str, kind: str = "info"):
    """The panel that is left, in place of whatever was targeted, with a toast and a fresh nav count."""
    resp = await render(request, "_approvals.html", approvals=await waiting(request))
    resp.headers["HX-Retarget"], resp.headers["HX-Reswap"] = "#approvals", "outerHTML"
    resp.headers["HX-Trigger"] = json.dumps({"mm-toast": {"message": message, "kind": kind}, "approvals-changed": True})
    return resp


async def _gone(request: Request):
    return await _panel(request, "That series is not waiting any more.", "error")


async def _series(request: Request, entry: dict) -> list[dict]:
    kavita = request.app.state.kavita
    try:
        return [s for s in await kavita.all_series()
                if s.get("name") and s.get("libraryId") == entry["kavita_library_id"]]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not read the series from Kavita: {exc}") from None


async def _decided(request: Request, message: str):
    """Start a run for what was just let through. A run already going makes the trigger a no-op, and with scheduled
    runs off nothing else would file it."""
    service = request.app.state.pipeline
    stuck = (request.app.state.runner.is_running("pipeline")
             and not await request.app.state.settings_store.get("run.enabled"))
    service.pipeline.scanner.reset_skips()
    service.trigger("pipeline")
    then = "A run is already going: press Run now when it is done." if stuck else "It is filed on the next run."
    return await _panel(request, f"{message} {then}")


@router.get("")
async def panel(request: Request, _: Session = Depends(require_admin_session)):
    return await render(request, "_approvals.html", approvals=await waiting(request))


@router.get("/badge")
async def badge(request: Request, _: Session = Depends(require_admin_session)):
    return await render(request, "_badge.html", count=len(await waiting(request)), badge_url="/approvals/badge",
                        badge_event="approvals-changed", badge_what="waiting for you")


@router.post("/{manga_id:int}/approve")
async def approve(manga_id: int, request: Request, _: Session = Depends(admin_write)):
    if await _entry(request, manga_id) is None:
        return await _gone(request)
    await Approvals(request.app.state.sessionmaker).approve(manga_id)
    return await _decided(request, "Approved.")


@router.get("/{manga_id:int}/alias")
async def alias_form(manga_id: int, request: Request, _: Session = Depends(require_admin_session)):
    entry = await _entry(request, manga_id)
    if entry is None:
        return await _gone(request)
    series = await _series(request, entry)
    best = [c["name"] for c in await asyncio.to_thread(similar_series, entry["title"], series)]
    rest = sorted({s["name"] for s in series} - set(best), key=str.casefold)
    return await render(request, "_approval_alias.html", a=entry, names=best + rest)


@router.post("/{manga_id:int}/alias")
async def alias_save(manga_id: int, request: Request, kavita_name: str = Form(""),
                     sess: Session = Depends(admin_write)):
    entry = await _entry(request, manga_id)
    if entry is None:
        return await _gone(request)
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
    return await _decided(request, "Alias saved.")
