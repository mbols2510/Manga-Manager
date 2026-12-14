"""Page helper of the CBZ editor, Combine and Collections tabs: the shared tab bar plus the Combine tab."""
from __future__ import annotations

from fastapi import Request

from ..ui.render import render
from .ui_common import tabs_for

MY_TABS = [("cbz", "CBZ editor", "/tools/cbz"), ("collections", "Collections", "/tools/collections"),
           ("combine", "Combine CBZ", "/tools/combine")]


def tabs(request: Request) -> list[tuple[str, str, str]]:
    """The shared tab bar, with this module's three tabs added when the shared helper does not know them."""
    found = tabs_for(request)
    have = {t[0] for t in found}
    return [*found, *(t for t in MY_TABS if t[0] not in have)]


async def tool_page(request: Request, template: str, tab: str, title: str, **ctx):
    return await render(request, template, active="tools", page_title=title, tab=tab, tabs=tabs(request), **ctx)
