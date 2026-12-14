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
    # Suwayomi downloads folder as seen from this container; used to warn when a library is on another filesystem
    "paths.suwayomi_downloads": ("", str),
    # ---- pipeline (phase 3)
    "paths.suwayomi_thumbnails": ("", str),
    "pipeline.settle_seconds": (120, int),
    "pipeline.wait_for_whole_manga": (True, bool),
    "pipeline.check_download_queue": (True, bool),
    "pipeline.extensions": ([".cbz"], list),
    "pipeline.official_library": ("ADULT_OFFICIAL", str),
    "pipeline.no_official_categories": (["ADULT", "ADULT_COMPLETE"], list),
    "pipeline.skip_recheck_seconds": (3600, int),
    "pipeline.housekeeping_minutes": (360, int),
    "pipeline.keep_days": (14, int),
    # address in the browser of the person using the dashboard; Kavita links open this one. Empty = KAVITA_PUBLIC_URL,
    # then the internal KAVITA_URL.
    "kavita.public_url": ("", str),
    "kavita.align_series_name": (True, bool),
    "kavita.new_series_timeout": (300, int),
    "kavita.scan_delay": (10, int),
    "kavita.scan_bulk_enabled": (False, bool),
    "kavita.scan_bulk_threshold": (5, int),
    "kavita.scan_poll_interval": (15, int),
    "kavita.scan_wait_timeout": (1800, int),
    "src.enabled": (True, bool),
    "src.auto_detect": (True, bool),
    "src.min_page_pct": (60, int),
    "covers.enabled": (True, bool),
    "covers.lock": (True, bool),
    "covers.write_file": (False, bool),
    "covers.file_name": ("cover.png", str),
    "notify.ntfy_topic": ("Manga_Updates", str),
    "notify.ntfy_token": ("", str),
    "notify.dashboard_url": ("", str),
    "notify.delay_seconds": (10.0, float),
    # ---- dashboard pages
    "ui.blur_categories": (["Hentai"], list),            # library names whose covers are blurred until revealed
    "ui.mature_categories": (["Adult", "Hentai"], list),  # library names that get an 18+ badge
}


# Never exported, never rendered back: they stay in the database of the installation that holds them.
SECRET_KEYS = frozenset({"notify.discord_webhook", "notify.ntfy_token"})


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
