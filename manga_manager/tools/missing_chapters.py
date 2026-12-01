"""Missing tab: lists Kavita manga series whose whole chapter numbers have gaps (issue #16).

A background job scans Kavita and caches the result in kv namespace "miss"; the page only reads the cache.
"""
from __future__ import annotations


def find_missing(chapters: list[dict]) -> list[int]:
    """Whole chapter numbers absent between the lowest and highest one, from KavitaClient.series_chapters().

    Decimals (20.1) and chapter 0 are ignored, volume-only (-100000) and special chapters are skipped,
    and a file covering a range (minNumber..maxNumber) counts for every number in it.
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


# ----------------------------------------------------------------------------- tool
import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Response, jsonify, render_template, request, session

from .. import __version__
from ..image_cache import ImageBusy, ImageCache
from ..kavita import KavitaClient, KavitaError
from ..settings import Setting, register
from .collections import parse_ids

log = logging.getLogger(__name__)

NS = "miss"
MANGA_LIBRARY_TYPE = 0

register(
    Setting("miss.enabled", "Run on schedule", "Missing chapters", "bool", "MISS_ENABLED", True),
    Setting("miss.interval_hours", "Check every (hours)", "Missing chapters", "int", "MISS_INTERVAL_HOURS", 6),
    Setting("miss.library_ids", "Libraries to check", "Missing chapters", "text", "MISS_LIBRARY_IDS", "",
            hint="Kavita library ids, comma separated; empty = every Manga-type library"),
)


class Checker:
    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.Lock()
        self.ignore_lock = threading.Lock()
        self.state = {"running": False}
        self.covers = ImageCache(Path(ctx.cfg.data_dir) / "missing" / "covers")
        self._client: KavitaClient | None = None
        self._client_key: tuple | None = None

    def client(self) -> KavitaClient:
        cfg = self.ctx.cfg
        if not (cfg.kavita_url and cfg.kavita_api_key):
            raise KavitaError("Kavita URL / API key are not set (Settings → Kavita)")
        key = (cfg.kavita_url, cfg.kavita_api_key)
        if self._client is None or key != self._client_key:  # one client = one login for all covers
            self._client, self._client_key = KavitaClient(*key, "MangaManagerMissing"), key
        return self._client

    def result(self) -> dict:
        return self.ctx.db.kv_get(NS, "result") or {"checked": None, "error": None, "series": []}

    def ignored(self) -> set[int]:
        return {int(i) for i in self.ctx.db.kv_get(NS, "ignored") or []}

    def set_ignored(self, ids: set[int]) -> list[int]:
        self.ctx.db.kv_set(NS, "ignored", sorted(ids))
        return sorted(ids)

    def ignore(self, sid: int) -> list[int]:
        with self.ignore_lock:
            return self.set_ignored(self.ignored() | {sid})

    def unignore(self, sid: int) -> list[int]:
        with self.ignore_lock:
            return self.set_ignored(self.ignored() - {sid})

    def open_count(self) -> int:
        ignored = self.ignored()
        return sum(1 for s in self.result()["series"] if s["id"] not in ignored)

    def run(self) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"error": "already running"}
        self.state["running"] = True
        try:
            k = self.client()
            wanted = parse_ids(self.ctx.settings.get("miss.library_ids")) or \
                {int(l["id"]) for l in k.libraries() if l.get("type") == MANGA_LIBRARY_TYPE}
            everything = k.all_series()
            todo = [s for s in everything if s.library_id in wanted]

            previous = {s["id"]: s for s in self.result()["series"]}
            failed: list[int] = []

            def check(s):
                try:
                    nums = find_missing(k.series_chapters(s.id))
                except Exception as exc:  # noqa: BLE001 - one bad series (even a cut-off JSON body) must not stop the run
                    log.warning("chapters of %s failed: %s", s.id, exc)
                    failed.append(s.id)
                    return previous.get(s.id)  # a hiccup must not make a series flicker out of the list
                return {"id": s.id, "name": s.name, "library_id": s.library_id,
                        "missing": to_ranges(nums), "count": len(nums)} if nums else None

            with ThreadPoolExecutor(max_workers=6) as pool:
                found = [r for r in pool.map(check, todo) if r]
            if todo and len(failed) == len(todo):
                raise KavitaError("Kavita returned no chapters for any series")
            found.sort(key=lambda r: (-r["count"], r["name"].casefold()))
            result = {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "series": found}
            self.ctx.db.log_activity("missing", "run", f"{len(found)} series with missing chapters")
            with self.ignore_lock:  # forget ignores of series Kavita no longer has
                self.set_ignored(self.ignored() & {s.id for s in everything})
        except Exception as exc:  # noqa: BLE001 - shown on the page; the previous result stays
            log.exception("missing chapters check failed")
            result = {**self.result(), "error": str(exc)}
        try:
            self.ctx.db.kv_set(NS, "result", result)  # still under the lock: a newer run can't be overwritten
        finally:
            self.state["running"] = False
            self.lock.release()
        return result


def init(ctx) -> Blueprint:
    checker = Checker(ctx)
    bp = Blueprint("missing_chapters", __name__)
    ctx.extras["missing_chapters"] = checker

    def scheduled():
        if ctx.settings.get("miss.enabled"):
            checker.run()

    ctx.jobs.add("missing", scheduled, lambda: max(1, int(ctx.settings.get("miss.interval_hours") or 6)) * 3600,
                 run_on_start=True)

    @bp.get("/missing")
    def page():
        return render_template("missing_chapters.html", page_title="Missing chapters", active="missing",
                               user=session.get("user") if ctx.cfg.auth_enabled else None, version=__version__)

    @bp.get("/api/missing/status")
    def status():
        res, ignored = checker.result(), checker.ignored()
        series = [{**s, "ignored": s["id"] in ignored} for s in res["series"]]
        return jsonify({"running": checker.state["running"], "checked": res["checked"], "error": res["error"],
                        "interval_hours": ctx.settings.get("miss.interval_hours"), "series": series,
                        "ignored_count": sum(s["ignored"] for s in series)})

    @bp.get("/api/missing/cover/<int:sid>")
    def cover(sid):
        try:
            key = f"{ctx.cfg.kavita_url}:{ctx.cfg.kavita_api_key}:{sid}"
            data, mime = checker.covers.get(key, lambda: checker.client().series_cover(sid))
        except ImageBusy as exc:
            return jsonify({"error": str(exc)}), 503, {"Retry-After": "2", "Cache-Control": "no-store"}
        except (KavitaError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 502
        response = Response(data, mimetype=mime, headers={"Cache-Control": "private, max-age=3600"})
        response.set_etag(hashlib.sha256(data).hexdigest())
        return response.make_conditional(request)

    @bp.post("/api/missing/check")
    def check():
        # Not the job runner: it would skip the run when "Run on schedule" is off.
        if checker.state["running"]:
            return jsonify({"started": False})
        threading.Thread(target=checker.run, name="missing-check", daemon=True).start()
        return jsonify({"started": True})

    @bp.post("/api/missing/ignore/<int:sid>")
    def ignore(sid):
        return jsonify({"ignored": checker.ignore(sid)})

    @bp.delete("/api/missing/ignore/<int:sid>")
    def unignore(sid):
        return jsonify({"ignored": checker.unignore(sid)})

    return bp
