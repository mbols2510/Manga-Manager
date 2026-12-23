"""Per-chapter ranking: official > group > unofficial, from the scanlator prefix of the file name."""
from pathlib import Path

from manga_manager.app.pipeline.preferred import chapter_rank, make_plan, variant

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


def test_parts_and_extras_are_different_chapters(tmp_path):
    assert variant("official_Ch. 5 - Part 1.cbz") != variant("official_Ch. 5 - Part 2.cbz")
    assert variant("official_S2 Chapter 5.cbz") != variant("official_Chapter 5.cbz")
    assert variant("mei_Chapter 5.cbz") == variant("unofficial_Ch. 5.cbz")
    p = plan_for(tmp_path, ["official_Ch. 5 - Part 1.cbz"], ["official_Ch. 5 - Part 2.cbz"])
    assert not p.replace and not p.drop


def test_nothing_happens_when_preferred_sources_are_off(tmp_path):
    p = plan_for(tmp_path, ["unofficial_Ch. 5.cbz"], ["official_Ch. 5.cbz"], enabled=False)
    assert not p.replace and not p.drop


def test_page_share_still_protects_the_old_file(tmp_path):
    dest, inbox = tmp_path / "lib", tmp_path / "in"
    old = make_cbz(dest / "unofficial_Ch. 5.cbz", "Series", "5")
    import zipfile
    with zipfile.ZipFile(old, "a") as zf:
        for i in range(20):
            zf.writestr(f"x{i:02}.jpg", b"x")
    labels = {make_cbz(inbox / "official_Ch. 5.cbz", "Series", "5"): "5"}
    p = make_plan(enabled=True, extensions=(".cbz",), min_page_pct=60, ranks={}, labels=labels, destination=dest, rank=0)
    assert p.flagged and not p.replace
