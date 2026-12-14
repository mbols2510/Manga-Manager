"""Carry Kavita read progress over when a chapter file is replaced (ported from 3.x, async).

The replacement usually has a different page count, so Kavita would show the chapter as half read. The new
chapter gets the read state of the one it replaces: fully read stays fully read, partly read is mapped by
proportion, unread is left alone. Carries are plain dicts so they can live in the `carries` table:
{new_name, pages_read, old_pages, overwrite}.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)

POLL_ATTEMPTS = 12
POLL_SECONDS = 5
Sleep = Callable[[float], Awaitable[None]]


def carry_entry(new_name: str, pages_read: int, old_pages: int, overwrite: bool = False) -> dict:
    return {"new_name": new_name, "pages_read": pages_read, "old_pages": old_pages, "overwrite": overwrite}


def _names(chapter: dict) -> set[str]:
    out = set()
    for f in chapter.get("files") or []:
        path = f.get("filePath") or f.get("path") or ""
        out.add(path.replace("\\", "/").rsplit("/", 1)[-1].lower())
    return out


def find_chapter(chapters: list[dict], file_name: str) -> dict | None:
    wanted = file_name.lower()
    return next((c for c in chapters if wanted in _names(c)), None)


async def snapshot(kavita, series_id: int, replacements: list[tuple[str, str]]) -> list[dict]:
    """Read progress of the chapters about to be replaced; `replacements` is [(old file name, new file name)].
    Never raises: a Kavita problem only means no progress is carried over."""
    try:
        chapters = await kavita.series_chapters(series_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read Kavita read progress of series %s: %s", series_id, exc)
        return []
    out = []
    for old_name, new_name in replacements:
        chapter = find_chapter(chapters, old_name)
        read = int((chapter or {}).get("pagesRead") or 0)
        if chapter and read > 0:
            out.append(carry_entry(new_name, read, int(chapter.get("pages") or 0)))
    return out


def target_page(read: int, old_pages: int, new_pages: int) -> int | None:
    """Pages to count as read in the new chapter, or None for 'mark as fully read'."""
    if new_pages <= 1:
        return None
    if old_pages > 0 and read >= old_pages:
        return None
    if old_pages > 0:
        read = round(read * new_pages / old_pages)
    return max(1, min(read, new_pages - 1))


async def wait_for_scans(kavita, sleep: Sleep, poll_interval: int = 15, timeout: int = 1800) -> None:
    """Wait until Kavita reports no running or queued scan (bounded). Returns at once when that cannot be told."""
    waited, announced = 0, False
    while waited < timeout:
        try:
            if not await kavita.is_scan_busy():
                if announced:
                    log.info("Kavita finished scanning after %ss", waited)
                return
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not read Kavita's scan state: %s", exc)
            return
        if not announced:
            log.info("Waiting for Kavita to finish scanning (at most %ss)", timeout)
            announced = True
        step = max(1, min(poll_interval, timeout - waited))
        await sleep(step)
        waited += step
    log.warning("Kavita was still scanning after %ss; carrying on anyway", timeout)


async def restore(kavita, series_id: int, library_id: int, entries: list[dict], sleep: Sleep,
                  attempts: int = POLL_ATTEMPTS, delay: int = POLL_SECONDS) -> tuple[int, list[dict]]:
    """Give the new chapters the progress of the ones they replaced. Returns (written, entries still waiting for
    Kavita to list the new chapter). Waiting for scans to finish is the caller's job (wait_for_scans)."""
    pending = list(entries)
    done = 0
    for attempt in range(attempts):
        if not pending:
            break
        if attempt:
            await sleep(delay)
        try:
            chapters = await kavita.series_chapters(series_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read chapters of Kavita series %s: %s", series_id, exc)
            continue
        for c in list(pending):
            chapter = find_chapter(chapters, c["new_name"])
            new_pages = int((chapter or {}).get("pages") or 0)
            if not chapter or new_pages <= 0:
                continue  # not scanned yet
            if c.get("overwrite") and new_pages == c["old_pages"]:
                continue  # still the old file's entry: Kavita has not rescanned it yet
            pending.remove(c)
            page = target_page(c["pages_read"], c["old_pages"], new_pages)
            current = int(chapter.get("pagesRead") or 0)
            try:
                if page is None:
                    if current != new_pages:
                        await kavita.mark_chapter_read(series_id, chapter["id"])
                        done += 1
                elif current != page:
                    await kavita.set_chapter_progress(library_id, series_id, chapter.get("volumeId") or 0,
                                                      chapter["id"], page)
                    done += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not carry read progress over to %s: %s", c["new_name"], exc)
    return done, pending
