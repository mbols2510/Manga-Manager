"""Browser sessions: a signed cookie (itsdangerous) naming the user, plus a per-session CSRF token.

The signing secret lives in the settings table (created on first use), so sessions survive restarts and need
no extra environment variable. The JSON API keeps HTTP Basic; cookies are only honoured by UI routes."""
from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ..models import Setting, User

COOKIE = "mm_session"
MAX_AGE = 30 * 24 * 3600
_SECRET_KEY = "_ui.session_secret"  # underscore: not in settings_store.DEFAULTS, so never listed or editable


async def _secret(request: Request) -> str:
    app = request.app
    cached = getattr(app.state, "ui_secret", None)
    if cached:
        return cached
    async with app.state.sessionmaker() as s, s.begin():
        await s.execute(insert(Setting).values(key=_SECRET_KEY, value=secrets.token_urlsafe(48))
                        .on_conflict_do_nothing(index_elements=["key"]))
        value = (await s.execute(select(Setting.value).where(Setting.key == _SECRET_KEY))).scalar_one()
    app.state.ui_secret = value
    return value


async def _serializer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(await _secret(request), salt="mm-session")


async def make_cookie(request: Request, user: User) -> str:
    return (await _serializer(request)).dumps({"u": user.id, "c": secrets.token_urlsafe(24)})


def set_cookie(request: Request, response, value: str) -> None:
    secure = (request.headers.get("x-forwarded-proto") or request.url.scheme) == "https"
    response.set_cookie(COOKIE, value, max_age=MAX_AGE, httponly=True, samesite="lax", secure=secure, path="/")


@dataclass
class Session:
    user: User
    csrf: str


async def current_session(request: Request) -> Session | None:
    cached = getattr(request.state, "ui_session", False)
    if cached is not False:
        return cached
    request.state.ui_session = None
    raw = request.cookies.get(COOKIE)
    if raw:
        try:
            data = (await _serializer(request)).loads(raw, max_age=MAX_AGE)
        except BadSignature:
            data = None
        if data:
            async with request.app.state.sessionmaker() as s:
                user = await s.get(User, data["u"])
            if user:
                request.state.ui_session = Session(user, data["c"])
    return request.state.ui_session


class LoginRequired(Exception):
    def __init__(self, next_url: str):
        self.next_url = next_url


async def require_login(request: Request) -> Session:
    sess = await current_session(request)
    if sess is None:
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise LoginRequired(nxt)
    return sess


async def require_admin_session(sess: Session = Depends(require_login)) -> Session:
    if sess.user.role != "admin":
        raise HTTPException(403, "Admin role required")
    return sess


async def csrf_protect(request: Request, sess: Session = Depends(require_login)) -> Session:
    """State-changing UI requests must echo the session's CSRF token (X-CSRF-Token header or `csrf` form field)."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.headers.get("x-csrf-token")
        if not sent:
            try:
                sent = (await request.form()).get("csrf")
            except Exception:  # noqa: BLE001
                sent = None
        if not sent or not hmac.compare_digest(str(sent), sess.csrf):
            raise HTTPException(403, "Invalid or missing CSRF token. Reload the page and try again.")
    return sess


async def admin_write(request: Request, sess: Session = Depends(csrf_protect)) -> Session:
    if sess.user.role != "admin":
        raise HTTPException(403, "Admin role required")
    return sess


# --- login throttle: in-memory, per (ip, username); 8 failures per 10 minutes
_FAILS: dict[str, list[float]] = {}


def throttled(key: str) -> bool:
    now = time.monotonic()
    hits = [t for t in _FAILS.get(key, []) if now - t < 600]
    _FAILS[key] = hits
    return len(hits) >= 8


def record_failure(key: str) -> None:
    _FAILS.setdefault(key, []).append(time.monotonic())


def clear_failures(key: str) -> None:
    _FAILS.pop(key, None)


def safe_next(value: str | None) -> str:
    """Only same-site relative paths are accepted as a post-login redirect."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/libraries"


def login_url(next_url: str) -> str:
    return "/login?next=" + quote(next_url, safe="")
