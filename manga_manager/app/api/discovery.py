"""Discovery: what Kavita and Suwayomi offer, flagged by whether a library mapping already covers it."""
from __future__ import annotations

from fnmatch import fnmatchcase

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from ..clients.kavita import KavitaError
from ..clients.suwayomi import SuwayomiError
from ..models import Library
from ..security import require_admin

router = APIRouter(prefix="/api/discovery", tags=["discovery"])


def rule_matches(rule: str, category: str) -> bool:
    return fnmatchcase(category.casefold(), rule.casefold())


async def _libraries(request: Request) -> list[Library]:
    async with request.app.state.sessionmaker() as s:
        return list((await s.execute(select(Library).order_by(Library.id))).scalars())


@router.get("/kavita-libraries")
async def kavita_libraries(request: Request, unmapped_only: bool = False, _=Depends(require_admin)):
    try:
        remote = await request.app.state.kavita.libraries()
    except KavitaError as exc:
        raise HTTPException(502, str(exc)) from exc
    mapped = {}
    for lib in await _libraries(request):
        if lib.kavita_library_id is not None:
            mapped.setdefault(lib.kavita_library_id, lib.id)
    out = [{**r, "mapped": r["id"] in mapped, "mapping_id": mapped.get(r["id"])} for r in remote]
    return [o for o in out if not (unmapped_only and o["mapped"])]


@router.get("/suwayomi-categories")
async def suwayomi_categories(request: Request, unmapped_only: bool = False, _=Depends(require_admin)):
    try:
        remote = await request.app.state.suwayomi.categories()
    except SuwayomiError as exc:
        raise HTTPException(502, str(exc)) from exc
    libs = await _libraries(request)
    out = []
    for cat in remote:
        hit = next((lib for lib in libs if rule_matches(lib.category_rule, cat["name"])), None)
        out.append({**cat, "mapped": hit is not None, "mapping_id": hit.id if hit else None})
    return [o for o in out if not (unmapped_only and o["mapped"])]
