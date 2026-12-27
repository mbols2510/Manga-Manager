"""Updates page (the dashboard), Simulate-next-run page, covers, undo / re-run and Run now."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select

from ..models import Alias, Library, Run, Update
from ..pipeline import services
from ..pipeline.config import PipelineConfig
from ..pipeline.covers import CoverStore
from ..pipeline.notify_text import chapter_ranges
from ..categories import matches_any
from .approvals import waiting
from .frames import FrameChooser, slug as frame_slug
from .render import render
from .. import cover_links
from .session import Session, _secret, admin_write, current_session, require_login

router = APIRouter(include_in_schema=False)
PAGE = 48
_covers = asyncio.Semaphore(2)      # a thumbnail the folder does not have is fetched from Suwayomi, a few at a time


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


# ------------------------------------------------------------------ data
def _filters(library: str, media: str, kind: str, q: str):
    conds = []
    if library.isdigit():
        conds.append(Update.library_id == int(library))
    if media in ("manga", "novel"):
        conds.append(Update.media == media)
    if kind == "new":
        conds.append(Update.is_new.is_(True))
    elif kind == "updated":
        conds.append(Update.is_new.is_(False))
    q = q.strip()
    if q:
        like = f"%{q}%"
        # an update stored under a Suwayomi title is also found by the alias' Kavita name
        via_alias = select(func.lower(Alias.suwayomi_title)).where(Alias.kavita_name.ilike(like))
        conds.append(or_(Update.title.ilike(like), func.lower(Update.title).in_(via_alias)))
    return conds


async def _stats(sm) -> dict:
    async with sm() as s:
        row = (await s.execute(select(
            func.count(Update.id), func.coalesce(func.sum(func.jsonb_array_length(Update.chapters)), 0),
            func.count(func.distinct(func.lower(Update.title))),
            func.count(Update.id).filter(Update.is_new.is_(True)))
            .where(Update.status == "active"))).one()
    return {"updates": row[0], "chapters": int(row[1]), "titles": row[2], "new_series": row[3]}


def _group_text(item: Update) -> list[dict]:
    rep, dup = {str(c) for c in item.replaced or []}, {str(c) for c in item.duplicates or []}
    buckets = {"new": [], "replaced": [], "duplicate": []}
    for c in item.chapters or []:
        buckets["replaced" if str(c) in rep else "duplicate" if str(c) in dup else "new"].append(str(c))
    labels = {"new": "New", "replaced": "Replaced", "duplicate": "Duplicate"}
    hints = {"new": "New chapters", "replaced": "Replaced an existing file",
             "duplicate": "Duplicate: added next to an existing file for this chapter"}
    out = []
    for kind, chapters in buckets.items():
        if chapters:
            text = ", ".join(chapters) if item.media == "novel" else "Ch. " + chapter_ranges(chapters)
            out.append({"kind": kind, "label": labels[kind], "hint": hints[kind], "text": text})
    return out


def _day(d: datetime) -> tuple[str, str, str]:
    """(key, big label, small label) in the server's local time."""
    local = d.astimezone()
    now = datetime.now().astimezone()
    delta = (now.date() - local.date()).days
    small = local.strftime("%a %-d %b" + ("" if local.year == now.year else " %Y"))
    big = "Today" if delta == 0 else "Yesterday" if delta == 1 else local.strftime("%A")
    return local.strftime("%Y-%m-%d"), big, small


def kavita_link_base(request: Request, values: dict) -> str:
    """Address Kavita links open in the user's browser: the public address (setting, then KAVITA_PUBLIC_URL), and only
    when neither is set the internal one the server itself talks to."""
    kavita = request.app.state.kavita
    public = (values.get("kavita.public_url") or request.app.state.settings.kavita_public_url or "").strip()
    if public:
        return public.rstrip("/")
    return kavita.base_url if kavita.configured else ""


async def suwayomi_link_base(request: Request) -> str:
    """Address Suwayomi links open in the user's browser: the public one, else the one the server itself talks to."""
    public = (await request.app.state.settings_store.get("suwayomi.public_url") or "").strip()
    return public.rstrip("/") or request.app.state.suwayomi.base_url


async def _cards(request: Request, rows) -> list[dict]:
    store = request.app.state.settings_store
    values = await store.all()
    blur_patterns, mature_patterns = values["ui.blur_categories"], values["ui.mature_categories"]
    kavita_base = kavita_link_base(request, values)
    frames = FrameChooser(request, values["ui.mature_categories"])
    cards = []
    for u, lib_name, kavita_lib in rows:
        category = lib_name or ("Novels" if u.media == "novel" else "Manga")
        if u.media == "novel" and u.kavita_series_id:
            thumb = f"/kcover/{u.kavita_series_id}.png"
        elif u.suwayomi_id is not None and u.media != "novel":
            thumb = f"/thumb/{u.suwayomi_id}.png"
        else:
            thumb = None
        url = (f"{kavita_base}/library/{kavita_lib}/series/{u.kavita_series_id}"
               if kavita_base and kavita_lib is not None and u.kavita_series_id else "")
        key, big, small = _day(u.created_at)
        cards.append({
            "id": u.id, "title": u.title, "category": category, "cat_class": "cat-" + _slug(category),
            "media": u.media, "is_new": u.is_new, "groups": _group_text(u), "thumb": thumb, "url": url,
            "time": u.created_at.astimezone().strftime("%H:%M"), "day": key, "day_big": big, "day_small": small,
            "created": u.created_at, "status": u.status, "blur": matches_any(blur_patterns, category),
            "mature": matches_any(mature_patterns, category),
            "frame": frames.pick(category) if matches_any(mature_patterns, category) else None, "undoable": u.status == "active" and bool(u.moves),
            "added_alias": u.media == "manga"})
    return cards


async def _query(request: Request, library: str, media: str, kind: str, q: str, offset: int) -> tuple[list, int]:
    conds = _filters(library, media, kind, q)
    async with request.app.state.sessionmaker() as s:
        total = (await s.execute(select(func.count(Update.id)).where(*conds))).scalar_one()
        rows = (await s.execute(
            select(Update, Library.name, Library.kavita_library_id)
            .outerjoin(Library, Update.library_id == Library.id).where(*conds)
            .order_by(Update.created_at.desc(), Update.id.desc()).offset(offset).limit(PAGE))).all()
    return await _cards(request, rows), total


async def _runbar(request: Request) -> dict:
    app = request.app
    async with app.state.sessionmaker() as s:
        last = (await s.execute(select(Run).where(Run.job == "pipeline").order_by(Run.id.desc()).limit(1))
                ).scalar_one_or_none()
        total = (await s.execute(select(func.count(Update.id)))).scalar_one()
        # the newest run that did something: idle checks must not push its result out of view
        errors = func.jsonb_array_length(func.coalesce(Run.details["errors"], func.jsonb_build_array()))
        worked = (await s.execute(select(Run).where(Run.job == "pipeline", Run.finished_at.is_not(None),
                                                    or_(Run.moved > 0, errors > 0))
                                  .order_by(Run.id.desc()).limit(1))).scalar_one_or_none()
    service = app.state.pipeline
    progress = service.pipeline.progress or service.followup.progress
    running = app.state.runner.is_running("pipeline")
    text = "Checking for downloads..." if running else "No runs yet"
    if last and not running:
        when = (last.finished_at or last.started_at).astimezone().strftime("%d %b %H:%M")
        text = f"Last run {when} failed: {last.message}" if last.status == "error" else \
            f"Last run {when}" + (f": {last.message}" if last.message else "")
    summary = ""
    if worked and not running and not progress:
        summary = (f"Last sort: {worked.moved} sorted, {len((worked.details or {}).get('errors') or [])} failed, "
                   f"finished {worked.finished_at.astimezone().strftime('%d %b %H:%M')}")
    if progress and not running:
        text = progress["stage"]
    return {"running": running or bool(progress), "busy": running, "progress": progress, "summary": summary,
            "text": text, "error": bool(last and last.status == "error" and not running),
            "sig": f"{last.id if last else 0}|{running}|{total}"}


# ------------------------------------------------------------------ pages
@router.get("/updates")
async def updates_page(request: Request, library: str = "", media: str = "", kind: str = "", q: str = "",
                       sess: Session = Depends(require_login)):
    cards, total = await _query(request, library, media, kind, q, 0)
    async with request.app.state.sessionmaker() as s:
        libs = list((await s.execute(select(Library).where(Library.enabled.is_(True)).order_by(Library.name))).scalars())
    spot = None
    if not (library or media or kind or q):
        spot = next((c for c in cards if c["is_new"] and c["thumb"] and not c["blur"] and not c["mature"]
                     and c["status"] == "active"), None)
    return await render(
        request, "updates.html", active="updates", page_title="Updates", cards=cards,
        approvals=await waiting(request) if sess.user.role == "admin" else [], total=total, libs=libs,
        has_novels=any(l.type != "manga" for l in libs), stats=await _stats(request.app.state.sessionmaker),
        runbar=await _runbar(request), spot=spot, f={"library": library, "media": media, "kind": kind, "q": q},
        more=_more(len(cards), total, library, media, kind, q, cards[-1]["day"] if cards else ""))


def _more(shown: int, total: int, library: str, media: str, kind: str, q: str, day: str, offset: int = 0) -> str | None:
    if offset + shown >= total:
        return None
    return "/updates/list?" + urlencode({"library": library, "media": media, "kind": kind, "q": q,
                                         "offset": offset + shown, "day": day})


@router.get("/updates/list")
async def updates_list(request: Request, library: str = "", media: str = "", kind: str = "", q: str = "",
                       offset: int = 0, day: str = "", _: Session = Depends(require_login)):
    offset = max(0, offset)
    cards, total = await _query(request, library, media, kind, q, offset)
    return await render(request, "_updates_list.html", cards=cards, total=total, first_day=day, offset=offset,
                        filtered=bool(library or media or kind or q),
                        more=_more(len(cards), total, library, media, kind, q, cards[-1]["day"] if cards else "",
                                   offset))


@router.get("/updates/status")
async def updates_status(request: Request, _: Session = Depends(require_login)):
    return await render(request, "_runbar.html", runbar=await _runbar(request))


@router.post("/updates/run")
async def run_now(request: Request, _: Session = Depends(admin_write)):
    runner = request.app.state.runner
    if runner.is_running("pipeline"):
        raise HTTPException(409, "A run is already in progress.")
    request.app.state.pipeline.trigger("pipeline")
    await asyncio.sleep(0.05)               # let the task take the lock so the bar shows it running
    resp = await render(request, "_runbar.html", runbar=await _runbar(request) | {"running": True,
                                                                                   "busy": True,
                                                                                   "text": "Checking for downloads..."})
    resp.headers["HX-Trigger"] = json.dumps({"mm-toast": "Run started"})
    return resp


def _toast(message: str, **extra) -> dict:
    return {"HX-Trigger": json.dumps({"mm-toast": message, "refresh-updates": True, **extra})}


@router.post("/updates/{update_id:int}/undo")
async def undo(update_id: int, request: Request, _: Session = Depends(admin_write)):
    p = request.app.state.pipeline.pipeline
    try:
        out = await services.undo_update(p, update_id)
    except services.ServiceError as exc:
        raise HTTPException(409, str(exc)) from None
    msg = f"Put back {out['undone']} file(s)" + (f", restored {out['restored']}" if out["restored"] else "")
    if out["errors"]:
        msg += f"; {len(out['errors'])} problem(s): {out['errors'][0]}"
    return Response(status_code=204, headers=_toast(msg))


@router.post("/updates/{update_id:int}/rerun")
async def rerun(update_id: int, request: Request, _: Session = Depends(admin_write)):
    svc = request.app.state.pipeline
    try:
        out = await services.rerun_update(svc.pipeline, update_id, trigger=lambda: svc.trigger("pipeline"))
    except services.ServiceError as exc:
        raise HTTPException(409, str(exc)) from None
    msg = "Run started to pick the files up again" if out["rerun"] else "Nothing could be put back to re-run"
    if out["errors"]:
        msg += f" ({out['errors'][0]})"
    return Response(status_code=204, headers=_toast(msg))


# ------------------------------------------------------------------ simulate next run
@router.get("/updates/simulate")
async def simulate_page(request: Request, _: Session = Depends(require_login)):
    return await render(request, "simulate.html", active="updates", page_title="Simulate next run")


@router.get("/updates/simulate/result")
async def simulate_result(request: Request, _: Session = Depends(require_login)):
    svc = request.app.state.pipeline
    error, out, intake = None, None, None
    try:
        out = await svc.pipeline.preview()
    except Exception as exc:  # noqa: BLE001 - shown on the page; usually Suwayomi or Kavita is not reachable
        error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    if svc.intake is not None:
        try:
            intake = await svc.intake.preview()
        except Exception as exc:  # noqa: BLE001
            error = (error + "; " if error else "") + f"intake: {exc}"
    items = (out or {}).get("items", []) + [{**i, "intake": True} for i in (intake or {}).get("items", [])]
    order = {"move": 0, "hold": 1, "wait": 1, "skip": 2, "drop": 2}
    items.sort(key=lambda i: order.get(i["action"], 3))
    counts = {"move": sum(i["action"] == "move" for i in items), "wait": sum(i["action"] in ("wait", "hold") for i in items),
              "skip": sum(i["action"] in ("skip", "drop") for i in items)}
    return await render(request, "_simulate.html", items=items, counts=counts, error=error,
                        scans=(out or {}).get("scans", []))


# ------------------------------------------------------------------ covers
async def _thumbnails_dir(request: Request):
    value = await request.app.state.settings_store.get("paths.suwayomi_thumbnails")
    return Path(value) if value else PipelineConfig().thumbnails


async def _cover_access(request: Request, kind: str, item_id: int, s: str | None) -> bool:
    """True for a signed link (no login needed, only that one cover); False for a logged-in browser. Anyone else gets a
    plain 404 (not a redirect to the login page, and nothing that tells a real id from a wrong one)."""
    if s is not None:
        if cover_links.verify(await _secret(request), kind, item_id, s):
            return True
        raise HTTPException(404, "no cover")
    if await current_session(request) is None:
        raise HTTPException(404, "no cover")
    return False


@router.api_route("/thumb/{manga_id:int}.png", methods=["GET", "HEAD"])
async def thumb(manga_id: int, request: Request, s: str | None = None):
    """The cover as Suwayomi stored it (the .png in the URL is only a name; the real image type is sent). Works with a
    login session or a signed link (?s=...)."""
    signed = await _cover_access(request, "thumb", manga_id, s)
    store = CoverStore(await _thumbnails_dir(request), request.app.state.suwayomi)
    cover = store.find(manga_id)
    if cover is None:
        if _covers.locked():
            return Response("Thumbnail queue is busy", 503, headers={"Retry-After": "2", "Cache-Control": "no-store"})
        async with _covers:
            cover = await store.fetch(manga_id)
    if cover is None:
        raise HTTPException(404, "no cover")
    return Response(cover.read(), media_type=cover.mime,
                    headers={"Cache-Control": "public, max-age=86400" if signed else "private, max-age=3600"})


@router.api_route("/kcover/{series_id:int}.png", methods=["GET", "HEAD"])
async def kavita_cover(series_id: int, request: Request, s: str | None = None):
    """A Kavita series cover (the epub's cover for novels and fanfiction). Only series the dashboard lists are served;
    a login session or a signed link (?s=...) is needed."""
    signed = await _cover_access(request, "kcover", series_id, s)
    async with request.app.state.sessionmaker() as s:
        known = (await s.execute(select(Update.id).where(Update.kavita_series_id == series_id).limit(1))
                 ).scalar_one_or_none()
    if known is None or not request.app.state.kavita.configured:
        raise HTTPException(404, "no cover")
    if _covers.locked():
        return Response("Cover queue is busy", 503, headers={"Retry-After": "2", "Cache-Control": "no-store"})
    try:
        async with _covers:
            data, mime = await request.app.state.kavita.series_cover(series_id)
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "no cover") from None
    return Response(data, media_type=mime,
                    headers={"Cache-Control": "public, max-age=86400" if signed else "private, max-age=3600"})


@router.get("/frame/{category}/{number:int}")
async def frame_image(category: str, number: int, request: Request, _: Session = Depends(require_login)):
    """One frame image of a mature category (the number is its place in FrameChooser's list for that category)."""
    mature = await request.app.state.settings_store.get("ui.mature_categories")
    async with request.app.state.sessionmaker() as s:
        names = [n for (n,) in (await s.execute(select(Library.name))).all()]
    candidates = [*names, "Manga", "Novels", *[str(p).replace("*", "").replace("?", "") for p in mature]]
    name = next((c for c in candidates if c and frame_slug(c) == category and matches_any(mature, c)), None)
    options = FrameChooser(request, mature).store.frames_for(name) if name else []
    if number < 0 or number >= len(options):
        raise HTTPException(404, "no such frame")
    f = options[number]
    return Response(f.path.read_bytes(), media_type=f.mimetype, headers={"Cache-Control": "private, max-age=3600"})
