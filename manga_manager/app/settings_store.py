"""DB-backed settings: typed defaults, JSON values, edited through the API/UI."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from .models import Setting

# key -> (default, type). Unknown keys are rejected so typos do not silently create settings.
DEFAULTS: dict[str, tuple[Any, type]] = {
    "run.interval_minutes": (15, int),
    "run.enabled": (True, bool),
    "cache.series_ttl_seconds": (60.0, float),
    "notify.ntfy_url": ("", str),
    "notify.discord_webhook": ("", str),
    "notify.digest": (False, bool),
    "notify.quiet_hours": ("", str),
}


class SettingsError(ValueError):
    pass


class SettingsStore:
    def __init__(self, sessionmaker: async_sessionmaker):
        self._sm = sessionmaker

    @staticmethod
    def coerce(key: str, value: Any) -> Any:
        if key not in DEFAULTS:
            raise SettingsError(f"unknown setting: {key}")
        typ = DEFAULTS[key][1]
        if typ is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, typ) or (typ is int and isinstance(value, bool)):
            raise SettingsError(f"{key} must be {typ.__name__}")
        return value

    async def all(self) -> dict[str, Any]:
        async with self._sm() as s:
            stored = {r.key: r.value for r in (await s.execute(select(Setting))).scalars()}
        return {k: stored.get(k, d) for k, (d, _) in DEFAULTS.items()}

    async def get(self, key: str) -> Any:
        if key not in DEFAULTS:
            raise SettingsError(f"unknown setting: {key}")
        return (await self.all())[key]

    async def set_many(self, values: dict[str, Any]) -> dict[str, Any]:
        clean = {k: self.coerce(k, v) for k, v in values.items()}
        async with self._sm() as s, s.begin():
            for k, v in clean.items():
                stmt = insert(Setting).values(key=k, value=v)
                await s.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": v}))
        return await self.all()
