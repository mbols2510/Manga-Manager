"""Detection of chapters split into parts, and the reasons a group is refused."""
import os
import zipfile

import pytest

from manga_manager.app.tools import combine_detect as det

from .conftest import cbz_bytes, write_cbz


def detect(root, **kw):
    return det.detect_library(str(root), library_id=1, library_name="Lib", kavita_library_id=5, **kw)


def mk(folder, names, **kw):
    for n in names:
        write_cbz(folder / n, n, **kw)


@pytest.mark.parametrize("stem,expect", [
    ("Series - Chapter 1.1", ("decimal", "1", 1, "Series - Chapter ", "")),
    ("Series - Chapter 12.2 [Src]", ("decimal", "12", 2, "Series - Chapter ", " [Src]")),
    ("Series Ch 12a", ("letter", "12", 1, "Series Ch ", "")),
    ("Series 7 Part 2", ("word", "7", 2, "Series ", "")),
    ("Series Chapter 3 pt.2", ("word", "3", 2, "Series Chapter ", "")),
    ("Series Vol 2 Chapter 4.5", ("decimal", "4", 5, "Series Vol 2 Chapter ", "")),
    ("Series v01 c003.2", ("decimal", "003", 2, "Series v01 c", "")),
    ("Series - Chapter 10", None),
    ("Series 2024.01 Chapter 3 [x] 1.5", None),     # several candidate numbers: do not guess
    ("Series 2nd Chapter 5", None),
])
def test_split_label(stem, expect):
    assert det.split_label(stem) == expect


def test_decimal_parts_grouped(tmp_path):
    folder = tmp_path / "Series A"
    mk(folder, ["Series A - Chapter 1.1.cbz", "Series A - Chapter 1.2.cbz", "Series A - Chapter 2.cbz"], pages=3)
    groups = detect(tmp_path)
    assert len(groups) == 1
    g = groups[0]
    assert g.ready and g.dest_name == "Series A - Chapter 1.cbz" and g.number == "1" and g.kind == "decimal"
    assert [p.name for p in g.parts] == ["Series A - Chapter 1.1.cbz", "Series A - Chapter 1.2.cbz"]
    assert [p.pages for p in g.parts] == [3, 3] and g.total_pages == 6 and g.series_name == "Series A"


def test_parts_sorted_numerically_not_alphabetically(tmp_path):
    folder = tmp_path / "S"
    mk(folder, [f"S - Chapter 5.{i}.cbz" for i in (10, 2, 1, 3, 4, 5, 6, 7, 8, 9)], pages=1)
    g = detect(tmp_path)[0]
    assert [p.index for p in g.parts] == list(range(1, 11)) and g.ready


def test_letter_and_word_parts(tmp_path):
    mk(tmp_path / "A", ["A Ch 3a.cbz", "A Ch 3b.cbz"])
    mk(tmp_path / "B", ["B 7 Part 1.cbz", "B 7 Part 2.cbz", "B 7 Part 3.cbz"])
    by = {g.series_name: g for g in detect(tmp_path)}
    assert by["A"].dest_name == "A Ch 3.cbz" and by["A"].ready
    assert by["B"].dest_name == "B 7.cbz" and len(by["B"].parts) == 3 and by["B"].ready


def test_lone_decimal_is_not_a_split(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.5.cbz", "S - Chapter 2.cbz", "S - Chapter 3.1.cbz"])
    assert detect(tmp_path) == []


def test_gap_in_parts_is_refused(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1.cbz", "S - Chapter 1.3.cbz"])
    g = detect(tmp_path)[0]
    assert not g.ready and "missing 2" in g.blocked[0]


def test_parts_must_start_at_one(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.2.cbz", "S - Chapter 1.3.cbz"])
    assert not detect(tmp_path)[0].ready


def test_whole_chapter_already_present_is_refused(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1.cbz", "S - Chapter 1.2.cbz", "S - Chapter 1.cbz"])
    g = detect(tmp_path)[0]
    assert not g.ready and any("already exists" in b for b in g.blocked)


def test_whole_chapter_from_other_source_is_refused(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1.cbz", "S - Chapter 1.2.cbz", "S Chapter 1 [Other].cbz"])
    g = detect(tmp_path)[0]
    assert not g.ready and any("chapter 1 already exists as S Chapter 1 [Other].cbz" in b for b in g.blocked)


def test_different_sources_are_not_mixed(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1 [A].cbz", "S - Chapter 1.2 [B].cbz"])
    assert detect(tmp_path) == []          # different name templates: not parts of one chapter


def test_two_sources_make_two_groups(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1 [A].cbz", "S - Chapter 1.2 [A].cbz",
                        "S - Chapter 1.1 [B].cbz", "S - Chapter 1.2 [B].cbz"])
    assert sorted(g.dest_name for g in detect(tmp_path)) == ["S - Chapter 1 [A].cbz", "S - Chapter 1 [B].cbz"]


def test_duplicate_part_numbers_refused(tmp_path):
    mk(tmp_path / "S", ["S - Chapter 1.1.cbz", "S - Chapter 1.01.cbz", "S - Chapter 1.2.cbz"])
    g = detect(tmp_path)[0]
    assert not g.ready and any("same part number" in b for b in g.blocked)


def test_series_mismatch_in_comicinfo_refused(tmp_path):
    f = tmp_path / "S"
    write_cbz(f / "S 1.1.cbz", "a", info={"Series": "One"})
    write_cbz(f / "S 1.2.cbz", "b", info={"Series": "Two"})
    g = detect(tmp_path)[0]
    assert not g.ready and "disagree on ComicInfo Series" in g.blocked[0]


@pytest.mark.parametrize("bad,reason", [
    (b"not a zip", "not a valid zip"),
    (cbz_bytes(extra={"../evil.png": b"x"}), "unsafe"),
    (cbz_bytes(pages=[]), "has no images"),
    (cbz_bytes(pages=[b"x"], extra={"ComicInfo.xml": b"<ComicInfo><x></ComicInfo>"}), "ComicInfo.xml is unusable"),
])
def test_bad_part_refuses_group(tmp_path, bad, reason):
    f = tmp_path / "S"
    write_cbz(f / "S 1.1.cbz", "a")
    (f / "S 1.2.cbz").write_bytes(bad)
    g = detect(tmp_path)[0]
    assert not g.ready and any(reason in b for b in g.blocked), g.blocked


def test_symlink_part_refused(tmp_path):
    f = tmp_path / "S"
    write_cbz(f / "S 1.1.cbz", "a")
    outside = write_cbz(tmp_path.parent / f"outside-{tmp_path.name}.cbz", "x")
    os.symlink(outside, f / "S 1.2.cbz")
    groups = detect(tmp_path)
    # a symlink is not even listed as a file, so the lone part is no group
    assert groups == []


def test_non_image_entries_are_noted_not_carried(tmp_path):
    f = tmp_path / "S"
    write_cbz(f / "S 1.1.cbz", "a", extra={"readme.txt": b"hi", "Thumbs.db": b"x"})
    write_cbz(f / "S 1.2.cbz", "b")
    g = detect(tmp_path)[0]
    assert g.ready and any("1 file(s) that are not images" in n for n in g.notes)


def test_nested_series_folders_and_hidden_dirs(tmp_path):
    mk(tmp_path / "S" / "Vol 1", ["S 1.1.cbz", "S 1.2.cbz"])
    mk(tmp_path / ".hidden", ["H 1.1.cbz", "H 1.2.cbz"])
    assert [g.series_name for g in detect(tmp_path)] == ["Vol 1"]


def test_too_many_pages_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(det, "MAX_PAGES", 5)
    mk(tmp_path / "S", ["S 1.1.cbz", "S 1.2.cbz"], pages=3)
    assert any("page limit" in b for b in detect(tmp_path)[0].blocked)


def test_more_parts_than_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(det, "MAX_PARTS", 2)
    mk(tmp_path / "S", ["S 1.1.cbz", "S 1.2.cbz", "S 1.3.cbz"], pages=1)
    assert any("more than 2 parts" in b for b in detect(tmp_path)[0].blocked)


def test_group_id_is_stable_and_distinct(tmp_path):
    mk(tmp_path / "S", ["S 1.1.cbz", "S 1.2.cbz"])
    mk(tmp_path / "T", ["S 1.1.cbz", "S 1.2.cbz"])
    a = detect(tmp_path)
    assert len({g.id for g in a}) == 2 and {g.id for g in a} == {g.id for g in detect(tmp_path)}
