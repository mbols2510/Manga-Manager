"""Live status of every outside thing Manga Manager depends on, for the cards on the Settings page.

Each check returns the same small dict, so the card template is one piece:
  state    "ok" | "down" | "off" (not set up)
  headline one short line
  detail   the error, or what was found
  version  server version when it tells us
  ms       round-trip time of the check
  items    [{label, ok, detail}] for the multi-part check (folders)
The reachability checks are the ConnectionGuard's own (kavita.ping, suwayomi.ping, folders exist)."""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from sqlalchemy import text

from ..pipeline.config import load_config

TIMEOUT = 8.0
TARGETS = ("kavita", "suwayomi", "ntfy", "discord", "db", "paths")
NAMES = {"kavita": "Kavita", "suwayomi": "Suwayomi", "ntfy": "ntfy", "discord": "Discord", "db": "Database",
         "paths": "Folders (NAS)"}


def _err(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _result(key: str, state: str, headline: str, detail: str = "", *, version: str = "", ms: int | None = None,
            address: str = "", items: list[dict] | None = None, hint: str = "") -> dict:
    return {"key": key, "name": NAMES[key], "state": state, "headline": headline, "detail": detail, "version": version,
            "ms": ms, "address": address, "folders": items or [], "hint": hint,
            "checked": datetime.now().strftime("%H:%M:%S")}


async def _timed(coro) -> tuple[object, int]:
    t0 = time.perf_counter()
    value = await asyncio.wait_for(coro, TIMEOUT)
    return value, int((time.perf_counter() - t0) * 1000)


async def check_kavita(app) -> dict:
    kav = app.state.kavita
    if not kav.configured:
        return _result("kavita", "off", "Not set up", hint="Set KAVITA_URL and KAVITA_API_KEY in .env.")
    try:
        _, ms = await _timed(kav.ping())
    except Exception as exc:  # noqa: BLE001 - the message is the point
        return _result("kavita", "down", "Can't reach Kavita", _err(exc), address=kav.base_url)
    version = ""
    try:
        resp = await asyncio.wait_for(kav.request("GET", "/api/Server/server-info-slim", check=False), TIMEOUT)
        if resp.status_code == 200:
            version = str((resp.json() or {}).get("kavitaVersion") or "")
    except Exception:  # noqa: BLE001 - the version is a nicety
        pass
    return _result("kavita", "ok", "Connected", version=version, ms=ms, address=kav.base_url)


async def check_suwayomi(app) -> dict:
    swy = app.state.suwayomi
    if not swy.configured:
        return _result("suwayomi", "off", "Not set up", hint="Set SUWAYOMI_URL in .env.")
    try:
        _, ms = await _timed(swy.ping())
    except Exception as exc:  # noqa: BLE001
        return _result("suwayomi", "down", "Can't reach Suwayomi", _err(exc), address=swy.base_url)
    version = ""
    try:
        data = await asyncio.wait_for(swy.graphql("{ aboutServer { name version } }"), TIMEOUT)
        about = data.get("aboutServer") or {}
        version = str(about.get("version") or "")
    except Exception:  # noqa: BLE001
        pass
    return _result("suwayomi", "ok", "Connected", version=version, ms=ms, address=swy.base_url)


async def check_ntfy(app) -> dict:
    url = (await app.state.settings_store.get("notify.ntfy_url")).strip()
    if not url:
        return _result("ntfy", "off", "Not set up", hint="Save an ntfy server URL under Notifications below.")
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url

    async def go():
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            resp = await http.get(base.rstrip("/") + "/v1/health")
        if resp.status_code != 200:
            raise RuntimeError(f"ntfy answered HTTP {resp.status_code}")
        if not resp.json().get("healthy", True):
            raise RuntimeError("ntfy reports it is not healthy")
    try:
        _, ms = await _timed(go())
    except Exception as exc:  # noqa: BLE001
        return _result("ntfy", "down", "Can't reach ntfy", _err(exc), address=base)
    values = await app.state.settings_store.all()
    token = ("Access token set." if values["notify.ntfy_token"] else
             "No access token set: a server that needs a login will answer 403 when publishing. Set NTFY_TOKEN or save one below.")
    return _result("ntfy", "ok", "Healthy", token, ms=ms, address=base)


async def check_discord(app) -> dict:
    hook = (await app.state.settings_store.get("notify.discord_webhook")).strip()
    if not hook:
        return _result("discord", "off", "Not set up", hint="Paste a webhook under Notifications below.")

    async def go():
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            resp = await http.get(hook)      # reading a webhook posts nothing
        if resp.status_code != 200:
            raise RuntimeError(f"Discord answered HTTP {resp.status_code}: the webhook was deleted or its address is wrong")
        return str((resp.json() or {}).get("name") or "")
    try:
        name, ms = await _timed(go())
    except Exception as exc:  # noqa: BLE001
        return _result("discord", "down", "Webhook not usable", _err(exc).replace(hook, "the webhook address"))
    return _result("discord", "ok", "Webhook found", f"Posts as “{name}”." if name else "", ms=ms)


async def check_db(app) -> dict:
    try:
        async def go():
            async with app.state.sessionmaker() as s:
                version = (await s.execute(text("SHOW server_version"))).scalar_one()
                rev = None
                try:
                    rev = (await s.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
                except Exception:  # noqa: BLE001
                    pass
            return version, rev
        (version, rev), ms = await _timed(go())
    except Exception as exc:  # noqa: BLE001
        return _result("db", "down", "Can't reach the database", _err(exc))
    schema = app.state.settings.db_schema or "mm4"
    return _result("db", "ok", "Connected", f"Schema {schema}" + (f", migration {rev}" if rev else ""),
                   version=f"PostgreSQL {version}", ms=ms)


def _dir_state(path: Path) -> tuple[bool, str]:
    if not path.is_dir():
        return False, "folder not found"
    if not os.access(path, os.W_OK):
        return False, "exists but is read-only"
    return True, "found, writable"


async def check_paths(app) -> dict:
    cfg = await load_config(app.state.settings_store, app.state.sessionmaker, app.state.settings.data_dir)
    values = await app.state.settings_store.all()
    wanted: list[tuple[str, Path]] = [("Suwayomi downloads", cfg.downloads)]
    if values["paths.suwayomi_thumbnails"]:
        wanted.append(("Suwayomi thumbnails", cfg.thumbnails))
    for lib in cfg.libraries:
        wanted.append((f"Library {lib.name}", lib.path))
        if lib.intake_path:
            wanted.append((f"{lib.name} intake", lib.intake_path))
    wanted.append(("App data", cfg.data_dir))

    def scan() -> list[dict]:
        out = []
        for label, path in wanted:
            ok, detail = _dir_state(path)
            out.append({"label": label, "path": str(path), "ok": ok, "detail": detail})
        return out
    t0 = time.perf_counter()
    try:
        items = await asyncio.wait_for(asyncio.to_thread(scan), TIMEOUT)
    except asyncio.TimeoutError:
        return _result("paths", "down", "The folders did not answer", "A network share may be hanging.")
    ms = int((time.perf_counter() - t0) * 1000)
    bad = [i for i in items if not i["ok"]]
    if bad:
        return _result("paths", "down", f"{len(bad)} of {len(items)} folders have a problem",
                       "; ".join(f"{i['label']}: {i['detail']}" for i in bad[:3]), ms=ms, items=items)
    return _result("paths", "ok", f"All {len(items)} folders are there", ms=ms, items=items)


CHECKS = {"kavita": check_kavita, "suwayomi": check_suwayomi, "ntfy": check_ntfy, "discord": check_discord,
          "db": check_db, "paths": check_paths}


async def run_check(request: Request, target: str) -> dict | None:
    fn = CHECKS.get(target)
    return await fn(request.app) if fn else None


def placeholders() -> list[dict]:
    return [{"key": k, "name": NAMES[k]} for k in TARGETS]
