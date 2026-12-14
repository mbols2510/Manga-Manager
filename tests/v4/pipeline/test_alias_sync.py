"""Ports of tests/test_alias_auto.py: official / "no official yet" auto-aliases."""
from sqlalchemy import select

from manga_manager.app.models import Alias, AliasHidden
from manga_manager.app.pipeline.aliases import load_alias_book, sync_aliases
from manga_manager.app.pipeline.config import load_config
from manga_manager.app.pipeline.matching import SuwaManga

from .conftest import make_cbz, sm_

MANGAS = [SuwaManga(1, "Alpha", ["ADULT_OFFICIAL"]), SuwaManga(2, "Beta", ["Regular"]),
          SuwaManga(3, "Gamma", ["Regular", "adult_official"]), SuwaManga(4, "Delta", []),
          SuwaManga(5, "Epsilon", ["ADULT"]), SuwaManga(6, "Zeta (Official)", ["ADULT"]),
          SuwaManga(7, "Eta", ["ADULT_COMPLETE"])]


async def aliases(env):
    async with env.sm() as s:
        return {a.suwayomi_title: (a.kavita_name, a.rank, a.watch) for a in (await s.execute(select(Alias))).scalars()}


async def cfg_of(env, **settings):
    if settings:
        await env.settings.set_many(settings)
    return await load_config(env.settings, env.sm, env.data)


async def test_sync_adds_official_manga_pending_and_the_rest_as_watch(env):
    added = await sync_aliases(env.sm, await cfg_of(env), MANGAS)
    assert added == ["Alpha", "Gamma", "Epsilon", "Eta"]
    got = await aliases(env)
    assert got["Alpha"] == ("", 1, False) and got["Gamma"] == ("", 1, False)          # blocked until a source is set
    assert got["Epsilon"] == ("", 0, True) and got["Eta"] == ("", 0, True)            # watch: still processed
    assert "Zeta (Official)" not in got and "Beta" not in got and "Delta" not in got
    book = await load_alias_book(env.sm, await cfg_of(env))
    assert book.alias_pending("Alpha") and not book.alias_pending("Epsilon") and book.source_rank("Alpha") == 1


async def test_sync_is_idempotent_and_keeps_existing_aliases(env):
    async with env.sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Alpha", kavita_name="Kavita Alpha"))
    cfg = await cfg_of(env)
    first = await sync_aliases(env.sm, cfg, MANGAS)
    assert "Alpha" not in first and (await aliases(env))["Alpha"][0] == "Kavita Alpha"
    assert await sync_aliases(env.sm, cfg, MANGAS) == []


async def test_watch_entry_goes_away_when_the_manga_leaves_and_hidden_is_never_added(env):
    cfg = await cfg_of(env)
    await sync_aliases(env.sm, cfg, MANGAS)
    async with env.sm() as s, s.begin():
        s.add(AliasHidden(title_key="eta", title="Eta"))
    gone = [m for m in MANGAS if m.title != "Epsilon"]
    await sync_aliases(env.sm, cfg, gone)
    got = await aliases(env)
    assert "Epsilon" not in got and "Alpha" in got
    async with env.sm() as s, s.begin():
        await s.execute(Alias.__table__.delete().where(Alias.suwayomi_title == "Eta"))
    await sync_aliases(env.sm, cfg, MANGAS)
    assert "Eta" not in await aliases(env), "hidden manga are never listed again"
    assert await sync_aliases(env.sm, cfg, []) == [] and "Alpha" in await aliases(env), "empty answer wipes nothing"


async def test_watch_manga_moving_to_the_official_category_becomes_pending(env):
    cfg = await cfg_of(env)
    await sync_aliases(env.sm, cfg, [SuwaManga(5, "Epsilon", ["ADULT"])])
    assert (await aliases(env))["Epsilon"] == ("", 0, True)
    added = await sync_aliases(env.sm, cfg, [SuwaManga(5, "Epsilon", ["ADULT", "ADULT_OFFICIAL"])])
    assert added == ["Epsilon"] and (await aliases(env))["Epsilon"] == ("", 1, False)


async def test_sync_disabled_or_dry_run_adds_nothing(env):
    off = await cfg_of(env, **{"pipeline.official_library": "", "pipeline.no_official_categories": []})
    assert await sync_aliases(env.sm, off, MANGAS) == []
    on = await cfg_of(env, **{"pipeline.official_library": "ADULT_OFFICIAL"})
    assert await sync_aliases(env.sm, on, MANGAS, dry_run=True) == []
    assert await aliases(env) == {}


async def test_watch_manga_is_still_processed(env):
    folder = env.downloads / "Src" / "Epsilon"
    make_cbz(folder / "1.cbz", "Epsilon", "1")
    env.suwa.mangas = [sm_(5, "Epsilon", ["ADULT", "Adult"])]
    out = await env.run()
    assert out["moved"] == 1 and (env.libs["Adult"] / "Epsilon" / "1.cbz").exists()
    assert (await aliases(env))["Epsilon"] == ("", 0, True)
