import sys
from pathlib import Path

import pytest

from manga_manager import workflow
from manga_manager.config import Config, LibraryConfig
from manga_manager.history import History
from manga_manager.kavita import KavitaSeries
from manga_manager.suwayomi import SuwayomiManga
from manga_manager.web import create_app

from conftest import shared_db
from test_pipeline import FakeKavita, FakeSuwayomi, build, env, jpeg_bytes, make_cbz  # noqa: F401 (env is a fixture)


# ---------------------------------------------------------------- validation
def lib(**kw):
    return {"category": "Regular", "kavita_library_id": 1, "path": "/manga/Regular", **kw}


def test_libraries_need_unique_category_and_library_and_an_absolute_path():
    assert workflow.parse_libraries([lib()])[0].label == "Regular"
    for bad in ([], [lib(category=" ")], [lib(path="manga")], [lib(path="/manga/../etc")], [lib(kavita_library_id=0)],
                [lib(), lib(kavita_library_id=2, category="regular")], [lib(), lib(category="Adult")], "x"):
        with pytest.raises(ValueError):
            workflow.parse_libraries(bad)


def test_steps_are_checked_against_their_anchor_and_fields():
    ok = workflow.clean_steps([{"type": "webhook", "anchor": "after_run", "params": {"url": "https://x.test/h"}}])
    assert ok[0]["enabled"] is True and ok[0]["id"]
    for bad in ({"type": "webhook", "anchor": "before_move", "params": {"url": "https://x.test"}},   # wrong anchor
                {"type": "webhook", "anchor": "after_run", "params": {"url": "ftp://x"}},
                {"type": "command", "anchor": "after_run", "params": {"command": "echo 'open"}},
                {"type": "notify", "anchor": "after_run", "params": {"topic": "t"}},                # no message
                {"type": "nope", "anchor": "after_run", "params": {}}):
        with pytest.raises(ValueError):
            workflow.clean_steps([bad])


def test_overrides_are_range_checked_and_unknown_keys_dropped():
    assert workflow.clean_overrides({"interval_minutes": "30", "scan_bulk_enabled": "true", "downloads": "/x"}) == {
        "interval_minutes": 30, "scan_bulk_enabled": True}
    for bad in ({"interval_minutes": 0}, {"settle_seconds": "abc"}):
        with pytest.raises(ValueError):
            workflow.clean_overrides(bad)


def test_render_only_fills_plain_placeholders():
    assert workflow.render("{title} {nope} {title.__class__}", {"title": "A"}) == "A {nope} {title.__class__}"


# ------------------------------------------------------------------ pipeline
def one_manga(env, name="Solo Leveling", category="Regular"):
    cfg, libs, _ = env
    make_cbz(cfg.downloads / "MangaDex (EN)" / name / "Ch 1.cbz", name, "1")
    suwa = FakeSuwayomi([SuwayomiManga(42, name, [category], "MangaDex")])
    kavita = FakeKavita([])
    kavita.appear_on_scan = [KavitaSeries(7, name, 1, False, f"/x/{name}")]
    return build(cfg, suwa, kavita)


def test_saved_library_folder_wins_over_config_and_reset_restores_it(env):
    cfg, libs, tmp = env
    pipe, history, _ = one_manga(env)
    other = tmp / "elsewhere"
    other.mkdir()
    shared_db().kv_set(workflow.NS, "libraries", [lib(path=str(other))])
    result = pipe.run()
    assert [p.title for p in result.processed] == ["Solo Leveling"]
    assert (other / "Solo Leveling" / "Ch 1.cbz").exists() and not (libs["Regular"] / "Solo Leveling").exists()
    workflow.reset(shared_db())
    workflow.apply(shared_db(), cfg)
    assert cfg.libraries[0].path == libs["Regular"]


def test_skip_category_step_leaves_the_files_alone(env):
    cfg, libs, _ = env
    pipe, history, _ = one_manga(env)
    shared_db().kv_set(workflow.NS, "steps", workflow.clean_steps(
        [{"type": "skip_category", "anchor": "before_move", "params": {"category": "regular"}}]))
    result = pipe.run()
    assert not result.processed and any("skipped by a workflow step" in s for s in result.skipped)
    assert (cfg.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 1.cbz").exists()


def test_command_step_gets_the_manga_in_its_environment(env, tmp_path):
    pipe, history, _ = one_manga(env)
    out = tmp_path / "out.txt"
    cmd = f"{sys.executable} -c \"import os;open('{out}','a').write(os.environ['MM_TITLE']+'|'+os.environ['MM_ANCHOR']+';')\""
    shared_db().kv_set(workflow.NS, "steps", workflow.clean_steps([
        {"type": "command", "anchor": "after_move", "params": {"command": cmd}},
        {"type": "command", "anchor": "after_run", "enabled": False, "params": {"command": cmd}}]))
    pipe.run()
    assert out.read_text() == "Solo Leveling|after_move;"      # the disabled after_run step did not run


def test_a_failing_step_is_reported_but_never_stops_the_move(env, monkeypatch):
    cfg, libs, _ = env
    pipe, history, _ = one_manga(env)
    shared_db().kv_set(workflow.NS, "steps", workflow.clean_steps(
        [{"type": "webhook", "anchor": "after_move", "params": {"url": "http://127.0.0.1:9/x"}}]))
    monkeypatch.setattr(workflow.requests, "post", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    result = pipe.run()
    assert [p.title for p in result.processed] == ["Solo Leveling"] and (libs["Regular"] / "Solo Leveling").exists()
    assert any("Webhook" in e and "refused" in e for e in result.errors)


# ----------------------------------------------------------------------- API
@pytest.fixture
def client(ctx):
    ctx.cfg.libraries = [LibraryConfig("Regular", 1, ctx.cfg.data_dir / "R", "Regular")]
    ctx.cfg.workflow_base = {}
    return create_app(ctx.cfg, History(ctx.db), None, None, ctx=ctx).test_client()


def test_api_returns_the_graph_and_saves_edits(client, ctx):
    g = client.get("/api/workflow").get_json()
    ids = [n["id"] for n in g["nodes"]]
    assert ids[:7] == ["schedule", "read", "aliases", "queue", "wait", "match", "route"] and "lib:0" in ids and "move" in ids
    r = client.put("/api/workflow/settings", json={"values": {"settle_seconds": 45}}).get_json()
    assert next(n for n in r["nodes"] if n["id"] == "queue")["fields"][0]["value"] == 45 and r["overridden"]
    assert ctx.cfg.settle_seconds == 45
    r = client.put("/api/workflow/libraries", json={"libraries": [lib(path="/manga/New"), lib(category="Adult", kavita_library_id=2, path="/manga/A")]}).get_json()
    assert [n["sub"] for n in r["nodes"] if n["id"].startswith("lib:")] == ["/manga/New", "/manga/A"]
    r = client.put("/api/workflow/steps", json={"steps": [{"type": "webhook", "anchor": "after_run", "params": {"url": "https://x.test"}}]}).get_json()
    assert r["nodes"][-1]["kind"] == "step"
    r = client.post("/api/workflow/reset").get_json()
    assert r["overridden"] is False and ctx.cfg.settle_seconds == 120 and ctx.cfg.libraries[0].path == ctx.cfg.data_dir / "R"


def test_api_rejects_bad_input_and_non_admins(client, ctx):
    assert client.put("/api/workflow/libraries", json={"libraries": [lib(path="relative")]}).status_code == 400
    assert client.put("/api/workflow/steps", json={"steps": [{"type": "command", "anchor": "before_move", "params": {"command": "x"}}]}).status_code == 400
    assert client.put("/api/workflow/settings", json={"values": {"interval_minutes": 0}}).status_code == 400
    # Auth is decided when the app is built: a second app with sign-up accounts, "root" first and so the admin.
    ctx.cfg.auth_enabled = True
    ctx.cfg.auth_secret_key = "k" * 32
    with ctx.db.connect() as c:
        c.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('root','x',now() - interval '1 day'), ('reader','x',now())")
    app = create_app(ctx.cfg, History(ctx.db), None, None, ctx=ctx).test_client()
    with app.session_transaction() as s:
        s["user"] = "reader"
    assert app.put("/api/workflow/steps", json={"steps": []}).status_code == 403
    assert app.get("/api/workflow").get_json()["can_edit"] is False
    with app.session_transaction() as s:
        s["user"] = "root"
    assert app.put("/api/workflow/steps", json={"steps": []}).status_code == 200
    assert app.get("/api/workflow").get_json()["can_edit"] is True


def test_page_and_nav(client):
    html = client.get("/workflow").get_data(as_text=True)
    assert "wf-view" in html and 'href="/workflow"' in html


def test_workflow_graph_shows_the_novel_libraries(client, ctx):
    from manga_manager.config import NovelLibrary
    ctx.cfg.novels_enabled = True
    ctx.cfg.novel_libraries = [NovelLibrary("Fanfiction", Path("/novels/Regular"), 5, Path("/books/Fanfiction")),
                               NovelLibrary("+18 Fanfiction", Path("/novels/Adult"), 6, Path("/books/H Fanfiction"))]
    g = client.get("/api/workflow").get_json()
    nl = [n for n in g["nodes"] if n["id"].startswith("nlib:")]
    assert [n["label"] for n in nl] == ["Fanfiction", "+18 Fanfiction"]
    assert nl[1]["sub"] == "/novels/Adult → /books/H Fanfiction" and nl[1]["novel_library"]["kavita_library_id"] == 6
    assert {"from": "novels", "to": "nlib:1"} in g["edges"]
    assert next(n for n in g["nodes"] if n["id"] == "novels")["sub"].startswith("2 libraries")
    # novel libraries are never part of the editable manga libraries
    assert all("library" not in n for n in nl)
