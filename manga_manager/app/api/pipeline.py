"""Pipeline endpoints: simulate the next run, undo / re-run an update, alias reprocess, outbox + guard status."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from ..models import Outbox
from ..pipeline import services
from ..security import require_admin, require_viewer

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


class UndoIn(BaseModel):
    chapters: list[str] | None = None
    force: bool = False


def _svc(request: Request):
    return request.app.state.pipeline


@router.get("/preview")
async def preview(request: Request, _=Depends(require_viewer)):
    """Simulate the next run: what would be moved, skipped or waits, and why. Changes nothing."""
    svc = _svc(request)
    out = await svc.pipeline.preview()
    if svc.intake is not None:          # light novels / fanfiction waiting in their intake folders
        out["intake"] = await svc.intake.preview()
    return out


@router.get("/status")
async def status(request: Request, _=Depends(require_viewer)):
    svc = _svc(request)
    async with request.app.state.sessionmaker() as s:
        rows = (await s.execute(select(Outbox.status, func.count()).group_by(Outbox.status))).all()
    return {"guard": await svc.guard.status(), "outbox": {k: v for k, v in rows},
            "carries_pending": await svc.pipeline.store.count_pending_carries()}


@router.post("/updates/{update_id}/undo")
async def undo(update_id: int, body: UndoIn, request: Request, _=Depends(require_admin)):
    try:
        return await services.undo_update(_svc(request).pipeline, update_id, chapters=body.chapters, force=body.force)
    except services.ServiceError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/updates/{update_id}/rerun", status_code=202)
async def rerun(update_id: int, body: UndoIn, request: Request, _=Depends(require_admin)):
    svc = _svc(request)
    try:
        return await services.rerun_update(svc.pipeline, update_id, chapters=body.chapters, force=body.force,
                                           trigger=lambda: svc.trigger("pipeline"))
    except services.ServiceError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/reprocess")
async def reprocess(title: str, request: Request, apply: bool = False, _=Depends(require_admin)):
    return await services.reprocess_alias(_svc(request).pipeline, title, apply=apply)


@router.get("/preferred-preview")
async def preferred_preview(title: str, request: Request, _=Depends(require_viewer)):
    return await services.preview_preferred(_svc(request).pipeline, title)
