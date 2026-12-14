"""Process all: ported from tests/test_double_bulk.py (signatures, refusals, stale previews, locking)."""
import asyncio
import copy
import os
from pathlib import Path

import pytest

from manga_manager.app.tools import doubles as dcmod
from manga_manager.app.tools.doubles import Busy
from manga_manager.app.tools.kv import KV


async def build(env):
    def f(fid, name, mtime):
        return {"id": fid, "filePath": env.file(name, b"chapter contents", mtime), "bytes": 16, "pages": 2}
    await KV(env.sm, "dc").set("series", {
        "1": {"id": 1, "name": "First manga", "libraryId": 1, "chapters": [
            {"id": 11, "number": "1", "files": [f(1, "official-old.cbz", 1000), f(2, "official-new.cbz", 2000),
                                                 f(3, "fan-newest.cbz", 3000)]}]},
        "2": {"id": 2, "name": "Second manga", "libraryId": 1, "chapters": [
            {"id": 21, "number": "2", "files": [f(4, "unofficial.cbz", 2000), f(5, "newest.cbz", 3000)]}]}})
    await env.dc.update_meta(lastScan="2026-11-09T12:00:00Z")
    for sid, s in ((1, "First manga"), (2, "Second manga")):
        env.kavita.series[sid] = {"name": s, "libraryId": 1, "chapters": [{"id": 11 * sid, "number": "1", "pages": 2,
                                                                          "pagesRead": 0, "files": []}]}


def names(env):
    return {p.name for p in env.root.glob("*.cbz")}


async def finish(env):
    task = env.dc.bulk.task
    if task:
        await asyncio.wait_for(task, 5)
    assert not env.dc.bulk.running


async def test_preview_is_read_only_and_defaults_match_the_ui(env):
    await build(env)
    before = await env.dc.load_series()
    preview = await env.dc.bulk.preview()
    assert [p["keep"]["id"] for p in preview["chapters"]] == [2, 5]
    assert preview["seriesCount"] == 2 and preview["chapterCount"] == 2 and preview["fileCount"] == 3
    assert await env.dc.load_series() == before and await env.dc.trash_list() == [] and len(names(env)) == 5


async def test_apply_moves_only_reviewed_files_and_rescans_each_series_once(env):
    await build(env)
    await env.dc.bulk.start((await env.dc.bulk.preview())["fingerprint"])
    await finish(env)
    st = env.dc.bulk.status()
    assert st["moved"] == 3 and st["failed"] == 0 and st["phase"] == "Finished"
    assert names(env) == {"official-new.cbz", "newest.cbz"}
    assert len(await env.dc.trash_list()) == 3
    assert sorted(env.kavita.scans) == [(1, 1), (1, 2)]
    assert await env.dc.load_series() == {}


@pytest.mark.parametrize("change", ["replace", "remove", "rescan"])
async def test_stale_preview_rejected_before_any_move(env, change):
    await build(env)
    preview = await env.dc.bulk.preview()
    path = env.root / "official-new.cbz"
    if change == "replace":
        path.write_bytes(b"changed chapter")
    elif change == "remove":
        path.unlink()
    else:
        await env.dc.update_meta(lastScan="later scan")
    with pytest.raises(Busy, match="changed"):
        await env.dc.bulk.start(preview["fingerprint"])
    assert await env.dc.trash_list() == []


async def test_missing_unsafe_and_shared_files_are_skipped(env, tmp_path):
    await build(env)
    data = await env.dc.load_series()
    data["3"] = copy.deepcopy(data["2"])
    data["3"].update(id=3, name="Shared manga")
    await KV(env.sm, "dc").set("series", data)
    preview = await env.dc.bulk.preview()
    assert preview["chapterCount"] == 1 and len(preview["skipped"]) == 2      # the shared pair needs a human
    (env.root / "official-new.cbz").unlink()
    outside = tmp_path / "outside.cbz"
    outside.write_bytes(b"outside")
    data["2"]["chapters"][0]["files"][0]["filePath"] = str(outside)
    await KV(env.sm, "dc").set("series", data)
    preview = await env.dc.bulk.preview()
    assert len(preview["skipped"]) == 3 and outside.exists() and not await env.dc.trash_list()


async def test_partial_failure_keeps_trash_records_and_continues(env, monkeypatch):
    await build(env)
    real, calls = dcmod.to_trash, []

    def flaky(source, data_dir, **kw):
        calls.append(source)
        if len(calls) == 2:
            raise OSError("Simulated unavailable NAS")
        return real(source, data_dir, **kw)
    monkeypatch.setattr("manga_manager.app.tools.doubles.to_trash", flaky)
    await env.dc.bulk.start((await env.dc.bulk.preview())["fingerprint"])
    await finish(env)
    st = env.dc.bulk.status()
    assert st["failed"] == 1 and st["moved"] == 2 and st["done"] == 2
    trash = await env.dc.trash_list()
    assert len(trash) == 2 and all(Path(t["trashPath"]).exists() for t in trash) and len(env.kavita.scans) == 2


async def test_unreviewed_choice_cannot_move_anything(env):
    await build(env)
    plan = await env.dc.bulk.preview()
    choices = [{"seriesId": p["seriesId"], "chapterId": p["chapterId"], "keepFileId": p["keep"]["id"]}
               for p in plan["chapters"]]
    choices[0]["keepFileId"] = 9999
    with pytest.raises(ValueError):
        await env.dc.bulk.start(plan["fingerprint"], choices)
    assert not await env.dc.trash_list()


async def test_apply_honours_reviewed_file_selections(env):
    await build(env)
    plan = await env.dc.bulk.preview()
    choices = [{"seriesId": p["seriesId"], "chapterId": p["chapterId"], "keepFileId": p["keep"]["id"]}
               for p in plan["chapters"]]
    choices[0]["keepFileId"] = 3                    # the fan file, instead of the default official one
    await env.dc.bulk.start(plan["fingerprint"], choices)
    await finish(env)
    assert (env.root / "fan-newest.cbz").exists() and not (env.root / "official-new.cbz").exists()
    assert env.dc.bulk.status()["failed"] == 0


async def test_running_batch_blocks_other_writes(env):
    await build(env)
    entered, release = asyncio.Event(), asyncio.Event()
    real = env.dc.rescan_series

    async def slow(*a, **k):
        entered.set()
        await release.wait()
        return await real(*a, **k)
    env.dc.rescan_series = slow
    plan = await env.dc.bulk.preview()
    await env.dc.bulk.start(plan["fingerprint"])
    await asyncio.wait_for(entered.wait(), 5)
    try:
        assert env.dc.bulk.status()["running"]
        with pytest.raises(Busy):
            await env.dc.bulk.preview()
        with pytest.raises(Busy):
            await env.dc.bulk.start(plan["fingerprint"])
        with pytest.raises(Busy):
            await env.dc.remediate_chapter(1, 11, 2)
        assert (await env.dc.run_scan())["idle"]          # a scan cannot overwrite the batch's state
    finally:
        release.set()
        await finish(env)
    assert env.dc.bulk.status()["moved"] == 3


async def test_a_running_pipeline_blocks_bulk_moves(env):
    from manga_manager.app.runner import JobRunner
    runner = JobRunner(env.sm)
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
    runner.register("pipeline", slow)
    env.dc.runner = runner
    await build(env)
    plan = await env.dc.bulk.preview()
    task = asyncio.create_task(runner.run("pipeline"))
    await asyncio.sleep(0.05)
    with pytest.raises(Busy, match="Move Manga"):
        await env.dc.bulk.start(plan["fingerprint"])
    gate.set()
    await task
    assert not await env.dc.trash_list()


async def test_bulk_holds_the_pipeline_lock_while_it_works(env):
    from manga_manager.app.runner import ALREADY_RUNNING, JobRunner
    runner = JobRunner(env.sm)

    async def noop():
        return {"idle": True}
    runner.register("pipeline", noop)
    env.dc.runner = runner
    await build(env)
    entered, release = asyncio.Event(), asyncio.Event()
    real = env.dc.rescan_series

    async def slow(*a, **k):
        entered.set()
        await release.wait()
        return await real(*a, **k)
    env.dc.rescan_series = slow
    await env.dc.bulk.start((await env.dc.bulk.preview())["fingerprint"])
    await asyncio.wait_for(entered.wait(), 5)
    assert await runner.run("pipeline") == ALREADY_RUNNING      # a pipeline run waits for the batch
    release.set()
    await finish(env)


async def test_refusals_empty_small_and_short_copies(env):
    await build(env)

    async def rewrite(name, data, pages=None):
        series = await env.dc.load_series()
        for s in series.values():
            for c in s["chapters"]:
                for f in c["files"]:
                    if Path(f["filePath"]).name == name:
                        (env.root / name).write_bytes(data)
                        if pages is not None:
                            f["pages"] = pages
        await KV(env.sm, "dc").set("series", series)

    await rewrite("newest.cbz", b"")                       # interrupted download: newest by mtime, 0 bytes
    preview = await env.dc.bulk.preview()
    assert [p["chapterId"] for p in preview["chapters"]] == [11]
    assert any(s["chapterId"] == 21 and "empty" in s["reason"] for s in preview["skipped"])
    await rewrite("newest.cbz", b"x" * 4)                  # 4 bytes against 16: truncated
    assert {s["chapterId"]: s["code"] for s in (await env.dc.bulk.preview())["skipped"]}[21] == "much_smaller"
    await rewrite("newest.cbz", b"chapter contents", pages=1)     # same size, fewer pages than the other copy
    assert {s["chapterId"]: s["code"] for s in (await env.dc.bulk.preview())["skipped"]}[21] == "fewer_pages"
    await rewrite("official-new.cbz", b"x" * 4, pages=1)   # a small official copy is still trusted
    plan = {p["chapterId"]: p for p in (await env.dc.bulk.preview())["chapters"]}
    assert plan[11]["keep"]["id"] == 2
    await rewrite("official-new.cbz", b"")
    assert 11 not in [p["chapterId"] for p in (await env.dc.bulk.preview())["chapters"]]


async def test_rescans_wait_for_an_idle_kavita_and_are_spaced(env):
    await build(env)
    await env.settings.set_many({"kavita.scan_delay": 7})
    env.kavita.busy = [True, False, False]
    await env.dc.bulk.start((await env.dc.bulk.preview())["fingerprint"])
    await finish(env)
    assert 15 in env.sleeps and env.sleeps.count(7) == 1       # poll interval while busy, one gap between scans
    assert env.dc.bulk.status()["failed"] == 0 and len(env.kavita.scans) == 2


async def test_reconcile_remarks_read_when_the_page_count_changed(env):
    await build(env)
    env.kavita.series[1]["chapters"][0].update(id=11, pages=3, pagesRead=2)
    await env.dc.reconcile_read_status(1, [{"chapterId": 11, "expectedPages": 3}])
    assert env.kavita.marked == [11]


async def _shrink_newest(env, size):
    (env.root / "newest.cbz").write_bytes(b"x" * size)
    series = await env.dc.load_series()
    for f in series["2"]["chapters"][0]["files"]:
        if f["filePath"].endswith("newest.cbz"):
            f["pages"] = 1
    await KV(env.sm, "dc").set("series", series)


async def test_page_share_follows_the_setting_and_zero_turns_it_off(env):
    await build(env)
    await _shrink_newest(env, 5)                              # 5 of 16 bytes (31%), 1 of 2 pages (50%), default 60%
    skipped = {s["chapterId"]: s for s in (await env.dc.bulk.preview())["skipped"]}
    assert skipped[21]["code"] == "much_smaller" and skipped[21]["threshold"] == 60 and skipped[21]["overridable"]
    assert "31%" in skipped[21]["reason"] and "60%" in skipped[21]["reason"]
    await env.settings.set_many({"src.min_page_pct": 30})
    assert [s["chapterId"] for s in (await env.dc.bulk.preview())["skipped"]] == []        # 31% >= 30%
    await env.settings.set_many({"src.min_page_pct": 0})
    plan = await env.dc.bulk.preview()
    assert plan["skipped"] == [] and {p["chapterId"]: p["keep"]["id"] for p in plan["chapters"]}[21] == 5
    await env.dc.bulk.start(plan["fingerprint"])
    await finish(env)
    assert env.dc.bulk.status()["failed"] == 0 and not (env.root / "unofficial.cbz").exists()


async def test_process_anyway_lifts_only_the_page_share_refusal(env):
    await build(env)
    await _shrink_newest(env, 5)
    plan = await env.dc.bulk.preview()
    refused = next(s for s in plan["skipped"] if s["chapterId"] == 21)
    assert {f["id"] for f in refused["files"]} == {4, 5}
    with pytest.raises(ValueError, match="cannot be processed anyway"):
        await env.dc.bulk.start(plan["fingerprint"], force={(1, 11): 2})      # that one was never refused
    await env.dc.bulk.start(plan["fingerprint"], force={(2, 21): 5})
    await finish(env)
    st = env.dc.bulk.status()
    assert st["failed"] == 0 and st["moved"] == 3
    assert (env.root / "newest.cbz").exists() and not (env.root / "unofficial.cbz").exists()


async def test_process_anyway_never_lifts_an_empty_keep_file(env):
    await build(env)
    await _shrink_newest(env, 0)
    plan = await env.dc.bulk.preview()
    refused = next(s for s in plan["skipped"] if s["chapterId"] == 21)
    assert refused["code"] == "empty_keep" and not refused["overridable"]
    with pytest.raises(ValueError, match="cannot be processed anyway"):
        await env.dc.bulk.start(plan["fingerprint"], force={(2, 21): 5})
    assert not await env.dc.trash_list()
