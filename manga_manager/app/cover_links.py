"""Signed cover links, so notification clients that have no login (Discord's image proxy, the ntfy phone app) can load a
cover: `/thumb/<id>.png?s=<sig>` and `/kcover/<id>.png?s=<sig>`.

The signature is an HMAC-SHA256 of "<kind>:<id>" with the stored secret (the one that signs login cookies, created on
first use, so it survives restarts). It does not expire: a notification can be opened days later and ntfy keeps the
attachment URL. It cannot be forged or used to reach another id, and a link only ever returns that one cover."""
from __future__ import annotations

import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .models import Setting

SECRET_KEY = "_ui.session_secret"   # underscore: not in settings_store.DEFAULTS, so never listed or editable
SIG_LEN = 32


async def load_secret(sessionmaker) -> str:
    """The stored signing secret; created when missing (race-safe)."""
    async with sessionmaker() as s, s.begin():
        await s.execute(insert(Setting).values(key=SECRET_KEY, value=secrets.token_urlsafe(48))
                        .on_conflict_do_nothing(index_elements=["key"]))
        return (await s.execute(select(Setting.value).where(Setting.key == SECRET_KEY))).scalar_one()


def sign(secret: str, kind: str, item_id: int) -> str:
    return hmac.new(secret.encode(), f"cover:{kind}:{int(item_id)}".encode(), hashlib.sha256).hexdigest()[:SIG_LEN]


def verify(secret: str, kind: str, item_id: int, signature: str | None) -> bool:
    return bool(signature) and hmac.compare_digest(sign(secret, kind, item_id), signature)


def path(secret: str, kind: str, item_id: int) -> str:
    """Relative URL: kind is "thumb" (Suwayomi manga id) or "kcover" (Kavita series id)."""
    return f"/{kind}/{int(item_id)}.png?s={sign(secret, kind, item_id)}"
