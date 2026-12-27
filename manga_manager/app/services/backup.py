"""Export / import of aliases, libraries and settings as one JSON document (secrets excluded)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ... import __version__
from ..models import LIBRARY_TYPES, Alias, AliasHidden, Library, Setting
from ..settings_store import DEFAULTS, MANAGED_KEYS, SECRET_KEYS, SettingsError, SettingsStore
from ..validation import check_library_path

FORMAT = "manga-manager-backup"
VERSION = 1
MAX_TEXT = 300


async def export_data(sm) -> dict:
    """Everything an installation can be rebuilt from, except users, run history and secrets."""
    store = SettingsStore(sm)
    values = await store.all()
    async with sm() as s:
        aliases = list((await s.execute(select(Alias).order_by(func.lower(Alias.suwayomi_title)))).scalars())
        hidden = list((await s.execute(select(AliasHidden).order_by(AliasHidden.title_key))).scalars())
        libs = list((await s.execute(select(Library).order_by(Library.id))).scalars())
    return {
        "format": FORMAT, "version": VERSION, "app_version": __version__,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "settings": {k: v for k, v in values.items() if k not in SECRET_KEYS | MANAGED_KEYS},
        "aliases": [{"suwayomi_title": a.suwayomi_title, "kavita_name": a.kavita_name, "rank": a.rank,
                     "watch": a.watch} for a in aliases],
        "alias_hidden": [h.title for h in hidden],
        "libraries": [{"name": l.name, "category_rule": l.category_rule, "kavita_library_id": l.kavita_library_id,
                       "path": l.path, "type": l.type, "notify_topic": l.notify_topic, "intake_path": l.intake_path,
                       "enabled": l.enabled} for l in libs],
    }


@dataclass
class ImportReport:
    applied: bool = False
    settings: int = 0
    aliases_created: int = 0
    aliases_updated: int = 0
    hidden: int = 0
    libraries_created: int = 0
    libraries_updated: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.settings} setting(s), {self.aliases_created} alias(es) added and {self.aliases_updated} "
                f"updated, {self.hidden} hidden title(s), {self.libraries_created} librar"
                f"{'y' if self.libraries_created == 1 else 'ies'} added and {self.libraries_updated} updated")


def _text(value, what: str, errors: list[str], required: bool = True) -> str | None:
    if not isinstance(value, str) or (required and not value.strip()):
        errors.append(f"{what} must be text" if required else f"{what} must be text or null")
        return None
    value = " ".join(value.split())
    if len(value) > MAX_TEXT * 2:
        errors.append(f"{what} is too long")
        return None
    return value


def validate(data) -> tuple[dict, ImportReport]:
    """Parse and check a backup document. Returns (clean parts, report); any error means nothing is applied."""
    rep = ImportReport()
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        rep.errors.append("this is not a Manga Manager backup file")
        return {}, rep
    if not isinstance(data.get("version"), int) or data["version"] > VERSION:
        rep.errors.append(f"unsupported backup version {data.get('version')!r}")
        return {}, rep
    clean: dict = {"settings": {}, "aliases": [], "hidden": [], "libraries": []}
    raw_settings = data.get("settings") or {}
    if not isinstance(raw_settings, dict):
        rep.errors.append("settings must be an object")
        raw_settings = {}
    for key, value in raw_settings.items():
        if key in SECRET_KEYS:
            rep.warnings.append(f"{key} is a secret and is never imported")
            continue
        if key in MANAGED_KEYS:
            rep.warnings.append(f"{key} is switched on the Suwayomi > Scans page and is not imported")
            continue
        if key not in DEFAULTS:
            rep.warnings.append(f"unknown setting {key} skipped")
            continue
        try:
            clean["settings"][key] = SettingsStore.coerce(key, value)
        except SettingsError as exc:
            rep.errors.append(str(exc))
    for i, a in enumerate(data.get("aliases") or [], 1):
        if not isinstance(a, dict):
            rep.errors.append(f"aliases[{i}] must be an object")
            continue
        errs: list[str] = []
        title = _text(a.get("suwayomi_title"), f"aliases[{i}].suwayomi_title", errs)
        kav = a.get("kavita_name", "")
        kav = _text(kav, f"aliases[{i}].kavita_name", errs, required=False) if kav else ""
        rank, watch = a.get("rank", 0), bool(a.get("watch", False))
        if rank not in (0, 1, 2, 3) or isinstance(rank, bool):
            errs.append(f"aliases[{i}].rank must be 0-3")
        if not errs and not kav and not watch and rank == 0:
            pass                                    # a pending alias (official category): valid
        rep.errors += errs
        if not errs:
            clean["aliases"].append({"suwayomi_title": title, "kavita_name": kav or "", "rank": rank, "watch": watch})
    for i, t in enumerate(data.get("alias_hidden") or [], 1):
        errs = []
        title = _text(t, f"alias_hidden[{i}]", errs)
        rep.errors += errs
        if title:
            clean["hidden"].append(title)
    for i, l in enumerate(data.get("libraries") or [], 1):
        if not isinstance(l, dict):
            rep.errors.append(f"libraries[{i}] must be an object")
            continue
        errs = []
        name = _text(l.get("name"), f"libraries[{i}].name", errs)
        rule = _text(l.get("category_rule"), f"libraries[{i}].category_rule", errs)
        path = _text(l.get("path"), f"libraries[{i}].path", errs)
        typ = l.get("type", "manga")
        kid = l.get("kavita_library_id")
        if typ not in LIBRARY_TYPES:
            errs.append(f"libraries[{i}].type must be one of {', '.join(LIBRARY_TYPES)}")
        if kid is not None and (not isinstance(kid, int) or isinstance(kid, bool)):
            errs.append(f"libraries[{i}].kavita_library_id must be a number or null")
        for opt in ("notify_topic", "intake_path"):
            if l.get(opt) is not None and not isinstance(l.get(opt), str):
                errs.append(f"libraries[{i}].{opt} must be text or null")
        rep.errors += errs
        if not errs:
            clean["libraries"].append({"name": name, "category_rule": rule, "kavita_library_id": kid, "path": path,
                                       "type": typ, "notify_topic": l.get("notify_topic") or None,
                                       "intake_path": l.get("intake_path") or None,
                                       "enabled": bool(l.get("enabled", True))})
    return clean, rep


async def import_data(sm, data, *, dry_run: bool = False, user: str | None = None) -> ImportReport:
    """Merge a backup into this installation: settings are overwritten with the file's values, aliases and
    libraries are matched by title / category rule (case-insensitive) and updated or added; nothing is deleted.
    A library whose folder is missing here is imported disabled. All or nothing."""
    clean, rep = validate(data)
    if rep.errors:
        return rep
    rep.settings = len(clean["settings"])
    try:
        await _apply(sm, clean, rep, dry_run, user)
    except _Rollback:
        pass
    rep.applied = not dry_run
    return rep


class _Rollback(Exception):
    pass


async def _apply(sm, clean: dict, rep: ImportReport, dry_run: bool, user: str | None) -> None:
    async with sm() as s, s.begin():
        for a in clean["aliases"]:
            row = (await s.execute(select(Alias).where(func.lower(Alias.suwayomi_title) == a["suwayomi_title"].casefold())
                                   )).scalar_one_or_none()
            if row is None:
                rep.aliases_created += 1
                s.add(Alias(**a, updated_by=user or "import"))
            else:
                rep.aliases_updated += 1
                row.kavita_name, row.rank, row.watch, row.updated_by = a["kavita_name"], a["rank"], a["watch"], user or "import"
        have = {r.title_key for r in (await s.execute(select(AliasHidden))).scalars()}
        for t in clean["hidden"]:
            if t.casefold() not in have:
                have.add(t.casefold())
                rep.hidden += 1
                s.add(AliasHidden(title_key=t.casefold(), title=t))
        for l in clean["libraries"]:
            row = (await s.execute(select(Library).where(func.lower(Library.category_rule) == l["category_rule"].casefold())
                                   )).scalar_one_or_none()
            problems = check_library_path(l["path"])
            if problems and l["enabled"]:
                l["enabled"] = False
                rep.warnings.append(f"{l['name']}: {problems[0]}; imported disabled")
            if row is None:
                rep.libraries_created += 1
                s.add(Library(**l))
            else:
                rep.libraries_updated += 1
                for k, v in l.items():
                    setattr(row, k, v)
        for key, value in clean["settings"].items():
            await s.execute(insert(Setting).values(key=key, value=value)
                            .on_conflict_do_update(index_elements=["key"], set_={"value": value}))
        if dry_run:
            raise _Rollback


# --------------------------------------------------------------------------- scheduled backups
FILE_RE = re.compile(r"^manga-manager-backup-\d{8}-\d{6}\.json$")


def backup_files(directory: str | Path) -> list[Path]:
    """The scheduled backups in a folder, oldest first (the name carries the time; other files are never touched)."""
    d = Path(directory)
    if not d.is_dir():
        return []
    return sorted((p for p in d.iterdir() if p.is_file() and FILE_RE.match(p.name)), key=lambda p: p.name)


def prune_backups(directory: str | Path, keep: int) -> list[str]:
    """Delete the oldest backups so that at most `keep` (at least 1) remain. Returns the deleted names."""
    files = backup_files(directory)
    doomed = files[:max(0, len(files) - max(1, int(keep)))]
    for p in doomed:
        p.unlink(missing_ok=True)
    return [p.name for p in doomed]


async def write_backup(sm, directory: str | Path, *, now: datetime | None = None) -> Path:
    """Export to `<directory>/manga-manager-backup-YYYYmmdd-HHMMSS.json` (written to a temp file first)."""
    data = await export_data(sm)
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now().astimezone()).strftime("%Y%m%d-%H%M%S")
    target = d / f"manga-manager-backup-{stamp}.json"
    tmp = d / f".{target.name}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def backup_due(now: datetime, hour: int, every_days: int, last: datetime | None) -> bool:
    """Once the day's backup hour has passed and `every_days` days have gone by since the last one (a missed backup
    is made at the next check)."""
    if now.hour < hour:
        return False
    return last is None or (now.date() - last.astimezone(now.tzinfo).date()).days >= max(1, every_days)
