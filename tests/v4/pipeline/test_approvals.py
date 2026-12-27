"""New series wait for approval before anything moves (5.3.0)."""
import html
import re
import shutil

import httpx
import pytest
import pytest_asyncio

from manga_manager.app.models import Alias
from manga_manager.app.pipeline import services
from manga_manager.app.pipeline.approvals import Approvals
from manga_manager.app.services import aliases

from .conftest import ks, make_cbz, sm_

TITLE = "Alpha Story"


@pytest_asyncio.fixture(autouse=True)
async def approval_on(env):
    await env.settings.set_many({"pipeline.approve_new": True, "run.enabled": False})


def add(env, chapter="1", title=TITLE, mid=42):
    env.suwa.mangas = [sm_(mid, title, ["Regular"], "Source A")]
    return make_cbz(env.downloads / "Source A" / title / f"Ch {chapter}.cbz", title, chapter)


async def test_new_series_is_held_and_nothing_moves(env):
    src = add(env)
    out = await env.run()
    assert out["moved"] == 0 and src.exists() and not list(env.libs["Regular"].iterdir())
    assert any("waiting for your approval" in s for s in out["skipped"])
    (item,) = await Approvals(env.sm).pending()
    assert item == {"id": 42, "title": TITLE, "source": "Source A", "library": "Regular", "kavita_library_id": 1,
                    "chapters": 1, "folder": str(src.parent)}
    assert env.pipe.scanner.scan().skipped_remembered == 1, "the held folder is not looked at again until it changes"


async def test_approved_series_moves_and_a_second_batch_does_not_ask(env):
    add(env)
    await env.run()
    approvals = Approvals(env.sm)
    await approvals.approve(42)
    env.pipe.scanner.reset_skips()
    assert (await env.run())["moved"] == 1
    assert await approvals.pending() == []
    # Kavita has not scanned yet: it still knows no such series
    add(env, "2")
    assert (await env.run())["moved"] == 1
    assert (env.libs["Regular"] / TITLE / "Ch 2.cbz").exists()


async def test_folder_with_chapters_is_not_held(env):
    (env.libs["Regular"] / TITLE).mkdir()
    (env.libs["Regular"] / TITLE / "Ch 0.cbz").write_bytes(b"x")
    add(env)
    assert (await env.run())["moved"] == 1


async def test_setting_off_moves_as_before(env):
    await env.settings.set_many({"pipeline.approve_new": False})
    add(env)
    assert (await env.run())["moved"] == 1
    assert await Approvals(env.sm).pending() == []


async def test_preview_lists_hold_without_recording_it(env):
    add(env)
    out = await env.run(dry_run=True)
    assert [(i["action"], i["new_series"]) for i in out["items"]] == [("hold", True)]
    assert out["would_move"] == 0 and out["waiting"] == 1
    assert await Approvals(env.sm).pending() == []


async def test_gone_folder_leaves_pending(env):
    src = add(env)
    await env.run()
    shutil.rmtree(src.parent)
    assert await Approvals(env.sm).pending() == []
    assert await Approvals(env.sm).pending() == []


async def test_rerun_of_an_undone_new_series_is_not_held(env):
    await env.settings.set_many({"pipeline.approve_new": False})
    add(env)
    await env.run()
    await env.settings.set_many({"pipeline.approve_new": True})
    (u,) = await env.updates()
    await services.rerun_update(env.pipe, u.id)
    assert (await env.run())["moved"] == 1


async def test_alias_saved_while_a_run_is_going_is_not_held_again(env, monkeypatch):
    add(env)
    decide = env.pipe.decide

    async def saved_meanwhile(folder, rc, **kw):
        d = await decide(folder, rc, **kw)
        await aliases.save_alias(env.sm, suwayomi_title=TITLE, kavita_name="Alpha Saga")
        return d

    monkeypatch.setattr(env.pipe, "decide", saved_meanwhile)
    out = await env.run()
    assert out["waiting"] == [TITLE] and await Approvals(env.sm).pending() == []
    assert env.pipe.scanner.scan().skipped_remembered == 0
    monkeypatch.undo()
    assert (await env.run())["moved"] == 1


async def test_alias_matches_a_title_with_extra_spaces(env):
    title = "Alpha  Story "
    add(env, title=title)
    async with env.sm() as s, s.begin():          # an auto-added row keeps the raw title
        s.add(Alias(suwayomi_title=title, kavita_name="", watch=True))
    await aliases.save_alias(env.sm, suwayomi_title=title, kavita_name="Alpha Saga")
    env.kavita.series = [ks(5, "Alpha Saga", 1, True, "/x/Alpha Saga Folder")]
    assert (await env.run())["moved"] == 1
    assert (env.libs["Regular"] / "Alpha Saga Folder" / "Ch 1.cbz").exists()


# ------------------------------------------------------------------ UI
@pytest.fixture
def kavita(env):
    env.kavita.series = [ks(5, "Alpha Saga", 1, True, "/x/Alpha Saga Folder"), ks(6, "Other", 1, True, "/x/Other"),
                         ks(8, "Elsewhere", 2, True, "/x/Elsewhere")]
    return env.kavita.client()


@pytest.fixture
def suwayomi(env):
    return env.suwa.client()


async def _login(app, username, password):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    await c.post("/login", data={"username": username, "password": password})
    page = await c.get("/updates")
    csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html.unescape(page.text)).group(1)
    c.headers.update({"X-CSRF-Token": csrf, "HX-Request": "true"})
    return c


@pytest_asyncio.fixture
async def ui(app, monkeypatch):
    app.state.triggered = []
    monkeypatch.setattr(app.state.pipeline, "trigger", app.state.triggered.append)
    c = await _login(app, "admin", "adminpw")
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def ui_viewer(app):
    c = await _login(app, "viewer", "viewerpw")
    yield c
    await c.aclose()


async def test_panel_approve_and_badge(env, app, ui):
    add(env)
    await env.run()
    page = (await ui.get("/updates")).text
    assert "New series waiting for you" in page and "/thumb/42.png" in page and "1 chapter<" in page
    assert 'hx-post="/approvals/42/approve"' in page and "No, already in Kavita" in page
    assert ">1<" in (await ui.get("/approvals/badge")).text
    r = await ui.post("/approvals/42/approve")
    assert r.status_code == 200 and "New series waiting for you" not in r.text
    assert app.state.triggered == ["pipeline"]
    assert await Approvals(env.sm).approved(42)
    gone = await ui.post("/approvals/42/approve")       # a stale card: the panel is redrawn
    assert gone.headers["HX-Retarget"] == "#approvals" and gone.headers["HX-Reswap"] == "outerHTML"
    assert "not waiting" in gone.headers["HX-Trigger"] and 'id="approvals"' in gone.text
    assert "/approvals/42/" not in gone.text
    assert (await ui.get("/approvals/42/alias")).headers["HX-Retarget"] == "#approvals"


async def test_alias_choice_files_into_the_chosen_series(env, app, ui):
    add(env)
    await env.run()
    form = (await ui.get("/approvals/42/alias")).text
    assert "<datalist" in form and "<label" in form and "Elsewhere" not in form
    assert form.index('value="Alpha Saga"') < form.index('value="Other"')
    bad = await ui.post("/approvals/42/alias", data={"kavita_name": "Nope"})
    assert bad.status_code == 422 and await Approvals(env.sm).pending()
    ok = await ui.post("/approvals/42/alias", data={"kavita_name": "alpha saga"})
    assert ok.status_code == 200 and await Approvals(env.sm).pending() == []
    assert app.state.triggered == ["pipeline"]
    env.pipe.scanner.reset_skips()
    assert (await env.run())["moved"] == 1
    assert (env.libs["Regular"] / "Alpha Saga Folder" / "Ch 1.cbz").exists()


async def test_viewer_sees_no_panel_and_cannot_post(env, app, ui_viewer):
    add(env)
    await env.run()
    assert "New series waiting for you" not in (await ui_viewer.get("/updates")).text
    for url in ("/approvals/42/approve", "/approvals/42/alias"):
        assert (await ui_viewer.post(url, data={"kavita_name": "Other"})).status_code == 403
    assert await Approvals(env.sm).pending()


async def test_panel_hidden_when_setting_is_off(env, app, ui):
    add(env)
    await env.run()
    await env.settings.set_many({"pipeline.approve_new": False})
    assert "New series waiting for you" not in (await ui.get("/updates")).text


async def test_toast_when_no_run_will_follow(env, app, ui, monkeypatch):
    add(env)
    await env.run()
    monkeypatch.setattr(app.state.runner, "is_running", lambda job: True)
    r = await ui.post("/approvals/42/approve")          # run.enabled is off here
    assert "press Run now" in r.headers["HX-Trigger"] and "next run" not in r.headers["HX-Trigger"]


async def test_turning_approval_off_forgets_skipped_folders(env, app):
    add(env)
    pipe = app.state.pipeline.pipeline
    await pipe.run()
    assert pipe.scanner.scan().skipped_remembered == 1
    await app.state.settings_store.set_many({"pipeline.approve_new": False})
    assert pipe.scanner.scan().skipped_remembered == 0
