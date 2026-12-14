"""Alias management shared by the JSON API and the Aliases page (ported from the 3.x dashboard)."""
from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from ..models import Alias, AliasHidden
from ..pipeline.config import load_config
from ..pipeline.aliases import sync_aliases
from ..pipeline.matching import SuwaManga
from ..pipeline.preferred import RANK_LABELS, detect_rank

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


async def suggestions(app) -> dict:
    """Live Suwayomi titles, Kavita series names and the manga cards (cover id, category, official flag).
    Also runs the alias sync, so a manga that just entered the official / no-official categories gets its entry."""
    out = {"suwayomi": [], "kavita": [], "manga": []}
    st = app.state
    mangas = []
    if st.suwayomi.configured:
        mangas = [SuwaManga.from_dict(d) for d in await st.suwayomi.library()]
    if st.kavita.configured:
        out["kavita"] = sorted({s["name"] for s in await st.kavita.all_series() if s.get("name")}, key=str.casefold)
    if mangas:
        cfg = await load_config(st.settings_store, st.sessionmaker, st.settings.data_dir)
        try:
            await sync_aliases(st.sessionmaker, cfg, mangas)
        except Exception:  # noqa: BLE001 - the page works without the sync
            pass
        official = (cfg.official_library or "").strip().casefold()
        out["suwayomi"] = sorted({m.title for m in mangas}, key=str.casefold)
        out["manga"] = sorted(
            ({"id": m.id, "title": m.title, "category": m.categories[0] if m.categories else "",
              "categories": list(m.categories), "official": bool(official) and official in
              {c.casefold() for c in m.categories}} for m in mangas), key=lambda m: m["title"].casefold())
    return out
