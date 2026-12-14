"""CBZ editor (ported from tests/test_cbz.py): upload, ComicInfo edit, bulk operations, untrusted archives."""
import io
import zipfile

import pytest

from manga_manager.app.tools import archive as ci
from manga_manager.app.tools.cbz import CbzStore, plan_bulk

from .conftest import cbz_bytes

make_cbz = cbz_bytes


async def upload(c, *items):
    return await c.post("/tools/cbz/upload", files=[("files", (n, io.BytesIO(b), "application/zip")) for n, b in items])


def scratch(app):
    return app.state.cbz.scratch


def listed(app):
    return app.state.cbz.list()


def read_xml(app, fid) -> dict:
    return ci.read_info(str(next((scratch(app) / fid).glob("*"))))["fields"]


async def test_pages_render(ui, viewer):
    r = await ui.get("/tools/cbz")
    assert r.status_code == 200 and "CBZ editor" in r.text and 'name="files"' in r.text
    v = await viewer.get("/tools/cbz")
    assert v.status_code == 200 and 'name="files"' not in v.text      # viewers cannot upload


async def test_upload_list_edit_download(tapp, ui):
    r = await upload(ui, ("Series 2.cbz", make_cbz({"Series": "Old"})), ("Series 10.cbz", make_cbz()))
    assert r.status_code == 200 and "Series 2.cbz" in r.text
    files = listed(tapp)
    assert [f["name"] for f in files] == ["Series 2.cbz", "Series 10.cbz"]      # natural order
    fid = files[0]["id"]
    assert files[0]["fields"]["Series"] == "Old" and files[1]["has_info"] is False

    form = (await ui.get(f"/tools/cbz/f/{fid}")).text
    assert 'name="f_Series"' in form and "Old" in form
    r = await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "New & <Improved>", "f_Number": "3"})
    assert r.status_code == 204
    assert read_xml(tapp, fid) == {"Series": "New & <Improved>", "Number": "3"}

    dl = await ui.get(f"/tools/cbz/f/{fid}/download")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as z:
        assert sorted(z.namelist()) == ["001.png", "002.png", "ComicInfo.xml"]
        assert z.read("001.png") == b"\x89PNG-fake" and b"&amp;" in z.read("ComicInfo.xml")
    z = await ui.post("/tools/cbz/download", data={"ids": [f["id"] for f in files], "csrf": ui.csrf})
    with zipfile.ZipFile(io.BytesIO(z.content)) as zz:
        assert len(zz.namelist()) == 2


async def test_clearing_field(tapp, ui):
    await upload(ui, ("a.cbz", make_cbz({"Series": "X", "Title": "T"})))
    fid = listed(tapp)[0]["id"]
    assert (await ui.post(f"/tools/cbz/f/{fid}", data={"f_Title": ""})).status_code == 204
    assert read_xml(tapp, fid) == {"Series": "X"}


async def test_bulk_preview_and_apply(tapp, ui):
    await upload(ui, *[(f"Ch {i}.cbz", make_cbz({"Title": f"Vol. {i}"})) for i in (1, 2, 10)])
    ids = [f["id"] for f in listed(tapp)]
    data = {"ids": ids,
            "op-0-type": "set", "op-0-field": "Series", "op-0-value": "Demo",
            "op-1-type": "number", "op-1-field": "Number", "op-1-start": "1", "op-1-step": "1", "op-1-pad": "2",
            "op-2-type": "regex", "op-2-field": "Title", "op-2-find": r"^Vol\.\s*", "op-2-replace": "Volume "}
    prev = await ui.post("/tools/cbz/bulk/preview", data=data)
    assert prev.status_code == 200 and "Demo" in prev.text and "Volume 10" in prev.text
    assert read_xml(tapp, ids[0]) == {"Title": "Vol. 1"}                  # a preview changes nothing
    assert (await ui.post("/tools/cbz/bulk/apply", data=data)).status_code == 204
    by_name = {f["name"]: f["fields"] for f in listed(tapp)}
    assert by_name["Ch 1.cbz"] == {"Title": "Volume 1", "Series": "Demo", "Number": "01"}
    assert by_name["Ch 10.cbz"]["Number"] == "03" and by_name["Ch 10.cbz"]["Title"] == "Volume 10"


@pytest.mark.parametrize("op", [
    {"type": "set", "field": "Nope", "value": "x"},
    {"type": "bogus", "field": "Series"},
    {"type": "regex", "field": "Series", "find": "("},
    {"type": "regex", "field": "Series", "find": ""},
    {"type": "number", "field": "Number", "start": "abc"},
    {"type": "number", "field": "Number", "pad": 99},
])
def test_bulk_rejects_bad_ops(op):
    from manga_manager.app.tools.cbz import CbzError
    with pytest.raises(CbzError):
        plan_bulk([{"id": "a", "name": "a", "fields": {"Series": "X"}}], [op])


async def test_bulk_http_errors_and_viewer(tapp, ui, viewer):
    await upload(ui, ("a.cbz", make_cbz({"Series": "X"})))
    fid = listed(tapp)[0]["id"]
    r = await ui.post("/tools/cbz/bulk/preview", data={"ids": fid, "op-0-type": "regex", "op-0-field": "Series",
                                                       "op-0-find": "("})
    assert r.status_code == 422 and "Invalid regex" in r.text
    assert (await ui.post("/tools/cbz/bulk/apply", data={"ids": fid})).status_code == 400   # no operations
    assert (await viewer.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Z"})).status_code == 403
    assert (await viewer.post("/tools/cbz/upload", files=[("files", ("a.cbz", make_cbz()))])).status_code == 403
    assert (await viewer.delete(f"/tools/cbz/f/{fid}")).status_code == 403
    assert (await viewer.get(f"/tools/cbz/f/{fid}/download")).status_code == 200       # viewers may download


async def test_writes_need_csrf(tapp, ui):
    await upload(ui, ("a.cbz", make_cbz()))
    fid = listed(tapp)[0]["id"]
    ui.headers.pop("X-CSRF-Token")
    assert (await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Z"})).status_code == 403


async def test_rejects_non_zip_and_traversal(tapp, ui):
    r = await upload(ui, ("bad.cbz", b"not a zip"))
    assert "Not a valid CBZ/zip file" in r.text
    slip = make_cbz({"Series": "x"}, extra={"../../evil.txt": b"x"})
    assert "Unsafe path" in (await upload(ui, ("slip.cbz", slip))).text
    assert listed(tapp) == []


@pytest.mark.parametrize("name", ["/abs", "../x", "a/../../b", "C:/x", "a\\..\\b", ""])
def test_unsafe_name_detection(name):
    assert ci.unsafe_name(name)


def test_safe_names_allowed():
    assert not ci.unsafe_name("dir/001.png") and not ci.unsafe_name("..hidden.png")


async def test_filename_sanitised(tapp, ui):
    await upload(ui, ("../../etc/pass<wd>.cbz", make_cbz()))
    f = listed(tapp)[0]
    assert f["name"] == "pass_wd_.cbz" and (scratch(tapp) / f["id"] / "pass_wd_.cbz").exists()


async def test_xml_entities_rejected(tapp, ui):
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(make_cbz())) as zin, zipfile.ZipFile(buf, "w") as z:
        for i in zin.infolist():
            z.writestr(i, zin.read(i))
        z.writestr("ComicInfo.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
                                    '<ComicInfo><Title>&a;</Title></ComicInfo>')
    await upload(ui, ("e.cbz", buf.getvalue()))
    f = listed(tapp)[0]
    assert f["error"] and "invalid" in f["error"]
    r = await ui.post("/tools/cbz/bulk/apply", data={"ids": f["id"], "op-0-type": "set", "op-0-field": "Series",
                                                     "op-0-value": "x"})
    assert r.status_code == 422 and "invalid files" in r.text        # invalid files cannot be bulk edited


def test_zip_bomb_guards(monkeypatch):
    monkeypatch.setattr(ci, "MAX_UNCOMPRESSED_BYTES", 10)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.png", b"x" * 100)
    with zipfile.ZipFile(buf) as zf, pytest.raises(ci.UnsafeArchive):
        ci.check_archive(zf)


def test_too_many_entries(monkeypatch):
    monkeypatch.setattr(ci, "MAX_ENTRIES", 3)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i in range(5):
            z.writestr(f"{i}.png", b"x")
    with zipfile.ZipFile(buf) as zf, pytest.raises(ci.UnsafeArchive, match="too many"):
        ci.check_archive(zf)


def test_duplicate_and_encrypted_entries_refused(tmp_path):
    import warnings
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("a.png", b"1")
            z.writestr("a.png", b"2")
    with zipfile.ZipFile(buf) as zf, pytest.raises(ci.UnsafeArchive, match="more than once"):
        ci.check_archive(zf)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.png", b"1")
    raw = bytearray(buf.getvalue())
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):   # set the "encrypted" general-purpose flag in both headers
        off = raw.find(sig)
        raw[off + (6 if sig == b"PK\x03\x04" else 8)] |= 1
    with zipfile.ZipFile(io.BytesIO(bytes(raw))) as zf, pytest.raises(ci.UnsafeArchive, match="encrypted"):
        ci.check_archive(zf)


def test_oversized_comicinfo_rejected(tmp_path):
    p = tmp_path / "big.cbz"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("ComicInfo.xml", "<ComicInfo>" + "a" * (ci.MAX_COMICINFO_BYTES + 10) + "</ComicInfo>")
    assert "unreasonably large" in ci.read_info(str(p))["error"]


async def test_upload_limit(tapp, ui):
    await tapp.state.settings_store.set_many({"cbz.max_upload_mb": 1})
    big = make_cbz(extra={"big.bin": b"\0" * (3 * 1024 * 1024)})
    r = await upload(ui, ("big.cbz", big))
    assert r.status_code == 413 or "upload limit" in r.text
    assert listed(tapp) == []


async def test_unknown_and_bad_ids(ui):
    assert (await ui.get("/tools/cbz/f/nothex/download")).status_code == 404
    assert (await ui.get("/tools/cbz/f/" + "0" * 32 + "/download")).status_code == 404
    assert (await ui.delete("/tools/cbz/f/..%2Fx")).status_code in (404, 405)


async def test_remove_one_selected_and_all(tapp, ui):
    await upload(ui, ("a.cbz", make_cbz()), ("b.cbz", make_cbz()), ("c.cbz", make_cbz()))
    a, b, c = (f["id"] for f in listed(tapp))
    assert (await ui.delete(f"/tools/cbz/f/{a}")).status_code == 204
    assert (await ui.post("/tools/cbz/remove", data={"ids": [b]})).status_code == 204
    assert [f["id"] for f in listed(tapp)] == [c]
    assert (await ui.post("/tools/cbz/remove", data={"all": "1"})).status_code == 204
    assert listed(tapp) == []


async def test_original_entries_preserved_on_rewrite(tapp, ui):
    await upload(ui, ("a.cbz", make_cbz({"Series": "X"}, extra={"sub/p3.png": b"3"})))
    fid = listed(tapp)[0]["id"]
    await ui.post(f"/tools/cbz/f/{fid}", data={"f_Series": "Y"})
    with zipfile.ZipFile(next((scratch(tapp) / fid).glob("*"))) as z:
        assert z.testzip() is None and z.read("sub/p3.png") == b"3"


def test_scratch_is_wiped_on_first_use(tmp_path):
    (tmp_path / "s" / "deadbeef").mkdir(parents=True)
    (tmp_path / "s" / "deadbeef" / "x.cbz").write_bytes(b"x")
    store = CbzStore(tmp_path / "s")
    assert store.list() == [] and not (tmp_path / "s" / "deadbeef").exists()
