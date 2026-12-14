"""Jinja2 environment and the render helper shared by UI routers."""
from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from ... import __version__
from .session import current_session

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals["version"] = __version__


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
    ctx.setdefault("nav", NAV)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
