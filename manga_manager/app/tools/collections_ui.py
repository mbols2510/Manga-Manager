"""Collections pages: /tools/collections."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ..clients.kavita import KavitaError
from ..ui.render import render
from .cbz_pages import tool_page
from ..ui.session import Session, admin_write, require_admin_session, require_login
from .collections import (FIELD_CHOICES, MATCH_CHOICES, CollectionsService, RuleError, kavita_collections,
                          kavita_metadata_lists)

router = APIRouter(prefix="/tools/collections", include_in_schema=False)

FIELD_LABEL = {"genres": "Genres", "tags": "Tags", "name": "Series name", "author": "Author", "status": "Status",
               "age_rating": "Age rating", "library": "Library"}
MATCH_LABEL = {"contains": "Contains", "exact": "Is exactly", "regex": "Regular expression"}


def svc(request: Request) -> CollectionsService:
    return request.app.state.collections


def _saved(message: str) -> dict:
    return {"HX-Trigger": json.dumps({"rules-changed": True, "mm-saved": True, "mm-toast": message})}


async def _kavita_collections(request: Request) -> list[dict]:
    k = request.app.state.kavita
    if not k.configured:
        return []
    # page renders never wait long on Kavita: a cached (even stale) list at once, else at most 1.5 s, else the ids
    raw = await k.cache.get_soft("kavita:collections", lambda: kavita_collections(k), 1.5, [])
    try:
        return [{"id": int(c["id"]), "title": c.get("title") or f"#{c['id']}"} for c in raw or []]
    except Exception:  # noqa: BLE001 - the form falls back to a number field
        return []


async def _rules_ctx(request: Request) -> dict:
    s = svc(request)
    titles = {c["id"]: c["title"] for c in await _kavita_collections(request)}
    return {"rules": await s.rules(), "titles": titles, "field_label": FIELD_LABEL, "match_label": MATCH_LABEL}


@router.get("")
async def page(request: Request, _: Session = Depends(require_login)):
    s = svc(request)
    return await tool_page(request, "collections.html", "collections", "Collections",
                        history=await s.history(10), state=s.state, **await _rules_ctx(request))


@router.get("/rules")
async def rules_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_col_rules.html", **await _rules_ctx(request))


@router.get("/history")
async def history_fragment(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_col_history.html", history=await svc(request).history(10))


@router.get("/status")
async def status(request: Request, _: Session = Depends(require_login)):
    s = svc(request)
    resp = await render(request, "_col_status.html", state=s.state, last=(await s.history(1) or [None])[0])
    if not s.state["running"] and request.query_params.get("was") == "1":
        resp.headers["HX-Trigger"] = json.dumps({"runs-changed": True})
    return resp


async def _form(request: Request, form: dict, rule_id: int | None = None, error: str = "", status_code: int = 200):
    lists = {}
    k = request.app.state.kavita
    if k.configured:
        try:
            lists = await kavita_metadata_lists(k)
        except Exception:  # noqa: BLE001
            lists = {}
    return await render(request, "_col_form.html", status_code=status_code, form=form, rule_id=rule_id, error=error,
                        collections=await _kavita_collections(request), lists=lists, fields=FIELD_CHOICES,
                        field_label=FIELD_LABEL, matches=MATCH_CHOICES, match_label=MATCH_LABEL)


def _from_post(form) -> dict:
    return {"name": form.get("name"), "keywords": form.get("keywords") or "", "fields": form.getlist("fields"),
            "match": form.get("match"), "collection_id": form.get("collection_id"),
            "enabled": form.get("enabled") == "on", "remove_stale": form.get("remove_stale") == "on"}


@router.get("/rules/new")
async def new_form(request: Request, _: Session = Depends(require_admin_session)):
    return await _form(request, {"name": "", "keywords": "", "fields": ["genres", "tags"], "match": "contains",
                                 "collection_id": "", "enabled": True, "remove_stale": False})


@router.get("/rules/{rule_id}/edit")
async def edit_form(rule_id: int, request: Request, _: Session = Depends(require_admin_session)):
    rule = next((r for r in await svc(request).rules() if r.id == rule_id), None)
    if rule is None:
        raise HTTPException(404, "Rule not found")
    return await _form(request, {"name": rule.name, "keywords": "\n".join(rule.keywords), "fields": rule.fields,
                                 "match": rule.match, "collection_id": rule.collection_id, "enabled": rule.enabled,
                                 "remove_stale": rule.remove_stale}, rule_id)


@router.post("/rules")
async def create(request: Request, _: Session = Depends(admin_write)):
    data = _from_post(await request.form())
    try:
        await svc(request).add_rule(data)
    except RuleError as exc:
        return await _form(request, {**data, "keywords": data["keywords"]}, None, str(exc), 422)
    return Response(status_code=204, headers=_saved("Rule added"))


@router.post("/rules/{rule_id}")
async def update(rule_id: int, request: Request, _: Session = Depends(admin_write)):
    data = _from_post(await request.form())
    try:
        await svc(request).update_rule(rule_id, data)
    except RuleError as exc:
        return await _form(request, data, rule_id, str(exc), 422)
    except KeyError:
        raise HTTPException(404, "Rule not found") from None
    return Response(status_code=204, headers=_saved("Rule saved"))


@router.post("/rules/{rule_id}/toggle")
async def toggle(rule_id: int, request: Request, _: Session = Depends(admin_write)):
    try:
        await svc(request).toggle_rule(rule_id)
    except KeyError:
        raise HTTPException(404, "Rule not found") from None
    return Response(status_code=204, headers={"HX-Trigger": json.dumps({"rules-changed": True})})


@router.delete("/rules/{rule_id}")
async def delete(rule_id: int, request: Request, _: Session = Depends(admin_write)):
    await svc(request).delete_rule(rule_id)
    return Response(status_code=204, headers=_saved("Rule removed"))


@router.post("/run")
async def run(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    s = svc(request)
    if s.state["running"] or s.lock.locked():
        raise HTTPException(409, "A run is already in progress")
    rid = str(form.get("rule_id") or "")
    task = asyncio.create_task(s.run(dry_run=form.get("dry_run") == "1", trigger="dashboard",
                                     only_rule=int(rid) if rid.isdigit() else None), name="collections-run")
    request.app.state.bg_tasks.add(task)
    task.add_done_callback(request.app.state.bg_tasks.discard)
    s.state.update(running=True, progress="Starting")
    return await render(request, "_col_status.html", state=s.state, last=(await s.history(1) or [None])[0])
