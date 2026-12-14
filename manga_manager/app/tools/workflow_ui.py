"""Workflow tab pages and htmx fragments. Reads are open to every signed-in user, writes are admin-only."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from ..ui.render import render
from ..ui.session import Session, admin_write, require_login
from .models import AuditLog
from .ui_common import page, toast
from .workflow import ANCHORS, OVERRIDES, STEP_TYPES, StepError, build_graph

router = APIRouter(prefix="/tools/workflow", include_in_schema=False)


def wf(request: Request):
    return request.app.state.tools.workflow


async def _graph_ctx(request: Request) -> dict:
    w = wf(request)
    svc = request.app.state.pipeline
    values = await w.override_values()
    guard = None
    try:
        guard = await asyncio.wait_for(svc.guard.status(("suwayomi", "kavita")), 0.8)
    except Exception:  # noqa: BLE001 - the graph is useful without the connection state
        pass
    graph = build_graph(values, await w.load_steps(), await w.libraries(), await w.last_run(), guard,
                        await w.pending_outbox())
    return {"g": graph, "overridden": await w.overridden(), "anchors": ANCHORS, "step_types": STEP_TYPES}


async def _audit_ctx(request: Request, limit: int = 25) -> dict:
    async with request.app.state.sessionmaker() as s:
        rows = list((await s.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))).scalars())
    return {"audit": rows}


@router.get("")
async def workflow_page(request: Request, _: Session = Depends(require_login)):
    return await page(request, "tools/workflow.html", "workflow", "Workflow", **await _graph_ctx(request),
                      **await _audit_ctx(request))


@router.get("/graph")
async def graph_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "tools/_wf_graph.html", **await _graph_ctx(request))


@router.get("/audit")
async def audit_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "tools/_wf_audit.html", **await _audit_ctx(request))


async def _graph_response(request: Request, message: str | None = None, **events):
    resp = await render(request, "tools/_wf_graph.html", **await _graph_ctx(request))
    resp.headers.update(toast(message, "info", **{"wf-changed": True, **events}) if message else {})
    return resp


@router.post("/settings")
async def save_settings(request: Request, sess: Session = Depends(admin_write)):
    form = await request.form()
    values = {}
    for key, (kind, _lo, _hi) in OVERRIDES.items():
        if f"present:{key}" in form:
            values[key] = form.get(key) if kind == "int" else form.get(key) in ("on", "true", "1")
    try:
        await wf(request).save_overrides(values, actor=sess.user.username)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return await _graph_response(request, "Saved. It applies from the next run.")


@router.post("/reset")
async def reset(request: Request, sess: Session = Depends(admin_write)):
    await wf(request).reset_overrides(actor=sess.user.username)
    return await _graph_response(request, "Back to the default settings.")


def _form_ctx(step: dict | None, anchor: str, error: str = "") -> dict:
    types = [{"key": k, "label": v["label"], "fields": v["fields"]} for k, v in STEP_TYPES.items()
             if anchor in v["anchors"]]
    return {"step": step, "anchor": anchor, "anchors": ANCHORS, "types": types, "error": error}


@router.get("/steps/new")
async def new_step_form(request: Request, anchor: str, _: Session = Depends(admin_write)):
    if anchor not in ANCHORS:
        raise HTTPException(400, "Unknown position")
    return await render(request, "tools/_wf_step_form.html", **_form_ctx(None, anchor))


@router.get("/steps/{step_id}/edit")
async def edit_step_form(step_id: str, request: Request, _: Session = Depends(admin_write)):
    step = next((s for s in await wf(request).load_steps() if s["id"] == step_id), None)
    if step is None:
        raise HTTPException(404, "That step no longer exists")
    return await render(request, "tools/_wf_step_form.html", **_form_ctx(step, step["anchor"]))


async def _read_step(request: Request) -> dict:
    form = await request.form()
    kind = str(form.get("type") or "")
    params = {name: form.get(f"{kind}.{name}") for name, _l, _r in STEP_TYPES.get(kind, {"fields": []})["fields"]}
    return {"type": kind, "anchor": form.get("anchor"), "params": params}


async def _save_step(request: Request, sess: Session, step_id: str | None):
    raw = await _read_step(request)
    try:
        if step_id:
            await wf(request).edit_step(step_id, raw, actor=sess.user.username)
        else:
            await wf(request).add_step(raw, actor=sess.user.username)
    except (ValueError, StepError) as exc:
        existing = next((s for s in await wf(request).load_steps() if s["id"] == step_id), None) if step_id else None
        resp = await render(request, "tools/_wf_step_form.html", status_code=422,
                            **_form_ctx(existing or {**raw, "id": step_id}, str(raw["anchor"] or ""), str(exc)))
        resp.headers.update({"HX-Retarget": "#wf-step-body", "HX-Reswap": "innerHTML"})
        return resp
    return await _graph_response(request, "Step saved.", **{"mm-saved": True})


@router.post("/steps")
async def create_step(request: Request, sess: Session = Depends(admin_write)):
    return await _save_step(request, sess, None)


@router.post("/steps/{step_id}")
async def update_step(step_id: str, request: Request, sess: Session = Depends(admin_write)):
    return await _save_step(request, sess, step_id)


@router.post("/steps/{step_id}/toggle")
async def toggle_step(step_id: str, request: Request, sess: Session = Depends(admin_write)):
    try:
        await wf(request).toggle_step(step_id, actor=sess.user.username)
    except StepError as exc:
        raise HTTPException(404, str(exc)) from None
    return await _graph_response(request)


@router.delete("/steps/{step_id}")
async def delete_step(step_id: str, request: Request, sess: Session = Depends(admin_write)):
    await wf(request).delete_step(step_id, actor=sess.user.username)
    return await _graph_response(request, "Step removed.")
