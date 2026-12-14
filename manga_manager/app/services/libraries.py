"""Library mapping services shared by the UI: discovery of unmapped items, path checks, legacy config.yml import."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..models import IgnoredItem, Library
from ..validation import check_library_path


def rule_matches(rule: str, category: str) -> bool:
    return fnmatchcase(category.casefold(), rule.casefold())


def glob_escape(text: str) -> str:
    """Escape fnmatch metacharacters so a literal category name can be combined with a trailing wildcard."""
    return re.sub(r"([*?\[])", r"[\1]", text)


# ------------------------------------------------------------------ path checks
@dataclass
class PathReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    same_filesystem: bool | None = None  # None = could not be determined

    @property
    def ok(self) -> bool:
        return not self.errors


def check_path(path: str, source: str = "", other_paths: list[str] | None = None) -> PathReport:
    """Validate a library folder. `source` is the Suwayomi downloads folder: files are moved from there, so the
    library should live on the same filesystem (a cross-device move is a copy, not an atomic rename)."""
    path = (path or "").strip()
    rep = PathReport(errors=check_library_path(path) if path else ["enter the folder as an absolute path"])
    if rep.errors:
        return rep
    for other in other_paths or []:
        if os.path.normpath(other) == os.path.normpath(path):
            rep.warnings.append("another library already uses this folder")
            break
    source = (source or "").strip()
    if source and os.path.isdir(source):
        try:
            rep.same_filesystem = os.stat(source).st_dev == os.stat(path).st_dev
        except OSError:
            rep.same_filesystem = None
        if rep.same_filesystem is False:
            rep.warnings.append("this folder is on a different filesystem than the Suwayomi downloads; moves will "
                                "copy instead of renaming, which is slower and not atomic")
    return rep


# ------------------------------------------------------------------ discovery
@dataclass
class Discovery:
    kavita: list[dict] = field(default_factory=list)      # unmapped Kavita libraries
    categories: list[dict] = field(default_factory=list)  # unmapped Suwayomi categories
    ignored: list[dict] = field(default_factory=list)     # unmapped but ignored: [{source, id, name, kind, present}]
    errors: dict[str, str] = field(default_factory=dict)  # source -> message
    configured: dict[str, bool] = field(default_factory=dict)

    def grouped(self) -> tuple[list[dict], list[dict]]:
        """([{category, kavita|None}], kavita-only libraries): a category and the Kavita library with the same name
        are one item to approve."""
        pairs, used = [], set()
        for cat in self.categories:
            match = suggest_kavita_library(cat["name"], self.kavita)
            if match:
                used.add(match["id"])
            pairs.append({"category": cat, "kavita": match})
        return pairs, [k for k in self.kavita if k["id"] not in used]

    @property
    def count(self) -> int:
        """Items to approve (paired category + library count once)."""
        pairs, kavita_only = self.grouped()
        return len(pairs) + len(kavita_only)


async def load_ignored(sessionmaker) -> dict[tuple[str, str], str]:
    """{(source, id): name} of everything the admin chose to ignore."""
    async with sessionmaker() as s:
        return {(r.source, r.external_id): r.name for r in (await s.execute(select(IgnoredItem))).scalars()}


async def discover_unmapped(kavita, suwayomi, libraries: list[Library],
                            ignored: dict[tuple[str, str], str] | None = None) -> Discovery:
    """Kavita libraries nobody maps to and Suwayomi categories no rule matches (clients cache for a short TTL).
    Items in `ignored` ({(source, id): name}) are left out of the lists and returned in `.ignored` instead; entries
    that no longer exist in Kavita/Suwayomi are still listed there (`present` False) so they can be un-ignored."""
    ignored = ignored or {}
    out = Discovery(configured={"kavita": kavita.configured, "suwayomi": suwayomi.configured})
    mapped_ids = {lib.kavita_library_id for lib in libraries if lib.kavita_library_id is not None}
    seen: set[tuple[str, str]] = set()
    if kavita.configured:
        try:
            for k in await kavita.libraries():
                if k["id"] in mapped_ids:
                    continue
                key = ("kavita", str(k["id"]))
                if key in ignored:
                    seen.add(key)
                    out.ignored.append({"source": "kavita", "id": key[1], "name": k["name"], "kind": "Kavita library",
                                        "present": True})
                else:
                    out.kavita.append(k)
        except Exception as exc:  # noqa: BLE001 - shown to the admin, never fatal for the page
            out.errors["kavita"] = str(exc)
    if suwayomi.configured:
        try:
            for c in await suwayomi.categories():
                if any(rule_matches(lib.category_rule, c["name"]) for lib in libraries):
                    continue
                key = ("suwayomi", str(c["id"]))
                if key in ignored:
                    seen.add(key)
                    out.ignored.append({"source": "suwayomi", "id": key[1], "name": c["name"],
                                        "kind": "Suwayomi category", "present": True})
                else:
                    out.categories.append(c)
        except Exception as exc:  # noqa: BLE001
            out.errors["suwayomi"] = str(exc)
    for (source, ident), name in sorted(ignored.items()):
        if (source, ident) not in seen and source not in out.errors:
            out.ignored.append({"source": source, "id": ident, "name": name or ident,
                                "kind": "Kavita library" if source == "kavita" else "Suwayomi category",
                                "present": False})
    return out


def suggest_kavita_library(category: str, kavita_libs: list[dict]) -> dict | None:
    """The Kavita library whose name equals the category name (case-insensitive), if there is exactly one."""
    hits = [k for k in kavita_libs if k["name"].casefold() == category.casefold()]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ legacy 3.x config.yml
@dataclass
class ImportResult:
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class LegacyLibrary:
    name: str
    category_rule: str
    kavita_library_id: int
    path: str


def parse_legacy_libraries(text: str) -> tuple[list[LegacyLibrary], list[str]]:
    """Parse the `libraries:` section of a 3.x config.yml. 3.x matched categories as a case-insensitive PREFIX, so
    `Regular` becomes the glob `Regular*`. Returns (libraries, problems); unparseable entries are reported, not fatal."""
    problems: list[str] = []
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        return [], [f"config is not valid YAML: {exc}"]
    if not isinstance(raw, dict):
        return [], ["config must be a YAML mapping"]
    entries = raw.get("libraries") or []
    if not isinstance(entries, list):
        return [], ["`libraries` must be a list"]
    out = []
    for i, lib in enumerate(entries, 1):
        try:
            category = str(lib["category"]).strip()
            if not category:
                raise ValueError("empty category")
            out.append(LegacyLibrary(name=str(lib.get("label") or category).strip(),
                                     category_rule=glob_escape(category) + "*",
                                     kavita_library_id=int(lib["kavita_library_id"]), path=str(lib["path"])))
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"libraries[{i}] skipped ({exc}); it needs category, kavita_library_id and path")
    if (raw.get("novels") or {}).get("libraries"):
        problems.append("novels.libraries are not imported (they have no Suwayomi category); add them with "
                        "the type 'novel' on the Libraries page")
    return out, problems


async def import_legacy_libraries(sessionmaker: async_sessionmaker, text: str) -> ImportResult:
    """Insert the 3.x libraries as mappings. Rules that already exist are skipped. A library whose folder is not
    usable from here is still imported but disabled, so the pipeline never runs against a broken path."""
    parsed, problems = parse_legacy_libraries(text)
    res = ImportResult(errors=[p for p in problems if "skipped" in p or "YAML" in p or "must be" in p],
                       warnings=[p for p in problems if "not imported" in p])
    async with sessionmaker() as s, s.begin():
        existing = {r.casefold() for r in (await s.execute(select(Library.category_rule))).scalars()}
        for lib in parsed:
            if lib.category_rule.casefold() in existing:
                res.skipped.append(f"{lib.name} (rule {lib.category_rule} already mapped)")
                continue
            issues = check_library_path(lib.path)
            s.add(Library(name=lib.name, category_rule=lib.category_rule, kavita_library_id=lib.kavita_library_id,
                          path=lib.path, type="manga", enabled=not issues))
            existing.add(lib.category_rule.casefold())
            res.created.append(lib.name)
            if issues:
                res.warnings.append(f"{lib.name}: {issues[0]}; imported disabled")
    return res


def legacy_config_path() -> Path:
    return Path(os.environ.get("MANGA_MANAGER_CONFIG", "/config/config.yml"))
