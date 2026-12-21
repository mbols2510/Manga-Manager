"""Doubles: ported from tests/test_double_chapters.py (pure formatting + the tool against a fake Kavita)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from manga_manager.app.models import Outbox, TrashItem
from manga_manager.app.tools import doubles as dc
from manga_manager.app.tools.kv import KV

from .conftest import chapter


def ch(cid, num, files=2):
    return {"id": cid, "sortOrder": num, "number": str(num), "range": str(num), "title": "", "files": [
        {"id": cid * 10 + i, "filePath": f"/manga/Regular/S/ch{num}-{i}.cbz", "bytes": 100 + i, "pages": 20}
        for i in range(files)]}


def series(sid, name, nums, lib=1):
    return {"id": sid, "name": name, "libraryId": lib, "chapters": [ch(sid * 100 + int(n * 10), n) for n in nums]}


# ------------------------------------------------------------------ pure formatting
def test_chapter_number_wins_over_kavitas_bumped_sort_order():
    """Real Kavita reports sortOrder 1.1 for chapter 1 once it has two files."""
    assert dc.compress_chapters([{"number": "1", "sortOrder": 1.1}, {"number": "2", "sortOrder": 2}]) == "ch 1–2"


def test_compress_ranges():
    cs = lambda *n: [{"sortOrder": x} for x in n]
    assert dc.compress_chapters(cs(12, 13, 14, 20)) == "ch 12–14, 20"
    assert dc.compress_chapters(cs(5)) == "ch 5"
    assert dc.compress_chapters(cs(3, 1, 2, 2)) == "ch 1–3"
    assert dc.compress_chapters(cs(1, 2, 2.5, 3)) == "ch 1–2, 2.5, 3"      # halves never join a range
    assert dc.compress_chapters([{"sortOrder": "x", "title": "Extra"}]) == "Extra"


def test_digest_with_series_and_delta():
    current = [series(1, "Berserk", [12, 13, 14, 20]), series(2, "Akira", [1])]
    previous = [f"2:{2 * 100 + 10}", "9:999"]            # Akira ch1 was already there, plus one that got fixed
    d = dc.build_digest(current, previous, "https://m.example", {1: "Regular"})
    assert d["title"] == "📚 Weekly double chapters · 2 series"
    assert "ch 12–14, 20" in d["message"]
    assert "+4 new · −1 fixed since last week" in d["message"]
    assert d["message"].index("Akira") < d["message"].index("Berserk")
    assert "**Regular** (2)" in d["message"]
    assert d["tags"] == ["books"] and d["priority"] == 3
    assert d["actions"] == [{"action": "view", "label": "Open dashboard", "url": "https://m.example/tools/doubles"}]


def test_digest_groups_by_library_name():
    d = dc.build_digest([series(1, "A", [1], lib=1), series(2, "B", [1], lib=2)], None, "", {1: "Regular", 2: "Adult"})
    msg = d["message"]
    assert msg.index("**Adult**") < msg.index("**Regular**")
    assert d["actions"] == [] and "since last week" not in msg


def test_digest_empty_and_priority():
    d = dc.build_digest([], None, "")
    assert d["title"] == "✅ Double chapters · all clean"
    assert d["tags"] == ["white_check_mark"] and d["priority"] == 2
    assert "−2 fixed since last week" in dc.build_digest([], ["1:1", "1:2"], "")["message"]
    many = dc.build_digest([series(i, f"S{i}", [1]) for i in range(1, 11)], None, "")
    assert many["tags"] == ["warning"] and many["priority"] == 4


def test_digest_no_change():
    s = [series(1, "A", [1])]
    assert "No change since last week" in dc.build_digest(s, dc.snapshot_keys(s), "")["message"]


def test_digest_truncates_under_limit():
    big = [series(i, f"Series number {i} " + "x" * 40, list(range(1, 60, 2))) for i in range(1, 120)]
    d = dc.build_digest(big, None, "https://m.example")
    assert len(d["message"].encode()) <= 4000
    assert "…and" in d["message"] and "more lines" in d["message"]


def test_digest_due_once_per_iso_week():
    mon_8, mon_9, wed = datetime(2026, 11, 2, 8, 0), datetime(2026, 11, 2, 9, 5), datetime(2026, 11, 4, 3, 0)
    assert not dc.digest_due(mon_8, 0, 9, None)
    assert dc.digest_due(mon_9, 0, 9, None)
    assert dc.digest_due(wed, 0, 9, "2026-W44")          # missed Monday: sent when next checked
    assert not dc.digest_due(mon_9, 0, 9, dc.iso_week(mon_9))
    assert dc.digest_due(datetime(2026, 11, 9, 9, 0), 0, 9, dc.iso_week(mon_9))
    assert not dc.digest_due(wed, 4, 9, None)             # Friday digest not due on Wednesday


def test_path_mapping_needs_a_full_directory_prefix(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    (root / "a.cbz").write_bytes(b"x")
    m = dc.PathMapper([dc.LibMap(1, "R", str(root), ["/kavita"])])
    assert m.is_safe(m.to_local("/kavita/a.cbz", 1), 1)
    assert not m.is_safe(m.to_local("/kavita-backup/a.cbz", 1), 1)
    assert not m.is_safe(m.to_local("/kavita/../etc/passwd", 1), 1)
    assert not m.is_safe(str(root / "a.cbz"), 2)          # a library that is not mapped is never safe


# ------------------------------------------------------------------ tool with a fake Kavita
def seed(env):
    """Series 1 has chapters 1 and 2 with two files each; series 2 is clean."""
    k = env.kavita
    files = lambda n: [{"id": n * 10 + i, "filePath": env.file(f"Berserk/ch{n}-{i}.cbz", b"x" * (10 + i)),
                        "bytes": 10 + i, "pages": 2} for i in range(2)]
    k.series[1] = {"name": "Berserk", "libraryId": 1, "chapters": [chapter(n, n, files(n)) for n in (1, 2)]}
    k.series[2] = {"name": "Clean", "libraryId": 1, "chapters": [chapter(5, 5, [{"id": 50, "filePath": env.file("C/c.cbz"),
                                                                                "bytes": 16, "pages": 2}])]}


async def test_scan_remediate_and_trash(env):
    seed(env)
    out = await env.dc.run_scan()
    assert out["series"] == 1
    found = await env.dc.load_series()
    assert list(found) == ["1"] and len(found["1"]["chapters"]) == 2
    assert (await env.dc.meta())["lastScan"]

    c = found["1"]["chapters"][0]
    res = await env.dc.remediate_chapter(1, c["id"], c["files"][0]["id"], actor="admin")
    assert len(res["moved"]) == 1
    assert len((await env.dc.load_series())["1"]["chapters"]) == 1
    trash = await env.dc.trash_list()
    assert len(trash) == 1 and trash[0]["expiresAt"] and trash[0]["seriesName"] == "Berserk"
    assert Path(trash[0]["trashPath"]).exists() and not Path(trash[0]["originalPath"]).exists()

    await env.dc.restore_trash(trash[0]["id"], actor="admin")
    assert await env.dc.trash_list() == [] and Path(trash[0]["originalPath"]).exists()
    assert (1, 1) in env.kavita.scans            # Kavita was asked to look at the series again

    with pytest.raises(ValueError):
        await env.dc.remediate_chapter(1, 999, 1)


async def test_scan_only_covers_mapped_libraries_and_keeps_previous_on_failure(env):
    seed(env)
    env.kavita.series[3] = {"name": "Elsewhere", "libraryId": 7, "chapters": [chapter(9, 9, [
        {"id": 90, "filePath": "/x/a.cbz", "bytes": 1, "pages": 1}, {"id": 91, "filePath": "/x/b.cbz", "bytes": 1, "pages": 1}])]}
    await env.dc.run_scan()
    assert list(await env.dc.load_series()) == ["1"]
    env.kavita.broken = {1}                       # a hiccup must not make a flagged series vanish
    await env.dc.run_scan()
    assert list(await env.dc.load_series()) == ["1"]
    env.kavita.broken = {1, 2}
    with pytest.raises(Exception, match="no chapters"):
        await env.dc.run_scan()
    assert env.dc.last_error and list(await env.dc.load_series()) == ["1"]


async def test_scan_needs_a_mapped_library(env, sm):
    from sqlalchemy import delete
    from manga_manager.app.models import Library
    async with sm() as s, s.begin():
        await s.execute(delete(Library))
    with pytest.raises(Exception, match="No manga library"):
        await env.dc.run_scan()


async def test_remediate_refuses_paths_outside_the_library(env, tmp_path):
    seed(env)
    await env.dc.run_scan()
    outside = tmp_path / "outside.cbz"
    outside.write_bytes(b"x")
    s = await env.dc.load_series()
    s["1"]["chapters"][0]["files"][1]["filePath"] = str(outside)
    await KV(env.sm, "dc").set("series", s)
    c = s["1"]["chapters"][0]
    res = await env.dc.remediate_chapter(1, c["id"], c["files"][0]["id"])
    assert res["moved"] == [] and outside.exists()


async def test_missing_file_to_keep_never_trashes_alternatives(env):
    seed(env)
    await env.dc.run_scan()
    c = (await env.dc.load_series())["1"]["chapters"][0]
    keep, other = c["files"][0], c["files"][1]
    Path(env.dc.trash_dir.parent).exists()
    (env.root / "Berserk" / Path(keep["filePath"]).name).unlink()
    with pytest.raises(ValueError, match="file to keep is missing"):
        await env.dc.remediate_chapter(1, c["id"], keep["id"])
    assert (env.root / "Berserk" / Path(other["filePath"]).name).exists() and not await env.dc.trash_list()


async def test_purge_expired_trash_and_retention_off(env, sm):
    seed(env)
    await env.dc.run_scan()
    c = (await env.dc.load_series())["1"]["chapters"][0]
    await env.dc.remediate_chapter(1, c["id"], c["files"][0]["id"])
    item = (await env.dc.trash_list())[0]
    async with sm() as s, s.begin():
        row = await s.get(TrashItem, item["id"])
        row.deleted_at = datetime.now(timezone.utc) - timedelta(days=30)
    await env.settings.set_many({"dc.trash_retention_days": 0})
    assert (await env.dc.purge_expired_trash())["idle"] and len(await env.dc.trash_list()) == 1
    await env.settings.set_many({"dc.trash_retention_days": 7})
    assert (await env.dc.purge_expired_trash())["purged"] == 1
    assert await env.dc.trash_list() == [] and not Path(item["trashPath"]).exists()


async def test_purge_never_touches_files_outside_the_trash(env, sm, tmp_path):
    victim = tmp_path / "precious.cbz"
    victim.write_bytes(b"x")
    tid = await env.dc.store.add_trash(original=env.root / "a.cbz", trash_path=victim, size=1, series_id=1,
                                       series_name="S", library_id=1, reason="x")
    assert await env.dc.purge_trash([tid]) == 0 and victim.exists()


async def test_restore_refuses_when_the_original_exists(env):
    seed(env)
    await env.dc.run_scan()
    c = (await env.dc.load_series())["1"]["chapters"][0]
    await env.dc.remediate_chapter(1, c["id"], c["files"][0]["id"])
    item = (await env.dc.trash_list())[0]
    Path(item["originalPath"]).write_bytes(b"new")
    with pytest.raises(ValueError, match="already exists"):
        await env.dc.restore_trash(item["id"])


async def test_restore_includes_pipeline_trash_but_not_foreign_paths(env, tmp_path):
    foreign = env.dc.trash_dir / "b" / "f.cbz"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"x")
    tid = await env.dc.store.add_trash(original=tmp_path / "elsewhere" / "f.cbz", trash_path=foreign, size=1,
                                       series_id=None, series_name=None, library_id=None, reason="x")
    with pytest.raises(ValueError, match="outside"):
        await env.dc.restore_trash(tid)


# ------------------------------------------------------------------ digest through the outbox
async def _digest_env(env):
    seed(env)
    await env.dc.run_scan()
    await env.settings.set_many({"dc.notify_weekday": 0, "dc.notify_hour": 0})


async def test_notify_tick_queues_once_per_week(env, sm):
    await _digest_env(env)
    first = await env.dc.notify_tick()
    second = await env.dc.notify_tick()
    assert "queued" in first["message"] and second["idle"]
    async with sm() as s:
        rows = list((await s.execute(select(Outbox))).scalars())
    assert len(rows) == 1 and rows[0].channel == "ntfy" and rows[0].target == "Double_Chapters"
    assert "Weekly double chapters" in rows[0].payload["raw"]["title"] and env.outbox_calls
    meta = await env.dc.meta()
    assert meta["lastDigestWeek"] and meta["lastDigestSnapshot"]
    await env.dc.outbox.deliver_due()
    body = env.ntfy.received[0]
    assert body["topic"] == "Double_Chapters" and body["markdown"] is True and body["priority"] == 3
    assert body["click"] == "https://m.example/tools/doubles"


async def test_notify_tick_waits_for_a_scan_and_for_settings(env):
    await env.settings.set_many({"dc.notify_hour": 0})
    assert (await env.dc.notify_tick())["idle"]            # no scan yet
    await env.settings.set_many({"dc.notify_enabled": False})
    seed(env)
    await env.dc.run_scan()
    assert (await env.dc.notify_tick())["idle"]


async def test_force_digest_delivers_and_leaves_state_alone(env):
    await _digest_env(env)
    out = await env.dc.send_digest(force=True)
    assert out == {"queued": True, "sent": True} and len(env.ntfy.received) == 1
    assert "lastDigestWeek" not in await env.dc.meta()
    env.ntfy.fail = True
    out = await env.dc.send_digest(force=True)
    assert out["sent"] is False and "503" in out["error"]


async def test_digest_without_ntfy_or_findings(env):
    await env.settings.set_many({"notify.ntfy_url": ""})
    assert (await env.dc.send_digest(force=True))["queued"] is False
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "dc.notify_always": False})
    assert (await env.dc.send_digest())["queued"] is False         # nothing found, 'always' is off


async def test_a_copy_deleted_by_hand_leaves_the_list_even_though_kavita_still_lists_it(env):
    seed(env)
    await env.dc.run_scan()
    c = (await env.dc.load_series())["1"]["chapters"][0]
    gone = Path(c["files"][0]["filePath"]).name
    (env.root / "Berserk" / gone).unlink()                 # the user deleted the extra file; Kavita has not rescanned
    out = await env.dc.run_scan()
    assert out["stale"] == 1
    chapters = (await env.dc.load_series())["1"]["chapters"]
    assert len(chapters) == 1 and c["id"] not in [x["id"] for x in chapters]
    await env.dc.drain()
    assert (1, 1) in env.kavita.scans                      # and Kavita was asked to rescan the series


async def test_recheck_one_series_drops_deleted_copies_and_rescans(env):
    seed(env)
    await env.dc.run_scan()
    series = await env.dc.load_series()
    for c in series["1"]["chapters"]:
        (env.root / "Berserk" / Path(c["files"][0]["filePath"]).name).unlink()
    out = await env.dc.recheck_series(1, 1)
    assert out == {"found": False, "missing": 2, "rescanned": True}
    assert await env.dc.load_series() == {} and (1, 1) in env.kavita.scans
    # nothing missing: no rescan is requested
    seed(env)
    await env.dc.run_scan()
    env.kavita.scans.clear()
    assert (await env.dc.recheck_series(1, 1))["rescanned"] is False and env.kavita.scans == []


async def test_drain_gives_up_and_names_the_stuck_task(tapp):
    """A hung background task must fail drain() with its stack (a CI hang used to run into the 120 s test timeout)."""
    import asyncio
    doubles = tapp.tools.doubles
    stuck = doubles.spawn(asyncio.Event().wait())
    await asyncio.sleep(0)
    try:
        with pytest.raises(TimeoutError, match=r"1 background task\(s\) still running after 0\.2s"):
            await doubles.drain(timeout=0.2)
    finally:
        stuck.cancel()
        await asyncio.gather(stuck, return_exceptions=True)
    await doubles.drain()
