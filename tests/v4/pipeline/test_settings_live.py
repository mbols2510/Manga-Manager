"""Saved settings take effect on the next use, without a restart: nothing may keep a copy of a setting."""
import pytest

from manga_manager.app.pipeline import preferred
from manga_manager.app.pipeline.config import _MAP, load_config
from manga_manager.app.settings_store import DEFAULTS

from .conftest import make_cbz




async def test_every_pipeline_setting_is_reread_by_the_next_config_load(env):
    """The audit: load_config is called per run / per request and must follow every saved change at once."""
    for key, attr in _MAP.items():
        typ = DEFAULTS[key][1]
        before = getattr(await load_config(env.settings, env.sm, env.data), attr)
        new = (not before) if typ is bool else (before + 11 if typ is int else "changed.png")
        await env.settings.set_many({key: new})
        assert getattr(await load_config(env.settings, env.sm, env.data), attr) == new, key
    for key, attr, value in (("pipeline.extensions", "extensions", (".epub",)),
                             ("pipeline.no_official_categories", "no_official_categories", ("X",))):
        await env.settings.set_many({key: list(value)})
        assert getattr(await load_config(env.settings, env.sm, env.data), attr) == value


async def test_min_page_share_saved_in_the_ui_applies_to_the_next_decision(env):
    dest, inc = env.tmp / "dest", env.tmp / "in"
    old = make_cbz(dest / "Series 10.cbz", "S", "10", pages=20)
    new = make_cbz(inc / "Series Official 10.cbz", "S", "10", pages=2)       # official copy with only 10 % of the pages

    async def plan():
        cfg = await load_config(env.settings, env.sm, env.data)
        return preferred.make_plan(enabled=cfg.src_enabled, extensions=cfg.extensions,
                                   min_page_pct=cfg.src_min_page_pct, ranks={old.name: 0},
                                   labels={new: "10"}, destination=dest, rank=1)
    await env.settings.set_many({"src.min_page_pct": 60})
    assert (await plan()).flagged and not (await plan()).replace        # kept both
    await env.settings.set_many({"src.min_page_pct": 1})                  # saved on the Settings page
    p = await plan()
    assert p.replace and not p.flagged                                    # replaces straight away, no restart
    await env.settings.set_many({"src.min_page_pct": 60})
    assert (await plan()).flagged


async def test_cache_lifetime_follows_a_saved_change(app):
    cache = app.state.kavita.cache
    await app.state.settings_store.set_many({"cache.series_ttl_seconds": 5.0})
    assert cache.ttl == 5.0 and app.state.suwayomi.cache.ttl == 5.0
    await app.state.settings_store.set_many({"cache.series_ttl_seconds": 0.0})
    assert cache.ttl == 0.0
