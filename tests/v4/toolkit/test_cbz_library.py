"""CBZ editor: pick files from a library folder (like Combine) and save the edited copy back."""
from pathlib import Path

from manga_manager.app.tools import archive as ci

from .conftest import write_cbz


def seed(library):
    d = library.root / "My Series"
    write_cbz(d / "My Series 001.cbz", "a", info={"Series": "My Series", "Number": "1"})
    write_cbz(d / "My Series 002.cbz", "b")
    return d


async def test_picker_lists_and_copies_without_touching_the_library(tapp, ui, library):
    d = seed(library)
    before = (d / "My Series 001.cbz").read_bytes()
    page = await ui.get("/tools/cbz")
    assert "Or pick from a library" in page.text and "Regular" in page.text
    assert "My Series" in (await ui.get(f"/tools/cbz/library/folders?library_id={library.id}")).text
    files = await ui.get(f"/tools/cbz/library/files?library_id={library.id}&rel=My Series")
    assert "My Series 001.cbz" in files.text and "My Series 002.cbz" in files.text
    r = await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "My Series",
                                                      "files": ["My Series 001.cbz", "My Series 002.cbz"]})
    assert r.status_code == 200 and "Save to library" not in r.text   # nothing to save yet
    assert len(tapp.state.cbz.list()) == 2
    assert (d / "My Series 001.cbz").read_bytes() == before


async def test_picker_refuses_escapes_and_viewers(tapp, ui, viewer, library):
    seed(library)
    bad = await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "../..", "files": ["x.cbz"]})
    assert bad.status_code == 400
    odd = await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "My Series",
                                                        "files": ["../evil.cbz"]})
    assert "Not a .cbz file" in odd.text and not tapp.state.cbz.list()
    assert (await viewer.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "x",
                                                              "files": ["a.cbz"]})).status_code == 403


async def pick(ui, library, *names):
    await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "My Series", "files": list(names)})


def trashed_files(tapp):
    return list((Path(tapp.state.settings.data_dir) / "trash").rglob("*.cbz"))


def series(path):
    return ci.read_info(str(path))["fields"].get("Series")


async def test_single_edit_writes_into_the_library_and_trashes_the_old_file(tapp, ui, library):
    d = seed(library)
    original = (d / "My Series 002.cbz").read_bytes()
    await pick(ui, library, "My Series 002.cbz")
    fid = tapp.state.cbz.list()[0]["id"]
    r = await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Fixed"})
    assert r.status_code == 204 and "Saved to" in r.headers["HX-Trigger"]
    assert series(d / "My Series 002.cbz") == "Fixed" and not tapp.state.cbz.list()[0]["dirty"]
    (old,) = trashed_files(tapp)
    assert old.read_bytes() == original and not list(d.glob(".*mmtmp"))
    await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Again"})      # a second save works too
    assert series(d / "My Series 002.cbz") == "Again"


async def test_bulk_apply_writes_every_library_file(tapp, ui, library):
    d = seed(library)
    await pick(ui, library, "My Series 001.cbz", "My Series 002.cbz")
    ids = [f["id"] for f in tapp.state.cbz.list()]
    r = await ui.post("/tools/cbz/bulk/apply", data={"ids": ids, "op-0-type": "set", "op-0-field": "Series",
                                                     "op-0-value": "Bulk"})
    assert r.status_code == 204, r.text
    assert [series(d / f"My Series 00{n}.cbz") for n in (1, 2)] == ["Bulk", "Bulk"]
    assert len(trashed_files(tapp)) == 2


async def test_changed_library_file_is_not_overwritten(tapp, ui, library):
    d = seed(library)
    await pick(ui, library, "My Series 001.cbz")
    fid = tapp.state.cbz.list()[0]["id"]
    write_cbz(d / "My Series 001.cbz", "changed", pages=5)
    before = (d / "My Series 001.cbz").read_bytes()
    r = await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Mine"})
    assert r.status_code == 204 and "changed in the library" in r.headers["HX-Trigger"]
    assert (d / "My Series 001.cbz").read_bytes() == before and tapp.state.cbz.list()[0]["dirty"]
    assert "Save to library" in (await ui.get("/tools/cbz/list")).text
    assert (await ui.post(f"/tools/cbz/f/{fid}/save-back")).status_code == 409


async def test_nothing_is_written_while_the_pipeline_runs(tapp, ui, library):
    d = seed(library)
    before = (d / "My Series 001.cbz").read_bytes()
    await pick(ui, library, "My Series 001.cbz")
    fid = tapp.state.cbz.list()[0]["id"]
    async with tapp.state.runner.lock_for("pipeline"):
        r = await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Mine"})
    assert "pipeline is running" in r.headers["HX-Trigger"] and (d / "My Series 001.cbz").read_bytes() == before
    assert (await ui.post(f"/tools/cbz/f/{fid}/save-back")).status_code == 204
    assert series(d / "My Series 001.cbz") == "Mine"


async def test_restore_swaps_the_original_back(tapp, ui, library):
    d = seed(library)
    original = (d / "My Series 002.cbz").read_bytes()
    await pick(ui, library, "My Series 002.cbz")
    await ui.post(f"/tools/cbz/f/{tapp.state.cbz.list()[0]['id']}", data={"f_Series": "Fixed"})
    doubles = tapp.state.tools.doubles
    (item,) = await doubles.trash_list()
    await doubles.restore_trash(item["id"])
    assert (d / "My Series 002.cbz").read_bytes() == original
    (kept,) = await doubles.trash_list()            # the edited copy is now the one in the trash
    assert series(Path(kept["trashPath"])) == "Fixed"


async def test_a_page_load_empties_the_editor_but_the_list_refresh_does_not(tapp, ui, viewer, library):
    seed(library)
    await pick(ui, library, "My Series 001.cbz")
    await ui.get("/tools/cbz/list")
    await viewer.get("/tools/cbz")                  # a read-only visitor changes nothing
    assert len(tapp.state.cbz.list()) == 1
    assert "My Series 001.cbz" not in (await ui.get("/tools/cbz", headers={"HX-Request": "false"})).text.split('id="cbz-list"')[1]
    assert not tapp.state.cbz.list()


async def test_upload_edits_stay_dirty_until_downloaded(tapp, ui, library):
    d = seed(library)
    await ui.post("/tools/cbz/upload", files=[("files", ("up.cbz", (d / "My Series 002.cbz").read_bytes(), "application/zip"))])
    fid = tapp.state.cbz.list()[0]["id"]
    await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Up"})
    assert tapp.state.cbz.list()[0]["dirty"]
    await ui.get(f"/tools/cbz/f/{fid}/download")
    assert not tapp.state.cbz.list()[0]["dirty"]
    assert (await ui.post(f"/tools/cbz/f/{fid}/save-back")).status_code == 400


async def test_new_pages_render(ui, viewer):
    r = await ui.get("/tools/stale")
    assert r.status_code == 200 and "Stale manga" in r.text and ">Stale<" in r.text
    assert (await viewer.get("/tools/stale")).status_code == 200
    bk = await ui.get("/settings/backups")
    assert bk.status_code == 200 and "Scheduled backups" in bk.text
    st = await ui.get("/settings")
    assert "Scheduled backup" in st.text and "Stale manga" in st.text and "weekly missing-chapters digest" in st.text


async def test_a_reload_during_an_apply_keeps_the_staged_files(tapp, ui, library):
    seed(library)
    await pick(ui, library, "My Series 001.cbz")
    tapp.state.cbz_applying = 1
    await ui.get("/tools/cbz", headers={"HX-Request": "false"})
    assert len(tapp.state.cbz.list()) == 1
    tapp.state.cbz_applying = 0
