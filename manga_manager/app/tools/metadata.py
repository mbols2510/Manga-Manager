"""MangaUpdates: link every manga to its series there, and keep Kavita's publication status right.

One manga is one group of Suwayomi entries with the same title (or Alias), as on the Stale tab. A series is linked
automatically only when exactly one hit has that title or lists it as an alternative title; everything else waits for
a pick on the MangaUpdates tab. Links and what was read are stored in `tool_state` (namespace "mu", one row per
manga), so a lookup is made once and refreshed weekly (finished series monthly).

The status written to Kavita comes from MangaUpdates, else from Suwayomi. It is locked in Kavita; a status somebody
locked there by hand is left alone.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from ..clients.mangaupdates import MangaUpdatesBusy, MangaUpdatesError
from ..models import Alias
from .models import ToolState
from ..pipeline.comicinfo import normalize_title
from ..pipeline.config import load_config
from ..pipeline.matching import KavitaIndex, KSeries
from ..pipeline.preferred import identity
from .kv import KV, audit
from .stale import title_key

log = logging.getLogger(__name__)

REFRESH_DAYS, FINISHED_DAYS, UNMATCHED_DAYS = 7, 30, 30
# Kavita's PublicationStatus
ONGOING, HIATUS, COMPLETED, CANCELLED, ENDED = range(5)
KAVITA_STATUS = {ONGOING: "Ongoing", HIATUS: "Hiatus", COMPLETED: "Completed", CANCELLED: "Cancelled", ENDED: "Ended"}
_BRACKETS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|〘[^〘〙]*〙|【[^【】]*】")
_DECORATION = re.compile(r"official|uncensored|digital|mature|colou?red|manhwa|webtoon|adult|18\+|raw", re.I)
# Suwayomi's status -> ours; the order settles entries of one manga that disagree
_SUWAYOMI = (("CANCELLED", "cancelled"), ("COMPLETED", "complete"), ("PUBLISHING_FINISHED", "complete"),
             ("ON_HIATUS", "hiatus"), ("ONGOING", "ongoing"))


def clean_title(title: str) -> str:
    """The title without source decorations such as "(Official)" or "[Uncensored]"."""
    out = _BRACKETS.sub(lambda m: "" if _DECORATION.search(m.group(0)) else m.group(0), title or "")
    return " ".join(out.split())


def parse_status(text: str) -> str | None:
    """complete | ongoing | hiatus | cancelled from MangaUpdates' free text, e.g. "S1 (Complete)\\nS2 (Hiatus)"."""
    words = " ".join(re.findall(r"\(([^()]*)\)", text or "")).casefold()
    for needle, status in (("ongoing", "ongoing"), ("hiatus", "hiatus"), ("cancel", "cancelled"),
                           ("discontinued", "cancelled"), ("dropped", "cancelled"), ("complete", "complete")):
        if needle in words:
            return status
    return None


def known_chapters(mu: dict) -> float:
    """How far the series goes. `latest_chapter` is only the newest release entered there (often 0 or a season's
    number), so the "94 Chapters" at the top of the status text counts too."""
    lines = [line.strip() for line in (mu.get("status_text") or "").strip().split("\n") if line.strip()]
    seasons = [line for line in lines if re.match(r"(s\d|season)", line, re.I)]
    counts = [float(n) for line in (seasons if len(seasons) > 1 else lines[:1]) for n in re.findall(r"(\d+)\s+chapters", line, re.I)]
    return max(float(mu.get("latest_chapter") or 0), sum(counts))


def highest_owned(folder: Path) -> float:
    """The highest chapter number among the files in a series folder, from the names alone. Blocking."""
    found = 0.0
    try:
        for f in folder.iterdir():
            known = identity(f.name) if f.suffix.lower() in (".cbz", ".zip", ".cbr", ".epub", ".pdf") else None
            if known:
                found = max(found, float(known[2]))
    except (OSError, ValueError):
        pass
    return found


def row_key(name: str) -> str:
    """The `tool_state` key of a manga. The column holds 80 characters and titles can be far longer: those keep their
    start and get a digest of the whole title."""
    key = title_key(name)
    return key if len(key) <= 80 else f"{key[:63]}~{hashlib.sha1(key.encode()).hexdigest()[:16]}"


def suwayomi_status(statuses) -> str | None:
    have = set(statuses)
    return next((ours for theirs, ours in _SUWAYOMI if theirs in have), None)


def pick_match(results: list[dict], titles: list[str]) -> int | None:
    """The one hit whose title (or the alternative title it matched on) is one of `titles`; novels do not count."""
    wanted = {normalize_title(t) for t in titles} - {""}
    ids = {r["id"] for r in results if r["type"] != "Novel"
           and ({normalize_title(clean_title(r["title"])), normalize_title(clean_title(r["hit_title"]))} & wanted)}
    return ids.pop() if len(ids) == 1 else None


def kavita_status(status: str, have: float, latest: float) -> int:
    if status == "complete":   # Kavita: Completed = all of it is here, Ended = finished but not all here
        return COMPLETED if latest and have >= latest else ENDED
    return {"ongoing": ONGOING, "hiatus": HIATUS, "cancelled": CANCELLED}[status]


def verdict(entry: dict | None) -> dict | None:
    """Why a manga is quiet, for the Stale tab: {key, label, url, source} or None when nothing is known."""
    if not entry:
        return None
    mu, have = entry.get("data") or {}, float(entry.get("have") or 0)
    status, source = parse_status(mu.get("status_text", "")), "MangaUpdates"
    latest = known_chapters(mu)
    if not status:
        status, source = suwayomi_status(entry.get("statuses") or []), "Suwayomi"
    if not status:
        return None
    if status == "complete":
        key, label = ("finished", "Finished") if not latest or have >= latest else (
            "missing", f"Finished, you are missing chapters (you have {have:g} of {latest:g})")
    elif status == "ongoing" and latest > have + 1:
        key, label = "behind", f"Your sources are behind: {latest:g} chapters are out, you have {have:g}"
    else:
        key, label = {"ongoing": ("quiet", "Still running, nothing newer anywhere"),
                      "hiatus": ("hiatus", "On hiatus"), "cancelled": ("cancelled", "Cancelled")}[status]
    return {"key": key, "label": label, "url": mu.get("url", ""), "source": source}


def _age_days(stamp: str | None, now: datetime) -> float:
    return (now - datetime.fromisoformat(stamp)).total_seconds() / 86400 if stamp else float("inf")


def due_for_lookup(entry: dict, now: datetime) -> bool:
    if entry.get("how") == "none":                      # ignored by the user
        return False
    if entry.get("id"):
        done = parse_status((entry.get("data") or {}).get("status_text", "")) in ("complete", "cancelled")
        return _age_days(entry.get("fetched"), now) >= (FINISHED_DAYS if done else REFRESH_DAYS)
    return _age_days(entry.get("searched"), now) >= UNMATCHED_DAYS


class Metadata:
    def __init__(self, *, sessionmaker, suwayomi, kavita, client, settings, data_dir):
        self.sm, self.suwayomi, self.kavita, self.client = sessionmaker, suwayomi, kavita, client
        self.settings, self.data_dir = settings, data_dir
        self.kv = KV(sessionmaker, "mu")
        self.meta = KV(sessionmaker, "mu_meta")
        self.lock = asyncio.Lock()
        self.running = False

    # ------------------------------------------------------------------ state
    async def entries(self) -> dict[str, dict]:
        async with self.sm() as s:
            rows = (await s.execute(select(ToolState).where(ToolState.namespace == "mu"))).scalars()
            return {r.key: r.value for r in rows}

    async def result(self) -> dict:
        return await self.meta.get("result") or {"checked": None, "error": None, "message": ""}

    async def due(self) -> bool:
        checked = (await self.result()).get("checked")
        hours = max(1, int(await self.settings.get("mu.interval_hours") or 1))
        return _age_days(checked, datetime.now(timezone.utc)) * 24 >= hours

    async def _aliases(self) -> dict[str, str]:
        async with self.sm() as s:
            rows = (await s.execute(select(Alias.suwayomi_title, Alias.kavita_name))).all()
        return {title_key(t): k for t, k in rows if k}

    async def covers(self) -> dict[str, int]:
        """Row key -> a Suwayomi manga id of that manga, whose cover the tab shows. Empty when Suwayomi is away."""
        try:
            aliases, library = await self._aliases(), await self.suwayomi.library()
        except Exception:  # noqa: BLE001 - covers are a help, the tab works without them
            log.info("no covers: the Suwayomi library could not be read", exc_info=True)
            return {}
        out: dict[str, int] = {}
        for m in library:
            out.setdefault(row_key(aliases.get(title_key(m["title"])) or clean_title(m["title"])), m["id"])
        return out

    async def _groups(self) -> dict[str, dict]:
        aliases = await self._aliases()
        library = await self.suwayomi.library()
        facts = await self.suwayomi.library_status()
        groups: dict[str, dict] = {}
        for m in library:
            alias = aliases.get(title_key(m["title"]))
            name = alias or clean_title(m["title"])
            key = row_key(name)
            if not key:
                continue
            g = groups.setdefault(key, {"name": name, "titles": [], "statuses": [], "have": 0.0, "entries": []})
            for t in (name, clean_title(m["title"])):
                if t and t not in g["titles"]:
                    g["titles"].append(t)
            status, have = facts.get(m["id"], ("", 0.0))
            g["statuses"].append(status)
            g["have"] = max(g["have"], have)
            g["entries"].append(m)
        return groups

    async def _save(self, key: str, fields: dict) -> dict:
        """Merge into the stored row, so a pick made on the page during a run is not lost."""
        def merge(old):
            old = dict(old or {})
            if old.get("how") in ("manual", "none", "unlinked") and fields.get("how") in (None, "auto", ""):
                fields.pop("how", None)
                fields.pop("id", None)
                if old["how"] != "unlinked":            # an unlinked manga still gets fresh candidates
                    fields.pop("candidates", None)
            data = fields.get("data")
            if data and (old.get("how") == "none" or (old.get("how") == "unlinked" and not old.get("id"))
                         or (old.get("id") and data["id"] != old["id"])):
                fields.pop("data")
                fields.pop("fetched", None)
            old.update(fields)
            return old
        return await self.kv.update(key, merge, default={})

    async def _fetch(self, key: str, series_id: int, now: datetime) -> None:
        data = await self.client.series(series_id)
        await self._save(key, {"data": data, "fetched": now.isoformat()})

    async def _look_up(self, key: str, group: dict, entry: dict, now: datetime) -> None:
        if not entry.get("id"):
            results: list[dict] = []
            found = None
            for title in group["titles"][:2]:
                hits = await self.client.search(title)
                results += [h for h in hits if h["id"] not in {r["id"] for r in results}]
                found = None if entry.get("how") == "unlinked" else pick_match(results, group["titles"])
                if found:
                    break
            entry = await self._save(key, {"id": found, "how": "auto" if found else "",
                                           "candidates": [] if found else results[:6], "searched": now.isoformat()})
        if entry.get("id"):
            await self._fetch(key, entry["id"], now)

    # ------------------------------------------------------------------ run
    async def run(self) -> dict:
        if self.lock.locked():
            return {**await self.result(), "skipped": True}
        async with self.lock:
            self.running = True
            now = datetime.now(timezone.utc)
            done = {"checked": now.isoformat(), "error": None, "looked_up": 0, "statuses": 0}
            try:
                cfg = await self.settings.all()
                groups = await self._groups()
                stored = await self.entries()
                series = await self._series(groups)
                for key, g in groups.items():
                    # an alias or a rename changes the key: the user's pick moves along
                    if key not in stored:
                        for title in g["titles"]:
                            old = stored.get(row_key(title)) or {}
                            if old.get("how") in ("manual", "none", "unlinked"):
                                stored[key] = await self._save(key, dict(old))
                                break
                    if key in series:
                        owned = await asyncio.to_thread(lambda: max(highest_owned(f) for _, f in series[key]))
                        g["have"] = owned or g["have"]
                    await self._save(key, {"name": g["name"], "statuses": sorted(set(g["statuses"])), "have": g["have"],
                                           "present": True})
                for key in set(stored) - set(groups) if groups else ():
                    await self._save(key, {"present": False})       # kept: a pick is still good if it comes back
                if cfg["mu.enabled"]:
                    todo = [k for k in groups if due_for_lookup(stored.get(k) or {}, now)]
                    # new manga first, then the ones waiting longest
                    todo.sort(key=lambda k: (stored.get(k) or {}).get("fetched") or (stored.get(k) or {}).get("searched") or "")
                    for key in todo[:max(0, int(cfg["mu.max_per_run"]))]:
                        try:
                            entry = await self.kv.get(key) or {}       # as it is now: a pick may be newer
                            if not due_for_lookup(entry, now):
                                continue
                            await self._look_up(key, groups[key], entry, now)
                            done["looked_up"] += 1
                        except MangaUpdatesBusy as exc:
                            done["error"] = str(exc)
                            break
                        except MangaUpdatesError as exc:
                            done["error"] = str(exc)
                            log.warning("MangaUpdates lookup of %s failed: %s", groups[key]["name"], exc)
                if cfg["status.sync"]:
                    done["statuses"] = await self._sync_status(groups, series, await self.entries())
                done["message"] = f"{done['looked_up']} looked up, {done['statuses']} Kavita status(es) updated"
            except Exception as exc:  # noqa: BLE001 - shown on the page
                log.exception("MangaUpdates run failed")
                done["error"] = done["message"] = str(exc)
            finally:
                self.running = False
            await self.meta.set("result", done)
            return done

    # ------------------------------------------------------------------ picks
    async def pick(self, key: str, series_id: int, actor: str) -> None:
        now = datetime.now(timezone.utc)
        data = await self.client.series(series_id)
        await self.kv.update(key, lambda old: {**(old or {}), "id": data["id"], "how": "manual", "candidates": [],
                                               "data": data, "fetched": now.isoformat()}, default={})
        await audit(self.sm, actor, "mu.pick", key, {"series": data["id"], "title": data["title"]})

    async def unlink(self, key: str, actor: str) -> None:
        """Take the link away. It is never made by itself again: the manga waits for a pick, with candidates."""
        old = await self.kv.get(key) or {}
        try:
            found = await self.client.search(old.get("name") or key)
        except MangaUpdatesError:
            found = []                                     # the address can still be pasted
        now = datetime.now(timezone.utc).isoformat()
        await self.kv.update(key, lambda cur: {**(cur or {}), "id": None, "how": "unlinked", "data": None,
                                               "fetched": None, "searched": now, "candidates": found[:6]}, default={})
        await audit(self.sm, actor, "mu.unlink", key, {"series": old.get("id")})

    async def ignore(self, key: str, actor: str) -> None:
        """Leave this manga alone: no lookups, and no status written to Kavita."""
        await self.kv.update(key, lambda old: {**(old or {}), "id": None, "how": "none", "candidates": [], "data": None},
                             default={})
        await audit(self.sm, actor, "mu.ignore", key, None)

    async def unignore(self, key: str, actor: str) -> None:
        await self.kv.update(key, lambda old: {**(old or {}), "how": "", "searched": None, "fetched": None}, default={})
        await audit(self.sm, actor, "mu.unignore", key, None)

    # ------------------------------------------------------------------ Kavita
    async def _series(self, groups: dict[str, dict]) -> dict[str, list[tuple[int, Path]]]:
        """The Kavita series (id, folder) of each manga, one per library it is filed in. Only a series that carries
        one of the manga's titles counts: a guess could put the status on somebody else."""
        cfg = await load_config(self.settings, self.sm, self.data_dir)
        index = KavitaIndex([KSeries.from_dto(d) for d in await self.kavita.all_series()])
        out: dict[str, list[tuple[int, Path]]] = {}
        for key, g in groups.items():
            wanted = {normalize_title(t) for t in g["titles"]} - {""}
            for m in g["entries"]:
                library = cfg.library_for_category(m["categories"])
                if library is None:
                    continue
                series = index.find(library.kavita_library_id, *g["titles"])
                if series is None or not wanted & {normalize_title(clean_title(n)) for n in (
                        series.name, series.original_name, series.localized_name) if n}:
                    continue
                found = (series.id, library.path / series.folder_name)
                if found not in out.setdefault(key, []):
                    out[key].append(found)
        return out

    async def _sync_status(self, groups: dict[str, dict], series: dict[str, list[tuple[int, Path]]],
                           stored: dict[str, dict]) -> int:
        claims: dict[int, list[tuple[str, int]]] = {}
        for key, g in groups.items():
            entry = stored.get(key) or {}
            if entry.get("how") == "none":
                continue
            mu = entry.get("data") or {}
            status = parse_status(mu.get("status_text", "")) or suwayomi_status(g["statuses"])
            if not status:
                continue
            value = kavita_status(status, g["have"], known_chapters(mu))
            for series_id, _folder in series.get(key, []):
                claims.setdefault(series_id, []).append((g["name"], value))
        # two manga that disagree about one Kavita series: neither is written
        wanted = {sid: found[0] for sid, found in claims.items() if len({v for _, v in found}) == 1}
        applied = await self.meta.get("applied", {}) or {}
        changed = 0
        for series_id, (name, value) in wanted.items():
            last = applied.get(str(series_id))
            if last == value:
                continue
            try:
                metadata = await self.kavita.series_metadata(series_id)
                current, locked = metadata.get("publicationStatus"), metadata.get("publicationStatusLocked")
                if locked and current != last:
                    applied[str(series_id)] = value        # set by hand in Kavita: theirs, ask again only if ours changes
                    continue
                if current != value:
                    await self.kavita.update_series_metadata(
                        {**metadata, "publicationStatus": value, "publicationStatusLocked": True})
                    changed += 1
                    log.info("Kavita status of %s set to %s", name, KAVITA_STATUS[value])
                applied[str(series_id)] = value
            except Exception as exc:  # noqa: BLE001 - one series never stops the rest
                log.warning("Could not set the Kavita status of %s: %s", name, exc)
        await self.meta.set("applied", applied)
        return changed
