"""Alias management shared by the JSON API and the Aliases page (ported from the 3.x dashboard)."""
from __future__ import annotations

import asyncio

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from ..models import Alias, AliasHidden
from ..pipeline.config import load_config
from ..pipeline.aliases import sync_aliases
from ..pipeline.matching import SuwaManga
from ..pipeline.preferred import RANK_LABELS, detect_rank
from ..pipeline.similar import similar_many

MAX_TITLE = 300


class AliasError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def clean_title(value) -> str:
    text = " ".join(str(value or "").split())        # also drops newlines and tabs
    if len(text) > MAX_TITLE:
        raise AliasError(f"Titles can be at most {MAX_TITLE} characters.")
    return text


async def alias_state(sm) -> dict:
    async with sm() as s:
        rows = list((await s.execute(select(Alias))).scalars())
        hidden = list((await s.execute(select(AliasHidden))).scalars())
    items = [{"suwayomi_title": a.suwayomi_title, "kavita_name": a.kavita_name, "source": "dashboard",
              "pending": not a.kavita_name.strip() and not a.watch, "watch": bool(a.watch) and not a.kavita_name,
              "rank": a.rank, "rank_auto": detect_rank(a.suwayomi_title)} for a in rows]
    items.sort(key=lambda i: i["suwayomi_title"].casefold())
    return {"items": items, "hidden": sorted((h.title for h in hidden), key=str.casefold)}


async def save_alias(sm, *, suwayomi_title, kavita_name, rank=0, previous=None, user: str | None = None) -> None:
    suwa, kav = clean_title(suwayomi_title), clean_title(kavita_name)
    prev = clean_title(previous) or None
    if not suwa or not kav:
        raise AliasError("Fill in both the Suwayomi title and the Kavita series.")
    if suwa.casefold() == kav.casefold():
        raise AliasError("Both names are the same, so no alias is needed.")
    try:
        rank = int(rank or 0)
    except (TypeError, ValueError):
        rank = -1
    if rank not in RANK_LABELS:
        raise AliasError("Pick a valid source type.")
    async with sm() as s, s.begin():
        if prev and prev.casefold() != suwa.casefold():
            await s.execute(delete(Alias).where(func.lower(Alias.suwayomi_title) == prev.casefold()))
        await s.execute(insert(Alias).values(suwayomi_title=suwa, kavita_name=kav, rank=rank, watch=False,
                                             updated_by=user).on_conflict_do_update(
            index_elements=[func.lower(Alias.suwayomi_title)],
            set_={"suwayomi_title": suwa, "kavita_name": kav, "rank": rank, "watch": False, "updated_by": user,
                  "updated_at": func.now()}))


async def delete_alias(sm, title: str) -> None:
    async with sm() as s, s.begin():
        res = await s.execute(delete(Alias).where(func.lower(Alias.suwayomi_title) == clean_title(title).casefold()))
    if not res.rowcount:
        raise AliasError("That alias doesn't exist (any more).", 404)


async def set_hidden(sm, title: str, hide: bool) -> None:
    title = clean_title(title)
    if not title:
        raise AliasError("Which manga?")
    key = title.casefold()
    async with sm() as s, s.begin():
        if hide:
            await s.execute(insert(AliasHidden).values(title_key=key, title=title).on_conflict_do_nothing())
            # a hidden manga leaves the "no official yet" list straight away
            await s.execute(delete(Alias).where(func.lower(Alias.suwayomi_title) == key, Alias.watch.is_(True),
                                                Alias.kavita_name == ""))
        else:
            await s.execute(delete(AliasHidden).where(AliasHidden.title_key == key))


async def run_sync(app) -> dict:
    """Add the manga of the official / no-official categories to the aliases (what the scheduled `alias-sync` job,
    every pipeline run and the Aliases page do). Never raises: the outcome is kept in app.state.alias_sync and
    returned, so a failure shows on the page instead of silently leaving the list empty."""
    from datetime import datetime, timezone
    from ..categories import glob_matches
    st = app.state
    state = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "added": [], "error": None,
             "official": "", "watch": [], "categories": [], "unmatched": []}
    try:
        if not st.suwayomi.configured:
            state["error"] = "Suwayomi is not configured, so nothing can be tracked."
        else:
            mangas = [SuwaManga.from_dict(d) for d in await st.suwayomi.library()]
            cfg = await load_config(st.settings_store, st.sessionmaker, st.settings.data_dir)
            names = sorted({c for m in mangas for c in m.categories if c}, key=str.casefold)
            wanted = [c for c in [cfg.official_library, *cfg.no_official_categories] if str(c).strip()]
            state.update(official=cfg.official_library, watch=list(cfg.no_official_categories), categories=names,
                         unmatched=[w for w in wanted if not any(glob_matches(w, n) for n in names)])
            state["added"] = await sync_aliases(st.sessionmaker, cfg, mangas)
    except Exception as exc:  # noqa: BLE001
        state["error"] = f"{type(exc).__name__}: {exc}"
    st.alias_sync = state
    return state


async def suggestions(app) -> dict:
    """Live Suwayomi titles, Kavita series names and the manga cards (cover id, category, official flag).
    Also runs the alias sync, so a manga that just entered the official / no-official categories gets its entry."""
    out = {"suwayomi": [], "kavita": [], "manga": [], "similar": {}}
    st = app.state
    out["sync"] = await run_sync(app)          # first: a slow or broken Kavita must not stop the tracking
    mangas = []
    if st.suwayomi.configured:
        mangas = [SuwaManga.from_dict(d) for d in await st.suwayomi.library()]
    kseries = []
    if st.kavita.configured:
        kseries = [s for s in await st.kavita.all_series() if s.get("name")]
        out["kavita"] = sorted({s["name"] for s in kseries}, key=str.casefold)
    if mangas:
        cfg = await load_config(st.settings_store, st.sessionmaker, st.settings.data_dir)
        official = (cfg.official_library or "").strip()
        out["suwayomi"] = sorted({m.title for m in mangas}, key=str.casefold)
        from ..categories import glob_matches
        out["manga"] = sorted(
            ({"id": m.id, "title": m.title, "category": m.categories[0] if m.categories else "",
              "categories": list(m.categories), "official": bool(official) and any(
                  glob_matches(official, c) for c in m.categories)} for m in mangas),
            key=lambda m: m["title"].casefold())
        if kseries:
            libs = {l["id"]: l["name"] for l in await st.kavita.libraries()}
            async with st.sessionmaker() as s:
                pending = [a.suwayomi_title for a in (await s.execute(select(Alias))).scalars()
                           if not a.kavita_name.strip()]
            if pending:       # CPU bound (titles x series): a thread, or every other request waits for it
                out["similar"] = await asyncio.to_thread(similar_many, pending, kseries, libs)
    return out
