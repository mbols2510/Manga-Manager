"""Suwayomi Library: every in-library manga with its library (category) and source, to plan source migrations."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..clients.suwayomi import SuwayomiError, source_label
from .render import render
from .session import Session, require_login
from .updates import suwayomi_link_base

router = APIRouter(include_in_schema=False)
NONE = "(none)"   # filter value for manga without a category


@router.get("/suwayomi")
async def suwayomi_page(request: Request, library: str = "", source: str = "", deprecated: str = "",
                        _: Session = Depends(require_login)):
    client = request.app.state.suwayomi
    error, manga = "", []
    try:
        manga = await client.library()
    except SuwayomiError as exc:
        error = str(exc)
    libraries = sorted({c for m in manga for c in m["categories"]}, key=str.casefold)
    if any(not m["categories"] for m in manga):
        libraries.append(NONE)
    sources = sorted({(m["source_id"], source_label(m)) for m in manga}, key=lambda s: s[1].casefold())
    shown = sorted((m for m in manga
                    if (not library or library in m["categories"] or (library == NONE and not m["categories"]))
                    and (not source or m["source_id"] == source)
                    and (not deprecated or m["deprecated"])), key=lambda m: m["title"].casefold())
    return await render(request, "suwayomi.html", active="suwayomi", page_title="Suwayomi Library", error=error,
                        manga=shown, total=len(manga), libraries=libraries, sources=sources, source_label=source_label,
                        suwayomi_url=await suwayomi_link_base(request),
                        f={"library": library, "source": source, "deprecated": deprecated})
