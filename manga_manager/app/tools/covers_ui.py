"""Covers tab: which Suwayomi manga gives each Kavita series its cover."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, Request

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .ui_common import page, toast

router = APIRouter(prefix="/tools/covers", include_in_schema=False)

_ID = re.compile(r"#(\d+)\s*$")


def service(request: Request):
    return request.app.state.tools.covers


async def _ctx(request: Request, q: str = "", show: str = "all", tries: int = 0) -> dict:
    covers = service(request)
    rows, mangas, error = [], [], None
    try:
        rows, mangas = await covers.rows(), await covers.mangas()
    except Exception as exc:  # noqa: BLE001 - Kavita or Suwayomi down: say so instead of a 500
        error = str(exc)
    total = len(rows)
    if q:
        rows = [r for r in rows if q.casefold() in r["name"].casefold()]
    if show == "monthly":
        rows = [r for r in rows if r["monthly"] and r["how"] != "unhooked"]
    elif show == "unmatched":
        rows = [r for r in rows if r["manga"] is None and r["how"] != "unhooked"]
    return {"rows": rows, "total": total, "mangas": mangas, "error": error, "q": q, "show": show,
            "res": await covers.result(), "running": covers.running, "tries": max(tries, 0)}


async def _list(request: Request, message: str | None = None, kind: str = "info", tries: int = 0):
    params = dict(request.query_params)
    if request.method == "POST":
        form = await request.form()
        params = {**params, **{k: v for k, v in form.items() if k in ("q", "show")}}
    resp = await render(request, "tools/_covers_list.html",
                        **await _ctx(request, params.get("q", ""), params.get("show", "all"), tries))
    if message:
        resp.headers.update(toast(message, kind))
    return resp


@router.get("")
async def covers_page(request: Request, q: str = "", show: str = "all", _: Session = Depends(require_login)):
    return await page(request, "tools/covers.html", "covers", "Covers", **await _ctx(request, q, show))


@router.get("/list")
async def covers_list(request: Request, tries: int = 0, _: Session = Depends(require_login)):
    return await _list(request, tries=tries)


@router.post("/run")
async def run_now(request: Request, _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("covers-now")
    return await _list(request, "Updating covers…", tries=5)


@router.post("/{series_id}/link")
async def link(series_id: int, request: Request, manga: str = Form(""), _: Session = Depends(admin_write)):
    found = _ID.search(manga)
    if not found:
        return await _list(request, "Pick a manga from the list", "error")
    await service(request).save(series_id, manga_id=int(found[1]), unhooked=False)
    return await _list(request, "Linked")


@router.post("/{series_id}/unhook")
async def unhook(series_id: int, request: Request, _: Session = Depends(admin_write)):
    await service(request).save(series_id, unhooked=True, manga_id=None)
    return await _list(request, "Unhooked: its cover is left alone")


@router.post("/{series_id}/auto")
async def auto(series_id: int, request: Request, _: Session = Depends(admin_write)):
    await service(request).save(series_id, unhooked=False, manga_id=None)
    return await _list(request, "Back to automatic matching")


@router.post("/{series_id}/monthly")
async def monthly(series_id: int, request: Request, on: str = Form(""), _: Session = Depends(admin_write)):
    await service(request).save(series_id, monthly=bool(on))
    return await _list(request)


@router.post("/{series_id}/set")
async def set_now(series_id: int, request: Request, _: Session = Depends(admin_write)):
    result = await service(request).run(only=series_id, force=True)
    why = result["error"] or (result["failed"][0]["why"] if result["failed"] else None)
    if why or not result["set"]:
        return await _list(request, why or "Nothing to set for this series", "error")
    return await _list(request, "Cover set")
