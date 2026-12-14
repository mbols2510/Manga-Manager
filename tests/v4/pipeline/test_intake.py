"""Intake engine: light novels (epub) and fanfiction (AO3 HTML -> epub), settle, .part + rename, scan, notify."""
import os
import time
import zipfile

import pytest
from sqlalchemy import select

from manga_manager.app.models import Library, Outbox, TrashItem
from manga_manager.app.pipeline import ao3, services
from manga_manager.app.pipeline.intake import IntakeEngine
from .ao3_sample import ao3_html
from .conftest import ks


def make_epub(path, title="Vol 1"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", "<container/>")
        zf.writestr("OEBPS/content.opf", f"<package>{title}</package>")
    return path


def age(path, seconds=3600):
    past = time.time() - seconds
    for p in [path, *(path.rglob("*") if path.is_dir() else [])]:
        os.utime(p, (past, past))
    os.utime(path, (past, past))


@pytest.fixture
async def ie(env):
    """Env plus a novel and a fanfic library with intake folders."""
    novel_lib, novel_in = env.tmp / "kavita" / "Novels", env.tmp / "in" / "novels"
    fan_lib, fan_in = env.tmp / "kavita" / "Fanfic", env.tmp / "in" / "fanfic"
    for p in (novel_lib, novel_in, fan_lib, fan_in):
        p.mkdir(parents=True)
    async with env.sm() as s, s.begin():
        s.add(Library(name="Light novels", category_rule="intake:novels", kavita_library_id=10, path=str(novel_lib),
                      type="novel", intake_path=str(novel_in), notify_topic="novel-topic"))
        s.add(Library(name="Fanfiction", category_rule="intake:fanfic", kavita_library_id=11, path=str(fan_lib),
                      type="fanfic", intake_path=str(fan_in)))
    env.novel_lib, env.novel_in, env.fan_lib, env.fan_in = novel_lib, novel_in, fan_lib, fan_in
    env.intake = IntakeEngine(env.pipe.d)
    await env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    return env


async def test_idle_makes_no_api_call(ie):
    out = await ie.intake.run()
    assert out["idle"] and ie.kavita.api == []
    make_epub(ie.novel_in / "Series" / "v1.epub")      # fresh: still settling
    out = await ie.intake.run()
    assert out["idle"] and out["waiting"] == ["Series"] and ie.kavita.api == []
    assert (ie.novel_in / "Series" / "v1.epub").exists()


async def test_in_progress_file_blocks_the_folder(ie):
    make_epub(ie.novel_in / "S" / "v1.epub")
    (ie.novel_in / "S" / "v2.epub.part").write_bytes(b"half")
    age(ie.novel_in / "S")
    out = await ie.intake.run()
    assert out["idle"] and out["waiting"] == ["S"]


async def test_novel_new_series_filed_scanned_recorded_notified(ie):
    make_epub(ie.novel_in / "My Series" / "Vol 1.epub")
    make_epub(ie.novel_in / "My Series" / "Vol 2.epub")
    age(ie.novel_in / "My Series")
    ie.kavita.appear_on_scan = [ks(70, "My Series", 10, False, str(ie.novel_lib / "My Series"))]
    out = await ie.intake.run()
    assert out["moved"] == 1 and out["new"] == 1 and out["files"] == 2 and not out["errors"]
    dest = ie.novel_lib / "My Series"
    assert sorted(p.name for p in dest.iterdir()) == ["Vol 1.epub", "Vol 2.epub"], "no .part left behind"
    assert not (ie.novel_in / "My Series").exists(), "emptied source folder removed"
    assert ("scan_library", 10) in ie.kavita.calls
    (u,) = await ie.updates()
    assert u.media == "novel" and u.is_new and u.chapters == ["Vol 1", "Vol 2"] and u.source == "epub"
    assert u.kavita_series_id == 70 and len(u.moves) == 2
    async with ie.sm() as s:
        (row,) = (await s.execute(select(Outbox))).scalars()
    assert row.target == "novel-topic" and row.payload["media"] == "novel" and row.payload["kavita_series_id"] == 70
    await ie.outbox.deliver_due()
    assert "Light novels" in str(ie.ntfy.received[0][1])


async def test_intake_across_mounts_copies_when_rename_fails_with_exdev(ie, monkeypatch):
    """Two Docker volumes on one host filesystem share st_dev, yet rename() between them fails with EXDEV."""
    import errno
    make_epub(ie.novel_in / "Other" / "Vol 1.epub")
    age(ie.novel_in / "Other")
    real = os.rename

    def rename(a, b):
        if str(b).endswith(".part"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(a, b)
    monkeypatch.setattr(os, "rename", rename)
    out = await ie.intake.run()
    assert out["moved"] == 1 and not out["errors"]
    assert [p.name for p in (ie.novel_lib / "Other").iterdir()] == ["Vol 1.epub"]
    assert not (ie.novel_in / "Other").exists()


async def test_novel_existing_series_reuses_folder_and_scans_series(ie):
    existing = ie.novel_lib / "Kavita Folder"
    make_epub(existing / "Vol 1.epub")
    ie.kavita.series.append(ks(71, "Cool Novel", 10, False, str(existing)))
    make_epub(ie.novel_in / "Cool Novel" / "Vol 2.epub")
    age(ie.novel_in / "Cool Novel")
    out = await ie.intake.run()
    assert out["moved"] == 1 and out["new"] == 0
    assert (existing / "Vol 2.epub").exists()
    assert ("scan_series", 10, 71) in ie.kavita.calls and ("scan_library", 10) not in ie.kavita.calls


async def test_overwrite_keeps_backup_and_undo_restores(ie):
    existing = ie.novel_lib / "Cool"
    make_epub(existing / "Vol 1.epub", "OLD")
    ie.kavita.series.append(ks(72, "Cool", 10, False, str(existing)))
    make_epub(ie.novel_in / "Cool" / "Vol 1.epub", "NEW")
    age(ie.novel_in / "Cool")
    await ie.intake.run()
    assert b"NEW" in zipfile.ZipFile(existing / "Vol 1.epub").read("OEBPS/content.opf")
    (u,) = await ie.updates()
    assert u.replaced == ["Vol 1"]
    async with ie.sm() as s:
        assert len(list((await s.execute(select(TrashItem))).scalars())) == 1
    out = await services.undo_update(ie.pipe, u.id)
    assert out["undone"] == 1 and out["restored"] == 1
    assert b"OLD" in zipfile.ZipFile(existing / "Vol 1.epub").read("OEBPS/content.opf")
    assert (ie.novel_in / "Cool" / "Vol 1.epub").exists()


async def test_invalid_epub_is_quarantined(ie):
    (ie.novel_in / "Bad").mkdir()
    (ie.novel_in / "Bad" / "x.epub").write_bytes(b"not a zip")
    make_epub(ie.novel_in / "Bad" / "ok.epub")
    age(ie.novel_in / "Bad")
    out = await ie.intake.run()
    assert out["moved"] == 1 and len(out["errors"]) == 1 and "not a readable zip" in out["errors"][0]
    assert (ie.novel_in / ".failed" / "x.epub").exists() and (ie.novel_lib / "Bad" / "ok.epub").exists()
    assert (await ie.intake.run())["idle"], "the quarantined file is not retried"


async def test_fanfic_html_converted_with_series_folder_and_metadata(ie):
    folder = ie.fan_in / "dump"
    folder.mkdir()
    (folder / "a.html").write_text(ao3_html(), encoding="utf-8")
    (folder / "b.html").write_text(ao3_html(title="Standalone", series=None, work_id=99, chapters=1),
                                   encoding="utf-8")
    age(folder)
    out = await ie.intake.run()
    assert out["moved"] == 2 and out["converted"] == 2 and not out["errors"]
    series_epub = ie.fan_lib / "Saga of Roads" / "02 - The Long Road.epub"
    solo_epub = ie.fan_lib / "Standalone" / "Standalone.epub"
    for p in (series_epub, solo_epub):
        assert p.exists() and ao3.validate_epub(p.read_bytes()) == []
    assert not list(ie.fan_lib.rglob("*.part"))
    assert (ie.fan_in / ".converted" / "a.html").exists() and not folder.exists()
    updates = {u.title: u for u in await ie.updates()}
    assert updates["Saga of Roads"].chapters == ["02 - The Long Road"] and updates["Saga of Roads"].source == "ao3"
    assert updates["Standalone"].moves == []           # a conversion cannot be undone by moving files back
    assert ("scan_library", 11) in ie.kavita.calls


async def test_fanfic_loose_html_and_epub_and_bad_html(ie):
    (ie.fan_in / "loose.html").write_text(ao3_html(title="Loose One", series=None), encoding="utf-8")
    make_epub(ie.fan_in / "Ready Made" / "Ready Made.epub")
    (ie.fan_in / "junk.html").write_text("<html>nope</html>", encoding="utf-8")
    for p in ie.fan_in.iterdir():
        age(p)
    out = await ie.intake.run()
    assert out["moved"] == 2 and any("junk.html" in e for e in out["errors"])
    assert (ie.fan_lib / "Loose One" / "Loose One.epub").exists() and (ie.fan_lib / "Ready Made" / "Ready Made.epub").exists()
    assert (ie.fan_in / ".failed" / "junk.html").exists()


async def test_preview_changes_nothing(ie):
    make_epub(ie.novel_in / "P" / "v1.epub")
    (ie.fan_in / "w.html").write_text(ao3_html(), encoding="utf-8")
    age(ie.novel_in / "P")
    age(ie.fan_in / "w.html")
    out = await ie.intake.run(dry_run=True)
    assert out["dry_run"] and out["would_move"] == 2
    titles = {i["title"]: i for i in out["items"] if i["action"] == "move"}
    assert titles["P"]["new_series"] and titles["Saga of Roads"]["converted"] == ["02 - The Long Road.epub"]
    assert (ie.novel_in / "P" / "v1.epub").exists() and not list(ie.novel_lib.iterdir()) and not await ie.updates()
    assert ("POST", "/api/Library/scan") not in ie.kavita.api


async def test_disabled_or_unconfigured_libraries_are_ignored(ie):
    async with ie.sm() as s, s.begin():
        for lib in (await s.execute(select(Library).where(Library.type == "novel"))).scalars():
            lib.enabled = False
    make_epub(ie.novel_in / "X" / "v.epub")
    age(ie.novel_in / "X")
    assert (await ie.intake.run())["idle"]
