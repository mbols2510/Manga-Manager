"""Wires the CBZ editor, Combine CBZ and Collections tools into the app (services, scheduled job, routers)."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI

from . import cbz_ui, collections_settings, collections_ui, combine_ui
from .cbz import CbzStore
from .collections import CollectionsService
from .combine import CombineService

TICK_SECONDS = 600


def register_cbz_tools(app: FastAPI, runner, *, sessionmaker, kavita, settings, outbox, data_dir, sleep=None) -> None:
    """Call once while the app is built, after the pipeline service exists (it provides the outbox)."""
    collections_settings.register()
    kwargs = {"sleep": sleep} if sleep else {}
    app.state.cbz = CbzStore(Path(data_dir) / "cbz-scratch")
    app.state.combine = CombineService(sessionmaker, kavita, settings, data_dir, runner, **kwargs)
    collections = CollectionsService(sessionmaker, kavita, settings, outbox)
    app.state.collections = collections
    app.state.bg_tasks = set()

    async def gate() -> str | None:
        if not await settings.get("col.enabled"):
            return "scheduled runs are disabled"
        if not kavita.configured:
            return "Kavita is not configured"
        hours = max(1, int(await settings.get("col.interval_hours") or 24))
        last = (await collections.history(1) or [None])[0]
        if last is not None and (datetime.now(timezone.utc) - last.started_at).total_seconds() < hours * 3600:
            return "not due yet"
        return None

    async def job() -> dict:
        from ..runner import TRIGGER
        entry = await collections.run(trigger=TRIGGER.get())
        if entry.get("error") and not entry.get("results"):
            raise RuntimeError(entry["error"])
        added = sum(len(r["added"]) for r in entry["results"])
        removed = sum(len(r["removed"]) for r in entry["results"])
        return {"message": f"{added} added, {removed} removed", "added": added, "removed": removed}

    runner.register("collections", job, interval=TICK_SECONDS, gate=gate)
    for module in (cbz_ui, combine_ui, collections_ui):
        app.include_router(module.router)
