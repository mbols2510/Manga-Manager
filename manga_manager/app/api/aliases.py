"""JSON API for aliases (HTTP Basic, like the rest of /api)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..security import require_admin, require_viewer
from ..services import aliases as svc

router = APIRouter(prefix="/api/aliases", tags=["aliases"])


class AliasIn(BaseModel):
    suwayomi_title: str = Field(min_length=1)
    kavita_name: str = Field(min_length=1)
    rank: int = 0
    previous: str | None = None


class TitleIn(BaseModel):
    suwayomi_title: str = Field(min_length=1)


def _wrap(exc: svc.AliasError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


@router.get("")
async def list_aliases(request: Request, _=Depends(require_viewer)):
    return await svc.alias_state(request.app.state.sessionmaker)


@router.get("/suggestions")
async def suggestions(request: Request, _=Depends(require_viewer)):
    return await svc.suggestions(request.app)


@router.post("")
async def save(body: AliasIn, request: Request, user=Depends(require_admin)):
    sm = request.app.state.sessionmaker
    try:
        await svc.save_alias(sm, suwayomi_title=body.suwayomi_title, kavita_name=body.kavita_name, rank=body.rank,
                             previous=body.previous, user=user.username)
    except svc.AliasError as exc:
        raise _wrap(exc) from None
    return await svc.alias_state(sm)


@router.post("/delete")
async def delete(body: TitleIn, request: Request, _=Depends(require_admin)):
    sm = request.app.state.sessionmaker
    try:
        await svc.delete_alias(sm, body.suwayomi_title)
    except svc.AliasError as exc:
        raise _wrap(exc) from None
    return await svc.alias_state(sm)


@router.post("/hide")
async def hide(body: TitleIn, request: Request, _=Depends(require_admin)):
    sm = request.app.state.sessionmaker
    try:
        await svc.set_hidden(sm, body.suwayomi_title, True)
    except svc.AliasError as exc:
        raise _wrap(exc) from None
    return await svc.alias_state(sm)


@router.post("/unhide")
async def unhide(body: TitleIn, request: Request, _=Depends(require_admin)):
    sm = request.app.state.sessionmaker
    try:
        await svc.set_hidden(sm, body.suwayomi_title, False)
    except svc.AliasError as exc:
        raise _wrap(exc) from None
    return await svc.alias_state(sm)
