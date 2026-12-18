"""Stale tab: manga in watched Suwayomi categories that have had no new chapter for months.

The same manga can sit in Suwayomi once per source (and in an "official" category next to the scanlated one), so
entries are grouped by title - through the alias table when there is one - and the newest chapter upload of ANY
entry counts. Every chapter is looked at, not only the highest number: the official version of an older chapter
is often uploaded long after the newer scanlated ones. A job stores the result in `tool_state` (namespace "stale").
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from ..categories import glob_matches
from ..clients.suwayomi import SuwayomiError
from ..models import Alias
from .kv import KV

log = logging.getLogger(__name__)
MONTH_DAYS = 30.44


def title_key(title: str) -> str:
    """Case, punctuation and spacing are not part of a manga's identity."""
    return re.sub(r"[\W_]+", " ", title.casefold()).strip()


def watched(categories: list[str], patterns) -> bool:
    return any(glob_matches(str(p), c) for p in patterns or [] for c in categories)


def find_stale(entries: list[dict], aliases: dict[str, str], patterns, months: float, now: datetime) -> list[dict]:
    """Group the library entries per manga, keep the groups with an entry in a watched category and without a chapter
    newer than `months`. `aliases` maps title_key(suwayomi_title) -> Kavita name. Oldest first."""
    groups: dict[str, dict] = {}
    for e in entries:
        key = title_key(aliases.get(title_key(e["title"])) or e["title"])
        g = groups.setdefault(key, {"name": aliases.get(title_key(e["title"])) or e["title"], "entries": []})
        g["entries"].append(e)
    limit = now - timedelta(days=months * MONTH_DAYS)
    out = []
    for g in groups.values():
        es = g["entries"]
        if not any(watched(e["categories"], patterns) for e in es):
            continue
        # fetch dates only stand in when a source gives no upload dates at all (fetch time is when Suwayomi saw it)
        last_ms = max((e["last_upload_ms"] for e in es), default=0) or max((e["last_fetch_ms"] for e in es), default=0)
        if not any(e["chapters"] for e in es):
            continue                                       # nothing ever downloaded or listed: not "stale", just empty
        last = datetime.fromtimestamp(last_ms / 1000, timezone.utc) if last_ms > 0 else None
        if last is not None and last >= limit:
            continue
        months_ago = round(((now - last).days / MONTH_DAYS), 1) if last else None
        watched_es = [e for e in es if watched(e["categories"], patterns)]
        out.append({"name": g["name"], "last": last.isoformat() if last else None, "months": months_ago,
                    "ids": sorted(e["id"] for e in es), "id": min(e["id"] for e in watched_es),
                    "categories": sorted({c for e in es for c in e["categories"]}, key=str.casefold),
                    "sources": sorted({e["source"] for e in es if e["source"]}, key=str.casefold),
                    "chapters": sum(e["chapters"] for e in es)})
    out.sort(key=lambda r: (r["last"] is not None, r["last"] or "", r["name"].casefold()))
    return out


class StaleChecker:
    def __init__(self, *, sessionmaker, suwayomi, settings):
        self.sm, self.suwayomi, self.settings = sessionmaker, suwayomi, settings
        self.kv = KV(sessionmaker, "stale")
        self.lock = asyncio.Lock()
        self.running = False

    async def result(self) -> dict:
        return await self.kv.get("result") or {"checked": None, "error": None, "series": [], "months": None}

    async def aliases(self) -> dict[str, str]:
        async with self.sm() as s:
            rows = (await s.execute(select(Alias.suwayomi_title, Alias.kavita_name))).all()
        return {title_key(t): k for t, k in rows if k}

    async def run(self) -> dict:
        if self.lock.locked():
            return {**await self.result(), "skipped": True}
        async with self.lock:
            self.running = True
            try:
                result = await self._check()
            except Exception as exc:  # noqa: BLE001 - shown on the page; the previous list stays
                log.exception("stale manga check failed")
                result = {**await self.result(), "error": str(exc)}
            finally:
                self.running = False
            await self.kv.set("result", result)
        return result

    async def _check(self) -> dict:
        if not self.suwayomi.configured:
            raise SuwayomiError("Suwayomi is not configured (SUWAYOMI_URL)")
        cfg = await self.settings.all()
        months = max(1, int(cfg["stale.months"]))
        entries = await self.suwayomi.library_activity()
        found = find_stale(entries, await self.aliases(), cfg["stale.categories"], months, datetime.now(timezone.utc))
        return {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "series": found, "months": months,
                "categories": list(cfg["stale.categories"])}

    async def due(self) -> bool:
        if not bool(await self.settings.get("stale.enabled")):
            return False
        checked = (await self.result()).get("checked")
        if not checked:
            return True
        hours = max(1, int(await self.settings.get("stale.interval_hours") or 24))
        return (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds() >= hours * 3600
