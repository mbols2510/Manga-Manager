"""Combine CBZ pages: preview, one-click approve per group, approve all, manual selection, admin-only writes."""
from pathlib import Path

from .conftest import read_pages, write_cbz
from .test_combine_merge import seed


async def finish(app):
    task = app.state.combine._task
    if task:
        await task


async def test_page_and_tabs(ui, viewer):
    old = await ui.get("/tools/combine", follow_redirects=False)
    assert old.status_code == 307 and old.headers["location"] == "/tools/cbz?mode=parts"
    r = await ui.get("/tools/cbz?mode=parts")
    assert r.status_code == 200 and "Combine parts" in r.text and "Scan libraries" in r.text
    assert all(h in r.text for h in ("mode=series", "mode=edit", "/tools/collections"))   # mode switcher and tab bar
    assert 'href="/tools/combine"' not in r.text
    v = await viewer.get("/tools/cbz?mode=parts")
    assert v.status_code == 200 and "Scan libraries" not in v.text and "Manual merge" not in v.text
    s = await ui.get("/tools/cbz?mode=series")
    assert s.status_code == 200 and "Combine series" in s.text and "series-panel" in s.text


async def test_scan_shows_preview(tapp, ui, library):
    seed(library.root)
    r = await ui.post("/tools/combine/scan")
    assert r.status_code == 200
    t = r.text
    assert "Series A - Chapter 1.1.cbz" in t and "Series A - Chapter 1.2.cbz" in t
    assert "Series A - Chapter 1.cbz" in t and "3 pages" in t and "2 pages" in t
    assert "5 pages, ComicInfo Number 1, PageCount 5" in t and "Combine 2 parts" in t and "Ready" in t
    assert "1 found, 1 ready" in t


async def test_blocked_group_has_reason_and_no_approve(tapp, ui, library):
    f = library.root / "S"
    write_cbz(f / "S - Chapter 1.1.cbz", "a")
    write_cbz(f / "S - Chapter 1.3.cbz", "b")
    t = (await ui.post("/tools/combine/scan")).text
    assert "Merge blocked" in t and "missing 2" in t and "hx-post=\"/tools/combine/approve\"" not in t.replace(
        'hx-post="/tools/combine/approve" hx-vals=\'{"all"', "")
    gid = tapp.state.combine.listing()[0].id
    r = await ui.post("/tools/combine/approve", data={"ids": gid})
    await finish(tapp)
    assert (f / "S - Chapter 1.1.cbz").exists() and not (f / "S - Chapter 1.cbz").exists()


async def test_one_click_approve(tapp, ui, library, fake_kavita):
    f = seed(library.root)
    await ui.post("/tools/combine/scan")
    gid = tapp.state.combine.listing()[0].id
    r = await ui.post("/tools/combine/approve", data={"ids": gid})
    assert r.status_code == 200 and "combine-progress" in r.text
    await finish(tapp)
    assert [d for _, d in read_pages(f / "Series A - Chapter 1.cbz")][:2] == [b"p1-p1", b"p1-p2"]
    assert not (f / "Series A - Chapter 1.1.cbz").exists()
    done = await ui.get("/tools/combine/progress?was=1")
    assert "1 of 1 merged" in done.text and "combine-changed" in done.headers["hx-trigger"]
    page = await ui.get("/tools/combine/groups")
    assert "Combined" in page.text and "5 pages in Series A - Chapter 1.cbz" in page.text
    assert fake_kavita.scans()


async def test_approve_all_skips_blocked(tapp, ui, library):
    seed(library.root, "A")
    seed(library.root, "B")
    bad = library.root / "C"
    write_cbz(bad / "C 1.1.cbz", "x")
    write_cbz(bad / "C 1.4.cbz", "y")
    await ui.post("/tools/combine/scan")
    r = await ui.post("/tools/combine/approve", data={"all": "1"})
    assert r.status_code == 200
    await finish(tapp)
    assert (library.root / "A" / "A - Chapter 1.cbz").exists() and (library.root / "B" / "B - Chapter 1.cbz").exists()
    assert (bad / "C 1.1.cbz").exists()


async def test_approve_all_with_nothing_ready(ui):
    r = await ui.post("/tools/combine/approve", data={"all": "1"})
    assert r.status_code == 400


async def test_approve_unknown_group(ui):
    assert (await ui.post("/tools/combine/approve", data={"ids": "deadbeef"})).status_code == 400


async def test_viewer_cannot_scan_or_approve(tapp, viewer, ui, library):
    seed(library.root)
    await ui.post("/tools/combine/scan")
    gid = tapp.state.combine.listing()[0].id
    assert (await viewer.post("/tools/combine/scan")).status_code == 403
    assert (await viewer.post("/tools/combine/approve", data={"ids": gid})).status_code == 403
    assert (await viewer.post("/tools/combine/manual/preview", data={"library_id": "1"})).status_code == 403
    assert (await viewer.get("/tools/combine/groups")).status_code == 200      # looking is fine
    assert (library.root / "Series A" / "Series A - Chapter 1.1.cbz").exists()


async def test_approve_needs_csrf(tapp, ui, library):
    seed(library.root)
    await ui.post("/tools/combine/scan")
    gid = tapp.state.combine.listing()[0].id
    ui.headers.pop("X-CSRF-Token")
    assert (await ui.post("/tools/combine/approve", data={"ids": gid})).status_code == 403


async def test_second_approve_while_running_is_refused(tapp, ui, library):
    seed(library.root)
    await ui.post("/tools/combine/scan")
    gid = tapp.state.combine.listing()[0].id
    await tapp.state.combine.lock.acquire()
    try:
        assert (await ui.post("/tools/combine/approve", data={"ids": gid})).status_code == 409
    finally:
        tapp.state.combine.lock.release()


async def test_manual_flow(tapp, ui, library):
    f = library.root / "Odd"
    write_cbz(f / "a.cbz", "a")
    write_cbz(f / "b.cbz", "b")
    assert "Odd" in (await ui.get(f"/tools/combine/manual/folders?library_id={library.id}")).text
    files = await ui.get(f"/tools/combine/manual/files?library_id={library.id}&rel=Odd")
    assert "a.cbz" in files.text and "b.cbz" in files.text
    prev = await ui.post("/tools/combine/manual/preview", data={
        "library_id": library.id, "rel": "Odd", "files": ["b.cbz", "a.cbz"], "dest": "Odd 9.cbz", "number": "9"})
    assert prev.status_code == 200 and "Picked by hand" in prev.text and "Odd 9.cbz" in prev.text
    gid = tapp.state.combine.listing()[0].id
    alternate = await ui.post("/tools/combine/manual/preview", data={
        "library_id": library.id, "rel": "Odd", "files": ["b.cbz", "a.cbz"], "dest": "Odd 9.cbz", "number": "10"})
    assert alternate.status_code == 200 and gid not in alternate.text
    assert tapp.state.combine.groups[gid].number == "9"
    assert gid not in (await ui.get("/tools/combine/groups")).text
    assert (await ui.post("/tools/combine/approve", data={"all": "1"})).status_code == 400
    assert (f / "a.cbz").exists() and (f / "b.cbz").exists()
    await ui.post("/tools/combine/approve", data={"ids": gid})
    await finish(tapp)
    assert [data for _, data in read_pages(f / "Odd 9.cbz")] == [b"b-p1", b"b-p2", b"a-p1", b"a-p2"]
    assert not (f / "a.cbz").exists() and not (f / "b.cbz").exists()


async def test_manual_errors_are_shown(ui, library):
    r = await ui.post("/tools/combine/manual/preview", data={"library_id": library.id, "rel": "../x", "files": ["a.cbz", "b.cbz"]})
    assert r.status_code == 422 and "Not a folder" in r.text
    r = await ui.get(f"/tools/combine/manual/files?library_id={library.id}&rel=../..")
    assert r.status_code == 400
