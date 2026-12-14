"""Doubles tab pages and htmx fragments. Reads are open to every signed-in user, writes are admin-only."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..ui.render import render
from ..ui.session import Session, _secret, admin_write, require_login
from .doubles import Busy, compress_chapters
from .ui_common import human_size, page, toast

router = APIRouter(prefix="/tools/doubles", include_in_schema=False)
TOKEN_MAX_AGE = 900


def svc(request: Request):
    return request.app.state.tools.doubles


async def _signer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(await _secret(request), salt="doubles-bulk-preview")


def _series_rows(series: dict, names: dict) -> list[dict]:
    rows = []
    for s in sorted(series.values(), key=lambda s: (s.get("name") or "").lower()):
        rows.append({"id": s["id"], "name": s.get("name") or f"Series {s['id']}", "library": names.get(s.get("libraryId")),
                     "count": len(s["chapters"]), "range": compress_chapters(s["chapters"])})
    return rows


async def _status_ctx(request: Request, tries: int = 0, count: int | None = None) -> dict:
    """`tries`: extra polls to make after a job was queued, since it may take a moment to actually start. `count`: the
    number of flagged series when the caller already has them (spares one more read of the stored scan)."""
    status = await svc(request).status(count)
    return {"st": status, "busy": status["scanning"] or status["bulk"]["running"], "tries": max(tries, 0),
            "sig": _signature(status)}


def _signature(status: dict) -> str:
    """Changes whenever a check finishes (or fails): the status bar compares it to tell the list to reload."""
    return f"{status.get('lastScan') or ''}|{status.get('lastError') or ''}"


async def _list_ctx(request: Request) -> dict:
    tool = svc(request)
    series, names = await asyncio.gather(tool.load_series(), tool.library_names())
    return {"rows": _series_rows(series, names), "oob": False, "n_series": len(series)}


async def _trash_ctx(request: Request) -> dict:
    tool = svc(request)
    return {"items": await tool.trash_list(), "size": human_size, "retention": int(
        await tool.settings.get("dc.trash_retention_days") or 0)}


@router.get("")
async def doubles_page(request: Request, _: Session = Depends(require_login)):
    lst = await _list_ctx(request)
    # the trash list loads by itself right after the page (a fragment), so it never delays the first paint
    return await page(request, "tools/doubles.html", "doubles", "Doubles",
                      **await _status_ctx(request, count=lst["n_series"]), **lst, items=None, size=human_size, retention=0)


@router.get("/status")
async def status_fragment(request: Request, tries: int = 0, seen: str | None = None, was: int = 0,
                          _: Session = Depends(require_login)):
    """The status bar polls this. When a check or a bulk run has finished since the bar was drawn (`was`: it was
    busy; `seen`: the signature it showed), tell the list, trash and counters to reload (dc-changed)."""
    ctx = await _status_ctx(request, tries)
    finished = not ctx["busy"] and bool(was or (seen is not None and seen != ctx["sig"]))
    if finished:
        ctx["tries"] = 0            # the job we were waiting for is done: back to the slow idle poll
    resp = await render(request, "tools/_dc_status.html", **ctx)
    if finished:
        resp.headers["HX-Trigger"] = json.dumps({"dc-changed": True})
    return resp


@router.get("/list")
async def list_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "tools/_dc_list.html", **{**await _list_ctx(request), "oob": True})


@router.post("/scan")
async def scan(request: Request, _: Session = Depends(admin_write)):
    tool = svc(request)
    if tool.bulk.running:
        raise HTTPException(409, "Bulk processing is running. Wait for it to finish.")
    request.app.state.tools.trigger("dc-scan")
    resp = await render(request, "tools/_dc_status.html", **await _status_ctx(request, 5))
    resp.headers.update(toast("Looking for doubles…", "info"))
    return resp


async def _chapter_block_ctx(request: Request, series: dict | None, series_id: int) -> dict:
    """`notes`: chapter id -> why "Process all" would leave that chapter alone (exact reason), read from the disk."""
    notes = await svc(request).chapter_notes(series) if series else {}
    return {"series": series, "series_id": series_id, "size": human_size, "notes": notes}


@router.get("/series/{series_id}")
async def series_detail(series_id: int, request: Request, _: Session = Depends(require_login)):
    series = (await svc(request).load_series()).get(str(series_id))
    return await render(request, "tools/_dc_series.html", **await _chapter_block_ctx(request, series, series_id))


@router.post("/series/{series_id}/recheck")
async def recheck(series_id: int, request: Request, _: Session = Depends(admin_write)):
    """Re-read this series from Kavita and the disk. A copy deleted by hand is dropped; Kavita is asked to rescan."""
    tool = svc(request)
    if tool.scanning or tool.bulk.running:
        raise HTTPException(409, "A scan or bulk operation is running. Wait for it to finish.")
    series = (await tool.load_series()).get(str(series_id)) or {}
    out = await tool.recheck_series(series_id, series.get("libraryId"))
    series = (await tool.load_series()).get(str(series_id))
    resp = await render(request, "tools/_dc_series.html", **await _chapter_block_ctx(request, series, series_id))
    if not out["found"]:
        text = "No doubles left in this series."
    else:
        text = "Rechecked."
    if out["missing"]:
        text += f" {out['missing']} file{'s' if out['missing'] != 1 else ''} deleted from the disk "
        text += "dropped; Kavita is rescanning." if out["rescanned"] else "dropped (Kavita could not be asked to rescan)."
    resp.headers.update(toast(text, "info", **{"dc-changed": True}))
    return resp


@router.post("/series/{series_id}/chapters/{chapter_id}/remediate")
async def remediate(series_id: int, chapter_id: int, request: Request, sess: Session = Depends(admin_write)):
    tool = svc(request)
    form = await request.form()
    try:
        keep = int(form.get("keep", ""))
    except ValueError:
        raise HTTPException(400, "Choose the file to keep.") from None
    try:
        res = await tool.remediate_chapter(series_id, chapter_id, keep, actor=sess.user.username)
    except Busy as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if res["moved"]:
        tool.spawn(tool.after_fix(series_id, res["libraryId"],
                                  [{"chapterId": chapter_id, "expectedPages": res["expectedPages"]}]))
    series = (await tool.load_series()).get(str(series_id))
    resp = await render(request, "tools/_dc_series.html", **await _chapter_block_ctx(request, series, series_id))
    n = len(res["moved"])
    resp.headers.update(toast(f"{n} file{'s' if n != 1 else ''} moved to the trash.", "info",
                              **{"dc-changed": True}))
    return resp


# ------------------------------------------------------------------ process all
@router.post("/bulk/preview")
async def bulk_preview(request: Request, sess: Session = Depends(admin_write)):
    tool = svc(request)
    raw = request.query_params.get("series_id")
    if raw is not None and not raw.isdigit():
        raise HTTPException(400, "Invalid series")
    sid = int(raw) if raw is not None else None
    try:
        plan = await tool.bulk.preview(sid)
    except Busy as exc:
        raise HTTPException(409, str(exc)) from None
    token = (await _signer(request)).dumps({"fp": plan["fingerprint"], "u": sess.user.id, "sid": sid})
    scope = None
    if sid is not None:
        scope = ((await tool.load_series()).get(str(sid)) or {}).get("name") or f"Series {sid}"
    return await render(request, "tools/_dc_preview.html", plan=plan, token=token, size=human_size, scope=scope)


@router.post("/bulk/apply")
async def bulk_apply(request: Request, sess: Session = Depends(admin_write)):
    tool = svc(request)
    form = await request.form()
    token = form.get("token")
    if not isinstance(token, str):
        raise HTTPException(400, "Review a preview before applying.")
    try:
        data = (await _signer(request)).loads(token, max_age=TOKEN_MAX_AGE)
    except SignatureExpired:
        raise HTTPException(409, "The preview expired. Open a new preview.") from None
    except BadSignature:
        raise HTTPException(400, "Invalid preview. Open a new preview.") from None
    if data.get("u") != sess.user.id:
        raise HTTPException(403, "This preview belongs to another session.")
    selections, force = [], {}
    for name, value in form.multi_items():
        if name.startswith("force:"):          # "Process anyway", ticked per chapter; the file to keep is forcekeep:
            try:
                _, sid, cid = name.split(":")
                force[(int(sid), int(cid))] = int(form.get(f"forcekeep:{sid}:{cid}", ""))
            except ValueError:
                raise HTTPException(400, "Choose the file to keep for every chapter marked Process anyway") from None
        if name.startswith("keep:"):
            _, sid, cid = name.split(":")
            try:
                selections.append({"seriesId": int(sid), "chapterId": int(cid), "keepFileId": int(value)})
            except ValueError:
                raise HTTPException(400, "Invalid chapter choice") from None
    try:
        await tool.bulk.start(data.get("fp"), selections if selections else None, actor=sess.user.username,
                              series_id=data.get("sid"), force=force or None)
    except Busy as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return await render(request, "tools/_dc_bulk_status.html", b=tool.bulk.status())


@router.get("/bulk/status")
async def bulk_status(request: Request, _: Session = Depends(require_login)):
    tool = svc(request)
    b = tool.bulk.status()
    resp = await render(request, "tools/_dc_bulk_status.html", b=b)
    if not tool.bulk.running:
        # finished: close the dialog, say how it went in a toast, and have the list, trash and counters reload
        moved, failed = b["moved"], b["failed"]
        message = f"Processed: {moved} file{'s' if moved != 1 else ''} moved to the trash"
        if failed or b["errors"]:
            message += f", {failed} chapter{'s' if failed != 1 else ''} failed"
            if b["errors"]:
                message += f" ({b['errors'][0][:160]})"
        elif b["warnings"]:
            message += f". {b['warnings'][0][:160]}"
        resp.headers.update(toast(message, "error" if failed or b["errors"] else "info",
                                  **{"dc-changed": True, "mm-saved": True}))
    return resp


# ------------------------------------------------------------------ trash
@router.get("/trash")
async def trash_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "tools/_dc_trash.html", **await _trash_ctx(request), oob=True)


async def _trash_response(request: Request, message: str, kind: str = "info"):
    resp = await render(request, "tools/_dc_trash.html", **await _trash_ctx(request), oob=True)
    resp.headers.update(toast(message, kind, **{"dc-changed": True}))
    return resp


def _no_bulk(request: Request) -> None:
    if svc(request).bulk.running:
        raise HTTPException(409, "Bulk processing is running. Wait for it to finish.")


@router.post("/trash/purge-all")
async def purge_all(request: Request, sess: Session = Depends(admin_write)):
    _no_bulk(request)
    n = await svc(request).purge_all(actor=sess.user.username)
    return await _trash_response(request, f"{n} file{'s' if n != 1 else ''} deleted for good.")


@router.post("/trash/{trash_id}/restore")
async def restore(trash_id: str, request: Request, sess: Session = Depends(admin_write)):
    _no_bulk(request)
    try:
        await svc(request).restore_trash(trash_id, actor=sess.user.username)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return await _trash_response(request, "File restored. Kavita is scanning the series.")


@router.post("/trash/{trash_id}/purge")
async def purge(trash_id: str, request: Request, sess: Session = Depends(admin_write)):
    _no_bulk(request)
    await svc(request).purge_trash([trash_id], actor=sess.user.username)
    return await _trash_response(request, "File deleted for good.")


# ------------------------------------------------------------------ digest
@router.get("/digest/preview")
async def digest_preview(request: Request, _: Session = Depends(require_login)):
    tool = svc(request)
    digest = await tool.digest((await tool.meta()).get("lastDigestSnapshot"))
    return await render(request, "tools/_dc_digest.html", digest=digest)


@router.post("/digest/test")
async def digest_test(request: Request, _: Session = Depends(admin_write)):
    out = await svc(request).send_digest(force=True)
    if out.get("sent"):
        resp = await render(request, "tools/_dc_digest_result.html", ok=True, text="Test digest sent.")
    else:
        why = out.get("error") or out.get("reason") or "not delivered"
        resp = await render(request, "tools/_dc_digest_result.html", ok=False, text=why)
    return resp
