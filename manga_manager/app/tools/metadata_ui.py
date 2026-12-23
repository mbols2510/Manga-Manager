"""MangaUpdates tab: what is linked, and the manga that wait for a pick."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, Request

from ..clients.mangaupdates import MangaUpdatesError
from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .ui_common import page, toast

router = APIRouter(prefix="/tools/mangaupdates", include_in_schema=False)
_URL = re.compile(r"mangaupdates\.com/series/([0-9a-z]+)", re.I)


def service(request: Request):
    return request.app.state.tools.metadata


def series_id(text: str) -> int | None:
    """A series id from what was pasted: the page address (its code is the id in base 36) or the number."""
    text = (text or "").strip()
    hit = _URL.search(text)
    if hit:
        return int(hit.group(1), 36)
    return int(text) if text.isdigit() else None


async def _ctx(request: Request, show: str = "pick", tries: int = 0) -> dict:
    m = service(request)
    rows = [{**v, "key": k} for k, v in (await m.entries()).items() if v.get("present", True) and v.get("name")]
    rows.sort(key=lambda r: r["name"].casefold())
    waiting = [r for r in rows if not r.get("id") and r.get("how") != "none" and r.get("searched")]
    linked = [r for r in rows if r.get("id")]
    ignored = [r for r in rows if r.get("how") == "none"]
    lists = {"pick": waiting, "linked": linked, "ignored": ignored}
    show = show if show in lists else "pick"
    return {"rows": lists[show], "show": show, "n_pick": len(waiting), "n_linked": len(linked),
            "n_ignored": len(ignored), "n_queued": len(rows) - len(waiting) - len(linked) - len(ignored),
            "res": await m.result(), "running": m.running, "tries": max(tries, 0),
            "enabled": bool(await m.settings.get("mu.enabled")), "covers": await m.covers() if lists[show] else {}}


@router.get("")
async def mu_page(request: Request, show: str = "pick", _: Session = Depends(require_login)):
    return await page(request, "tools/mangaupdates.html", "mangaupdates", "MangaUpdates", **await _ctx(request, show))


@router.get("/list")
async def mu_list(request: Request, show: str = "pick", tries: int = 0, _: Session = Depends(require_login)):
    return await render(request, "tools/_mu_list.html", **await _ctx(request, show, tries))


@router.post("/run")
async def mu_run(request: Request, show: str = "pick", _: Session = Depends(admin_write)):
    request.app.state.tools.trigger("mangaupdates")
    resp = await render(request, "tools/_mu_list.html", **await _ctx(request, show, 5))
    resp.headers.update(toast("Asking MangaUpdates…", "info"))
    return resp


@router.post("/pick")
async def mu_pick(request: Request, key: str = Form(...), series: str = Form(""), show: str = "pick",
                  sess: Session = Depends(admin_write)):
    number = series_id(series)
    message, kind = "Linked", "success"
    if number is None:
        message, kind = "Paste a MangaUpdates series address or number", "error"
    else:
        try:
            await service(request).pick(key, number, sess.user.username)
        except MangaUpdatesError as exc:
            message, kind = str(exc), "error"
    resp = await render(request, "tools/_mu_list.html", **await _ctx(request, show))
    resp.headers.update(toast(message, kind))
    return resp


@router.post("/unlink")
async def mu_unlink(request: Request, key: str = Form(...), show: str = "linked",
                    sess: Session = Depends(admin_write)):
    await service(request).unlink(key, sess.user.username)
    resp = await render(request, "tools/_mu_list.html", **await _ctx(request, show))
    resp.headers.update(toast("Unlinked. It is under To pick."))
    return resp


@router.post("/ignore")
async def mu_ignore(request: Request, key: str = Form(...), show: str = "pick",
                        sess: Session = Depends(admin_write)):
    await service(request).ignore(key, sess.user.username)
    resp = await render(request, "tools/_mu_list.html", **await _ctx(request, show))
    resp.headers.update(toast("Ignored"))
    return resp


@router.post("/unignore")
async def mu_unignore(request: Request, key: str = Form(...), show: str = "ignored",
                      sess: Session = Depends(admin_write)):
    await service(request).unignore(key, sess.user.username)
    resp = await render(request, "tools/_mu_list.html", **await _ctx(request, show))
    resp.headers.update(toast("Looked up again on the next run", "info"))
    return resp
