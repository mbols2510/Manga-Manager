"""Page helper of the CBZ editor, Combine and Collections tabs: the shared tab bar plus the Combine tab."""
from __future__ import annotations

from fastapi import Request

from ..ui.render import render
from .ui_common import tabs_for

def tabs(request: Request) -> list[tuple[str, str, str]]:
    return tabs_for(request)


async def tool_page(request: Request, template: str, tab: str, title: str, **ctx):
    return await render(request, template, active="tools", page_title=title, tab=tab, tabs=tabs(request), **ctx)
