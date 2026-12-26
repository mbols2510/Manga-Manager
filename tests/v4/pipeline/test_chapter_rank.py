"""Per-chapter ranking: official > group > unofficial, from the scanlator prefix of the file name."""
import os
import zipfile
from pathlib import Path

import pytest

from manga_manager.app.pipeline.preferred import chapter_rank, identity, make_plan

from .conftest import make_cbz


def plan_for(tmp_path, old_names, new_names, *, rank=0, ranks=None, min_page_pct=0, enabled=True):
    dest, inbox = tmp_path / "lib", tmp_path / "in"
    for n in old_names:
        make_cbz(dest / n, "Series", "5")
    labels = {make_cbz(inbox / n, "Series", "5"): "5" for n in new_names}
    dest.mkdir(exist_ok=True)
    return make_plan(enabled=enabled, extensions=(".cbz",), min_page_pct=min_page_pct, ranks=ranks or {},
                     labels=labels, destination=dest, rank=rank)


def names(pairs):
    return sorted((a.name, b.name) for a, b, _ in pairs)


def test_chapter_rank_reads_only_the_scanlator_prefix():
    assert chapter_rank("official_Ch. 5.cbz") == 2 and chapter_rank("Official_Chapter 5.cbz") == 2
    assert chapter_rank("unofficial_Ch. 5.cbz") == 0
    assert chapter_rank("mei_Chapter 5.cbz") == 1 and chapter_rank("Chapter 5.cbz") == 1
    assert chapter_rank("Chapter 5_ Official Business.cbz") == 1
    assert chapter_rank("Official Chapter 5.cbz") == 2


def test_official_replaces_unofficial_and_unofficial_is_dropped(tmp_path):
    p = plan_for(tmp_path / "a", ["unofficial_Ch. 5.cbz"], ["official_Ch. 5.cbz"])
    assert names(p.replace) == [("official_Ch. 5.cbz", "unofficial_Ch. 5.cbz")] and not p.drop
    p = plan_for(tmp_path / "b", ["official_Ch. 5.cbz"], ["unofficial_Ch. 5.cbz"])
    assert names(p.drop) == [("unofficial_Ch. 5.cbz", "official_Ch. 5.cbz")] and not p.replace


def test_equal_rank_the_newest_wins(tmp_path):
    p = plan_for(tmp_path, ["kai_Chapter 5.cbz"], ["mei_Chapter 5.cbz"])
    assert names(p.replace) == [("mei_Chapter 5.cbz", "kai_Chapter 5.cbz")]


def test_title_rank_counts_before_the_scanlator(tmp_path):
    p = plan_for(tmp_path / "a", ["official_Chapter 5.cbz"], ["unofficial_Chapter 5.cbz"], rank=2)
    assert p.replace and not p.drop
    p = plan_for(tmp_path / "b", ["unofficial_Chapter 5.cbz"], ["official_Chapter 5.cbz"],
                 ranks={"unofficial_Chapter 5.cbz": 2})
    assert p.drop and not p.replace


def test_both_versions_arriving_together_keeps_the_best(tmp_path):
    p = plan_for(tmp_path, [], ["official_Ch. 5.cbz", "unofficial_Ch. 5.cbz"])
    assert names(p.drop) == [("unofficial_Ch. 5.cbz", "official_Ch. 5.cbz")] and not p.replace


def test_the_same_chapter_under_different_names():
    assert identity("mei_Chapter 5.cbz") == identity("unofficial_Ch. 5 - The Duel.cbz") == identity("Official Chapter 5.cbz")
    assert identity("x_Vol.2 Chapter 5.cbz") == identity("y_Volume 2 Ch.005.cbz")


@pytest.mark.parametrize("one, other", [
    ("a_Ch. 5 - Part 1.cbz", "b_Ch. 5 - Part 2.cbz"), ("a_S2 Chapter 5.cbz", "b_Chapter 5.cbz"),
    ("a_Vol.1 Chapter 1.cbz", "b_Vol.2 Chapter 1.cbz"), ("Season 2_ Chapter 1.cbz", "b_Chapter 1.cbz"),
    ("Side Story_ Chapter 5.cbz", "b_Chapter 5.cbz"), ("a_Chapter 5a.cbz", "a_Chapter 5b.cbz"),
    ("a_Chapter 5 (1).cbz", "a_Chapter 5 (2).cbz"), ("a_Chapter 5 Part I.cbz", "a_Chapter 5 Part II.cbz"),
    ("a_Chapter 5 (1_2).cbz", "a_Chapter 5.cbz"), ("a_Volume 3.cbz", "a_Chapter 3.cbz"),
    ("a_Episode 30 - The Lich 2.cbz", "b_Episode 2.cbz"), ("a_Hiatus.cbz", "b_Chapter 50.cbz"),
    ("a_Chapter 50 - Hiatus notice.cbz", "b_Chapter 50.cbz")])
def test_different_content_is_never_the_same_chapter(one, other):
    a, b = identity(one), identity(other)
    assert a is None or b is None or a != b


def pages(path, n):
    with zipfile.ZipFile(path, "a") as zf:
        for i in range(n):
            zf.writestr(f"x{i:02}.jpg", b"x")
    return path


def test_a_short_file_never_pushes_out_a_full_one(tmp_path):
    dest, inbox = tmp_path / "lib", tmp_path / "in"
    pages(make_cbz(dest / "official_Ch. 5.cbz", "Series", "5"), 1)
    labels = {pages(make_cbz(inbox / "kai_Ch. 5.cbz", "Series", "5"), 40): "5"}
    p = make_plan(enabled=True, extensions=(".cbz",), min_page_pct=0, ranks={}, labels=labels, destination=dest, rank=0)
    assert p.flagged and not p.drop and not p.replace
    labels = {pages(make_cbz(inbox / "a" / "kai_Ch. 6.cbz", "Series", "6"), 40): "6",
              make_cbz(inbox / "a" / "official_Ch. 6.cbz", "Series", "6"): "6"}
    p = make_plan(enabled=True, extensions=(".cbz",), min_page_pct=0, ranks={}, labels=labels, destination=dest, rank=0)
    assert p.flagged and not p.drop


def test_an_older_download_does_not_replace_a_newer_file_of_equal_rank(tmp_path):
    dest, inbox = tmp_path / "lib", tmp_path / "in"
    old = make_cbz(inbox / "kai_Chapter 5.cbz", "Series", "5")
    os.utime(old, (1_000_000, 1_000_000))
    make_cbz(dest / "mei_Chapter 5.cbz", "Series", "5")
    p = make_plan(enabled=True, extensions=(".cbz",), min_page_pct=0, ranks={}, labels={old: "5"}, destination=dest,
                  rank=0)
    assert names(p.drop) == [("kai_Chapter 5.cbz", "mei_Chapter 5.cbz")] and not p.replace


def test_nothing_happens_when_preferred_sources_are_off(tmp_path):
    p = plan_for(tmp_path, ["unofficial_Ch. 5.cbz"], ["official_Ch. 5.cbz"], enabled=False)
    assert not p.replace and not p.drop


def test_page_share_still_protects_the_old_file(tmp_path):
    dest, inbox = tmp_path / "lib", tmp_path / "in"
    old = make_cbz(dest / "unofficial_Ch. 5.cbz", "Series", "5")
    with zipfile.ZipFile(old, "a") as zf:
        for i in range(20):
            zf.writestr(f"x{i:02}.jpg", b"x")
    labels = {make_cbz(inbox / "official_Ch. 5.cbz", "Series", "5"): "5"}
    p = make_plan(enabled=True, extensions=(".cbz",), min_page_pct=60, ranks={}, labels=labels, destination=dest, rank=0)
    assert p.flagged and not p.replace


def test_bracket_tag_in_the_name_is_official():
    from manga_manager.app.pipeline.preferred import chapter_rank
    assert chapter_rank("AkumaKira_Ch.95 _ [Official Translation].cbz") == 2
    assert chapter_rank("unofficial_Ch.95 [Official].cbz") == 0
    assert chapter_rank("Asura_Ch. 50 - An Official Debut.cbz") == 1
