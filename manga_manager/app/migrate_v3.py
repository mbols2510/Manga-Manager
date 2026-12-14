"""Import a 3.x installation into the 4.x tables.

    python -m manga_manager import-v3 [--dry-run] [--source-schema public] [-c /config/config.yml]
    Settings > Migrate from 3.x (admin)

3.x keeps its tables in the `public` schema of the PostgreSQL database; 4.x lives in its own schema (default
`mm4`), so both can sit in one database. The importer only SELECTs from the 3.x schema and writes to the 4.x one,
in a single transaction: a dry run executes exactly the same statements and rolls back, so its report is exact.
It is idempotent: rows that already exist are skipped, never overwritten, so changes made in 4.x survive a re-run.

What is mapped
  aliases (rank, "no official yet" watch entries), hidden titles, update history (with media), the last 500 runs,
  chapter sources, cover uploads, users (scrypt hashes kept), settings (including kavita.public_url from config.yml,
  its ${KAVITA_PUBLIC_URL} or the KAVITA_PUBLIC_URL variable: re-run import-v3 to fill it in later; it only fills an empty
  value, an address saved in 4.x is kept), libraries from config.yml (or the library
  list saved by the 3.x Workflow tab), Collections rules, the Workflow tab's extra steps and its overrides,
  Missing-chapters ignore list.
What is skipped, and reported as such
  scan caches (Doubles, Missing chapters), the Doubles trash index, collection run history, the activity feed and
  the 3.x-only settings (Kavita/Suwayomi connection: those come from the environment in 4.x).
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .database import run_migrations
from .services.libraries import glob_escape
from .settings_store import DEFAULTS, ENV_FALLBACKS, SettingsError, SettingsStore
from .validation import check_library_path

log = logging.getLogger(__name__)

WATCH_MARK = "auto-noofficial"   # 3.x aliases.updated_by of a "no official version yet" entry
RUNS_LIMIT = 500
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# 3.x settings key -> 4.x settings key (same meaning, value copied)
SETTING_MAP = {
    "ntfy.url": "notify.ntfy_url", "ntfy.topic": "notify.ntfy_topic", "ntfy.token": "notify.ntfy_token",
    "discord.webhook_url": "notify.discord_webhook", "web.public_url": "notify.dashboard_url",
}
# settings that are environment variables in 4.x: reported with the variable to set, never copied
ENV_SETTINGS = {"kavita.url": "KAVITA_URL", "kavita.api_key": "KAVITA_API_KEY", "suwayomi.url": "SUWAYOMI_URL",
                "suwayomi.username": "SUWAYOMI_USERNAME", "suwayomi.password": "SUWAYOMI_PASSWORD"}
ENV_SECRETS = {"kavita.api_key", "suwayomi.password"}
# the Workflow tab's overrides (attribute names of the 3.x Config) -> 4.x settings
OVERRIDE_MAP = {
    "interval_minutes": "run.interval_minutes", "settle_seconds": "pipeline.settle_seconds",
    "wait_for_whole_manga": "pipeline.wait_for_whole_manga", "check_download_queue": "pipeline.check_download_queue",
    "align_series_name": "kavita.align_series_name", "src_enabled": "src.enabled", "scan_delay": "kavita.scan_delay",
    "scan_bulk_enabled": "kavita.scan_bulk_enabled", "scan_bulk_threshold": "kavita.scan_bulk_threshold",
    "covers_enabled": "covers.enabled",
}
# settings a re-run may fill in when 4.x holds only an empty value; any other stored value is never touched
# (an empty string / empty list counts as "never set": saving the Settings form writes those for untouched fields)
FILL_WHEN_EMPTY = {"kavita.public_url", "notify.ntfy_url", "notify.ntfy_token", "notify.ntfy_topic",
                   "notify.discord_webhook", "notify.dashboard_url", "notify.discord_emoji_new",
                   "notify.discord_emoji_replaced", "notify.discord_emoji_duplicate", "notify.novels_ntfy_topic",
                   "notify.novels_ntfy_url", "notify.novels_ntfy_token", "notify.novels_discord_webhook",
                   "pipeline.official_library", "pipeline.no_official_categories", "ui.mature_categories",
                   "ui.blur_categories"}
KV_SKIPPED = {
    ("dc", "series"): "Doubles scan result (a cache; the next scan rebuilds it)",
    ("dc", "meta"): "Doubles scan/digest state (a cache)",
    ("dc", "trash"): "Doubles trash index (the trashed files stay where 3.x put them; 4.x keeps its own trash)",
    ("miss", "result"): "Missing-chapters scan result (a cache; the next check rebuilds it)",
    ("col", "history"): "Collections run history (4.x keeps its own format)",
}


class MigrationError(Exception):
    """Nothing can be imported (no 3.x tables, same schema, ...). The message is meant for the user."""


@dataclass
class Count:
    created: int = 0
    skipped: int = 0

    def add(self, created: bool) -> None:
        if created:
            self.created += 1
        else:
            self.skipped += 1


@dataclass
class Report:
    dry_run: bool = False
    source_schema: str = "public"
    target_schema: str = ""
    counts: dict[str, Count] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)     # data deliberately not imported, with the reason
    warnings: list[str] = field(default_factory=list)
    env_hints: list[str] = field(default_factory=list)   # 4.x settings that now live in the environment
    done: bool = False

    def count(self, name: str) -> Count:
        return self.counts.setdefault(name, Count())

    def lines(self) -> list[str]:
        out = [f"3.x import ({'dry run, nothing was written' if self.dry_run else 'applied'}): "
               f"schema {self.source_schema!r} -> {self.target_schema!r}"]
        for name, c in self.counts.items():
            out.append(f"  {name:<18} {c.created} {'would be added' if self.dry_run else 'added'}, {c.skipped} already there")
        if self.env_hints:
            out.append("Set these in the 4.x environment (.env):")
            out += [f"  {h}" for h in self.env_hints]
        if self.skipped:
            out.append("Not imported:")
            out += [f"  - {s}" for s in self.skipped]
        if self.warnings:
            out.append("Check:")
            out += [f"  ! {w}" for w in self.warnings]
        return out

    def text(self) -> str:
        return "\n".join(self.lines())


# ------------------------------------------------------------------------------------ helpers
def _ident(name: str) -> str:
    if not _IDENT.match(name or ""):
        raise MigrationError(f"{name!r} is not a usable schema name")
    return f'"{name}"'


def _table_exists(conn, schema: str, table: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f'"{schema}".{table}',)).fetchone()["ok"]


def _rows(conn, schema: str, table: str, order: str = "", limit: int | None = None) -> list[dict]:
    if not _table_exists(conn, schema, table):
        return []
    sql = f"SELECT * FROM {_ident(schema)}.{table}" + (f" ORDER BY {order}" if order else "")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return list(conn.execute(sql))


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _expand_env(value: Any) -> Any:
    """${VAR} / ${VAR:default} / ${VAR:-default} in config.yml values, like 3.x did."""
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-?([^}]*))?\}",
                      lambda m: os.environ.get(m.group(1)) or m.group(2) or "", value)
    return value


def read_config(path: str | os.PathLike | None, report: Report) -> dict:
    """config.yml as plain data (no validation, never writes). Missing or unreadable: an empty config."""
    path = Path(path or os.environ.get("MANGA_MANAGER_CONFIG", "/config/config.yml"))
    if not path.is_file():
        report.warnings.append(f"no config.yml at {path}: libraries and file-based settings were not imported "
                               "(add libraries under Libraries, or pass --config)")
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        report.warnings.append(f"{path} could not be read ({exc}); config.yml was ignored")
        return {}
    if not isinstance(raw, dict):
        report.warnings.append(f"{path} is not a YAML mapping; config.yml was ignored")
        return {}
    return _expand_env(raw)


def _coerce_setting(key: str, value: Any) -> Any:
    """Value as the 4.x store wants it, or SettingsError."""
    typ = DEFAULTS[key][1]
    if typ is list and isinstance(value, str):
        value = [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]
    elif typ is int and isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        value = int(value.strip())
    elif typ is float and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    elif typ is bool and isinstance(value, str):
        value = _bool(value)
    return SettingsStore.coerce(key, value)


def _ensure_tool_settings() -> None:
    """The tool tabs register their settings into DEFAULTS when the app is built; make sure that happened."""
    from .tools import collections_settings, settings as tool_settings  # noqa: F401
    collections_settings.register()


def _names(value: Any) -> list[str]:
    """A 3.x list setting: a YAML list or a comma / newline separated string."""
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"[,\n]", value)
    return [str(v).strip() for v in value if str(v).strip()]


# ------------------------------------------------------------------------------------ the import
def config_settings(cfg: dict) -> dict[str, Any]:
    """3.x config.yml values that have a 4.x setting. Only what the file actually states."""
    out: dict[str, Any] = {}

    def put(key: str, section: dict, name: str, conv=lambda v: v) -> None:
        if isinstance(section, dict) and section.get(name) not in (None, ""):
            out[key] = conv(section[name])

    sched, paths = cfg.get("schedule") or {}, cfg.get("paths") or {}
    suwa, kav, cov = cfg.get("suwayomi") or {}, cfg.get("kavita") or {}, cfg.get("covers") or {}
    ntfy, discord, web = cfg.get("ntfy") or {}, cfg.get("discord") or {}, cfg.get("web") or {}
    put("run.interval_minutes", sched, "interval_minutes", int)
    put("paths.suwayomi_downloads", paths, "downloads", lambda v: str(v))
    put("paths.suwayomi_thumbnails", paths, "suwayomi_thumbnails", lambda v: str(v))
    put("pipeline.settle_seconds", paths, "settle_seconds", int)
    put("pipeline.wait_for_whole_manga", paths, "wait_for_whole_manga", _bool)
    put("pipeline.extensions", paths, "extensions", list)
    put("pipeline.check_download_queue", suwa, "check_download_queue", _bool)
    if "official_library" in suwa and suwa["official_library"] is not None:
        out["pipeline.official_library"] = str(suwa["official_library"]).strip()
    if suwa.get("no_official_categories") is not None:
        out["pipeline.no_official_categories"] = _names(suwa["no_official_categories"])
    for name in ("align_series_name", "scan_bulk_enabled"):
        put(f"kavita.{name}", kav, name, _bool)
    # the address Kavita links open in a browser; config.yml (`kavita.public_url`, may be ${KAVITA_PUBLIC_URL}) first,
    # then the environment the 3.x container ran with
    put("kavita.public_url", kav, "public_url", lambda v: str(v).strip().rstrip("/"))
    if "kavita.public_url" not in out and os.environ.get("KAVITA_PUBLIC_URL", "").strip():
        out["kavita.public_url"] = os.environ["KAVITA_PUBLIC_URL"].strip().rstrip("/")
    for name in ("new_series_timeout", "scan_delay", "scan_bulk_threshold", "scan_poll_interval", "scan_wait_timeout"):
        put(f"kavita.{name}", kav, name, int)
    put("covers.enabled", cov, "enabled", _bool)
    put("covers.lock", cov, "lock", _bool)
    put("covers.write_file", cov, "write_cover_file", _bool)
    put("covers.file_name", cov, "file_name", str)
    if _bool(ntfy.get("enabled")):
        put("notify.ntfy_url", ntfy, "url", lambda v: str(v).rstrip("/"))
        put("notify.ntfy_topic", ntfy, "topic", str)
        put("notify.ntfy_token", ntfy, "token", str)
        put("notify.delay_seconds", ntfy, "delay_seconds", float)
    if _bool(discord.get("enabled")):
        put("notify.discord_webhook", discord, "webhook_url", str)
    put("notify.dashboard_url", web, "public_url", lambda v: str(v).rstrip("/"))
    put("ui.blur_categories", web, "blur_categories", _names)
    if "mature_categories" in web or isinstance(cfg.get("frame"), dict) and "categories" in cfg["frame"]:
        frame = cfg.get("frame") if isinstance(cfg.get("frame"), dict) else {}
        # 3.x had two lists (web.mature_categories for the badge, frame.categories for the frame); 4.x has one
        merged = [*_names(web.get("mature_categories")), *_names(frame.get("categories"))]
        if merged:
            out["ui.mature_categories"] = list(dict.fromkeys(merged))
    for key, name in (("notify.discord_emoji_new", "emoji_new"), ("notify.discord_emoji_replaced", "emoji_replaced"),
                      ("notify.discord_emoji_duplicate", "emoji_duplicate")):
        put(key, discord, name, str)
    novels = cfg.get("novels") or {}
    put("notify.novels_ntfy_topic", novels, "ntfy_topic", str)
    put("notify.novels_ntfy_url", novels, "ntfy_url", lambda v: str(v).rstrip("/"))
    put("notify.novels_ntfy_token", novels, "ntfy_token", str)
    put("notify.novels_discord_webhook", novels, "discord_webhook_url", str)
    put("pipeline.keep_days", web, "keep_days", int)
    return out


def import_settings(conn, dst: str, v3_settings: dict[str, Any], workflow_overrides: dict, cfg: dict,
                    report: Report) -> None:
    """Layers, lowest first (the same precedence 3.x used): config.yml < Workflow overrides < saved settings."""
    _ensure_tool_settings()
    values: dict[str, Any] = {}
    for key, value in config_settings(cfg).items():
        values[key] = value
    for attr, value in (workflow_overrides or {}).items():
        if attr in OVERRIDE_MAP:
            values[OVERRIDE_MAP[attr]] = value
    enabled = {"ntfy": v3_settings.get("ntfy.enabled"), "discord": v3_settings.get("discord.enabled")}
    for key, value in v3_settings.items():
        if key in ENV_SETTINGS:
            shown = "<your value, not copied>" if key in ENV_SECRETS else value
            if value not in (None, ""):
                report.env_hints.append(f"{ENV_SETTINGS[key]}={shown}")
            continue
        if key in ("ntfy.enabled", "discord.enabled"):
            continue
        if key in SETTING_MAP:
            group = "ntfy" if key.startswith("ntfy.") else "discord" if key.startswith("discord.") else None
            if group and enabled[group] is not None and not _bool(enabled[group]):
                report.skipped.append(f"setting {key}: {group} was turned off in 3.x, so its address was not imported")
                continue
            values[SETTING_MAP[key]] = value
        elif key in DEFAULTS:
            values[key] = value
        elif key.startswith("_") or key.startswith("auth."):
            continue
        else:
            report.skipped.append(f"setting {key}: no 4.x equivalent")
    # the 3.x container got NTFY_TOKEN, DISCORD_WEBHOOK_URL ... from `env_file: .env`: when the importer runs with the
    # same environment, those values are kept in the database too (fill-only-if-empty, like everything else)
    off = {g for g, v in enabled.items() if v is not None and not _bool(v)}
    for var, key in ENV_FALLBACKS.items():
        raw = os.environ.get(var, "").strip()
        group = "ntfy" if key.startswith("notify.ntfy") else "discord" if key.startswith("notify.discord") else None
        if raw and key in FILL_WHEN_EMPTY and not values.get(key) and group not in off:
            values[key] = raw.rstrip("/") if key.endswith("_url") else raw
    # library id lists: 3.x stored Kavita library ids, 4.x Collections stores ids of the Libraries page
    if "col.library_ids" in values:
        kavita_ids = [int(x) for x in re.findall(r"\d+", str(values["col.library_ids"]))]
        mapped = {r["kavita_library_id"]: r["id"] for r in conn.execute(
            f"SELECT id, kavita_library_id FROM {_ident(dst)}.libraries")}
        values["col.library_ids"] = [mapped[k] for k in kavita_ids if k in mapped]
        lost = [k for k in kavita_ids if k not in mapped]
        if lost:
            report.warnings.append(f"col.library_ids: Kavita librar{'y' if len(lost) == 1 else 'ies'} "
                                   f"{', '.join(map(str, lost))} not mapped on the Libraries page; left out")
    for key in ("dc.library_ids", "miss.library_ids"):
        if key in values and isinstance(values[key], str):
            values[key] = [int(x) for x in re.findall(r"\d+", values[key])]
    for key, value in sorted(values.items()):
        try:
            clean = _coerce_setting(key, value)
        except (SettingsError, ValueError, TypeError) as exc:
            report.warnings.append(f"setting {key} skipped: {exc}")
            continue
        if key in FILL_WHEN_EMPTY and clean:
            # a stored empty value means "never set" (saving the form writes "" or []), so it may still be filled in
            cur = conn.execute(f"INSERT INTO {_ident(dst)}.settings (key, value) VALUES (%s, %s) "
                               "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value "
                               f"WHERE {_ident(dst)}.settings.value IN ('\"\"'::jsonb, '[]'::jsonb, 'null'::jsonb)",
                               (key, Jsonb(clean)))
        else:
            cur = conn.execute(f"INSERT INTO {_ident(dst)}.settings (key, value) VALUES (%s, %s) "
                               "ON CONFLICT (key) DO NOTHING", (key, Jsonb(clean)))
        report.count("settings").add(cur.rowcount > 0)


def import_aliases(conn, dst: str, src: str, cfg: dict, report: Report) -> None:
    d = _ident(dst)
    for r in _rows(conn, src, "aliases", "suwayomi_title"):
        kavita_name = r.get("kavita_name") or ""
        watch = r.get("updated_by") == WATCH_MARK and not kavita_name
        by = "auto" if r.get("updated_by") == WATCH_MARK else r.get("updated_by")
        cur = conn.execute(
            f"INSERT INTO {d}.aliases (suwayomi_title, kavita_name, rank, watch, updated_by, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,COALESCE(%s, now())) ON CONFLICT DO NOTHING",
            (r["suwayomi_title"], kavita_name, int(r.get("rank") or 0), watch, by, r.get("updated_at")))
        report.count("aliases").add(cur.rowcount > 0)
    # aliases written in config.yml (3.x: a dashboard alias for the same title wins, which "already there" gives)
    for title, name in (cfg.get("aliases") or {}).items() if isinstance(cfg.get("aliases"), dict) else []:
        cur = conn.execute(
            f"INSERT INTO {d}.aliases (suwayomi_title, kavita_name, rank, watch, updated_by) "
            "VALUES (%s,%s,0,false,'config.yml') ON CONFLICT DO NOTHING", (str(title), str(name)))
        report.count("aliases").add(cur.rowcount > 0)
    for r in _rows(conn, src, "alias_hidden", "title_key"):
        cur = conn.execute(f"INSERT INTO {d}.alias_hidden (title_key, title) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                           (r["title_key"], r["title"]))
        report.count("hidden titles").add(cur.rowcount > 0)


def import_libraries(conn, dst: str, cfg: dict, wf_libraries: list | None, check_paths: bool, report: Report) -> None:
    d = _ident(dst)
    existing = {r["category_rule"].casefold() for r in conn.execute(f"SELECT category_rule FROM {d}.libraries")}
    entries: list[dict] = []
    source = wf_libraries if isinstance(wf_libraries, list) and wf_libraries else cfg.get("libraries") or []
    if wf_libraries:
        report.warnings.append("libraries came from the list saved by the 3.x Workflow tab (it overrides config.yml)")
    for i, lib in enumerate(source if isinstance(source, list) else [], 1):
        try:
            category = str(lib["category"]).strip()
            if not category:
                raise ValueError("empty category")
            entries.append({"name": str(lib.get("label") or category).strip(), "rule": glob_escape(category) + "*",
                            "kid": int(lib["kavita_library_id"]), "path": str(lib["path"]), "type": "manga",
                            "intake": None, "topic": None, "enabled": True})
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            report.warnings.append(f"libraries[{i}] skipped ({exc}); it needs category, kavita_library_id and path")
    novels = cfg.get("novels") or {}
    for i, lib in enumerate(novels.get("libraries") or [], 1):
        try:
            label = str(lib["label"]).strip()
            fanfic = "fanfic" in label.casefold()
            entries.append({"name": label, "rule": f"intake:{label}", "kid": int(lib["kavita_library_id"]),
                            "path": str(lib["path"]), "type": "fanfic" if fanfic else "novel",
                            "intake": str(lib.get("input") or "") or None,
                            "topic": str(novels.get("ntfy_topic") or "") or None,
                            "enabled": _bool(novels.get("enabled"))})
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            report.warnings.append(f"novels.libraries[{i}] skipped ({exc})")
    for e in entries:
        if e["rule"].casefold() in existing:
            report.count("libraries").add(False)
            continue
        issues = check_library_path(e["path"]) if check_paths else []
        if issues:
            e["enabled"] = False
            report.warnings.append(f"library {e['name']}: {issues[0]}; imported but switched off")
        conn.execute(
            f"INSERT INTO {d}.libraries (name, category_rule, kavita_library_id, path, type, notify_topic, "
            "intake_path, enabled) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (e["name"][:120], e["rule"][:200], e["kid"], e["path"], e["type"], e["topic"], e["intake"], e["enabled"]))
        existing.add(e["rule"].casefold())
        report.count("libraries").add(True)
        if e["type"] != "manga" and not e["enabled"] and not issues:
            report.warnings.append(f"library {e['name']}: novels were switched off in 3.x, so it is imported switched off")


def import_history(conn, dst: str, src: str, report: Report) -> None:
    d = _ident(dst)
    libs = list(conn.execute(f"SELECT id, name, kavita_library_id FROM {d}.libraries"))
    by_name = {l["name"].casefold(): l["id"] for l in libs}
    by_kavita = {l["kavita_library_id"]: l["id"] for l in libs if l["kavita_library_id"] is not None}
    have = {(r["created_at"], r["title"], r["media"]) for r in conn.execute(
        f"SELECT created_at, title, media FROM {d}.updates")}
    unmatched: set[str] = set()
    for r in _rows(conn, src, "updates", "id"):
        media = r.get("media") or "manga"
        key = (r["created_at"], r["title"], media)
        if key in have:
            report.count("updates").add(False)
            continue
        lib = by_kavita.get(r.get("kavita_library_id")) or by_name.get(str(r.get("category") or "").casefold())
        if lib is None and r.get("category"):
            unmatched.add(str(r["category"]))
        conn.execute(
            f"INSERT INTO {d}.updates (created_at, library_id, title, media, is_new, chapters, source, suwayomi_id, "
            "kavita_series_id, destination, replaced, duplicates, moves, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'[]','active')",
            (r["created_at"], lib, r["title"], media, bool(r["is_new"]), Jsonb(r.get("chapters") or []),
             r.get("source"), r.get("suwayomi_id"), r.get("kavita_series_id"), r.get("destination"),
             Jsonb(r.get("replaced") or []), Jsonb(r.get("duplicates") or [])))
        have.add(key)
        report.count("updates").add(True)
    if unmatched:
        report.warnings.append("updates of these 3.x categories have no matching library yet (shown without one): "
                               + ", ".join(sorted(unmatched)))
    # the last runs only; older ones are noise
    runs = _rows(conn, src, "runs", "id DESC", RUNS_LIMIT)[::-1]
    have_runs = {r["started_at"] for r in conn.execute(f"SELECT started_at FROM {d}.runs WHERE job = 'pipeline'")}
    for r in runs:
        if r["started_at"] in have_runs:
            report.count("runs").add(False)
            continue
        status = "ok" if r.get("status") in ("ok", "warning") else "error" if r.get("status") == "error" else \
            "ok" if r.get("finished_at") else "error"     # a "running" row that never finished: the 3.x process died
        message = r.get("message") or None
        if r.get("status") == "running" and not r.get("finished_at"):
            message = "interrupted (3.x stopped while this run was in progress)"
        conn.execute(f"INSERT INTO {d}.runs (job, started_at, finished_at, status, moved, covers, message) "
                     "VALUES ('pipeline',%s,%s,%s,%s,%s,%s)",
                     (r["started_at"], r.get("finished_at"), status, int(r.get("moved") or 0),
                      int(r.get("covers") or 0), message))
        have_runs.add(r["started_at"])
        report.count("runs").add(True)
    for r in _rows(conn, src, "chapter_sources", "series_dir, file_name"):
        cur = conn.execute(
            f"INSERT INTO {d}.chapter_sources (series_dir, file_name, chapter_key, rank, suwayomi_id, created_at) "
            "VALUES (%s,%s,%s,%s,%s,COALESCE(%s, now())) ON CONFLICT DO NOTHING",
            (r["series_dir"], r["file_name"], r["chapter_key"], int(r.get("rank") or 0), r.get("suwayomi_id"),
             r.get("created_at")))
        report.count("chapter sources").add(cur.rowcount > 0)
    for r in _rows(conn, src, "cover_uploads", "series_id"):
        cur = conn.execute(
            f"INSERT INTO {d}.cover_uploads (series_id, suwayomi_id, image_mtime, uploaded_at) "
            "VALUES (%s,%s,%s,COALESCE(%s, now())) ON CONFLICT DO NOTHING",
            (r["series_id"], r["suwayomi_id"], r["image_mtime"], r.get("uploaded_at")))
        report.count("cover uploads").add(cur.rowcount > 0)


def import_users(conn, dst: str, src: str, cfg: dict, report: Report) -> None:
    """Hashes are werkzeug scrypt strings in 3.x and 4.x alike, so they are copied as they are. The first 3.x account
    and every account listed in config.yml become admins; later sign-ups were read-only people, so: viewer.
    A user that already exists in 4.x is never changed."""
    d = _ident(dst)
    have = {r["u"] for r in conn.execute(f"SELECT lower(username) AS u FROM {d}.users")}
    people: dict[str, dict] = {}
    for i, r in enumerate(_rows(conn, src, "users", "created_at, username")):
        people[r["username"].lower()] = {"name": r["username"], "hash": r["password_hash"],
                                         "role": "admin" if i == 0 else "viewer", "created": r.get("created_at")}
    auth = (cfg.get("web") or {}).get("auth") or {}
    for name, digest in (auth.get("users") or {}).items() if isinstance(auth.get("users"), dict) else []:
        if not digest:
            continue
        if str(name).lower() in people:
            people[str(name).lower()]["role"] = "admin"
        else:
            people[str(name).lower()] = {"name": str(name), "hash": str(digest), "role": "admin", "created": None}
    for key, p in people.items():
        if not str(p["hash"]).startswith("scrypt:"):
            report.warnings.append(f"user {p['name']}: the password hash is not scrypt, so the account was skipped "
                                   "(create it again, or set ADMIN_USERNAME/ADMIN_PASSWORD for a first admin)")
            continue
        if key in have:
            report.count("users").add(False)
            continue
        conn.execute(f"INSERT INTO {d}.users (username, password_hash, role, created_at) "
                     "VALUES (%s,%s,%s,COALESCE(%s, now())) ON CONFLICT DO NOTHING",
                     (p["name"][:80], p["hash"], p["role"], p["created"]))
        report.count("users").add(True)


def import_kv(conn, dst: str, src: str, report: Report) -> dict:
    """Walk the 3.x kv store. Returns what the other steps need (workflow overrides and libraries)."""
    d = _ident(dst)
    state = {"overrides": {}, "libraries": None}
    rows = _rows(conn, src, "kv", "namespace, key")
    from .tools.collections import RuleError, clean_rule
    from .tools.workflow import clean_step

    def put_state(namespace: str, key: str, value: Any) -> None:
        cur = conn.execute(f"INSERT INTO {d}.tool_state (namespace, key, value) VALUES (%s,%s,%s) "
                           "ON CONFLICT DO NOTHING", (namespace, key, Jsonb(value)))
        report.count("tool state").add(cur.rowcount > 0)

    for r in rows:
        ns, key, value = r["namespace"], r["key"], r["value"]
        if (ns, key) in KV_SKIPPED:
            report.skipped.append(f"{ns}/{key}: {KV_SKIPPED[(ns, key)]}")
        elif (ns, key) == ("workflow", "overrides"):
            state["overrides"] = value if isinstance(value, dict) else {}
        elif (ns, key) == ("workflow", "libraries"):
            state["libraries"] = value
        elif (ns, key) == ("workflow", "steps"):
            steps = []
            for step in value if isinstance(value, list) else []:
                try:
                    clean = clean_step(step)
                except ValueError as exc:
                    report.warnings.append(f"workflow step skipped: {exc}")
                    continue
                if clean["type"] == "command" and clean["enabled"]:
                    clean["enabled"] = False
                    report.warnings.append(f"workflow command step {clean['id']} imported switched off: review it, "
                                           "then enable it on the Workflow page")
                steps.append(clean)
            if steps:
                put_state("workflow", "steps", steps)
        elif (ns, key) == ("miss", "ignored"):
            ids = sorted({int(i) for i in value or [] if str(i).lstrip("-").isdigit()})
            put_state("miss", "ignored", ids)
        elif (ns, key) == ("col", "rules"):
            _import_rules(conn, d, value, report, clean_rule, RuleError)
        else:
            report.skipped.append(f"{ns}/{key}: not used by 4.x")
    return state


def _import_rules(conn, d: str, rules: Any, report: Report, clean_rule, rule_error) -> None:
    have = {(r["name"].casefold(), r["collection_id"]) for r in conn.execute(
        f"SELECT name, collection_id FROM {d}.collection_rules")}
    for rule in rules if isinstance(rules, list) else []:
        try:
            clean = clean_rule(rule)
        except (rule_error, ValueError, TypeError) as exc:
            report.warnings.append(f"collection rule {rule.get('name') if isinstance(rule, dict) else rule!r} skipped: {exc}")
            continue
        if (clean["name"].casefold(), clean["collection_id"]) in have:
            report.count("collection rules").add(False)
            continue
        conn.execute(f"INSERT INTO {d}.collection_rules (name, keywords, fields, match, collection_id, enabled, "
                     "remove_stale) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                     (clean["name"], Jsonb(clean["keywords"]), Jsonb(clean["fields"]), clean["match"],
                      clean["collection_id"], clean["enabled"], clean["remove_stale"]))
        have.add((clean["name"].casefold(), clean["collection_id"]))
        report.count("collection rules").add(True)


def note_skipped_tables(conn, src: str, report: Report) -> None:
    n = conn.execute(f"SELECT count(*) AS n FROM {_ident(src)}.activity").fetchone()["n"] \
        if _table_exists(conn, src, "activity") else 0
    if n:
        report.skipped.append(f"activity feed: {n} row(s) (the 3.x activity feed has no 4.x counterpart)")
    report.skipped.append("trashed Doubles files stay in the 3.x data folder (/data/trash); 4.x starts an empty trash")


def run_import(database_url: str, *, target_schema: str | None, source_schema: str = "public",
               config_path: str | os.PathLike | None = None, dry_run: bool = False, check_paths: bool = True,
               migrate: bool = True) -> Report:
    """Import a 3.x database (schema `source_schema`) into the 4.x schema. Raises MigrationError for a user error."""
    target = target_schema or "public"
    _ident(target), _ident(source_schema)
    if target == source_schema:
        raise MigrationError("4.x is using the same schema as 3.x. Set MM_DB_SCHEMA to another name (default mm4) so "
                           "the 3.x tables stay untouched, then start 4.x once and import again.")
    report = Report(dry_run=dry_run, source_schema=source_schema, target_schema=target)
    from .database import _url
    if migrate:
        run_migrations(database_url, target)
    with psycopg.connect(_url(database_url, "postgresql"), row_factory=dict_row, autocommit=False) as conn:
        if not _table_exists(conn, target, "libraries"):
            raise MigrationError(f"the 4.x tables are missing from schema {target!r}; start 4.x once so it can migrate")
        if not (_table_exists(conn, source_schema, "aliases") or _table_exists(conn, source_schema, "updates")):
            raise MigrationError(f"no 3.x tables found in schema {source_schema!r}")
        cfg = read_config(config_path, report)
        conn.execute("SET LOCAL lock_timeout = '10s'")
        kv = import_kv(conn, target, source_schema, report)
        v3_settings = {r["key"]: r["value"] for r in _rows(conn, source_schema, "settings", "key")}
        import_libraries(conn, target, cfg, kv["libraries"], check_paths, report)
        import_aliases(conn, target, source_schema, cfg, report)
        import_history(conn, target, source_schema, report)
        import_users(conn, target, source_schema, cfg, report)
        import_settings(conn, target, v3_settings, kv["overrides"], cfg, report)
        note_skipped_tables(conn, source_schema, report)
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
            report.done = True
    return report

