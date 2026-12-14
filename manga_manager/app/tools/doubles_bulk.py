"""Preview and apply the Doubles default choice across the current scan ("Process all").

Safety, ported from 3.x: every chapter is refused unless all files are present, inside the library folder and
distinct; the file to keep is never empty and (unless chosen by hand) not much smaller or shorter than another
copy. Each file carries a signature (device, inode, size, mtime, ctime); the apply step re-plans every chapter and
skips any whose signature changed since the preview. The preview fingerprint is checked on apply, and the signed
token that carries it expires after 15 minutes.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
from pathlib import Path

from .doubles import Busy, PathMapper, choose_keep, enrich_chapter

log = logging.getLogger(__name__)

PIPELINE_JOB = "pipeline"


def chapter_plan(series: dict, chapter: dict, mapper: PathMapper, keep_file_id=None) -> dict:
    """Refresh file metadata; refuse a chapter unless every file is safe and present. Blocking."""
    lib_id = series.get("libraryId")
    chapter = copy.deepcopy(chapter)
    files = chapter.get("files", [])
    if len(files) < 2:
        raise ValueError("Fewer than two files remain")
    paths, ids = set(), set()
    for f in files:
        local = mapper.to_local(f["filePath"], lib_id)
        if not mapper.is_safe(local, lib_id):
            raise ValueError("A file is outside the library folder")
        real = os.path.realpath(local)
        if real in paths or f["id"] in ids:
            raise ValueError("Repeated file path or ID; review manually")
        paths.add(real)
        ids.add(f["id"])
        if not Path(local).is_file():
            raise ValueError("A file is missing or unavailable; rescan first")
        stat = os.stat(local)
        f["bytes"] = stat.st_size
        # Detect replacement, editing or a remount between review and execution.
        f["signature"] = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    chapter = enrich_chapter(chapter, mapper, lib_id)
    files = chapter["files"]
    keep, reason = choose_keep(files, keep_file_id)

    def file_info(f):
        return {"id": f["id"], "filePath": f["filePath"], "bytes": f["bytes"], "pages": f.get("pages"),
                "signature": f["signature"], "modifiedAt": f.get("modifiedAt"),
                "isOfficial": f.get("isOfficial", False), "isNewest": f.get("isNewest", False),
                "isLargest": f.get("isLargest", False)}
    return {"seriesId": series["id"], "seriesName": series.get("name") or "Untitled", "libraryId": lib_id,
            "chapterId": chapter["id"],
            "chapterLabel": chapter.get("title") or f"Chapter {chapter.get('range') or chapter.get('number') or '?'}",
            "keep": file_info(keep), "trash": [file_info(f) for f in files if f["id"] != keep["id"]],
            "reason": reason,
            "files": [file_info(f) for f in files]}


def build_preview(series_map: dict, mapper: PathMapper) -> tuple[list[dict], list[dict]]:
    """(safe plans, skipped with reasons) for every flagged chapter. Blocking."""
    plans, skipped = [], []
    series = sorted(series_map.values(), key=lambda s: str(s["id"]))
    for s in series:
        for c in sorted(s.get("chapters", []), key=lambda c: str(c["id"])):
            try:
                plans.append(chapter_plan(s, c, mapper))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                skipped.append({"seriesName": s.get("name"), "chapterId": c.get("id"), "reason": str(exc)})
    # A shared path between chapters could otherwise trash a file kept by another chapter.
    uses: dict[str, int] = {}
    for s in series:
        for f in (f for c in s.get("chapters", []) for f in c.get("files", [])):
            try:
                key = os.path.realpath(mapper.to_local(f["filePath"], s.get("libraryId")))
            except (KeyError, TypeError, ValueError):
                continue
            uses[key] = uses.get(key, 0) + 1
    safe = []
    for plan in plans:
        if any(uses[os.path.realpath(mapper.to_local(f["filePath"], plan["libraryId"]))] > 1
               for f in [plan["keep"], *plan["trash"]]):
            skipped.append({"seriesName": plan["seriesName"], "chapterId": plan["chapterId"],
                            "reason": "A file is shared by multiple chapters; review manually"})
        else:
            safe.append(plan)
    return safe, skipped


def fingerprint(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class BulkProcessor:
    def __init__(self, tool):
        self.tool = tool
        self.running = False
        self.result = {"running": False, "done": 0, "total": 0, "moved": 0, "failed": 0, "errors": [],
                       "warnings": [], "phase": "Ready"}
        self.task: asyncio.Task | None = None

    async def preview(self, series_id: int | None = None) -> dict:
        """Plan for every flagged chapter, or only for one series (`series_id`)."""
        if self.running or self.tool.scanning:
            raise Busy("A scan or bulk operation is running. Wait for it to finish.")
        return await self._preview(series_id)

    async def _preview(self, series_id: int | None = None) -> dict:
        tool = self.tool
        mapper = await tool.mapper()
        series_map = await tool.load_series()
        if series_id is not None:
            series_map = {k: v for k, v in series_map.items() if str(v.get("id")) == str(series_id)}
        safe, skipped = await asyncio.to_thread(build_preview, series_map, mapper)
        meta = await tool.meta()
        data = {"chapters": safe, "skipped": skipped, "seriesCount": len({p["seriesId"] for p in safe}),
                "chapterCount": len(safe), "fileCount": sum(len(p["trash"]) for p in safe),
                "bytes": sum(f["bytes"] for p in safe for f in p["trash"]),
                "trashRetentionDays": int(await tool.settings.get("dc.trash_retention_days") or 0),
                "lastScan": meta.get("lastScan"), "scopeSeriesId": series_id}
        data["fingerprint"] = fingerprint(data)
        return data

    async def start(self, fp: str, selections=None, *, actor: str = "system", series_id: int | None = None) -> dict:
        tool = self.tool
        if self.running or tool.scanning:
            raise Busy("A scan or bulk operation is already running.")
        plan = await self._preview(series_id)
        if plan["fingerprint"] != fp:
            raise Busy("The files or scan changed. Open a new preview before applying.")
        if not plan["chapters"]:
            raise Busy("There are no safe duplicate chapters to process.")
        if selections is not None:
            plan["chapters"] = await self._apply_selections(plan, selections)
        if tool.runner is not None and tool.runner.is_running("pipeline"):
            raise Busy("Move Manga is moving files. No bulk changes were made. Try again after it finishes.")
        self.running = True
        self.result = {"running": True, "done": 0, "total": len(plan["chapters"]), "moved": 0, "failed": 0,
                       "errors": [], "warnings": [], "phase": "Processing"}
        self.task = asyncio.create_task(self._run(plan["chapters"], actor), name="dc-process-all")
        return dict(self.result)

    async def _apply_selections(self, plan: dict, selections) -> list[dict]:
        if not isinstance(selections, list) or len(selections) != len(plan["chapters"]):
            raise ValueError("Review a choice for every chapter")
        choices = {}
        for choice in selections:
            if not isinstance(choice, dict) or any(type(choice.get(k)) is not int
                                                   for k in ("seriesId", "chapterId", "keepFileId")):
                raise ValueError("Invalid chapter choice")
            key = (choice["seriesId"], choice["chapterId"])
            if key in choices:
                raise ValueError("Repeated chapter choice")
            choices[key] = choice["keepFileId"]
        if set(choices) != {(p["seriesId"], p["chapterId"]) for p in plan["chapters"]}:
            raise ValueError("Choices do not match the reviewed chapters")
        mapper = await self.tool.mapper()
        current = await self.tool.load_series()

        def replan():
            out = []
            for p in plan["chapters"]:
                s = current[str(p["seriesId"])]
                c = next(c for c in s["chapters"] if c["id"] == p["chapterId"])
                out.append(chapter_plan(s, c, mapper, choices[(p["seriesId"], p["chapterId"])]))
            return out
        return await asyncio.to_thread(replan)

    async def _run(self, plans: list[dict], actor: str) -> None:
        tool = self.tool
        lock = tool.runner.lock_for("pipeline") if tool.runner is not None else None
        try:
            if lock is None:
                await self._process(plans, actor)
            elif lock.locked():
                self.result["errors"].append(
                    "Move Manga is moving files. No bulk changes were made. Try again after it finishes.")
            else:
                async with lock:        # a scheduled pipeline run is skipped while this holds the lock
                    await self._process(plans, actor)
        except Exception as exc:  # noqa: BLE001
            log.exception("Bulk processing could not start")
            self.result["errors"].append(f"Could not start bulk processing: {exc}")
        finally:
            self.running = False
            self.result["running"] = False
            self.result["phase"] = "Finished"

    async def _process(self, plans: list[dict], actor: str) -> None:
        tool = self.tool
        affected: dict[int, dict] = {}
        try:
            mapper = await tool.mapper()
            for plan in plans:
                try:
                    series = (await tool.load_series()).get(str(plan["seriesId"]))
                    if not series:
                        raise ValueError("Series changed after the preview")
                    chapter = next((c for c in series["chapters"] if c["id"] == plan["chapterId"]), None)
                    fresh = None
                    if chapter is not None:
                        try:
                            fresh = await asyncio.to_thread(chapter_plan, series, chapter, mapper, plan["keep"]["id"])
                        except (OSError, ValueError):
                            fresh = None
                    if fresh != plan:
                        raise ValueError("Chapter files changed after the preview; skipped")
                    result = await tool.remediate_chapter(plan["seriesId"], plan["chapterId"], plan["keep"]["id"],
                                                          actor=actor, _bulk=True)
                    self.result["moved"] += len(result["moved"])
                    affected.setdefault(plan["seriesId"], {"libraryId": plan["libraryId"], "chapters": []})[
                        "chapters"].append({"chapterId": plan["chapterId"], "expectedPages": plan["keep"]["pages"]})
                except Exception as exc:  # noqa: BLE001 - one chapter never stops the batch
                    log.exception("Bulk processing failed for %s chapter %s", plan["seriesId"], plan["chapterId"])
                    self.result["failed"] += 1
                    self.result["errors"].append(f"{plan['seriesName']} · {plan['chapterLabel']}: {exc}")
                    # a move that already happened (a later file of the chapter failed) still needs the rescan
                    gone = await self._moved_count(plan)
                    if gone:
                        self.result["moved"] += gone
                        affected.setdefault(plan["seriesId"], {"libraryId": plan["libraryId"], "chapters": []})
                finally:
                    self.result["done"] += 1
            self.result["phase"] = "Rescanning Kavita"
            delay = int(await tool.settings.get("kavita.scan_delay") or 0)
            for i, (sid, batch) in enumerate(affected.items()):
                if i and delay:
                    await tool.sleep(delay)       # one scan at a time, spaced like the pipeline's scan queue
                try:
                    if not await tool.rescan_series(sid, batch["libraryId"]):
                        raise RuntimeError("Kavita did not accept the rescan")
                    await tool.reconcile_read_status(sid, batch["chapters"])
                except Exception as exc:  # noqa: BLE001
                    self.result["warnings"].append(f"Series {sid}: files processed, but Kavita refresh failed: {exc}")
        except Exception as exc:  # noqa: BLE001
            log.exception("Bulk processing could not finish")
            self.result["errors"].append(f"Processing stopped: {exc}. Rescan before retrying.")

    async def _moved_count(self, plan: dict) -> int:
        """How many files of this chapter's trash list are already gone from disk (their trash move went through)."""
        mapper = await self.tool.mapper()
        gone = 0
        for f in plan["trash"]:
            if not await asyncio.to_thread(os.path.exists, mapper.to_local(f["filePath"], plan["libraryId"])):
                gone += 1
        return gone

    def status(self) -> dict:
        return copy.deepcopy(self.result)
