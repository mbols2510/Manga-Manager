"""The editable side of the pipeline (Workflow tab).

The pipeline's core steps stay in pipeline.py. What can be changed from the dashboard is kept in the kv table
(namespace "workflow") and wins over config.yml, the same way dashboard aliases do:

  overrides   a few real settings (interval, settle time, scan mode, ...) applied onto Config
  libraries   the category -> Kavita library -> folder table
  steps       extra steps run at fixed points: before_move / after_move / after_run
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

import requests

from . import notify
from .config import Config, LibraryConfig

log = logging.getLogger(__name__)

NS = "workflow"
COMMAND_TIMEOUT = 30
HOOK_TIMEOUT = 10

ANCHORS = {"before_move": "Before a manga is moved", "after_move": "After each manga is moved",
           "after_run": "End of the run"}

# Config attributes the Workflow tab may override: attr -> (type, min, max). Everything else stays in config.yml.
OVERRIDES: dict[str, tuple[str, int, int]] = {
    "interval_minutes": ("int", 1, 1440), "settle_seconds": ("int", 0, 3600),
    "wait_for_whole_manga": ("bool", 0, 1), "check_download_queue": ("bool", 0, 1),
    "align_series_name": ("bool", 0, 1), "src_enabled": ("bool", 0, 1),
    "scan_delay": ("int", 0, 600), "scan_bulk_enabled": ("bool", 0, 1), "scan_bulk_threshold": ("int", 1, 1000),
    "covers_enabled": ("bool", 0, 1),
}
# Shared with the Settings page, so they are saved there (Settings wins over config.yml and needs a restart).
SETTINGS_BACKED = {"ntfy_enabled": "ntfy.enabled", "discord_enabled": "discord.enabled"}

# Extra step types: allowed anchors and their fields (name, label, kind, required).
STEP_TYPES: dict[str, dict] = {
    "skip_category": {"label": "Skip category", "anchors": ("before_move",),
                      "fields": [("category", "Category to leave alone", "text", True)]},
    "webhook": {"label": "Webhook", "anchors": ("after_move", "after_run"),
                "fields": [("url", "URL (POST, JSON body)", "text", True)]},
    "notify": {"label": "Extra notification", "anchors": ("after_move", "after_run"),
               "fields": [("topic", "ntfy topic", "text", True), ("title", "Title", "text", False),
                          ("message", "Message", "text", True)]},
    "command": {"label": "Run command", "anchors": ("after_move", "after_run"),
                "fields": [("command", "Command (no shell; details arrive as MM_* variables)", "text", True)]},
}


# ------------------------------------------------------------------ storage
def load_steps(db) -> list[dict]:
    return db.kv_get(NS, "steps", []) or []


def load_overrides(db) -> dict:
    return db.kv_get(NS, "overrides", {}) or {}


def load_libraries(db) -> list[dict] | None:
    return db.kv_get(NS, "libraries", None)


def apply(db, cfg: Config) -> None:
    """Put the saved overrides and libraries onto cfg (config.yml values are the base and can be restored)."""
    if not cfg.workflow_base:
        cfg.workflow_base = {a: getattr(cfg, a) for a in OVERRIDES} | {"libraries": list(cfg.libraries)}
    for attr, value in cfg.workflow_base.items():
        if attr != "libraries":
            setattr(cfg, attr, value)
    for attr, value in load_overrides(db).items():
        if attr in OVERRIDES:
            setattr(cfg, attr, value)
    stored = load_libraries(db)
    cfg.libraries = parse_libraries(stored) if stored else list(cfg.workflow_base["libraries"])


def reset(db) -> None:
    db.kv_delete(NS, "overrides")
    db.kv_delete(NS, "libraries")


# --------------------------------------------------------------- validation
def clean_overrides(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Settings must be an object")
    out = {}
    for attr, value in raw.items():
        if attr not in OVERRIDES:
            continue
        kind, lo, hi = OVERRIDES[attr]
        if kind == "bool":
            out[attr] = value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}
        else:
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{attr} must be a number") from None
            if not lo <= number <= hi:
                raise ValueError(f"{attr} must be between {lo} and {hi}")
            out[attr] = number
    return out


def parse_libraries(raw: Any) -> list[LibraryConfig]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("At least one library is required")
    out, seen, ids = [], set(), set()
    for i, lib in enumerate(raw, 1):
        try:
            category = str(lib["category"]).strip()
            path = str(lib["path"]).strip()
            lib_id = int(lib["kavita_library_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Library {i} needs a category, a Kavita library id and a folder") from None
        if not category:
            raise ValueError(f"Library {i} needs a category")
        if lib_id < 1:
            raise ValueError(f"Library {i}: the Kavita library id must be 1 or more")
        if not path.startswith("/") or ".." in Path(path).parts:
            raise ValueError(f"Library {i}: the folder must be an absolute path without '..'")
        if category.casefold() in seen:
            raise ValueError(f"The category “{category}” is used twice")
        if lib_id in ids:      # same rule as config.yml: one folder per Kavita library
            raise ValueError(f"Kavita library {lib_id} is used twice")
        seen.add(category.casefold())
        ids.add(lib_id)
        out.append(LibraryConfig(category=category, kavita_library_id=lib_id, path=Path(path),
                                 label=str(lib.get("label") or "").strip() or category))
    return out


def clean_steps(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        raise ValueError("Steps must be a list")
    out = []
    for step in raw:
        kind, anchor = step.get("type"), step.get("anchor")
        spec = STEP_TYPES.get(kind)
        if spec is None:
            raise ValueError(f"Unknown step type {kind!r}")
        if anchor not in spec["anchors"]:
            raise ValueError(f"“{spec['label']}” can't run at “{ANCHORS.get(anchor, anchor)}”")
        params = {}
        for name, label, _kind, required in spec["fields"]:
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
        out.append({"id": str(step.get("id") or uuid.uuid4().hex[:8]), "type": kind, "anchor": anchor,
                    "enabled": bool(step.get("enabled", True)), "params": params})
    return out


# ------------------------------------------------------------------ running
def render(template: str, values: dict) -> str:
    """{name} placeholders only, so a title can never reach into Python objects."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)


def should_skip(db, categories: list[str], label: str) -> bool:
    """True when an enabled "Skip category" step names one of the manga's categories or its library label."""
    names = {c.strip().casefold() for c in [*categories, label]}
    return any(s["type"] == "skip_category" and s.get("enabled", True)
               and s["params"].get("category", "").strip().casefold() in names
               for s in load_steps(db) if s["anchor"] == "before_move")


def run_steps(db, cfg: Config, anchor: str, values: dict) -> list[str]:
    """Run the enabled steps of one anchor. A failing step is logged and reported, never raised."""
    problems = []
    for step in load_steps(db):
        if step["anchor"] != anchor or not step.get("enabled", True) or step["type"] == "skip_category":
            continue
        try:
            _run_one(step, cfg, anchor, values)
        except Exception as exc:  # noqa: BLE001 - an extra step must never stop a move
            log.warning("Workflow step %s (%s) failed: %s", step["id"], step["type"], exc)
            problems.append(f"{STEP_TYPES[step['type']]['label']}: {exc}")
    return problems


def _run_one(step: dict, cfg: Config, anchor: str, values: dict) -> None:
    p = step["params"]
    if cfg.dry_run:
        log.info("[dry-run] would run workflow step %s (%s)", step["id"], step["type"])
        return
    log.info("Running workflow step %s (%s) at %s", step["id"], STEP_TYPES[step["type"]]["label"], anchor)
    if step["type"] == "webhook":
        requests.post(p["url"], json={"anchor": anchor, **values}, timeout=HOOK_TIMEOUT).raise_for_status()
    elif step["type"] == "notify":
        if not cfg.ntfy_enabled:
            raise RuntimeError("notifications are turned off (Settings)")
        notify.publish(url=cfg.ntfy_url, topic=p["topic"], token=cfg.ntfy_token,
                       title=render(p.get("title") or "Manga Manager", values), message=render(p["message"], values))
    elif step["type"] == "command":
        env = {**os.environ, **{f"MM_{k.upper()}": str(v) for k, v in values.items()}, "MM_ANCHOR": anchor}
        done = subprocess.run(shlex.split(p["command"]), env=env, timeout=COMMAND_TIMEOUT, capture_output=True,
                              text=True, check=False)
        if done.returncode:
            raise RuntimeError(f"exit code {done.returncode}: {(done.stderr or done.stdout).strip()[-200:]}")
