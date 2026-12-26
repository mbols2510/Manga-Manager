"""Cover links (Covers page): which Suwayomi entry gives a Kavita series its cover, and the monthly refresh."""
from datetime import datetime, timedelta, timezone

from manga_manager.app.pipeline.matching import KSeries, SuwaManga
from manga_manager.app.pipeline.aliases import AliasBook
from manga_manager.app.tools.covers import Covers, automatic, load_links, pick

from .conftest import jpeg_bytes, ks, sm_

SERIES = KSeries(id=3, name="Berserk", library_id=1, cover_locked=True)
NORMAL = SuwaManga(8, "Berserk", ["Regular"])
OFFICIAL = SuwaManga(9, "Berserk Deluxe", ["ADULT_OFFICIAL"])


def book(**forward):
    return AliasBook(forward={k.casefold(): (k, v) for k, v in forward.items()})


def test_automatic_prefers_the_normal_entry_even_over_an_alias_to_the_official_one():
    b = book(**{"Berserk Deluxe": "Berserk"})
    assert automatic(SERIES, b, [OFFICIAL, NORMAL], "ADULT_OFFICIAL") == NORMAL
    assert automatic(SERIES, b, [OFFICIAL], "ADULT_OFFICIAL") == OFFICIAL
    assert automatic(SERIES, b, [], "ADULT_OFFICIAL") is None


def test_pick_honours_the_link():
    mangas = [NORMAL, OFFICIAL]
    assert pick(SERIES, {"unhooked": True}, book(), mangas, "x") is None
    assert pick(SERIES, {"manga_id": 9}, book(), mangas, "x") == OFFICIAL
    assert pick(SERIES, {"manga_id": 77}, book(), mangas, "x") is None       # gone: no silent fallback
    assert pick(SERIES, None, book(), mangas, "x") == NORMAL


def covers_of(env):
    return [c[1] for c in env.kavita.calls if c[0] == "cover"]


def service(env):
    return Covers(sessionmaker=env.sm, suwayomi=env.pipe.d.suwayomi, kavita=env.pipe.d.kavita,
                  settings=env.settings, data_dir=env.data)


def two_series(env):
    (env.thumbs / "8.jpg").write_bytes(jpeg_bytes())
    (env.thumbs / "5.jpg").write_bytes(jpeg_bytes())
    env.kavita.series = [ks(3, "Berserk", 1, True, "/x/Berserk"), ks(4, "Monster", 1, True, "/x/Monster")]
    env.suwa.mangas = [sm_(8, "Berserk", ["Regular"]), sm_(5, "Monster", ["Regular"])]


async def test_monthly_is_on_only_for_series_whose_cover_the_tool_set(env):
    two_series(env)
    await env.pipe.store.record_cover_upload(3, 8, 0.0)
    result = await service(env).run()
    assert covers_of(env) == [3] and result["set"] == 1 and result["failed"] == []


async def test_unchanged_is_skipped_until_the_link_changes_or_forced(env):
    two_series(env)
    covers = service(env)
    await covers.save(3, monthly=True)
    await covers.run()
    await covers.run()
    assert covers_of(env) == [3]
    await covers.save(3, manga_id=5)
    await covers.run()
    await covers.run(only=3, force=True)
    assert covers_of(env) == [3, 3, 3]


async def test_set_now_does_not_switch_monthly_on(env):
    two_series(env)
    covers = service(env)
    await covers.run(only=4, force=True)
    assert covers_of(env) == [4]
    assert [r["monthly"] for r in await covers.rows()] == [False, False]


async def test_a_missing_manga_is_listed_as_failed_and_the_rest_still_runs(env):
    two_series(env)
    covers = service(env)
    await covers.save(3, monthly=True, manga_id=999)
    await covers.save(4, monthly=True)
    result = await covers.run()
    assert covers_of(env) == [4] and [f["name"] for f in result["failed"]] == ["Berserk"]


async def test_due_first_after_thirty_days(env):
    covers = service(env)
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    assert not await covers.due(now)                                  # first look only starts the clock
    assert not await covers.due(now + timedelta(days=29))
    assert await covers.due(now + timedelta(days=30))
    await env.settings.set_many({"covers.monthly": False})
    assert not await covers.due(now + timedelta(days=60))


async def test_first_time_step_skips_unhooked_and_uses_the_chosen_manga(env):
    two_series(env)
    env.kavita.series = [ks(3, "Berserk", 1, False, "/x/Berserk"), ks(4, "Monster", 1, False, "/x/Monster")]
    covers = service(env)
    await covers.save(3, unhooked=True)
    await env.follow.run()
    assert covers_of(env) == [4]


async def test_a_failed_run_does_not_wait_another_month(env):
    covers = service(env)
    now = datetime.now(timezone.utc)
    await covers.due(now - timedelta(days=31))                     # the clock started a month ago

    async def down():
        raise RuntimeError("Suwayomi down")
    covers.suwayomi = type("S", (), {"library": staticmethod(down)})()
    assert (await covers.run())["error"]
    assert await covers.due(now + timedelta(minutes=1))


async def test_changes_made_during_a_run_are_respected(env):
    two_series(env)
    covers = service(env)
    await covers.save(3, monthly=True)
    await covers.save(4, monthly=True)
    upload = covers.kavita.upload_series_cover

    async def upload_then_edit(sid, *a, **kw):
        out = await upload(sid, *a, **kw)
        if sid == 3:
            await covers.save(4, unhooked=True, monthly=False)      # "Monster" comes after "Berserk"
        return out
    covers.kavita.upload_series_cover = upload_then_edit
    try:
        await covers.run()
    finally:
        covers.kavita.upload_series_cover = upload
    assert covers_of(env) == [3] and (await load_links(env.sm))[4]["monthly"] is False


async def test_cover_file_written_on_a_move_honours_the_link(env):
    await env.settings.set_many({"covers.write_file": True})
    covers = service(env)
    assert await covers.file_source(3, 8) == 8
    await covers.save(3, unhooked=True)
    assert await covers.file_source(3, 8) is None
    await covers.save(3, unhooked=False, manga_id=5)
    assert await covers.file_source(3, 8) == 5
    assert await covers.file_source(None, 8) == 8          # a new series has no link yet
