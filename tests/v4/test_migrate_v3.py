"""3.x -> 4.x import, against a synthetic 3.x database built from the 3.x schema (manga_manager/db.py)."""
import html
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from sqlalchemy import create_engine, text

from manga_manager.app.database import _url
from manga_manager.app.migrate_v3 import MigrationError, run_import
from manga_manager.app.security import hash_password, verify_password
from manga_manager.db import SCHEMA as V3_SCHEMA

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
V3_TABLES = ("updates", "cover_uploads", "runs", "aliases", "alias_hidden", "chapter_sources", "users", "settings",
             "kv", "activity")
TOOL_TABLES = "tool_state, collection_rules, collection_members, collection_runs, audit_log"

CONFIG = """
schedule: {interval_minutes: 30}
paths: {downloads: /suwayomi/downloads/mangas, settle_seconds: 300, wait_for_whole_manga: false}
suwayomi: {official_library: ADULT_OFFICIAL, no_official_categories: [ADULT]}
kavita: {scan_delay: 3}
libraries:
  - {category: Regular, kavita_library_id: 1, path: /manga/Regular}
  - {category: Adult, kavita_library_id: 2, path: /manga/Adult, label: Adult manga}
novels:
  enabled: true
  ntfy_topic: novel-topic
  libraries:
    - {label: Light novels, input: /novels/ln, kavita_library_id: 4, path: /manga/Light novels}
    - {label: Fanfiction, input: /novels/ff, kavita_library_id: 5, path: /manga/Fanfiction}
ntfy: {enabled: true, url: "https://ntfy.example", topic: from-config}
aliases:
  "Config Only": "Config Series"
web:
  blur_categories: [Hentai]
  auth:
    users:
      cfguser: "SCRYPT"
"""


@pytest.fixture
def v3(database_url, schema, tmp_path):
    """A 3.x database in a throwaway schema, filled with synthetic rows."""
    name = "v3_test_" + uuid.uuid4().hex[:8]
    with psycopg.connect(_url(database_url, "postgresql"), autocommit=True, row_factory=dict_row) as c:
        c.execute(f'CREATE SCHEMA "{name}"')
        c.execute(f'SET search_path TO "{name}"')
        c.execute(V3_SCHEMA)
        for i in range(520):
            c.execute("INSERT INTO runs (started_at, finished_at, status, moved, covers, message) "
                      "VALUES (%s,%s,%s,%s,%s,%s)", (T0 + timedelta(minutes=i), T0 + timedelta(minutes=i, seconds=5),
                                                     "error" if i == 519 else "warning" if i == 518 else "ok", i, 1, f"run {i}"))
        c.execute("INSERT INTO runs (started_at, status) VALUES (%s,'running')", (T0 + timedelta(days=1),))
        c.execute("INSERT INTO aliases (suwayomi_title, kavita_name, updated_by, rank) VALUES "
                  "('Berserk', 'Berserk (Official)', 'alice', 1), ('Watched', '', 'auto-noofficial', 0), "
                  "('Pending', '', 'auto', 1)")
        c.execute("INSERT INTO alias_hidden (title_key, title) VALUES ('hidden one', 'Hidden One')")
        for i in range(3):
            c.execute("INSERT INTO updates (created_at,title,category,is_new,chapters,source,suwayomi_id,"
                      "kavita_series_id,kavita_library_id,replaced,duplicates,destination,media) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                      (T0 + timedelta(hours=i), f"Series {i}", "Adult manga" if i else "Unknown cat", i == 0,
                       Jsonb(["1", "2"]), "MangaDex", 10 + i, 100 + i, 2 if i else None, Jsonb(["3"]), Jsonb([]),
                       "/manga/Adult/x", "novel" if i == 2 else "manga"))
        c.execute("INSERT INTO chapter_sources (series_dir, file_name, chapter_key, rank, suwayomi_id) "
                  "VALUES ('/manga/Regular/A', 'A 1.cbz', '1', 1, 5)")
        c.execute("INSERT INTO cover_uploads (series_id, suwayomi_id, image_mtime) VALUES (7, 8, 12345.5)")
        c.execute("INSERT INTO users (username, password_hash, created_at) VALUES (%s,%s,%s), (%s,%s,%s), (%s,%s,%s)",
                  ("Alice", hash_password("alicepw"), T0, "bob", hash_password("bobpw"), T0 + timedelta(days=1),
                   "oldhash", "pbkdf2:sha256:1$x$y", T0 + timedelta(days=2)))
        settings = {"ntfy.url": "https://ntfy.saved", "ntfy.topic": "saved-topic", "ntfy.token": "tk_secret",
                    "ntfy.enabled": True, "discord.webhook_url": "https://discord/hook", "discord.enabled": False,
                    "web.public_url": "https://mm.example", "kavita.url": "http://kavita:5000",
                    "kavita.api_key": "KAVITA-SECRET", "suwayomi.password": "SWY-SECRET",
                    "miss.interval_hours": "12", "col.library_ids": "1,2,99", "dc.library_ids": "1,2",
                    "weird.key": "x", "discord.emoji_new": ":)"}
        for k, v in settings.items():
            c.execute("INSERT INTO settings (key, value) VALUES (%s,%s)", (k, Jsonb(v)))
        kv = {("workflow", "steps"): [
                {"id": "s1", "type": "skip_category", "anchor": "before_move", "enabled": True,
                 "params": {"category": "Hentai"}},
                {"id": "s2", "type": "command", "anchor": "after_run", "enabled": True,
                 "params": {"command": "echo hi"}},
                {"id": "bad", "type": "nonsense", "anchor": "x", "params": {}}],
              ("workflow", "overrides"): {"settle_seconds": 45, "scan_delay": 7, "bogus": 1},
              ("miss", "ignored"): [5, 6],
              ("miss", "result"): {"series": []},
              ("dc", "series"): {"1": {}}, ("dc", "trash"): {"a": 1},
              ("col", "rules"): [{"id": "r1", "name": "Ranma", "keywords": ["ranma"], "fields": ["genres"],
                                  "match": "contains", "collection_id": 6, "enabled": True},
                                 {"name": "", "keywords": [], "fields": [], "collection_id": 1}],
              ("col", "history"): [{"x": 1}]}
        for (ns, key), value in kv.items():
            c.execute("INSERT INTO kv (namespace, key, value) VALUES (%s,%s,%s)", (ns, key, Jsonb(value)))
        c.execute("INSERT INTO activity (tool, kind, message) VALUES ('x','y','z')")
    cfg = tmp_path / "config.yml"
    cfg.write_text(CONFIG.replace("SCRYPT", hash_password("cfgpw")))
    # dst tables are shared across tests in the session schema: start each test from an empty 4.x
    engine = create_engine(_url(database_url), connect_args={"options": f"-c search_path={schema}"})
    with engine.begin() as e:
        e.execute(text(f"TRUNCATE {TOOL_TABLES} RESTART IDENTITY CASCADE"))
    engine.dispose()
    yield {"schema": name, "config": cfg, "url": database_url}
    with psycopg.connect(_url(database_url, "postgresql"), autocommit=True) as c:
        c.execute(f'DROP SCHEMA "{name}" CASCADE')


def _snapshot(url, schema):
    """Every row of every 3.x table, to prove the importer never writes to them."""
    out = {}
    with psycopg.connect(_url(url, "postgresql"), row_factory=dict_row) as c:
        for t in V3_TABLES:
            out[t] = [json.dumps(r, default=str, sort_keys=True) for r in c.execute(f'SELECT * FROM "{schema}".{t}')]
            out[t].sort()
    return out


def _q(url, schema, sql, *params):
    with psycopg.connect(_url(url, "postgresql"), row_factory=dict_row) as c:
        c.execute(f'SET search_path TO "{schema}"')
        return list(c.execute(sql, params))


def run(v3, schema, **kw):
    kw.setdefault("check_paths", False)
    return run_import(v3["url"], target_schema=schema, source_schema=v3["schema"], config_path=v3["config"],
                      migrate=False, **kw)


def test_dry_run_writes_nothing_and_reports(v3, schema):
    rep = run(v3, schema, dry_run=True)
    assert rep.dry_run and not rep.done
    assert rep.counts["aliases"].created == 4          # 3 from the database + 1 from config.yml
    assert rep.counts["updates"].created == 3
    assert _q(v3["url"], schema, "SELECT count(*) AS n FROM aliases")[0]["n"] == 0
    assert _q(v3["url"], schema, "SELECT count(*) AS n FROM users")[0]["n"] == 0
    assert "would be added" in rep.text()


def test_import_maps_everything_and_leaves_3x_untouched(v3, schema):
    before = _snapshot(v3["url"], v3["schema"])
    rep = run(v3, schema)
    assert rep.done and _snapshot(v3["url"], v3["schema"]) == before
    q = lambda sql, *p: _q(v3["url"], schema, sql, *p)

    aliases = {a["suwayomi_title"]: a for a in q("SELECT * FROM aliases")}
    assert aliases["Berserk"]["kavita_name"] == "Berserk (Official)" and aliases["Berserk"]["rank"] == 1
    assert aliases["Berserk"]["updated_by"] == "alice" and aliases["Berserk"]["watch"] is False
    assert aliases["Watched"]["watch"] is True and aliases["Watched"]["kavita_name"] == ""
    assert aliases["Pending"]["watch"] is False and aliases["Pending"]["rank"] == 1
    assert aliases["Config Only"]["kavita_name"] == "Config Series"
    assert [h["title"] for h in q("SELECT * FROM alias_hidden")] == ["Hidden One"]

    libs = {l["name"]: l for l in q("SELECT * FROM libraries")}
    assert libs["Regular"]["category_rule"] == "Regular*" and libs["Regular"]["type"] == "manga"
    assert libs["Adult manga"]["kavita_library_id"] == 2
    assert libs["Light novels"]["type"] == "novel" and libs["Light novels"]["intake_path"] == "/novels/ln"
    assert libs["Fanfiction"]["type"] == "fanfic" and libs["Fanfiction"]["notify_topic"] == "novel-topic"

    ups = {u["title"]: u for u in q("SELECT * FROM updates")}
    assert ups["Series 1"]["library_id"] == libs["Adult manga"]["id"]      # by Kavita library id
    assert ups["Series 0"]["library_id"] is None                           # unknown category
    assert ups["Series 2"]["media"] == "novel" and ups["Series 0"]["is_new"] is True
    assert ups["Series 1"]["created_at"] == T0 + timedelta(hours=1) and ups["Series 1"]["chapters"] == ["1", "2"]
    assert ups["Series 1"]["replaced"] == ["3"] and ups["Series 1"]["moves"] == [] and ups["Series 1"]["status"] == "active"
    assert any("Unknown cat" in w for w in rep.warnings)

    runs = q("SELECT * FROM runs ORDER BY started_at")
    assert len(runs) == 500 and all(r["job"] == "pipeline" for r in runs)
    assert runs[-1]["started_at"] == T0 + timedelta(days=1) and runs[-1]["status"] == "error"
    assert "interrupted" in runs[-1]["message"]
    assert [r["status"] for r in runs[-3:-1]] == ["ok", "error"]            # warning -> ok, error stays
    assert q("SELECT rank, suwayomi_id FROM chapter_sources")[0] == {"rank": 1, "suwayomi_id": 5}
    assert q("SELECT image_mtime FROM cover_uploads")[0]["image_mtime"] == 12345.5

    users = {u["username"]: u for u in q("SELECT * FROM users")}
    assert users["Alice"]["role"] == "admin" and users["bob"]["role"] == "viewer"
    assert users["cfguser"]["role"] == "admin"
    assert verify_password("alicepw", users["Alice"]["password_hash"])
    assert verify_password("cfgpw", users["cfguser"]["password_hash"])
    assert "oldhash" not in users and any("oldhash" in w for w in rep.warnings)

    st = {s["key"]: s["value"] for s in q("SELECT * FROM settings")}
    assert st["notify.ntfy_url"] == "https://ntfy.saved" and st["notify.ntfy_topic"] == "saved-topic"   # saved beats config
    assert st["notify.ntfy_token"] == "tk_secret" and st["notify.dashboard_url"] == "https://mm.example"
    assert "notify.discord_webhook" not in st and any("discord" in s for s in rep.skipped)   # disabled in 3.x
    assert st["run.interval_minutes"] == 30 and st["pipeline.wait_for_whole_manga"] is False
    assert st["pipeline.settle_seconds"] == 45          # Workflow override beats config.yml
    assert st["kavita.scan_delay"] == 7
    assert st["miss.interval_hours"] == 12 and st["dc.library_ids"] == [1, 2]
    assert st["col.library_ids"] == [libs["Regular"]["id"], libs["Adult manga"]["id"]]
    assert st["ui.blur_categories"] == ["Hentai"]
    assert any("weird.key" in s for s in rep.skipped)
    env = " ".join(rep.env_hints)
    assert "KAVITA_URL=http://kavita:5000" in env and "KAVITA_API_KEY" in env
    assert "KAVITA-SECRET" not in rep.text() and "SWY-SECRET" not in rep.text() and "tk_secret" not in rep.text()

    state = {(s["namespace"], s["key"]): s["value"] for s in q("SELECT * FROM tool_state")}
    steps = state[("workflow", "steps")]
    assert [s["id"] for s in steps] == ["s1", "s2"] and steps[1]["enabled"] is False
    assert state[("miss", "ignored")] == [5, 6]
    assert not any(ns == "dc" for ns, _ in state)
    rules = q("SELECT * FROM collection_rules")
    assert len(rules) == 1 and rules[0]["name"] == "Ranma" and rules[0]["collection_id"] == 6
    skipped = " ".join(rep.skipped)
    assert "dc/series" in skipped and "miss/result" in skipped and "col/history" in skipped and "activity" in skipped


def test_second_run_adds_nothing_and_keeps_4x_edits(v3, schema):
    run(v3, schema)
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True) as c:
        c.execute(f'UPDATE "{schema}".aliases SET kavita_name=\'Edited in 4\' WHERE suwayomi_title=\'Berserk\'')
        c.execute(f'UPDATE "{schema}".settings SET value=\'"edited-topic"\' WHERE key=\'notify.ntfy_topic\'')
        c.execute(f'UPDATE "{schema}".users SET role=\'viewer\' WHERE username=\'Alice\'')
    rep = run(v3, schema)
    assert all(c.created == 0 for c in rep.counts.values()), rep.text()
    assert _q(v3["url"], schema, "SELECT kavita_name FROM aliases WHERE suwayomi_title='Berserk'")[0]["kavita_name"] == "Edited in 4"
    assert _q(v3["url"], schema, "SELECT value FROM settings WHERE key='notify.ntfy_topic'")[0]["value"] == "edited-topic"
    assert _q(v3["url"], schema, "SELECT role FROM users WHERE username='Alice'")[0]["role"] == "viewer"
    assert _q(v3["url"], schema, "SELECT count(*) AS n FROM updates")[0]["n"] == 3
    assert _q(v3["url"], schema, "SELECT count(*) AS n FROM runs")[0]["n"] == 500


def _public(v3, schema):
    rows = _q(v3["url"], schema, "SELECT value FROM settings WHERE key='kavita.public_url'")
    return rows[0]["value"] if rows else None


def test_kavita_public_url_is_imported_and_a_rerun_fills_it_without_overwriting(v3, schema, monkeypatch):
    monkeypatch.delenv("KAVITA_PUBLIC_URL", raising=False)
    run(v3, schema)
    assert _public(v3, schema) is None                       # 3.x config states none: nothing invented
    # later: the address is added to the 3.x config (or KAVITA_PUBLIC_URL) and import-v3 is run again
    v3["config"].write_text(v3["config"].read_text().replace("kavita: {scan_delay: 3}",
                            "kavita: {scan_delay: 3, public_url: 'https://kavita.example/'}"))
    run(v3, schema)
    assert _public(v3, schema) == "https://kavita.example"
    # an edit made in 4.x survives another run
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True) as c:
        c.execute(f'UPDATE "{schema}".settings SET value=\'"https://mine.example"\' WHERE key=\'kavita.public_url\'')
    run(v3, schema)
    assert _public(v3, schema) == "https://mine.example"


def test_kavita_public_url_from_the_environment_fills_an_empty_value(v3, schema, monkeypatch):
    run(v3, schema)
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True) as c:      # the form saved an empty field
        c.execute(f"INSERT INTO \"{schema}\".settings (key, value) VALUES ('kavita.public_url', '\"\"')")
    monkeypatch.setenv("KAVITA_PUBLIC_URL", "https://env.example")
    run(v3, schema)
    assert _public(v3, schema) == "https://env.example"


def test_existing_4x_user_is_never_replaced(v3, schema):
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True) as c:
        c.execute(f'INSERT INTO "{schema}".users (username, password_hash, role) VALUES (%s,%s,\'viewer\')',
                  ("alice", hash_password("new")))
    rep = run(v3, schema)
    row = _q(v3["url"], schema, "SELECT * FROM users WHERE lower(username)='alice'")
    assert len(row) == 1 and verify_password("new", row[0]["password_hash"]) and row[0]["role"] == "viewer"
    assert rep.counts["users"].skipped == 1


def test_path_check_switches_off_missing_folders(v3, schema):
    rep = run(v3, schema, check_paths=True)      # /manga/... does not exist in the test container
    assert _q(v3["url"], schema, "SELECT count(*) AS n FROM libraries WHERE enabled")[0]["n"] == 0
    assert any("switched off" in w for w in rep.warnings)


def test_same_schema_and_missing_tables_are_refused(v3, schema, database_url):
    with pytest.raises(MigrationError, match="same schema"):
        run_import(database_url, target_schema="public", source_schema="public", migrate=False)
    with pytest.raises(MigrationError, match="no 3.x tables"):
        run_import(database_url, target_schema=schema, source_schema=schema.replace("mm4_test", "nothere"),
                   migrate=False)
    with pytest.raises(MigrationError, match="usable schema name"):
        run_import(database_url, target_schema=schema, source_schema='x"; DROP TABLE users; --', migrate=False)


def test_missing_config_is_a_warning_not_an_error(v3, schema, tmp_path):
    rep = run_import(v3["url"], target_schema=schema, source_schema=v3["schema"], migrate=False,
                     config_path=tmp_path / "nope.yml", check_paths=False)
    assert rep.done and any("no config.yml" in w for w in rep.warnings)
    assert rep.counts.get("libraries") is None and rep.counts["aliases"].created == 3


# ------------------------------------------------------------------ the Settings page button
async def _ui_login(app):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    assert (await c.post("/login", data={"username": "admin", "password": "adminpw"})).status_code == 303
    page = await c.get("/settings")
    c.csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html.unescape(page.text)).group(1)
    return c, page


async def test_settings_page_import_button(app, v3, monkeypatch):
    monkeypatch.setenv("MANGA_MANAGER_CONFIG", str(v3["config"]))
    c, page = await _ui_login(app)
    assert "Migrate from 3.x" in page.text and "/settings/import-v3" in page.text
    h = {"X-CSRF-Token": c.csrf, "HX-Request": "true"}
    form = {"source_schema": v3["schema"], "preview": "on"}
    r = await c.post("/settings/import-v3", data=form, headers=h)
    assert r.status_code == 200 and "Preview" in r.text and "aliases" in r.text
    r = await c.post("/settings/import-v3", data={"source_schema": v3["schema"]}, headers=h)
    assert r.status_code == 200 and "Imported" in r.text
    again = await c.post("/settings/import-v3", data={"source_schema": v3["schema"]}, headers=h)
    assert "0 added" in again.text
    bad = await c.post("/settings/import-v3", data={"source_schema": "nothere"}, headers=h)
    assert bad.status_code == 422 and "no 3.x tables" in bad.text
    noheader = await c.post("/settings/import-v3", data=form)
    assert noheader.status_code == 403
    await c.aclose()


async def test_import_button_is_admin_only(app, v3):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    await c.post("/login", data={"username": "viewer", "password": "viewerpw"})
    page = await c.get("/settings")
    token = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html.unescape(page.text)).group(1)
    assert "/settings/import-v3" not in page.text
    r = await c.post("/settings/import-v3", data={"source_schema": v3["schema"]}, headers={"X-CSRF-Token": token})
    assert r.status_code == 403
    await c.aclose()


def _setting(v3, schema, key):
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True, row_factory=dict_row) as c:
        row = c.execute(f"SELECT value FROM \"{schema}\".settings WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else None


def test_secrets_and_categories_come_from_config_and_environment_fill_only_if_empty(v3, schema, monkeypatch):
    for var in ("NTFY_TOKEN", "DISCORD_WEBHOOK_URL", "NOVELS_DISCORD_WEBHOOK_URL", "DISCORD_EMOJI_NEW"):
        monkeypatch.delenv(var, raising=False)
    v3["config"].write_text(v3["config"].read_text() + """
discord: {enabled: true, webhook_url: "${DISCORD_WEBHOOK_URL}", emoji_new: "<:mm_new:1>"}
frame: {categories: [Adult, Hentai]}
""")
    v3["config"].write_text(v3["config"].read_text().replace("ntfy: {enabled: true, url: \"https://ntfy.example\", topic: from-config}",
        "ntfy: {enabled: true, url: \"https://ntfy.example\", topic: from-config, token: \"${NTFY_TOKEN}\"}")
        .replace("web:\n  blur_categories: [Hentai]", "web:\n  mature_categories: 'Adult, Hentai'\n  blur_categories: [Hentai]"))
    monkeypatch.setenv("NTFY_TOKEN", "tk_from_env_file")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setenv("NOVELS_DISCORD_WEBHOOK_URL", "https://discord.test/novels")
    run(v3, schema)
    assert _setting(v3, schema, "notify.ntfy_token") == "tk_secret"       # the 3.x saved token wins over the environment
    assert _setting(v3, schema, "notify.discord_webhook") == "https://discord.test/hook"
    assert _setting(v3, schema, "notify.novels_discord_webhook") == "https://discord.test/novels"   # env only
    assert _setting(v3, schema, "notify.discord_emoji_new") == "<:mm_new:1>"
    assert _setting(v3, schema, "ui.mature_categories") == ["Adult", "Hentai"]        # web + frame lists merged
    assert _setting(v3, schema, "pipeline.official_library") == "ADULT_OFFICIAL"
    assert _setting(v3, schema, "pipeline.no_official_categories") == ["ADULT"]
    # the form saved empty values in 4.x: a re-run fills them in; a real value is never replaced
    with psycopg.connect(_url(v3["url"], "postgresql"), autocommit=True) as c:
        c.execute(f"UPDATE \"{schema}\".settings SET value='\"\"' WHERE key='notify.ntfy_token'")
        c.execute(f"UPDATE \"{schema}\".settings SET value='[]' WHERE key='pipeline.no_official_categories'")
        c.execute(f"UPDATE \"{schema}\".settings SET value='\"https://mine.test/hook\"' WHERE key='notify.discord_webhook'")
    run(v3, schema)
    assert _setting(v3, schema, "notify.ntfy_token") == "tk_secret"
    assert _setting(v3, schema, "pipeline.no_official_categories") == ["ADULT"]
    assert _setting(v3, schema, "notify.discord_webhook") == "https://mine.test/hook"
