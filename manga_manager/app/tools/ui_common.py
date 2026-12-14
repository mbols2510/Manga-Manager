"""Shared pieces of the tool tabs' pages: the tab bar, rendering, toasts and the Kavita cover proxy."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ..ui.render import render
from ..ui.session import Session, require_login

# key, label, href. The CBZ editor and Collections tabs appear as soon as their pages are installed.
CORE_TABS = [("doubles", "Doubles", "/tools/doubles"), ("missing", "Missing", "/tools/missing"),
             ("workflow", "Workflow", "/tools/workflow")]
OPTIONAL_TABS = [("cbz", "CBZ editor", "/tools/cbz"), ("collections", "Collections", "/tools/collections"), ("combine", "Combine CBZ", "/tools/combine")]


def tabs_for(request: Request) -> list[tuple[str, str, str]]:
    paths = {getattr(r, "path", None) for r in request.app.routes}
    return [*CORE_TABS, *(t for t in OPTIONAL_TABS if t[2] in paths)]


async def page(request: Request, template: str, tab: str, title: str, status_code: int = 200, **ctx):
    return await render(request, template, status_code=status_code, active="tools", page_title=title, tab=tab,
                        tabs=tabs_for(request), **ctx)


def toast(message: str, kind: str = "info", **events) -> dict:
    payload = {"mm-toast": {"message": message, "kind": kind}, **events}
    return {"HX-Trigger": json.dumps(payload)}


def human_size(n: int | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


router = APIRouter(prefix="/tools", include_in_schema=False)


@router.get("")
async def tools_home(_: Session = Depends(require_login)):
    return RedirectResponse("/tools/doubles", status_code=303)


@router.get("/cover/{series_id}")
async def cover(series_id: int, request: Request, _: Session = Depends(require_login)):
    """Kavita series cover, proxied (the API key stays on the server) and cached for an hour."""
    kavita = request.app.state.kavita
    if not kavita.configured:
        return Response(status_code=404)

    async def load():
        resp = await kavita.request("GET", "/api/image/series-cover",
                                    params={"seriesId": series_id, "apiKey": kavita.api_key})
        return resp.content, resp.headers.get("content-type", "image/png")
    try:
        data, mime = await kavita.cache.get(f"tools:cover:{series_id}", load)
    except Exception:  # noqa: BLE001
        return Response(status_code=502)
    etag = '"' + hashlib.sha256(data).hexdigest()[:24] + '"'
    headers = {"Cache-Control": "private, max-age=3600", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=mime, headers=headers)
