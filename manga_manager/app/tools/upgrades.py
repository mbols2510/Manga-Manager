"""Official upgrades: queue the download of a chapter's official version, for sources where that appears later.

Some sources (MangaFire) first list a chapter as `unofficial` and flip or add the `official` version weeks later.
With Suwayomi's "Ignore re-uploaded chapters" ON, that later version is never downloaded; with it OFF, an extension
update makes Suwayomi download every chapter of every manga of the source again. This tool keeps the setting ON and
asks Suwayomi to download only the chapters that BECAME official after we last looked.

Safety, because a wrong guess means hundreds of downloads:
- the first time a manga is seen it is only recorded (a snapshot of every chapter and its tag): nothing is queued;
- a series added to the Suwayomi library less than `upgrade.grace_days` ago is still downloading its chapters, so its
  snapshot keeps absorbing whatever Suwayomi lists and it never double-downloads. Older series have no such wait;
- a chapter qualifies only when it is official now AND it was not official in the snapshot AND (it was in the snapshot
  as unofficial, or its number had an unofficial entry). Official chapters that were never unofficial are left to
  Suwayomi's normal download rules;
- at most `upgrade.max_per_run` chapters are queued per run; the rest wait for the next run;
- a manga with chapters still in Suwayomi's download queue is skipped this run.
The restorable replacement of the unofficial file is done by the normal pipeline (Doubles: keeps the official file).
State is stored in `tool_state` (namespace "upgrade").
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from ..categories import glob_matches
from ..clients.suwayomi import SuwayomiError
from .kv import KV, audit

log = logging.getLogger(__name__)


_TAG = re.compile(r"\[\s*official\b", re.I)     # "[Official Translation]"; the plain word in a chapter title is nothing
RULES = 2


def is_official(scanlator: str | None, name: str | None = "") -> bool:
    s = (scanlator or "").strip().casefold()
    if "unofficial" in s:
        return False
    return "official" in s or bool(_TAG.search(name or ""))


def is_unofficial(scanlator: str | None) -> bool:
    return "unofficial" in (scanlator or "").casefold()


def source_selected(source: str, patterns) -> bool:
    return any(glob_matches(str(p), source) for p in patterns or [] if str(p).strip())


def _num(n: float) -> str:
    return str(float(n))


def find_upgrades(entries: list[dict], state: dict, now: datetime, grace_days: float, cap: int,
                  busy: set[int] | None = None) -> tuple[list[dict], dict]:
    """entries: [{id, title, source, added (epoch seconds in the library, 0 unknown), chapters: [{id, number, scanlator, downloaded}]}].
    state: {str(manga_id): {"seen": iso, "known": [chapter ids], "off": [official chapter ids], "un": [numbers]}}.
    -> (candidates [{manga_id, title, chapter_id, number, redownload}], new_state). At most `cap` candidates; the
    ones over the cap are not absorbed, so they come back next run."""
    busy = busy or set()
    new_state = {k: dict(v) for k, v in state.items()}
    found: list[dict] = []
    deferred: dict[str, set[int]] = {}
    for e in entries:
        key = str(e["id"])
        ch = e["chapters"]
        cur_ids = {c["id"] for c in ch}
        cur_off = {c["id"] for c in ch if is_official(c["scanlator"], c.get("name"))}
        cur_un = {_num(c["number"]) for c in ch if c["id"] not in cur_off}     # numbers with a non-official chapter
        cur_offn = {_num(c["number"]) for c in ch if c["id"] in cur_off}
        prev = state.get(key)
        added = e.get("added") or 0
        in_grace = added > 0 and now.timestamp() - added < timedelta(days=grace_days).total_seconds()
        if prev is None or in_grace:
            new_state[key] = {"seen": prev["seen"] if prev else now.isoformat(), "known": sorted(cur_ids),
                              "off": sorted(cur_off), "un": sorted(cur_un | set(prev["un"] if prev else [])),
                              "offn": sorted(cur_offn), "rules": RULES}
            continue
        known, off, un = set(prev["known"]), set(prev["off"]), set(prev["un"])
        if prev.get("rules") != RULES:   # state from before name tags counted: record those, never queue them
            off |= {c["id"] for c in ch if c["id"] in known and c["id"] in cur_off and not is_official(c["scanlator"])}
        offn = set(prev.get("offn") or []) | {_num(c["number"]) for c in ch if c["id"] in off}
        mine = []
        for c in ch:
            if c["id"] not in cur_off or c["id"] in off or c["number"] <= 0:
                continue
            flipped = c["id"] in known                      # the same chapter row, tag changed to official
            # or a new official row next to a non-official one, unless that number already had an official chapter
            n = _num(c["number"])
            if flipped or (n not in offn and n in un | cur_un):
                mine.append({"manga_id": e["id"], "title": e["title"], "chapter_id": c["id"], "number": c["number"],
                             "redownload": bool(c["downloaded"]) and flipped})
        if e["id"] in busy and mine:
            deferred[key] = {m["chapter_id"] for m in mine}  # still downloading something: look again next run
            mine = []
        room = max(0, cap - len(found))
        take, later = mine[:room], mine[room:]
        found.extend(take)
        if later:
            deferred.setdefault(key, set()).update(m["chapter_id"] for m in later)
        skip = deferred.get(key, set())
        new_state[key] = {"seen": prev["seen"], "known": sorted((known | cur_ids) - skip),
                          "off": sorted((off | cur_off) - skip), "un": sorted(un | cur_un),
                          "offn": sorted(offn | {_num(c["number"]) for c in ch if c["id"] in cur_off - skip}),
                          "rules": RULES}
    return found, new_state


class Upgrader:
    def __init__(self, *, sessionmaker, suwayomi, settings):
        self.sm, self.suwayomi, self.settings = sessionmaker, suwayomi, settings
        self.kv = KV(sessionmaker, "upgrade")
        self.lock = asyncio.Lock()
        self.running = False

    async def result(self, dry: bool = False) -> dict:
        """The last real run, or (dry) the last preview."""
        return await self.kv.get("preview" if dry else "result") or {
            "checked": None, "error": None, "dry": dry, "found": [], "tracked": 0, "sources": []}

    async def run(self, dry: bool = False) -> dict:
        """dry: only report what a real run would queue (no state change, no download)."""
        if self.lock.locked():
            return {**await self.result(dry), "skipped": True}
        async with self.lock:
            self.running = True
            try:
                result = await self._run(dry)
            except Exception as exc:  # noqa: BLE001 - shown on the page; the previous result stays
                log.exception("official upgrade check failed")
                result = {**await self.result(dry), "error": str(exc)}
            finally:
                self.running = False
            await self.kv.set("preview" if dry else "result", result)
        return result

    async def _run(self, dry: bool) -> dict:
        if not self.suwayomi.configured:
            raise SuwayomiError("Suwayomi is not configured (SUWAYOMI_URL)")
        cfg = await self.settings.all()
        patterns = list(cfg["upgrade.sources"])
        lib = await self.suwayomi.library()
        ids = sorted(m["id"] for m in lib if source_selected(m["source"], patterns))
        added = {m["id"]: m.get("added", 0) for m in lib}
        entries = await self.suwayomi.library_chapters(ids) if ids else []
        entries = [{**e, "added": added.get(e["id"], 0)} for e in entries]
        busy = {int((q.get("manga") or {}).get("id")) for q in await self.suwayomi.download_queue()
                if (q.get("manga") or {}).get("id") is not None}
        state = await self.kv.get("state") or {}
        found, new_state = find_upgrades(entries, state, datetime.now(timezone.utc), float(cfg["upgrade.grace_days"]),
                                         max(0, int(cfg["upgrade.max_per_run"])), busy)
        if not dry:
            if found:
                gone = [c["chapter_id"] for c in found if c["redownload"]]
                if gone:
                    await self.suwayomi.delete_downloads(gone)
                await self.suwayomi.enqueue_downloads([c["chapter_id"] for c in found])
            await self.kv.set("state", {k: v for k, v in new_state.items() if int(k) in set(ids)})
            for c in found:
                await audit(self.sm, "system", "upgrade.queue", c["title"], {"chapter": c["number"], "id": c["chapter_id"]})
            if found:
                log.info("Queued %d official chapter download(s)", len(found))
        return {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "dry": dry, "found": found,
                "tracked": len(entries), "sources": patterns}

    async def due(self) -> bool:
        if not bool(await self.settings.get("upgrade.enabled")):
            return False
        checked = (await self.result()).get("checked")
        if not checked:
            return True
        hours = max(1, int(await self.settings.get("upgrade.interval_hours") or 6))
        return (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds() >= hours * 3600
