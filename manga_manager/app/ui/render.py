"""Jinja2 environment and the render helper shared by UI routers."""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from ... import __version__
from .session import current_session

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals["version"] = __version__


def local_time(value: datetime | str) -> str:
    """A stored (UTC) time on the clock of the container's TZ."""
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    return when.astimezone().strftime("%Y-%m-%d %H:%M")


templates.env.filters["local"] = local_time


def _asset_version() -> str:
    """Short fingerprint of the files under static/: part of every asset URL (?v=) and of the service worker's cache
    name, so a new build is never served from a browser, proxy or service-worker copy of the old stylesheet."""
    h = hashlib.sha1(__version__.encode())
    for path in sorted((HERE / "static").rglob("*")):
        if path.is_file():
            st = path.stat()
            h.update(f"{path.relative_to(HERE / 'static')}:{st.st_size}:{int(st.st_mtime)}".encode())
    return h.hexdigest()[:10]


ASSET_V = _asset_version()
templates.env.globals["asset_v"] = ASSET_V

NAV = [  # key, label, href, icon path(s)
    ("updates", "Updates", "/updates", '<path d="M4 11 12 4l8 7v9H4z"/>'),
    ("suwayomi", "Suwayomi", "/suwayomi", '<path d="M4 5h16v14H4z"/>'),
    ("libraries", "Libraries", "/libraries", '<path d="M5 4v16M10 4v16M15 5l4 14"/>'),
    ("aliases", "Aliases", "/aliases", '<path d="M4 7h16M4 12h10M4 17h6"/>'),
    ("tools", "Tools", "/tools", '<path d="M14.7 6.3a4 4 0 0 0-5 5L4 17l3 3 5.7-5.7a4 4 0 0 0 5-5l-2.4 2.4-2.3-.7-.7-2.3z"/>'),
    ("settings", "Settings", "/settings",
     '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>'),
]


async def render(request: Request, name: str, status_code: int = 200, **ctx):
    sess = await current_session(request)
    ctx.setdefault("user", sess.user if sess else None)
    ctx.setdefault("is_admin", bool(sess and sess.user.role == "admin"))
    ctx.setdefault("csrf", sess.csrf if sess else "")
    from ..tools.ui_common import TABS
    ctx.setdefault("nav", NAV)
    ctx.setdefault("tool_nav", TABS)
    ctx.setdefault("ui_icons", UI_ICONS)
    ctx.setdefault("page_description", PAGE_DESCRIPTIONS.get(ctx.get("page_title", ""), ""))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)

# Shared navigation keeps the same line-icon language across desktop, search and mobile.
UI_ICONS = {
    "updates": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    "suwayomi": '<path d="M12 6C9 4 5 4 3 5v14c2-1 6-1 9 1 3-2 7-2 9-1V5c-2-1-6-1-9 1Zm0 0v14"/>',
    "libraries": '<path d="M4 4v16M8 4v16M12 4v16M16 4l4 15"/>',
    "aliases": '<path d="m10 13 4-4M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0m2 1 1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0" transform="translate(1 0)"/>',
    "tools": '<path d="m14 6 4-3a6 6 0 0 1-7 8L4 18a2 2 0 0 0 3 3l7-7a6 6 0 0 0 7-8l-3 4-4-4Z"/>',
    "settings": '<path d="M9 3h6l1 3 3 1 2 5-2 5-3 1-1 3H9l-1-3-3-1-2-5 2-5 3-1 1-3Z"/><circle cx="12" cy="12" r="3"/>',
    "search": '<circle cx="10.8" cy="10.8" r="6.8"/><path d="m16 16 4.5 4.5"/>',
    "palette": '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 0 0 16Z"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
    "close": '<path d="m6 6 12 12M6 18 18 6"/>',
    "logout": '<path d="M9 4H4v16h5m5-12 4 4-4 4m-6-4h13"/>',
    "doubles": '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/>',
    "missing": '<path d="M8 3H4v18h16V3h-4M9 3h6v4H9zM8 12h8m-8 4h4"/>',
    "stale": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "mangaupdates": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8v.01"/>',
    "deprecated": '<circle cx="12" cy="12" r="9"/><path d="m6 6 12 12"/>',
    "upgrades": '<path d="m12 3 8 4v6c0 4-8 8-8 8s-8-4-8-8V7l8-4Z"/><path d="m8 12 3 3 5-6"/>',
    "thumbs": '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1"/><path d="m3 17 5-5 4 4 4-6 5 7"/>',
    "media": '<path d="M12 3 2 20h20L12 3Z"/><path d="M12 10v4m0 3h.01"/>',
    "cbz": '<path d="M14 3H5v18h14V8l-5-5Zm0 0v5h5M8 12h8m-8 4h5"/>',
    "collections": '<path d="M3 7h7l2 2h9v12H3V7Zm0 0V3h8l2 2h8v4"/>',
    "combine": '<path d="M4 3v5c0 4 8 3 8 7v6m8-18v5c0 4-8 3-8 7m-4 2 4 4 4-4"/>',
    "workflow": '<rect x="8" y="2" width="8" height="5" rx="1"/><rect x="2" y="17" width="7" height="5" rx="1"/><rect x="15" y="17" width="7" height="5" rx="1"/><path d="M12 7v5m-6.5 5v-5h13v5"/>',
    "play": '<path d="m8 4 12 8-12 8V4Z"/>',
}
PAGE_DESCRIPTIONS = {
    "Updates": "Your collection, one chapter at a time.",
    "Suwayomi": "Your library, scans, sources and downloads.",
    "Libraries": "A home for everything you love to read.",
    "Aliases": "Different names. The same great story.",
    "Settings": "Make Manga Manager work your way.",
    "Doubles": "A cleaner library starts with one good copy.",
    "Missing chapters": "Find the gaps in your collection.",
    "Stale manga": "See which stories have gone quiet.",
    "Deprecated sources": "Know which sources to leave behind.",
    "Official upgrades": "Keep the best version of every chapter.",
    "Thumbnail cleanup": "A little housekeeping for your covers.",
    "Media issues": "Every page readable, every chapter in place.",
    "CBZ tools": "Edit, join and combine your chapter files.",
    "Collections": "Thoughtful rules. Effortless organization.",
    "Workflow": "Your library, working in harmony.",
    "Simulate next run": "See what happens next, before anything moves.",
}
