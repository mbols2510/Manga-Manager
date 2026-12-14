"""Settings page: DB-backed settings (secrets are write-only) and connection tests."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import text

from ..settings_store import DEFAULTS, SECRET_KEYS, SettingsError
from .render import render
from .session import Session, admin_write, require_admin_session, require_login

router = APIRouter(prefix="/settings", include_in_schema=False)

SECRETS = SECRET_KEYS  # never rendered back; empty keeps the stored value

# group -> [(key, label, hint)]; keys not listed here still show up under "Other"
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("Schedule", [
        ("run.enabled", "Run automatically", "Turn off to pause scheduled runs; manual runs still work."),
        ("run.interval_minutes", "Minutes between runs", "How often new downloads are looked for."),
    ]),
    ("Moving chapters", [
        ("pipeline.settle_seconds", "Settle time (seconds)", "A manga is moved once its folder has been untouched this long."),
        ("pipeline.wait_for_whole_manga", "Wait for the whole manga", "Move a manga in one go once its download is complete."),
        ("pipeline.check_download_queue", "Respect the Suwayomi download queue", "Wait while chapters are still queued."),
        ("pipeline.extensions", "File extensions", "Comma separated, for example .cbz, .epub."),
        ("pipeline.official_library", "Official library category", "Manga in this Suwayomi category are added to aliases with an empty Kavita source."),
        ("pipeline.no_official_categories", "No-official-yet categories", "Comma separated Suwayomi categories tracked as a to-do list."),
        ("pipeline.skip_recheck_seconds", "Recheck skipped folders after (seconds)", ""),
        ("pipeline.housekeeping_minutes", "Housekeeping interval (minutes)", ""),
        ("pipeline.keep_days", "Keep updates for (days)", ""),
    ]),
    ("Kavita scans", [
        ("kavita.align_series_name", "Align series names", "Write Kavita's series name into new chapters so they join the existing series."),
        ("kavita.new_series_timeout", "New series timeout (seconds)", ""),
        ("kavita.scan_delay", "Pause between scans (seconds)", "0 for no pause."),
        ("kavita.scan_bulk_enabled", "Scan whole library after many updates", ""),
        ("kavita.scan_bulk_threshold", "Bulk scan above this many series", ""),
        ("kavita.scan_poll_interval", "Check if Kavita is busy every (seconds)", ""),
        ("kavita.scan_wait_timeout", "Stop waiting for Kavita after (seconds)", ""),
    ]),
    ("Preferred sources", [
        ("src.enabled", "Prefer official and uncensored sources", "They replace the same chapter from a lower-ranked source."),
        ("src.auto_detect", "Read the source type from the title", "Detects (Official) and (Uncensored)."),
        ("src.min_page_pct", "Minimum page share (%)", "Keep both files when the preferred one has fewer pages than this."),
    ]),
    ("Covers", [
        ("covers.enabled", "Update covers", ""),
        ("covers.lock", "Lock covers in Kavita", ""),
        ("covers.write_file", "Also write a cover file into the series folder", ""),
        ("covers.file_name", "Cover file name", ""),
    ]),
    ("Notifications", [
        ("notify.ntfy_url", "ntfy server URL", "For example https://ntfy.example.com. Topics are set per library."),
        ("notify.ntfy_topic", "Default ntfy topic", "Used by libraries without their own topic."),
        ("notify.ntfy_token", "ntfy access token", "Write-only: stored, never shown again."),
        ("notify.discord_webhook", "Discord webhook", "Write-only: stored, never shown again."),
        ("notify.dashboard_url", "Dashboard link in messages", "The address notifications link back to."),
        ("notify.digest", "Send a digest instead of one message per update", ""),
        ("notify.quiet_hours", "Quiet hours", "For example 22:00-07:00. Messages wait until the window ends."),
        ("notify.delay_seconds", "Delay between messages (seconds)", ""),
    ]),
    ("Updates page", [
        ("kavita.public_url", "Public Kavita address",
         "Links to series open this address, for example https://kavita.example.com. Empty uses KAVITA_PUBLIC_URL, then the internal address."),
        ("ui.blur_categories", "Blur covers of these libraries", "Comma separated library names; tap a cover to reveal it."),
        ("ui.mature_categories", "Mark these libraries 18+", "Comma separated library names. Their covers also get a decorative frame: put your own in config/frames/<library>/, one is picked at random."),
    ]),
    ("Paths and cache", [
        ("paths.suwayomi_downloads", "Suwayomi downloads folder",
         "Path inside this container. Also used to warn when a library sits on another filesystem."),
        ("paths.suwayomi_thumbnails", "Suwayomi thumbnails folder", "Covers are read from here."),
        ("cache.series_ttl_seconds", "Series cache lifetime (seconds)", "How long Kavita and Suwayomi answers are reused."),
    ]),
]


def _kind(key: str) -> str:
    if key in SECRETS:
        return "secret"
    typ = DEFAULTS[key][1]
    return {bool: "bool", int: "int", float: "float", list: "list"}.get(typ, "text")


def _groups(values: dict) -> list[dict]:
    seen, out = set(), []
    for title, fields in GROUPS:
        items = []
        for key, label, hint in fields:
            if key in DEFAULTS:
                seen.add(key)
                items.append(_item(key, label, hint, values))
        if items:
            out.append({"title": title, "items": items})
    rest = [_item(k, k, "", values) for k in DEFAULTS if k not in seen]
    if rest:
        out.append({"title": "Other", "items": rest})
    return out


def _item(key: str, label: str, hint: str, values: dict) -> dict:
    kind = _kind(key)
    value = values.get(key)
    if kind == "list":
        value = ", ".join(str(v) for v in (value or []))
    return {"key": key, "label": label, "hint": hint, "kind": kind,
            "value": None if kind == "secret" else value, "set": bool(value) if kind == "secret" else None}


async def _connections(request: Request) -> list[dict]:
    cfg = request.app.state.settings
    kav, swy = request.app.state.kavita, request.app.state.suwayomi
    return [
        {"key": "kavita", "name": "Kavita", "url": kav.base_url, "configured": kav.configured,
         "extra": "API key set" if kav.api_key else "API key missing"},
        {"key": "suwayomi", "name": "Suwayomi", "url": swy.base_url, "configured": swy.configured,
         "extra": "signed in as " + cfg.suwayomi_username if cfg.suwayomi_username else "no login"},
    ]


@router.get("")
async def settings_page(request: Request, sess: Session = Depends(require_login)):
    values = await request.app.state.settings_store.all()
    return await render(request, "settings.html", active="settings", page_title="Settings",
                        groups=_groups(values), connections=await _connections(request),
                        ntfy_url=values.get("notify.ntfy_url", ""), saved=False)


def _coerce(item_kind: str, key: str, form) -> tuple[bool, object]:
    """(present, value) from the posted form; bools use a hidden 0 so unchecked boxes are seen."""
    raw = form.get(key)
    if item_kind == "bool":
        return True, form.get(key) in ("on", "true", "1")
    if raw is None:
        return False, None
    raw = raw.strip()
    if item_kind == "int":
        return True, int(raw)
    if item_kind == "float":
        return True, float(raw)
    if item_kind == "list":
        return True, [p.strip() for p in raw.split(",") if p.strip()]
    return True, raw


@router.post("")
async def save_settings(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    store = request.app.state.settings_store
    changes, errors = {}, []
    for key in DEFAULTS:
        if f"present:{key}" not in form:
            continue
        kind = _kind(key)
        if kind == "secret":
            if form.get(f"clear:{key}"):
                changes[key] = ""
            elif (form.get(key) or "").strip():
                changes[key] = form[key].strip()
            continue
        try:
            present, value = _coerce(kind, key, form)
        except ValueError:
            errors.append(f"{key} needs a number")
            continue
        if present:
            if key == "kavita.public_url":
                value = str(value).strip().rstrip("/")
                if value and not value.lower().startswith(("http://", "https://")):
                    errors.append("The public Kavita address must start with http:// or https://")
                    continue
            changes[key] = value
    if not errors:
        try:
            await store.set_many(changes)
        except SettingsError as exc:
            errors.append(str(exc))
    values = await store.all()
    resp = await render(request, "_settings_form.html", groups=_groups(values), errors=errors,
                        saved=not errors, status_code=422 if errors else 200)
    return resp


# ------------------------------------------------------------------ connection tests
async def _timed(coro):
    t0 = time.perf_counter()
    try:
        detail = await coro
        return {"ok": True, "detail": detail, "ms": int((time.perf_counter() - t0) * 1000)}
    except Exception as exc:  # noqa: BLE001 - the message is the point
        return {"ok": False, "detail": str(exc) or exc.__class__.__name__,
                "ms": int((time.perf_counter() - t0) * 1000)}


@router.post("/test/{target}")
async def test_connection(target: str, request: Request, _: Session = Depends(admin_write)):
    app = request.app
    if target == "kavita":
        kav = app.state.kavita
        if not kav.configured:
            result = {"ok": None, "detail": "Not configured. Set KAVITA_URL and KAVITA_API_KEY in .env.", "ms": 0}
        else:
            async def go():
                await kav.authenticate()
                kav.cache.invalidate("kavita:libraries")
                libs = await kav.libraries()
                return f"Connected. {len(libs)} librar{'y' if len(libs) == 1 else 'ies'} visible."
            result = await _timed(go())
    elif target == "suwayomi":
        swy = app.state.suwayomi
        if not swy.configured:
            result = {"ok": None, "detail": "Not configured. Set SUWAYOMI_URL in .env.", "ms": 0}
        else:
            async def go():
                swy.cache.invalidate("suwayomi:categories")
                cats = await swy.categories()
                return f"Connected. {len(cats)} categor{'y' if len(cats) == 1 else 'ies'} found."
            result = await _timed(go())
    elif target == "db":
        async def go():
            async with app.state.sessionmaker() as s:
                version = (await s.execute(text("SHOW server_version"))).scalar_one()
            return f"Connected. PostgreSQL {version}."
        result = await _timed(go())
    elif target == "ntfy":
        url = (await app.state.settings_store.get("notify.ntfy_url")).strip()
        if not url:
            result = {"ok": None, "detail": "No ntfy URL saved yet. Save one above, then test.", "ms": 0}
        else:
            parts = urlsplit(url)
            base = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url

            async def go():
                async with httpx.AsyncClient(timeout=10) as http:
                    resp = await http.get(base.rstrip("/") + "/v1/health")
                if resp.status_code != 200 or not resp.json().get("healthy", True):
                    raise RuntimeError(f"ntfy answered HTTP {resp.status_code}")
                return "Connected. The ntfy server reports healthy."
            result = await _timed(go())
    else:
        return Response("Unknown connection", status_code=404)
    return await render(request, "_test_result.html", result=result, target=target)
