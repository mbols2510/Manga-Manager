"""Manga Manager's own Suwayomi scan: the client calls and the engine (5.3.0)."""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient, SuwayomiError
from manga_manager.app.database import make_engine, make_sessionmaker
from manga_manager.app.models import Alias, Library
from manga_manager.app.pipeline.engine import Deps
from manga_manager.app.runner import TRIGGER
from manga_manager.app.pipeline.suwa_scan import ScanEngine, due
from manga_manager.app.settings_store import SettingsStore
from manga_manager.app.ui.render import local_time


# ------------------------------------------------------------------ fakes
def manga(mid, title="", source_id="10", chapters=(1,), **kw):
    return {"id": mid, "title": title or f"Story {mid}", "source_id": source_id, "source": f"Source {source_id}",
            "status": "ONGOING", "categories": [{"id": 1, "name": "Regular", "include": "UNSET"}], "unread": 0,
            "started": True, "chapter_count": len(chapters), "chapter_ids": set(chapters), "downloaded_ids": set(),
            "update_strategy": "ALWAYS_UPDATE", **kw}


def ch(cid, number):
    return {"id": cid, "number": float(number), "name": f"Chapter {number}"}


class FakeSuwayomi:
    configured = True

    def __init__(self):
        self.mangas: list[dict] = []
        self.found: dict[int, list[dict]] = {}     # manga id -> chapters a fetch returns
        self.fail: set[int] = set()                # manga ids whose fetch fails
        self.down = False
        self.enqueue_fails = False
        self.fetched: list[int] = []
        self.queued: list[int] = []
        self.dequeued: list[int] = []
        self.queue_items: list[dict] = []
        self.flags = [{"id": 0, "name": "Default", "in_update": "UNSET", "in_download": "UNSET"},
                      {"id": 1, "name": "Regular", "in_update": "UNSET", "in_download": "UNSET"},
                      {"id": 2, "name": "Other", "in_update": "UNSET", "in_download": "UNSET"}]
        self.settings = {"globalUpdateInterval": 12.0, "autoDownloadNewChapters": True, "excludeNotStarted": False,
                         "excludeCompleted": False, "excludeUnreadChapters": False, "maxSourcesInParallel": 6}
        self.on_fetch = None
        self.active: dict[str, int] = {}
        self.peak_sources = 0
        self.peak_in_source = 0

    async def ping(self):
        if self.down:
            raise SuwayomiError("Suwayomi is unreachable")

    async def scan_library(self):
        return [dict(m) for m in self.mangas]

    async def library(self):
        return [{"id": m["id"], "source_id": m["source_id"]} for m in self.mangas]

    async def server_settings(self):
        return dict(self.settings)

    async def set_server_settings(self, **v):
        self.settings.update(v)

    async def category_flags(self):
        return self.flags

    async def fetch_chapters(self, mid):
        sid = next(m["source_id"] for m in self.mangas if m["id"] == mid)
        self.active[sid] = self.active.get(sid, 0) + 1
        self.peak_sources = max(self.peak_sources, len([1 for n in self.active.values() if n]))
        self.peak_in_source = max(self.peak_in_source, self.active[sid])
        try:
            await asyncio.sleep(0.02)
            self.fetched.append(mid)
            if self.on_fetch:
                await self.on_fetch(mid)
            if mid in self.fail or self.down:
                raise SuwayomiError(f"source error for {mid}")
            return self.found.get(mid, [ch(c, i + 1) for i, c in enumerate(sorted(
                next(m["chapter_ids"] for m in self.mangas if m["id"] == mid)))])
        finally:
            self.active[sid] -= 1

    async def enqueue_downloads(self, ids):
        if self.enqueue_fails:
            raise SuwayomiError("enqueue failed")
        self.queued += ids

    async def queue(self):
        return {"state": "STARTED", "items": list(self.queue_items)}

    async def dequeue(self, ids):
        self.dequeued += ids


class FakeKavita:
    def __init__(self):
        self.series: list[dict] = []

    async def ping(self):
        pass

    async def all_series(self):
        return self.series


class FakeOutbox:
    def __init__(self):
        self.raw: list[tuple[str, str, dict]] = []

    async def enqueue_raw(self, *, channel, target, message):
        self.raw.append((channel, target, message))


@pytest_asyncio.fixture
async def sm(database_url, schema):
    engine = make_engine(database_url, schema)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest_asyncio.fixture
async def env(sm, tmp_path):
    lib = tmp_path / "Regular"
    lib.mkdir()
    async with sm() as s, s.begin():
        s.add(Library(name="Regular", category_rule="Regular*", kavita_library_id=1, path=str(lib)))
    suwa, kavita, outbox = FakeSuwayomi(), FakeKavita(), FakeOutbox()
    engine = ScanEngine(Deps(sm, kavita, suwa, SettingsStore(sm), outbox, tmp_path))
    engine.lib, engine.suwa, engine.kavita, engine.outbox = lib, suwa, kavita, outbox
    yield engine


def one_new(env, mid=1, new_id=100, number=2, **kw):
    env.suwa.mangas.append(manga(mid, chapters=(mid * 1000,), **kw))
    env.suwa.found[mid] = [ch(mid * 1000, 1), ch(new_id, number)]


# ------------------------------------------------------------------ finding and queueing
async def test_new_chapters_are_queued_in_reading_order(env):
    env.suwa.mangas = [manga(1, chapters=(5,))]
    env.suwa.found[1] = [ch(7, 3), ch(5, 1), ch(6, 2)]
    out = await env.run()
    assert env.suwa.queued == [6, 7]
    assert (out["scanned"], out["new"], out["queued"], out["failed"]) == (1, 2, 2, 0)
    assert env.progress is None
    assert (await env.state())["last"]["queued"] == 2


async def test_sources_run_in_parallel_and_manga_of_a_source_one_after_another(env):
    env.suwa.settings["maxSourcesInParallel"] = 2
    env.suwa.mangas = [manga(i, source_id=str(i % 3)) for i in range(9)]
    await env.run()
    assert len(env.suwa.fetched) == 9 and env.suwa.peak_sources == 2 and env.suwa.peak_in_source == 1


@pytest.mark.parametrize("flags,cats,scanned", [
    ({1: "EXCLUDE"}, [1], False),
    ({2: "EXCLUDE"}, [1, 2], False),
    ({2: "INCLUDE"}, [1], False),
    ({2: "INCLUDE"}, [1, 2], True),
    ({0: "EXCLUDE"}, [], False),
])
async def test_category_update_rules(env, flags, cats, scanned):
    for f in env.suwa.flags:
        f["in_update"] = flags.get(f["id"], "UNSET")
    env.suwa.mangas = [manga(1, categories=[{"id": c, "name": "Regular", "include": "UNSET"} for c in cats])]
    await env.run()
    assert bool(env.suwa.fetched) is scanned


@pytest.mark.parametrize("setting,fields", [
    ("excludeNotStarted", {"started": False}),
    ("excludeCompleted", {"status": "COMPLETED"}),
    ("excludeUnreadChapters", {"unread": 1}),
    (None, {"update_strategy": "ONLY_FETCH_ONCE"}),
])
async def test_skip_rules_and_a_single_manga_ignores_them(env, setting, fields):
    env.suwa.mangas = [manga(1, **fields)]
    if setting:
        env.suwa.settings[setting] = True
    await env.run()
    assert env.suwa.fetched == []
    await env.run(manga_id=1)
    assert env.suwa.fetched == [1]


@pytest.mark.parametrize("setting,fields", [("excludeNotStarted", {"started": False}),
                                            (None, {"update_strategy": "ONLY_FETCH_ONCE"})])
async def test_a_manga_without_chapters_is_scanned(env, setting, fields):
    env.suwa.mangas = [manga(1, chapters=(), **fields)]
    if setting:
        env.suwa.settings[setting] = True
    await env.run()
    assert env.suwa.fetched == [1]


async def test_one_source_only(env):
    env.suwa.mangas = [manga(1, source_id="10"), manga(2, source_id="20")]
    await env.run(source_id="20")
    assert env.suwa.fetched == [2]


async def test_disabled_source_is_never_scanned(env):
    env.suwa.mangas = [manga(1)]
    await env.set_source("10", False)
    await env.run()
    await env.run(source_id="10")
    await env.run(manga_id=1)
    assert env.suwa.fetched == []


def held(env, folder, *numbers):
    (env.lib / folder).mkdir()
    for n in numbers:
        (env.lib / folder / f"Ch {n}.cbz").write_bytes(b"x")


async def test_number_kavita_already_has_is_not_queued(env):
    one_new(env, number=2)
    env.suwa.found[1].append(ch(101, 3))
    held(env, "Story 1", 1, 2)          # not in Kavita's list yet: the folder under the title counts
    out = await env.run()
    assert env.suwa.queued == [101] and out["new"] == 2 and out["queued"] == 1


async def test_alias_wins_over_the_title(env, sm):
    one_new(env)
    held(env, "Story 1")
    held(env, "Real Name", "2")
    env.kavita.series = [{"id": 1, "name": "Story 1", "libraryId": 1, "folderPath": str(env.lib / "Story 1")},
                         {"id": 2, "name": "Real Name", "libraryId": 1, "folderPath": str(env.lib / "Real Name")}]
    async with sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Story 1", kavita_name="Real Name"))
    await env.run()
    assert env.suwa.queued == []


async def test_title_is_made_safe_like_suwayomi_does_for_the_folder(env):
    one_new(env, title="Story: One?")
    held(env, "Story_ One_", "2")
    await env.run()
    assert env.suwa.queued == []


async def test_inexact_float_numbers_still_match(env):
    one_new(env, number=2.0999999046325684)
    held(env, "Story 1", "2.1")
    await env.run()
    assert env.suwa.queued == []


async def test_a_higher_ranked_source_is_queued_even_when_the_number_exists(env):
    one_new(env, title="Story 1 (Official)")
    held(env, "Story 1 (Official)", "2")
    await env.run()
    assert env.suwa.queued == [100]


async def test_download_excluded_category_queues_nothing(env):
    env.suwa.flags[1]["in_download"] = "EXCLUDE"
    one_new(env)
    out = await env.run()
    assert env.suwa.queued == [] and out["new"] == 1


@pytest.mark.parametrize("flags,cats,queued", [
    ({2: "INCLUDE"}, [1], False),
    ({2: "INCLUDE"}, [1, 2], True),
    ({1: "INCLUDE"}, [], False),
    ({0: "INCLUDE"}, [], True),
    ({1: "INCLUDE", 2: "EXCLUDE"}, [1, 2], False),
])
async def test_download_include_rules(env, flags, cats, queued):
    for f in env.suwa.flags:
        f["in_download"] = flags.get(f["id"], "UNSET")
    one_new(env, categories=[{"id": c, "name": "Regular", "include": "UNSET"} for c in cats])
    await env.run()
    assert env.suwa.queued == ([100] if queued else [])


async def test_downloaded_chapters_are_not_queued(env):
    # Suwayomi's enqueue waits for every id to show up in the queue; a downloaded one never does
    one_new(env)
    env.suwa.found[1] = [ch(1000, 1), {**ch(100, 2), "downloaded": True}, ch(101, 3)]
    await env.run()
    assert env.suwa.queued == [101]


async def test_kept_chapters_that_got_downloaded_are_not_retried(env):
    env.suwa.mangas = [manga(1, chapters=(11, 12), downloaded_ids={11})]
    await env.keep([11, 12], "10")
    await env.run()
    assert env.suwa.queued == [12] and (await env.state())["unqueued"] == {}


async def test_source_switch_keeps_the_chapters_before_dequeueing(env):
    env.suwa.mangas = [manga(1, chapters=(11,))]
    env.suwa.queue_items = [{"chapter_id": 11, "manga_id": 1, "state": "QUEUED"}]

    async def lost_answer(ids):
        raise SuwayomiError("timed out")
    env.suwa.dequeue = lost_answer
    with pytest.raises(SuwayomiError):
        await env.set_source("10", False)
    assert (await env.state())["unqueued"] == {"11": "10"}


async def test_a_failed_scheduled_run_waits_15_minutes(env):
    await env.d.settings.set_many({"suwayomi.scan_enabled": True})
    env.suwa.mangas = [manga(1)]

    async def broken():
        raise SuwayomiError("GraphQL error")
    env.suwa.server_settings, real = broken, env.suwa.server_settings
    with pytest.raises(SuwayomiError):
        await env.job()                      # by hand: the schedule is not held back
    assert await env.gate() is None
    token = TRIGGER.set("schedule")
    try:
        with pytest.raises(SuwayomiError):
            await env.job()
    finally:
        TRIGGER.reset(token)
    assert "failed" in await env.gate()
    env._failed_at -= 14 * 60
    assert "failed" in await env.gate()
    env._failed_at -= 61
    assert await env.gate() is None
    env.suwa.server_settings = real


async def test_source_switched_off_mid_scan_is_not_queued(env):
    one_new(env)

    async def off(mid):
        await env.set_source("10", False)
    env.suwa.on_fetch = off
    await env.run()
    assert env.suwa.queued == []


async def test_failed_enqueue_is_retried_next_run(env):
    one_new(env)
    env.suwa.enqueue_fails = True
    await env.run()
    env.suwa.enqueue_fails = False
    env.suwa.mangas[0]["chapter_ids"] = {1000, 100}
    await env.run()
    assert env.suwa.queued == [100]
    await env.run()
    assert env.suwa.queued == [100]


# ------------------------------------------------------------------ strikes
async def test_three_failed_scans_pause_the_source_and_notify(env):
    await env.d.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.ntfy_topic": "topic"})
    env.suwa.mangas, env.suwa.fail = [manga(1), manga(2)], {1, 2}
    for n in (1, 2):
        await env.run()
        state = await env.state()
        assert state["strikes"] == {"10": n} and not state["disabled"] and "source error" in state["errors"]["10"]
    assert env.outbox.raw == []
    await env.run()
    assert (await env.state())["disabled"] == {"10": "auto"}
    assert [(c, t) for c, t, _ in env.outbox.raw] == [("ntfy", "topic"), ("discord", "discord")]
    assert "Source 10" in env.outbox.raw[0][2]["message"]
    env.suwa.fetched = []
    await env.run()
    assert env.suwa.fetched == [] and len(env.outbox.raw) == 2
    await env.set_source("10", True)
    state = await env.state()
    assert not state["disabled"] and not state["strikes"] and not state["errors"]


async def test_one_success_resets_the_strikes(env):
    env.suwa.mangas, env.suwa.fail = [manga(1), manga(2)], {1, 2}
    await env.run()
    env.suwa.fail = {1}
    await env.run()
    state = await env.state()
    assert state["strikes"] == {} and "10" in state["errors"]
    env.suwa.fail = set()
    await env.run()
    assert (await env.state())["errors"] == {}


async def test_a_single_manga_scan_gives_no_strike(env):
    env.suwa.mangas, env.suwa.fail = [manga(1)], {1}
    await env.run(manga_id=1)
    assert (await env.state())["strikes"] == {}


async def test_ping_failure_aborts_without_strikes(env):
    env.suwa.mangas, env.suwa.down = [manga(1)], True
    with pytest.raises(SuwayomiError):
        await env.run()
    assert env.suwa.fetched == [] and (await env.state())["strikes"] == {} and env.progress is None


async def test_suwayomi_going_away_mid_scan_aborts_without_strikes(env):
    env.suwa.mangas = [manga(1), manga(2), manga(3, source_id="20")]

    async def die(mid):
        env.suwa.down = True
    env.suwa.on_fetch = die
    with pytest.raises(SuwayomiError):
        await env.run()
    state = await env.state()
    assert state["strikes"] == {} and state["errors"] == {} and 2 not in env.suwa.fetched
    assert "unreachable" in state["last"]["error"]


async def test_stop_ends_the_run_and_gives_no_strike(env):
    env.suwa.mangas, env.suwa.fail = [manga(1), manga(2)], {1}

    async def stop(mid):
        assert env.progress == {"done": 0, "total": 2, "current": "Story 1"}
        env.stop()
    env.suwa.on_fetch = stop
    out = await env.run()
    assert env.suwa.fetched == [1] and out["stopped"] and (await env.state())["strikes"] == {}


# ------------------------------------------------------------------ switching
async def test_switching_off_a_source_dequeues_its_chapters(env):
    env.suwa.mangas = [manga(1, source_id="10"), manga(2, source_id="20")]
    env.suwa.queue_items = [{"chapter_id": 11, "manga_id": 1, "state": "QUEUED"},
                            {"chapter_id": 22, "manga_id": 2, "state": "QUEUED"}]
    await env.set_source("10", False)
    assert env.suwa.dequeued == [11] and (await env.state())["disabled"] == {"10": "you"}


async def test_enable_twice_keeps_the_first_stored_values(env):
    await env.enable(True)
    await env.enable(True)
    assert env.suwa.settings["globalUpdateInterval"] == 0 and env.suwa.settings["autoDownloadNewChapters"] is False
    assert await env.d.settings.get("suwayomi.scan_enabled") is True
    await env.enable(False)
    assert env.suwa.settings["globalUpdateInterval"] == 12.0 and env.suwa.settings["autoDownloadNewChapters"] is True
    assert await env.d.settings.get("suwayomi.scan_enabled") is False


async def test_disable_without_stored_values_leaves_suwayomi_alone(env):
    await env.enable(False)
    assert env.suwa.settings["globalUpdateInterval"] == 12.0


async def test_gate(env):
    store = env.d.settings
    assert await store.get("suwayomi.scan_enabled") is False and await store.get("suwayomi.scan_interval_hours") == 6
    assert "off" in await env.gate()
    await store.set_many({"suwayomi.scan_enabled": True})
    assert await env.gate() is None
    env.suwa.configured = False
    assert "not configured" in await env.gate()


async def test_only_a_completed_full_scan_uses_up_the_interval(env):
    store = env.d.settings
    await store.set_many({"suwayomi.scan_enabled": True})
    env.suwa.mangas = [manga(1)]
    await env.run(manga_id=1)
    await env.run(source_id="10")
    assert await env.gate() is None
    env.suwa.down = True
    with pytest.raises(SuwayomiError):
        await env.run()
    assert "offline" in await env.gate()          # no run row every minute while Suwayomi is away
    env.suwa.down = False
    assert await env.gate() is None
    await env.run()
    assert "not due" in await env.gate()
    six_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()      # always an earlier slot
    await env.kv.update("state", lambda state: {**state, "last_full": six_hours_ago})
    assert await env.gate() is None
    one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.kv.update("state", lambda state: {**state, "last_full": one_hour_ago})
    await store.set_many({"suwayomi.scan_interval_hours": 0})          # clamped to 1
    assert await env.gate() is None


@pytest.fixture
def brussels(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Brussels")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("last, now, expected", [
    ("2026-12-27T17:59:00+01:00", "2026-12-27T18:00:00+01:00", True),
    ("2026-12-27T18:01:00+01:00", "2026-12-27T23:59:00+01:00", False),     # a late finish does not move the next one
    ("2026-12-27T18:01:00+01:00", "2026-12-28T00:00:00+01:00", True),
    ("2027-03-28T00:01:00+01:00", "2027-03-28T06:00:00+02:00", True),      # summer time: still 06:00 on the clock
    ("2027-10-31T00:01:00+02:00", "2027-10-31T05:59:00+01:00", False),
])
def test_scans_are_due_on_clock_times(brussels, last, now, expected):
    utc = lambda text: datetime.fromisoformat(text).astimezone(timezone.utc)
    assert due(utc(last), utc(now), 6) is expected


def test_pages_show_stored_times_on_the_local_clock(brussels):
    assert local_time("2026-12-27T17:02:05+00:00") == "2026-12-27 18:02"
    assert local_time(datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc)) == "2027-06-01 14:00"


@pytest.mark.parametrize("suwayomi_gone", [False, True])
async def test_chapters_stored_by_a_failed_fetch_are_queued_later(env, suwayomi_gone):
    env.suwa.mangas = [manga(1, chapters=(1000,))]
    env.suwa.found[1] = [ch(1000, 1), ch(100, 2)]

    async def stored_then_failed(mid):
        env.suwa.mangas[0]["chapter_ids"] = {1000, 100}
        env.suwa.fail, env.suwa.down = {1}, suwayomi_gone
    env.suwa.on_fetch = stored_then_failed
    if suwayomi_gone:
        with pytest.raises(SuwayomiError):
            await env.run()
    else:
        await env.run()
    env.suwa.on_fetch, env.suwa.fail, env.suwa.down = None, set(), False
    await env.run()
    assert env.suwa.queued == [100] and (await env.state())["baseline"] == {}
    await env.run()
    assert env.suwa.queued == [100]


async def test_an_error_after_the_fetch_does_not_orphan_the_other_sources(env, monkeypatch):
    env.suwa.mangas = [manga(1, source_id="10", chapters=(1000,)), manga(2, source_id="20"),
                       manga(3, source_id="20"), manga(4, source_id="10")]
    env.suwa.found[1] = [ch(100, 2)]
    real = env._queue

    async def broken(sid, m, *args):
        if m["id"] == 1:
            raise RuntimeError("database hiccup")
        return await real(sid, m, *args)
    monkeypatch.setattr(env, "_queue", broken)
    out = await env.run()
    assert sorted(env.suwa.fetched) == [1, 2, 3, 4] and out["failed"] == 1
    state = await env.state()
    assert state["unqueued"] == {"100": "10"} and state["strikes"] == {}


async def test_dequeued_chapters_come_back_when_the_source_is_switched_on(env):
    env.suwa.mangas = [manga(1, chapters=(11, 12))]
    env.suwa.queue_items = [{"chapter_id": 11, "manga_id": 1, "state": "QUEUED"},
                            {"chapter_id": 12, "manga_id": 1, "state": "FINISHED"}]
    await env.set_source("10", False)
    await env.run()
    assert env.suwa.queued == [] and (await env.state())["unqueued"] == {"11": "10"}
    await env.set_source("10", True)
    await env.run()
    assert env.suwa.queued == [11] and (await env.state())["unqueued"] == {}


async def test_a_retry_that_fails_keeps_the_ids_until_the_chapter_is_gone(env):
    one_new(env)
    env.suwa.enqueue_fails = True
    await env.run()
    env.suwa.mangas[0]["chapter_ids"] = {1000, 100}
    await env.run()
    assert (await env.state())["unqueued"] == {"100": "10"}
    env.suwa.mangas[0]["chapter_ids"] = {1000}
    env.suwa.found[1] = [ch(1000, 1)]
    await env.run()
    assert (await env.state())["unqueued"] == {} and env.suwa.queued == []


async def test_enable_calls_do_not_interleave(env):
    real = env.suwa.server_settings

    async def slow():
        await asyncio.sleep(0.1)
        return await real()
    env.suwa.server_settings = slow
    on = asyncio.create_task(env.enable(True))
    await asyncio.sleep(0.02)
    await asyncio.gather(on, env.enable(False))
    assert env.suwa.settings["globalUpdateInterval"] == 12.0 and env.suwa.settings["autoDownloadNewChapters"] is True


async def test_request_during_a_run_is_refused(env):
    env.suwa.mangas = [manga(1), manga(2)]
    answers = []

    async def ask(mid):
        answers.append(env.request(manga_id=2))
    env.suwa.on_fetch = ask
    await env.job()
    env.suwa.on_fetch, env.suwa.fetched = None, []
    await env.job()
    assert answers == [False, False] and env.suwa.fetched == [1, 2]
    env.busy = lambda: True          # the runner holds the job but the scan has not started yet
    assert env.request(manga_id=2) is False


async def test_job_takes_the_requested_scope_once(env):
    env.suwa.mangas = [manga(1, source_id="10"), manga(2, source_id="20")]
    env.request(manga_id=2)
    await env.job()
    assert env.suwa.fetched == [2]
    await env.job()
    assert sorted(env.suwa.fetched) == [1, 2, 2]


async def test_app_registers_the_job(app):
    job = app.state.runner.jobs["suwayomi-scan"]
    assert job.interval == 60 and job.gate and app.state.suwa_scan.d.suwayomi is app.state.suwayomi
    async with app.state.runner.lock_for("suwayomi-scan"):
        assert app.state.suwa_scan.request(manga_id=1) is False


# ------------------------------------------------------------------ client
def client(handler):
    return AsyncSuwayomiClient("http://suwayomi.test", transport=httpx.MockTransport(handler))


async def test_scan_library_is_paged_and_shaped():
    nodes = [{"id": 1, "title": "A", "sourceId": "9223372036854775001", "status": "ONGOING",
              "updateStrategy": "ALWAYS_UPDATE", "unreadCount": 2, "lastReadChapter": {"id": 5},
              "source": {"displayName": "S (EN)"},
              "chapters": {"nodes": [{"id": 5, "isDownloaded": True}, {"id": 6, "isDownloaded": False}]},
              "categories": {"nodes": [{"id": 3, "name": "C", "includeInUpdate": "INCLUDE"}]}},
             {"id": 2, "title": "B", "sourceId": "4", "status": "COMPLETED", "updateStrategy": "ONLY_FETCH_ONCE",
              "unreadCount": 0, "lastReadChapter": None, "source": None, "chapters": {"nodes": []},
              "categories": {"nodes": []}}]
    offsets = []

    def handler(request):
        offset = json.loads(request.content)["variables"]["offset"]
        offsets.append(offset)
        return httpx.Response(200, json={"data": {"mangas": {"totalCount": 2, "nodes": nodes[offset:offset + 1]}}})

    a, b = await client(handler).scan_library()
    assert offsets == [0, 1]
    assert a == {"id": 1, "title": "A", "source_id": "9223372036854775001", "source": "S (EN)", "status": "ONGOING",
                 "categories": [{"id": 3, "name": "C", "include": "INCLUDE"}], "unread": 2, "started": True,
                 "chapter_count": 2, "chapter_ids": {5, 6}, "downloaded_ids": {5}, "update_strategy": "ALWAYS_UPDATE"}
    assert (b["source"], b["started"], b["chapter_ids"]) == ("", False, set())


async def test_fetch_chapters_shape_and_timeout():
    def handler(request):
        body = json.loads(request.content)
        assert "fetchMangaAndChapters" in body["query"] and body["variables"] == {"id": 7}
        assert request.extensions["timeout"]["read"] == 120
        return httpx.Response(200, json={"data": {"fetchMangaAndChapters": {"chapters": [
            {"id": 3, "name": "Ch. 2", "chapterNumber": 2.0, "isDownloaded": False}]}}})

    assert await client(handler).fetch_chapters(7) == [{"id": 3, "number": 2.0, "name": "Ch. 2", "downloaded": False}]


async def test_enqueue_gets_the_slow_timeout():
    def handler(request):
        assert request.extensions["timeout"]["read"] == 120
        return httpx.Response(200, json={"data": {}})

    await client(handler).enqueue_downloads([1])


async def test_queue_shape():
    def handler(request):
        return httpx.Response(200, json={"data": {"downloadStatus": {"state": "STOPPED", "queue": [
            {"state": "ERROR", "progress": 0.5, "tries": 2, "chapter": {"id": 3, "name": "Ch. 2"},
             "manga": {"id": 7, "title": "A"}}]}}})

    assert await client(handler).queue() == {"state": "STOPPED", "items": [
        {"chapter_id": 3, "manga_id": 7, "title": "A", "chapter": "Ch. 2", "state": "ERROR", "progress": 0.5,
         "tries": 2}]}


async def test_source_icon_only_from_the_icon_path():
    urls = {"1": "/api/v1/extension/icon/a.apk", "2": "http://elsewhere.test/x", "3": "/api/v1/settings",
            "4": "/api/v1/extension/icon/../../settings"}
    asked = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"sources": {"nodes": [
                {"id": k, "name": "S", "lang": "en", "iconUrl": v, "extension": {"pkgName": "p"}}
                for k, v in urls.items()]}}})
        asked.append(request.url.path)
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    c = client(handler)
    assert await c.source_icon("1") == (b"png", "image/png")
    for sid in ("2", "3", "4", "99"):
        assert await c.source_icon(sid) is None
    assert asked == ["/api/v1/extension/icon/a.apk"]
    assert (await c.sources())[0] == {"id": "1", "name": "S", "lang": "en",
                                      "icon_url": "/api/v1/extension/icon/a.apk", "pkg": "p"}
