"""4.1: stale manga, scheduled backups, the weekly missing-chapters digest."""
import json
from datetime import datetime, timedelta, timezone

from manga_manager.app.services import backup
from manga_manager.app.tools.missing import Checker, build_digest, snapshot_keys
from manga_manager.app.tools.stale import find_stale, title_key

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def ms(days_ago: float) -> int:
    return int((NOW - timedelta(days=days_ago)).timestamp() * 1000)


def entry(id, title, cats, days_ago, source="A", chapters=10):
    return {"id": id, "title": title, "source": source, "categories": cats, "last_upload_ms": ms(days_ago) if days_ago is not None else 0,
            "last_fetch_ms": 0, "chapters": chapters}


# ------------------------------------------------------------------ stale
def test_stale_lists_old_manga_in_watched_categories_only():
    es = [entry(1, "Old one", ["Regular"], 400), entry(2, "Fresh", ["Regular"], 10),
          entry(3, "Old other cat", ["Hobby"], 500), entry(4, "Old adult", ["ADULT"], 300)]
    out = find_stale(es, {}, ["REGULAR", "ADULT"], 6, NOW)
    assert [r["name"] for r in out] == ["Old one", "Old adult"]          # oldest first, case-insensitive category match
    assert out[0]["months"] > 12


def test_stale_ignores_the_source_and_looks_at_every_chapter():
    # the scanlated entry is stale, but an official entry of the same manga (other category, other source) got an upload
    es = [entry(1, "I Am the Youngest Daughter", ["Regular"], 400, source="Scan"),
          entry(2, "I am the youngest daughter!", ["Regular_Official"], 20, source="Official")]
    assert find_stale(es, {}, ["REGULAR"], 6, NOW) == []
    # one entry, but an OLD chapter number was uploaded recently (official version of an older chapter): max over all
    assert find_stale([entry(1, "X", ["Regular"], 20)], {}, ["Regular"], 6, NOW) == []


def test_stale_groups_through_aliases_and_skips_empty():
    es = [entry(1, "Title JP", ["Regular"], 400), entry(2, "Title EN", ["Regular"], 5)]
    assert find_stale(es, {title_key("Title JP"): "Title EN"}, ["Regular"], 6, NOW) == []
    assert find_stale([entry(1, "Empty", ["Regular"], None, chapters=0)], {}, ["Regular"], 6, NOW) == []


# ------------------------------------------------------------------ backups
async def test_backup_write_prune_and_due(sm, tmp_path):
    d = tmp_path / "bk"
    for i in range(5):
        await backup.write_backup(sm, d, now=datetime(2026, 12, 10 + i, 3, 0, 0).astimezone())
    (d / "notes.txt").write_text("keep me")
    names = [p.name for p in backup.backup_files(d)]
    assert len(names) == 5 and names == sorted(names)
    assert json.loads((d / names[0]).read_text())["format"] == "manga-manager-backup"
    gone = backup.prune_backups(d, 3)
    assert gone == names[:2] and [p.name for p in backup.backup_files(d)] == names[2:]
    assert (d / "notes.txt").exists()
    assert backup.prune_backups(d, 0) == names[2:4]                      # never deletes the newest one


def test_backup_due():
    now = datetime(2026, 12, 18, 3, 30).astimezone()
    assert backup.backup_due(now, 3, 1, None)
    assert not backup.backup_due(now.replace(hour=2), 3, 1, None)         # before the hour
    assert not backup.backup_due(now, 3, 1, now.replace(hour=3, minute=1))   # already today
    assert backup.backup_due(now, 3, 1, now - timedelta(days=1))
    assert not backup.backup_due(now, 3, 3, now - timedelta(days=2))


# ------------------------------------------------------------------ missing digest
SERIES = [{"id": 1, "name": "Alpha", "missing": [[3, 4], [9, 9]], "count": 3},
          {"id": 2, "name": "Beta", "missing": [[5, 5]], "count": 1}]


def test_missing_digest_text_and_delta():
    d = build_digest(SERIES, None, "https://m.example")
    assert "2 series" in d["title"] and "Alpha · ch 3–4, 9" in d["message"] and d["actions"][0]["url"].endswith("/tools/missing")
    prev = snapshot_keys(SERIES[:1])
    assert "+1 new" in build_digest(SERIES, prev)["message"]
    assert build_digest([], None)["priority"] == 2


async def test_missing_digest_sent_once_a_week(env):
    c = Checker(sessionmaker=env.sm, kavita=env.kavita.client(), settings=env.settings, outbox=env.dc.outbox,
                on_outbox=lambda: env.outbox_calls.append(1))
    await env.settings.set_many({"miss.notify_weekday": 0, "miss.notify_hour": 0, "miss.topic": "Gaps"})
    assert (await c.notify_tick())["idle"]                                # never checked yet
    await c.kv.set("result", {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "series": SERIES})
    out = await c.notify_tick()
    assert "queued" in out["message"] and env.outbox_calls
    await env.dc.outbox.deliver_due()
    assert any("Weekly missing chapters" in json.dumps(m) for m in env.ntfy.received)
    assert (await c.notify_tick())["idle"]                                # not twice in one week
    await c.ignore(1)
    assert [s["id"] for s in await c.open_series()] == [2]


async def test_purge_removes_empty_batch_folders(env):
    import os
    import time
    trash = env.dc.trash_dir
    old, fresh, full = trash / "20260101T000000", trash / "20260102T000000", trash / "20260103T000000"
    for d in (old, fresh, full):
        d.mkdir(parents=True)
    (full / "keep.cbz").write_bytes(b"x")
    past = time.time() - 3600
    for d in (old, full):
        os.utime(d, (past, past))
    assert env.dc.sweep_empty_batches() == 1
    assert not old.exists() and fresh.exists() and full.exists()      # fresh batch may still be filling; full is not empty
    assert await env.dc.purge_all() == 0
