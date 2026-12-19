"""Workflow tab: the real v4 pipeline as a graph, the settings it can be tuned with, and extra steps.

The core steps are fixed (app/pipeline/engine.py). What can be changed from the dashboard:

  overrides   a few real pipeline settings (they are the DB settings, validated here; reset restores the defaults)
  steps       extra steps run at the engine's hooks: skip_category (before a manga is moved), webhook / ntfy /
              command (after each manga is moved, and at the end of a run). Stored in `tool_state` ("workflow").

Every executed step leaves an audit-log row (who/what, the step, the outcome), commands included.
Ported from 3.x workflow.py + tools/workflow.py.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import uuid
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from ..models import Library, Outbox, Run
from ..settings_store import DEFAULTS
from . import settings as _tool_settings  # noqa: F401  (registers the dc.* / miss.* settings)
from .kv import KV, audit

log = logging.getLogger(__name__)

COMMAND_TIMEOUT = 30
HOOK_TIMEOUT = 10

ANCHORS = {"before_move": "Before a manga is moved", "after_move": "After each manga is moved",
           "after_run": "End of the run"}

# Settings the Workflow tab edits: key -> (kind, min, max)
OVERRIDES: dict[str, tuple[str, int, int]] = {
    "run.enabled": ("bool", 0, 1), "run.interval_minutes": ("int", 1, 1440),
    "pipeline.settle_seconds": ("int", 0, 3600), "pipeline.wait_for_whole_manga": ("bool", 0, 1),
    "pipeline.check_download_queue": ("bool", 0, 1), "kavita.align_series_name": ("bool", 0, 1),
    "src.enabled": ("bool", 0, 1), "kavita.scan_delay": ("int", 0, 600),
    "kavita.scan_bulk_enabled": ("bool", 0, 1), "kavita.scan_bulk_threshold": ("int", 1, 1000),
    "covers.enabled": ("bool", 0, 1), "dc.auto_resolve": ("bool", 0, 1),
}

# Extra step types: allowed anchors and their fields (name, label, required).
STEP_TYPES: dict[str, dict] = {
    "skip_category": {"label": "Skip category", "anchors": ("before_move",),
                      "fields": [("category", "Category to leave alone", True)]},
    "webhook": {"label": "Webhook", "anchors": ("after_move", "after_run"),
                "fields": [("url", "URL (POST, JSON body)", True)]},
    "notify": {"label": "Extra notification", "anchors": ("after_move", "after_run"),
               "fields": [("topic", "ntfy topic", True), ("title", "Title", False), ("message", "Message", True)]},
    "command": {"label": "Run command", "anchors": ("after_move", "after_run"),
                "fields": [("command", "Command (no shell; details arrive as MM_* variables)", True)]},
}


class StepError(ValueError):
    pass


# --------------------------------------------------------------- validation
def clean_overrides(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Settings must be an object")
    out = {}
    for key, value in raw.items():
        if key not in OVERRIDES:
            continue
        kind, lo, hi = OVERRIDES[key]
        if kind == "bool":
            out[key] = value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}
        else:
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number") from None
            if not lo <= number <= hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            out[key] = number
    return out


def clean_step(step: Any) -> dict:
    if not isinstance(step, dict):
        raise ValueError("A step must be an object")
    kind, anchor = step.get("type"), step.get("anchor")
    spec = STEP_TYPES.get(kind)
    if spec is None:
        raise ValueError(f"Unknown step type {kind!r}")
    if anchor not in spec["anchors"]:
        raise ValueError(f"“{spec['label']}” can't run at “{ANCHORS.get(anchor, anchor)}”")
    params = {}
    for name, label, required in spec["fields"]:
        value = str((step.get("params") or {}).get(name) or "").strip()[:500]
        if required and not value:
            raise ValueError(f"“{spec['label']}”: {label} is required")
        params[name] = value
    if kind == "webhook" and not re.match(r"^https?://", params["url"]):
        raise ValueError("The webhook URL must start with http:// or https://")
    if kind == "command":
        try:
            if not shlex.split(params["command"]):
                raise ValueError
        except ValueError:
            raise ValueError("The command is empty or has unbalanced quotes") from None
    return {"id": str(step.get("id") or uuid.uuid4().hex[:8]), "type": kind, "anchor": anchor,
            "enabled": bool(step.get("enabled", True)), "params": params}


def clean_steps(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        raise ValueError("Steps must be a list")
    return [clean_step(s) for s in raw]


def render(template: str, values: dict) -> str:
    """{name} placeholders only, so a title can never reach into Python objects."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)


def step_summary(step: dict) -> str:
    return next(iter(step["params"].values()), "")


# --------------------------------------------------------------- service
class Workflow:
    def __init__(self, *, sessionmaker, settings, outbox, doubles=None, transport: httpx.AsyncBaseTransport | None = None,
                 on_outbox=None):
        self.sm, self.settings, self.outbox, self.doubles = sessionmaker, settings, outbox, doubles
        self.kv = KV(sessionmaker, "workflow")
        self.transport, self.on_outbox = transport, on_outbox

    # -- storage
    async def load_steps(self) -> list[dict]:
        return await self.kv.get("steps", []) or []

    async def save_steps(self, steps: list[dict]) -> None:
        await self.kv.set("steps", steps)

    async def add_step(self, raw: dict, *, actor: str) -> dict:
        step = clean_step({**raw, "id": None})
        await self.kv.update("steps", lambda cur: [*(cur or []), step], [])
        await audit(self.sm, actor, "workflow.step_added", f"{step['type']}:{step['id']}",
                    {"anchor": step["anchor"], "params": step["params"]})
        return step

    async def edit_step(self, step_id: str, raw: dict, *, actor: str) -> dict:
        steps = await self.load_steps()
        old = next((s for s in steps if s["id"] == step_id), None)
        if old is None:
            raise StepError("That step no longer exists")
        new = clean_step({**raw, "id": step_id, "enabled": old.get("enabled", True)})
        await self.kv.update("steps", lambda cur: [new if s["id"] == step_id else s for s in (cur or [])], [])
        await audit(self.sm, actor, "workflow.step_edited", f"{new['type']}:{step_id}",
                    {"anchor": new["anchor"], "params": new["params"]})
        return new

    async def toggle_step(self, step_id: str, *, actor: str) -> dict:
        state = {}

        def flip(cur):
            out = []
            for s in cur or []:
                if s["id"] == step_id:
                    s = {**s, "enabled": not s.get("enabled", True)}
                    state.update(s)
                out.append(s)
            return out
        await self.kv.update("steps", flip, [])
        if not state:
            raise StepError("That step no longer exists")
        await audit(self.sm, actor, "workflow.step_toggled", f"{state['type']}:{step_id}",
                    {"enabled": state["enabled"]})
        return state

    async def delete_step(self, step_id: str, *, actor: str) -> None:
        gone = []

        def drop(cur):
            keep = []
            for s in cur or []:
                (gone if s["id"] == step_id else keep).append(s)
            return keep
        await self.kv.update("steps", drop, [])
        if gone:
            await audit(self.sm, actor, "workflow.step_deleted", f"{gone[0]['type']}:{step_id}",
                        {"anchor": gone[0]["anchor"]})

    async def override_values(self) -> dict:
        values = await self.settings.all()
        return {k: values[k] for k in OVERRIDES}

    async def save_overrides(self, raw: dict, *, actor: str) -> dict:
        clean = clean_overrides(raw)
        before = await self.override_values()
        await self.settings.set_many(clean)
        changed = {k: v for k, v in clean.items() if before.get(k) != v}
        if changed:
            await audit(self.sm, actor, "workflow.settings", None, changed)
        return await self.override_values()

    async def reset_overrides(self, *, actor: str) -> dict:
        await self.settings.set_many({k: DEFAULTS[k][0] for k in OVERRIDES})
        await audit(self.sm, actor, "workflow.reset", None, None)
        return await self.override_values()

    async def overridden(self) -> bool:
        values = await self.override_values()
        return any(values[k] != DEFAULTS[k][0] for k in OVERRIDES)

    # -- engine hooks
    async def skip_category(self, manga, library) -> bool:
        """True when an enabled "Skip category" step names one of the manga's categories or its library name."""
        names = {c.strip().casefold() for c in [*manga.categories, library.label]}
        return any(s["type"] == "skip_category" and s.get("enabled", True)
                   and s["params"].get("category", "").strip().casefold() in names
                   for s in await self.load_steps() if s["anchor"] == "before_move")

    async def after_move(self, item) -> None:
        """Pipeline hook: settle doubles (when that setting is on), then the after_move steps."""
        try:
            resolved = {}
            if self.doubles is not None:
                try:
                    resolved = await self.doubles.auto_resolve(item)
                except Exception:  # noqa: BLE001 - a double never blocks the move's own steps
                    log.exception("auto-resolving doubles for %s failed", item.title)
            values = {"title": item.display_title or item.title, "category": item.library.label,
                      "chapters": ", ".join(item.chapters), "count": len(item.chapters), "new": item.is_new,
                      "destination": str(item.destination), "doubles_resolved": resolved.get("resolved", 0)}
            await self.run_steps("after_move", values)
        except Exception:  # noqa: BLE001
            log.exception("after_move workflow steps failed")

    async def after_run(self, out: dict) -> None:
        try:
            if out.get("moved") or out.get("errors"):
                values = {"moved": out.get("moved", 0), "new": out.get("new", 0), "chapters": out.get("chapters", 0),
                          "titles": ", ".join(out.get("titles", [])), "skipped": len(out.get("skipped", [])),
                          "errors": len(out.get("errors", []))}
                await self.run_steps("after_run", values)
        except Exception:  # noqa: BLE001
            log.exception("after_run workflow steps failed")

    async def run_steps(self, anchor: str, values: dict, *, actor: str = "system") -> list[str]:
        """Run the enabled steps of one anchor. A failing step is logged, audited and reported, never raised."""
        problems = []
        for step in await self.load_steps():
            if step["anchor"] != anchor or not step.get("enabled", True) or step["type"] == "skip_category":
                continue
            error, detail = None, {}
            try:
                detail = await self._run_one(step, anchor, values) or {}
            except Exception as exc:  # noqa: BLE001 - an extra step must never stop a move
                error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                log.warning("Workflow step %s (%s) failed: %s", step["id"], step["type"], error)
                problems.append(f"{STEP_TYPES[step['type']]['label']}: {error}")
            await audit(self.sm, actor, "workflow.step_run", f"{step['type']}:{step['id']}",
                        {"anchor": anchor, "ok": error is None, "error": error, "title": values.get("title"),
                         "params": step["params"], **detail})
        return problems

    async def _run_one(self, step: dict, anchor: str, values: dict) -> dict | None:
        p = step["params"]
        log.info("Running workflow step %s (%s) at %s", step["id"], STEP_TYPES[step["type"]]["label"], anchor)
        if step["type"] == "webhook":
            async with httpx.AsyncClient(timeout=HOOK_TIMEOUT, transport=self.transport) as http:
                resp = await http.post(p["url"], json={"anchor": anchor, **values})
            resp.raise_for_status()
            return {"status": resp.status_code}
        if step["type"] == "notify":
            title = render(p.get("title") or "Manga Manager", values)
            oid = await self.outbox.enqueue_raw(channel="ntfy", target=p["topic"],
                                                message={"title": title, "message": render(p["message"], values)})
            if oid is None:
                raise RuntimeError("no ntfy server is set (Settings, Notifications)")
            if self.on_outbox:
                self.on_outbox()
            return {"outbox_id": oid}
        if step["type"] == "command":
            env = {**os.environ, **{f"MM_{k.upper()}": str(v) for k, v in values.items()}, "MM_ANCHOR": anchor}
            argv = shlex.split(p["command"])
            proc = await asyncio.create_subprocess_exec(*argv, env=env, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT)
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), COMMAND_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"timed out after {COMMAND_TIMEOUT}s") from None
            tail = output.decode(errors="replace").strip()[-200:]
            if proc.returncode:
                raise RuntimeError(f"exit code {proc.returncode}: {tail}")
            return {"exit_code": 0, "output": tail}
        return None

    # -- the page
    async def last_run(self) -> dict | None:
        async with self.sm() as s:
            row = (await s.execute(select(Run).where(Run.job == "pipeline", Run.status != "running")
                                   .order_by(Run.id.desc()).limit(1))).scalars().first()
        if row is None:
            return None
        return {"status": row.status, "started_at": row.started_at, "finished_at": row.finished_at,
                "moved": row.moved, "covers": row.covers, "message": row.message}

    async def libraries(self) -> list[Library]:
        async with self.sm() as s:
            return list((await s.execute(select(Library).where(Library.type == "manga").order_by(Library.name)))
                        .scalars())

    async def pending_outbox(self) -> int:
        async with self.sm() as s:
            return len((await s.execute(select(Outbox.id).where(Outbox.status == "pending"))).all())


# --------------------------------------------------------------- graph
# (key, label, kind, min, max, hint) per core node; "bool" fields render as switches.
FIELD_LABELS = {
    "run.enabled": ("Run automatically", ""),
    "run.interval_minutes": ("Check for downloads every (minutes)", "Applies from the next check."),
    "pipeline.settle_seconds": ("Folder must be quiet for (seconds)", ""),
    "pipeline.wait_for_whole_manga": ("Move a manga only when all of it is done", ""),
    "pipeline.check_download_queue": ("Wait while Suwayomi still has chapters queued", ""),
    "kavita.align_series_name": ("Write Kavita's series name into new chapters", ""),
    "src.enabled": ("Official / uncensored replaces lower-ranked chapters", ""),
    "kavita.scan_delay": ("Seconds between scan requests", ""),
    "kavita.scan_bulk_enabled": ("One library scan instead of many series scans", ""),
    "kavita.scan_bulk_threshold": ("…once more than this many series changed", ""),
    "covers.enabled": ("Give every series its Suwayomi cover", ""),
    "dc.auto_resolve": ("Settle doubles when a manga is moved",
                        "Keeps the official file, else the newest; refused chapters stay for review."),
}
NODE_FIELDS = {
    "schedule": ["run.enabled", "run.interval_minutes"],
    "queue": ["pipeline.settle_seconds", "pipeline.wait_for_whole_manga", "pipeline.check_download_queue"],
    "match": ["kavita.align_series_name", "src.enabled"],
    "doubles": ["dc.auto_resolve"],
    "scan": ["kavita.scan_delay", "kavita.scan_bulk_enabled", "kavita.scan_bulk_threshold"],
    "covers": ["covers.enabled"],
}


def _fields(node_id: str, values: dict) -> list[dict]:
    out = []
    for key in NODE_FIELDS.get(node_id, []):
        kind, lo, hi = OVERRIDES[key]
        label, hint = FIELD_LABELS[key]
        out.append({"key": key, "label": label, "hint": hint, "kind": kind, "min": lo, "max": hi,
                    "value": values[key]})
    return out


def build_graph(values: dict, steps: list[dict], libraries: list[Library], last_run: dict | None,
                guard: dict | None, outbox_pending: int) -> dict:
    """Three stages of nodes, in the order the engine runs them. Extra steps sit at their anchors."""
    def node(id, label, kind, sub="", **kw):
        return {"id": id, "label": label, "kind": kind, "sub": sub, "fields": _fields(id, values), **kw}

    def extra(anchor):
        return [node(f"step:{s['id']}", STEP_TYPES[s["type"]]["label"], "step", step_summary(s), step=s,
                     fields=[]) for s in steps if s["anchor"] == anchor]

    enabled_libs = [l for l in libraries if l.enabled]
    run_note = ""
    if last_run:
        run_note = f"last run: {last_run['moved']} moved" + ("" if last_run["status"] == "ok" else f" ({last_run['status']})")
    collect = [
        node("schedule", "Schedule", "trigger",
             f"every {values['run.interval_minutes']} min" if values["run.enabled"] else "paused (manual runs only)"),
        node("scandir", "Look at download folders", "logic", "cheap folder scan; idle runs make no API call"),
        node("read", "Read Suwayomi and Kavita", "source", "library, categories, queue, series"),
        node("aliases", "Sync aliases", "logic", "official and no-official-yet"),
        node("queue", "Queue and settle check", "logic", f"quiet for {values['pipeline.settle_seconds']}s"),
        node("match", "Match Kavita series", "logic", "aliases, then name match"),
        node("route", "Category to library", "logic",
             f"{len(enabled_libs)} librar{'y' if len(enabled_libs) == 1 else 'ies'}"),
    ]
    land = [
        *extra("before_move"),
        node("move", "Move files", "action", "temp name, then atomic replace; replaced files go to the trash",
             badge=run_note),
        node("record", "Record the update", "logic", "dashboard feed, undo data, notification queued"),
        *extra("after_move"),
        node("doubles", "Doubles at move time", "action",
             "on" if values["dc.auto_resolve"] else "off (the Doubles scan finds them later)"),
        node("scan", "Scan Kavita", "http",
             "one library scan" if values["kavita.scan_bulk_enabled"] else "one series scan at a time"),
        *extra("after_run"),
    ]
    later = [
        node("followup", "Follow-up job", "action", "link new series, carry read progress"),
        node("covers", "Sync covers", "action",
             "from Suwayomi thumbnails" if values["covers.enabled"] else "off"),
        node("outbox", "Deliver notifications", "notify",
             f"ntfy / Discord with retry, {outbox_pending} waiting" if outbox_pending else "ntfy / Discord with retry"),
    ]
    adds = [{"anchor": "before_move", "after": "route"}, {"anchor": "after_move", "after": "record"},
            {"anchor": "after_run", "after": "scan"}]
    offline = {k: v for k, v in (guard or {}).items() if v}
    return {"collect": collect, "land": land, "later": later, "adds": adds,
            "libraries": [{"id": l.id, "name": l.name, "rule": l.category_rule, "path": l.path,
                           "enabled": l.enabled, "kavita_library_id": l.kavita_library_id} for l in libraries],
            "guard_offline": offline, "last_run": last_run, "scheduled": values["run.enabled"],
            "interval_minutes": values["run.interval_minutes"], "outbox_pending": outbox_pending}
