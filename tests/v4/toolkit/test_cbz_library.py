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
    assert r.status_code == 200 and "Save back to library" in r.text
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


async def test_save_back_replaces_and_trashes_the_old_file(tapp, ui, library):
    d = seed(library)
    await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "My Series", "files": ["My Series 002.cbz"]})
    fid = tapp.state.cbz.list()[0]["id"]
    assert (await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Fixed"})).status_code == 204
    original = (d / "My Series 002.cbz").read_bytes()
    r = await ui.post(f"/tools/cbz/f/{fid}/save-back")
    assert r.status_code == 204, r.text
    assert ci.read_info(str(d / "My Series 002.cbz"))["fields"]["Series"] == "Fixed"
    trashed = list((Path(tapp.state.settings.data_dir) / "trash").rglob("*.cbz"))
    assert len(trashed) == 1 and trashed[0].read_bytes() == original
    assert not list(d.glob(".*mmtmp"))
    assert (await ui.post(f"/tools/cbz/f/{fid}/save-back")).status_code == 204     # a second save works too


async def test_save_back_refused_when_library_file_changed_or_not_from_library(tapp, ui, library):
    d = seed(library)
    await ui.post("/tools/cbz/library/add", data={"library_id": library.id, "rel": "My Series", "files": ["My Series 001.cbz"]})
    fid = tapp.state.cbz.list()[0]["id"]
    write_cbz(d / "My Series 001.cbz", "changed", pages=5)
    r = await ui.post(f"/tools/cbz/f/{fid}/save-back")
    assert r.status_code == 409
    up = await ui.post("/tools/cbz/upload", files=[("files", ("up.cbz", (d / "My Series 002.cbz").read_bytes(), "application/zip"))])
    other = [f for f in tapp.state.cbz.list() if f["name"] == "up.cbz"][0]["id"]
    assert (await ui.post(f"/tools/cbz/f/{other}/save-back")).status_code == 400


async def test_new_pages_render(ui, viewer):
    r = await ui.get("/tools/stale")
    assert r.status_code == 200 and "Stale manga" in r.text and ">Stale<" in r.text
    assert (await viewer.get("/tools/stale")).status_code == 200
    bk = await ui.get("/settings/backups")
    assert bk.status_code == 200 and "Scheduled backups" in bk.text
    st = await ui.get("/settings")
    assert "Scheduled backup" in st.text and "Stale manga" in st.text and "weekly missing-chapters digest" in st.text
