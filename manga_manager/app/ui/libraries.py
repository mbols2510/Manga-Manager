"""Libraries page: mapped libraries, auto-discovered unmapped items, approve wizard, edit/disable/delete, import."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..models import LIBRARY_TYPES, IgnoredItem, Library
from ..validation import check_library_path
from ..services.libraries import (check_path, discover_unmapped, import_legacy_libraries, legacy_config_path,
                                  load_ignored,
                                  rule_matches, suggest_kavita_library)
from .render import render
from .session import Session, admin_write, require_admin_session, require_login

router = APIRouter(prefix="/libraries", include_in_schema=False)

TYPE_LABEL = {"manga": "Manga", "novel": "Novel", "fanfic": "Fanfic"}


def trigger(message: str | None = None, **events) -> dict:
    payload = {"libraries-changed": True, "mm-saved": True, **events}
    if message:
        payload["mm-toast"] = message
    return {"HX-Trigger": json.dumps(payload)}


async def _libraries(request: Request) -> list[Library]:
    async with request.app.state.sessionmaker() as s:
        return list((await s.execute(select(Library).order_by(Library.name, Library.id))).scalars())


async def _source_dir(request: Request) -> str:
    return await request.app.state.settings_store.get("paths.suwayomi_downloads")


async def _kavita_libs(request: Request) -> list[dict]:
    kavita = request.app.state.kavita
    if not kavita.configured:
        return []
    try:
        return await kavita.libraries()
    except Exception:  # noqa: BLE001 - the wizard falls back to a plain number field
        return []


async def _categories(request: Request) -> list[dict]:
    suwayomi = request.app.state.suwayomi
    if not suwayomi.configured:
        return []
    try:
        return await suwayomi.categories()
    except Exception:  # noqa: BLE001
        return []


async def _list_ctx(request: Request) -> dict:
    libs = await _libraries(request)
    source = await _source_dir(request)
    rows = []
    for lib in libs:
        rep = check_path(lib.path, source)
        rows.append({"lib": lib, "errors": rep.errors, "warnings": rep.warnings})
    return {"rows": rows}


# ------------------------------------------------------------------ pages and fragments
@router.get("")
async def libraries_page(request: Request, sess: Session = Depends(require_login)):
    ctx = await _list_ctx(request)
    return await render(request, "libraries.html", active="libraries", page_title="Libraries",
                        type_label=TYPE_LABEL, **ctx)


@router.get("/list")
async def library_list(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_library_list.html", type_label=TYPE_LABEL, **await _list_ctx(request))


@router.get("/unmapped")
async def unmapped(request: Request, _: Session = Depends(require_admin_session)):
    libs = await _libraries(request)
    disc = await discover_unmapped(request.app.state.kavita, request.app.state.suwayomi, libs,
                                   await load_ignored(request.app.state.sessionmaker))
    pairs, kavita_only = disc.grouped()
    return await render(request, "_unmapped.html", pairs=pairs, kavita_only=kavita_only, disc=disc)


@router.post("/ignore")
async def ignore(request: Request, _: Session = Depends(admin_write)):
    """Leave Kavita libraries / Suwayomi categories out of the Unmapped list. `items`: JSON [{source, id, name}]."""
    form = await request.form()
    try:
        items = json.loads(str(form.get("items") or "[]"))
        rows = [(str(i["source"]), str(i["id"]).strip(), str(i.get("name") or "")[:200]) for i in items]
    except (ValueError, KeyError, TypeError):
        return Response("Nothing to ignore", status_code=400)
    if not rows or any(src not in ("kavita", "suwayomi") or not ident for src, ident, _n in rows):
        return Response("Nothing to ignore", status_code=400)
    async with request.app.state.sessionmaker() as s, s.begin():
        for src, ident, name in rows:
            await s.merge(IgnoredItem(source=src, external_id=ident, name=name))
    label = rows[0][2] or rows[0][1]
    return Response(status_code=204, headers={"HX-Trigger": json.dumps(
        {"libraries-changed": True, "mm-toast": f"{label} ignored. It stays under Ignored if you change your mind."})})


@router.post("/unignore")
async def unignore(request: Request, _: Session = Depends(admin_write)):
    form = await request.form()
    source, ident = str(form.get("source") or ""), str(form.get("id") or "")
    async with request.app.state.sessionmaker() as s, s.begin():
        row = await s.get(IgnoredItem, (source, ident))
        if row is None:
            return Response("Not ignored", status_code=404)
        name = row.name or ident
        await s.delete(row)
    return Response(status_code=204, headers={"HX-Trigger": json.dumps(
        {"libraries-changed": True, "mm-toast": f"{name} is back in the list"})})


def _blank_form(**over) -> dict:
    return {"name": "", "category_rule": "", "kavita_library_id": "", "path": "", "type": "manga",
            "notify_topic": "", "intake_path": "", "enabled": True, **over}


async def _form_ctx(request: Request, form: dict, errors: dict | None = None, lib_id: int | None = None, **extra):
    kav = await _kavita_libs(request)
    cats = await _categories(request)
    return {"form": form, "errors": errors or {}, "lib_id": lib_id, "kavita_libs": kav, "categories": cats,
            "types": LIBRARY_TYPES, "type_label": TYPE_LABEL, **extra}


@router.get("/new")
async def new_form(request: Request, category: str = "", kavita_id: str = "",
                   _: Session = Depends(require_admin_session)):
    kav = await _kavita_libs(request)
    kid = int(kavita_id) if kavita_id.strip().isdigit() else None
    chosen = next((k for k in kav if k["id"] == kid), None)
    form = _blank_form(name=category or (chosen["name"] if chosen else ""),
                       category_rule=category, kavita_library_id=str(kid) if kid is not None else "")
    if chosen:
        if chosen["folders"]:
            form["path"] = chosen["folders"][0]
        if chosen["type"] in ("book", "lightNovel"):
            form["type"] = "novel"
    ctx = await _form_ctx(request, form, from_kavita=bool(chosen and chosen["folders"]))
    return await render(request, "_library_form.html", **ctx)


@router.get("/{library_id:int}/edit")
async def edit_form(library_id: int, request: Request, _: Session = Depends(require_admin_session)):
    async with request.app.state.sessionmaker() as s:
        lib = await s.get(Library, library_id)
    if lib is None:
        return Response("Library not found", status_code=404)
    form = {"name": lib.name, "category_rule": lib.category_rule,
            "kavita_library_id": "" if lib.kavita_library_id is None else str(lib.kavita_library_id),
            "path": lib.path, "type": lib.type, "notify_topic": lib.notify_topic or "", "intake_path": lib.intake_path or "",
            "enabled": lib.enabled}
    return await render(request, "_library_form.html", **await _form_ctx(request, form, lib_id=library_id))


@router.get("/check-path")
async def check_path_fragment(request: Request, path: str = "", lib_id: str = "",
                              _: Session = Depends(require_admin_session)):
    libs = await _libraries(request)
    own = int(lib_id) if lib_id.isdigit() else None
    others = [lib.path for lib in libs if lib.id != own]
    rep = check_path(path, await _source_dir(request), others)
    return await render(request, "_path_status.html", rep=rep, empty=not path.strip(),
                        source_set=bool(await _source_dir(request)))


@router.get("/check-rule")
async def check_rule_fragment(request: Request, category_rule: str = "", _: Session = Depends(require_admin_session)):
    rule = category_rule.strip()
    hits = [c["name"] for c in await _categories(request) if rule and rule_matches(rule, c["name"])]
    return await render(request, "_rule_status.html", rule=rule, hits=hits,
                        known=bool(await _categories(request)))


# ------------------------------------------------------------------ writes
def _parse(form_data) -> tuple[dict, dict]:
    """(clean values for the model, errors by field). Form values arrive as strings."""
    get = lambda k: (form_data.get(k) or "").strip()  # noqa: E731
    errors: dict[str, str] = {}
    name, rule, path, typ = get("name"), get("category_rule"), get("path"), get("type") or "manga"
    if not name:
        errors["name"] = "Give the library a name."
    if typ not in LIBRARY_TYPES:
        errors["type"] = "Pick manga, novel or fanfic."
    elif typ != "manga" and not rule and name:
        rule = f"intake:{name}"          # intake libraries have no Suwayomi category; the rule only has to be unique
    if not rule:
        errors["category_rule"] = "Enter the Suwayomi category this library takes manga from."
    intake = get("intake_path")
    if intake and check_library_path(intake):
        errors["intake_path"] = check_library_path(intake)[0]
    kid_raw = get("kavita_library_id")
    kid = None
    if kid_raw:
        try:
            kid = int(kid_raw)
        except ValueError:
            errors["kavita_library_id"] = "The Kavita library id must be a number."
    clean = {"name": name, "category_rule": rule, "kavita_library_id": kid, "path": path, "type": typ,
             "notify_topic": get("notify_topic") or None,
             "intake_path": intake if typ != "manga" and intake else None, "enabled": form_data.get("enabled") in ("on", "true", "1")}
    return clean, errors


def _shown(form_data) -> dict:
    g = lambda k: form_data.get(k) or ""  # noqa: E731
    return {"name": g("name"), "category_rule": g("category_rule"), "kavita_library_id": g("kavita_library_id"),
            "path": g("path"), "type": g("type") or "manga", "notify_topic": g("notify_topic"),
            "intake_path": g("intake_path"),
            "enabled": form_data.get("enabled") in ("on", "true", "1")}


async def _save(request: Request, lib_id: int | None):
    data = await request.form()
    clean, errors = _parse(data)
    libs = await _libraries(request)
    if clean["path"] or "path" not in errors:
        rep = check_path(clean["path"], await _source_dir(request),
                         [lib.path for lib in libs if lib.id != lib_id])
        if rep.errors:
            errors["path"] = rep.errors[0]
    if not errors:
        try:
            async with request.app.state.sessionmaker() as s, s.begin():
                if lib_id is None:
                    s.add(Library(**clean))
                else:
                    lib = await s.get(Library, lib_id)
                    if lib is None:
                        return Response("Library not found", status_code=404)
                    for k, v in clean.items():
                        setattr(lib, k, v)
                await s.flush()
        except IntegrityError:
            errors["category_rule"] = f"Another library already uses the rule {clean['category_rule']!r}."
    if errors:
        ctx = await _form_ctx(request, _shown(data), errors, lib_id=lib_id)
        return await render(request, "_library_form.html", status_code=422, **ctx)
    return Response(status_code=204, headers=trigger(f"{clean['name']} saved"))


@router.post("")
async def create(request: Request, _: Session = Depends(admin_write)):
    return await _save(request, None)


@router.post("/{library_id:int}/edit")
async def update(library_id: int, request: Request, _: Session = Depends(admin_write)):
    return await _save(request, library_id)


@router.post("/{library_id:int}/toggle")
async def toggle(library_id: int, request: Request, _: Session = Depends(admin_write)):
    async with request.app.state.sessionmaker() as s, s.begin():
        lib = await s.get(Library, library_id)
        if lib is None:
            return Response("Library not found", status_code=404)
        lib.enabled = not lib.enabled
        msg = f"{lib.name} {'enabled' if lib.enabled else 'disabled'}"
    return Response(status_code=204, headers={"HX-Trigger": json.dumps({"libraries-changed": True, "mm-toast": msg})})


@router.delete("/{library_id:int}")
async def delete(library_id: int, request: Request, _: Session = Depends(admin_write)):
    async with request.app.state.sessionmaker() as s, s.begin():
        lib = await s.get(Library, library_id)
        if lib is None:
            return Response("Library not found", status_code=404)
        name = lib.name
        await s.delete(lib)
    return Response(status_code=204, headers={"HX-Trigger": json.dumps(
        {"libraries-changed": True, "mm-toast": f"{name} removed (files untouched)"})})


@router.get("/import")
async def import_form(request: Request, _: Session = Depends(require_admin_session)):
    path = legacy_config_path()
    try:
        text = path.read_text(encoding="utf-8")
        found = True
    except OSError:
        text, found = "", False
    return await render(request, "_import_form.html", text=text, found=found, path=str(path), result=None)


@router.post("/import")
async def import_submit(request: Request, _: Session = Depends(admin_write)):
    data = await request.form()
    text = str(data.get("config") or "")
    result = await import_legacy_libraries(request.app.state.sessionmaker, text)
    resp = await render(request, "_import_form.html", text=text, found=True, path=str(legacy_config_path()),
                        result=result)
    resp.headers["HX-Trigger"] = json.dumps({"libraries-changed": True})
    return resp
