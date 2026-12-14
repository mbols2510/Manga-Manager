"""Updates page, simulate page, undo / re-run / run now, covers, aliases page + API, backup export / import."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from manga_manager.app.models import Alias, AliasHidden, Library, Update
from manga_manager.app.services import backup
from .test_ui import H, _reset_throttle, ui, ui_viewer  # noqa: F401  (fixtures)


async def seed(app, tmp_path, n_extra=0):
    sm = app.state.sessionmaker
    async with sm() as s, s.begin():
        reg = Library(name="Regular", category_rule="Regular", kavita_library_id=1, path=str(tmp_path / "reg"))
        hen = Library(name="Hentai", category_rule="Hentai", kavita_library_id=3, path=str(tmp_path / "hen"))
        nov = Library(name="Light novels", category_rule="intake:n", kavita_library_id=2, path=str(tmp_path / "n"),
                      type="novel")
        s.add_all([reg, hen, nov])
        await s.flush()
        now = datetime.now(timezone.utc)
        s.add_all([
            Update(library_id=reg.id, title="Alpha", media="manga", is_new=True, chapters=["1", "2", "3", "5"],
                   replaced=["2"], duplicates=["5"], suwayomi_id=7, kavita_series_id=11, created_at=now),
            Update(library_id=hen.id, title="Spicy", media="manga", is_new=False, chapters=["9"], suwayomi_id=8,
                   created_at=now - timedelta(minutes=1)),
            Update(library_id=nov.id, title="Wanderer", media="novel", is_new=True, chapters=["Vol 1", "Vol 2"],
                   kavita_series_id=70, created_at=now - timedelta(minutes=2))])
        for i in range(n_extra):
            s.add(Update(library_id=reg.id, title=f"Bulk {i:03}", media="manga", is_new=False, chapters=[str(i)],
                         created_at=now - timedelta(days=2, minutes=i)))
    return reg.id, hen.id, nov.id


# ------------------------------------------------------------------ updates
async def test_updates_page_cards_filters_search(app, ui, tmp_path):
    reg, hen, nov = await seed(app, tmp_path)
    page = (await ui.get("/updates")).text
    assert "Alpha" in page and "Ch. 1, 3" in page and "Ch. 2" in page and "Ch. 5" in page and "New series" in page and "Light novels" in page
    assert "Vol 1, Vol 2" in page and 'src="/kcover/70.png"' in page and 'src="/thumb/7.png"' in page
    assert "Replaced" in page and "Duplicate" in page
    assert "<strong>" in page and "Manga and novels" in page                     # novel libraries exist -> media chips
    assert 'class="cover blurred"' in page and "18+" in page                      # Hentai is blurred + 18+ by default
    new = (await ui.get("/updates/list", params={"kind": "new"})).text
    assert "Alpha" in new and "Wanderer" in new and "Spicy" not in new
    lib = (await ui.get("/updates/list", params={"library": str(hen)})).text
    assert "Spicy" in lib and "Alpha" not in lib
    novel = (await ui.get("/updates/list", params={"media": "novel"})).text
    assert "Wanderer" in novel and "Alpha" not in novel
    assert "Alpha" in (await ui.get("/updates/list", params={"q": "alp"})).text
    assert "No matches" in (await ui.get("/updates/list", params={"q": "zzz"})).text
    # a search by the Kavita name of an alias finds the update stored under the Suwayomi title
    async with app.state.sessionmaker() as s, s.begin():
        s.add(Alias(suwayomi_title="Spicy", kavita_name="Zesty Official"))
    assert "Spicy" in (await ui.get("/updates/list", params={"q": "zesty"})).text


async def test_kavita_links_use_the_public_address(app, ui, tmp_path, monkeypatch):
    """Regression: the Open in Kavita links used the internal address (http://kavita:5000)."""
    monkeypatch.setattr(app.state.settings, "kavita_public_url", "")     # whatever a local .env says
    await seed(app, tmp_path)
    internal = (await ui.get("/updates")).text
    assert "http://kavita.test/library/1/series/11" in internal          # nothing public set: internal fallback
    await app.state.settings_store.set_many({"kavita.public_url": "https://kavita.public.example/"})
    page = (await ui.get("/updates")).text
    assert "https://kavita.public.example/library/1/series/11" in page and "kavita.test" not in page
    # the setting wins over KAVITA_PUBLIC_URL; with the setting empty the variable is used
    monkeypatch.setattr(app.state.settings, "kavita_public_url", "https://from-env.example")
    assert "https://kavita.public.example/library/1" in (await ui.get("/updates")).text
    await app.state.settings_store.set_many({"kavita.public_url": ""})
    assert "https://from-env.example/library/1/series/11" in (await ui.get("/updates")).text
    # the field on the Settings page saves it (and rejects an address without a scheme)
    bad = await ui.post("/settings", data={"present:kavita.public_url": "1", "kavita.public_url": "kavita.x"},
                        headers=H(ui))
    assert bad.status_code == 422
    ok = await ui.post("/settings", data={"present:kavita.public_url": "1", "kavita.public_url": " https://k.example/ "},
                       headers=H(ui))
    assert ok.status_code == 200
    assert await app.state.settings_store.get("kavita.public_url") == "https://k.example"


async def test_mature_covers_get_a_random_frame(app, ui, tmp_path, monkeypatch):
    """Regression: the 3.x cover frames did not show up in v4."""
    import re
    from PIL import Image
    folder = tmp_path / "frames"
    monkeypatch.setattr(app.state.settings, "frames_dir", str(folder))
    await seed(app, tmp_path)
    # no frames folder of your own: the built-in frame is used, for mature categories only
    page = (await ui.get("/updates")).text
    assert page.count('class="framed"') == 1 and "/frame/hentai/0?v=" in page
    assert "--box:1400 / 1000" in page and 'class="ucard cat-hentai span-2"' in page
    built_in = await ui.get("/frame/hentai/0")
    assert built_in.status_code == 200 and built_in.headers["content-type"] == "image/png"
    assert (await ui.get("/frame/regular/0")).status_code == 404      # not a framed category
    assert (await ui.get("/frame/hentai/5")).status_code == 404
    # your own frames: one is picked at random per cover, every time the page is drawn
    (folder / "hentai").mkdir(parents=True)
    for name, size in (("a.png", (1600, 1200)), ("b.png", (1400, 1000))):
        Image.new("RGBA", size, (0, 0, 0, 0)).save(folder / "hentai" / name)
    seen = set()
    for _ in range(40):
        seen |= set(re.findall(r"/frame/hentai/(\d)\?v=", (await ui.get("/updates")).text))
    assert seen == {"0", "1"}
    assert (await ui.get("/frame/hentai/1")).status_code == 200
    # the dense list fragment (older updates) frames too, and a viewer may see frames as well
    assert "/frame/hentai/" in (await ui.get("/updates/list")).text


async def test_first_start_installs_the_default_frame(tmp_path):
    from manga_manager.app.ui.frames import install_defaults
    from types import SimpleNamespace
    app = SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(frames_dir=str(tmp_path / "frames"))))
    install_defaults(app, ["Adult", "Hentai"])
    assert (tmp_path / "frames" / "mature" / "default.png").is_file() and (tmp_path / "frames" / "frame-guide.png").is_file()


async def test_updates_paging_continues_the_day(app, ui, tmp_path):
    await seed(app, tmp_path, n_extra=60)
    first = (await ui.get("/updates")).text
    assert "Show older updates" in first and "/updates/list?" in first
    nxt = (await ui.get("/updates/list", params={"offset": 48, "day": ""})).text
    assert nxt.count("<article") == 15 and "Show older updates" not in nxt
    # the same day continues without a second header
    page2 = (await ui.get("/updates/list", params={"offset": 49, "day": ""})).text
    assert page2.count("<article") == 14


async def test_empty_updates_page_and_viewer_has_no_actions(app, ui, ui_viewer, tmp_path):
    assert "Nothing moved yet" in (await ui.get("/updates")).text
    reg, *_ = await seed(app, tmp_path)
    async with app.state.sessionmaker() as s, s.begin():
        s.add(Update(library_id=reg, title="Undoable", media="manga", is_new=False, chapters=["1"],
                     moves=[{"kind": "move", "label": "1", "src": "/x/a.cbz", "dst": "/y/a.cbz", "size": 1,
                             "trash_id": None}]))
    assert "/undo" in (await ui.get("/updates/list")).text and "Run now" in (await ui.get("/updates")).text
    viewer = (await ui_viewer.get("/updates")).text
    assert "Undoable" in viewer and "/undo" not in viewer and "Run now" not in viewer
    assert (await ui_viewer.post("/updates/1/undo", headers=H(ui_viewer))).status_code == 403


async def test_undo_and_rerun_from_the_page(app, ui, tmp_path, monkeypatch):
    reg, *_ = await seed(app, tmp_path)
    src, dst = tmp_path / "dl" / "Alpha" / "c1.cbz", tmp_path / "reg" / "Alpha" / "c1.cbz"
    dst.parent.mkdir(parents=True)
    src.parent.mkdir(parents=True)
    dst.write_bytes(b"12345")
    move = {"kind": "move", "label": "1", "src": str(src), "dst": str(dst), "size": 5, "trash_id": None}
    async with app.state.sessionmaker() as s, s.begin():
        s.add(Update(library_id=reg, title="Undo me", media="manga", is_new=False, chapters=["1"], moves=[move]))
        s.add(Update(library_id=reg, title="Rerun me", media="manga", is_new=False, chapters=["1"], moves=[move]))
    ids = {u.title: u.id for u in (await _updates(app))}
    r = await ui.post(f"/updates/{ids['Undo me']}/undo", headers=H(ui))
    assert r.status_code == 204 and "Put back 1" in r.headers["HX-Trigger"] and "refresh-updates" in r.headers["HX-Trigger"]
    assert src.exists() and not dst.exists()
    again = await ui.post(f"/updates/{ids['Undo me']}/undo", headers=H(ui))
    assert again.status_code == 409 and "already undone" in again.headers["HX-Trigger"]
    assert "Undone" in (await ui.get("/updates/list")).text

    started = []
    monkeypatch.setattr(app.state.pipeline, "trigger", lambda job: started.append(job))
    dst.write_bytes(b"12345")
    src.unlink()
    r = await ui.post(f"/updates/{ids['Rerun me']}/rerun", headers=H(ui))
    assert r.status_code == 204 and "Run started" in r.headers["HX-Trigger"] and started == ["pipeline"]
    assert src.exists()


async def _updates(app):
    async with app.state.sessionmaker() as s:
        return list((await s.execute(select(Update))).scalars())


async def test_run_now(app, ui, ui_viewer, monkeypatch):
    started = []
    monkeypatch.setattr(app.state.pipeline, "trigger", lambda job: started.append(job))
    r = await ui.post("/updates/run", headers=H(ui))
    assert r.status_code == 200 and started == ["pipeline"] and 'id="runbar"' in r.text and "Run started" in r.headers["HX-Trigger"]
    assert (await ui_viewer.post("/updates/run", headers=H(ui_viewer))).status_code == 403
    assert (await ui.post("/updates/run")).status_code == 403                      # no CSRF token
    assert 'id="runbar"' in (await ui.get("/updates/status")).text


async def test_simulate_page(app, ui, monkeypatch):
    assert "Simulate next run" in (await ui.get("/updates/simulate")).text

    async def fake_preview():
        return {"items": [
            {"folder": "A", "source": "s", "action": "move", "reason": "", "title": "Alpha", "library": "Regular",
             "destination": "/lib/Alpha", "new_series": True, "files": ["1.cbz"], "chapters": ["1"], "replaced": [],
             "duplicates": [], "plan": None},
            {"folder": "B", "source": "s", "action": "skip", "reason": "B: not found in the Suwayomi library",
             "title": "B", "library": None, "destination": None, "new_series": None, "files": [], "chapters": [],
             "replaced": [], "duplicates": [], "plan": None}], "scans": ["library 1"]}
    monkeypatch.setattr(app.state.pipeline.pipeline, "preview", fake_preview)
    html = (await ui.get("/updates/simulate/result")).text
    assert "1 would be filed" in html and "not found in the Suwayomi library" in html and "/lib/Alpha" in html
    assert "would be asked to scan: library 1" in html.replace("Kavita ", "") or "library 1" in html

    async def boom():
        raise RuntimeError("Suwayomi is unreachable")
    monkeypatch.setattr(app.state.pipeline.pipeline, "preview", boom)
    assert "unreachable" in (await ui.get("/updates/simulate/result")).text


async def test_covers(app, ui, anon, tmp_path, monkeypatch):
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    png = bytes.fromhex("89504e470d0a1a0a") + b"x" * 20
    (thumbs / "7.png").write_bytes(png)
    await app.state.settings_store.set_many({"paths.suwayomi_thumbnails": str(thumbs)})
    r = await ui.get("/thumb/7.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content == png
    assert (await ui.get("/thumb/999.png")).status_code == 404
    assert (await anon.get("/thumb/7.png")).status_code == 404                     # no login, no signature
    await seed(app, tmp_path)

    async def cover(series_id):
        return b"IMG", "image/jpeg"
    monkeypatch.setattr(app.state.kavita, "series_cover", cover)
    r = await ui.get("/kcover/70.png")
    assert r.status_code == 200 and r.content == b"IMG" and r.headers["content-type"] == "image/jpeg"
    assert (await ui.get("/kcover/12345.png")).status_code == 404                  # not a series the page lists


# ------------------------------------------------------------------ aliases
async def test_alias_api_crud_and_validation(client, viewer):
    r = await client.post("/api/aliases", json={"suwayomi_title": "  Foo\n Bar ", "kavita_name": "Foo Official", "rank": 1})
    assert r.status_code == 200
    (item,) = r.json()["items"]
    assert item["suwayomi_title"] == "Foo Bar" and item["rank"] == 1 and not item["pending"] and not item["watch"]
    assert (await client.post("/api/aliases", json={"suwayomi_title": "x", "kavita_name": "X"})).status_code == 400
    assert (await client.post("/api/aliases", json={"suwayomi_title": "a", "kavita_name": "b", "rank": 9})).status_code == 400
    assert (await client.post("/api/aliases", json={"suwayomi_title": "a" * 301, "kavita_name": "b"})).status_code == 400
    # editing renames via `previous`; a case-insensitive duplicate updates instead of failing
    r = await client.post("/api/aliases", json={"suwayomi_title": "Foo Bar 2", "kavita_name": "Kav", "previous": "foo bar"})
    assert [i["suwayomi_title"] for i in r.json()["items"]] == ["Foo Bar 2"]
    r = await client.post("/api/aliases", json={"suwayomi_title": "FOO BAR 2", "kavita_name": "Kav 2"})
    assert [i["kavita_name"] for i in r.json()["items"]] == ["Kav 2"]
    assert (await viewer.get("/api/aliases")).status_code == 200
    assert (await viewer.post("/api/aliases", json={"suwayomi_title": "q", "kavita_name": "w"})).status_code == 403
    assert (await client.post("/api/aliases/delete", json={"suwayomi_title": "nope"})).status_code == 404
    r = await client.post("/api/aliases/delete", json={"suwayomi_title": "foo bar 2"})
    assert r.json()["items"] == []


async def test_alias_watch_pending_hide(app, client):
    sm = app.state.sessionmaker
    async with sm() as s, s.begin():
        s.add_all([Alias(suwayomi_title="Official Wait", kavita_name="", rank=1),
                   Alias(suwayomi_title="Regular One", kavita_name="", watch=True)])
    items = {i["suwayomi_title"]: i for i in (await client.get("/api/aliases")).json()["items"]}
    assert items["Official Wait"]["pending"] and not items["Official Wait"]["watch"]
    assert items["Regular One"]["watch"] and not items["Regular One"]["pending"]
    state = (await client.post("/api/aliases/hide", json={"suwayomi_title": "Regular One"})).json()
    assert state["hidden"] == ["Regular One"] and all(i["suwayomi_title"] != "Regular One" for i in state["items"])
    state = (await client.post("/api/aliases/unhide", json={"suwayomi_title": "Regular One"})).json()
    assert state["hidden"] == []
    # "Set official version" on a watch entry replaces it (previous = the regular title)
    async with sm() as s, s.begin():
        s.add(Alias(suwayomi_title="Regular Two", kavita_name="", watch=True))
    r = await client.post("/api/aliases", json={"suwayomi_title": "Regular Two (Official)", "kavita_name": "Regular Two",
                                                "rank": 1, "previous": "Regular Two"})
    titles = [i["suwayomi_title"] for i in r.json()["items"]]
    assert "Regular Two (Official)" in titles and "Regular Two" not in titles


async def test_aliases_page_and_session_endpoints(app, ui, ui_viewer):
    page = (await ui.get("/aliases")).text
    assert "Add or change an alias" in page and "/static/aliases.js" in page and "OFFICIAL_ONLY" in page
    assert "const BLUR = [&#34;hentai*&#34;]" in page or 'const BLUR = ["hentai*"]' in page
    data = (await ui.get("/aliases/data")).json()
    assert data["can_edit"] is True and data["items"] == []
    saved = await ui.post("/aliases/save", headers=H(ui, **{"Content-Type": "application/json"}),
                          content=json.dumps({"suwayomi_title": "S", "kavita_name": "K", "rank": 0}))
    assert saved.status_code == 200 and saved.json()["items"][0]["kavita_name"] == "K"
    bad = await ui.post("/aliases/save", headers=H(ui, **{"Content-Type": "application/json"}),
                        content=json.dumps({"suwayomi_title": "s", "kavita_name": "S"}))
    assert bad.status_code == 400 and "same" in bad.json()["error"]
    assert (await ui.post("/aliases/save", content="{}", headers={"Content-Type": "application/json"})).status_code == 403
    assert (await ui_viewer.get("/aliases/data")).json()["can_edit"] is False
    assert (await ui_viewer.post("/aliases/save", headers=H(ui_viewer), content="{}")).status_code == 403
    sug = (await ui.get("/aliases/suggestions")).json()
    assert sug["suwayomi"] == ["T"] and sug["kavita"] == ["A"] and sug["manga"][0]["id"] == 7


async def test_alias_reprocess_blocked_while_running(app, ui, monkeypatch):
    monkeypatch.setattr(app.state.runner, "is_running", lambda name: True)
    r = await ui.post("/aliases/reprocess", headers=H(ui, **{"Content-Type": "application/json"}),
                      content=json.dumps({"suwayomi_title": "X", "apply": True}))
    assert r.status_code == 409
    monkeypatch.setattr(app.state.runner, "is_running", lambda name: False)
    r = await ui.post("/aliases/reprocess", headers=H(ui, **{"Content-Type": "application/json"}),
                      content=json.dumps({"suwayomi_title": "X"}))
    assert r.status_code == 200 and "no alias" in r.json()["message"].lower()


# ------------------------------------------------------------------ backup
async def test_export_excludes_secrets_and_roundtrips(app, client, tmp_path):
    folder = tmp_path / "lib"
    folder.mkdir()
    await app.state.settings_store.set_many({"notify.ntfy_url": "http://ntfy", "notify.ntfy_token": "SECRET-TOKEN",
                                             "notify.discord_webhook": "http://hook/SECRET", "run.interval_minutes": 30})
    async with app.state.sessionmaker() as s, s.begin():
        s.add_all([Library(name="N", category_rule="intake:n", path=str(folder), type="novel",
                           intake_path=str(folder), kavita_library_id=4),
                   Alias(suwayomi_title="A", kavita_name="B", rank=2), AliasHidden(title_key="h", title="H")])
    r = await client.get("/api/backup/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert "SECRET" not in r.text and "notify.ntfy_token" not in r.json()["settings"]
    data = r.json()
    assert data["settings"]["run.interval_minutes"] == 30 and data["settings"]["notify.ntfy_url"] == "http://ntfy"
    assert data["aliases"] == [{"suwayomi_title": "A", "kavita_name": "B", "rank": 2, "watch": False}]
    assert data["libraries"][0]["intake_path"] == str(folder) and data["alias_hidden"] == ["H"]

    # wipe, restore
    async with app.state.sessionmaker() as s, s.begin():
        for model in (Library, Alias, AliasHidden):
            for row in (await s.execute(select(model))).scalars():
                await s.delete(row)
    await app.state.settings_store.set_many({"run.interval_minutes": 5})
    pre = await client.post("/api/backup/import", params={"dry_run": "true"}, content=json.dumps(data))
    assert pre.status_code == 200 and pre.json()["applied"] is False and pre.json()["aliases_created"] == 1
    assert await app.state.settings_store.get("run.interval_minutes") == 5, "dry run changed nothing"
    done = await client.post("/api/backup/import", content=json.dumps(data))
    assert done.json()["applied"] is True and done.json()["libraries_created"] == 1
    assert await app.state.settings_store.get("run.interval_minutes") == 30
    assert await app.state.settings_store.get("notify.ntfy_token") == "SECRET-TOKEN"   # untouched by the import
    again = await client.post("/api/backup/import", content=json.dumps(data))
    assert again.json()["aliases_updated"] == 1 and again.json()["libraries_updated"] == 1 and again.json()["aliases_created"] == 0


async def test_import_validation_and_secrets(app, client, viewer):
    good = {"format": backup.FORMAT, "version": 1}
    bad = {**good, "settings": {"run.interval_minutes": "soon"}, "aliases": [{"suwayomi_title": "", "kavita_name": "x"}]}
    r = await client.post("/api/backup/import", content=json.dumps(bad))
    assert r.status_code == 422 and len(r.json()["errors"]) == 2
    assert (await client.post("/api/backup/import", content=json.dumps({"format": "other"}))).status_code == 422
    assert (await client.post("/api/backup/import", content="not json")).status_code == 422
    r = await client.post("/api/backup/import", content=json.dumps(
        {**good, "settings": {"notify.ntfy_token": "x", "no.such": 1, "run.enabled": False}}))
    warn = " ".join(r.json()["warnings"])
    assert "secret" in warn and "no.such" in warn and r.json()["settings"] == 1
    assert await app.state.settings_store.get("notify.ntfy_token") == ""
    assert (await viewer.get("/api/backup/export")).status_code == 403
    # a library whose folder is missing here is imported disabled
    r = await client.post("/api/backup/import", content=json.dumps({**good, "libraries": [
        {"name": "Gone", "category_rule": "Gone", "path": "/nope/missing", "type": "manga"}]}))
    assert r.json()["libraries_created"] == 1 and any("disabled" in w for w in r.json()["warnings"])
    assert (await client.get("/api/libraries")).json()[0]["enabled"] is False


async def test_settings_page_backup_ui(app, ui, ui_viewer):
    assert "Download backup" in (await ui.get("/settings")).text
    exp = await ui.get("/settings/export")
    assert exp.status_code == 200 and exp.json()["format"] == backup.FORMAT
    assert (await ui_viewer.get("/settings/export")).status_code == 403
    files = {"file": ("b.json", json.dumps(exp.json()).encode(), "application/json")}
    r = await ui.post("/settings/import", headers=H(ui), files=files, data={"preview": "on"})
    assert r.status_code == 200 and "Preview" in r.text
    r = await ui.post("/settings/import", headers=H(ui), files={"file": ("b.json", b"nope", "application/json")})
    assert r.status_code == 422 and "not valid JSON" in r.text


async def test_signed_cover_links_work_without_a_login(app, anon, tmp_path, monkeypatch):
    from manga_manager.app import cover_links
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    png = bytes.fromhex("89504e470d0a1a0a") + b"x" * 20
    (thumbs / "7.png").write_bytes(png)
    (thumbs / "8.png").write_bytes(png)
    await app.state.settings_store.set_many({"paths.suwayomi_thumbnails": str(thumbs)})
    secret = await cover_links.load_secret(app.state.sessionmaker)
    r = await anon.get(cover_links.path(secret, "thumb", 7))
    assert r.status_code == 200 and r.content == png and "public" in r.headers["cache-control"]
    assert (await anon.head(cover_links.path(secret, "thumb", 7))).status_code == 200
    # a signature is only good for its own id and kind, and a wrong one is a plain 404 (no redirect, no hint)
    sig7 = cover_links.sign(secret, "thumb", 7)
    assert (await anon.get(f"/thumb/8.png?s={sig7}")).status_code == 404
    assert (await anon.get("/thumb/7.png?s=" + "0" * 32)).status_code == 404
    assert (await anon.get("/thumb/7.png?s=")).status_code == 404
    assert (await anon.get(f"/kcover/7.png?s={sig7}")).status_code == 404
    await seed(app, tmp_path)

    async def cover(series_id):
        return b"IMG", "image/jpeg"
    monkeypatch.setattr(app.state.kavita, "series_cover", cover)
    r = await anon.get(cover_links.path(secret, "kcover", 70))
    assert r.status_code == 200 and r.content == b"IMG"
    assert (await anon.get(cover_links.path(secret, "kcover", 12345))).status_code == 404   # signed but unknown series
    assert (await anon.get("/kcover/70.png")).status_code == 404
