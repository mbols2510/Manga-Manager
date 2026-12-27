"""Ports of tests/test_pipeline.py (3.x regression net) to the v4 async pipeline."""
import zipfile

from sqlalchemy import select

from manga_manager.app.models import Alias
from manga_manager.app.pipeline.comicinfo import (chapter_label, normalize_title, read_comicinfo, set_series_name,
                                                  stripped_title)
from manga_manager.app.pipeline.matching import KavitaIndex, KSeries, SuwaManga, SuwayomiIndex

from .conftest import jpeg_bytes, ks, make_cbz, sm_


async def test_new_manga_is_moved_scanned_notified_and_gets_cover(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    make_cbz(env.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 1.cbz", "Solo Leveling", "1")
    make_cbz(env.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 2.cbz", "Solo Leveling", "2")
    (env.thumbs / "42.jpg").write_bytes(jpeg_bytes())
    env.suwa.mangas = [sm_(42, "Solo Leveling", ["Regular"], "MangaDex")]
    env.kavita.appear_on_scan = [ks(7, "Solo Leveling", 1, False, r"\\zeus\boeken\Regular\Solo Leveling")]

    out = await env.run_all()

    assert out["titles"] == ["Solo Leveling"] and out["moved"] == 1 and out["new"] == 1
    assert sorted(f.name for f in (env.libs["Regular"] / "Solo Leveling").iterdir()) == ["Ch 1.cbz", "Ch 2.cbz"]
    assert not (env.downloads / "MangaDex (EN)" / "Solo Leveling").exists(), "empty source folder removed"
    assert ("scan_library", 1) in env.kavita.calls
    assert ("cover", 7, True) in env.kavita.calls
    (u,) = await env.updates()
    assert u.is_new and u.chapters == ["1", "2"] and u.suwayomi_id == 42 and u.kavita_series_id == 7
    assert [m["kind"] for m in u.moves] == ["move", "move"]
    assert await env.outbox.pending_count() == 1
    assert not (env.data / "thumbnails").exists(), "covers are no longer cached or converted"


async def test_existing_manga_reuses_kavita_folder_and_scans_series(env):
    (env.libs["Adult"] / "Some Title (2020)").mkdir()
    make_cbz(env.downloads / "Src" / "Some Title" / "c15.cbz", "Some Title", "15")
    env.suwa.mangas = [sm_(5, "Some Title", ["Adult stuff"], "Src")]
    env.kavita.series = [ks(99, "Some Title", 2, True, r"\\zeus\boeken\Adult\Some Title (2020)")]
    await env.settings.set_many({"notify.discord_webhook": "http://discord.test/hook"})

    out = await env.run_all()

    assert out["new"] == 0
    assert (env.libs["Adult"] / "Some Title (2020)" / "c15.cbz").exists()
    assert ("scan_series", 2, 99) in env.kavita.calls
    assert not any(c[0] == "scan_library" for c in env.kavita.calls)
    assert not any(c[0] == "cover" for c in env.kavita.calls), "locked cover left alone"
    await env.outbox.deliver_due()
    (_, body), = env.ntfy.received
    assert body["embeds"][0]["footer"]["text"] == "Manga updates" and "ADULT" in body["embeds"][0]["author"]["name"]


async def test_unknown_manga_and_fresh_files_are_left_alone(env):
    unknown = make_cbz(env.downloads / "Src" / "Not In Library" / "1.cbz", "Not In Library", "1")
    fresh = make_cbz(env.downloads / "Src" / "Known" / "2.cbz", "Known", "2", old=False)
    env.suwa.mangas = [sm_(1, "Known", ["Regular"])]

    out = await env.run()

    assert out["moved"] == 0 and unknown.exists() and fresh.exists()
    assert len(out["skipped"]) == 1 and "not found in the Suwayomi library" in out["skipped"][0]
    assert await env.outbox.pending_count() == 0


async def test_loose_title_match_and_uncategorised(env):
    make_cbz(env.downloads / "Src" / "Re Zero" / "1.cbz", "Re:Zero", "1")
    make_cbz(env.downloads / "Src" / "Orphan" / "1.cbz", "Orphan", "1")
    env.suwa.mangas = [sm_(3, "Re: Zero", ["Regular"]), sm_(4, "Orphan", [])]
    out = await env.run()
    assert out["titles"] == ["Re: Zero"]
    assert any("don't match any library" in s for s in out["skipped"])


async def test_dry_run_changes_nothing(env):
    src = make_cbz(env.downloads / "Src" / "X" / "1.cbz", "X", "1")
    env.kavita.series = [ks(1, "Y", 1, False, "/x/Y")]
    env.suwa.mangas = [sm_(1, "X", ["Regular"]), sm_(2, "Y", ["Regular"])]
    out = await env.run(dry_run=True)
    assert src.exists() and out["dry_run"] and out["would_move"] == 1
    assert env.kavita.calls == [] and await env.updates() == []
    assert not any(p.suffix == ".cbz" for p in env.libs["Regular"].rglob("*"))


async def test_write_cover_file_option(env):
    await env.settings.set_many({"covers.write_file": True})
    (env.libs["Regular"] / "Berserk").mkdir()
    (env.thumbs / "8.webp").write_bytes(jpeg_bytes())
    env.kavita.series = [ks(3, "Berserk", 1, True, "C:\\x\\Berserk")]
    env.suwa.mangas = [sm_(8, "Berserk", ["Regular"])]
    await env.follow.run()
    cover = env.libs["Regular"] / "Berserk" / "cover.jpg"      # copied as it is, the real type names it
    assert cover.read_bytes() == (env.thumbs / "8.webp").read_bytes()


async def test_unlocked_cover_uploaded_once_when_lock_disabled(env):
    await env.settings.set_many({"covers.lock": False})
    (env.thumbs / "8.jpg").write_bytes(jpeg_bytes())
    env.kavita.series = [ks(3, "Berserk", 1, False, "/x/Berserk")]
    env.suwa.mangas = [sm_(8, "Berserk", ["Regular"])]
    await env.follow.run()
    await env.follow.run(force_housekeeping=True)
    assert [c for c in env.kavita.calls if c[0] == "cover"] == [("cover", 3, False)]


# ---------------------------------------------------------------- units
def test_comicinfo_and_labels(tmp_path):
    p = make_cbz(tmp_path / "a.cbz", "Series & Co", "12.5")
    assert read_comicinfo(p).series == "Series & Co"
    assert chapter_label(p) == "12.5"
    bare = tmp_path / "Chapter 7.cbz"
    with zipfile.ZipFile(bare, "w") as zf:
        zf.writestr("1.jpg", b"x")
    assert chapter_label(bare) == "7"
    assert normalize_title("Re:Zero − Starting Life!") == normalize_title("re zero starting life")
    assert normalize_title("俺だけレベルアップな件") == "俺だけレベルアップな件"


def test_indexes():
    idx = SuwayomiIndex([SuwaManga(1, "Title", source="A"), SuwaManga(2, "Title", source="B")])
    assert idx.find("title", source="B").id == 2
    k = KavitaIndex([KSeries(1, "Foo", 1, False, r"\\nas\lib\Foo Folder", localized_name="Bar")])
    assert k.find(1, "bar").id == 1
    assert k.find(1, "nothing", folder_name="Foo Folder").id == 1
    assert k.find(2, "Foo") is None
    assert k.series[0].folder_name == "Foo Folder"


def test_stripped_matching_only_when_unambiguous():
    assert stripped_title("Evangeline's Sword (Official)") == stripped_title("Evangeline's Sword")
    assert stripped_title("Guro Gyaru 〘Official〙") == stripped_title("Guro Gyaru")
    one = SuwayomiIndex([SuwaManga(1, "Bride of the Barrier Master")])
    assert one.match("Bride of the Barrier Master [Official]") == (one.mangas[0], "stripped")
    two = SuwayomiIndex([SuwaManga(1, "Title (Mature)"), SuwaManga(2, "Title (Official)")])
    assert two.match("Title") == (None, "none"), "ambiguous: don't guess"
    k = KavitaIndex([KSeries(1, "A (Official)", 1, True, "/m/A (Official)"),
                     KSeries(2, "A [Digital]", 1, True, "/m/A [Digital]")])
    assert k.find(1, "A") is None


def test_set_series_name_keeps_archive_intact(tmp_path):
    p = make_cbz(tmp_path / "x.cbz", "Old & Name", "3")
    assert set_series_name(p, "New <Name>") is True
    assert read_comicinfo(p).series == "New <Name>" and read_comicinfo(p).number == "3"
    assert set_series_name(p, "New <Name>") is False, "no rewrite when already correct"
    assert not (tmp_path / "x.cbz.tmp").exists()


# ---------------------------------------------------------------- renamed series
async def test_renamed_series_joins_existing_kavita_series(env):
    """Source dropped "(Official)": new chapters must go to the existing series, not a new one."""
    (env.libs["Regular"] / "Governess of a Tyrant (Official)").mkdir()
    make_cbz(env.downloads / "Src" / "Governess of a Tyrant" / "c41.cbz", "Governess of a Tyrant", "41")
    env.suwa.mangas = [sm_(11, "Governess of a Tyrant", ["Regular_Complete"])]
    env.kavita.series = [ks(50, "Governess of a Tyrant (Official)", 1, True,
                            "C:/Nas/Kavita/Manga/Regular/Governess of a Tyrant (Official)")]

    out = await env.run()

    moved = env.libs["Regular"] / "Governess of a Tyrant (Official)" / "c41.cbz"
    assert moved.exists() and not (env.libs["Regular"] / "Governess of a Tyrant").exists()
    assert read_comicinfo(moved).series == "Governess of a Tyrant (Official)"
    assert read_comicinfo(moved).number == "41", "other ComicInfo fields untouched"
    with zipfile.ZipFile(moved) as zf:
        assert zf.read("001.jpg") == b"fake" and zf.testzip() is None
    assert out["new"] == 0 and ("scan_series", 1, 50) in env.kavita.calls


async def test_align_can_be_disabled(env):
    await env.settings.set_many({"kavita.align_series_name": False})
    (env.libs["Regular"] / "T (Official)").mkdir()
    make_cbz(env.downloads / "Src" / "T" / "1.cbz", "T", "1")
    env.suwa.mangas = [sm_(1, "T", ["Regular"])]
    env.kavita.series = [ks(2, "T (Official)", 1, True, "/m/T (Official)")]
    await env.run()
    assert read_comicinfo(env.libs["Regular"] / "T (Official)" / "1.cbz").series == "T"


async def test_alias_maps_completely_different_title(env):
    async with env.sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Ore dake Level Up na Ken", kavita_name="Solo Leveling"))
    (env.libs["Regular"] / "Solo Leveling").mkdir()
    make_cbz(env.downloads / "Src" / "Ore dake Level Up na Ken" / "1.cbz", "Ore dake Level Up na Ken", "1")
    env.suwa.mangas = [sm_(1, "Ore dake Level Up na Ken", ["Regular"])]
    env.kavita.series = [ks(9, "Solo Leveling", 1, True, "/m/Solo Leveling")]
    await env.run()
    assert (env.libs["Regular"] / "Solo Leveling" / "1.cbz").exists()
    (u,) = await env.updates()
    assert u.kavita_series_id == 9 and u.title == "Solo Leveling"


async def test_alias_wins_over_a_series_named_like_the_suwayomi_title(env):
    """A chapter imported before the alias was saved leaves a series under the Suwayomi title, which Kavita may list
    before the alias target."""
    async with env.sm() as s, s.begin():
        s.add(Alias(suwayomi_title="A Title", kavita_name="Z Title"))
    for name in ("A Title", "Z Title"):
        (env.libs["Regular"] / name).mkdir()
    make_cbz(env.downloads / "Src" / "A Title" / "1.cbz", "A Title", "1")
    env.suwa.mangas = [sm_(1, "A Title", ["Regular"])]
    env.kavita.series = [ks(8, "A Title", 1, True, "/m/A Title"), ks(9, "Z Title", 1, True, "/m/Z Title")]
    await env.run()
    assert (env.libs["Regular"] / "Z Title" / "1.cbz").exists()
    assert not (env.libs["Regular"] / "A Title" / "1.cbz").exists()
    (u,) = await env.updates()
    assert u.kavita_series_id == 9 and u.title == "Z Title"


# ---------------------------------------------------------------- spaced scans
async def test_scans_are_spaced_and_redundant_series_scans_skipped(env):
    await env.settings.set_many({"kavita.scan_delay": 60})
    names = [("New A", "Regular"), ("New B", "Adult"), ("Old C", "Hentai"), ("Old D", "Hentai"), ("Old E", "Regular")]
    for name, _ in names:
        make_cbz(env.downloads / "Src" / name / "1.cbz", name, "1")
    env.suwa.mangas = [sm_(i, n, [c]) for i, (n, c) in enumerate(names, start=1)]
    env.kavita.series = [ks(30, "Old C", 3, True, "/m/Old C"), ks(40, "Old D", 3, True, "/m/Old D"),
                         ks(50, "Old E", 1, True, "/m/Old E")]
    env.kavita.appear_on_scan = [ks(10, "New A", 1, True, "/m/New A"), ks(20, "New B", 2, True, "/m/New B")]
    order = []
    real_sleep = env.pipe.d.sleep

    async def spy(seconds):
        order.append(("sleep", seconds))
        await real_sleep(seconds)
    env.pipe.d.sleep = spy
    orig = env.kavita._handle

    def tap(request):
        if request.url.path in ("/api/Library/scan", "/api/Series/scan"):
            order.append(len(env.kavita.calls))
        return orig(request)
    env.kavita.transport = type(env.kavita.transport)(tap)
    env.pipe.d.kavita._http._transport = env.kavita.transport  # noqa: SLF001

    await env.run()

    assert env.kavita.calls == [("scan_library", 2), ("scan_library", 1), ("scan_series", 3, 30),
                                ("scan_series", 3, 40)], \
        "Old E is in library 1, which already gets a library scan; libraries go smallest first"
    assert [o for o in order if isinstance(o, tuple)] == [("sleep", 60)] * 3


async def test_failed_scan_does_not_stop_the_others(env):
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    for name in ("One", "Two"):
        make_cbz(env.downloads / "Src" / name / "1.cbz", name, "1")
    env.suwa.mangas = [sm_(1, "One", ["Regular"]), sm_(2, "Two", ["Regular"])]
    env.kavita.series = [ks(1, "One", 1, True, "/m/One"), ks(2, "Two", 1, True, "/m/Two")]
    env.kavita.scan_series_fails = {1}
    await env.run()
    assert ("scan_series", 1, 2) in env.kavita.calls
    assert await env.outbox.pending_count() == 2, "notifications are queued regardless"


async def test_pending_alias_blocks_the_move_and_is_auto_added(env):
    """Manga in the official category get an empty-source alias and nothing is moved for them."""
    async with env.sm() as s, s.begin():
        from manga_manager.app.models import Library
        lib = (await s.execute(select(Library).where(Library.name == "Adult"))).scalar_one()
        lib.category_rule = "ADULT_OFFICIAL"
    folder = env.downloads / "Src" / "Alpha"
    make_cbz(folder / "1.cbz", "Alpha", "1")
    env.suwa.mangas = [sm_(1, "Alpha", ["ADULT_OFFICIAL"])]
    out = await env.run()
    assert out["moved"] == 0 and (folder / "1.cbz").exists()
    assert any("Alpha" in s and "Kavita source" in s for s in out["skipped"])
    async with env.sm() as s:
        (alias,) = (await s.execute(select(Alias))).scalars()
    assert (alias.suwayomi_title, alias.kavita_name, alias.rank, alias.watch) == ("Alpha", "", 1, False)
