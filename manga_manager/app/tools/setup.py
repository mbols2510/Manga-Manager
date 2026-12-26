"""Wires the tool tabs into the app: services, background jobs, the pipeline's hooks and the page routers."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from datetime import datetime, timezone

from fastapi import FastAPI

from . import settings as tool_settings
from ..clients.mangaupdates import AsyncMangaUpdatesClient
from ..pipeline.config import PipelineConfig
from ..services import backup
from .deprecated import DeprecatedReport
from .doubles import Doubles
from .kv import KV
from .metadata import Metadata
from .source_health import SourceHealth
from .media_issues import MediaFixer
from .missing import Checker
from .stale import StaleChecker
from .thumbs import ThumbnailCleaner
from .upgrades import Upgrader
from .covers import Covers
from .workflow import Workflow

log = logging.getLogger(__name__)


async def run_backup(sessionmaker, settings) -> dict:
    """One scheduled (or manual) backup: write the file, delete the oldest beyond `backup.keep`."""
    cfg = await settings.all()
    directory = (cfg["backup.dir"] or "").strip()
    if not directory:
        raise RuntimeError("no backup folder is set (Settings > Scheduled backup)")
    path = await backup.write_backup(sessionmaker, directory)
    removed = await asyncio.to_thread(backup.prune_backups, directory, int(cfg["backup.keep"]))
    await KV(sessionmaker, "backup").set("last", {"at": datetime.now(timezone.utc).isoformat(), "file": path.name,
                                                   "removed": removed})
    log.info("Backup written to %s, %d old one(s) deleted", path, len(removed))
    return {"message": f"{path.name}" + (f", deleted {len(removed)} old" if removed else ""), "file": path.name,
            "removed": len(removed)}
TICK_SECONDS = 60
TRASH_SECONDS = 3600
DIGEST_SECONDS = 600
MISSING_TICK_SECONDS = 600
BACKUP_TICK_SECONDS = 600


@dataclass
class ToolsService:
    doubles: Doubles
    missing: Checker
    stale: StaleChecker
    upgrades: Upgrader
    thumbs: ThumbnailCleaner
    workflow: Workflow
    runner: object
    media: MediaFixer | None = None
    metadata: Metadata | None = None
    health: SourceHealth | None = None
    covers: Covers | None = None
    _tasks: set = field(default_factory=set)

    def trigger(self, job: str) -> None:
        """Start a job in the background (a no-op when it is already running)."""
        task = asyncio.create_task(self.runner.run(job), name=f"trigger:{job}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self, timeout: float = 60) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks:
            _, pending = await asyncio.wait(list(self._tasks), timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            if pending:
                raise TimeoutError(f"{len(pending)} job(s) still running after {timeout}s: "
                                   + ", ".join(sorted(t.get_name() for t in pending)))
            await asyncio.sleep(0)
        await self.doubles.drain(max(1.0, deadline - asyncio.get_running_loop().time()))


def register_tools(runner, *, sessionmaker, kavita, settings, pipeline_service, data_dir, suwayomi=None,
                   sleep=asyncio.sleep, http_transport=None) -> ToolsService:
    pipeline = pipeline_service.pipeline

    def on_outbox():
        pipeline_service.trigger("outbox")

    doubles = Doubles(sessionmaker=sessionmaker, kavita=kavita, settings=settings, store=pipeline.store,
                      outbox=pipeline_service.outbox, data_dir=data_dir, runner=runner, sleep=sleep,
                      on_outbox=on_outbox)
    missing = Checker(sessionmaker=sessionmaker, kavita=kavita, settings=settings, outbox=pipeline_service.outbox,
                      on_outbox=on_outbox)
    deprecated = DeprecatedReport(sessionmaker=sessionmaker, suwayomi=suwayomi, settings=settings,
                                  outbox=pipeline_service.outbox, on_outbox=on_outbox)
    stale = StaleChecker(sessionmaker=sessionmaker, suwayomi=suwayomi, settings=settings)
    upgrades = Upgrader(sessionmaker=sessionmaker, suwayomi=suwayomi, settings=settings)
    thumbs = ThumbnailCleaner(sessionmaker=sessionmaker, suwayomi=suwayomi, settings=settings, data_dir=data_dir,
                              default_dir=PipelineConfig().thumbnails)
    workflow = Workflow(sessionmaker=sessionmaker, settings=settings, outbox=pipeline_service.outbox,
                        doubles=doubles, transport=http_transport, on_outbox=on_outbox)
    media = MediaFixer(sessionmaker=sessionmaker, kavita=kavita, settings=settings, store=pipeline.store,
                       outbox=pipeline_service.outbox, data_dir=data_dir, mapper=doubles.mapper, sleep=sleep,
                       on_outbox=on_outbox)
    metadata = Metadata(sessionmaker=sessionmaker, suwayomi=suwayomi, kavita=kavita,
                        client=AsyncMangaUpdatesClient(), settings=settings, data_dir=data_dir)
    health = SourceHealth(sessionmaker=sessionmaker, suwayomi=suwayomi, settings=settings,
                          outbox=pipeline_service.outbox, on_outbox=on_outbox)
    covers = Covers(sessionmaker=sessionmaker, suwayomi=suwayomi, kavita=kavita, settings=settings, data_dir=data_dir)
    service = ToolsService(doubles, missing, stale, upgrades, thumbs, workflow, runner, media, metadata, health, covers)

    # the engine hooks that exist for the Workflow tab
    pipeline.hooks.skip_category = workflow.skip_category
    pipeline.hooks.after_move = workflow.after_move
    pipeline.hooks.after_run = workflow.after_run
    pipeline.hooks.after_scans = media.register_moved

    last = {"dc-scan": None}

    async def kavita_gate() -> str | None:
        if not kavita.configured:
            return "Kavita is not configured"
        offline = await pipeline_service.guard.status(("kavita",))
        bad = {k: v for k, v in offline.items() if v}
        return ("offline: " + ", ".join(f"{k} ({v})" for k, v in bad.items())) if bad else None

    async def scan_gate() -> str | None:
        interval = max(1, int(await settings.get("dc.scan_interval_minutes") or 15)) * 60
        if last["dc-scan"] is not None and time.monotonic() - last["dc-scan"] < interval:
            return "not due yet"
        return await kavita_gate()

    async def scan_job() -> dict:
        last["dc-scan"] = time.monotonic()
        return await doubles.run_scan()

    async def missing_gate() -> str | None:
        if not await missing.due():
            return "not due yet"
        return await kavita_gate()

    async def missing_job() -> dict:
        result = await missing.run()
        if result.get("error"):
            raise RuntimeError(result["error"])
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        return {"message": f"{len(result['series'])} series with missing chapters", "series": len(result["series"])}

    async def stale_gate() -> str | None:
        if suwayomi is None or not suwayomi.configured:
            return "Suwayomi is not configured"
        return None if await stale.due() else "not due yet"

    async def stale_job() -> dict:
        result = await stale.run()
        if result.get("error"):
            raise RuntimeError(result["error"])
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        return {"message": f"{len(result['series'])} stale manga", "series": len(result["series"])}

    async def upgrade_gate() -> str | None:
        if suwayomi is None or not suwayomi.configured:
            return "Suwayomi is not configured"
        if not await upgrades.due():
            return "not due yet"
        offline = await pipeline_service.guard.status(("suwayomi",))
        bad = {k: v for k, v in offline.items() if v}
        return ("offline: " + ", ".join(f"{k} ({v})" for k, v in bad.items())) if bad else None

    async def upgrade_job() -> dict:
        result = await upgrades.run()
        if result.get("error"):
            raise RuntimeError(result["error"])
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        n = len(result["found"])
        return {"idle": not n, "message": f"{n} official chapter(s) queued, {result['tracked']} manga tracked",
                "queued": n}

    async def thumbs_gate() -> str | None:
        if suwayomi is None or not suwayomi.configured:
            return "Suwayomi is not configured"
        return None if await thumbs.due() else "not due yet"

    async def thumbs_job() -> dict:
        result = await thumbs.run()
        if result.get("error"):
            raise RuntimeError(result["error"])
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        if result.get("refused"):
            raise RuntimeError(result["refused"])
        return {"idle": not result["moved"], "message": f"{result['moved']} orphan thumbnail(s) moved to the trash",
                "moved": result["moved"]}

    async def media_gate() -> str | None:
        if not await media.pending():
            return "nothing to check"
        return await kavita_gate()

    async def media_job() -> dict:
        return await media.run_pending()

    async def media_manual() -> dict:
        result = await media.fix_now()
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        return {"message": result["message"], "repaired": result["repaired"]}

    async def backup_gate() -> str | None:
        cfg = await settings.all()
        if not cfg["backup.enabled"]:
            return "scheduled backups are off"
        last = await KV(sessionmaker, "backup").get("last")
        when = datetime.fromisoformat(last["at"]) if last and last.get("at") else None
        if not backup.backup_due(datetime.now().astimezone(), int(cfg["backup.hour"]), int(cfg["backup.every_days"]), when):
            return "not due yet"
        return None

    async def backup_job() -> dict:
        return await run_backup(sessionmaker, settings)

    async def metadata_gate() -> str | None:
        if suwayomi is None or not suwayomi.configured:
            return "Suwayomi is not configured"
        return None if await metadata.due() else "not due yet"

    async def metadata_job() -> dict:
        result = await metadata.run()
        if result.get("skipped"):
            return {"idle": True, "message": "already running"}
        if result.get("error") and not result.get("looked_up"):
            raise RuntimeError(result["error"])
        return {"idle": not (result.get("looked_up") or result.get("statuses")), "message": result["message"]}

    async def health_gate() -> str | None:
        return None if suwayomi is not None and suwayomi.configured else "Suwayomi is not configured"

    runner.register("source-health", health.run, interval=MISSING_TICK_SECONDS, gate=health_gate, record_idle=False)
    runner.register("mangaupdates", metadata_job, interval=MISSING_TICK_SECONDS, gate=metadata_gate)
    runner.register("dc-scan", scan_job, interval=TICK_SECONDS, gate=scan_gate)
    runner.register("dc-trash", doubles.purge_expired_trash, interval=TRASH_SECONDS, record_idle=False)
    runner.register("dc-digest", doubles.notify_tick, interval=DIGEST_SECONDS, record_idle=False)
    runner.register("missing", missing_job, interval=MISSING_TICK_SECONDS, gate=missing_gate)
    runner.register("missing-digest", missing.notify_tick, interval=DIGEST_SECONDS, record_idle=False)
    runner.register("deprecated-digest", deprecated.notify_tick, interval=DIGEST_SECONDS, record_idle=False)
    runner.register("stale", stale_job, interval=MISSING_TICK_SECONDS, gate=stale_gate)
    async def upgrade_preview() -> dict:
        result = await upgrades.run(dry=True)
        if result.get("error"):
            raise RuntimeError(result["error"])
        return {"message": f"{len(result.get('found', []))} official chapter(s) would be queued", "dry": True}

    async def thumbs_preview() -> dict:
        result = await thumbs.run(dry=True)
        if result.get("error"):
            raise RuntimeError(result["error"])
        return {"message": f"{len(result.get('orphans', []))} orphan thumbnail(s) found", "dry": True}

    async def thumbs_manual() -> dict:
        result = await thumbs.run()
        if result.get("error") or result.get("refused"):
            raise RuntimeError(result.get("error") or result["refused"])
        return {"message": f"{result['moved']} orphan thumbnail(s) moved to the trash", "moved": result["moved"]}

    async def covers_gate() -> str | None:
        if suwayomi is None or not suwayomi.configured:
            return "Suwayomi is not configured"
        if not await covers.due():
            return "not due yet"
        offline = await pipeline_service.guard.status(("suwayomi",))
        bad = {k: v for k, v in offline.items() if v}
        if bad:
            return "offline: " + ", ".join(f"{k} ({v})" for k, v in bad.items())
        return await kavita_gate()

    async def covers_job() -> dict:
        result = await covers.run()
        if result.get("error"):
            raise RuntimeError(result["error"])
        return {"idle": not (result["set"] or result["failed"]),
                "message": f"{result['set']} cover(s) set, {len(result['failed'])} failed"}

    runner.register("covers", covers_job, interval=MISSING_TICK_SECONDS, gate=covers_gate)
    runner.register("covers-now", covers_job)
    runner.register("upgrades-preview", upgrade_preview)
    runner.register("thumbs-preview", thumbs_preview)
    runner.register("thumbs-manual", thumbs_manual)
    runner.register("upgrades", upgrade_job, interval=MISSING_TICK_SECONDS, gate=upgrade_gate)
    runner.register("thumbs", thumbs_job, interval=MISSING_TICK_SECONDS, gate=thumbs_gate)
    runner.register("thumbs-trash", thumbs.purge_old, interval=TRASH_SECONDS, record_idle=False)
    runner.register("media", media_job, interval=TICK_SECONDS, gate=media_gate, record_idle=False)
    runner.register("media-fix", media_manual)
    runner.register("backup", backup_job, interval=BACKUP_TICK_SECONDS, gate=backup_gate)
    return service


def install_routes(app: FastAPI) -> None:
    from . import covers_ui, deprecated_ui, doubles_ui, media_ui, metadata_ui, missing_ui, stale_ui, thumbs_ui, ui_common, upgrades_ui, workflow_ui
    tool_settings.register()
    for module in (ui_common, metadata_ui, doubles_ui, missing_ui, stale_ui, upgrades_ui, covers_ui, thumbs_ui, media_ui, workflow_ui, deprecated_ui):
        app.include_router(module.router)
