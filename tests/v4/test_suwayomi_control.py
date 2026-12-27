"""The Suwayomi pages: library, scans, sources, downloads, categories (5.3.0)."""
import asyncio
import json

import httpx
import pytest

from manga_manager.app.services import backup

from .test_ui import H, ui, ui_viewer  # noqa: F401 - logged-in browser fixtures

SID = "9223372036854775001"
ICON = "/api/v1/extension/icon/good.apk"
TABS = ["/suwayomi", "/suwayomi/scans", "/suwayomi/sources", "/suwayomi/downloads", "/suwayomi/categories"]


class Fake:
    """A Suwayomi that answers by GraphQL operation and remembers what it was asked to change."""

    def __init__(self):
        self.down = False
        self.fail: set[str] = set()      # operations that time out
        self.calls: list[tuple[str, dict]] = []
        self.icon = (b"png", "image/png")
        self.queue = [{"state": "QUEUED", "progress": 0.0, "tries": 0, "chapter": {"id": 31, "name": "Chapter 1"},
                       "manga": {"id": 1, "title": "Alpha"}},
                      {"state": "ERROR", "progress": 0.0, "tries": 3, "chapter": {"id": 32, "name": "Chapter 2"},
                       "manga": {"id": 1, "title": "Alpha"}}]
        self.state = "STOPPED"
        self.in_update = "EXCLUDE"
        self.settings = {"globalUpdateInterval": 12.0, "autoDownloadNewChapters": True}

    def done(self, op):
        return [v for o, v in self.calls if o == op]

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("refused")
        if request.method == "GET":
            return httpx.Response(200, content=self.icon[0], headers={"content-type": self.icon[1]})
        body = json.loads(request.content)
        query, variables = body["query"], body["variables"]
        ops = ["startDownloader", "stopDownloader", "clearDownloader", "dequeueChapterDownloads",
               "enqueueChapterDownloads", "reorderChapterDownload", "fetchExtensions", "updateExtensions",
               "updateCategory", "setSettings", "fetchMangaAndChapters", "downloadStatus", "extensions {", "sources {",
               "categories {", "settings {", "mangas", "__typename"]
        if "query Library" in query or "query ScanLibrary" in query:
            op = "mangas"
        else:
            op = next(o for o in ops if o in query)
        op = op.rstrip(" {")
        self.calls.append((op, variables))
        if op in self.fail:
            raise httpx.ReadTimeout("timed out")
        data: dict = {}
        if op == "mangas":
            node = {"id": 1, "title": "Alpha", "sourceId": SID, "thumbnailUrl": None, "status": "ONGOING",
                    "source": {"id": SID, "displayName": "Good (EN)", "extension": {"isObsolete": False}},
                    "categories": {"nodes": [{"id": 1, "name": "Regular"}]}, "chapters": {"nodes": []}}
            data = {"mangas": {"totalCount": 1, "nodes": [node]}}
        elif op == "sources":
            data = {"sources": {"nodes": [{"id": SID, "name": "Good", "lang": "en", "iconUrl": ICON,
                                          "extension": {"pkgName": "pkg.good"}}]}}
        elif op == "extensions":
            data = {"extensions": {"nodes": [{"pkgName": "pkg.good", "name": "Good", "lang": "en",
                                             "versionName": "1.0", "hasUpdate": True, "isObsolete": True,
                                             "isInstalled": True}]}}
        elif op == "downloadStatus":
            data = {"downloadStatus": {"state": self.state, "queue": self.queue}}
        elif op == "categories":
            data = {"categories": {"nodes": [{"id": 1, "name": "Regular", "includeInUpdate": self.in_update,
                                             "includeInDownload": "UNSET"}]}}
        elif op == "settings":
            data = {"settings": self.settings}
        elif op == "setSettings":
            self.settings.update(variables["settings"])
        elif op == "fetchMangaAndChapters":
            data = {"fetchMangaAndChapters": {"chapters": []}}
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def fake(app):
    f = Fake()
    app.state.suwayomi.cache.invalidate()
    app.state.suwayomi._http = httpx.AsyncClient(transport=httpx.MockTransport(f))
    return f


async def idle(app):
    for _ in range(200):
        await asyncio.sleep(0.02)
        if not app.state.runner.is_running("suwayomi-scan"):
            return


def toast(r):
    return json.loads(r.headers["HX-Trigger"])["mm-toast"]


# ------------------------------------------------------------------ rendering
@pytest.mark.parametrize("path", TABS)
async def test_tab_renders_for_admin_and_viewer(app, ui, ui_viewer, fake, path):
    for browser, admin in ((ui, True), (ui_viewer, False)):
        r = await browser.get(path)
        assert r.status_code == 200
        assert f'href="{path}" aria-current="page"' in r.text and 'class="tl-tabs"' in r.text
        controls = r.text.split('id="main-content"')[1].split("</main>")[0]
        assert ('hx-post="' in controls) is admin, path


@pytest.mark.parametrize("path", TABS + ["/suwayomi/downloads/queue", "/suwayomi/scans/status"])
async def test_suwayomi_down_is_a_message(ui, fake, path):
    fake.down = True
    r = await ui.get(path)
    assert r.status_code == 200 and "unreachable" in r.text


async def test_library_shows_logo_and_scan_button(ui, fake):
    page = (await ui.get("/suwayomi")).text
    assert f"/suwayomi/icon/{SID}" in page and 'hx-post="/suwayomi/scan"' in page


@pytest.mark.parametrize("path", [
    "/suwayomi/scan", "/suwayomi/scans/enable", "/suwayomi/scans/interval", "/suwayomi/scans/stop",
    f"/suwayomi/sources/{SID}", "/suwayomi/extensions/check", "/suwayomi/extensions/update",
    "/suwayomi/downloads/start", "/suwayomi/downloads/item/31/remove", "/suwayomi/categories/1"])
async def test_viewer_cannot_change_anything(ui_viewer, fake, path):
    r = await ui_viewer.post(path, headers=H(ui_viewer))
    assert r.status_code == 403 and not fake.calls


# ------------------------------------------------------------------ scans
async def test_enable_switch_takes_over_and_gives_back(app, ui, fake):
    page = (await ui.get("/suwayomi/scans")).text
    assert "auto-download" in page
    r = await ui.post("/suwayomi/scans/enable", data={"on": "1"}, headers=H(ui))
    assert r.status_code == 200 and "checked" in r.text
    assert await app.state.settings_store.get("suwayomi.scan_enabled") is True
    assert fake.settings == {"globalUpdateInterval": 0.0, "autoDownloadNewChapters": False}
    r = await ui.post("/suwayomi/scans/enable", headers=H(ui))
    assert await app.state.settings_store.get("suwayomi.scan_enabled") is False
    assert fake.settings == {"globalUpdateInterval": 12.0, "autoDownloadNewChapters": True}


async def test_enable_while_down_stays_off_with_a_message(app, ui, fake):
    fake.down = True
    r = await ui.post("/suwayomi/scans/enable", data={"on": "1"}, headers=H(ui))
    assert r.status_code == 200 and toast(r)["kind"] == "error" and " checked" not in r.text
    assert await app.state.settings_store.get("suwayomi.scan_enabled") is False


async def test_interval(app, ui, fake):
    r = await ui.post("/suwayomi/scans/interval", data={"hours": "12"}, headers=H(ui))
    assert r.status_code == 204 and await app.state.settings_store.get("suwayomi.scan_interval_hours") == 12
    for bad in ("0", "169", "x", ""):
        r = await ui.post("/suwayomi/scans/interval", data={"hours": bad}, headers=H(ui))
        assert toast(r)["kind"] == "error"
    assert await app.state.settings_store.get("suwayomi.scan_interval_hours") == 12
    assert 'value="12"' in (await ui.get("/suwayomi/scans")).text


async def test_scan_now_runs_the_job_and_shows_the_result(app, ui, fake):
    fake.in_update = "UNSET"
    r = await ui.post("/suwayomi/scan", headers=H(ui, **{"HX-Target": "sw-scan-status"}))
    assert r.status_code == 200 and 'id="sw-scan-status"' in r.text
    await idle(app)
    page = (await ui.get("/suwayomi/scans")).text
    assert "1 checked" in page and 'hx-trigger="every 2s"' not in page


async def test_scan_now_for_one_manga(app, ui, fake):
    r = await ui.post("/suwayomi/scan", data={"manga_id": "1"}, headers=H(ui))
    assert r.status_code == 204 and "started" in toast(r)["message"]
    await idle(app)
    assert fake.done("fetchMangaAndChapters") == [{"id": 1}]


async def test_scan_now_while_running_is_refused(app, ui, fake):
    async with app.state.runner.lock_for("suwayomi-scan"):
        r = await ui.post("/suwayomi/scan", data={"manga_id": "1"}, headers=H(ui))
        assert "already running" in toast(r)["message"]
        status = (await ui.get("/suwayomi/scans/status")).text
        assert 'hx-trigger="every 2s"' in status and 'hx-post="/suwayomi/scans/stop"' in status
    assert not fake.done("fetchMangaAndChapters")


async def test_progress_and_errors_are_shown(app, ui, fake):
    engine = app.state.suwa_scan
    await engine.kv.set("state", {"errors": {SID: "Alpha: it broke"},
                                  "last": {"at": "2026-01-02T03:04:00+00:00", "error": "it all broke"}})
    engine.progress = {"done": 2, "total": 9, "current": "Alpha"}
    try:
        page = (await ui.get("/suwayomi/scans")).text
    finally:
        engine.progress = None
    assert '<progress max="9" value="2"' in page and "2 of 9" in page
    assert "Alpha: it broke" in page and "it all broke" in page


# ------------------------------------------------------------------ sources
async def test_source_switch_persists(app, ui, fake):
    page = (await ui.get("/suwayomi/sources")).text
    assert f"/suwayomi/icon/{SID}" in page and "Good (EN)" in page and "Obsolete" in page and "Update all" in page
    r = await ui.post(f"/suwayomi/sources/{SID}", headers=H(ui))
    assert r.status_code == 200
    assert (await app.state.suwa_scan.state())["disabled"] == {SID: "you"}
    assert fake.done("dequeueChapterDownloads") == [{"ids": [31, 32]}]
    page = (await ui.get("/suwayomi/sources")).text
    assert ">Off<" in page and "sw-logo off" in page and f'"source_id": "{SID}"' not in page
    r = await ui.post("/suwayomi/scan", data={"source_id": SID}, headers=H(ui))
    assert "switched off" in toast(r)["message"]
    r = await ui.post("/suwayomi/scan", data={"manga_id": "1"}, headers=H(ui))
    assert "switched off" in toast(r)["message"]
    assert 'hx-post="/suwayomi/scan"' not in (await ui.get("/suwayomi")).text
    await ui.post(f"/suwayomi/sources/{SID}", data={"on": "1"}, headers=H(ui))
    assert (await app.state.suwa_scan.state())["disabled"] == {}


async def test_paused_source_says_why(app, ui, fake):
    await app.state.suwa_scan.kv.set("state", {"disabled": {SID: "auto"}, "errors": {SID: "Alpha: no pages"}})
    page = (await ui.get("/suwayomi/sources")).text
    assert ">Paused<" in page and "3 failed scans" in page and "Alpha: no pages" in page


async def test_extensions(ui, fake):
    r = await ui.post("/suwayomi/extensions/check", headers=H(ui))
    assert r.status_code == 200 and fake.done("fetchExtensions")
    r = await ui.post("/suwayomi/extensions/update", data={"pkg": "pkg.good"}, headers=H(ui))
    assert r.status_code == 200 and fake.done("updateExtensions") == [{"ids": ["pkg.good"]}]
    await ui.post("/suwayomi/extensions/update", data={"pkg": "pkg.unknown"}, headers=H(ui))
    await ui.post("/suwayomi/extensions/update", headers=H(ui))
    assert fake.done("updateExtensions") == [{"ids": ["pkg.good"]}] * 2


# ------------------------------------------------------------------ downloads
async def test_queue_controls(ui, fake):
    page = (await ui.get("/suwayomi/downloads")).text
    assert 'hx-trigger="every 3s"' in page and "Chapter 1" in page
    for control in ("start", "clear", "retry"):
        assert f'hx-post="/suwayomi/downloads/{control}"' in page
    fake.state = "STARTED"
    page = (await ui.get("/suwayomi/downloads/queue")).text
    assert "/suwayomi/downloads/stop" in page and "/suwayomi/downloads/start" not in page
    for action in ("start", "stop", "clear"):
        assert (await ui.post(f"/suwayomi/downloads/{action}", headers=H(ui))).status_code == 200
    assert fake.done("startDownloader") and fake.done("stopDownloader") and fake.done("clearDownloader")
    await ui.post("/suwayomi/downloads/item/31/top", headers=H(ui))
    await ui.post("/suwayomi/downloads/item/31/remove", headers=H(ui))
    assert fake.done("reorderChapterDownload") == [{"id": 31}]
    assert fake.done("dequeueChapterDownloads") == [{"ids": [31]}]
    assert (await ui.post("/suwayomi/downloads/explode", headers=H(ui))).status_code == 404


async def test_retry_failed_queues_them_again(app, ui, fake):
    await ui.post("/suwayomi/downloads/retry", headers=H(ui))
    assert fake.done("dequeueChapterDownloads") == [{"ids": [32]}]
    assert fake.done("enqueueChapterDownloads") == [{"ids": [32]}]
    fake.fail = {"enqueueChapterDownloads"}
    r = await ui.post("/suwayomi/downloads/retry", headers=H(ui))
    assert toast(r)["kind"] == "error"
    assert (await app.state.suwa_scan.state())["unqueued"] == {"32": SID}      # not lost


@pytest.mark.parametrize("failing", ["dequeueChapterDownloads", "enqueueChapterDownloads"])
async def test_retry_keeps_the_chapters_before_taking_them_out(app, ui, fake, failing):
    fake.fail = {failing}
    r = await ui.post("/suwayomi/downloads/retry", headers=H(ui))
    assert toast(r)["kind"] == "error"
    assert (await app.state.suwa_scan.state())["unqueued"] == {"32": SID}
    fake.fail = set()
    await ui.post("/suwayomi/downloads/retry", headers=H(ui))
    assert (await app.state.suwa_scan.state())["unqueued"] == {}


async def test_remove_and_clear_say_it_is_final_and_forget_the_chapters(app, ui, fake):
    page = (await ui.get("/suwayomi/downloads")).text
    assert page.count("Later scans will not queue") == 3      # two rows and Clear
    engine = app.state.suwa_scan
    await engine.keep([31, 32, 99], SID)
    await ui.post("/suwayomi/downloads/item/31/remove", headers=H(ui))
    assert set((await engine.state())["unqueued"]) == {"32", "99"}
    await ui.post("/suwayomi/downloads/clear", headers=H(ui))
    assert set((await engine.state())["unqueued"]) == {"99"}


async def test_empty_queue_offers_no_start(ui, fake):
    fake.queue = []
    page = (await ui.get("/suwayomi/downloads")).text
    assert "/suwayomi/downloads/start" not in page and "Nothing is queued" in page
    r = await ui.post("/suwayomi/downloads/start", headers=H(ui))
    assert r.status_code == 200 and "Nothing is queued" in toast(r)["message"] and not fake.done("startDownloader")


async def test_start_timeout_is_a_message(ui, fake):
    fake.fail = {"startDownloader"}
    r = await ui.post("/suwayomi/downloads/start", headers=H(ui))
    assert r.status_code == 200 and toast(r)["kind"] == "error"


# ------------------------------------------------------------------ categories
async def test_categories(ui, fake):
    page = (await ui.get("/suwayomi/categories")).text
    assert 'value="EXCLUDE" selected' in page
    r = await ui.post("/suwayomi/categories/1", data={"in_update": "INCLUDE", "in_download": "EXCLUDE"}, headers=H(ui))
    assert r.status_code == 200
    assert fake.done("updateCategory") == [{"id": 1, "inUpdate": "INCLUDE", "inDownload": "EXCLUDE"}]
    r = await ui.post("/suwayomi/categories/1", data={"in_update": "no", "in_download": "UNSET"}, headers=H(ui))
    assert toast(r)["kind"] == "error" and len(fake.done("updateCategory")) == 1


# ------------------------------------------------------------------ icons
async def test_icon(ui, anon, fake):
    r = await ui.get(f"/suwayomi/icon/{SID}")
    assert r.status_code == 200 and r.content == b"png" and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert "max-age=86400" in r.headers["cache-control"]
    assert (await anon.get(f"/suwayomi/icon/{SID}")).status_code == 303
    assert (await ui.get("/suwayomi/icon/5")).status_code == 404


@pytest.mark.parametrize("icon", [(b"<html>", "text/html"), (b"x" * 600_000, "image/png")])
async def test_icon_refuses_other_types_and_big_files(ui, fake, icon):
    fake.icon = icon
    assert (await ui.get(f"/suwayomi/icon/{SID}")).status_code == 404


async def test_icon_rejects_a_non_extension_path(app, ui, fake, monkeypatch):
    async def sources():
        return [{"id": SID, "icon_url": "/api/v1/settings"}]
    monkeypatch.setattr(app.state.suwayomi, "sources", sources)
    assert (await ui.get(f"/suwayomi/icon/{SID}")).status_code == 404


async def test_a_non_json_answer_is_a_message(app, ui, fake):
    app.state.suwayomi._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text="<html>proxy login</html>")))
    r = await ui.get("/suwayomi/downloads")
    assert r.status_code == 200 and "did not answer with JSON" in r.text


# ------------------------------------------------------------------ the switch cannot be set elsewhere
async def test_scan_switch_is_not_a_setting(app, client, ui):
    store = app.state.settings_store
    page = (await ui.get("/settings")).text
    assert "suwayomi.scan_enabled" not in page and "suwayomi.scan_interval_hours" not in page
    await ui.post("/settings", data={"present:suwayomi.scan_enabled": "1", "suwayomi.scan_enabled": "on"},
                  headers=H(ui))
    assert await store.get("suwayomi.scan_enabled") is False
    r = await client.put("/api/settings", json={"suwayomi.scan_enabled": True})
    assert r.status_code == 422 and await store.get("suwayomi.scan_enabled") is False
    everything = (await client.get("/api/settings")).json()
    assert (await client.put("/api/settings", json=everything)).status_code == 200   # an unchanged value is fine
    sm = app.state.sessionmaker
    data = await backup.export_data(sm)
    assert "suwayomi.scan_enabled" not in data["settings"]
    data["settings"]["suwayomi.scan_enabled"] = True
    report = await backup.import_data(sm, data)
    assert not report.errors and any("scan_enabled" in w for w in report.warnings)
    assert await store.get("suwayomi.scan_enabled") is False
