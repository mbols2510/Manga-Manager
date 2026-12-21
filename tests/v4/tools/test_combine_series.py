"""Combine series: plan (names, blocks) and apply (copy, ComicInfo, trash, cover, rollback)."""
import io
import zipfile
from pathlib import Path

import pytest

from manga_manager.app.pipeline import moves
from manga_manager.app.tools import combine_series as cs
from manga_manager.app.tools.combine_series import SeriesSource, apply_series, plan_series
from manga_manager.app.tools.combine_merge import CombineError

from ..toolkit.conftest import read_pages, write_cbz


def png(color=(200, 30, 30), size=(12, 18), fmt="PNG") -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


def comicinfo(path: Path) -> dict:
    with zipfile.ZipFile(path) as z:
        import xml.etree.ElementTree as ET
        return {c.tag: c.text for c in ET.fromstring(z.read("ComicInfo.xml"))}


@pytest.fixture
def svc(tapp):
    return tapp.app.state.combine


@pytest.fixture
async def lib_id(svc):
    return (await svc.libraries())[0].id


@pytest.fixture
def two(tapp):
    """Series A (chapters 1, 2) and B (chapter 1, 2.5 with ComicInfo)."""
    root = tapp.root
    write_cbz(root / "Alpha" / "Alpha - Chapter 1.cbz", "a1")
    write_cbz(root / "Alpha" / "Alpha - Chapter 2.cbz", "a2")
    write_cbz(root / "Beta" / "b one.cbz", "b1", info={"Number": "1", "Title": "Start"})
    write_cbz(root / "Beta" / "b two.cbz", "b2", info={"Number": "2.5"})
    return root


def srcs(a="1", b="2"):
    return [SeriesSource("Alpha", a), SeriesSource("Beta", b)]


async def test_plan_names_files_by_volume_and_chapter(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    assert plan.blocked == [] and plan.ready
    assert [(i.dest_name, i.volume, i.chapter, i.source_rel) for i in plan.items] == [
        ("Gamma Vol 01 Ch 001.cbz", "1", "1", "Alpha"), ("Gamma Vol 01 Ch 002.cbz", "1", "2", "Alpha"),
        ("Gamma Vol 02 Ch 001.cbz", "2", "1", "Beta"), ("Gamma Vol 02 Ch 002.5.cbz", "2", "2.5", "Beta")]


async def test_duplicate_volume_blocks(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs("1", "1"))
    assert not plan.ready and any("Volume 1" in b for b in plan.blocked)


async def test_target_exists_blocks(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Alpha", srcs())
    assert not plan.ready and any("already exists" in b for b in plan.blocked)


@pytest.mark.parametrize("name", ["a/b", "..", "x/../y", "a\\b", ".hidden", "", "a:b"])
async def test_target_name_with_path_characters_blocks(svc, lib_id, two, name):
    plan = await plan_series(svc, lib_id, name, srcs())
    assert not plan.ready and plan.blocked


async def test_fewer_than_two_series_blocks(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", [SeriesSource("Alpha", "1")])
    assert not plan.ready and any("at least two" in b for b in plan.blocked)


async def test_traversal_and_bad_volume_block(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", [SeriesSource("../etc", "1"), SeriesSource("Beta", "x")])
    assert not plan.ready and len(plan.blocked) >= 2


async def test_non_cbz_series_blocks(svc, lib_id, two):
    (two / "Beta" / "extra.epub").write_bytes(b"x")
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    assert not plan.ready and any("non-CBZ" in b for b in plan.blocked)


async def test_collision_inside_one_series_blocks(svc, lib_id, two):
    write_cbz(two / "Alpha" / "Alpha - Chapter 1 copy.cbz", "dup", info={"Number": "1"})
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    assert not plan.ready and any("would both become" in b for b in plan.blocked)


async def test_apply_creates_folder_moves_files_writes_comicinfo(svc, lib_id, two, tapp):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, png(), "png")
    assert res["ok"], res
    new = two / "Gamma"
    assert sorted(p.name for p in new.glob("*.cbz")) == [i.dest_name for i in plan.items]
    assert {"Series", "Number", "Volume"} <= set(comicinfo(new / "Gamma Vol 02 Ch 002.5.cbz"))
    info = comicinfo(new / "Gamma Vol 02 Ch 001.cbz")
    assert (info["Series"], info["Volume"], info["Number"], info["Title"]) == ("Gamma", "2", "1", "Start")
    assert [d for _, d in read_pages(new / "Gamma Vol 01 Ch 002.cbz")] == [b"a2-p1", b"a2-p2"]
    assert not list((two / "Alpha").glob("*.cbz")) and not list((two / "Beta").glob("*.cbz"))
    trashed = list((tapp.data / "trash").rglob("*.cbz"))
    assert len(trashed) == 4
    assert (new / "cover.png").exists()


async def test_apply_requires_cover(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, None, "", None)
    assert not res["ok"] and "cover" in res["message"].lower()
    assert not (two / "Gamma").exists() and len(list((two / "Alpha").glob("*.cbz"))) == 2


async def test_apply_with_uploaded_cover_writes_cover_file(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, png(fmt="JPEG"), "jpg")
    assert res["ok"] and (two / "Gamma" / "cover.jpg").exists()


async def test_apply_with_cover_from_source(svc, lib_id, two):
    (two / "Beta" / "cover.png").write_bytes(png((1, 2, 3)))
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, None, "", "Beta/cover.png")
    assert res["ok"] and (two / "Gamma" / "cover.png").read_bytes() == png((1, 2, 3))


async def test_cover_from_outside_sources_refused(svc, lib_id, two):
    (two / "Other").mkdir()
    (two / "Other" / "cover.png").write_bytes(png())
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    for bad in ("Other/cover.png", "../x.png", "Beta/../Other/cover.png"):
        res = await apply_series(svc, plan, None, "", bad)
        assert not res["ok"], bad
    assert not (two / "Gamma").exists()


async def test_non_image_cover_refused(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, b"not an image at all", "png")
    assert not res["ok"] and "image" in res["message"]
    assert not (two / "Gamma").exists()


async def test_huge_cover_refused(svc, lib_id, two, monkeypatch):
    monkeypatch.setattr(cs, "MAX_COVER_BYTES", 100)
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, png(size=(200, 200)), "png")
    assert not res["ok"] and "larger" in res["message"]


async def test_apply_rolls_back_on_trash_failure(svc, lib_id, two, monkeypatch):
    calls = []
    real = cs.to_trash

    def flaky(src, data_dir, **kw):
        calls.append(src)
        if len(calls) == 3:
            raise OSError("disk full")
        return real(src, data_dir, **kw)
    monkeypatch.setattr(cs, "to_trash", flaky)
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    res = await apply_series(svc, plan, png(), "png")
    assert not res["ok"] and "nothing was changed" in res["message"]
    assert not (two / "Gamma").exists()
    assert len(list((two / "Alpha").glob("*.cbz"))) == 2 and len(list((two / "Beta").glob("*.cbz"))) == 2


async def test_apply_rolls_back_on_broken_source(svc, lib_id, two):
    plan = await plan_series(svc, lib_id, "Gamma", srcs())
    (two / "Beta" / "b two.cbz").write_bytes(b"not a zip")
    res = await apply_series(svc, plan, png(), "png")
    assert not res["ok"]
    assert not (two / "Gamma").exists() and len(list((two / "Alpha").glob("*.cbz"))) == 2


async def test_one_shot_without_a_number_is_chapter_one(svc, lib_id, tapp):
    write_cbz(tapp.root / "Solo A" / "group, someone_Chapter.cbz", "s1")
    write_cbz(tapp.root / "Solo B" / "someone_Chapter.cbz", "s2")
    plan = await plan_series(svc, lib_id, "Gamma", [SeriesSource("Solo A", "1"), SeriesSource("Solo B", "2")])
    assert plan.blocked == [] and [(i.dest_name, i.chapter) for i in plan.items] == [
        ("Gamma Vol 01 Ch 001.cbz", "1"), ("Gamma Vol 02 Ch 001.cbz", "1")]


async def test_several_unnumbered_files_still_block(svc, lib_id, tapp):
    write_cbz(tapp.root / "Many" / "x_Chapter.cbz", "m1")
    write_cbz(tapp.root / "Many" / "y_Chapter.cbz", "m2")
    write_cbz(tapp.root / "Solo A" / "z_Chapter.cbz", "s1")
    plan = await plan_series(svc, lib_id, "Gamma", [SeriesSource("Many", "1"), SeriesSource("Solo A", "2")])
    assert not plan.ready and any("no chapter number found" in b for b in plan.blocked)
