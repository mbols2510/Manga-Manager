"""Media issues tab: Kavita's CBZ problems, repair them now, and what the automatic repair did."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .ui_common import page, toast

log = logging.getLogger(__name__)
router = APIRouter(prefix="/tools/media", include_in_schema=False)


def fixer(request: Request):
    return request.app.state.tools.media


async def _ctx(request: Request, tries: int = 0) -> dict:
    m = fixer(request)
    issues, error = [], None
    try:
        issues = await m.issues()
    except Exception as exc:  # noqa: BLE001 - the page still shows the history when Kavita is down
        log.warning("Could not read Kavita's Media Issues: %s", exc)
        error = str(exc)
    cfg = await m.settings.all()
    return {"issues": issues, "error": error, "running": m.running, "tries": max(tries, 0),
            "history": (await m.history())[:25], "pending": await m.pending(), "auto": bool(cfg["media.auto_fix"])}


@router.get("")
async def media_page(request: Request, _: Session = Depends(require_login)):
    return await page(request, "tools/media.html", "media", "Media issues", **await _ctx(request))


@router.get("/list")
async def media_list(request: Request, tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_media_list.html", **await _ctx(request, tries))


@router.post("/fix")
async def fix(request: Request, _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("media-fix")
    resp = await render(request, "tools/_media_list.html", **await _ctx(request, 8))
    resp.headers.update(toast("Repairing the CBZ files in Media Issues…", "info"))
    return resp
