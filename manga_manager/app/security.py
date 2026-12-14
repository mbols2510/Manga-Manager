"""Password hashing (werkzeug-compatible scrypt format, so 3.x hashes keep working) and role checks."""
from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import func, select

from .models import User

_basic = HTTPBasic(auto_error=False)
_N, _R, _P = 32768, 8, 1


def _scrypt(password: str, salt: str, n: int, r: int, p: int) -> str:
    return hashlib.scrypt(password.encode(), salt=salt.encode(), n=n, r=r, p=p, maxmem=132 * n * r * p).hex()


def hash_password(password: str) -> str:
    salt = secrets.token_urlsafe(16)
    return f"scrypt:{_N}:{_R}:{_P}${salt}${_scrypt(password, salt, _N, _R, _P)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        method, salt, digest = stored.split("$", 2)
        kind, n, r, p = method.split(":")
        if kind != "scrypt":
            return False
        return hmac.compare_digest(_scrypt(password, salt, int(n), int(r), int(p)), digest)
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password("dummy-password-for-timing")


async def authenticate(request: Request, creds: HTTPBasicCredentials | None = Depends(_basic)) -> User:
    unauthorised = HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required",
                                 headers={"WWW-Authenticate": 'Basic realm="manga-manager"'})
    if creds is None:
        raise unauthorised
    async with request.app.state.sessionmaker() as session:
        user = (await session.execute(
            select(User).where(func.lower(User.username) == creds.username.lower()))).scalar_one_or_none()
    ok = verify_password(creds.password, user.password_hash if user else _DUMMY)
    if not user or not ok:
        raise unauthorised
    return user


async def require_viewer(user: User = Depends(authenticate)) -> User:
    return user  # any role


async def require_admin(user: User = Depends(authenticate)) -> User:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin role required")
    return user
