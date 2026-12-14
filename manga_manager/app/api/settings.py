from fastapi import APIRouter, Depends, HTTPException, Request

from ..security import require_admin, require_viewer
from ..settings_store import SettingsError

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("")
async def read_settings(request: Request, _=Depends(require_viewer)):
    return await request.app.state.settings_store.all()


@router.put("")
async def write_settings(values: dict, request: Request, _=Depends(require_admin)):
    try:
        return await request.app.state.settings_store.set_many(values)
    except SettingsError as exc:
        raise HTTPException(422, str(exc)) from exc
