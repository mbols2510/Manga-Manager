"""In-process job runner: named async jobs, per-job single-flight lock, optional interval, runs recorded in DB."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker

from .models import Run

log = logging.getLogger(__name__)
JobFn = Callable[[], Awaitable[dict | None]]
ALREADY_RUNNING = "already-running"
# Visible to the running job function: its run id and how it was started ("manual" or "schedule").
CURRENT_RUN: ContextVar[int | None] = ContextVar("current_run", default=None)
TRIGGER: ContextVar[str] = ContextVar("job_trigger", default="manual")
GateFn = Callable[[], Awaitable[str | None]]   # returns why the scheduled run must be skipped, or None


@dataclass
class Job:
    name: str
    fn: JobFn
    interval: float | None = None  # seconds; None = manual only
    gate: GateFn | None = None     # scheduled runs only; a manual run always goes ahead
    record_idle: bool = True       # False: a run whose result has idle=True leaves no row in `runs`


class UnknownJob(KeyError):
    pass


class JobRunner:
    def __init__(self, sessionmaker: async_sessionmaker):
        self._sm = sessionmaker
        self.jobs: dict[str, Job] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task] = []

    def register(self, name: str, fn: JobFn, interval: float | None = None, gate: GateFn | None = None,
                 record_idle: bool = True) -> None:
        self.jobs[name] = Job(name, fn, interval, gate, record_idle)
        self._locks[name] = asyncio.Lock()

    def lock_for(self, name: str) -> asyncio.Lock:
        """The single-flight lock of a job: hold it to keep that job from starting (a scheduled run is skipped)."""
        return self._locks[name]

    def is_running(self, name: str) -> bool:
        return self._locks[name].locked()

    async def run(self, name: str) -> int | str:
        """Run a job now. Returns the run id, or ALREADY_RUNNING if the job holds its lock."""
        job = self.jobs.get(name)
        if job is None:
            raise UnknownJob(name)
        lock = self._locks[name]
        if lock.locked():
            return ALREADY_RUNNING
        async with lock:
            async with self._sm() as s, s.begin():
                run = Run(job=name)
                s.add(run)
                await s.flush()
                run_id = run.id
            status, message, details = "ok", None, None
            CURRENT_RUN.set(run_id)
            try:
                result = await job.fn() or {}
                message = result.pop("message", None)
                details = result or None
            except Exception as exc:  # noqa: BLE001 - recorded, never crashes the scheduler
                log.exception("job %s failed", name)
                status, message = "error", f"{type(exc).__name__}: {exc}"
            async with self._sm() as s, s.begin():
                row = await s.get(Run, run_id)
                if status == "ok" and not job.record_idle and (details or {}).get("idle"):
                    await s.delete(row)
                    return run_id
                row.status, row.message, row.details = status, message, details
                row.moved = int((details or {}).get("moved", 0))
                row.covers = int((details or {}).get("covers", 0))
                row.finished_at = datetime.now(timezone.utc)
            return run_id

    async def _loop(self, job: Job) -> None:
        while True:
            await asyncio.sleep(job.interval)
            if job.gate is not None:
                try:
                    reason = await job.gate()
                except Exception as exc:  # noqa: BLE001
                    reason = f"gate failed: {exc}"
                if reason:
                    log.debug("job %s skipped: %s", job.name, reason)
                    continue
            TRIGGER.set("schedule")
            try:
                await self.run(job.name)
            except Exception:  # noqa: BLE001 - e.g. the database restarting; the next interval tries again
                log.exception("job %s could not be run or recorded", job.name)

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._loop(j), name=f"job:{j.name}")
                       for j in self.jobs.values() if j.interval]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
