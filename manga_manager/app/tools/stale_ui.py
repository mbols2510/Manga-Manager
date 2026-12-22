"""Stale tab pages and htmx fragments."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from ..ui.updates import suwayomi_link_base
from .ui_common import page, toast

router = APIRouter(prefix="/tools/stale", include_in_schema=False)


def checker(request: Request):
    return request.app.state.tools.stale


async def _ctx(request: Request, category: str = "", tries: int = 0) -> dict:
    c = checker(request)
    res = await c.result()
    cats = sorted({x for s in res["series"] for x in s["categories"]}, key=str.casefold)
    series = [s for s in res["series"] if not category or category in s["categories"]]
    base = await suwayomi_link_base(request)
    return {"series": series, "all_n": len(res["series"]), "checked": res["checked"], "error": res["error"],
            "months": res.get("months") or int(await c.settings.get("stale.months")), "cats": cats, "category": category,
            "running": c.running, "tries": max(tries, 0), "suwayomi_url": base,
            "interval": int(await c.settings.get("stale.interval_hours") or 24),
            "scheduled": bool(await c.settings.get("stale.enabled"))}


@router.get("")
async def stale_page(request: Request, category: str = "", _: Session = Depends(require_login)):
    return await page(request, "tools/stale.html", "stale", "Stale manga", **await _ctx(request, category))


@router.get("/list")
async def stale_list(request: Request, category: str = "", tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_stale_list.html", **await _ctx(request, category, tries))


@router.post("/check")
async def check_now(request: Request, category: str = "", _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("stale")
    resp = await render(request, "tools/_stale_list.html", **await _ctx(request, category, 5))
    resp.headers.update(toast("Checking Suwayomi…", "info"))
    return resp
