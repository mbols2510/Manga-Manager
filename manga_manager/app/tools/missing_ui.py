"""Missing tab pages and htmx fragments."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .missing import ranges_text
from .ui_common import page, toast

router = APIRouter(prefix="/tools/missing", include_in_schema=False)


def checker(request: Request):
    return request.app.state.tools.missing


async def _ctx(request: Request, show_ignored: bool, tries: int = 0) -> dict:
    c = checker(request)
    res, ignored = await c.result(), await c.ignored()
    series = [{**s, "ignored": s["id"] in ignored, "text": ranges_text(s["missing"])} for s in res["series"]]
    open_n = sum(1 for s in series if not s["ignored"])
    shown = series if show_ignored else [s for s in series if not s["ignored"]]
    return {"series": shown, "checked": res["checked"], "error": res["error"], "open_n": open_n,
            "ignored_n": len(series) - open_n, "show_ignored": show_ignored, "running": c.running, "tries": max(tries, 0),
            "interval": int(await c.settings.get("miss.interval_hours") or 6),
            "scheduled": bool(await c.settings.get("miss.enabled"))}


@router.get("")
async def missing_page(request: Request, ignored: int = 0, _: Session = Depends(require_login)):
    return await page(request, "tools/missing.html", "missing", "Missing chapters", **await _ctx(request, bool(ignored)))


@router.get("/list")
async def missing_list(request: Request, ignored: int = 0, tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_miss_list.html", **await _ctx(request, bool(ignored), tries))


@router.post("/check")
async def check_now(request: Request, ignored: int = 0, _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("missing")      # a manual run goes ahead even when the schedule is off
    resp = await render(request, "tools/_miss_list.html", **await _ctx(request, bool(ignored), 5))
    resp.headers.update(toast("Checking Kavita for gaps…", "info"))
    return resp


@router.post("/ignore/{series_id}")
async def ignore(series_id: int, request: Request, ignored: int = 0, _: Session = Depends(admin_write)):
    await checker(request).ignore(series_id)
    return await render(request, "tools/_miss_list.html", **await _ctx(request, bool(ignored)))


@router.delete("/ignore/{series_id}")
async def unignore(series_id: int, request: Request, ignored: int = 0, _: Session = Depends(admin_write)):
    await checker(request).unignore(series_id)
    return await render(request, "tools/_miss_list.html", **await _ctx(request, bool(ignored)))
