"""Missing tab: Kavita manga series whose whole chapter numbers have gaps.

A job scans the mapped manga libraries and caches the result in `tool_state` (namespace "miss"); the page only
reads the cache. Ported from 3.x tools/missing_chapters.py (find_missing / to_ranges are unchanged).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from ..clients.kavita import KavitaError
from ..models import Library
from .doubles import digest_due, iso_week, truncate_lines
from .kv import KV, audit
from .settings import int_ids

log = logging.getLogger(__name__)
CONCURRENCY = 6
MANY_THRESHOLD = 10             # series with gaps that bumps the digest to "warning" priority


def snapshot_keys(series: list[dict]) -> list[str]:
    """One key per missing run of a series, to tell what is new since the last digest."""
    return sorted(f"{s['id']}:{a}-{b}" for s in series for a, b in s.get("missing", []))


def build_digest(series: list[dict], previous_snapshot: list[str] | None, dashboard_url: str = "") -> dict:
    """Format the weekly ntfy digest of missing chapters. Pure: title, message, tags, priority and actions."""
    series = sorted(series, key=lambda s: (-s.get("count", 0), (s.get("name") or "").casefold()))
    total = sum(s.get("count", 0) for s in series)
    current = set(snapshot_keys(series))
    delta = ""
    if previous_snapshot is not None:
        prev = set(previous_snapshot)
        added, fixed = len(current - prev), len(prev - current)
        delta = "No change since last week" if not (added or fixed) else f"+{added} new · −{fixed} filled since last week"
    if not series:
        title, tags, priority = "✅ Missing chapters · none", ["white_check_mark"], 2
        message = "No gaps in any series. Every whole chapter is there."
        if delta:
            message += f"\n\n{delta}"
    else:
        count = len(series)
        title = f"🕳️ Weekly missing chapters · {count} series"
        header = f"**{count} series · {total} chapter{'s' if total != 1 else ''}** missing\n"
        if delta:
            header += f"\n{delta}\n"
        header += "\n"
        lines = [f"- {s.get('name')} · ch {ranges_text(s['missing'])}" for s in series]
        message = truncate_lines(header, lines, "…and {n} more series")
        tags, priority = (["warning"], 4) if count >= MANY_THRESHOLD else (["books"], 3)
    base = (dashboard_url or "").rstrip("/")
    actions = [{"action": "view", "label": "Open dashboard", "url": f"{base}/tools/missing"}] if base else []
    return {"title": title, "message": message, "tags": tags, "priority": priority, "actions": actions}


def find_missing(chapters: list[dict]) -> list[int]:
    """Whole chapter numbers absent between the lowest and highest one.

    Decimals (20.1) and chapter 0 are ignored, volume-only (-100000) and special chapters are skipped, and a file
    covering a range (minNumber..maxNumber) counts for every number in it.
    """
    have: set[int] = set()
    for c in chapters:
        lo, hi = c.get("minNumber"), c.get("maxNumber")
        if c.get("isSpecial") or lo is None or lo < 0 or lo != int(lo):
            continue
        # chapter 0 is a prologue: it never starts the run (0 then 100.. is not 99 missing chapters)
        have.update(range(max(int(lo), 1), int(hi if hi is not None else lo) + 1))
    return [n for n in range(min(have), max(have) + 1) if n not in have] if have else []


def to_ranges(nums: list[int]) -> list[list[int]]:
    """[3, 7, 8, 9] -> [[3, 3], [7, 9]] (input sorted)."""
    out: list[list[int]] = []
    for n in nums:
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def ranges_text(ranges: list[list[int]]) -> str:
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in ranges)


class Checker:
    def __init__(self, *, sessionmaker, kavita, settings, outbox=None, on_outbox=None):
        self.sm, self.kavita, self.settings = sessionmaker, kavita, settings
        self.outbox, self.on_outbox = outbox, on_outbox
        self.kv = KV(sessionmaker, "miss")
        self.lock = asyncio.Lock()          # one check at a time
        self.ignore_lock = asyncio.Lock()
        self.running = False

    async def result(self) -> dict:
        return await self.kv.get("result") or {"checked": None, "error": None, "series": []}

    async def ignored(self) -> set[int]:
        return {int(i) for i in await self.kv.get("ignored") or []}

    async def ignore(self, sid: int) -> list[int]:
        return await self.kv.update("ignored", lambda cur: sorted({*(cur or []), sid}), [])

    async def unignore(self, sid: int) -> list[int]:
        return await self.kv.update("ignored", lambda cur: sorted(set(cur or []) - {sid}), [])

    async def open_count(self) -> int:
        ignored = await self.ignored()
        return sum(1 for s in (await self.result())["series"] if s["id"] not in ignored)

    async def library_ids(self) -> set[int]:
        """Kavita library ids to check: `miss.library_ids`, else every enabled manga library of the libraries table."""
        explicit = set(int_ids(await self.settings.get("miss.library_ids")))
        if explicit:
            return explicit
        async with self.sm() as s:
            return {r for r in (await s.execute(select(Library.kavita_library_id).where(
                Library.enabled.is_(True), Library.type == "manga", Library.kavita_library_id.is_not(None)))).scalars()}

    async def run(self) -> dict:
        """One check. Returns the stored result ({checked, error, series}); on failure the previous series stay."""
        if self.lock.locked():
            return {**await self.result(), "skipped": True}
        async with self.lock:
            self.running = True
            try:
                result = await self._check()
            except Exception as exc:  # noqa: BLE001 - shown on the page; the previous result stays
                log.exception("missing chapters check failed")
                result = {**await self.result(), "error": str(exc)}
            finally:
                self.running = False
            await self.kv.set("result", result)
        return result

    async def _check(self) -> dict:
        if not self.kavita.configured:
            raise KavitaError("Kavita is not configured (KAVITA_URL / KAVITA_API_KEY)")
        wanted = await self.library_ids()
        if not wanted:
            raise KavitaError("No manga library is mapped yet (Libraries page), so there is nothing to check.")
        everything = await self.kavita.all_series()
        todo = [s for s in everything if s.get("libraryId") in wanted]
        previous = {s["id"]: s for s in (await self.result())["series"]}
        failed: list[int] = []
        sem = asyncio.Semaphore(CONCURRENCY)

        async def check(s):
            sid = s["id"]
            try:
                async with sem:
                    chapters = await self.kavita.series_chapters(sid)
                nums = find_missing(chapters)
            except Exception as exc:  # noqa: BLE001 - one bad series (even a cut-off JSON body) must not stop the run
                log.warning("chapters of %s failed: %s", sid, exc)
                failed.append(sid)
                return previous.get(sid)       # a hiccup must not make a series flicker out of the list
            return {"id": sid, "name": s.get("name") or "", "library_id": s.get("libraryId"),
                    "missing": to_ranges(nums), "count": len(nums)} if nums else None

        found = [r for r in await asyncio.gather(*(check(s) for s in todo)) if r]
        if todo and len(failed) == len(todo):
            raise KavitaError("Kavita returned no chapters for any series")
        found.sort(key=lambda r: (-r["count"], r["name"].casefold()))
        # forget ignores of series Kavita no longer has
        keep = {s["id"] for s in everything}
        await self.kv.update("ignored", lambda cur: sorted(set(cur or []) & keep), [])
        return {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "series": found}

    async def due(self) -> bool:
        if not bool(await self.settings.get("miss.enabled")):
            return False
        checked = (await self.result()).get("checked")
        if not checked:
            return True
        hours = max(1, int(await self.settings.get("miss.interval_hours") or 6))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(checked)
        return age.total_seconds() >= hours * 3600

    # -- weekly digest (same schedule logic as the doubles digest) ------------------------------
    async def meta(self) -> dict:
        return await self.kv.get("meta", {}) or {}

    async def open_series(self) -> list[dict]:
        ignored = await self.ignored()
        return [s for s in (await self.result())["series"] if s["id"] not in ignored]

    async def send_digest(self, force: bool = False) -> dict:
        """Queue the digest. `force` (a test) ignores the 'nothing missing' rule, delivers right away and leaves the
        week and snapshot alone."""
        if self.outbox is None:
            return {"queued": False, "reason": "notifications are not available"}
        cfg = await self.settings.all()
        series = await self.open_series()
        if not series and not (force or cfg["miss.notify_always"]):
            return {"queued": False, "reason": "nothing missing and 'also send when nothing is missing' is off"}
        meta = await self.meta()
        digest = build_digest(series, meta.get("lastDigestSnapshot"), cfg["notify.dashboard_url"])
        base = cfg["notify.dashboard_url"].rstrip("/")
        message = {**digest, "click": f"{base}/tools/missing" if base else ""}
        topic = cfg["miss.topic"] or cfg["dc.topic"] or "Double_Chapters"
        oid = await self.outbox.enqueue_raw(channel="ntfy", target=topic, message=message)
        if oid is None:
            return {"queued": False, "reason": "no ntfy server is set (Settings, Notifications)"}
        await audit(self.sm, "system", "missing.digest", digest["title"], {"forced": force})
        if force:
            out = await self.outbox.deliver_due()
            return {"queued": True, "sent": out["sent"] > 0}
        if self.on_outbox:
            self.on_outbox()
        return {"queued": True}

    async def notify_tick(self) -> dict:
        """Frequent check: send this week's digest once it is due and a check has finished."""
        cfg = await self.settings.all()
        if not (cfg["miss.notify_enabled"] and cfg["notify.ntfy_url"]):
            return {"idle": True, "message": "digest is off or ntfy is not set"}
        meta, now = await self.meta(), datetime.now().astimezone()
        if not (digest_due(now, int(cfg["miss.notify_weekday"]), int(cfg["miss.notify_hour"]), meta.get("lastDigestWeek"))
                and (await self.result()).get("checked") and not self.running):
            return {"idle": True, "message": "not due"}
        sent = await self.send_digest()
        snap = snapshot_keys(await self.open_series())
        await self.kv.update("meta", lambda m: {**(m or {}), "lastDigestWeek": iso_week(now), "lastDigestSnapshot": snap}, {})
        log.info("Weekly missing-chapters digest handled for %s", iso_week(now))
        return {"message": f"digest for {iso_week(now)}: " + ("queued" if sent.get("queued") else sent.get("reason", "skipped"))}
