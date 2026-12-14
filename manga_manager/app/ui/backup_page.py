"""Settings > Backup: download and restore aliases, libraries and settings."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..services import backup
from .render import render
from .session import Session, admin_write, require_admin_session

router = APIRouter(prefix="/settings", include_in_schema=False)


@router.get("/export")
async def export(request: Request, _: Session = Depends(require_admin_session)):
    data = await backup.export_data(request.app.state.sessionmaker)
    return JSONResponse(data, headers={"Content-Disposition": 'attachment; filename="manga-manager-backup.json"'})


@router.post("/import")
async def import_(request: Request, sess: Session = Depends(admin_write)):
    form = await request.form()
    upload = form.get("file")
    dry = form.get("preview") in ("on", "true", "1")
    rep = None
    error = ""
    raw = await upload.read() if hasattr(upload, "read") else b""
    if not raw:
        error = "Choose a backup file first."
    elif len(raw) > 5_000_000:
        error = "That file is too large to be a backup."
    else:
        try:
            data = json.loads(raw)
        except ValueError:
            error = "That file is not valid JSON."
        else:
            rep = await backup.import_data(request.app.state.sessionmaker, data, dry_run=dry, user=sess.user.username)
    resp = await render(request, "_backup_result.html", rep=rep, error=error, dry=dry, status_code=422 if error or (rep and rep.errors) else 200)
    if rep and rep.applied:
        resp.headers["HX-Trigger"] = json.dumps({"mm-toast": "Backup imported"})
    return resp
