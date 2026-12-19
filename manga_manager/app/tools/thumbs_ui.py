"""Thumbnail cleanup tab: preview, clean, restore a batch."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .ui_common import human_size, page, toast

router = APIRouter(prefix="/tools/thumbs", include_in_schema=False)


def cleaner(request: Request):
    return request.app.state.tools.thumbs


async def _ctx(request: Request, mode: str = "result", tries: int = 0) -> dict:
    c = cleaner(request)
    cfg = await c.settings.all()
    return {"res": await c.result(dry=mode == "preview"), "mode": mode, "running": c.running, "tries": max(tries, 0),
            "batches": [b for b in await c.batches() if not b.get("purged")][:10], "human_size": human_size,
            "scheduled": bool(cfg["thumbs.enabled"]), "every": int(cfg["thumbs.every_days"]),
            "keep": int(cfg["thumbs.keep_days"]), "scope": cfg["thumbs.scope"]}


@router.get("")
async def thumbs_page(request: Request, _: Session = Depends(require_login)):
    return await page(request, "tools/thumbs.html", "thumbs", "Thumbnail cleanup", **await _ctx(request))


@router.get("/list")
async def thumbs_list(request: Request, mode: str = "result", tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_thumbs_list.html", **await _ctx(request, mode, tries))


async def _start(request: Request, job: str, mode: str, message: str):
    request.app.state.tools.trigger(job)
    resp = await render(request, "tools/_thumbs_list.html", **await _ctx(request, mode, 5))
    resp.headers.update(toast(message, "info"))
    return resp


@router.post("/preview")
async def preview(request: Request, _: Session = Depends(admin_write)):
    return await _start(request, "thumbs-preview", "preview", "Comparing thumbnails with Suwayomi…")


@router.post("/run")
async def run_now(request: Request, _: Session = Depends(admin_write)):
    return await _start(request, "thumbs-manual", "result", "Cleaning up thumbnails…")


@router.post("/restore/{batch}")
async def restore(request: Request, batch: str, session: Session = Depends(admin_write)):
    try:
        out = await cleaner(request).restore(batch, actor=getattr(session, "username", "admin"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    resp = await render(request, "tools/_thumbs_list.html", **await _ctx(request))
    resp.headers.update(toast(f"Restored {out['restored']} thumbnail(s)", "ok"))
    return resp
