from fastapi import APIRouter, Depends, HTTPException, Request

from ..security import require_admin, require_viewer
from ..settings_store import SECRET_KEYS, SettingsError

router = APIRouter(prefix="/api/settings", tags=["settings"])

MASK = "***"


def _masked(values: dict) -> dict:
    """Secrets (tokens, webhooks) never leave the server: a saved one reads back as '***', an unset one as ''."""
    return {k: (MASK if v else "") if k in SECRET_KEYS else v for k, v in values.items()}


@router.get("")
async def read_settings(request: Request, _=Depends(require_viewer)):
    return _masked(await request.app.state.settings_store.all())


@router.put("")
async def write_settings(values: dict, request: Request, _=Depends(require_admin)):
    # sending the mask back (a GET followed by a PUT) keeps the stored secret
    values = {k: v for k, v in values.items() if not (k in SECRET_KEYS and v == MASK)}
    try:
        return _masked(await request.app.state.settings_store.set_many(values))
    except SettingsError as exc:
        raise HTTPException(422, str(exc)) from exc
