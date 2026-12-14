"""Missing chapters: ported from tests/test_missing_chapters.py."""
import pytest
from sqlalchemy import delete

from manga_manager.app.models import Library
from manga_manager.app.tools.missing import find_missing, to_ranges


def ch(lo, hi=None, special=False):
    return {"minNumber": lo, "maxNumber": lo if hi is None else hi, "isSpecial": special, "files": []}


def test_gap_inside_run():
    assert find_missing([ch(1), ch(2), ch(5)]) == [3, 4]


def test_no_gaps_before_first_chapter():
    assert find_missing([ch(125), ch(127)]) == [126]
    assert find_missing([ch(0), ch(100), ch(102)]) == [101]  # 0 is a prologue, not the start of the run
    assert find_missing([ch(0), ch(1), ch(3)]) == [2]


def test_decimals_ignored_both_ways():
    assert find_missing([ch(1), ch(1.5), ch(2)]) == []
    assert find_missing([ch(1), ch(2.5), ch(4)]) == [2, 3]


def test_ranged_file_covers_its_range():
    assert find_missing([ch(1), ch(2, 4), ch(5)]) == []


def test_volume_only_and_specials_skipped():
    assert find_missing([ch(-100000), ch(3, special=True)]) == []
    assert find_missing([]) == []


def test_to_ranges():
    assert to_ranges([3, 7, 8, 9]) == [[3, 3], [7, 9]]
    assert to_ranges([]) == []


# ---- Checker (needs Postgres)
def setup_series(env):
    chapters = {1: [ch(1), ch(4)], 2: [ch(1), ch(2)], 3: [ch(1), ch(3)], 4: [ch(1), ch(6)]}
    for sid, name, lib in ((1, "Beta", 1), (2, "Complete", 1), (3, "Novel", 2), (4, "Alpha", 3)):
        env.kavita.series[sid] = {"name": name, "libraryId": lib, "chapters": [
            {**c, "id": sid * 100 + i} for i, c in enumerate(chapters[sid])]}


async def map_libraries(env, *ids):
    async with env.sm() as s, s.begin():
        await s.execute(delete(Library))
        for i in ids:
            s.add(Library(name=f"L{i}", category_rule=f"L{i}", kavita_library_id=i, path=f"/x/{i}"))


async def test_run_keeps_mapped_libraries_with_gaps_sorted_by_count(env):
    setup_series(env)
    await map_libraries(env, 1, 3)
    result = await env.missing.run()
    assert [(s["name"], s["count"], s["missing"]) for s in result["series"]] == [
        ("Alpha", 4, [[2, 5]]), ("Beta", 2, [[2, 3]])]
    assert (await env.missing.result())["series"] == result["series"]


async def test_library_setting_overrides_the_table(env):
    setup_series(env)
    await env.settings.set_many({"miss.library_ids": ["2"]})        # the settings form stores digit strings
    assert [s["name"] for s in (await env.missing.run())["series"]] == ["Novel"]


async def test_failing_series_is_skipped_but_keeps_its_previous_entry(env):
    setup_series(env)
    await map_libraries(env, 1, 3)
    await env.missing.run()
    env.kavita.broken = {1}
    assert [s["name"] for s in (await env.missing.run())["series"]] == ["Alpha", "Beta"]


async def test_all_lookups_failing_keeps_the_previous_result(env):
    setup_series(env)
    await map_libraries(env, 1, 3)
    await env.missing.run()
    env.kavita.broken = {1, 2, 3, 4}
    result = await env.missing.run()
    assert result["error"] and len(result["series"]) == 2


async def test_no_mapped_library_is_explained(env, sm):
    async with sm() as s, s.begin():
        await s.execute(delete(Library))
    assert "No manga library" in (await env.missing.run())["error"]


async def test_ignore_roundtrip_and_pruning(env):
    setup_series(env)
    await map_libraries(env, 1, 3)
    await env.missing.run()
    assert await env.missing.ignore(4) == [4]
    await env.missing.ignore(4)
    await env.missing.ignore(999)           # not a series any more: pruned by the next check
    assert await env.missing.open_count() == 1
    await env.missing.run()
    assert await env.missing.ignored() == {4}
    assert await env.missing.unignore(4) == []
    assert await env.missing.open_count() == 2


async def test_concurrent_ignores_lose_nothing(env):
    import asyncio
    await asyncio.gather(*(env.missing.ignore(i) for i in range(100, 130)))
    assert await env.missing.ignored() == set(range(100, 130))
    await asyncio.gather(*(env.missing.unignore(i) for i in range(100, 130)))
    assert await env.missing.ignored() == set()


async def test_due_follows_schedule_and_interval(env):
    setup_series(env)
    await map_libraries(env, 1, 3)
    assert await env.missing.due()                      # never checked
    await env.missing.run()
    assert not await env.missing.due()
    await env.settings.set_many({"miss.enabled": False})
    assert not await env.missing.due()
