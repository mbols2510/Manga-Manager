"""Official upgrades tab: preview and run, the last result."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from ..ui.updates import suwayomi_link_base
from .ui_common import page, toast

router = APIRouter(prefix="/tools/upgrades", include_in_schema=False)


def upgrader(request: Request):
    return request.app.state.tools.upgrades


async def _ctx(request: Request, mode: str = "result", tries: int = 0) -> dict:
    u = upgrader(request)
    res = await u.result(dry=mode == "preview")
    cfg = await u.settings.all()
    return {"res": res, "mode": mode, "running": u.running, "tries": max(tries, 0), "sources": list(cfg["upgrade.sources"]),
            "scheduled": bool(cfg["upgrade.enabled"]), "interval": int(cfg["upgrade.interval_hours"]),
            "grace": cfg["upgrade.grace_days"], "cap": cfg["upgrade.max_per_run"],
            "suwayomi_url": await suwayomi_link_base(request)}


@router.get("")
async def upgrades_page(request: Request, _: Session = Depends(require_login)):
    return await page(request, "tools/upgrades.html", "upgrades", "Official upgrades", **await _ctx(request))


@router.get("/list")
async def upgrades_list(request: Request, mode: str = "result", tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_upgrades_list.html", **await _ctx(request, mode, tries))


@router.post("/preview")
async def preview(request: Request, _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("upgrades-preview")
    resp = await render(request, "tools/_upgrades_list.html", **await _ctx(request, "preview", 5))
    resp.headers.update(toast("Looking for official versions…", "info"))
    return resp


@router.post("/run")
async def run_now(request: Request, _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("upgrades")
    resp = await render(request, "tools/_upgrades_list.html", **await _ctx(request, "result", 5))
    resp.headers.update(toast("Queueing official versions…", "info"))
    return resp
