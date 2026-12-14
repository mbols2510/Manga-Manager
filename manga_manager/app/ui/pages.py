"""Login/logout, placeholder pages, PWA files and the small fragments every page loads."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select

from ..models import User
from ..models import Library
from ..security import _DUMMY, verify_password
from ..services.libraries import discover_unmapped
from .render import render
from .session import (COOKIE, Session, clear_failures, csrf_protect, current_session, make_cookie,
                      record_failure, require_login, safe_next, set_cookie, throttled)

router = APIRouter(include_in_schema=False)

PLACEHOLDERS = {
    "updates": ("Updates", "The feed of new chapters, replaced files and duplicates lands here.",
                "Arrives with the pipeline port (phase 3)."),
    "aliases": ("Aliases", "Map Suwayomi titles to Kavita series and pick preferred sources.",
                "Arrives with aliases and preferred sources (phase 4)."),
    "tools": ("Tools", "Double-chapter finder, collections, CBZ editor and missing chapters.",
              "The 3.x tools are ported in a later phase."),
}


@router.get("/")
async def root(request: Request):
    sess = await current_session(request)
    return RedirectResponse("/libraries" if sess else "/login", status_code=303)


@router.get("/login")
async def login_page(request: Request, next: str = ""):
    if await current_session(request):
        return RedirectResponse(safe_next(next), status_code=303)
    return await render(request, "login.html", next=safe_next(next) if next else "", error="", username="")


@router.post("/login")
async def login_submit(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("")):
    ip = request.client.host if request.client else "?"
    key = f"{ip}|{username.lower()}"
    if throttled(key):
        return await render(request, "login.html", status_code=429, next=next, username=username,
                            error="Too many failed attempts. Wait a few minutes and try again.")
    async with request.app.state.sessionmaker() as s:
        user = (await s.execute(select(User).where(func.lower(User.username) == username.strip().lower()))
                ).scalar_one_or_none()
    ok = verify_password(password, user.password_hash if user else _DUMMY)
    if not user or not ok:
        record_failure(key)
        return await render(request, "login.html", status_code=401, next=next, username=username,
                            error="Wrong username or password.")
    clear_failures(key)
    resp = RedirectResponse(safe_next(next), status_code=303)
    set_cookie(request, resp, await make_cookie(request, user))
    return resp


@router.post("/logout")
async def logout(request: Request, _: Session = Depends(csrf_protect)):
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


@router.get("/ui/badge")
async def unmapped_badge(request: Request, sess: Session = Depends(require_login)):
    """Nav badge: how many Kavita libraries / Suwayomi categories are waiting for approval (admins only)."""
    if sess.user.role != "admin":
        return Response("")
    count = 0
    app = request.app
    async with app.state.sessionmaker() as s:
        libs = list((await s.execute(select(Library))).scalars())
    disc = await discover_unmapped(app.state.kavita, app.state.suwayomi, libs)
    count = disc.count
    return await render(request, "_badge.html", count=count)


def _placeholder(page: str):
    title, blurb, note = PLACEHOLDERS[page]

    async def view(request: Request, _: Session = Depends(require_login)):
        return await render(request, "placeholder.html", active=page, page_title=title, blurb=blurb, note=note)
    return view


for _page in PLACEHOLDERS:
    router.add_api_route(f"/{_page}", _placeholder(_page), methods=["GET"], name=f"{_page}_page")


# ------------------------------------------------------------------ installable web app
@router.get("/manifest.webmanifest")
async def manifest():
    data = {"id": "/", "name": "Manga Manager", "short_name": "Manga Manager",
            "description": "Your manga library, updates and chapter tools", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#08080a", "theme_color": "#08080a",
            "icons": [{"src": f"/static/icons/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png",
                       "purpose": "any maskable"} for n in (192, 512)]}
    return Response(json.dumps(data), media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@router.get("/service-worker.js")
async def service_worker(request: Request):
    assets = [f"/static/{n}" for n in ("app.css", "htmx.min.js", "app.js", "pwa.js", "icons/icon-180.png",
                                       "icons/icon-192.png", "icons/icon-512.png", "fonts/dela.woff2",
                                       "fonts/zen-400.woff2", "fonts/zen-700.woff2", "fonts/zen-900.woff2")]
    resp = await render(request, "service-worker.js", assets=assets, user=None)
    resp.media_type = "application/javascript"
    resp.headers["content-type"] = "application/javascript"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/offline")
async def offline(request: Request):
    return await render(request, "offline.html")
