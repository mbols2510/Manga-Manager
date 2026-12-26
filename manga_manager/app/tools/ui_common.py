"""Shared pieces of the tool tabs' pages: the tab bar, rendering, toasts and the Kavita cover proxy."""
from __future__ import annotations

import asyncio
import hashlib
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ..ui.render import render
from ..ui.session import Session, require_login

# key, label, href. Every tool tab is always present for a logged-in user: whether a page is installed is not something
# the tab bar should second-guess (it used to probe the route table, and tabs silently vanished).
TABS = [("doubles", "Doubles", "/tools/doubles"), ("missing", "Missing", "/tools/missing"),
        ("stale", "Stale", "/tools/stale"),
        ("deprecated", "Deprecated", "/tools/deprecated"), ("mangaupdates", "MangaUpdates", "/tools/mangaupdates"), ("upgrades", "Official", "/tools/upgrades"),
        ("covers", "Covers", "/tools/covers"), ("thumbs", "Thumbnails", "/tools/thumbs"), ("media", "Media issues", "/tools/media"),
        ("cbz", "CBZ tools", "/tools/cbz"), ("collections", "Collections", "/tools/collections"),
        ("workflow", "Workflow", "/tools/workflow")]


def tabs_for(request: Request | None = None) -> list[tuple[str, str, str]]:
    return list(TABS)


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


_cover_slots = asyncio.Semaphore(4)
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
        async with _cover_slots:          # a list of 100 series must not open 100 requests to Kavita at once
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
