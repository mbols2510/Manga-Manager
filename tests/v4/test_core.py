import asyncio

import pytest
from sqlalchemy import select

from manga_manager.app.models import Run
from manga_manager.app.runner import ALREADY_RUNNING, JobRunner, UnknownJob
from manga_manager.app.security import hash_password, verify_password
from manga_manager.app.settings_store import SettingsError, SettingsStore
from manga_manager.app.validation import check_library_path


def test_password_hash_roundtrip_and_werkzeug_format():
    h = hash_password("s3cret")
    assert h.startswith("scrypt:32768:8:1$")
    assert verify_password("s3cret", h) and not verify_password("nope", h)
    assert not verify_password("x", "garbage") and not verify_password("x", "pbkdf2:sha256$a$b")
    from_werkzeug = ("scrypt:32768:8:1$abcdefgh$" + __import__("hashlib").scrypt(
        b"pw", salt=b"abcdefgh", n=32768, r=8, p=1, maxmem=132 * 32768 * 8).hex())
    assert verify_password("pw", from_werkzeug)


def test_check_library_path(tmp_path):
    assert check_library_path(str(tmp_path)) == []
    assert "absolute" in check_library_path("relative/dir")[0]
    assert "does not exist" in check_library_path(str(tmp_path / "nope"))[0]
    f = tmp_path / "f.txt"
    f.write_text("x")
    assert "not a directory" in check_library_path(str(f))[0]
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        import os
        if os.geteuid() != 0:
            assert "not writable" in check_library_path(str(ro))[0]
    finally:
        ro.chmod(0o755)


async def test_settings_store_defaults_and_updates(app):
    store = SettingsStore(app.state.sessionmaker)
    assert (await store.get("run.interval_minutes")) == 15
    out = await store.set_many({"run.interval_minutes": 30, "cache.series_ttl_seconds": 5})
    assert out["run.interval_minutes"] == 30 and out["cache.series_ttl_seconds"] == 5.0
    await store.set_many({"run.interval_minutes": 45})  # upsert
    assert (await store.all())["run.interval_minutes"] == 45
    for bad in ({"nope": 1}, {"run.interval_minutes": "x"}, {"run.interval_minutes": True}):
        with pytest.raises(SettingsError):
            await store.set_many(bad)


async def test_runner_records_runs_and_single_flight(app):
    runner = JobRunner(app.state.sessionmaker)
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return {"message": "done", "moved": 3}

    async def boom():
        raise RuntimeError("bad")

    runner.register("slow", slow)
    runner.register("boom", boom)
    first = asyncio.create_task(runner.run("slow"))
    await asyncio.sleep(0.05)
    assert runner.is_running("slow")
    assert await runner.run("slow") == ALREADY_RUNNING
    gate.set()
    run_id = await first
    err_id = await runner.run("boom")
    with pytest.raises(UnknownJob):
        await runner.run("missing")
    async with app.state.sessionmaker() as s:
        ok = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
        bad = (await s.execute(select(Run).where(Run.id == err_id))).scalar_one()
    assert (ok.status, ok.message, ok.moved) == ("ok", "done", 3) and ok.finished_at
    assert bad.status == "error" and "RuntimeError: bad" in bad.message


async def test_runner_interval_loop(app):
    runner = JobRunner(app.state.sessionmaker)
    hits = []

    async def tick():
        hits.append(1)

    runner.register("tick", tick, interval=0.05)
    runner.start()
    await asyncio.sleep(0.3)
    await runner.stop()
    assert len(hits) >= 2


async def test_runner_loop_survives_a_database_failure(app):
    """Audit R1: an error outside the job body (a PostgreSQL restart) must not end the schedule."""
    real = app.state.sessionmaker
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("database is restarting")
        return real()

    runner = JobRunner(flaky)
    hits = []

    async def tick():
        hits.append(1)

    runner.register("tick", tick, interval=0.05)
    runner.start()
    await asyncio.sleep(0.4)
    await runner.stop()
    assert hits
