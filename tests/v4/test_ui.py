import html
import re

import httpx
import pytest
import pytest_asyncio

from manga_manager.app.services import libraries as svc
from manga_manager.app.ui.session import _FAILS


@pytest.fixture(autouse=True)
def _reset_throttle():
    _FAILS.clear()
    yield


async def _login(app, username, password):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    r = await c.post("/login", data={"username": username, "password": password})
    assert r.status_code == 303, r.text
    page = await c.get("/libraries")
    c.csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html.unescape(page.text)).group(1)
    return c


@pytest_asyncio.fixture
async def ui(app):
    c = await _login(app, "admin", "adminpw")
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def ui_viewer(app):
    c = await _login(app, "viewer", "viewerpw")
    yield c
    await c.aclose()


def H(c, **extra):
    return {"X-CSRF-Token": c.csrf, "HX-Request": "true", **extra}


# ------------------------------------------------------------------ auth
async def test_redirects_to_login_and_back(anon):
    r = await anon.get("/libraries")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Flibraries"
    r = await anon.get("/libraries/unmapped", headers={"HX-Request": "true"})
    assert r.status_code == 401 and "/login" in r.headers["HX-Redirect"]
    assert (await anon.get("/")).headers["location"] == "/login"
    assert "Log in" in (await anon.get("/login")).text


async def test_login_flow(app, anon):
    bad = await anon.post("/login", data={"username": "admin", "password": "nope"})
    assert bad.status_code == 401 and "Wrong username or password" in bad.text
    ok = await anon.post("/login", data={"username": "ADMIN", "password": "adminpw", "next": "/settings"})
    assert ok.status_code == 303 and ok.headers["location"] == "/settings"
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert (await anon.get("/settings")).status_code == 200
    assert (await anon.get("/")).headers["location"] == "/updates"      # Updates is the home page
    # no open redirect
    anon.cookies.clear()
    evil = await anon.post("/login", data={"username": "admin", "password": "adminpw", "next": "//evil.example"})
    assert evil.headers["location"] == "/updates"


async def test_login_throttle(anon):
    for _ in range(8):
        await anon.post("/login", data={"username": "admin", "password": "x"})
    r = await anon.post("/login", data={"username": "admin", "password": "adminpw"})
    assert r.status_code == 429


async def test_logout_needs_csrf_and_forged_cookie_rejected(app, ui, anon):
    assert (await ui.post("/logout")).status_code == 403
    r = await ui.post("/logout", data={"csrf": ui.csrf})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    ui.cookies.clear()
    assert (await ui.get("/libraries")).status_code == 303
    anon.cookies.set("mm_session", "forged.value.here")
    assert (await anon.get("/libraries")).status_code == 303


async def test_api_still_basic_only(client, ui):
    assert (await client.get("/api/libraries")).status_code == 200
    # a browser session cookie does not open the JSON API
    ui_cookies = dict(ui.cookies)
    async with httpx.AsyncClient(transport=ui._transport, base_url="http://test", cookies=ui_cookies) as c:
        assert (await c.get("/api/libraries")).status_code == 401


async def test_pwa_and_static(anon):
    m = await anon.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.json()["scope"] == "/"
    sw = await anon.get("/service-worker.js")
    assert "javascript" in sw.headers["content-type"] and "/static/htmx.min.js" in sw.text
    assert (await anon.get("/offline")).status_code == 200
    assert (await anon.get("/static/htmx.min.js")).status_code == 200
    assert (await anon.get("/static/app.css")).status_code == 200
    assert (await anon.get("/static/fonts/dela.woff2")).status_code == 200
    login = (await anon.get("/login")).text
    assert "googleapis" not in login and "unpkg" not in login and "cdn" not in login.lower()


async def test_login_page_does_not_depend_on_app_css(anon):
    """Regression: behind the proxy the login page showed up unstyled (a stale app.css from an old service worker)."""
    page = (await anon.get("/login")).text
    assert "app.css" not in page and "<style>" in page and "lg-card" in page
    assert "/static/fonts/dela.woff2" in page


async def test_asset_urls_are_fingerprinted_and_cacheable(anon, ui):
    import re
    from manga_manager.app.ui.render import ASSET_V
    home = (await ui.get("/libraries")).text
    assert f"/static/app.css?v={ASSET_V}" in home and f"/static/pages.css?v={ASSET_V}" in home
    sw = (await anon.get("/service-worker.js")).text
    assert f"/static/app.css?v={ASSET_V}" in sw.replace("\\/", "/") and ASSET_V in sw
    assert "immutable" in (await anon.get(f"/static/app.css?v={ASSET_V}")).headers["cache-control"]
    assert (await anon.get("/static/app.css")).headers["cache-control"] == "no-cache"
    assert re.fullmatch(r"[0-9a-f]{10}", ASSET_V)


async def test_proxy_headers_are_trusted_from_the_proxy():
    import inspect
    from manga_manager.app import __main__ as entry
    src = inspect.getsource(entry.serve)
    assert "proxy_headers=True" in src and "FORWARDED_ALLOW_IPS" in src and '"*"' in src


async def test_placeholders_and_nav(ui):
    for page in ("updates", "aliases"):
        r = await ui.get(f"/{page}")
        assert r.status_code == 200 and "Coming up" not in r.text
    r = await ui.get("/libraries")
    for label in ("Updates", "Libraries", "Aliases", "Tools", "Settings"):
        assert label in r.text


# ------------------------------------------------------------------ roles
async def test_viewer_is_read_only(ui_viewer, tmp_path, client):
    await client.post("/api/libraries", json={"name": "Reg", "category_rule": "Regular", "path": str(tmp_path)})
    page = await ui_viewer.get("/libraries")
    assert page.status_code == 200 and "Reg" in page.text
    assert "Add library" not in page.text and "Import from config.yml" not in page.text
    assert 'hx-delete' not in page.text and "/ui/badge" not in page.text
    assert (await ui_viewer.get("/libraries/unmapped")).status_code == 403
    assert (await ui_viewer.get("/libraries/new")).status_code == 403
    body = {"name": "X", "category_rule": "X", "path": str(tmp_path)}
    assert (await ui_viewer.post("/libraries", data=body, headers=H(ui_viewer))).status_code == 403
    assert (await ui_viewer.post("/libraries/1/toggle", headers=H(ui_viewer))).status_code == 403
    assert (await ui_viewer.delete("/libraries/1", headers=H(ui_viewer))).status_code == 403
    s = await ui_viewer.get("/settings")
    assert s.status_code == 200 and "Save settings" not in s.text and "<fieldset disabled>" in s.text
    assert (await ui_viewer.post("/settings", data={"present:run.enabled": "1"}, headers=H(ui_viewer))).status_code == 403
    assert (await ui_viewer.post("/settings/test/db", headers=H(ui_viewer))).status_code == 403


async def test_writes_require_csrf(ui, tmp_path):
    body = {"name": "X", "category_rule": "X", "path": str(tmp_path)}
    r = await ui.post("/libraries", data=body, headers={"HX-Request": "true"})
    assert r.status_code == 403 and "CSRF" in r.headers["HX-Trigger"]
    r = await ui.post("/libraries", data=body, headers={"X-CSRF-Token": "wrong", "HX-Request": "true"})
    assert r.status_code == 403


# ------------------------------------------------------------------ libraries page
async def test_unmapped_discovery_and_badge(ui, tmp_path):
    frag = await ui.get("/libraries/unmapped")
    assert frag.status_code == 200
    # categories Regular/Novels/Adult; Kavita libraries Regular/Novels pair up with the categories by name
    assert "3 new items found" in frag.text and "Unmapped" in frag.text
    assert "library “Regular” has the same name" in frag.text and "Adult" in frag.text
    badge = await ui.get("/ui/badge")
    assert ">3<" in badge.text.replace(" ", "")

    (tmp_path / "r").mkdir()
    r = await ui.post("/libraries", headers=H(ui), data={
        "name": "Regular", "category_rule": "Regular", "kavita_library_id": "1", "path": str(tmp_path / "r"),
        "type": "manga", "enabled": "on"})
    assert r.status_code == 204 and "libraries-changed" in r.headers["HX-Trigger"]
    frag = await ui.get("/libraries/unmapped")
    assert "2 new items found" in frag.text and "same name" in frag.text  # Novels pair remains
    assert ">2<" in (await ui.get("/ui/badge")).text.replace(" ", "")
    (tmp_path / "x").mkdir()
    await ui.post("/libraries", headers=H(ui), data={"name": "N", "category_rule": "Novels", "path": str(tmp_path / "x"),
                                                     "kavita_library_id": "", "type": "novel"})
    frag = await ui.get("/libraries/unmapped")
    # category Novels is mapped by rule; Kavita library 2 (Novels) is still unlinked -> Kavita-only card
    assert "2 new items found" in frag.text and "Kavita library</span>" in frag.text and "Adult" in frag.text


async def test_ignore_and_unignore_unmapped_items(ui, ui_viewer):
    import json
    assert "3 new items found" in (await ui.get("/libraries/unmapped")).text
    adult = json.dumps([{"source": "suwayomi", "id": 3, "name": "Adult"}])
    assert (await ui_viewer.post("/libraries/ignore", data={"items": adult}, headers=H(ui_viewer))).status_code == 403
    assert (await ui.post("/libraries/ignore", data={"items": "nonsense"}, headers=H(ui))).status_code == 400
    r = await ui.post("/libraries/ignore", data={"items": adult}, headers=H(ui))
    assert r.status_code == 204 and "libraries-changed" in r.headers["HX-Trigger"]
    frag = (await ui.get("/libraries/unmapped")).text
    assert "2 new items found" in frag and "Ignored" in frag and 'id="ignored-items"' in frag
    assert frag.index("Ignored") > frag.index("Unmapped")
    assert ">2<" in (await ui.get("/ui/badge")).text.replace(" ", "")      # the badge no longer counts it
    # a pair (category + the Kavita library with its name) is ignored together
    both = json.dumps([{"source": "suwayomi", "id": 1, "name": "Regular"}, {"source": "kavita", "id": 1, "name": "Regular"}])
    await ui.post("/libraries/ignore", data={"items": both}, headers=H(ui))
    frag = (await ui.get("/libraries/unmapped")).text
    assert "1 new item found" in frag and frag.count('class="ign-name"') == 3
    back = await ui.post("/libraries/unignore", data={"source": "suwayomi", "id": "3"}, headers=H(ui))
    assert back.status_code == 204
    assert (await ui.post("/libraries/unignore", data={"source": "suwayomi", "id": "3"}, headers=H(ui))).status_code == 404
    assert "2 new items found" in (await ui.get("/libraries/unmapped")).text


async def test_default_suwayomi_category_is_ignored_and_can_be_brought_back(app):
    """Suwayomi's built-in 'Default' category (id 0) must not show up as something to approve."""
    from manga_manager.app.models import IgnoredItem
    from manga_manager.app.services.libraries import discover_unmapped, load_ignored

    class Swy:
        configured = True
        async def categories(self):
            return [{"id": 0, "name": "Default", "default": True, "manga_count": 4},
                    {"id": 5, "name": "Fresh", "default": False, "manga_count": 1}]

    class Kav:
        configured = False

    async with app.state.sessionmaker() as s, s.begin():      # what migration 0006 seeds
        s.add(IgnoredItem(source="suwayomi", external_id="0", name="Default"))
    disc = await discover_unmapped(Kav(), Swy(), [], await load_ignored(app.state.sessionmaker))
    assert [c["name"] for c in disc.categories] == ["Fresh"] and disc.count == 1
    assert [(i["name"], i["present"]) for i in disc.ignored] == [("Default", True)]
    disc = await discover_unmapped(Kav(), Swy(), [], {})        # un-ignored
    assert [c["name"] for c in disc.categories] == ["Default", "Fresh"]


async def test_discovery_survives_unconfigured_services(app, ui):
    app.state.kavita.api_key = ""
    frag = await ui.get("/libraries/unmapped")
    assert frag.status_code == 200 and "Kavita" in frag.text and "not configured" in frag.text
    app.state.suwayomi.base_url = ""
    frag = await ui.get("/libraries/unmapped")
    assert "are not configured" in frag.text and "/settings" in frag.text


async def test_wizard_prefill_create_edit_toggle_delete(ui, tmp_path):
    folder = tmp_path / "Regular"
    folder.mkdir()
    form = await ui.get("/libraries/new", params={"category": "Regular", "kavita_id": "1"})
    assert form.status_code == 200
    assert 'value="Regular"' in form.text and 'value="/manga/Regular"' in form.text
    assert '<option value="1" data-folder="/manga/Regular" selected>' in form.text
    assert (await ui.get("/libraries/new", params={"category": "", "kavita_id": ""})).status_code == 200
    novel = await ui.get("/libraries/new", params={"kavita_id": "2"})
    assert 'value="novel" checked' in novel.text

    bad = await ui.post("/libraries", headers=H(ui), data={"name": "", "category_rule": "Regular",
                                                           "path": str(tmp_path / "nope"), "type": "manga"})
    assert bad.status_code == 422 and "Give the library a name" in bad.text and "does not exist" in bad.text
    assert (await ui.get("/libraries")).text.count('class="lib ') == 0

    ok = await ui.post("/libraries", headers=H(ui), data={
        "name": "Regular", "category_rule": "Regular", "kavita_library_id": "1", "path": str(folder),
        "type": "manga", "notify_topic": " manga ", "enabled": "on"})
    assert ok.status_code == 204
    dup = await ui.post("/libraries", headers=H(ui), data={"name": "Again", "category_rule": "Regular", "path": str(folder)})
    assert dup.status_code == 422 and "already uses the rule" in dup.text
    badtype = await ui.post("/libraries", headers=H(ui), data={"name": "T", "category_rule": "T", "path": str(folder),
                                                               "type": "comic"})
    assert badtype.status_code == 422

    listing = await ui.get("/libraries/list")
    assert "Regular" in listing.text and str(folder) in listing.text and "manga" in listing.text

    edit = await ui.get("/libraries/1/edit")
    assert "Edit library" in edit.text and 'value="manga"' in edit.text
    upd = await ui.post("/libraries/1/edit", headers=H(ui), data={
        "name": "Regular 2", "category_rule": "Regular*", "kavita_library_id": "", "path": str(folder), "type": "fanfic"})
    assert upd.status_code == 204
    lib = (await ui.get("/libraries/list")).text
    assert "Regular 2" in lib and "Fanfic" in lib and "Disabled" in lib  # enabled box was left off

    assert (await ui.post("/libraries/1/toggle", headers=H(ui))).status_code == 204
    assert "Disabled" not in (await ui.get("/libraries/list")).text
    assert (await ui.post("/libraries/99/toggle", headers=H(ui))).status_code == 404
    assert (await ui.get("/libraries/99/edit")).status_code == 404
    assert (await ui.delete("/libraries/1", headers=H(ui))).status_code == 204
    assert (await ui.delete("/libraries/1", headers=H(ui))).status_code == 404
    assert "No libraries yet" in (await ui.get("/libraries")).text


async def test_live_path_and_rule_checks(ui, tmp_path, monkeypatch):
    r = await ui.get("/libraries/check-path", params={"path": str(tmp_path / "missing")})
    assert "does not exist" in r.text
    assert "absolute" in (await ui.get("/libraries/check-path", params={"path": "relative"})).text
    assert "Enter an absolute path" in (await ui.get("/libraries/check-path", params={"path": ""})).text
    r = await ui.get("/libraries/check-path", params={"path": str(tmp_path), "lib_id": ""})
    assert "exists and is writable" in r.text and "Set the Suwayomi downloads folder" in r.text

    src = tmp_path / "dl"
    src.mkdir()
    await ui.post("/settings", headers=H(ui), data={"present:paths.suwayomi_downloads": "1",
                                                    "paths.suwayomi_downloads": str(src)})
    assert "Same filesystem" in (await ui.get("/libraries/check-path", params={"path": str(tmp_path)})).text

    real = svc.os.stat

    class Fake:
        def __init__(self, dev, path):
            self.st_dev, self._real = dev, real(path)

        def __getattr__(self, name):
            return getattr(self._real, name)

    def fake_stat(p, *a, **k):
        if str(p) == str(src):
            return Fake(1, p)
        if str(p) == str(tmp_path):
            return Fake(2, p)
        return real(p, *a, **k)

    monkeypatch.setattr(svc.os, "stat", fake_stat)
    assert "different mount" in (await ui.get("/libraries/check-path", params={"path": str(tmp_path)})).text
    monkeypatch.undo()

    (tmp_path / "a").mkdir()
    await ui.post("/libraries", headers=H(ui), data={"name": "A", "category_rule": "A", "path": str(tmp_path / "a")})
    r = await ui.get("/libraries/check-path", params={"path": str(tmp_path / "a")})
    assert "another library already uses" in r.text
    r = await ui.get("/libraries/check-path", params={"path": str(tmp_path / "a"), "lib_id": "1"})
    assert "another library already uses" not in r.text

    r = await ui.get("/libraries/check-rule", params={"category_rule": "Reg*"})
    assert "Matches 1 category: Regular" in r.text
    assert "No Suwayomi category matches" in (await ui.get("/libraries/check-rule", params={"category_rule": "Zzz"})).text


# ------------------------------------------------------------------ legacy import
LEGACY = """
libraries:
  - category: Regular
    kavita_library_id: 1
    path: {good}
  - category: "Adult [18+]"
    kavita_library_id: 2
    path: /nonexistent/adult
    label: Adult
  - category: Broken
    path: /x
novels:
  libraries:
    - {{label: Fan, input: /in, kavita_library_id: 5, path: /books}}
"""


def test_parse_legacy_libraries():
    libs, problems = svc.parse_legacy_libraries(LEGACY.format(good="/tmp"))
    assert [(l.name, l.category_rule, l.kavita_library_id) for l in libs] == [
        ("Regular", "Regular*", 1), ("Adult", "Adult [[]18+]*", 2)]
    assert svc.rule_matches("Adult [[]18+]*", "adult [18+] extra")
    assert any("libraries[3]" in p for p in problems) and any("novels" in p for p in problems)
    assert svc.parse_legacy_libraries("a: [")[1]
    assert svc.parse_legacy_libraries("")[0] == []


async def test_import_legacy_service_and_route(ui, app, tmp_path):
    good = tmp_path / "Regular"
    good.mkdir()
    text = LEGACY.format(good=good)
    res = await svc.import_legacy_libraries(app.state.sessionmaker, text)
    assert res.created == ["Regular", "Adult"] and not res.skipped
    assert any("imported disabled" in w for w in res.warnings)
    again = await svc.import_legacy_libraries(app.state.sessionmaker, text)
    assert again.created == [] and len(again.skipped) == 2

    page = await ui.get("/libraries/list")
    assert "Regular*" in page.text and "Disabled" in page.text

    form = await ui.get("/libraries/import")
    assert form.status_code == 200 and "config.yml" in form.text
    r = await ui.post("/libraries/import", headers=H(ui), data={"config": text.replace("Regular", "Other")})
    assert r.status_code == 200 and "1 imported" in r.text and "libraries-changed" in r.headers["HX-Trigger"]
    r = await ui.post("/libraries/import", headers=H(ui), data={"config": "x: ["})
    assert "0 imported" in r.text and "not valid YAML" in r.text


async def test_import_form_reads_configured_file(ui, tmp_path, monkeypatch):
    cfg = tmp_path / "config.yml"
    cfg.write_text("libraries:\n  - category: Zed\n    kavita_library_id: 9\n    path: /z\n")
    monkeypatch.setenv("MANGA_MANAGER_CONFIG", str(cfg))
    form = await ui.get("/libraries/import")
    assert "category: Zed" in form.text and "Loaded from" in form.text


# ------------------------------------------------------------------ settings
async def test_settings_save_secret_write_only(ui, client):
    page = await ui.get("/settings")
    assert page.status_code == 200 and "Connections" in page.text and "Schedule" in page.text
    r = await ui.post("/settings", headers=H(ui), data={
        "present:run.interval_minutes": "1", "run.interval_minutes": "30",
        "present:run.enabled": "1",  # unchecked box: absent -> False
        "present:notify.discord_webhook": "1", "notify.discord_webhook": "https://discord.test/hook/SECRET123",
        "present:pipeline.extensions": "1", "pipeline.extensions": ".cbz, .epub",
        "present:notify.ntfy_url": "1", "notify.ntfy_url": "http://ntfy.test"})
    assert r.status_code == 200 and "Saved" in r.text
    assert "SECRET123" not in r.text
    values = (await client.get("/api/settings")).json()
    assert values["run.interval_minutes"] == 30 and values["run.enabled"] is False
    assert values["notify.discord_webhook"] == "***" and "SECRET123" not in str(values)
    assert values["pipeline.extensions"] == [".cbz", ".epub"]
    assert "SECRET123" not in (await ui.get("/settings")).text
    await ui.post("/settings", headers=H(ui), data={"present:notify.discord_webhook": "1", "notify.discord_webhook": ""})
    assert (await client.get("/api/settings")).json()["notify.discord_webhook"]  # empty keeps the stored value
    await ui.post("/settings", headers=H(ui), data={"present:notify.discord_webhook": "1",
                                                    "clear:notify.discord_webhook": "on"})
    assert (await client.get("/api/settings")).json()["notify.discord_webhook"] == ""


async def test_settings_validation_error(ui, client):
    r = await ui.post("/settings", headers=H(ui), data={
        "present:run.interval_minutes": "1", "run.interval_minutes": "abc",
        "present:pipeline.settle_seconds": "1", "pipeline.settle_seconds": "75",
        "present:notify.ntfy_token": "1", "notify.ntfy_token": "token-from-invalid-form",
    })
    assert r.status_code == 422 and "Enter a whole number." in r.text
    assert 'aria-describedby="s-run.interval_minutes-error' in r.text
    assert 'name="pipeline.settle_seconds" value="75"' in r.text
    assert "token-from-invalid-form" not in r.text
    saved = (await client.get("/api/settings")).json()
    assert saved["run.interval_minutes"] == 15 and saved["pipeline.settle_seconds"] != 75


async def test_settings_page_has_lazy_status_cards(ui, ui_viewer):
    for c in (ui, ui_viewer):
        page = (await c.get("/settings")).text
        for key in ("kavita", "suwayomi", "ntfy", "discord", "db", "paths"):
            assert f'id="sc-{key}"' in page and f'hx-get="/settings/status/{key}"' in page
        assert page.count('hx-trigger="load, every 60s') == 6      # checked on load, then every minute
        assert "Check all again" in page and ">Test<" not in page


async def test_status_cards_report_state_latency_version_and_errors(ui, ui_viewer, app, sstate, tmp_path, monkeypatch):
    ok = (await ui_viewer.get("/settings/status/kavita")).text
    assert "is-ok" in ok and "Connected" in ok and "Answered in" in ok and "http://kavita.test" in ok
    assert "is-ok" in (await ui.get("/settings/status/suwayomi")).text
    db = (await ui.get("/settings/status/db")).text
    assert "is-ok" in db and "PostgreSQL" in db and "Schema" in db
    assert "is-off" in (await ui.get("/settings/status/ntfy")).text and "is-off" in (await ui.get("/settings/status/discord")).text
    assert (await ui.get("/settings/status/nope")).status_code == 404

    sstate["status"] = 500
    app.state.suwayomi.cache.invalidate()
    down = (await ui.get("/settings/status/suwayomi")).text
    assert "is-down" in down and "Not working" in down and "HTTP 500" in down and "Check again" in down
    app.state.kavita.api_key = ""
    assert "is-off" in (await ui.get("/settings/status/kavita")).text

    await app.state.settings_store.set_many({"notify.ntfy_url": "http://127.0.0.1:9",
                                             "notify.discord_webhook": "http://127.0.0.1:9/api/webhooks/1/SECRETTOKEN"})
    assert "is-down" in (await ui.get("/settings/status/ntfy")).text
    hook = (await ui.get("/settings/status/discord")).text
    assert "is-down" in hook and "SECRETTOKEN" not in hook            # the webhook address is a secret

    # folders: the downloads folder, every enabled library and the data folder
    (tmp_path / "dl").mkdir()
    (tmp_path / "lib").mkdir()
    monkeypatch.setattr(app.state.settings, "data_dir", str(tmp_path))
    await app.state.settings_store.set_many({"paths.suwayomi_downloads": str(tmp_path / "dl")})
    await ui.post("/libraries", headers=H(ui), data={"name": "Reg", "category_rule": "Regular", "path": str(tmp_path / "lib"),
                                                      "kavita_library_id": "1", "type": "manga", "enabled": "on"})
    good = (await ui.get("/settings/status/paths")).text
    assert "is-ok" in good and "All 3 folders" in good and "Library Reg" in good
    (tmp_path / "lib").rmdir()
    bad = (await ui.get("/settings/status/paths")).text
    assert "is-down" in bad and "1 of 3 folders" in bad and "folder not found" in bad


async def test_connection_tests(ui, app, sstate):
    r = await ui.post("/settings/test/kavita", headers=H(ui))
    assert "Works" in r.text and "2 libraries visible" in r.text
    r = await ui.post("/settings/test/suwayomi", headers=H(ui))
    assert "Works" in r.text and "3 categories" in r.text
    r = await ui.post("/settings/test/db", headers=H(ui))
    assert "Works" in r.text and "PostgreSQL" in r.text
    assert "Not set up" in (await ui.post("/settings/test/ntfy", headers=H(ui))).text
    assert (await ui.post("/settings/test/nope", headers=H(ui))).status_code == 404

    sstate["status"] = 500
    app.state.suwayomi.cache.invalidate()
    r = await ui.post("/settings/test/suwayomi", headers=H(ui))
    assert "Failed" in r.text and "HTTP 500" in r.text
    app.state.kavita.api_key = ""
    assert "Not set up" in (await ui.post("/settings/test/kavita", headers=H(ui))).text


def test_dialog_triggers_never_inherit_an_outerhtml_swap():
    """Regression: an Edit button inside a list with hx-swap="outerHTML" inherited that swap, which replaced the dialog's
    .modal-body itself; the next Edit then had no target and nothing loaded until the page was refreshed. Every
    element that loads into a dialog body must say hx-swap="innerHTML" itself, and the JS guard must exist."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "manga_manager" / "app" / "ui"
    bodies = set()
    for p in (root / "templates").rglob("*.html"):
        bodies |= set(re.findall(r'class="modal-body" id="([\w-]+)"', p.read_text()))
    assert {"wizard-body", "cbz-dialog-body", "col-dialog-body", "wf-step-body", "bulk-body"} <= bodies
    bad = []
    for p in (root / "templates").rglob("*.html"):
        for tag in re.findall(r"<[a-z]+\b[^<>]*>", p.read_text()):
            m = re.search(r'hx-target="#([\w-]+)"', tag)
            if m and m.group(1) in bodies and 'hx-swap="innerHTML"' not in tag:
                bad.append((p.name, tag[:90]))
    assert not bad, bad
    js = (root / "static" / "app.js").read_text()
    assert 'swapOverride = "innerHTML"' in js
