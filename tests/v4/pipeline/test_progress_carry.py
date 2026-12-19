"""Ports of tests/test_progress_carry.py: read progress is carried over when a chapter file is replaced, now
persisted in the `carries` table and restored by the deferred follow-up."""
from sqlalchemy import select

from manga_manager.app.models import Carry
from manga_manager.app.pipeline import progress

from .conftest import FakeKavita, ks, make_cbz, sm_


def chapter(cid, name, pages, read):
    return {"id": cid, "volumeId": 3, "pages": pages, "pagesRead": read, "files": [{"filePath": "/manga/Series/" + name}]}


def replacing(env, old_pages, old_read, new_pages, fail=False):
    """Kavita lists the old chapter until the series was scanned, then the new one."""
    old = chapter(11, "Old Chapter 5.cbz", old_pages, old_read)
    new = chapter(12, "Chapter 5.cbz", new_pages, 0)

    def chapters(_sid):
        if fail:
            return None
        return [new] if env.kavita.scanned else [old]
    env.kavita.chapters_fn = chapters


async def run(env, old_pages, old_read, new_pages, fail=False):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    replacing(env, old_pages, old_read, new_pages, fail)
    await env.run_all()
    return env.kavita


async def test_fully_read_stays_fully_read(env):
    assert (await run(env, 20, 20, 24)).writes == [("read", 12)]


async def test_partial_progress_is_scaled_to_new_page_count(env):
    assert (await run(env, 20, 10, 30)).writes == [("progress", 12, 15)]


async def test_unread_is_untouched(env):
    assert (await run(env, 20, 0, 24)).writes == []


async def test_kavita_error_does_not_break_the_replace(env):
    kavita = await run(env, 20, 20, 24, fail=True)
    assert [f.name for f in (env.libs["Regular"] / "Series").iterdir()] == ["Chapter 5.cbz"]
    assert kavita.writes == []


def test_target_page_rules():
    assert progress.target_page(20, 20, 24) is None
    assert progress.target_page(10, 20, 30) == 15
    assert progress.target_page(19, 20, 10) == 9          # clamped below the last page
    assert progress.target_page(1, 100, 10) == 1          # never rounds down to unread
    assert progress.target_page(5, 0, 3) == 2             # unknown old size: clamp


class _Client:
    """Minimal async stand-in for the Kavita client."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


async def nosleep(_):
    pass


async def test_restore_gives_up_quietly_when_chapter_never_appears():
    async def chapters(sid):
        return []
    left = (await progress.restore(_Client(series_chapters=chapters), 7, 1,
                                   [progress.carry_entry("x.cbz", 5, 10)], nosleep, attempts=3))
    assert left[0] == 0 and len(left[1]) == 1       # kept for a later follow-up pass


# ---------------------------------------------------------------- wait for the scan first
async def test_wait_for_scans_polls_until_idle_then_returns():
    answers = [True, True, False]
    sleeps = []

    async def busy():
        return answers.pop(0)

    async def sleep(s):
        sleeps.append(s)
    await progress.wait_for_scans(_Client(is_scan_busy=busy), sleep, poll_interval=15, timeout=100)
    assert sleeps == [15, 15]


async def test_wait_for_scans_is_bounded_and_survives_errors():
    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    async def busy():
        return True
    await progress.wait_for_scans(_Client(is_scan_busy=busy), sleep, poll_interval=40, timeout=100)
    assert sleeps == [40, 40, 20]

    async def broken():
        raise RuntimeError("boom")
    sleeps.clear()
    await progress.wait_for_scans(_Client(is_scan_busy=broken), sleep)
    assert sleeps == []


# ---------------------------------------------------------------- same file name: overwritten in place
def overwrite(env, old_pages, old_read, new_pages):
    """The new file has the same name: Kavita keeps the chapter and its old pagesRead after the rescan."""
    old = chapter(11, "Chapter 5.cbz", old_pages, old_read)
    new = {**old, "pages": new_pages}
    env.kavita.chapters_fn = lambda _sid: [new] if env.kavita.scanned else [old]


async def run_overwrite(env, old_pages, old_read, new_pages):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    overwrite(env, old_pages, old_read, new_pages)
    await env.run_all()
    return env.kavita


async def test_overwritten_fully_read_chapter_stays_fully_read(env):
    assert (await run_overwrite(env, 20, 20, 40)).writes == [("read", 11)]


async def test_overwritten_partial_progress_is_scaled(env):
    assert (await run_overwrite(env, 20, 10, 30)).writes == [("progress", 11, 15)]


async def test_overwrite_with_the_same_page_count_changes_nothing(env):
    assert (await run_overwrite(env, 1, 1, 1)).writes == []


async def test_restore_ignores_the_stale_entry_until_the_page_count_changes():
    stale = chapter(11, "Chapter 5.cbz", 20, 20)
    fresh = {**stale, "pages": 40}
    calls, writes = [0], []

    async def chapters(sid):
        calls[0] += 1
        return [stale] if calls[0] < 3 else [fresh]

    async def mark(sid, cid):
        writes.append(("read", cid))
    k = _Client(series_chapters=chapters, mark_chapter_read=mark)
    done, left = await progress.restore(k, 7, 1, [progress.carry_entry("Chapter 5.cbz", 20, 20, overwrite=True)],
                                        nosleep)
    assert done == 1 and not left and writes == [("read", 11)] and calls[0] == 3


# ---------------------------------------------------------------- persisted carries (new in 4.0)
async def test_carry_is_persisted_before_the_move_and_marked_done_after_restore(env):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    replacing(env, 20, 20, 24)

    out = await env.run()       # no follow-up yet: the run lock is free, the carry waits in the database

    assert out["moved"] == 1 and env.kavita.writes == []
    async with env.sm() as s:
        (carry,) = (await s.execute(select(Carry))).scalars()
    assert carry.status == "pending" and carry.kavita_series_id == 7
    assert carry.chapters_read == [{"new_name": "Chapter 5.cbz", "pages_read": 20, "old_pages": 20, "overwrite": False}]

    # "restart": a fresh follow-up object (the in-memory state is gone) still finishes the job
    from manga_manager.app.pipeline.followup import FollowUp
    out = await FollowUp(env.pipe).run()
    assert out["carried"] == 1 and env.kavita.writes == [("read", 12)]
    async with env.sm() as s:
        (carry,) = (await s.execute(select(Carry))).scalars()
    assert carry.status == "done" and carry.chapters_read == [] and carry.done_at is not None


async def test_carry_stays_pending_until_kavita_lists_the_chapter(env):
    series_dir = env.libs["Regular"] / "Series"
    make_cbz(series_dir / "Old Chapter 5.cbz", "Series", "5")
    make_cbz(env.downloads / "Src (EN)" / "Series (Official)" / "Chapter 5.cbz", "Series (Official)", "5")
    env.kavita.series = [ks(7, "Series", 1, False, str(series_dir))]
    env.suwa.mangas = [sm_(1, "Series (Official)", ["Regular"], "Src")]
    env.kavita.chapters_fn = lambda _sid: [chapter(11, "Old Chapter 5.cbz", 20, 20)]     # never rescanned
    await env.run_all()
    async with env.sm() as s:
        (carry,) = (await s.execute(select(Carry))).scalars()
    assert carry.status == "pending" and carry.attempts == 1 and len(carry.chapters_read) == 1


async def test_after_scans_hook_gets_the_moved_files_and_cannot_break_the_run(env):
    seen = []

    async def hook(processed):
        seen.append([m["dst"] for p in processed for m in p.moves if m["kind"] == "move"])
        raise RuntimeError("a side job failed")
    env.pipe.hooks.after_scans = hook
    await run(env, 20, 20, 24)
    assert len(seen) == 1 and seen[0][0].endswith("Chapter 5.cbz")
    assert (await env.updates())[0].title, "the run still finished and recorded its update"
