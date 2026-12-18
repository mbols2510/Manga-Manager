"""Settings > Backup: download and restore aliases, libraries and settings."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..migrate_v3 import MigrationError, run_import
from ..services import backup
from ..tools.kv import KV
from ..services.libraries import legacy_config_path
from .render import render
from .session import Session, admin_write, require_admin_session

import logging

log = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", include_in_schema=False)


@router.get("/export")
async def export(request: Request, _: Session = Depends(require_admin_session)):
    data = await backup.export_data(request.app.state.sessionmaker)
    return JSONResponse(data, headers={"Content-Disposition": 'attachment; filename="manga-manager-backup.json"'})


async def _scheduled_ctx(request: Request) -> dict:
    cfg = await request.app.state.settings_store.all()
    directory = (cfg["backup.dir"] or "").strip()
    files = list(reversed(await asyncio.to_thread(backup.backup_files, directory))) if directory else []
    last = await KV(request.app.state.sessionmaker, "backup").get("last")
    return {"bk_dir": directory, "bk_enabled": cfg["backup.enabled"], "bk_keep": cfg["backup.keep"],
            "bk_hour": cfg["backup.hour"], "bk_days": cfg["backup.every_days"], "bk_last": last,
            "bk_files": [{"name": p.name, "size": p.stat().st_size} for p in files[:30]], "bk_count": len(files)}


@router.get("/backups")
async def scheduled(request: Request, _: Session = Depends(require_admin_session)):
    return await render(request, "_backup_scheduled.html", **await _scheduled_ctx(request))


@router.post("/backups/run")
async def run_now(request: Request, _: Session = Depends(admin_write)):
    from ..tools.setup import run_backup
    error = ""
    try:
        await run_backup(request.app.state.sessionmaker, request.app.state.settings_store)
    except Exception as exc:  # noqa: BLE001 - shown in the panel (a folder that is not writable, for example)
        log.exception("manual backup failed")
        error = f"{type(exc).__name__}: {exc}"
    resp = await render(request, "_backup_scheduled.html", bk_error=error, **await _scheduled_ctx(request))
    resp.headers["HX-Trigger"] = json.dumps({"mm-toast": {"message": "Backup failed" if error else "Backup written",
                                                          "kind": "error" if error else "ok"}})
    return resp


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


@router.post("/import-v3")
async def import_v3(request: Request, sess: Session = Depends(admin_write)):
    """Copy a 3.x installation (same database, `public` schema) into the 4.x tables. Preview first, then import."""
    form = await request.form()
    cfg = request.app.state.settings
    dry = form.get("preview") in ("on", "true", "1")
    source = (form.get("source_schema") or "public").strip() or "public"
    rep, error = None, ""
    try:
        rep = await asyncio.to_thread(
            run_import, cfg.database_url, target_schema=cfg.db_schema, source_schema=source,
            config_path=legacy_config_path(), dry_run=dry, migrate=False)
    except MigrationError as exc:
        error = str(exc)
    except Exception:  # noqa: BLE001 - the page shows a message, the log has the traceback
        log.exception("3.x import failed")
        error = "The import failed and nothing was changed. See the container log for details."
    resp = await render(request, "_v3_result.html", rep=rep, error=error, dry=dry, status_code=422 if error else 200)
    if rep and rep.done:
        resp.headers["HX-Trigger"] = json.dumps({"mm-toast": "3.x data imported"})
    return resp
