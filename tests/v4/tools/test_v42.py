"""4.2: official upgrades (no bulk downloads) and the thumbnail cleanup."""
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from manga_manager.app.settings_store import SettingsStore
from manga_manager.app.tools.thumbs import ThumbnailCleaner, pick_orphans, resolve_dir, scan_dir
from manga_manager.app.tools.upgrades import Upgrader, find_upgrades, is_official, source_selected

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
LATER = NOW + timedelta(days=8)          # past the 7 day grace


def ch(id, n, scan, downloaded=True):
    return {"id": id, "number": float(n), "scanlator": scan, "downloaded": downloaded}


def manga(id, chapters, title="M", added=NOW - timedelta(days=300)):
    """added: when the series went into the Suwayomi library (long ago unless a test says otherwise)."""
    return {"id": id, "title": title, "source": "MangaFire (EN)", "added": added.timestamp(), "chapters": chapters}


def test_tags_and_sources():
    assert is_official("official") and is_official("Official") and not is_official("unofficial") and not is_official(None)
    assert source_selected("MangaFire (EN)", ["mangafire*"]) and not source_selected("MangaDex", ["MangaFire*"])
    assert not source_selected("X", [""]) and not source_selected("X", [])


def test_first_sight_only_records_and_never_queues():
    # a manga with plenty of official chapters not downloaded must not trigger a mass download after the update
    e = [manga(1, [ch(i, i, "official", downloaded=False) for i in range(1, 60)] + [ch(100, 61, "unofficial")])]
    found, state = find_upgrades(e, {}, NOW, 7, 10)
    assert found == [] and len(state["1"]["known"]) == 60 and state["1"]["un"] == ["61.0"]


def test_newly_added_series_absorbs_during_grace_then_flip_is_found():
    e0 = [manga(1, [ch(1, 1, "unofficial"), ch(2, 2, "unofficial")], added=NOW)]
    _, st = find_upgrades(e0, {}, NOW, 7, 10)
    # a series added to Suwayomi less than 7 days ago is still downloading: absorbed, not queued
    e1 = [manga(1, [ch(1, 1, "unofficial"), ch(2, 2, "unofficial"), ch(3, 1, "official", False)], added=NOW)]
    found, st = find_upgrades(e1, st, NOW + timedelta(days=2), 7, 10)
    assert found == [] and 3 in st["1"]["off"]
    # after the grace period chapter 2 flips to official on the same row (not downloaded again by Suwayomi)
    e2 = [manga(1, [ch(1, 1, "unofficial"), ch(2, 2, "official", True), ch(3, 1, "official", False)], added=NOW)]
    found, st = find_upgrades(e2, st, LATER, 7, 10)
    assert [(c["chapter_id"], c["redownload"]) for c in found] == [(2, True)]
    again, _ = find_upgrades(e2, st, LATER, 7, 10)
    assert again == []                                                  # queued once, never twice


def test_grace_period_does_not_apply_to_an_older_series_the_tool_has_only_just_recorded():
    _, st = find_upgrades([manga(1, [ch(1, 130.1, "unofficial")])], {}, NOW, 7, 10)
    e = [manga(1, [ch(2, 130.1, "official", False)])]                  # the official row replaced the unofficial one
    found, _ = find_upgrades(e, st, NOW + timedelta(days=3), 7, 10)
    assert [c["chapter_id"] for c in found] == [2]


def test_new_official_row_next_to_unofficial_number_is_found_but_plain_new_chapters_are_not():
    _, st = find_upgrades([manga(1, [ch(1, 5, "unofficial")])], {}, NOW, 7, 10)
    e = [manga(1, [ch(1, 5, "unofficial"), ch(2, 5, "official", False), ch(3, 6, "official", False)])]
    found, _ = find_upgrades(e, st, LATER, 7, 10)
    assert [c["chapter_id"] for c in found] == [2]                      # chapter 6 is Suwayomi's normal download


def test_cap_defers_the_rest_and_busy_manga_wait():
    def pair(off, down):
        return [ch(off + i, i, "unofficial" if not down else "official") for i in range(1, 6)]
    _, st = find_upgrades([manga(1, pair(0, False)), manga(2, pair(100, False))], {}, NOW, 7, 3)
    e = [manga(1, pair(0, True)), manga(2, pair(100, True))]
    found, st2 = find_upgrades(e, st, LATER, 7, 3, busy={2})
    assert [c["chapter_id"] for c in found] == [1, 2, 3]                # manga 2 is busy: skipped, not absorbed
    found2, st3 = find_upgrades(e, st2, LATER, 7, 3)
    assert [c["chapter_id"] for c in found2] == [4, 5, 101]             # 2 left of manga 1, then manga 2
    found3, _ = find_upgrades(e, st3, LATER, 7, 10)
    assert [c["chapter_id"] for c in found3] == [102, 103, 104, 105]


class FakeSuwayomi:
    configured = True

    def __init__(self, entries=(), ids=()):
        self.entries, self.ids, self.enqueued, self.deleted = list(entries), set(ids), [], []

    async def library(self):
        return [{"id": e["id"], "source": e["source"], "added": e.get("added", 0)} for e in self.entries]

    async def library_chapters(self, ids):
        # like Suwayomi's chapter query: no added date here, it comes from library()
        return [{k: v for k, v in e.items() if k != "added"} for e in self.entries if e["id"] in ids]

    async def download_queue(self):
        return []

    async def all_manga_ids(self):
        return set(self.ids)

    async def enqueue_downloads(self, ids):
        self.enqueued += ids

    async def delete_downloads(self, ids):
        self.deleted += ids


async def test_upgrader_end_to_end(sm):
    settings = SettingsStore(sm)
    await settings.set_many({"upgrade.grace_days": 0})
    sw = FakeSuwayomi([manga(1, [ch(1, 1, "unofficial"), ch(2, 2, "official", False)]),
                       {"id": 9, "title": "Other", "source": "MangaDex", "chapters": [ch(50, 1, "official", False)]}])
    up = Upgrader(sessionmaker=sm, suwayomi=sw, settings=settings)
    first = await up.run()
    assert first["found"] == [] and first["tracked"] == 1 and sw.enqueued == []      # other sources untouched
    sw.entries[0]["chapters"][0] = ch(1, 1, "official", True)                          # chapter 1 became official
    preview = await up.run(dry=True)
    assert [c["chapter_id"] for c in preview["found"]] == [1] and sw.enqueued == []   # preview queues nothing
    real = await up.run()
    assert [c["chapter_id"] for c in real["found"]] == [1] and sw.enqueued == [1] and sw.deleted == [1]
    assert (await up.run())["found"] == [] and sw.enqueued == [1]


# ------------------------------------------------------------------ thumbnails
def make_thumbs(d, ids, age=86400 * 5):
    d.mkdir(parents=True, exist_ok=True)
    for i in ids:
        f = d / f"{i}.jpg"
        f.write_bytes(b"x" * 10)
        os.utime(f, (time.time() - age,) * 2)


def test_scan_ignores_nas_clutter_and_orphans_respect_age_and_limit(tmp_path):
    d = tmp_path / "Thumbnails"
    make_thumbs(d, [1, 2, 3])
    (d / "Thumbs.db").write_bytes(b"x")
    (d / "@eaDir").mkdir()
    (d / "4.webp").write_bytes(b"x")                                    # brand new: left alone
    files, other = scan_dir(d)
    assert sorted(files) == [1, 2, 3, 4] and other == 2
    orphans, refused = pick_orphans(files, {1, 2}, time.time(), 50)
    assert [o.name for o in orphans] == ["3.jpg"] and refused is None
    assert pick_orphans(files, set(), time.time(), 50)[1]               # no ids from Suwayomi: refuse


def test_guard_refuses_a_mass_wipe(tmp_path):
    d = tmp_path / "t"
    make_thumbs(d, range(1, 101))
    files, _ = scan_dir(d)
    orphans, refused = pick_orphans(files, {1, 2, 3}, time.time(), 50)
    assert orphans == [] and "limit" in refused


def test_resolve_dir_is_case_insensitive(tmp_path):
    (tmp_path / "Thumbnails").mkdir()
    assert resolve_dir("", tmp_path / "thumbnails") == tmp_path / "Thumbnails"


async def test_cleaner_moves_restores_and_purges(sm, tmp_path):
    d, data = tmp_path / "Thumbnails", tmp_path / "data"
    make_thumbs(d, range(1, 31))
    data.mkdir()
    settings = SettingsStore(sm)
    await settings.set_many({"paths.suwayomi_thumbnails": str(d), "thumbs.max_percent": 90})
    sw = FakeSuwayomi(ids=set(range(1, 26)))                            # 26..30 are gone from Suwayomi
    c = ThumbnailCleaner(sessionmaker=sm, suwayomi=sw, settings=settings, data_dir=data, default_dir=tmp_path / "x")
    dry = await c.run(dry=True)
    assert len(dry["orphans"]) == 5 and (d / "26.jpg").exists()
    res = await c.run()
    assert res["moved"] == 5 and not (d / "26.jpg").exists() and (d / "25.jpg").exists()
    batch = res["batch"]
    assert (data / "thumb-trash" / batch / "26.jpg").exists()
    assert (await c.restore(batch))["restored"] == 5 and (d / "26.jpg").exists()
    with pytest.raises(ValueError):
        await c.restore(batch)
    await c.run()
    await settings.set_many({"thumbs.keep_days": 1})
    b = (await c.batches())
    await c.kv.set("batches", [{**x, "at": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()} for x in b])
    assert (await c.purge_old())["purged"] == 1 and not any((data / "thumb-trash").iterdir())

