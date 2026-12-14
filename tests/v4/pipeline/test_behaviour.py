"""New in 4.0: idle fast-path, atomic moves, deferred follow-up, outbox, guard requirements, preview, undo."""
import asyncio
import errno
import os
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from manga_manager.app.models import Outbox, Run, TrashItem
from manga_manager.app.pipeline import moves, services
from manga_manager.app.pipeline.guard import ConnectionGuard
from manga_manager.app.pipeline.jobs import register_pipeline
from manga_manager.app.pipeline.notify import MAX_ATTEMPTS, backoff_seconds
from manga_manager.app.pipeline.scanner import DownloadScanner
from manga_manager.app.runner import JobRunner, TRIGGER

from .conftest import ks, make_cbz, sm_


# ---------------------------------------------------------------- (a) idle fast-path
def scanner(root, **kw):
    return DownloadScanner(root, (".cbz",), kw.pop("settle", 120), kw.pop("wait", True), **kw)


def test_scanner_ready_waiting_and_idle(tmp_path):
    make_cbz(tmp_path / "Src" / "Done" / "1.cbz", "Done", "1")
    make_cbz(tmp_path / "Src" / "Busy" / "1.cbz", "Busy", "1")
    make_cbz(tmp_path / "Src" / "Busy" / "2.cbz", "Busy", "2", old=False)       # still being written
    (tmp_path / "Src" / "Empty").mkdir()
    res = scanner(tmp_path).scan()
    assert [f.name for f in res.ready] == ["Done"] and [f.name for f in res.waiting] == ["Busy"]
    assert res.folders_seen == 3 and not res.idle
    only_busy = tmp_path / "Src" / "Done" / "1.cbz"
    only_busy.unlink()
    assert scanner(tmp_path).scan().idle


def test_scanner_serves_settled_folders_from_the_mtime_cache(tmp_path):
    make_cbz(tmp_path / "Src" / "A" / "1.cbz", "A", "1")
    sc = scanner(tmp_path)
    assert sc.scan().cache_hits == 0
    assert sc.scan().cache_hits == 1                       # unchanged directory mtime and settled
    make_cbz(tmp_path / "Src" / "A" / "2.cbz", "A", "2", old=False)
    res = sc.scan()                                        # a new file changes the directory mtime
    assert res.cache_hits == 0 and [f.name for f in res.waiting] == ["A"]


def test_scanner_remembers_skipped_folders_until_they_change_or_expire(tmp_path):
    make_cbz(tmp_path / "Src" / "A" / "1.cbz", "A", "1")
    now = [time.time()]
    sc = scanner(tmp_path, recheck_seconds=3600, clock=lambda: now[0])
    (folder,) = sc.scan().ready
    sc.mark_skipped(folder)
    assert sc.scan().idle and sc.scan().skipped_remembered == 1
    assert sc.scan(include_skipped=True).ready                  # previews still show it
    now[0] += 3601
    assert not sc.scan().idle                                   # recheck interval passed
    sc.mark_skipped(sc.scan().ready[0])
    sc.reset_skips()
    assert not sc.scan().idle                                   # a manual run looks again


def test_scanner_missing_downloads_folder_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        scanner(tmp_path / "nope").scan()


async def test_idle_run_makes_no_api_call(env):
    make_cbz(env.downloads / "Src" / "Busy" / "2.cbz", "Busy", "2", old=False)        # waiting, nothing ready
    out = await env.run()
    assert out["idle"] and out["moved"] == 0 and out["waiting"] == ["Busy"] and out["api_calls"] == 0
    assert env.kavita.api == [] and env.suwa.api == [], "no Kavita or Suwayomi request before the ready check"


async def test_skipped_folder_does_not_wake_the_apis_on_scheduled_runs(env):
    make_cbz(env.downloads / "Src" / "Unknown" / "1.cbz", "Unknown", "1")
    env.suwa.mangas = [sm_(1, "Other", ["Regular"])]
    TRIGGER.set("schedule")
    try:
        first = await env.run()
        assert len(first["skipped"]) == 1 and env.suwa.api
        env.suwa.api.clear()
        env.kavita.api.clear()
        second = await env.run()
        assert second["idle"] and env.suwa.api == [] and env.kavita.api == []
    finally:
        TRIGGER.set("manual")
    third = await env.run()                       # a manual run ("Check for downloads") looks again
    assert not third.get("idle") and env.suwa.api


# ---------------------------------------------------------------- (b) atomic moves
def test_atomic_move_uses_a_temp_name_without_archive_extension(tmp_path):
    src = make_cbz(tmp_path / "dl" / "A" / "1.cbz", "A", "1")
    seen = []
    real_replace = os.replace

    def spy(a, b):
        seen.append((Path(a).name, Path(a).parent == (tmp_path / "lib" / "A"), Path(b).name))
        real_replace(a, b)
    os.replace = spy
    try:
        res = moves.atomic_move(src, tmp_path / "lib" / "A" / "1.cbz")
    finally:
        os.replace = real_replace
    assert seen[0][1] and seen[0][2] == "1.cbz" and seen[0][0].endswith(moves.TMP_SUFFIX)
    assert not seen[0][0].endswith(".cbz") and res.size and not src.exists()
    assert [p.name for p in (tmp_path / "lib" / "A").iterdir()] == ["1.cbz"]


def _exdev(monkeypatch):
    """Two mounts of one host filesystem: same st_dev, but rename() fails with EXDEV (seen with real Docker volumes)."""
    def rename(a, b):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(os, "rename", rename)


def test_atomic_move_across_filesystems_copies_then_removes_source_last(tmp_path, monkeypatch):
    _exdev(monkeypatch)
    src = make_cbz(tmp_path / "dl" / "A" / "1.cbz", "A", "1")
    mtime = src.stat().st_mtime
    dst = tmp_path / "lib" / "A" / "1.cbz"
    order = []
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (order.append(("replace", src.exists())), real_replace(a, b)))
    moves.atomic_move(src, dst)
    assert order == [("replace", True)], "the source still exists when the new file lands"
    assert not src.exists() and dst.exists() and abs(dst.stat().st_mtime - mtime) < 1


def test_atomic_move_failure_leaves_old_file_and_source_untouched(tmp_path, monkeypatch):
    for same in (True, False):
        if not same:
            _exdev(monkeypatch)
        src = make_cbz(tmp_path / f"dl{same}" / "A" / "1.cbz", "A", "1")
        dst = make_cbz(tmp_path / f"lib{same}" / "A" / "1.cbz", "A", "1")
        old = dst.read_bytes()
        real = os.replace

        def boom(a, b):
            raise OSError("no space left")
        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            moves.atomic_move(src, dst)
        monkeypatch.setattr(os, "replace", real)
        assert src.exists() and dst.read_bytes() == old
        assert [p.name for p in dst.parent.iterdir()] == ["1.cbz"], "no temp file left behind"


async def test_overwritten_same_name_chapter_is_backed_up_first(env):
    series_dir = env.libs["Regular"] / "Series"
    old = make_cbz(series_dir / "Chapter 5.cbz", "Series", "5")
    old_bytes = old.read_bytes()
    make_cbz(env.downloads / "Src" / "Series" / "Chapter 5.cbz", "Series", "5", pages=3)
    env.suwa.mangas = [sm_(1, "Series", ["Regular"], "Src")]
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    await env.run()
    assert old.read_bytes() != old_bytes
    (u,) = await env.updates()
    (m,) = u.moves
    async with env.sm() as s:
        item = await s.get(TrashItem, m["trash_id"])
    assert Path(item.trash_path).read_bytes() == old_bytes and item.reason.startswith("overwritten")


# ---------------------------------------------------------------- (d) deferred follow-up
async def test_run_queues_scans_but_leaves_progress_and_covers_to_the_followup(env):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    (env.thumbs / "1.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 30)
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    env.kavita.chapters_fn = lambda _s: [{"id": 11, "volumeId": 3, "pages": 20, "pagesRead": 20,
                                          "files": [{"filePath": "/m/Old Chapter 5.cbz"}]}]
    called = []
    env.pipe.d.on_followup = lambda: called.append("followup")

    await env.run()

    paths = [p for _, p in env.kavita.api]
    assert ("scan_series", 1, 7) in env.kavita.calls
    assert "/api/Upload/series" not in paths and "/api/Series/volumes" in paths     # snapshot only, no restore/covers
    assert env.pipe.covers_due and called == ["followup"]


async def test_pipeline_job_releases_its_lock_then_followup_runs_as_its_own_job(env):
    make_cbz(env.downloads / "Src" / "Solo" / "1.cbz", "Solo", "1")
    env.suwa.mangas = [sm_(1, "Solo", ["Regular"], "Src")]
    env.kavita.appear_on_scan = [ks(7, "Solo", 1, False, "/m/Solo")]
    runner = JobRunner(env.sm)
    svc = register_pipeline(runner, sessionmaker=env.sm, kavita=env.pipe.d.kavita, suwayomi=env.pipe.d.suwayomi,
                            settings=env.settings, data_dir=env.data, sleep=env.pipe.d.sleep)
    assert {"pipeline", "pipeline-followup", "outbox"} <= set(runner.jobs)

    run_id = await runner.run("pipeline")
    assert not runner.is_running("pipeline")
    await asyncio.gather(*svc._tasks)           # the background triggers
    async with env.sm() as s:
        runs = {r.job: r for r in (await s.execute(select(Run))).scalars()}
    assert runs["pipeline"].moved == 1 and runs["pipeline"].id == run_id
    assert "pipeline-followup" in runs and runs["pipeline-followup"].details["linked"] == 1
    (u,) = await env.updates()
    assert u.kavita_series_id == 7 and u.run_id == run_id


async def test_idle_followup_and_outbox_jobs_leave_no_run_rows(env):
    runner = JobRunner(env.sm)
    register_pipeline(runner, sessionmaker=env.sm, kavita=env.pipe.d.kavita, suwayomi=env.pipe.d.suwayomi,
                      settings=env.settings, data_dir=env.data, sleep=env.pipe.d.sleep)
    await runner.run("pipeline-followup")            # first one does housekeeping (covers, alias sync)
    await runner.run("pipeline-followup")
    await runner.run("outbox")
    async with env.sm() as s:
        jobs = [r.job for r in (await s.execute(select(Run))).scalars()]
    assert jobs == ["pipeline-followup"], jobs
    before = len(env.kavita.api)
    await runner.run("pipeline-followup")
    assert len(env.kavita.api) == before, "an idle follow-up is a database check only"


# ---------------------------------------------------------------- (e) outbox with retry/backoff
async def outbox_rows(env):
    async with env.sm() as s:
        return list((await s.execute(select(Outbox).order_by(Outbox.id))).scalars())


async def test_outbox_retries_with_backoff_then_delivers(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.discord_webhook": "http://d.test/h"})
    (ntfy_id, discord_id) = await env.outbox.enqueue_update(
        title="T", is_new=True, category="Regular", chapters=["1"], suwayomi_id=3, replaced=[], duplicates=[])
    env.ntfy.fail = 2                                       # both channels fail once
    out = await env.outbox.deliver_due()
    assert out == {"sent": 0, "retry": 2, "failed": 0}
    rows = await outbox_rows(env)
    assert [r.attempts for r in rows] == [1, 1] and rows[0].status == "pending" and "503" in rows[0].last_error
    assert rows[0].next_attempt_at > rows[0].created_at and await env.outbox.due_count() == 0
    assert (await env.outbox.deliver_due()) == {"sent": 0, "retry": 0, "failed": 0}, "not due yet: nothing sent"

    env.outbox._clock = lambda: rows[0].next_attempt_at.replace(year=rows[0].next_attempt_at.year + 1)
    out = await env.outbox.deliver_due()
    assert out["sent"] == 2
    assert [r.status for r in await outbox_rows(env)] == ["sent", "sent"]
    urls = [u for u, _ in env.ntfy.received]
    assert urls == ["http://ntfy.test", "http://d.test/h"] or sorted(urls) == sorted(["http://ntfy.test", "http://d.test/h"])
    ntfy_body = next(b for u, b in env.ntfy.received if u == "http://ntfy.test")
    assert ntfy_body["topic"] == "Manga_Updates" and "New Manga Added" in ntfy_body["title"]


async def test_outbox_gives_up_after_max_attempts(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    await env.outbox.enqueue_update(title="T", is_new=False, category="Regular", chapters=["1"], suwayomi_id=None,
                                    replaced=[], duplicates=[])
    env.ntfy.fail = 10 ** 6
    far = [time.time()]
    from datetime import datetime, timezone
    env.outbox._clock = lambda: datetime.fromtimestamp(far[0], timezone.utc)
    for _ in range(MAX_ATTEMPTS):
        far[0] += 86400
        await env.outbox.deliver_due()
    (row,) = await outbox_rows(env)
    assert row.status == "failed" and row.attempts == MAX_ATTEMPTS
    assert backoff_seconds(1) == 60 and backoff_seconds(3) == 240 and backoff_seconds(50) == 3600


async def test_unconfigured_channels_queue_nothing_and_library_topic_overrides(env):
    assert await env.outbox.enqueue_update(title="T", is_new=True, category="R", chapters=["1"], suwayomi_id=1,
                                           replaced=[], duplicates=[]) == []
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    await env.outbox.enqueue_update(title="T", is_new=True, category="R", chapters=["1"], suwayomi_id=1, replaced=[],
                                    duplicates=[], topic="adult_topic")
    await env.outbox.deliver_due()
    assert env.ntfy.received[0][1]["topic"] == "adult_topic"


async def test_ntfy_outage_does_not_stop_moves(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    env.ntfy.fail = 10 ** 6
    make_cbz(env.downloads / "Src" / "Solo" / "1.cbz", "Solo", "1")
    env.suwa.mangas = [sm_(1, "Solo", ["Regular"], "Src")]
    out = await env.run()
    await env.outbox.deliver_due()
    assert out["moved"] == 1 and (env.libs["Regular"] / "Solo" / "1.cbz").exists()
    assert (await outbox_rows(env))[0].status == "pending"


# ---------------------------------------------------------------- (f) per-job guard requirements
async def test_guard_requires_only_what_the_job_uses():
    async def ok():
        return None

    async def down():
        raise ConnectionError("refused")
    g = ConnectionGuard({"suwayomi": ok, "kavita": ok, "paths": ok, "ntfy": down})
    assert await g.offline_for("pipeline") == {}, "ntfy down does not pause the pipeline"
    g2 = ConnectionGuard({"suwayomi": ok, "kavita": down, "paths": ok})
    off = await g2.offline_for("pipeline")
    assert list(off) == ["kavita"] and "refused" in off["kavita"]
    assert await g2.offline_for("outbox") == {}
    assert "kavita" in await g2.offline_for("pipeline-followup")


async def test_guard_caches_results_for_ttl():
    calls = []

    async def check():
        calls.append(1)
    now = [0.0]
    g = ConnectionGuard({"kavita": check}, ttl=20, clock=lambda: now[0])
    await g.status()
    await g.status()
    now[0] = 21
    await g.status()
    assert len(calls) == 2


async def test_scheduled_pipeline_is_gated_by_connections_but_a_manual_run_is_not(env):
    runner = JobRunner(env.sm)
    svc = register_pipeline(runner, sessionmaker=env.sm, kavita=env.pipe.d.kavita, suwayomi=env.pipe.d.suwayomi,
                            settings=env.settings, data_dir=env.data, sleep=env.pipe.d.sleep)
    gate = runner.jobs["pipeline"].gate
    assert await gate() is None                                     # all up (fake servers)
    svc.guard.checks["kavita"] = lambda: (_ for _ in ()).throw(ConnectionError("down"))
    svc.guard.reset()
    reason = await gate()
    assert reason and reason.startswith("offline: kavita")
    await env.settings.set_many({"run.enabled": False})
    assert await gate() == "scheduled runs are disabled"
    await env.settings.set_many({"run.enabled": True})
    assert (await runner.run("pipeline")) not in (None, "already-running")          # manual runs bypass the guard


# ---------------------------------------------------------------- (g) preview
async def test_preview_says_what_would_happen_and_why_without_touching_anything(env):
    series_dir = env.libs["Regular"] / "Known"
    series_dir.mkdir()
    make_cbz(env.downloads / "Src" / "Known" / "c2.cbz", "Known", "2")
    make_cbz(env.downloads / "Src" / "Fresh Series" / "c1.cbz", "Fresh Series", "1")
    make_cbz(env.downloads / "Src" / "Mystery" / "c1.cbz", "Mystery", "1")
    make_cbz(env.downloads / "Src" / "NoLib" / "c1.cbz", "NoLib", "1")
    make_cbz(env.downloads / "Src" / "Downloading" / "c1.cbz", "Downloading", "1")
    make_cbz(env.downloads / "Src" / "Downloading" / "c2.cbz", "Downloading", "2", old=False)
    env.suwa.mangas = [sm_(1, "Known", ["Regular"]), sm_(2, "Fresh Series", ["Adult"]), sm_(3, "NoLib", ["Weird"])]
    env.kavita.series = [ks(9, "Known", 1, True, str(series_dir))]

    out = await services_preview(env)

    by = {i["folder"]: i for i in out["items"]}
    assert by["Known"]["action"] == "move" and by["Known"]["new_series"] is False and by["Known"]["chapters"] == ["2"]
    assert by["Fresh Series"]["action"] == "move" and by["Fresh Series"]["new_series"] is True
    assert by["Fresh Series"]["destination"].endswith("Adult/Fresh Series")
    assert by["Mystery"]["action"] == "skip" and "not found in the Suwayomi library" in by["Mystery"]["reason"]
    assert by["NoLib"]["action"] == "skip" and "don't match any library" in by["NoLib"]["reason"]
    assert by["Downloading"]["action"] == "wait" and "still downloading" in by["Downloading"]["reason"]
    assert out["would_move"] == 2 and out["waiting"] == 1 and out["would_skip"] == 2
    assert sorted(out["scans"]) == ["library 2 (new series)", "series 9 (Known)"]
    assert env.kavita.calls == [] and await env.updates() == [] and await outbox_rows(env) == []
    assert (env.downloads / "Src" / "Known" / "c2.cbz").exists() and not list(series_dir.iterdir())


async def services_preview(env):
    return await env.pipe.preview()


async def test_preview_shows_skipped_folders_the_scheduler_has_stopped_looking_at(env):
    make_cbz(env.downloads / "Src" / "Mystery" / "c1.cbz", "Mystery", "1")
    env.suwa.mangas = []
    TRIGGER.set("schedule")
    try:
        await env.run()
        assert (await env.run())["idle"]
    finally:
        TRIGGER.set("manual")
    out = await env.pipe.preview()
    assert [i["action"] for i in out["items"]] == ["skip"]


# ---------------------------------------------------------------- (h) undo / re-run
async def move_new_series(env):
    make_cbz(env.downloads / "Src" / "Solo" / "Ch 1.cbz", "Solo", "1")
    make_cbz(env.downloads / "Src" / "Solo" / "Ch 2.cbz", "Solo", "2")
    env.suwa.mangas = [sm_(1, "Solo", ["Regular"], "Src")]
    env.kavita.appear_on_scan = [ks(7, "Solo", 1, False, "/m/Solo")]
    await env.run_all()
    return (await env.updates())[0]


async def test_every_move_is_recorded_with_original_and_destination(env):
    u = await move_new_series(env)
    assert u.status == "active"
    assert sorted((m["kind"], Path(m["src"]).name, m["dst"], m["label"]) for m in u.moves) == [
        ("move", "Ch 1.cbz", str(env.libs["Regular"] / "Solo" / "Ch 1.cbz"), "1"),
        ("move", "Ch 2.cbz", str(env.libs["Regular"] / "Solo" / "Ch 2.cbz"), "2")]
    assert all(m["src"].startswith(str(env.downloads / "Src" / "Solo")) and m["size"] > 0 for m in u.moves)


async def test_undo_puts_new_chapters_back_and_removes_the_empty_series_folder(env):
    u = await move_new_series(env)
    env.kavita.calls.clear()
    out = await services.undo_update(env.pipe, u.id)
    assert out["undone"] == 2 and out["errors"] == [] and out["scan"] == "series 7"
    assert sorted(p.name for p in (env.downloads / "Src" / "Solo").iterdir()) == ["Ch 1.cbz", "Ch 2.cbz"]
    assert not (env.libs["Regular"] / "Solo").exists()
    assert ("scan_series", 1, 7) in env.kavita.calls
    assert (await env.updates())[0].status == "undone"
    with pytest.raises(services.ServiceError, match="already undone"):
        await services.undo_update(env.pipe, u.id)


async def test_undone_downloads_are_picked_up_again_by_the_next_run(env):
    u = await move_new_series(env)
    await services.undo_update(env.pipe, u.id, scan=False)
    out = await env.run()                         # mtimes survive the move, so the files count as settled
    assert out["moved"] == 1 and (env.libs["Regular"] / "Solo" / "Ch 1.cbz").exists()


async def test_rerun_one_chapter_undoes_only_that_chapter_and_triggers_a_run(env):
    u = await move_new_series(env)
    triggered = []
    out = await services.rerun_update(env.pipe, u.id, chapters=["2"], trigger=lambda: triggered.append(1))
    assert out["undone"] == 1 and out["rerun"] and triggered == [1]
    assert (env.downloads / "Src" / "Solo" / "Ch 2.cbz").exists()
    assert (env.libs["Regular"] / "Solo" / "Ch 1.cbz").exists() and not (env.libs["Regular"] / "Solo" / "Ch 2.cbz").exists()
    row = (await env.updates())[0]
    assert row.status == "active" and row.chapters == ["1"] and len(row.moves) == 1
    await env.run()
    assert (env.libs["Regular"] / "Solo" / "Ch 2.cbz").exists()


async def test_undo_restores_the_file_a_redownload_overwrote(env):
    series_dir = env.libs["Regular"] / "Series"
    old = make_cbz(series_dir / "Chapter 5.cbz", "Series", "5")
    old_bytes = old.read_bytes()
    make_cbz(env.downloads / "Src" / "Series" / "Chapter 5.cbz", "Series", "5", pages=3)
    env.suwa.mangas = [sm_(1, "Series", ["Regular"], "Src")]
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    await env.run()
    u = (await env.updates())[0]
    out = await services.undo_update(env.pipe, u.id)
    assert out["restored"] == 1 and (series_dir / "Chapter 5.cbz").read_bytes() == old_bytes
    assert (env.downloads / "Src" / "Series" / "Chapter 5.cbz").exists()
    assert series_dir.exists(), "an existing series folder stays"


async def test_undo_retry_restores_the_backup_after_a_failed_first_attempt(env, monkeypatch):
    """Real Docker volumes: restoring from the trash failed (EXDEV) after the new file was already moved back;
    the repeated undo must still bring the old file back instead of calling it 'already undone'."""
    series_dir = env.libs["Regular"] / "Series"
    old = make_cbz(series_dir / "Chapter 5.cbz", "Series", "5")
    old_bytes = old.read_bytes()
    make_cbz(env.downloads / "Src" / "Series" / "Chapter 5.cbz", "Series", "5", pages=3)
    env.suwa.mangas = [sm_(1, "Series", ["Regular"], "Src")]
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    await env.run()
    u = (await env.updates())[0]
    real = services._restore
    monkeypatch.setattr(services, "_restore", lambda a, b: (_ for _ in ()).throw(OSError("boom")))
    first = await services.undo_update(env.pipe, u.id)
    assert first["restored"] == 0 and first["errors"] and not (series_dir / "Chapter 5.cbz").exists()
    monkeypatch.setattr(services, "_restore", real)
    second = await services.undo_update(env.pipe, u.id)
    assert second["restored"] == 1 and (series_dir / "Chapter 5.cbz").read_bytes() == old_bytes


async def test_undo_brings_back_a_chapter_a_preferred_source_replaced(env):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    await env.run()
    assert sorted(p.name for p in series_dir.iterdir()) == ["Chapter 5.cbz"]
    out = await services.undo_update(env.pipe, (await env.updates())[0].id)
    assert out["errors"] == [] and out["restored"] == 1
    assert sorted(p.name for p in series_dir.iterdir()) == ["Old Chapter 5.cbz"]
    assert (env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz").exists()
    assert await env.pipe.store.source_ranks(str(series_dir)) == {}


async def test_undo_refuses_a_file_that_changed_since_the_move_unless_forced(env):
    u = await move_new_series(env)
    changed = env.libs["Regular"] / "Solo" / "Ch 1.cbz"
    changed.write_bytes(changed.read_bytes() + b"edited by hand")
    out = await services.undo_update(env.pipe, u.id)
    assert out["undone"] == 1 and "changed since it was moved" in out["errors"][0]
    assert changed.exists() and (await env.updates())[0].status == "active"
    out = await services.undo_update(env.pipe, u.id, force=True)
    assert out["errors"] == [] and (await env.updates())[0].status == "undone"
    assert sorted(p.name for p in (env.downloads / "Src" / "Solo").iterdir()) == ["Ch 1.cbz", "Ch 2.cbz"]


async def test_undo_unknown_update_and_update_without_moves(env):
    with pytest.raises(services.ServiceError, match="does not exist"):
        await services.undo_update(env.pipe, 999)
    uid = await env.pipe.store.add_update(title="Old", is_new=False, chapters=["1"])
    with pytest.raises(services.ServiceError, match="no recorded moves"):
        await services.undo_update(env.pipe, uid)
