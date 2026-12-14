"""Wires the tool tabs into the app: services, background jobs, the pipeline's hooks and the page routers."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from fastapi import FastAPI

from . import settings as tool_settings
from .doubles import Doubles
from .missing import Checker
from .workflow import Workflow

log = logging.getLogger(__name__)
TICK_SECONDS = 60
TRASH_SECONDS = 3600
DIGEST_SECONDS = 600
MISSING_TICK_SECONDS = 600


@dataclass
class ToolsService:
    doubles: Doubles
    missing: Checker
    workflow: Workflow
    runner: object
    _tasks: set = field(default_factory=set)

    def trigger(self, job: str) -> None:
        """Start a job in the background (a no-op when it is already running)."""
        task = asyncio.create_task(self.runner.run(job), name=f"trigger:{job}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self.doubles.drain()


def register_tools(runner, *, sessionmaker, kavita, settings, pipeline_service, data_dir, sleep=asyncio.sleep,
                   http_transport=None) -> ToolsService:
    pipeline = pipeline_service.pipeline

    def on_outbox():
        pipeline_service.trigger("outbox")

    doubles = Doubles(sessionmaker=sessionmaker, kavita=kavita, settings=settings, store=pipeline.store,
                      outbox=pipeline_service.outbox, data_dir=data_dir, runner=runner, sleep=sleep,
                      on_outbox=on_outbox)
    missing = Checker(sessionmaker=sessionmaker, kavita=kavita, settings=settings)
    workflow = Workflow(sessionmaker=sessionmaker, settings=settings, outbox=pipeline_service.outbox,
                        doubles=doubles, transport=http_transport, on_outbox=on_outbox)
    service = ToolsService(doubles, missing, workflow, runner)

    # the engine hooks that exist for the Workflow tab
    pipeline.hooks.skip_category = workflow.skip_category
    pipeline.hooks.after_move = workflow.after_move
    pipeline.hooks.after_run = workflow.after_run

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

    runner.register("dc-scan", scan_job, interval=TICK_SECONDS, gate=scan_gate)
    runner.register("dc-trash", doubles.purge_expired_trash, interval=TRASH_SECONDS, record_idle=False)
    runner.register("dc-digest", doubles.notify_tick, interval=DIGEST_SECONDS, record_idle=False)
    runner.register("missing", missing_job, interval=MISSING_TICK_SECONDS, gate=missing_gate)
    return service


def install_routes(app: FastAPI) -> None:
    from . import doubles_ui, missing_ui, ui_common, workflow_ui
    tool_settings.register()
    for module in (ui_common, doubles_ui, missing_ui, workflow_ui):
        app.include_router(module.router)
