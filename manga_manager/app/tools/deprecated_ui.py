"""Deprecated tab: sources to move away from."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..clients.suwayomi import SuwayomiError
from ..ui.session import Session, require_login
from .deprecated import REASONS, group_deprecated
from ..ui.updates import suwayomi_link_base
from .ui_common import page

router = APIRouter(prefix="/tools/deprecated", include_in_schema=False)


@router.get("")
async def deprecated_page(request: Request, _: Session = Depends(require_login)):
    client = request.app.state.suwayomi
    error, groups = "", []
    try:
        groups = group_deprecated(await client.library())
    except SuwayomiError as exc:
        error = str(exc)
    return await page(request, "tools/deprecated.html", "deprecated", "Deprecated sources", groups=groups,
                      error=error, reasons=REASONS,
                      failing=await request.app.state.tools.health.failing(), suwayomi_url=await suwayomi_link_base(request))
