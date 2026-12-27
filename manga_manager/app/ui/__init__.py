"""Server-rendered UI (Jinja2 + htmx). `install(app)` wires routers, static files and error handling."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import aliases, approvals, backup_page, libraries, pages, settings_page, suwayomi_page, updates
from .render import render
from .session import LoginRequired, login_url

HERE = Path(__file__).parent
_UI_PREFIXES = ("/libraries", "/settings", "/ui/", "/login", "/logout", "/updates", "/approvals", "/suwayomi", "/aliases", "/tools", "/frame")


def _is_ui(request: Request) -> bool:
    return request.url.path.startswith(_UI_PREFIXES) or request.url.path == "/"


def install(app: FastAPI) -> None:
    app.include_router(pages.router)
    app.include_router(libraries.router)
    app.include_router(settings_page.router)
    app.include_router(backup_page.router)
    app.include_router(updates.router)
    app.include_router(approvals.router)
    app.include_router(aliases.router)
    app.include_router(suwayomi_page.router)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="ui-static")

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": login_url(exc.next_url)})
        return RedirectResponse(login_url(exc.next_url), status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        if not _is_ui(request):
            return await http_exception_handler(request, exc)
        if request.headers.get("hx-request"):
            return Response(status_code=exc.status_code, headers={
                "HX-Reswap": "none",
                "HX-Trigger": json.dumps({"mm-toast": {"message": str(exc.detail), "kind": "error"}})})
        return await render(request, "error.html", status_code=exc.status_code, active="", page_title="Error",
                            message=str(exc.detail))

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path.startswith("/static/"):
            # a URL with ?v=<fingerprint> never changes; without it the browser must revalidate (the ETag makes that cheap)
            resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if "v" in request.query_params
                                             else "no-cache")
        if _is_ui(request) and "text/html" in resp.headers.get("content-type", ""):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp
