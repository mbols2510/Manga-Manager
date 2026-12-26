"""The three tabs as pages: reads for everyone, writes for admins only, htmx fragments."""
import html
import json
import re
from pathlib import Path

import pytest
import pytest_asyncio

from manga_manager.app.tools.kv import KV

from ..test_ui import H, _login
from .conftest import chapter


@pytest_asyncio.fixture
async def admin(tapp):
    c = await _login(tapp.app, "admin", "adminpw")
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def viewer(tapp):
    c = await _login(tapp.app, "viewer", "viewerpw")
    yield c
    await c.aclose()


async def seed_doubles(t):
    f = lambda cid, name, mtime: {"id": cid, "filePath": t.file(name, b"chapter contents", mtime), "bytes": 16, "pages": 2}
    await KV(t.app.state.sessionmaker, "dc").set("series", {
        "1": {"id": 1, "name": "First manga", "libraryId": 1, "chapters": [
            {"id": 11, "number": "1", "files": [f(1, "official-new.cbz", 2000), f(2, "fan-newest.cbz", 3000)]}]},
        "2": {"id": 2, "name": "Second manga", "libraryId": 1, "chapters": [
            {"id": 21, "number": "2", "files": [f(4, "unofficial.cbz", 2000), f(5, "newest.cbz", 3000)]}]}})
    await t.tools.doubles.update_meta(lastScan="2026-11-09T12:00:00Z")
    t.kavita.libraries = [{"id": 1, "name": "Regular", "type": 0, "folders": ["/manga/Regular"]}]
    for sid in (1, 2):
        t.kavita.series[sid] = {"name": f"S{sid}", "libraryId": 1, "chapters": [chapter(sid, sid, [])]}


async def test_tools_redirects_and_every_tab_renders(tapp, admin, viewer):
    r = await admin.get("/tools")
    assert r.status_code == 303 and r.headers["location"] == "/tools/doubles"
    for path, text in (("/tools/doubles", "Doubles"), ("/tools/missing", "Missing chapters"),
                       ("/tools/workflow", "Workflow")):
        for c in (admin, viewer):
            page = await c.get(path)
            assert page.status_code == 200 and text in page.text and 'href="/tools/missing"' in page.text
    anon = await admin.get("/tools/doubles", headers={}, follow_redirects=False)
    assert anon.status_code == 200


async def test_pages_need_a_login(tapp):
    import httpx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=tapp.app), base_url="http://test") as c:
        for path in ("/tools/doubles", "/tools/missing", "/tools/workflow", "/tools/cover/1"):
            r = await c.get(path)
            assert r.status_code == 303 and "/login" in r.headers["location"]


async def test_viewer_sees_but_cannot_write(tapp, admin, viewer):
    await seed_doubles(tapp)
    page = await viewer.get("/tools/doubles")
    assert "Process all" not in page.text and "First manga" in page.text
    for method, path in (("post", "/tools/doubles/scan"), ("post", "/tools/doubles/bulk/preview"),
                         ("post", "/tools/doubles/series/1/chapters/11/remediate"),
                         ("post", "/tools/doubles/trash/purge-all"), ("post", "/tools/missing/check"),
                         ("post", "/tools/missing/ignore/1"), ("delete", "/tools/missing/ignore/1"),
                         ("post", "/tools/workflow/steps"), ("post", "/tools/workflow/settings"),
                         ("post", "/tools/workflow/reset"), ("delete", "/tools/workflow/steps/x"),
                         ("get", "/tools/workflow/steps/new?anchor=after_run")):
        r = await getattr(viewer, method)(path, headers=H(viewer))
        assert r.status_code == 403, path
    assert (await admin.post("/tools/missing/ignore/1")).status_code == 403       # no CSRF token


async def test_doubles_detail_and_remediate_through_the_page(tapp, admin):
    await seed_doubles(tapp)
    page = await admin.get("/tools/doubles")
    assert "2 series with doubles" in page.text and "/tools/cover/1" in page.text
    detail = await admin.get("/tools/doubles/series/1", headers=H(admin))
    assert "official-new.cbz" in detail.text and "Keep selected" in detail.text
    r = await admin.post("/tools/doubles/series/1/chapters/11/remediate", data={"keep": "1"}, headers=H(admin))
    assert r.status_code == 200 and "no doubles any more" in r.text and "moved to the trash" in r.headers["HX-Trigger"]
    assert not (tapp.root / "fan-newest.cbz").exists() and (tapp.root / "official-new.cbz").exists()
    await tapp.tools.drain()
    assert (1, 1) in tapp.kavita.scans
    assert "fan-newest.cbz" in (await admin.get("/tools/doubles/trash", headers=H(admin))).text
    bad = await admin.post("/tools/doubles/series/2/chapters/21/remediate", data={"keep": "x"}, headers=H(admin))
    assert bad.status_code == 400


async def test_trash_restore_and_purge_through_the_page(tapp, admin):
    await seed_doubles(tapp)
    for sid, cid, keep in ((1, 11, "1"), (2, 21, "5")):
        await admin.post(f"/tools/doubles/series/{sid}/chapters/{cid}/remediate", data={"keep": keep},
                         headers=H(admin))
    await tapp.tools.drain()
    items = await tapp.tools.doubles.trash_list()
    assert len(items) == 2
    r = await admin.post(f"/tools/doubles/trash/{items[0]['id']}/restore", headers=H(admin))
    assert r.status_code == 200 and Path(items[0]["originalPath"]).exists()
    r = await admin.post(f"/tools/doubles/trash/{items[1]['id']}/purge", headers=H(admin))
    assert r.status_code == 200 and not Path(items[1]["trashPath"]).exists()
    assert "The trash is empty" in r.text
    r = await admin.post(f"/tools/doubles/trash/{items[0]['id']}/restore", headers=H(admin))
    assert r.status_code == 400                                     # not in the trash any more


async def test_process_all_preview_token_apply_and_progress(tapp, admin, viewer):
    await seed_doubles(tapp)
    pre = await admin.post("/tools/doubles/bulk/preview", headers=H(admin))
    assert pre.status_code == 200 and "Process all" in pre.text and "official-new.cbz" in pre.text
    token = re.search(r'name="token" value="([^"]+)"', html.unescape(pre.text)).group(1)
    assert (await admin.post("/tools/doubles/bulk/apply", data={}, headers=H(admin))).status_code == 400
    assert (await admin.post("/tools/doubles/bulk/apply", data={"token": "forged"}, headers=H(admin))).status_code == 400
    # another user cannot use the token
    assert (await viewer.post("/tools/doubles/bulk/apply", data={"token": token}, headers=H(viewer))).status_code == 403
    form = {"token": token, "keep:1:11": "2", "keep:2:21": "5"}      # chapter 1: keep the fan file by choice
    r = await admin.post("/tools/doubles/bulk/apply", data=form, headers=H(admin))
    assert r.status_code == 200 and "dc-bulk" in r.text
    await tapp.tools.doubles.bulk.task
    done = await admin.get("/tools/doubles/bulk/status", headers=H(admin))
    assert "Finished" in done.text and "2 files trashed" in done.text
    assert (tapp.root / "fan-newest.cbz").exists() and not (tapp.root / "official-new.cbz").exists()
    assert "dc-changed" in done.headers["HX-Trigger"]
    assert len(await tapp.tools.doubles.trash_list()) == 2


async def test_scan_now_runs_the_job_and_lists_the_findings(tapp, admin):
    t = tapp
    f = lambda n, i: {"id": n * 10 + i, "filePath": t.file(f"B/ch{n}-{i}.cbz", b"x" * (10 + i)), "bytes": 10 + i, "pages": 2}
    t.kavita.series[1] = {"name": "Berserk", "libraryId": 1, "chapters": [chapter(1, 1, [f(1, 0), f(1, 1)])]}
    r = await admin.post("/tools/doubles/scan", headers=H(admin))
    assert r.status_code == 200 and "every 2s" in r.text and "Looking for doubles" in r.headers["HX-Trigger"]
    await t.tools.drain()
    assert "Berserk" in (await admin.get("/tools/doubles/list", headers=H(admin))).text
    runs = (await admin.get("/api/jobs/runs", auth=("admin", "adminpw"))).json()
    assert runs[0]["job"] == "dc-scan" and runs[0]["status"] == "ok" and runs[0]["details"]["series"] == 1


async def test_scan_finishing_tells_the_list_to_reload(tapp, admin):
    """Regression: 'Check now' found doubles but the list stayed empty until the user reloaded the page."""
    t = tapp
    f = lambda n, i: {"id": n * 10 + i, "filePath": t.file(f"B/ch{n}-{i}.cbz", b"x" * (10 + i)), "bytes": 10 + i, "pages": 2}
    t.kavita.series[1] = {"name": "Berserk", "libraryId": 1, "chapters": [chapter(1, 1, [f(1, 0), f(1, 1)])]}
    r = await admin.post("/tools/doubles/scan", headers=H(admin))
    poll = re.search(r'hx-get="([^"]+)"', html.unescape(r.text)).group(1)
    assert "seen=" in poll and "tries=4" in poll
    await t.tools.drain()                       # the scan is over before the first poll arrives
    done = await admin.get(poll, headers=H(admin))
    assert "dc-changed" in done.headers["HX-Trigger"]
    assert 'hx-trigger="every 20s, dc-changed from:body"' in done.text      # back to idle polling
    # an idle bar that has nothing new stays quiet
    again = await admin.get(re.search(r'hx-get="([^"]+)"', html.unescape(done.text)).group(1), headers=H(admin))
    assert "HX-Trigger" not in again.headers
    # the list fragment refreshes the counter next to the heading
    lst = await admin.get("/tools/doubles/list", headers=H(admin))
    assert 'id="dc-n"' in lst.text and "Berserk" in lst.text


async def test_digest_preview_and_test(tapp, admin):
    await seed_doubles(tapp)
    pre = await admin.get("/tools/doubles/digest/preview", headers=H(admin))
    assert "Weekly double chapters" in pre.text and "First manga" in pre.text
    r = await admin.post("/tools/doubles/digest/test", headers=H(admin))
    assert "no ntfy server" in r.text
    await tapp.app.state.settings_store.set_many({"notify.ntfy_url": "http://ntfy.test"})
    from manga_manager.app.pipeline.notify import OutboxService
    tapp.tools.doubles.outbox._transport = tapp.ntfy.transport
    r = await admin.post("/tools/doubles/digest/test", headers=H(admin))
    assert "Test digest sent" in r.text and tapp.ntfy.received[0]["topic"] == "Double_Chapters"


async def test_missing_page_check_and_ignore(tapp, admin, viewer):
    for sid, name, nums in ((1, "Alpha", (1, 4)), (2, "Done", (1, 2))):
        tapp.kavita.series[sid] = {"name": name, "libraryId": 1, "chapters": [
            {"id": sid * 10 + n, "minNumber": n, "maxNumber": n, "isSpecial": False, "files": []} for n in nums]}
    assert "Not checked yet" in (await viewer.get("/tools/missing")).text
    r = await admin.post("/tools/missing/check", headers=H(admin))
    assert r.status_code == 200 and "Checking Kavita" in r.headers["HX-Trigger"]
    await tapp.tools.drain()
    page = await viewer.get("/tools/missing")
    assert "Alpha" in page.text and "Missing 2–3" in page.text and "Done" not in page.text
    assert "Ignore" not in page.text                                  # viewers cannot ignore
    r = await admin.post("/tools/missing/ignore/1", headers=H(admin))
    assert "Alpha" not in r.text and "0 series with gaps" in r.text and "Show 1 ignored" in r.text
    assert "Stop ignoring" in (await admin.get("/tools/missing?ignored=1")).text
    r = await admin.delete("/tools/missing/ignore/1", headers=H(admin))
    assert "Alpha" in r.text


async def test_cover_proxy_caches_in_the_browser(tapp, admin):
    r = await admin.get("/tools/cover/4")
    assert r.status_code == 200 and r.content == b"\x89PNG-4" and "private" in r.headers["cache-control"]
    again = await admin.get("/tools/cover/4", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


async def test_workflow_page_steps_and_settings(tapp, admin, viewer):
    page = await admin.get("/tools/workflow")
    assert "Look at download folders" in page.text and "Doubles at move time" in page.text and "Regular*" in page.text
    assert "Settle doubles when a manga is moved" in page.text
    form = await admin.get("/tools/workflow/steps/new?anchor=after_run", headers=H(admin))
    assert "Webhook" in form.text and "Skip category" not in form.text      # only the types valid at that anchor
    bad = await admin.post("/tools/workflow/steps", headers=H(admin),
                           data={"type": "webhook", "anchor": "after_run", "webhook.url": "ftp://x"})
    assert bad.status_code == 422 and "must start with http" in bad.text and bad.headers["HX-Retarget"] == "#wf-step-body"
    ok = await admin.post("/tools/workflow/steps", headers=H(admin),
                          data={"type": "command", "anchor": "after_run", "command.command": "echo hi"})
    assert ok.status_code == 200 and "Run command" in ok.text and "mm-saved" in ok.headers["HX-Trigger"]
    (step,) = await tapp.tools.workflow.load_steps()
    assert "Turn off" in ok.text
    off = await admin.post(f"/tools/workflow/steps/{step['id']}/toggle", headers=H(admin))
    assert "Turn on" in off.text
    edit = await admin.get(f"/tools/workflow/steps/{step['id']}/edit", headers=H(admin))
    assert "echo hi" in edit.text
    saved = await admin.post("/tools/workflow/settings", headers=H(admin), data={
        "present:pipeline.settle_seconds": "1", "pipeline.settle_seconds": "45",
        "present:dc.auto_resolve": "1", "dc.auto_resolve": "on"})
    assert saved.status_code == 200 and "quiet for 45s" in saved.text and "Reset to defaults" in saved.text
    assert (await tapp.app.state.settings_store.get("dc.auto_resolve")) is True
    assert (await admin.post("/tools/workflow/settings", headers=H(admin), data={
        "present:pipeline.settle_seconds": "1", "pipeline.settle_seconds": "-4"})).status_code == 400
    reset = await admin.post("/tools/workflow/reset", headers=H(admin))
    assert "quiet for 120s" in reset.text and "Reset to defaults" not in reset.text
    gone = await admin.delete(f"/tools/workflow/steps/{step['id']}", headers=H(admin))
    assert "Run command" not in gone.text
    audit = await viewer.get("/tools/workflow/audit")
    assert "workflow.step_added" in audit.text and "workflow.reset" in audit.text
    ro = await viewer.get("/tools/workflow")
    assert "Reset to defaults" not in ro.text and "+ Skip a category" not in ro.text and "read-only" in ro.text


async def test_tool_settings_show_up_on_the_settings_page(tapp, admin):
    page = await admin.get("/settings")
    assert "Look for doubles every" in page.text and "Settle doubles when a chapter is moved" in page.text
    assert "Check every (hours)" in page.text
    r = await admin.post("/settings", headers=H(admin), data={
        "present:dc.trash_retention_days": "1", "dc.trash_retention_days": "3",
        "present:miss.library_ids": "1", "miss.library_ids": "1, 2"})
    assert r.status_code == 200
    store = tapp.app.state.settings_store
    assert await store.get("dc.trash_retention_days") == 3 and await store.get("miss.library_ids") == ["1", "2"]


async def test_jobs_are_registered_and_the_hooks_are_wired(tapp):
    names = set(tapp.app.state.runner.jobs)
    assert {"dc-scan", "dc-trash", "dc-digest", "missing", "missing-digest", "stale", "backup", "upgrades", "thumbs", "thumbs-trash"} <= names
    hooks = tapp.app.state.pipeline.pipeline.hooks
    assert hooks.skip_category and hooks.after_move and hooks.after_run
    for job in ("dc-trash", "dc-digest"):
        assert isinstance(await tapp.app.state.runner.run(job), int)


async def test_every_tool_tab_is_always_in_the_tab_bar(tapp, admin, viewer):
    """The CBZ editor, Collections and Combine tabs used to depend on a route-table probe and could go missing."""
    expected = ["/tools/doubles", "/tools/missing", "/tools/stale", "/tools/deprecated", "/tools/mangaupdates", "/tools/upgrades", "/tools/covers", "/tools/thumbs", "/tools/media", "/tools/cbz", "/tools/collections",
                "/tools/workflow"]
    for c in (admin, viewer):
        for path in expected:
            page = await c.get(path)
            assert page.status_code == 200, path
            tabs = re.search(r'<nav class="tl-tabs".*?</nav>', page.text, re.S).group(0)
            assert re.findall(r'href="([^"]+)"', tabs) == expected, path
            assert "CBZ tools" in tabs and "Collections" in tabs and "Combine CBZ" not in tabs


async def test_process_all_for_one_series_and_the_dialog_closes_when_done(tapp, admin):
    await seed_doubles(tapp)
    body = await admin.get("/tools/doubles/series/1")
    assert "/tools/doubles/bulk/preview?series_id=1" in body.text      # the per-series button
    pre = await admin.post("/tools/doubles/bulk/preview?series_id=1", headers=H(admin))
    assert pre.status_code == 200 and "First manga" in pre.text and "official-new.cbz" in pre.text
    assert "unofficial.cbz" not in pre.text                              # series 2 is not part of this preview
    assert "Process First manga" in pre.text
    token = re.search(r'name="token" value="([^"]+)"', html.unescape(pre.text)).group(1)
    r = await admin.post("/tools/doubles/bulk/apply", data={"token": token, "keep:1:11": "2"}, headers=H(admin))
    assert r.status_code == 200 and "dc-bulk" in r.text
    await tapp.tools.doubles.bulk.task
    assert (tapp.root / "fan-newest.cbz").exists() and not (tapp.root / "official-new.cbz").exists()
    assert (tapp.root / "unofficial.cbz").exists() and (tapp.root / "newest.cbz").exists()    # series 2 untouched
    done = await admin.get("/tools/doubles/bulk/status", headers=H(admin))
    trigger = json.loads(done.headers["HX-Trigger"])
    assert trigger["mm-saved"] is True and trigger["dc-changed"] is True        # dialog closes, list reloads
    assert "1 file moved to the trash" in trigger["mm-toast"]["message"] and trigger["mm-toast"]["kind"] == "info"
    bad = await admin.post("/tools/doubles/bulk/preview?series_id=abc", headers=H(admin))
    assert bad.status_code == 400


async def test_a_running_bulk_job_keeps_the_dialog_open(tapp, admin):
    await seed_doubles(tapp)
    tapp.tools.doubles.bulk.running = True
    try:
        r = await admin.get("/tools/doubles/bulk/status", headers=H(admin))
    finally:
        tapp.tools.doubles.bulk.running = False
    assert "HX-Trigger" not in r.headers


async def test_every_nav_link_of_the_tool_pages_is_a_registered_reachable_route(tapp, admin, viewer):
    # (the old tab bar probed app.routes for these paths; with included routers that probe finds nothing, which is
    # why the tabs vanished, so reachability is what counts)
    for c in (admin, viewer):
        page = await c.get("/tools/doubles")
        nav = re.search(r'<nav class="tl-tabs".*?</nav>', page.text, re.S).group(0)
        for href in re.findall(r'href="([^"]+)"', nav):
            assert (await c.get(href)).status_code == 200, href


async def test_doubles_preview_shows_each_refusal_reason_and_process_anyway(tapp, admin):
    await seed_doubles(tapp)
    (tapp.root / "newest.cbz").write_bytes(b"x" * 5)            # series 2: the newest copy is 5 of 16 bytes
    pre = await admin.post("/tools/doubles/bulk/preview", headers=H(admin))
    text = html.unescape(pre.text)
    assert "much_smaller" in text and "only 31% of the size" in text and "the minimum is 60%" in text
    assert "Process anyway" in text and 'name="force:2:21"' in text
    assert "Minimum page share" in text
    token = re.search(r'name="token" value="([^"]+)"', text).group(1)
    r = await admin.post("/tools/doubles/bulk/apply", headers=H(admin),
                         data={"token": token, "force:2:21": "1", "forcekeep:2:21": "5"})
    assert r.status_code == 200
    await tapp.tools.doubles.bulk.task
    assert (tapp.root / "newest.cbz").exists() and not (tapp.root / "unofficial.cbz").exists()
    # without the tick the refused chapter stays untouched
    await seed_doubles(tapp)
    (tapp.root / "newest.cbz").write_bytes(b"x" * 5)
    pre = await admin.post("/tools/doubles/bulk/preview", headers=H(admin))
    token = re.search(r'name="token" value="([^"]+)"', html.unescape(pre.text)).group(1)
    await admin.post("/tools/doubles/bulk/apply", headers=H(admin), data={"token": token})
    await tapp.tools.doubles.bulk.task
    assert (tapp.root / "unofficial.cbz").exists()


async def test_series_detail_says_why_process_all_skips_a_chapter_and_recheck_works(tapp, admin):
    await seed_doubles(tapp)
    (tapp.root / "newest.cbz").write_bytes(b"x" * 5)
    body = await admin.get("/tools/doubles/series/2")
    assert "Process all skips this chapter" in body.text and "Recheck" in body.text
    tapp.kavita.series[2]["chapters"] = [chapter(21, 2, [
        {"id": 4, "filePath": "/manga/Regular/unofficial.cbz", "bytes": 16, "pages": 2},
        {"id": 5, "filePath": "/manga/Regular/newest.cbz", "bytes": 5, "pages": 2}])]
    (tapp.root / "unofficial.cbz").unlink()                  # deleted by hand; Kavita still lists it
    r = await admin.post("/tools/doubles/series/2/recheck", headers=H(admin))
    assert r.status_code == 200 and "no doubles any more" in r.text
    assert (1, 2) in tapp.kavita.scans
    assert "1 file deleted from the disk" in json.loads(r.headers["HX-Trigger"])["mm-toast"]["message"]


async def test_pages_render_results(tapp, admin):
    tools = tapp.tools
    await tools.upgrades.kv.set("result", {"checked": "2026-12-19T10:00:00+00:00", "error": None, "dry": False, "tracked": 3,
                                           "sources": ["MangaFire*"], "found": [{"manga_id": 7, "title": "Arelyn", "chapter_id": 9,
                                                                                  "number": 66.0, "redownload": True}]})
    page = await admin.get("/tools/upgrades")
    assert page.status_code == 200 and "Arelyn" in page.text and "Chapter 66" in page.text
    await tools.thumbs.kv.set("result", {"checked": "2026-12-19T10:00:00+00:00", "error": None, "dry": False, "files": 3,
                                         "ignored": 2, "refused": None, "dir": "/t", "moved": 1, "batch": "20261219-100000",
                                         "orphans": [{"id": 5, "name": "5.jpg", "size": 2048}]})
    await tools.thumbs.kv.set("batches", [{"batch": "20261219-100000", "at": "2026-12-19T10:00:00+00:00", "dir": "/t",
                                           "files": ["5.jpg"], "size": 2048, "restored": False}])
    page = await admin.get("/tools/thumbs")
    assert page.status_code == 200 and "5.jpg" in page.text and "Restore" in page.text


async def test_media_tab_renders_even_when_kavita_has_no_answer(tapp, admin):
    r = await admin.get("/tools/media")
    assert r.status_code == 200 and "Media Issues" in r.text and "Automatic repair after a move" in r.text
    assert (await admin.get("/tools/media/list")).status_code == 200
