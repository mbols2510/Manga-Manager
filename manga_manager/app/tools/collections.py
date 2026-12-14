"""Collections: files Kavita series into collections by genre, tag, author, status, age rating, library or name.

Rules, tracked members and run history live in Postgres. Beyond the 3.x tool a rule can also match by regular
expression and, when it asks for it, take a series back out of its collection once it stops matching (only series
that this rule itself put there are ever removed).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from ..clients.kavita import KavitaError
from ..models import Library
from .collections_models import CollectionMember, CollectionRule, CollectionRun

log = logging.getLogger(__name__)
MAX_HISTORY = 50
FIELD_CHOICES = ("genres", "tags", "name", "author", "status", "age_rating", "library")
MATCH_CHOICES = ("contains", "exact", "regex")
MAX_PATTERN = 200
MAX_HAYSTACK = 500
PUBLICATION_STATUS = {0: "Ongoing", 1: "Hiatus", 2: "Completed", 3: "Cancelled", 4: "Ended"}
AGE_RATING = {0: "Unknown", 1: "Adults Only 18+", 2: "Early Childhood", 3: "Everyone", 4: "Everyone 10+", 5: "G",
              6: "Kids to Adults", 7: "M", 8: "MA15+", 9: "Mature 17+", 10: "PG", 11: "R18+", 12: "Rating Pending",
              13: "Teen", 14: "X18+"}
CREATOR_KEYS = ("writers", "pencillers", "inkers", "colorists", "letterers", "coverArtists", "editors")


class RuleError(ValueError):
    pass


# ----------------------------------------------------------------------------- kavita (on top of the shared client)
async def kavita_collections(k) -> list[dict]:
    return (await k.request("GET", "/api/Collection", params={"ownedOnly": "false", "sortByLastModified": "false"})
            ).json()


async def kavita_metadata_lists(k) -> dict:
    out = {}
    for key, path in (("genres", "/api/Metadata/genres"), ("tags", "/api/Metadata/tags")):
        try:
            out[key] = sorted({x.get("title", "") for x in (await k.request("GET", path)).json() if x.get("title")},
                              key=str.lower)
        except KavitaError:
            out[key] = []
    return out


async def series_metadata(k, series_id: int) -> dict:
    return (await k.request("GET", "/api/Series/metadata", params={"seriesId": series_id})).json()


async def collection_series_ids(k, collection_id: int) -> set[int] | None:
    """IDs already in a collection, or None if that cannot be determined."""
    try:
        data = (await k.request("GET", "/api/Series/series-by-collection",
                                params={"collectionId": collection_id, "PageNumber": 1, "PageSize": 0})).json()
        if isinstance(data, list):
            return {int(s["id"]) for s in data if "id" in s}
    except (KavitaError, ValueError, KeyError) as e:
        log.debug("series-by-collection unavailable: %s", e)
    try:  # OPDS feed, what the original n8n workflow used
        ids, page = set(), 1
        while page < 500:
            r = await k.request("GET", f"/api/Opds/{k.api_key}/collections/{collection_id}",
                                params={"pageNumber": page})
            new = {int(x) for x in re.findall(r"<id>(\d+)</id>", r.text)} - ids
            if not new:
                break
            ids |= new
            page += 1
        return ids
    except KavitaError as e:
        log.debug("OPDS lookup failed: %s", e)
    return None


async def add_to_collection(k, collection_id: int, series_ids: list[int]) -> None:
    await k.request("POST", "/api/Collection/update-for-series",
                    json={"collectionTagId": int(collection_id), "seriesIds": [int(i) for i in series_ids]})


async def remove_from_collection(k, collection_id: int, title: str, series_ids: list[int]) -> None:
    await k.request("POST", "/api/Collection/update-series",
                    json={"tag": {"id": int(collection_id), "title": title or "", "summary": "", "promoted": False,
                                  "coverImageLocked": False},
                          "seriesIdsToRemove": [int(i) for i in series_ids]})


# ----------------------------------------------------------------------------- matching
def _names(items) -> list[str]:
    return [str(i.get("title") or i.get("name") or "") for i in (items or []) if isinstance(i, dict)]


def series_view(dto: dict, md: dict, library_name: str = "") -> dict:
    """What rules look at, from a Kavita series DTO plus its metadata."""
    status = md.get("publicationStatus")
    age = md.get("ageRating")
    creators = [n for key in CREATOR_KEYS for n in _names(md.get(key))]
    return {"id": int(dto["id"]),
            "name": dto.get("name") or dto.get("localizedName") or f"#{dto['id']}",
            "names": [n for n in (dto.get("name"), dto.get("localizedName"), dto.get("originalName")) if n],
            "genres": _names(md.get("genres")), "tags": _names(md.get("tags")),
            "author": list(dict.fromkeys(creators)),
            "status": [PUBLICATION_STATUS.get(status, str(status))] if status is not None else [],
            "age_rating": [AGE_RATING.get(age, str(age))] if age is not None else [],
            "library": [n for n in (library_name or dto.get("libraryName"),) if n]}


def check_pattern(pattern: str) -> re.Pattern:
    """Compile a user regex, refusing patterns that are long or have nested quantifiers (catastrophic backtracking)."""
    if len(pattern) > MAX_PATTERN:
        raise RuleError(f"A pattern is longer than {MAX_PATTERN} characters")
    if re.search(r"\([^)]*[+*][^)]*\)\s*[+*{]", pattern):
        raise RuleError(f"Pattern {pattern!r} repeats a repeated group; simplify it")
    try:
        return re.compile(pattern, re.I)
    except re.error as e:
        raise RuleError(f"Invalid regular expression {pattern!r}: {e}") from None


def _haystack(rule: dict, view: dict) -> list[str]:
    out: list[str] = []
    for field in rule.get("fields") or ["genres"]:
        key = "names" if field == "name" else field
        val = view.get(key)
        out += val if isinstance(val, list) else [val or ""]
    return [h.lower().strip()[:MAX_HAYSTACK] for h in out if h]


def rule_matches(rule: dict, view: dict) -> bool:
    """Case-insensitive. view = series_view(...) or {'name', 'genres': [...], 'tags': [...]} (name is also searched)."""
    view = {**view}
    view.setdefault("names", [view["name"]] if view.get("name") else [])
    haystack = _haystack(rule, view)
    mode = rule.get("match") or "contains"
    for kw in rule.get("keywords") or []:
        kw = str(kw).strip()
        if not kw:
            continue
        if mode == "regex":
            rx = check_pattern(kw)
            if any(rx.search(h) for h in haystack):
                return True
            continue
        kw = kw.lower()
        if mode == "exact":
            if kw in haystack:
                return True
        elif any(kw in h for h in haystack):
            return True
    return False


def clean_rule(data: dict) -> dict:
    name = str(data.get("name") or "").strip()
    raw_kw = data.get("keywords") or []
    if isinstance(raw_kw, str):
        raw_kw = re.split(r"[\n,]", raw_kw)
    keywords = [str(k).strip() for k in raw_kw if str(k).strip()]
    fields = [f for f in data.get("fields") or [] if f in FIELD_CHOICES]
    match = data.get("match") if data.get("match") in MATCH_CHOICES else "contains"
    try:
        cid = int(data.get("collection_id"))
    except (TypeError, ValueError):
        raise RuleError("Pick a collection.") from None
    if not name:
        raise RuleError("Give the rule a name.")
    if not keywords:
        raise RuleError("Add at least one keyword.")
    if not fields:
        raise RuleError("Pick at least one place to look in.")
    if match == "regex":
        for kw in keywords:
            check_pattern(kw)
    return {"name": name[:120], "keywords": keywords, "fields": fields, "match": match, "collection_id": cid,
            "enabled": bool(data.get("enabled", True)), "remove_stale": bool(data.get("remove_stale", False))}


def parse_ids(raw) -> set[int]:
    if isinstance(raw, (list, tuple, set)):
        raw = " ".join(str(x) for x in raw)
    return {int(x) for x in re.findall(r"\d+", str(raw or ""))}


def _truncate(header: str, lines: list[str], footer_fmt: str = "…and {n} more lines", limit: int = 3900) -> str:
    out, used = [], len(header.encode())
    for i, line in enumerate(lines):
        cost = len(line.encode()) + 1
        if used + cost > limit - 40:
            return header + "\n".join(out + [footer_fmt.format(n=len(lines) - i)])
        out.append(line)
        used += cost
    return header + "\n".join(out)


def build_notification(results: list[dict], dashboard_url: str = "") -> dict | None:
    """The message to publish after a run, or None when nothing changed. Series are grouped per collection."""
    groups = [r for r in results if r.get("added") or r.get("removed")]
    if not groups:
        return None
    added = sum(len(r.get("added") or []) for r in groups)
    removed = sum(len(r.get("removed") or []) for r in groups)
    lines: list[str] = []
    for r in groups:
        label = r.get("collection_title") or r["rule"]
        lines.append(f"**{label}** · +{len(r.get('added') or [])}" + (f" / -{len(r['removed'])}" if r.get("removed") else ""))
        lines.extend(f"- {s['name']}" for s in r.get("added") or [])
        lines.extend(f"- removed: {s['name']}" for s in r.get("removed") or [])
        lines.append("")
    if lines and lines[-1] == "":
        lines.pop()
    head = f"{len(groups)} collection{'s' if len(groups) != 1 else ''} updated\n\n"
    title = f"{added} series added to collections" + (f", {removed} removed" if removed else "")
    out = {"title": title, "message": _truncate(head, lines), "tags": ["card_file_box"], "priority": 3}
    if dashboard_url:
        link = f"{dashboard_url.rstrip('/')}/tools/collections"
        out["click"] = link
        out["actions"] = [{"action": "view", "label": "Open dashboard", "url": link}]
    return out


# ----------------------------------------------------------------------------- service
class CollectionsService:
    def __init__(self, sessionmaker, kavita, settings, outbox=None):
        self.sm, self.kavita, self.settings, self.outbox = sessionmaker, kavita, settings, outbox
        self.lock = asyncio.Lock()
        self.state = {"running": False, "progress": "", "started": None}

    # ---- rules
    async def rules(self) -> list[CollectionRule]:
        async with self.sm() as s:
            return list((await s.execute(select(CollectionRule).order_by(CollectionRule.id))).scalars())

    async def add_rule(self, data: dict) -> CollectionRule:
        clean = clean_rule(data)
        async with self.sm() as s, s.begin():
            row = CollectionRule(**clean)
            s.add(row)
            await s.flush()
        return row

    async def update_rule(self, rule_id: int, data: dict) -> CollectionRule:
        clean = clean_rule(data)
        async with self.sm() as s, s.begin():
            row = await s.get(CollectionRule, rule_id)
            if row is None:
                raise KeyError(rule_id)
            for k, v in clean.items():
                setattr(row, k, v)
        return row

    async def delete_rule(self, rule_id: int) -> None:
        async with self.sm() as s, s.begin():
            await s.execute(delete(CollectionRule).where(CollectionRule.id == rule_id))

    async def toggle_rule(self, rule_id: int) -> None:
        async with self.sm() as s, s.begin():
            row = await s.get(CollectionRule, rule_id)
            if row is None:
                raise KeyError(rule_id)
            row.enabled = not row.enabled

    # ---- history
    async def history(self, limit: int = 20) -> list[CollectionRun]:
        async with self.sm() as s:
            return list((await s.execute(select(CollectionRun).order_by(CollectionRun.id.desc()).limit(limit)))
                        .scalars())

    async def _add_history(self, entry: dict) -> None:
        async with self.sm() as s, s.begin():
            s.add(CollectionRun(**entry))
            await s.flush()
            old = (await s.execute(select(CollectionRun.id).order_by(CollectionRun.id.desc()).offset(MAX_HISTORY))
                   ).scalars().all()
            if old:
                await s.execute(delete(CollectionRun).where(CollectionRun.id.in_(old)))

    # ---- scope
    async def scope_kavita_ids(self) -> set[int]:
        """Kavita library ids selected by `col.library_ids` (libraries-table ids); empty set = everything."""
        wanted = parse_ids(await self.settings.get("col.library_ids"))
        if not wanted:
            return set()
        async with self.sm() as s:
            rows = (await s.execute(select(Library).where(Library.id.in_(wanted)))).scalars()
            return {l.kavita_library_id for l in rows if l.kavita_library_id is not None}

    # ---- run
    async def run(self, *, dry_run: bool = False, trigger: str = "manual", only_rule: int | None = None) -> dict:
        if self.lock.locked():
            return {"error": "A run is already in progress"}
        async with self.lock:
            return await self._run(dry_run, trigger, only_rule)

    async def _run(self, dry_run: bool, trigger: str, only_rule: int | None) -> dict:
        started = time.time()
        self.state.update(running=True, progress="Reading series", started=started)
        entry = {"trigger": trigger, "dry_run": dry_run, "status": "ok", "series_scanned": 0, "results": [],
                 "error": None, "duration_s": 0.0}
        try:
            all_rules = [r for r in await self.rules() if r.enabled or r.id == only_rule]
            rules = [r for r in all_rules if only_rule in (None, r.id)]
            if not rules:
                raise RuleError("No enabled rules")
            k = self.kavita
            if not k.configured:
                raise KavitaError("Kavita is not configured (KAVITA_URL / KAVITA_API_KEY).")
            k.cache.invalidate("kavita:series")
            scope = await self.scope_kavita_ids()
            series = await k.all_series()
            if scope:
                series = [s for s in series if int(s.get("libraryId", -1)) in scope]
            entry["series_scanned"] = len(series)
            try:
                lib_names = {int(l["id"]): l["name"] for l in await k.libraries()}
            except KavitaError:
                lib_names = {}
            self.state["progress"] = f"Reading metadata of {len(series)} series"
            sem = asyncio.Semaphore(6)

            async def fetch(dto):
                async with sem:
                    try:
                        md = await series_metadata(k, dto["id"])
                    except KavitaError as e:
                        log.warning("metadata for %s failed: %s", dto.get("id"), e)
                        md = {}
                return series_view(dto, md, lib_names.get(int(dto.get("libraryId", -1)), ""))

            views = await asyncio.gather(*(fetch(s) for s in series))
            present = {v["id"] for v in views}
            first_only = bool(await self.settings.get("col.first_match_only"))
            raw = {r.id: {v["id"] for v in views if rule_matches(_rd(r), v)} for r in all_rules}
            claimed: set[int] = set()
            chosen: dict[int, list[dict]] = {}
            for r in rules:
                mine = [v for v in views if v["id"] in raw[r.id] and not (first_only and v["id"] in claimed)]
                claimed.update(v["id"] for v in mine)
                chosen[r.id] = mine
            try:
                titles = {int(c["id"]): c.get("title") for c in await kavita_collections(k)}
            except (KavitaError, KeyError, TypeError):
                titles = {}
            for r in rules:
                self.state["progress"] = f"Updating collection for {r.name}"
                entry["results"].append(await self._apply_rule(k, r, chosen[r.id], raw, all_rules, present, titles,
                                                               scope, dry_run, entry))
        except Exception as e:  # noqa: BLE001 - surface every failure on the page
            log.exception("collections run failed")
            entry["status"], entry["error"] = "error", str(e)
        else:
            if not dry_run:
                await self._notify(entry["results"])
        finally:
            entry["duration_s"] = round(time.time() - started, 1)
            await self._add_history(entry)
            self.state.update(running=False, progress="", started=None)
        return {**entry, "started": datetime.now(timezone.utc).isoformat()}

    async def _apply_rule(self, k, r: CollectionRule, matched: list[dict], raw: dict, all_rules, present: set[int],
                          titles: dict, scope: set[int], dry_run: bool, entry: dict) -> dict:
        cid = r.collection_id
        res = {"rule": r.name, "rule_id": r.id, "collection_id": cid, "collection_title": titles.get(cid),
               "matched": len(matched), "added": [], "removed": [], "already": 0, "error": None}
        try:
            existing = await collection_series_ids(k, cid)
            new = [v for v in matched if existing is None or v["id"] not in existing]
            if new and not dry_run:
                await add_to_collection(k, cid, [v["id"] for v in new])
                async with self.sm() as s, s.begin():
                    for v in new:
                        await s.execute(insert(CollectionMember).values(
                            rule_id=r.id, series_id=v["id"], collection_id=cid, series_name=v["name"])
                            .on_conflict_do_update(index_elements=["rule_id", "series_id"],
                                                   set_={"series_name": v["name"], "collection_id": cid}))
            res["added"] = [{"id": v["id"], "name": v["name"]} for v in new]
            res["already"] = len(matched) - len(new)
            if r.remove_stale:
                await self._remove_stale(k, r, raw, all_rules, present, existing, scope, dry_run, res)
        except (KavitaError, RuleError) as e:
            res["error"] = str(e)
            entry["status"] = "partial"
        return res

    async def _remove_stale(self, k, r: CollectionRule, raw: dict, all_rules, present: set[int], existing,
                            scope: set[int], dry_run: bool, res: dict) -> None:
        async with self.sm() as s:
            tracked = list((await s.execute(select(CollectionMember).where(CollectionMember.rule_id == r.id)))
                           .scalars())
        matching_now = raw.get(r.id, set())
        # a series that another enabled rule of the same collection still matches stays in the collection
        keepers = set().union(*(raw.get(o.id, set()) for o in all_rules
                                if o.id != r.id and o.collection_id == r.collection_id))
        forget, remove = [], []
        for m in tracked:
            if m.series_id in matching_now:
                continue
            if m.series_id not in present:
                # outside this run's library scope: leave it alone; gone from Kavita entirely: just forget it
                if not scope:
                    forget.append(m)
                continue
            if existing is not None and m.series_id not in existing:
                forget.append(m)          # someone already took it out
            elif m.series_id in keepers:
                forget.append(m)
            else:
                remove.append(m)
        if remove and not dry_run:
            await remove_from_collection(k, r.collection_id, res.get("collection_title") or r.name,
                                         [m.series_id for m in remove])
        res["removed"] = [{"id": m.series_id, "name": m.series_name} for m in remove]
        if not dry_run and (forget or remove):
            ids = [m.series_id for m in forget + remove]
            async with self.sm() as s, s.begin():
                await s.execute(delete(CollectionMember).where(CollectionMember.rule_id == r.id,
                                                               CollectionMember.series_id.in_(ids)))

    async def _notify(self, results: list[dict]) -> None:
        if self.outbox is None:
            return
        cfg = await self.settings.all()
        msg = build_notification(results, cfg["notify.dashboard_url"])
        if not msg:
            return
        try:
            await self.outbox.enqueue_raw(channel="ntfy", target=await self.settings.get("col.topic"), message=msg)
        except Exception as e:  # noqa: BLE001
            log.warning("Collections notification not queued: %s", e)


def _rd(r: CollectionRule) -> dict:
    return {"keywords": list(r.keywords), "fields": list(r.fields), "match": r.match}
