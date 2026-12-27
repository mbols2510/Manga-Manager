"""Suwayomi pages: the library, and running Suwayomi from here (scans, sources, downloads, categories)."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ..clients.suwayomi import SuwayomiError, source_label
from ..pipeline.suwa_scan import JOB, MAX_STRIKES
from ..tools.ui_common import toast
from .render import render
from .session import Session, admin_write, require_login
from .updates import suwayomi_link_base

router = APIRouter(prefix="/suwayomi", include_in_schema=False)
NONE = "(none)"   # filter value for manga without a category
RULES = ("UNSET", "INCLUDE", "EXCLUDE")
QUEUE_SHOWN = 200   # a queue can hold thousands of chapters and is redrawn every few seconds


async def _page(request: Request, template: str, tab: str, **ctx):
    return await render(request, template, active="suwayomi", page_title="Suwayomi", tab=tab, **ctx)


async def _fragment(request: Request, template: str, ctx: dict, message: str = "", kind: str = "info"):
    """A redrawn part of a page, with a toast when there is something to say."""
    resp = await render(request, template, **ctx)
    if message:
        resp.headers.update(toast(message, kind))
    return resp


def _said(message: str, kind: str = "info") -> Response:
    return Response(status_code=204, headers=toast(message, kind))


# ------------------------------------------------------------------ library
@router.get("")
async def library_page(request: Request, library: str = "", source: str = "", deprecated: str = "",
                       _: Session = Depends(require_login)):
    client = request.app.state.suwayomi
    error, manga = "", []
    try:
        manga = await client.library()
    except SuwayomiError as exc:
        error = str(exc)
    libraries = sorted({c for m in manga for c in m["categories"]}, key=str.casefold)
    if any(not m["categories"] for m in manga):
        libraries.append(NONE)
    sources = sorted({(m["source_id"], source_label(m)) for m in manga}, key=lambda s: s[1].casefold())
    shown = sorted((m for m in manga
                    if (not library or library in m["categories"] or (library == NONE and not m["categories"]))
                    and (not source or m["source_id"] == source)
                    and (not deprecated or m["deprecated"])), key=lambda m: m["title"].casefold())
    return await _page(request, "suwayomi.html", "library", error=error, manga=shown, total=len(manga),
                       libraries=libraries, sources=sources, source_label=source_label,
                       disabled=(await request.app.state.suwa_scan.state())["disabled"],
                       suwayomi_url=await suwayomi_link_base(request),
                       f={"library": library, "source": source, "deprecated": deprecated})


@router.get("/icon/{source_id}")
async def icon(source_id: str, request: Request, _: Session = Depends(require_login)):
    try:
        found = await request.app.state.suwayomi.source_icon(source_id)
    except SuwayomiError:
        found = None
    if not found:
        return Response(status_code=404)
    # an SVG can carry script: opened on its own it must not run as this site
    return Response(found[0], media_type=found[1], headers={
        "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox"})


# ------------------------------------------------------------------ scans
async def _source_names(request: Request) -> tuple[dict[str, str], str]:
    """{source id: name} and why Suwayomi could not be asked."""
    try:
        return {s["id"]: f"{s['name']} ({s['lang'].upper()})" if s["lang"] else s["name"]
                for s in await request.app.state.suwayomi.sources()}, ""
    except SuwayomiError as exc:
        return {}, str(exc)


async def _status_ctx(request: Request) -> dict:
    engine = request.app.state.suwa_scan
    names, error = await _source_names(request)
    return {"running": request.app.state.runner.is_running(JOB) or engine.progress is not None, "progress": engine.progress,
            "state": await engine.state(), "names": names, "error": error}


async def _switch_ctx(request: Request) -> dict:
    store = request.app.state.settings_store
    return {"enabled": await store.get("suwayomi.scan_enabled"),
            "hours": min(max(await store.get("suwayomi.scan_interval_hours"), 1), 168)}


@router.get("/scans")
async def scans_page(request: Request, _: Session = Depends(require_login)):
    return await _page(request, "suwayomi/scans.html", "scans", **await _status_ctx(request),
                       **await _switch_ctx(request))


@router.get("/scans/status")
async def scan_status(request: Request, _: Session = Depends(require_login)):
    return await render(request, "suwayomi/_scan_status.html", **await _status_ctx(request))


@router.post("/scans/enable")
async def enable(request: Request, _: Session = Depends(admin_write)):
    on = bool((await request.form()).get("on"))
    message, kind = f"Scanning is {'on' if on else 'off'}.", "ok"
    try:
        await request.app.state.suwa_scan.enable(on)
    except SuwayomiError as exc:
        message, kind = f"Scanning was not switched {'on' if on else 'off'}. {exc}", "error"
    return await _fragment(request, "suwayomi/_scan_switch.html", await _switch_ctx(request), message, kind)


@router.post("/scans/interval")
async def interval(request: Request, _: Session = Depends(admin_write)):
    raw = str((await request.form()).get("hours") or "")
    if not (raw.isdecimal() and 1 <= int(raw) <= 168):
        return _said("Enter a whole number of hours from 1 to 168.", "error")
    await request.app.state.settings_store.set_many({"suwayomi.scan_interval_hours": int(raw)})
    return _said("Interval saved.", "ok")


@router.post("/scans/stop")
async def stop_scan(request: Request, _: Session = Depends(admin_write)):
    request.app.state.suwa_scan.stop()
    return await _fragment(request, "suwayomi/_scan_status.html", await _status_ctx(request),
                           "Stopping after the manga being checked.")


@router.post("/scan")
async def scan_now(request: Request, _: Session = Depends(admin_write)):
    """Scan now: the whole library, one source (source_id) or one manga (manga_id)."""
    form = await request.form()
    source_id = str(form.get("source_id") or "") or None
    raw = str(form.get("manga_id") or "")
    manga_id = int(raw) if raw.isdecimal() else None
    engine = request.app.state.suwa_scan
    off = (await engine.state())["disabled"]
    if manga_id is not None:
        try:
            owner = next((m["source_id"] for m in await request.app.state.suwayomi.library() if m["id"] == manga_id), "")
        except SuwayomiError as exc:
            return _said(str(exc), "error")
    else:
        owner = source_id
    if owner in off:
        return _said("That source is switched off. Switch it on under Sources first.", "error")
    if engine.request(source_id=source_id, manga_id=manga_id):
        request.app.state.pipeline.trigger(JOB)
        await asyncio.sleep(0)      # let the job take its lock, so the page shows it as running
        message, kind = "Scan started.", "ok"
    else:
        message, kind = "A scan is already running.", "info"
    if request.headers.get("hx-target") != "sw-scan-status":
        return _said(message, kind)
    return await _fragment(request, "suwayomi/_scan_status.html", await _status_ctx(request), message, kind)


# ------------------------------------------------------------------ sources and extensions
async def _sources_ctx(request: Request) -> dict:
    client = request.app.state.suwayomi
    state = await request.app.state.suwa_scan.state()
    try:
        manga = await client.library()
        sources = {s["id"]: s for s in await client.sources()}
        extensions = {e["pkg"]: e for e in await client.extensions()}
    except SuwayomiError as exc:
        return {"error": str(exc), "rows": [], "updates": 0}
    rows: dict[str, dict] = {}
    for m in manga:
        row = rows.setdefault(m["source_id"], {"id": m["source_id"], "name": source_label(m), "count": 0,
                                               "missing": m["deprecated"] == "missing"})
        row["count"] += 1
    for sid, row in rows.items():
        ext = extensions.get(sources.get(sid, {}).get("pkg"), {})
        row.update(pkg=ext.get("pkg", ""), has_update=ext.get("has_update", False), obsolete=ext.get("obsolete", False),
                   off=state["disabled"].get(sid), problem=state["errors"].get(sid))
    return {"error": "", "rows": sorted(rows.values(), key=lambda r: r["name"].casefold()), "strikes": MAX_STRIKES,
            "updates": sum(e["has_update"] for e in extensions.values() if e["installed"])}


@router.get("/sources")
async def sources_page(request: Request, _: Session = Depends(require_login)):
    return await _page(request, "suwayomi/sources.html", "sources", **await _sources_ctx(request))


@router.post("/sources/{source_id}")
async def set_source(source_id: str, request: Request, _: Session = Depends(admin_write)):
    on = bool((await request.form()).get("on"))
    message, kind = f"Source switched {'on' if on else 'off'}.", "ok"
    try:
        await request.app.state.suwa_scan.set_source(source_id, on)
    except SuwayomiError as exc:    # the switch is saved first, only clearing the queue can fail
        message, kind = f"Source switched off, but its queued chapters could not be removed. {exc}", "error"
    return await _fragment(request, "suwayomi/_sources.html", await _sources_ctx(request), message, kind)


@router.post("/extensions/check")
async def check_extensions(request: Request, _: Session = Depends(admin_write)):
    message, kind = "Checked for updates.", "ok"
    try:
        await request.app.state.suwayomi.refresh_extensions()
        request.app.state.suwayomi.cache.invalidate("suwayomi:sources")
    except SuwayomiError as exc:
        message, kind = f"Could not check for updates. {exc}", "error"
    return await _fragment(request, "suwayomi/_sources.html", await _sources_ctx(request), message, kind)


@router.post("/extensions/update")
async def update_extensions(request: Request, _: Session = Depends(admin_write)):
    """One extension (pkg), or every installed one that has an update."""
    pkg = str((await request.form()).get("pkg") or "")
    client = request.app.state.suwayomi
    try:
        pkgs = [e["pkg"] for e in await client.extensions()
                if e["installed"] and e["has_update"] and pkg in ("", e["pkg"])]
        await client.update_extensions(pkgs)
        message, kind = (f"Updated {len(pkgs)} extension{'' if len(pkgs) == 1 else 's'}.", "ok") if pkgs \
            else ("Nothing to update.", "info")
    except SuwayomiError as exc:
        message, kind = f"Could not update. {exc}", "error"
    return await _fragment(request, "suwayomi/_sources.html", await _sources_ctx(request), message, kind)


# ------------------------------------------------------------------ downloads
async def _queue_ctx(request: Request) -> dict:
    try:
        queue = await request.app.state.suwayomi.queue()
    except SuwayomiError as exc:
        return {"error": str(exc), "items": [], "total": 0, "failed": 0, "started": False}
    items = queue["items"]
    return {"error": "", "items": items[:QUEUE_SHOWN], "total": len(items), "started": queue["state"] == "STARTED",
            "failed": sum(i["state"] == "ERROR" for i in items)}


@router.get("/downloads")
async def downloads_page(request: Request, _: Session = Depends(require_login)):
    return await _page(request, "suwayomi/downloads.html", "downloads", **await _queue_ctx(request))


@router.get("/downloads/queue")
async def queue_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "suwayomi/_queue.html", **await _queue_ctx(request))


async def _retry_failed(request: Request) -> str:
    """Take the failed chapters out and queue them again. Any that cannot be queued are kept for the next scan."""
    client = request.app.state.suwayomi
    failed = [i for i in (await client.queue())["items"] if i["state"] == "ERROR"]
    if not failed:
        return "Nothing failed."
    engine = request.app.state.suwa_scan
    sources = {m["id"]: m["source_id"] for m in await client.library()}
    for i in failed:      # kept until they are back in the queue
        await engine.keep([i["chapter_id"]], sources.get(i["manga_id"], ""))
    await client.dequeue([i["chapter_id"] for i in failed])
    await client.enqueue_downloads([i["chapter_id"] for i in failed])
    await engine.forget([i["chapter_id"] for i in failed])
    return f"Queued {len(failed)} failed chapter{'' if len(failed) == 1 else 's'} again."


@router.post("/downloads/{action}")
async def downloader(action: str, request: Request, _: Session = Depends(admin_write)):
    client = request.app.state.suwayomi
    if action not in ("start", "stop", "clear", "retry"):
        raise HTTPException(404, "Unknown action")
    kind = "ok"
    try:
        if action == "start" and not (await client.queue())["items"]:
            message, kind = "Nothing is queued.", "info"   # Suwayomi does not answer a start with an empty queue
        elif action == "start":
            await client.start_downloader()
            message = "Downloads started."
        elif action == "stop":
            await client.stop_downloader()
            message = "Downloads stopped."
        elif action == "clear":
            queued = [i["chapter_id"] for i in (await client.queue())["items"]]
            await client.clear_downloader()
            await request.app.state.suwa_scan.forget(queued)
            message = "Queue cleared."
        else:
            message = await _retry_failed(request)
    except SuwayomiError as exc:
        message, kind = f"Suwayomi did not confirm that. Check the queue in a moment. {exc}", "error"
    return await _fragment(request, "suwayomi/_queue.html", await _queue_ctx(request), message, kind)


@router.post("/downloads/item/{chapter_id}/{action}")
async def queue_item(chapter_id: int, action: str, request: Request, _: Session = Depends(admin_write)):
    client = request.app.state.suwayomi
    if action not in ("top", "remove"):
        raise HTTPException(404, "Unknown action")
    message, kind = "Moved to the top." if action == "top" else "Removed from the queue.", "ok"
    try:
        if action == "top":
            await client.move_to_top(chapter_id)
        else:
            await client.dequeue([chapter_id])
            await request.app.state.suwa_scan.forget([chapter_id])
    except SuwayomiError as exc:
        message, kind = f"Suwayomi did not confirm that. {exc}", "error"
    return await _fragment(request, "suwayomi/_queue.html", await _queue_ctx(request), message, kind)


# ------------------------------------------------------------------ categories
async def _categories_ctx(request: Request) -> dict:
    try:
        return {"error": "", "categories": await request.app.state.suwayomi.category_flags()}
    except SuwayomiError as exc:
        return {"error": str(exc), "categories": []}


@router.get("/categories")
async def categories_page(request: Request, _: Session = Depends(require_login)):
    return await _page(request, "suwayomi/categories.html", "categories", **await _categories_ctx(request))


@router.post("/categories/{category_id}")
async def set_category(category_id: int, request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    in_update, in_download = form.get("in_update"), form.get("in_download")
    message, kind = "Category saved.", "ok"
    if in_update not in RULES or in_download not in RULES:
        message, kind = "Choose Default, Include or Exclude.", "error"
    else:
        try:
            await request.app.state.suwayomi.set_category(category_id, in_update, in_download)
        except SuwayomiError as exc:
            message, kind = f"Category not saved. {exc}", "error"
    return await _fragment(request, "suwayomi/_categories.html", await _categories_ctx(request), message, kind)
