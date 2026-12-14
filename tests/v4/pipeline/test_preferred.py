"""Ports of tests/test_preferred.py: official / uncensored chapters replace the same chapter from a normal source."""
import zipfile
from pathlib import Path

from sqlalchemy import select

from manga_manager.app.models import Alias, ChapterSource, TrashItem
from manga_manager.app.pipeline import services
from manga_manager.app.pipeline.preferred import RANK_LABELS, detect_rank

from .conftest import ks, make_cbz, sm_


def add_pages(path: Path, n: int):
    with zipfile.ZipFile(path, "a") as zf:
        for i in range(n):
            zf.writestr(f"p{i:03}.jpg", b"x")


async def ranks(env, series_dir):
    return await env.pipe.store.source_ranks(str(series_dir))


async def trash(env):
    async with env.sm() as s:
        return list((await s.execute(select(TrashItem))).scalars())


def setup_series(env):
    series_dir = env.libs["Regular"] / "Series"
    env.kavita.series = [ks(7, "Series", 1, False, r"\\nas\Regular\Series")]
    return series_dir


def test_detect_rank():
    assert detect_rank("Governess (Official)") == 1
    assert detect_rank("Governess [Uncensored]") == 2
    assert detect_rank("Governess (Official Uncensored)") == 3
    assert detect_rank("Unofficial Guide") == 0 and detect_rank("Plain title") == 0
    assert set(RANK_LABELS) == {0, 1, 2, 3}


async def test_official_replaces_the_same_chapter_and_old_file_goes_to_trash(env):
    series_dir = setup_series(env)
    make_cbz(series_dir / "Old Group Chapter 5.cbz", "Series", "5")
    make_cbz(series_dir / "Old Group Chapter 4.cbz", "Series", "4")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 6.cbz", "Series (Official)", "6")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]

    await env.run()

    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz", "Chapter 6.cbz", "Old Group Chapter 4.cbz"]
    (u,) = await env.updates()
    assert u.replaced == ["5"] and u.duplicates == [] and sorted(u.chapters) == ["5", "6"]
    (item,) = await trash(env)
    assert item.original_path.endswith("Old Group Chapter 5.cbz") and Path(item.trash_path).exists()
    assert (await ranks(env, series_dir))["Chapter 5.cbz"] == 1
    assert ("scan_series", 1, 7) in env.kavita.calls


async def test_old_chapter_stays_until_the_new_one_landed(env, monkeypatch):
    """If the move fails, the old chapter must still be in the library (never delete first)."""
    series_dir = setup_series(env)
    old = make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    from manga_manager.app.pipeline import engine

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(engine, "atomic_move", boom)

    out = await env.run()

    assert out["moved"] == 0 and out["errors"] and old.exists()
    assert await trash(env) == []


async def test_normal_source_cannot_add_a_chapter_the_official_one_has(env):
    series_dir = setup_series(env)
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src"), sm_(2, "Series", ["Regular"], "Other")]
    await env.run()
    make_cbz(env.downloads / "Other (EN)" / "Series" / "Other Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Other (EN)" / "Series" / "Other Chapter 6.cbz", "Series", "6")
    await env.run()
    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz", "Other Chapter 6.cbz"]
    assert any("Other Chapter 5" in t.trash_path for t in await trash(env))


async def test_every_chapter_dropped_trashes_them_and_cleans_up(env):
    series_dir = setup_series(env)
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src"), sm_(2, "Series", ["Regular"], "Other")]
    await env.run()
    make_cbz(env.downloads / "Other (EN)" / "Series" / "Other Chapter 5.cbz", "Series", "5")
    out = await env.run()
    assert out["moved"] == 0 and any("higher-ranked" in s for s in out["skipped"])
    assert not (env.downloads / "Other (EN)" / "Series").exists()
    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz"]


async def test_far_fewer_pages_keeps_both_files(env):
    series_dir = setup_series(env)
    old = make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    add_pages(old, 20)
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    await env.run()
    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz", "Old Chapter 5.cbz"]
    (u,) = await env.updates()
    assert u.duplicates == ["5"] and u.replaced == [] and await trash(env) == []


async def test_alias_source_type_marks_oddly_named_titles(env):
    series_dir = setup_series(env)
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Totally Different Name" / "Chapter 5.cbz", "Totally Different Name", "5")
    async with env.sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Totally Different Name", kavita_name="Series", rank=1))
    env.suwa.mangas = [sm_(3, "Totally Different Name", ["Regular"], "Src")]
    await env.run()
    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz"]


async def test_preview_lists_what_would_be_replaced(env):
    series_dir = setup_series(env)
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    out = await services.preview_preferred(env.pipe, "Series (Official)")
    assert out["rank"] == 1 and out["folders"][0]["replace"] == 1 and out["folders"][0]["replace_chapters"] == ["5"]
    assert (series_dir / "Old Chapter 5.cbz").exists(), "a preview changes nothing"
    assert (await services.preview_preferred(env.pipe, "Plain"))["folders"] == []


async def test_move_chapters_into_the_alias_series_replaces_the_lower_ranked_chapter(env):
    """Setting an alias on an official title and moving its chapters into the series must replace the same chapter
    from the old source, not leave both for the Doubles tab."""
    series_dir = env.libs["Regular"] / "Kavita Series"
    own_dir = env.libs["Regular"] / "Series (Official)"
    make_cbz(series_dir / "Old Group Chapter 5.cbz", "Kavita Series", "5")
    make_cbz(series_dir / "Old Group Chapter 4.cbz", "Kavita Series", "4")
    make_cbz(own_dir / "Chapter 5.cbz", "Series (Official)", "5")
    make_cbz(own_dir / "Chapter 6.cbz", "Series (Official)", "6")
    async with env.sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Series (Official)", kavita_name="Kavita Series", rank=1))
    env.kavita.series = [ks(7, "Kavita Series", 1, True, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]

    preview = await services.reprocess_alias(env.pipe, "Series (Official)")
    assert preview["moves"][0]["replaced"] == 1 and (series_dir / "Old Group Chapter 5.cbz").exists()

    out = await services.reprocess_alias(env.pipe, "Series (Official)", apply=True)

    assert out["applied"]
    assert sorted(f.name for f in series_dir.iterdir()) == ["Chapter 5.cbz", "Chapter 6.cbz", "Old Group Chapter 4.cbz"]
    (item,) = await trash(env)
    assert item.original_path.endswith("Old Group Chapter 5.cbz") and Path(item.trash_path).exists()
    r = await ranks(env, series_dir)
    assert r["Chapter 5.cbz"] == 1 and r["Chapter 6.cbz"] == 1
    assert ("scan_library", 1) in env.kavita.calls
    assert not own_dir.exists()
