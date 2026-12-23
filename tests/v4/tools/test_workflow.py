"""Workflow tab: ported from tests/test_workflow.py (validation, steps at the engine hooks) plus the audit log,
the settings overrides and 'auto-resolve doubles at move time'."""
import sys

import httpx
import pytest
from sqlalchemy import select

from manga_manager.app.models import Outbox, TrashItem
from manga_manager.app.pipeline.engine import Hooks
from manga_manager.app.pipeline.matching import SuwaManga
from manga_manager.app.settings_store import DEFAULTS
from manga_manager.app.tools import workflow
from manga_manager.app.tools.doubles import Doubles
from manga_manager.app.tools.models import AuditLog

from ..pipeline.conftest import env as pipe_env  # noqa: F401  (fixture)
from ..pipeline.conftest import ks, make_cbz, sm_
from ..pipeline.conftest import sm as sm  # noqa: F401


# ---------------------------------------------------------------- validation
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
    assert workflow.clean_overrides({"run.interval_minutes": "30", "kavita.scan_bulk_enabled": "true",
                                     "paths.suwayomi_downloads": "/x"}) == {
        "run.interval_minutes": 30, "kavita.scan_bulk_enabled": True}
    for bad in ({"run.interval_minutes": 0}, {"pipeline.settle_seconds": "abc"}):
        with pytest.raises(ValueError):
            workflow.clean_overrides(bad)


def test_render_only_fills_plain_placeholders():
    assert workflow.render("{title} {nope} {title.__class__}", {"title": "A"}) == "A {nope} {title.__class__}"


def test_every_override_is_a_real_setting():
    assert set(workflow.OVERRIDES) <= set(DEFAULTS)


# ---------------------------------------------------------------- service
@pytest.fixture
def wf(pipe_env):
    env = pipe_env
    sent = []
    handler = lambda request: (sent.append(request), httpx.Response(200))[1]
    dc = Doubles(sessionmaker=env.sm, kavita=env.pipe.d.kavita, settings=env.settings, store=env.pipe.store,
                 outbox=env.outbox, data_dir=env.data, sleep=env.pipe.d.sleep)
    w = workflow.Workflow(sessionmaker=env.sm, settings=env.settings, outbox=env.outbox, doubles=dc,
                          transport=httpx.MockTransport(handler))
    env.pipe.hooks.skip_category = w.skip_category
    env.pipe.hooks.after_move = w.after_move
    env.pipe.hooks.after_run = w.after_run
    w.sent, w.env = sent, env
    return w


async def audit_rows(sm):
    async with sm() as s:
        return list((await s.execute(select(AuditLog).order_by(AuditLog.id))).scalars())


def one_manga(env, name="Solo Leveling", category="Regular"):
    make_cbz(env.downloads / "MangaDex (EN)" / name / "Ch 1.cbz", name, "1")
    env.suwa.mangas = [sm_(42, name, [category], "MangaDex")]
    env.kavita.appear_on_scan = [ks(7, name, 1, False, f"/x/{name}")]


async def test_skip_category_step_leaves_the_files_alone(wf):
    env = wf.env
    one_manga(env)
    await wf.add_step({"type": "skip_category", "anchor": "before_move", "params": {"category": "regular"}},
                      actor="admin")
    out = await env.run()
    assert out["moved"] == 0 and any("skipped by a workflow step" in s for s in out["skipped"])
    assert (env.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 1.cbz").exists()


async def test_command_step_gets_the_manga_in_its_environment_and_is_audited(wf, tmp_path):
    env = wf.env
    one_manga(env)
    out_file = tmp_path / "out.txt"
    cmd = f"{sys.executable} -c \"import os;open('{out_file}','a').write(os.environ['MM_TITLE']+'|'+os.environ['MM_ANCHOR']+';')\""
    await wf.add_step({"type": "command", "anchor": "after_move", "params": {"command": cmd}}, actor="admin")
    disabled = await wf.add_step({"type": "command", "anchor": "after_run", "params": {"command": cmd}}, actor="admin")
    await wf.toggle_step(disabled["id"], actor="admin")
    await env.run()
    assert out_file.read_text() == "Solo Leveling|after_move;"      # the disabled after_run step did not run
    runs = [a for a in await audit_rows(env.sm) if a.action == "workflow.step_run"]
    assert len(runs) == 1 and runs[0].actor == "system" and runs[0].detail["ok"] is True
    assert runs[0].detail["anchor"] == "after_move" and runs[0].target.startswith("command:")
    assert runs[0].detail["params"]["command"] == cmd


async def test_a_failing_command_is_audited_and_never_stops_the_move(wf):
    env = wf.env
    one_manga(env)
    await wf.add_step({"type": "command", "anchor": "after_move",
                       "params": {"command": f"{sys.executable} -c 'import sys;print(\"nope\");sys.exit(3)'"}},
                      actor="admin")
    out = await env.run()
    assert out["moved"] == 1 and (env.libs["Regular"] / "Solo Leveling").exists()
    (run,) = [a for a in await audit_rows(env.sm) if a.action == "workflow.step_run"]
    assert run.detail["ok"] is False and "exit code 3" in run.detail["error"] and "nope" in run.detail["error"]


async def test_command_timeout_is_killed(wf, monkeypatch):
    monkeypatch.setattr(workflow, "COMMAND_TIMEOUT", 0.2)
    problems = await _run(wf, {"type": "command", "anchor": "after_run",
                               "params": {"command": f"{sys.executable} -c 'import time;time.sleep(5)'"}})
    assert "timed out" in problems[0]


async def _run(wf, step, values=None):
    await wf.add_step(step, actor="admin")
    return await wf.run_steps(step["anchor"], values or {"title": "T"})


async def test_webhook_posts_the_details_and_a_failure_is_reported(wf):
    one_manga(wf.env)
    await wf.add_step({"type": "webhook", "anchor": "after_move", "params": {"url": "https://x.test/hook"}},
                      actor="admin")
    await wf.env.run()
    (req,) = wf.sent
    import json
    body = json.loads(req.content)
    assert body["anchor"] == "after_move" and body["title"] == "Solo Leveling" and body["category"] == "Regular"
    assert body["count"] == 1 and body["new"] is True and body["chapters"] == "1" and "destination" in body

    wf.transport = httpx.MockTransport(lambda r: httpx.Response(500))
    problems = await wf.run_steps("after_move", {"title": "T"})
    assert "Webhook" in problems[0] and "500" in problems[0]
    last = (await audit_rows(wf.env.sm))[-1]
    assert last.detail["ok"] is False


async def test_notify_step_queues_a_rendered_message(wf):
    await wf.env.settings.set_many({"notify.ntfy_url": "http://ntfy.test"})
    await _run(wf, {"type": "notify", "anchor": "after_run",
                    "params": {"topic": "extra", "title": "Done {moved}", "message": "{titles} arrived"}},
               {"moved": 2, "titles": "A, B"})
    async with wf.env.sm() as s:
        row = (await s.execute(select(Outbox))).scalars().one()
    assert row.target == "extra" and row.payload["raw"] == {"title": "Done 2", "message": "A, B arrived"}
    await wf.env.settings.set_many({"notify.ntfy_url": ""})
    assert "no ntfy server" in (await wf.run_steps("after_run", {}))[0]


async def test_after_run_only_fires_when_something_happened(wf, tmp_path):
    marker = tmp_path / "ran"
    await wf.add_step({"type": "command", "anchor": "after_run",
                       "params": {"command": f"{sys.executable} -c \"open('{marker}','w')\""}}, actor="admin")
    await wf.after_run({"moved": 0, "errors": []})
    assert not marker.exists()
    await wf.after_run({"moved": 1, "errors": [], "new": 1, "titles": ["A"]})
    assert marker.exists()


async def test_step_crud_is_audited_and_edits_keep_the_id(wf):
    step = await wf.add_step({"type": "webhook", "anchor": "after_run", "params": {"url": "https://x.test/a"}},
                             actor="root")
    edited = await wf.edit_step(step["id"], {"type": "webhook", "anchor": "after_move",
                                             "params": {"url": "https://x.test/b"}}, actor="root")
    assert edited["id"] == step["id"] and edited["anchor"] == "after_move"
    await wf.delete_step(step["id"], actor="root")
    assert await wf.load_steps() == []
    assert [a.action for a in await audit_rows(wf.env.sm)] == [
        "workflow.step_added", "workflow.step_edited", "workflow.step_deleted"]
    with pytest.raises(workflow.StepError):
        await wf.toggle_step("gone", actor="root")


async def test_overrides_save_and_reset_the_real_settings(wf):
    s = wf.env.settings
    saved = await wf.save_overrides({"pipeline.settle_seconds": 45, "dc.auto_resolve": True}, actor="root")
    assert saved["pipeline.settle_seconds"] == 45 and await s.get("dc.auto_resolve") is True
    assert await wf.overridden()
    await wf.reset_overrides(actor="root")
    assert await s.get("pipeline.settle_seconds") == 120 and not await wf.overridden()
    with pytest.raises(ValueError):
        await wf.save_overrides({"run.interval_minutes": 0}, actor="root")


async def test_graph_follows_the_real_pipeline_order(wf):
    steps = [(await wf.add_step({"type": "webhook", "anchor": "after_move", "params": {"url": "https://x.test"}},
                                actor="a"))]
    g = workflow.build_graph(await wf.override_values(), await wf.load_steps(), await wf.libraries(), None, None, 0)
    ids = [n["id"] for n in g["land"]]
    assert ids == ["move", "record", f"step:{steps[0]['id']}", "doubles", "scan"]
    assert [n["id"] for n in g["collect"]][:3] == ["schedule", "scandir", "read"] and len(g["libraries"]) == 3


# ---------------------------------------------------------------- auto-resolve doubles at move time
def doubles_setup(env, official_bytes=None):
    folder = env.libs["Regular"] / "Solo Leveling"
    existing = make_cbz(folder / "Official Chapter 5.cbz", "Solo Leveling", "5")
    if official_bytes is not None:
        existing.write_bytes(official_bytes)
    make_cbz(env.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 5.cbz", "Solo Leveling", "5")
    env.suwa.mangas = [sm_(42, "Solo Leveling", ["Regular"], "MangaDex")]
    env.kavita.series = [ks(7, "Solo Leveling", 1, True, str(folder))]
    return folder


async def no_ranking(env):
    """Auto-resolve is the net for what the pipeline's own ranking leaves side by side."""
    await env.settings.set_many({"src.enabled": False})


async def test_ranking_settles_the_double_before_it_lands(wf):
    folder = doubles_setup(wf.env)
    await wf.env.run()
    assert sorted(p.name for p in folder.iterdir()) == ["Official Chapter 5.cbz"]


async def test_auto_resolve_keeps_the_official_file_when_the_setting_is_on(wf):
    env = wf.env
    folder = doubles_setup(env)
    await no_ranking(env)
    await env.settings.set_many({"dc.auto_resolve": True})
    out = await env.run()
    assert out["moved"] == 1
    assert sorted(p.name for p in folder.iterdir()) == ["Official Chapter 5.cbz"]
    async with env.sm() as s:
        (item,) = (await s.execute(select(TrashItem))).scalars().all()
    assert item.reason == "auto-resolved double chapter" and item.original_path.endswith("Ch 5.cbz")
    assert (await audit_rows(env.sm))[-1].action == "doubles.auto_resolve"
    # the file is restorable like any other trashed file
    await wf.doubles.restore_trash(item.id, actor="admin")
    assert (folder / "Ch 5.cbz").exists()


async def test_auto_resolve_is_off_by_default(wf):
    folder = doubles_setup(wf.env)
    await no_ranking(wf.env)
    await wf.env.run()
    assert sorted(p.name for p in folder.iterdir()) == ["Ch 5.cbz", "Official Chapter 5.cbz"]


async def test_auto_resolve_refuses_when_the_kept_file_is_empty(wf):
    env = wf.env
    folder = doubles_setup(env, official_bytes=b"")
    await no_ranking(env)
    await env.settings.set_many({"dc.auto_resolve": True})
    await env.run()
    assert len(list(folder.iterdir())) == 2                      # nothing trashed
    assert any(a.action == "doubles.auto_resolve_refused" and "empty" in a.detail["reason"]
               for a in await audit_rows(env.sm))
