"""Registers the pipeline jobs in the runner and wires the service object (app.state.pipeline)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ..runner import JobRunner
from .config import load_config
from .engine import Deps, Hooks, Pipeline
from .followup import FollowUp
from .guard import ConnectionGuard
from .intake import IntakeEngine
from .notify import OutboxService

log = logging.getLogger(__name__)
TICK_SECONDS = 60          # pipeline gate ticks; run.interval_minutes decides which tick actually runs
FOLLOWUP_SECONDS = 120
OUTBOX_SECONDS = 60
INTAKE_SECONDS = 60


@dataclass
class PipelineService:
    pipeline: Pipeline
    followup: FollowUp
    outbox: OutboxService
    guard: ConnectionGuard
    runner: JobRunner
    intake: IntakeEngine | None = None

    def trigger(self, job: str) -> None:
        """Start a job in the background (a no-op when it is already running)."""
        task = asyncio.create_task(self.runner.run(job), name=f"trigger:{job}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    _tasks: set = None  # type: ignore[assignment]

    def __post_init__(self):
        self._tasks = set()


def register_pipeline(runner: JobRunner, *, sessionmaker, kavita, suwayomi, settings, data_dir: str | Path,
                      sleep=asyncio.sleep, outbox_transport=None) -> PipelineService:
    outbox = OutboxService(sessionmaker, settings, transport=outbox_transport, sleep=sleep)
    deps = Deps(sessionmaker, kavita, suwayomi, settings, outbox, Path(data_dir), sleep=sleep)
    pipeline = Pipeline(deps, Hooks())
    followup = FollowUp(pipeline)

    async def paths_ok() -> None:
        cfg = await load_config(settings, sessionmaker, data_dir)
        missing = [str(p) for p in [cfg.downloads, *(l.path for l in cfg.libraries if l.type == "manga")]
                   if not await asyncio.to_thread(os.path.isdir, p)]
        if missing:
            raise FileNotFoundError("missing: " + ", ".join(missing))

    guard = ConnectionGuard({"suwayomi": suwayomi.ping, "kavita": kavita.ping, "paths": paths_ok})
    intake = IntakeEngine(deps)
    service = PipelineService(pipeline, followup, outbox, guard, runner, intake)
    deps.on_followup = lambda: service.trigger("pipeline-followup")
    deps.on_outbox = lambda: service.trigger("outbox")
    last = {"started": None}

    async def pipeline_job() -> dict:
        last["started"] = time.monotonic()
        return await pipeline.run()

    async def pipeline_gate() -> str | None:
        values = await settings.all()
        if not values["run.enabled"]:
            return "scheduled runs are disabled"
        if last["started"] is not None and time.monotonic() - last["started"] < values["run.interval_minutes"] * 60:
            return "not due yet"
        offline = await guard.offline_for("pipeline")
        if offline:
            return "offline: " + ", ".join(f"{k} ({v})" for k, v in offline.items())
        return None

    def gate_for(job: str):
        async def gate() -> str | None:
            offline = await guard.offline_for(job)
            return ("offline: " + ", ".join(offline)) if offline else None
        return gate

    async def followup_job() -> dict:
        return await followup.run()

    async def outbox_job() -> dict:
        if not await outbox.due_count():
            return {"idle": True, "message": "nothing due"}
        out = await outbox.deliver_due()
        if out.get("quiet"):
            return {"idle": True, "message": "quiet hours: messages wait", **out}
        return {"message": f"{out['sent']} sent, {out['retry']} to retry, {out['failed']} failed", **out}

    runner.register("pipeline", pipeline_job, interval=TICK_SECONDS, gate=pipeline_gate)
    runner.register("pipeline-followup", followup_job, interval=FOLLOWUP_SECONDS, gate=gate_for("pipeline-followup"),
                    record_idle=False)

    async def intake_job() -> dict:
        return await intake.run()

    async def intake_gate() -> str | None:
        if not await intake.has_ready():
            return "nothing ready in the intake folders"
        return await gate_for("intake")()

    runner.register("intake", intake_job, interval=INTAKE_SECONDS, gate=intake_gate, record_idle=False)
    runner.register("outbox", outbox_job, interval=OUTBOX_SECONDS, record_idle=False)
    return service
