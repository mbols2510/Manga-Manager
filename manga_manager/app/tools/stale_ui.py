"""Stale tab pages and htmx fragments."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..ui.render import render
from .metadata import clean_title, verdict
from .stale import title_key
from ..ui.session import Session, admin_write, require_login
from ..ui.updates import suwayomi_link_base
from .ui_common import page, toast

router = APIRouter(prefix="/tools/stale", include_in_schema=False)
WHY = [("behind", "Sources behind"), ("missing", "Finished, incomplete"), ("finished", "Finished"), ("hiatus", "Hiatus"),
       ("cancelled", "Cancelled"), ("quiet", "Quiet everywhere")]


def checker(request: Request):
    return request.app.state.tools.stale


async def _ctx(request: Request, category: str = "", tries: int = 0, why: str = "") -> dict:
    c = checker(request)
    res = await c.result()
    cats = sorted({x for s in res["series"] for x in s["categories"]}, key=str.casefold)
    known = await request.app.state.tools.metadata.entries()
    series = [{**s, "why": verdict(known.get(title_key(clean_title(s["name"]))))}
              for s in res["series"] if not category or category in s["categories"]]
    reasons = [(k, label, n) for k, label in WHY if (n := sum(1 for s in series if (s["why"] or {}).get("key", "") == k))]
    if why:
        series = [s for s in series if (s["why"] or {}).get("key", "unknown") == why]
    base = await suwayomi_link_base(request)
    return {"series": series, "all_n": len(res["series"]), "checked": res["checked"], "error": res["error"],
            "months": res.get("months") or int(await c.settings.get("stale.months")), "cats": cats, "category": category, "why": why, "reasons": reasons,
            "running": c.running, "tries": max(tries, 0), "suwayomi_url": base,
            "interval": int(await c.settings.get("stale.interval_hours") or 24),
            "scheduled": bool(await c.settings.get("stale.enabled"))}


@router.get("")
async def stale_page(request: Request, category: str = "", why: str = "", _: Session = Depends(require_login)):
    return await page(request, "tools/stale.html", "stale", "Stale manga", **await _ctx(request, category, why=why))


@router.get("/list")
async def stale_list(request: Request, category: str = "", tries: int = 0, why: str = "", _: Session = Depends(require_login)):
    return await render(request, "tools/_stale_list.html", **await _ctx(request, category, tries, why))


@router.post("/check")
async def check_now(request: Request, category: str = "", _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("stale")
    resp = await render(request, "tools/_stale_list.html", **await _ctx(request, category, 5))
    resp.headers.update(toast("Checking Suwayomi…", "info"))
    return resp
