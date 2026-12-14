"""Merging parts into one verified archive, rollback on failure, trash, Kavita rescan, read progress."""
import os
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from manga_manager.app.models import Carry, Run, TrashItem
from manga_manager.app.pipeline.moves import to_trash
from manga_manager.app.tools import combine_detect as det
from manga_manager.app.tools import combine_merge as cm
from manga_manager.app.tools.combine import CombineBusy, CombineError, CombineService, derive_dest

from .conftest import read_pages, write_cbz


def first_group(root):
    groups = det.detect_library(str(root), library_id=1, library_name="Lib", kavita_library_id=5)
    assert len(groups) == 1, groups
    return groups[0]


def seed(root, series="Series A", info=True):
    f = root / series
    write_cbz(f / f"{series} - Chapter 1.1.cbz", "p1", pages=3,
              info={"Series": series, "Number": "1.1", "Title": "Start", "Writer": "W", "PageCount": "3"} if info else None)
    write_cbz(f / f"{series} - Chapter 1.2.cbz", "p2", pages=2,
              info={"Series": series, "Number": "1.2", "Title": "Start", "Writer": "W", "PageCount": "2"} if info else None)
    write_cbz(f / f"{series} - Chapter 2.cbz", "other", pages=1)
    return f


def test_merge_orders_renumbers_and_rebuilds_comicinfo(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    trash_calls = []

    def trash(p, d):
        trash_calls.append(p.name)
        return to_trash(p, d)
    res = cm.merge(g, str(root), tmp_path / "data", trash=trash)
    dest = f / "Series A - Chapter 1.cbz"
    assert res.dest == dest and res.pages == 5
    assert read_pages(dest) == [("001.png", b"p1-p1"), ("002.png", b"p1-p2"), ("003.png", b"p1-p3"),
                                ("004.png", b"p2-p1"), ("005.png", b"p2-p2")]
    with zipfile.ZipFile(dest) as z:
        assert z.testzip() is None
    from manga_manager.app.tools import archive
    fields = archive.read_info(str(dest))["fields"]
    assert fields["Number"] == "1" and fields["PageCount"] == "5"
    assert fields["Series"] == "Series A" and fields["Writer"] == "W" and fields["Title"] == "Start"
    assert sorted(p.name for p in f.iterdir()) == ["Series A - Chapter 1.cbz", "Series A - Chapter 2.cbz"]
    assert trash_calls == ["Series A - Chapter 1.1.cbz", "Series A - Chapter 1.2.cbz"]
    trashed = [Path(t["trash_path"]) for t in res.trashed]
    assert all(t.exists() for t in trashed) and len(trashed) == 2          # restorable, not deleted


def test_stale_pages_list_dropped_and_titles_that_differ_cleared(tmp_path):
    root = tmp_path / "lib"
    f = root / "S"
    write_cbz(f / "S - Chapter 3.1.cbz", "a", info={"Series": "S", "Title": "Ch 3 (1/2)", "Pages": "stale"},
              extra={"x/y.txt": b"t"})
    write_cbz(f / "S - Chapter 3.2.cbz", "b", info={"Series": "S", "Title": "Ch 3 (2/2)"})
    g = first_group(root)
    cm.merge(g, str(root), tmp_path / "d")
    from manga_manager.app.tools import archive
    info = archive.read_info(str(f / "S - Chapter 3.cbz"))["fields"]
    assert "Title" not in info and info["Number"] == "3"
    with zipfile.ZipFile(f / "S - Chapter 3.cbz") as z:
        assert "Pages" not in z.read("ComicInfo.xml").decode() and "y.txt" not in " ".join(z.namelist())


def test_parts_without_comicinfo_get_a_minimal_one(tmp_path):
    root = tmp_path / "lib"
    seed(root, info=False)
    cm.merge(first_group(root), str(root), tmp_path / "d")
    from manga_manager.app.tools import archive
    assert archive.read_info(str(root / "Series A" / "Series A - Chapter 1.cbz"))["fields"] == {
        "Number": "1", "PageCount": "5"}


def test_page_order_follows_natural_names_inside_a_part(tmp_path):
    root = tmp_path / "lib"
    f = root / "S"
    write_cbz(f / "S 1.1.cbz", "a", pages=0, extra={"p10.jpg": b"ten", "p2.jpg": b"two", "p1.jpg": b"one"})
    write_cbz(f / "S 1.2.cbz", "b", pages=1)
    cm.merge(first_group(root), str(root), tmp_path / "d")
    assert [d for _, d in read_pages(f / "S 1.cbz")] == [b"one", b"two", b"ten", b"b-p1"]


def test_many_pages_use_wide_numbers(tmp_path):
    root = tmp_path / "lib"
    f = root / "S"
    write_cbz(f / "S 1.1.cbz", "a", pages=700)
    write_cbz(f / "S 1.2.cbz", "b", pages=400)
    cm.merge(first_group(root), str(root), tmp_path / "d")
    names = [n for n, _ in read_pages(f / "S 1.cbz")]
    assert names[0] == "0001.png" and names[-1] == "1100.png" and len(names) == 1100


def test_changed_since_preview_is_refused_and_nothing_touched(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    p = f / "Series A - Chapter 1.2.cbz"
    write_cbz(p, "different", pages=9)
    with pytest.raises(CombineError, match="changed since the preview"):
        cm.merge(g, str(root), tmp_path / "d")
    assert not (f / "Series A - Chapter 1.cbz").exists() and p.exists()
    assert not list(f.glob(".*mmtmp"))


def test_part_removed_since_preview(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    (f / "Series A - Chapter 1.1.cbz").unlink()
    with pytest.raises(CombineError, match="is gone"):
        cm.merge(g, str(root), tmp_path / "d")


def test_destination_appearing_is_refused(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    (f / "Series A - Chapter 1.cbz").write_bytes(b"someone else's")
    with pytest.raises(CombineError, match="already exists"):
        cm.merge(g, str(root), tmp_path / "d")
    assert (f / "Series A - Chapter 1.cbz").read_bytes() == b"someone else's"
    assert (f / "Series A - Chapter 1.1.cbz").exists()


def test_failed_verification_leaves_library_untouched(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    f = seed(root)
    before = sorted(os.listdir(f))
    g = first_group(root)

    def bad(*a, **k):
        raise CombineError("verification failed: pretend")
    monkeypatch.setattr(cm, "verify", bad)
    with pytest.raises(CombineError, match="verification failed"):
        cm.merge(g, str(root), tmp_path / "d")
    assert sorted(os.listdir(f)) == before                      # no merged file, no temp file, parts in place


def test_verify_detects_wrong_order_and_count(tmp_path):
    p = tmp_path / "x.cbz"
    write_cbz(p, "a", pages=2, info={"Number": "1", "PageCount": "2"})
    with zipfile.ZipFile(p) as z:
        crcs = [i.CRC for i in z.infolist() if i.filename.endswith(".png")]
    cm.verify(p, crcs, "1")
    with pytest.raises(CombineError, match="expected order"):
        cm.verify(p, crcs[::-1], "1")
    with pytest.raises(CombineError, match="expected 3"):
        cm.verify(p, crcs + [1], "1")
    with pytest.raises(CombineError, match="ComicInfo does not match"):
        cm.verify(p, crcs, "2")


def test_trash_failure_rolls_everything_back(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    calls = {"n": 0}

    def flaky(p, d):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return to_trash(p, d)
    with pytest.raises(CombineError, match="nothing was changed"):
        cm.merge(g, str(root), tmp_path / "d", trash=flaky)
    assert sorted(os.listdir(f)) == ["Series A - Chapter 1.1.cbz", "Series A - Chapter 1.2.cbz",
                                      "Series A - Chapter 2.cbz"]
    assert read_pages(f / "Series A - Chapter 1.1.cbz")[0][1] == b"p1-p1"      # content intact


def test_part_outside_library_is_refused(tmp_path):
    root = tmp_path / "lib"
    f = seed(root)
    g = first_group(root)
    other = tmp_path / "elsewhere"
    other.mkdir()
    with pytest.raises(CombineError, match="outside the library"):
        cm.merge(g, str(other), tmp_path / "d")
    assert (f / "Series A - Chapter 1.1.cbz").exists()


def test_derive_dest():
    assert derive_dest(["S - Chapter 4.1.cbz", "S - Chapter 4.2.cbz"]) == "S - Chapter 4.cbz"
    assert derive_dest(["weird.cbz", "weirder.cbz"]) == "weird (combined).cbz"


# ------------------------------------------------------------------ service (DB, Kavita, trash table)
async def test_apply_trash_rows_rescan_and_history(tapp, library, fake_kavita):
    seed(library.root)
    fake_kavita.series = [{"id": 11, "name": "Series A", "libraryId": 5, "folderPath": "/manga/Regular/Series A"}]
    svc: CombineService = tapp.state.combine
    out = await svc.scan()
    assert out == {"libraries": 1, "groups": 1}
    g = svc.listing()[0]
    results = await svc.apply([g.id])
    assert results[0]["ok"] and results[0]["pages"] == 5, results
    assert g.state == "done"
    assert fake_kavita.scans() == [("/api/Series/scan", {"libraryId": 5, "seriesId": 11, "forceUpdate": False})]
    async with tapp.state.sessionmaker() as s:
        rows = list((await s.execute(select(TrashItem))).scalars())
        runs = list((await s.execute(select(Run).where(Run.job == "combine"))).scalars())
    assert len(rows) == 2 and all(Path(r.trash_path).exists() for r in rows)
    assert {Path(r.original_path).name for r in rows} == {"Series A - Chapter 1.1.cbz", "Series A - Chapter 1.2.cbz"}
    assert rows[0].series_id == 11 and "combined into Series A - Chapter 1.cbz" in rows[0].reason
    assert runs[0].status == "ok" and "1 of 1" in runs[0].message


async def test_unknown_series_falls_back_to_library_scan(tapp, library, fake_kavita):
    seed(library.root)
    svc = tapp.state.combine
    await svc.scan()
    await svc.apply([svc.listing()[0].id])
    assert fake_kavita.scans() == [("/api/Library/scan", None)]


async def test_read_progress_is_carried_to_the_merged_chapter(tapp, library, fake_kavita):
    seed(library.root)
    fake_kavita.series = [{"id": 11, "name": "Series A", "libraryId": 5, "folderPath": "/manga/Regular/Series A"}]
    fake_kavita.progress[11] = [
        {"id": 1, "pages": 3, "pagesRead": 3, "files": [{"filePath": "/manga/Regular/Series A/Series A - Chapter 1.1.cbz"}]},
        {"id": 2, "pages": 2, "pagesRead": 2, "files": [{"filePath": "/manga/Regular/Series A/Series A - Chapter 1.2.cbz"}]}]
    svc = tapp.state.combine
    await svc.scan()
    await svc.apply([svc.listing()[0].id])
    async with tapp.state.sessionmaker() as s:
        carry = (await s.execute(select(Carry))).scalar_one()
    assert carry.kavita_series_id == 11 and carry.chapters_read == [
        {"new_name": "Series A - Chapter 1.cbz", "pages_read": 5, "old_pages": 5, "overwrite": False}]


async def test_failed_group_does_not_stop_the_others(tapp, library):
    seed(library.root, "A")
    seed(library.root, "B")
    svc = tapp.state.combine
    await svc.scan()
    a, b = svc.listing()
    (library.root / "A" / "A - Chapter 1.2.cbz").write_bytes(b"changed")
    results = await svc.apply([a.id, b.id])
    assert [r["ok"] for r in results] == [False, True] and "changed since the preview" in results[0]["message"]
    assert a.state == "failed" and b.state == "done"
    assert (library.root / "A" / "A - Chapter 1.1.cbz").exists()


async def test_apply_refuses_unknown_and_blocked_groups(tapp, library):
    f = library.root / "S"
    write_cbz(f / "S 1.1.cbz", "a")
    write_cbz(f / "S 1.3.cbz", "b")
    svc = tapp.state.combine
    await svc.scan()
    g = svc.listing()[0]
    res = await svc.apply([g.id, "nope"])
    assert not res[0]["ok"] and res[0]["message"].startswith("Refused") and "missing 2" in res[0]["message"]
    assert not res[1]["ok"]
    assert (f / "S 1.1.cbz").exists()


async def test_apply_waits_for_nothing_while_pipeline_runs(tapp, library):
    seed(library.root)
    svc = tapp.state.combine
    await svc.scan()
    lock = tapp.state.runner.lock_for("pipeline")
    async with lock:
        with pytest.raises(CombineBusy, match="pipeline is running"):
            await svc.apply([svc.listing()[0].id])
    assert (library.root / "Series A" / "Series A - Chapter 1.1.cbz").exists()


async def test_scan_only_lists_enabled_manga_libraries(tapp, library, tmp_path):
    from manga_manager.app.models import Library
    seed(library.root)
    novels = tmp_path / "novels"
    seed(novels)
    async with tapp.state.sessionmaker() as s, s.begin():
        s.add(Library(name="Novels", category_rule="Novels", path=str(novels), type="novel"))
        s.add(Library(name="Gone", category_rule="Gone", path=str(tmp_path / "missing"), type="manga"))
    svc = tapp.state.combine
    assert (await svc.scan())["libraries"] == 1


# ------------------------------------------------------------------ manual selection
async def test_manual_group_and_merge(tapp, library):
    f = library.root / "Odd"
    write_cbz(f / "first half.cbz", "a", pages=2)
    write_cbz(f / "second half.cbz", "b", pages=2)
    svc = tapp.state.combine
    g = await svc.manual_group(library.id, "Odd", ["first half.cbz", "second half.cbz"], "Odd - Chapter 7.cbz", "7")
    assert g.ready and g.kind == "manual" and g.total_pages == 4 and g.number == "7"
    res = await svc.apply([g.id])
    assert res[0]["ok"]
    assert [d for _, d in read_pages(f / "Odd - Chapter 7.cbz")] == [b"a-p1", b"a-p2", b"b-p1", b"b-p2"]


@pytest.mark.parametrize("rel,names,msg", [
    ("../escape", ["a.cbz", "b.cbz"], "Not a folder"),
    ("/etc", ["a.cbz", "b.cbz"], "Not a folder"),
    ("Odd", ["a.cbz"], "between 2 and"),
    ("Odd", ["a.cbz", "a.cbz"], "twice"),
    ("Odd", ["../x.cbz", "b.cbz"], "is not a .cbz file"),
    ("Odd", ["a.cbz", "missing.cbz"], "does not exist"),
    ("Odd", ["a.cbz", "b.txt"], "is not a .cbz file"),
])
async def test_manual_group_refuses_unsafe_input(tapp, library, rel, names, msg):
    f = library.root / "Odd"
    write_cbz(f / "a.cbz", "a")
    write_cbz(f / "b.cbz", "b")
    with pytest.raises(CombineError, match=msg):
        await tapp.state.combine.manual_group(library.id, rel, names)


async def test_manual_group_needs_a_number_and_free_name(tapp, library):
    f = library.root / "Odd"
    write_cbz(f / "a.cbz", "a")
    write_cbz(f / "b.cbz", "b")
    write_cbz(f / "taken.cbz", "t")
    svc = tapp.state.combine
    g = await svc.manual_group(library.id, "Odd", ["a.cbz", "b.cbz"], "x.cbz", "")
    assert not g.ready and "chapter number" in g.blocked[0]
    g = await svc.manual_group(library.id, "Odd", ["a.cbz", "b.cbz"], "taken.cbz", "2")
    assert not g.ready and "already exists" in g.blocked[0]
    g = await svc.manual_group(library.id, "Odd", ["a.cbz", "b.cbz"], "../../evil.cbz", "2")
    assert not g.ready and "plain .cbz file name" in " ".join(g.blocked)


async def test_manual_group_via_symlinked_folder_outside_library(tapp, library, tmp_path):
    outside = tmp_path / "outside"
    write_cbz(outside / "a.cbz", "a")
    write_cbz(outside / "b.cbz", "b")
    os.symlink(outside, library.root / "link")
    with pytest.raises(CombineError, match="Not a folder"):
        await tapp.state.combine.manual_group(library.id, "link", ["a.cbz", "b.cbz"], "r.cbz", "1")
