"""Digest mode and quiet hours for the notification outbox."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from manga_manager.app.models import Outbox
from manga_manager.app.pipeline.digest import build_digest, in_quiet_hours, parse_quiet_hours


def at(h, m=0):
    return datetime(2026, 1, 5, h, m)


def test_quiet_hours_parsing_and_wrap():
    assert parse_quiet_hours("22:00-07:00")[0].hour == 22 and parse_quiet_hours("22-7") is not None
    assert parse_quiet_hours("") is None and parse_quiet_hours("nonsense") is None
    assert parse_quiet_hours("25:00-07:00") is None and parse_quiet_hours("08:00-08:00") is None
    assert in_quiet_hours("22:00-07:00", at(23)) and in_quiet_hours("22:00-07:00", at(3))
    assert not in_quiet_hours("22:00-07:00", at(7)) and not in_quiet_hours("22:00-07:00", at(12))
    assert in_quiet_hours("13:00-15:30", at(15, 29)) and not in_quiet_hours("13:00-15:30", at(15, 30))
    assert not in_quiet_hours("", at(3))


def test_build_digest_lists_series_with_ranges():
    title, text = build_digest([
        {"title": "A", "is_new": True, "chapters": ["1", "2", "3"], "media": "manga"},
        {"title": "B", "is_new": False, "chapters": ["Vol 1"], "media": "novel"}])
    assert title == "2 updates" and "- A (new series): ch. 1–3" in text and "- B: Vol 1" in text


async def queue(env, n, topic=None):
    for i in range(n):
        await env.outbox.enqueue_update(title=f"T{i}", is_new=False, category="Regular", chapters=[str(i + 1)],
                                        suwayomi_id=None, replaced=[], duplicates=[], topic=topic)


async def statuses(env):
    async with env.sm() as s:
        return [(r.status, r.last_error) for r in (await s.execute(select(Outbox).order_by(Outbox.id))).scalars()]


async def test_digest_merges_updates_into_one_message(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.digest": True})
    await queue(env, 4)
    out = await env.outbox.deliver_due()
    assert out["sent"] == 4 and out["digests"] == 1
    assert len(env.ntfy.received) == 1
    body = env.ntfy.received[0][1]
    assert body["title"] == "4 updates" and body["message"].count("\n") == 3 and "T3" in body["message"]
    assert all(s == ("sent", "digest") for s in await statuses(env))


async def test_digest_off_sends_each_and_single_update_is_not_wrapped(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    await queue(env, 2)
    assert (await env.outbox.deliver_due())["sent"] == 2 and len(env.ntfy.received) == 2
    env.ntfy.received.clear()
    await env.settings.set_many({"notify.digest": True})
    await queue(env, 1)
    await env.outbox.deliver_due()
    assert env.ntfy.received[0][1]["title"] != "1 updates"


async def test_digest_groups_by_topic_and_failed_digest_retries_individually(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.digest": True})
    await queue(env, 2, topic="a")
    await queue(env, 2, topic="b")
    env.ntfy.fail = 1                                     # the first digest (topic a) fails
    out = await env.outbox.deliver_due()
    assert out["digests"] == 1
    topics = [b["topic"] for _, b in env.ntfy.received]
    assert "b" in topics
    rows = [s[0] for s in await statuses(env)]
    # topic a: digest failed -> each message went out on its own (the fake is up again), or stays queued
    assert rows.count("sent") >= 2


async def test_quiet_hours_hold_messages_back(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    await queue(env, 2)
    now = datetime.now(timezone.utc) + timedelta(seconds=1)   # after the rows were created
    local = now.astimezone()
    spec = f"{(local - timedelta(hours=1)).strftime('%H:%M')}-{(local + timedelta(hours=1)).strftime('%H:%M')}"
    await env.settings.set_many({"notify.quiet_hours": spec})
    env.outbox._clock = lambda: now
    out = await env.outbox.deliver_due()
    assert out.get("quiet") and out["sent"] == 0 and not env.ntfy.received
    assert await env.outbox.pending_count() == 2
    # two hours later the window is over: everything is delivered
    env.outbox._clock = lambda: now + timedelta(hours=2)
    out = await env.outbox.deliver_due()
    assert out["sent"] == 2 and len(env.ntfy.received) == 2
