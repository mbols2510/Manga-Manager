"""Export / import of aliases, libraries and settings (secrets excluded)."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from ..security import require_admin
from ..services import backup

router = APIRouter(prefix="/api/backup", tags=["backup"])


@router.get("/export")
async def export(request: Request, _=Depends(require_admin)):
    data = await backup.export_data(request.app.state.sessionmaker)
    return JSONResponse(data, headers={"Content-Disposition": 'attachment; filename="manga-manager-backup.json"'})


@router.post("/import")
async def import_(request: Request, dry_run: bool = False, user=Depends(require_admin)):
    try:
        data = json.loads(await request.body())
    except ValueError:
        raise HTTPException(422, "the body is not valid JSON") from None
    rep = await backup.import_data(request.app.state.sessionmaker, data, dry_run=dry_run, user=user.username)
    if rep.errors:
        return JSONResponse({"applied": False, "errors": rep.errors, "warnings": rep.warnings}, status_code=422)
    return {"applied": rep.applied, "summary": rep.summary(), **{k: getattr(rep, k) for k in (
        "settings", "aliases_created", "aliases_updated", "hidden", "libraries_created", "libraries_updated",
        "warnings")}}
