"""DB-backed settings: typed defaults, JSON values, edited through the API/UI."""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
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
    "notify.ntfy_enabled": (True, bool),
    "notify.discord_enabled": (True, bool),
    "notify.discord_emoji_new": ("", str),
    "notify.discord_emoji_replaced": ("", str),
    "notify.discord_emoji_duplicate": ("", str),
    # light novels: their own ntfy topic / server / token and Discord webhook; empty = the manga ones
    "notify.novels_ntfy_topic": ("", str),
    "notify.novels_ntfy_url": ("", str),
    "notify.novels_ntfy_token": ("", str),
    "notify.novels_discord_webhook": ("", str),
    "notify.digest": (False, bool),
    "notify.quiet_hours": ("", str),
    # Suwayomi downloads folder as seen from this container; used to warn when a library is on another filesystem
    "paths.suwayomi_downloads": ("", str),
    # ---- pipeline (phase 3)
    "paths.suwayomi_thumbnails": ("", str),
    "pipeline.approve_new": (True, bool),        # brand-new series wait on the Updates page
    "pipeline.settle_seconds": (120, int),
    "pipeline.wait_for_whole_manga": (True, bool),
    "pipeline.check_download_queue": (True, bool),
    "pipeline.extensions": ([".cbz"], list),
    "pipeline.official_library": ("ADULT_OFFICIAL", str),
    "pipeline.no_official_categories": (["ADULT", "ADULT_COMPLETE"], list),
    "pipeline.skip_recheck_seconds": (3600, int),
    "pipeline.housekeeping_minutes": (360, int),
    "pipeline.keep_days": (14, int),
    "pipeline.move_workers": (4, int),          # chapters moved at once (network shares are latency bound)
    # address in the browser of the person using the dashboard; Kavita links open this one. Empty = KAVITA_PUBLIC_URL,
    # then the internal KAVITA_URL.
    "kavita.public_url": ("", str),
    # the same for links to a manga in Suwayomi. Empty = SUWAYOMI_PUBLIC_URL, then the internal SUWAYOMI_URL.
    "suwayomi.public_url": ("", str),
    # Manga Manager's own library scan; while on, Suwayomi's update timer and auto-download are off
    "suwayomi.scan_enabled": (False, bool),
    "suwayomi.scan_interval_hours": (6, int),     # used as 1..168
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
    "covers.monthly": (True, bool),
    "covers.lock": (True, bool),
    "covers.write_file": (False, bool),
    "covers.file_name": ("cover.png", str),
    "notify.ntfy_topic": ("Manga_Updates", str),
    "notify.ntfy_token": ("", str),
    "notify.dashboard_url": ("", str),
    "notify.delay_seconds": (10.0, float),
    # ---- dashboard pages
    # library / category names or globs (adult*, hentai*): plain names also match "<name>_..." and "<name> ..."
    "ui.blur_categories": (["hentai*"], list),            # covers blurred until revealed
    "ui.mature_categories": (["adult*", "hentai*", "*18+*", "*+18*"], list),  # get an 18+ badge and a frame (manga, novel and fanfic libraries alike)
}


# Never exported, never rendered back: they stay in the database of the installation that holds them.
SECRET_KEYS = frozenset({"notify.discord_webhook", "notify.ntfy_token", "notify.novels_ntfy_token",
                         "notify.novels_discord_webhook"})

# Environment variables (the 3.x container got them from `env_file: .env`) used when the database holds no value.
# A value saved on the Settings page always wins; an empty saved value counts as "not set".
ENV_FALLBACKS = {
    "NTFY_URL": "notify.ntfy_url", "NTFY_TOKEN": "notify.ntfy_token", "NTFY_TOPIC": "notify.ntfy_topic",
    "NTFY_ENABLED": "notify.ntfy_enabled", "DISCORD_WEBHOOK_URL": "notify.discord_webhook",
    "DISCORD_ENABLED": "notify.discord_enabled", "DISCORD_EMOJI_NEW": "notify.discord_emoji_new",
    "DISCORD_EMOJI_REPLACED": "notify.discord_emoji_replaced", "DISCORD_EMOJI_DUPLICATE": "notify.discord_emoji_duplicate",
    "NOVELS_NTFY_URL": "notify.novels_ntfy_url", "NOVELS_NTFY_TOPIC": "notify.novels_ntfy_topic",
    "NOVELS_NTFY_TOKEN": "notify.novels_ntfy_token", "NOVELS_DISCORD_WEBHOOK_URL": "notify.novels_discord_webhook",
    "WEB_PUBLIC_URL": "notify.dashboard_url", "KAVITA_PUBLIC_URL": "kavita.public_url",
    "SUWAYOMI_PUBLIC_URL": "suwayomi.public_url",
}


def _env_value(key: str) -> Any:
    """The environment's value for a setting, typed, or None when unset or unusable."""
    for var, k in ENV_FALLBACKS.items():
        if k != key:
            continue
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        typ = DEFAULTS[key][1]
        if typ is bool:
            return raw.lower() in {"1", "true", "yes", "on"}
        return raw.rstrip("/") if key.endswith(("_url", "public_url")) and typ is str else raw
    return None


_ENV_KEYS = frozenset(ENV_FALLBACKS.values())

# switched by ScanEngine.enable() only, which also stores and restores Suwayomi's own timer and auto-download
MANAGED_KEYS = frozenset({"suwayomi.scan_enabled"})


class SettingsError(ValueError):
    pass


class SettingsStore:
    def __init__(self, sessionmaker: async_sessionmaker):
        self._sm = sessionmaker
        self._listeners: list[Callable[[dict[str, Any]], Awaitable[None] | None]] = []

    def on_change(self, listener) -> None:
        """Call `listener(changed_values)` after every save, so anything that holds a copy of a setting (a cache
        lifetime, decorative frames) picks the new value up without a restart."""
        self._listeners.append(listener)

    async def stored(self) -> dict[str, Any]:
        async with self._sm() as s:
            return {r.key: r.value for r in (await s.execute(select(Setting))).scalars()}

    @staticmethod
    def _empty(value: Any) -> bool:
        return value is None or value == ""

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
        """Every setting, read from the database on each call (nothing is cached): saved value, else the
        environment (ENV_FALLBACKS), else the default."""
        stored = await self.stored()
        out = {}
        for k, (d, _) in DEFAULTS.items():
            if k in stored and not (k in _ENV_KEYS and self._empty(stored[k])):
                out[k] = stored[k]
                continue
            env = _env_value(k) if k in _ENV_KEYS else None
            out[k] = env if env is not None else stored.get(k, d)
        return out

    async def sources(self) -> dict[str, str]:
        """key -> "saved" | "env" | "default" (what the Settings page shows next to secrets)."""
        stored = await self.stored()
        out = {}
        for k in DEFAULTS:
            if k in stored and not (k in _ENV_KEYS and self._empty(stored[k])):
                out[k] = "saved"
            else:
                out[k] = "env" if k in _ENV_KEYS and _env_value(k) is not None else "default"
        return out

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
        for listener in self._listeners:
            try:
                res = listener(clean)
                if hasattr(res, "__await__"):
                    await res
            except Exception:  # noqa: BLE001 - a listener never makes a save fail
                import logging
                logging.getLogger(__name__).warning("settings listener failed", exc_info=True)
        return await self.all()
