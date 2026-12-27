"""Settings page: DB-backed settings (secrets are write-only) and connection tests."""
from __future__ import annotations

import json
import math
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import text

from ..settings_store import DEFAULTS, MANAGED_KEYS, SECRET_KEYS, SettingsError
from . import health
from .render import render
from .session import Session, admin_write, require_admin_session, require_login

router = APIRouter(prefix="/settings", include_in_schema=False)

SECRETS = SECRET_KEYS  # never rendered back; empty keeps the stored value
ELSEWHERE = MANAGED_KEYS | {"suwayomi.scan_interval_hours"}  # on Suwayomi > Scans, not on this page

# group -> [(key, label, hint)]; keys not listed here still show up under "Other"
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("Schedule", [
        ("run.enabled", "Run automatically", "Turn off to pause scheduled runs; manual runs still work."),
        ("run.interval_minutes", "Minutes between runs", "How often new downloads are looked for."),
    ]),
    ("Moving chapters", [
        ("pipeline.approve_new", "Approve new series", "A series Kavita does not have yet waits on the Updates page until you approve it or pick its Kavita series."),
        ("pipeline.settle_seconds", "Settle time (seconds)", "A manga is moved once its folder has been untouched this long."),
        ("pipeline.wait_for_whole_manga", "Wait for the whole manga", "Move a manga in one go once its download is complete."),
        ("pipeline.check_download_queue", "Respect the Suwayomi download queue", "Wait while chapters are still queued."),
        ("pipeline.extensions", "File extensions", "Comma separated, for example .cbz, .epub."),
        ("pipeline.skip_recheck_seconds", "Recheck skipped folders after (seconds)", "A folder that was skipped (unknown manga, no library, waiting for an alias) is looked at again after this long, or as soon as it changes."),
        ("pipeline.housekeeping_minutes", "Housekeeping interval (minutes)", "How often the follow-up job syncs the official aliases and checks every series for a missing cover."),
        ("pipeline.keep_days", "Keep updates for (days)", "Older entries disappear from the Updates page (and can no longer be undone)."),
        ("pipeline.move_workers", "Chapters moved at once", "Network shares are latency bound; 4 is a good start, 1 moves one chapter at a time."),
    ]),
    ("Official versions", [
        ("pipeline.official_library", "Official library category",
         "Manga in this Suwayomi category (for example ADULT_OFFICIAL) are added to Aliases with an empty Kavita source. Names are not case sensitive; * matches anything."),
        ("pipeline.no_official_categories", "No-official-yet categories",
         "Comma separated Suwayomi categories (for example ADULT, ADULT_COMPLETE; globs like ADULT* work) whose manga are tracked under Aliases > No official yet until an official version is set."),
    ]),
    ("Kavita scans", [
        ("kavita.align_series_name", "Align series names", "Write Kavita's series name into new chapters so they join the existing series."),
        ("kavita.new_series_timeout", "New series timeout (seconds)", "How long the follow-up job waits for a new series to show up in Kavita before it tries again later."),
        ("kavita.scan_delay", "Pause between scans (seconds)", "0 for no pause."),
        ("kavita.scan_bulk_enabled", "Scan whole library after many updates", "One library scan instead of one scan per series."),
        ("kavita.scan_bulk_threshold", "Bulk scan above this many series", "Series updated in one library during one run."),
        ("kavita.scan_poll_interval", "Check if Kavita is busy every (seconds)", "Scans are only sent while Kavita is not scanning something else."),
        ("kavita.scan_wait_timeout", "Stop waiting for Kavita after (seconds)", "After this long the scan is sent anyway."),
    ]),
    ("Preferred sources", [
        ("src.enabled", "Prefer official and uncensored sources", "They replace the same chapter from a lower-ranked source."),
        ("src.auto_detect", "Read the source type from the title", "Detects (Official) and (Uncensored)."),
        ("src.min_page_pct", "Minimum page share (%)", "Keep both files when the preferred one has fewer pages than this percentage of the old one. Doubles uses the same value for its size and page checks when it picks the file to keep (0 turns those refusals off)."),
    ]),
    ("Covers", [
        ("covers.enabled", "Update covers", "Series in your manga libraries get the cover Suwayomi has for them."),
        ("covers.monthly", "Refresh covers monthly", "For the series switched on under Tools > Covers, where you can also change or unhook their Suwayomi manga."),
        ("covers.lock", "Lock covers in Kavita", "A locked cover is set once and never touched again (covers you set in Kavita are left alone). Unlock it in Kavita to refresh it. Off: covers stay unlocked and are replaced when the Suwayomi image changes."),
        ("covers.write_file", "Also write a cover file into the series folder", "For other readers; Kavita does not use it. Never overwrites an existing cover.* file."),
        ("covers.file_name", "Cover file name", ""),
    ]),
    ("Notifications", [
        ("notify.ntfy_url", "ntfy server URL", "For example https://ntfy.example.com. Topics are set per library."),
        ("notify.ntfy_topic", "Default ntfy topic", "Used by libraries without their own topic."),
        ("notify.ntfy_enabled", "Send ntfy messages", "Turn off to keep the settings but stop sending."),
        ("notify.ntfy_token", "ntfy access token", "Needed when your ntfy server requires a login (HTTP 403 otherwise). Write-only. Falls back to NTFY_TOKEN from .env."),
        ("notify.discord_enabled", "Send Discord cards", ""),
        ("notify.discord_webhook", "Discord webhook", "Write-only. Falls back to DISCORD_WEBHOOK_URL from .env."),
        ("notify.discord_emoji_new", "Discord emoji: new", "A custom emoji code like <:mm_new:123…>; empty uses a green square."),
        ("notify.discord_emoji_replaced", "Discord emoji: replaced", "Empty uses an orange square."),
        ("notify.discord_emoji_duplicate", "Discord emoji: duplicate", "Empty uses a purple square."),
        ("notify.novels_ntfy_topic", "Novels: ntfy topic", "Light novels and fanfiction without a library topic. Empty uses the default topic."),
        ("notify.novels_ntfy_url", "Novels: ntfy server", "Only when novels go to another server."),
        ("notify.novels_ntfy_token", "Novels: ntfy access token", "Only for that other server."),
        ("notify.novels_discord_webhook", "Novels: Discord webhook", "Empty uses the manga webhook. Falls back to NOVELS_DISCORD_WEBHOOK_URL."),
        ("notify.dashboard_url", "Dashboard link in messages", "The public address of this dashboard (https://...). Notifications link back to it and load covers from it: ntfy and Discord fetch signed cover links (/thumb, /kcover) from this address, so it must be reachable from the internet, not just your LAN."),
        ("notify.digest", "Send a digest instead of one message per update", "Messages for the same ntfy topic or Discord webhook that are due at the same time go out as one."),
        ("notify.quiet_hours", "Quiet hours", "For example 22:00-07:00, in the container time zone (TZ). Messages wait in the queue until the window ends."),
        ("notify.delay_seconds", "Delay between messages (seconds)", "Pause between two ntfy messages."),
    ]),
    ("Updates page", [
        ("kavita.public_url", "Public Kavita address",
         "Links to series open this address, for example https://kavita.example.com. Empty uses KAVITA_PUBLIC_URL, then the internal address."),
        ("suwayomi.public_url", "Public Suwayomi address",
         "Links to a manga in Suwayomi open this address, for example https://suwayomi.example.com. Empty uses SUWAYOMI_PUBLIC_URL, then the internal address."),
        ("ui.blur_categories", "Blur covers of these libraries", "Comma separated names or patterns, for example hentai*; tap a cover to reveal it."),
        ("ui.mature_categories", "Mark these libraries 18+", "Comma separated names or patterns, not case sensitive: adult* also matches ADULT_COMPLETE, a plain name also matches name_..., *18+* matches a library such as '+18 Fanfiction'. Works for manga, novel and fanfiction libraries. Their covers also get a decorative frame: put your own images in the frames folder (/config/frames/adult/, hentai/ or mature/, or MM_FRAMES_DIR); one is picked at random."),
    ]),
    ("Paths and cache", [
        ("paths.suwayomi_downloads", "Suwayomi downloads folder",
         "Path inside this container of the folder that holds Suwayomi's source folders (normally .../downloads/mangas). Empty uses /suwayomi/downloads/mangas. Also used to warn when a library sits on another mount."),
        ("paths.suwayomi_thumbnails", "Suwayomi thumbnails folder", "Covers are read from here. Empty uses /suwayomi/downloads/thumbnails."),
        ("cache.series_ttl_seconds", "Series cache lifetime (seconds)", "How long Kavita and Suwayomi answers are reused. Applies at once; the SERIES_CACHE_TTL variable is only the starting value."),
    ]),
]


def _kind(key: str) -> str:
    if key in SECRETS:
        return "secret"
    typ = DEFAULTS[key][1]
    return {bool: "bool", int: "int", float: "float", list: "list"}.get(typ, "text")


def _groups(values: dict, sources: dict | None = None) -> list[dict]:
    seen, out = set(), []
    for title, fields in GROUPS:
        items = []
        for key, label, hint in fields:
            if key in DEFAULTS:
                seen.add(key)
                items.append(_item(key, label, hint, values, sources))
        if items:
            out.append({"title": title, "items": items})
    rest = [_item(k, k, "", values, sources) for k in DEFAULTS if k not in seen | ELSEWHERE]
    if rest:
        out.append({"title": "Advanced settings", "items": rest, "advanced": True})
    return out


def _item(key: str, label: str, hint: str, values: dict, sources: dict | None = None) -> dict:
    kind = _kind(key)
    value = values.get(key)
    if kind == "list":
        value = ", ".join(str(v) for v in (value or []))
    return {"key": key, "label": label, "hint": hint, "kind": kind,
            "value": None if kind == "secret" else value, "set": bool(value) if kind == "secret" else None,
            "source": (sources or {}).get(key, "saved")}


@router.get("/status/{target}")
async def status_card(target: str, request: Request, _: Session = Depends(require_login)):
    """One status card (htmx loads each lazily, so a slow service never holds up the others)."""
    status = await health.run_check(request, target)
    if status is None:
        return Response("Unknown connection", status_code=404)
    return await render(request, "_status_card.html", c=status, loading=False)


@router.get("")
async def settings_page(request: Request, sess: Session = Depends(require_login)):
    store = request.app.state.settings_store
    values = await store.all()
    return await render(request, "settings.html", active="settings", page_title="Settings",
                        groups=_groups(values, await store.sources()), cards=health.placeholders(),
                        ntfy_url=values.get("notify.ntfy_url", ""), saved=False,
                        **await _notify_ctx(request, values))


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
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("Expected a finite number")
        return True, value
    if item_kind == "list":
        return True, [p.strip() for p in raw.split(",") if p.strip()]
    return True, raw


@router.post("")
async def save_settings(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    store = request.app.state.settings_store
    changes, field_errors, invalid_values = {}, {}, {}
    errors = []
    for key in DEFAULTS:
        if f"present:{key}" not in form or key in ELSEWHERE:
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
            field_errors[key] = "Enter a whole number." if kind == "int" else "Enter a valid number."
            invalid_values[key] = form.get(key, "")
            continue
        if present:
            if key in ("kavita.public_url", "suwayomi.public_url"):
                value = str(value).strip().rstrip("/")
                if value and not value.lower().startswith(("http://", "https://")):
                    field_errors[key] = "The public address must start with http:// or https://"
                    invalid_values[key] = value
                    continue
            changes[key] = value
    if not field_errors:
        try:
            await store.set_many(changes)
        except SettingsError as exc:
            errors.append(str(exc))
    failed = bool(errors or field_errors)
    values = await store.all()
    if failed:
        values.update({key: value for key, value in changes.items() if key not in SECRETS})
        values.update(invalid_values)
    resp = await render(request, "_settings_form.html", groups=_groups(values, await store.sources()), errors=errors,
                        field_errors=field_errors, saved=not failed, status_code=422 if failed else 200)
    return resp


# ------------------------------------------------------------------ notifications
async def _notify_ctx(request: Request, values: dict) -> dict:
    out = request.app.state.pipeline.outbox
    sources = await request.app.state.settings_store.sources()
    def state(key: str) -> str:
        if not values.get(key):
            return "not set"
        return "set (from the environment)" if sources.get(key) == "env" else "set (saved)"
    return {"outbox": await out.summary(),
            "tokens": {"ntfy": state("notify.ntfy_token"), "discord": state("notify.discord_webhook")},
            "ntfy_on": bool(values["notify.ntfy_url"]) and values["notify.ntfy_enabled"],
            "discord_on": bool(values["notify.discord_webhook"]) and values["notify.discord_enabled"]}


async def _test_message(app, target: str) -> str:
    """Send a REAL test message and say what the server answered. Raises with a readable reason on failure."""
    from ..pipeline.notify import discord_hook, explain_http, ntfy_headers, ntfy_target
    cfg = await app.state.settings_store.all()
    async with httpx.AsyncClient(timeout=15, transport=getattr(app.state, "notify_transport", None)) as http:
        if target == "ntfy":
            url, token = ntfy_target(cfg)
            if not url:
                raise RuntimeError("No ntfy URL is set (or ntfy is switched off). Save one above, then test.")
            topic = cfg["notify.ntfy_topic"] or "Manga_Updates"
            try:
                resp = await http.post(url, json={"topic": topic, "title": "Manga Manager test",
                                                  "message": "If you can read this, ntfy notifications work."},
                                       headers=ntfy_headers(token))
            except httpx.HTTPError as exc:
                raise RuntimeError(f"Could not reach ntfy: {type(exc).__name__}: {exc}") from None
            if resp.status_code >= 400:
                raise RuntimeError(explain_http("ntfy", resp.status_code, resp.text, bool(token)))
            return f"Test message published to topic “{topic}” (HTTP {resp.status_code})."
        hook = discord_hook(cfg)
        if not hook:
            raise RuntimeError("No Discord webhook is set (or Discord is switched off). Save one above, then test.")
        try:
            resp = await http.post(hook, json={"username": "Manga updates", "embeds": [{
                "title": "Manga Manager test", "description": "If you can read this, Discord notifications work.",
                "color": 0xF5C542}]})
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Could not reach Discord: {type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise RuntimeError(explain_http("discord", resp.status_code, resp.text).replace(hook, "the webhook"))
        return f"Test card posted to Discord (HTTP {resp.status_code})."


@router.post("/outbox/retry")
async def retry_failed(request: Request, _: Session = Depends(admin_write)):
    svc = request.app.state.pipeline
    n = await svc.outbox.retry_failed()
    if n:
        svc.trigger("outbox")
    values = await request.app.state.settings_store.all()
    resp = await render(request, "_notify_panel.html", **await _notify_ctx(request, values))
    resp.headers["HX-Trigger"] = json.dumps({"mm-toast": {
        "message": f"{n} notification{'s' if n != 1 else ''} queued again." if n else "Nothing failed.", "kind": "info"}})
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
    elif target in ("ntfy", "discord"):
        from ..pipeline.notify import discord_hook, ntfy_target
        cfg = await app.state.settings_store.all()
        if not (ntfy_target(cfg)[0] if target == "ntfy" else discord_hook(cfg)):
            what = "ntfy URL" if target == "ntfy" else "Discord webhook"
            result = {"ok": None, "detail": f"No {what} set (or it is switched off). Save one above, then test.", "ms": 0}
        else:
            result = await _timed(_test_message(app, target))
    else:
        return Response("Unknown connection", status_code=404)
    return await render(request, "_test_result.html", result=result, target=target)
