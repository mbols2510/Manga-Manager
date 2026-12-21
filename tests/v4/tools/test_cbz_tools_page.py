"""CBZ tools page: the Combine series routes and fragments (the mode switcher is tested with the page itself)."""
import asyncio
import re

import pytest
import pytest_asyncio

from ..test_ui import _login
from ..toolkit.conftest import write_cbz
from .test_combine_series import png


@pytest_asyncio.fixture
async def admin(tapp):
    c = await _login(tapp.app, "admin", "adminpw")
    c.headers.update({"X-CSRF-Token": c.csrf, "HX-Request": "true"})
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def viewer(tapp):
    c = await _login(tapp.app, "viewer", "viewerpw")
    c.headers.update({"X-CSRF-Token": c.csrf, "HX-Request": "true"})
    yield c
    await c.aclose()


@pytest.fixture
async def lib_id(tapp):
    return (await tapp.app.state.combine.libraries())[0].id


@pytest.fixture
def lib(tapp, monkeypatch):
    root = tapp.root
    write_cbz(root / "Alpha" / "Alpha - Chapter 1.cbz", "a1")
    write_cbz(root / "Alpha" / "Alpha - Chapter 2.cbz", "a2")
    write_cbz(root / "Beta" / "b one.cbz", "b1", info={"Number": "1"})
    (root / "Beta" / "cover.png").write_bytes(png((9, 9, 9)))
    write_cbz(root / "Mixed" / "m 1.cbz", "m1", info={"Number": "1"})
    (root / "Mixed" / "m.epub").write_bytes(b"x")

    async def all_series(self=None):
        return [{"id": 31, "name": "Alpha (Kavita)", "libraryId": 1, "folderPath": "/manga/Regular/Alpha"},
                {"id": 32, "name": "Beta", "libraryId": 1, "folderPath": "/manga/Regular/Beta"}]
    monkeypatch.setattr(tapp.app.state.combine.kavita, "all_series", all_series)
    return root


def form(lib_id, target="Gamma", pairs=(("Alpha", "1"), ("Beta", "2")), **extra):
    return {"library_id": str(lib_id), "target": target, "rel": [r for r, _ in pairs],
            "volume": [v for _, v in pairs], **extra}


async def test_list_shows_cover_per_series_and_marks_problems(tapp, admin, lib_id, lib):
    r = await admin.get(f"/tools/combine/series/list?library_id={lib_id}")
    assert r.status_code == 200
    assert 'src="/tools/cover/31"' in r.text and 'src="/tools/cover/32"' in r.text
    assert "Alpha (Kavita)" in r.text and "2 chapters" in r.text
    assert "non-CBZ" in r.text.replace("only CBZ can be combined", "non-CBZ") or "EPUB" in r.text
    mixed = r.text.split('value="Mixed"')[1].split("</li>")[0]
    assert "disabled" in mixed and "name=\"volume\"" not in mixed


async def test_list_with_unknown_library_is_empty(admin):
    r = await admin.get("/tools/combine/series/list?library_id=999")
    assert r.status_code == 200 and r.text == ""


async def test_panel_for_admin_and_viewer(admin, viewer):
    a = await admin.get("/tools/combine/series")
    assert a.status_code == 200 and "series-form" in a.text and 'name="target"' in a.text
    v = await viewer.get("/tools/combine/series")
    assert v.status_code == 200 and "series-form" not in v.text and "Only admins" in v.text


async def test_covers_offers_kavita_and_folder_covers(admin, lib_id, lib):
    r = await admin.get(f"/tools/combine/series/covers?library_id={lib_id}&rel=Alpha&rel=Beta")
    assert r.status_code == 200
    assert 'value="kavita:31"' in r.text and 'value="kavita:32"' in r.text and 'value="file:Beta/cover.png"' in r.text
    img = await admin.get(f"/tools/combine/series/cover-file?library_id={lib_id}&path=Beta%2Fcover.png")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    assert (await admin.get(f"/tools/combine/series/cover-file?library_id={lib_id}&path=..%2Fx.png")).status_code == 404


async def test_preview_shows_renames(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/preview", data=form(lib_id, cover_from="file:Beta/cover.png"))
    assert r.status_code == 200
    assert "Gamma Vol 01 Ch 001.cbz" in r.text and "Gamma Vol 02 Ch 001.cbz" in r.text and "Combine 2 series" in r.text
    assert "Cover: existing file cover.png" in r.text


async def test_preview_without_a_cover_blocks_before_the_combine_button(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/preview", data=form(lib_id))
    assert r.status_code == 422 and "Choose a cover" in r.text and "Combine 2 series" not in r.text


async def test_preview_with_an_uploaded_cover_is_ready(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/preview", data=form(lib_id), files={"cover": ("mine.png", png(), "image/png")})
    assert r.status_code == 200 and "Cover: uploaded image mine.png" in r.text and "Combine 2 series" in r.text


async def test_panel_offers_both_ways_to_choose_a_cover(admin, lib_id, lib):
    r = await admin.get("/tools/cbz?mode=series")
    assert "Choose a cover" in r.text and "Or upload an image" in r.text and 'id="series-covers"' in r.text


async def test_preview_duplicate_volume_is_422_with_reason(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/preview", data=form(lib_id, pairs=(("Alpha", "1"), ("Beta", "1"))))
    assert r.status_code == 422 and "Volume 1" in r.text and "Combine 2 series" not in r.text


async def test_preview_mismatched_fields_is_422(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/preview", data={**form(lib_id), "volume": ["1"]})
    assert r.status_code == 422 and "volume" in r.text.lower()


async def test_apply_without_cover_is_400(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/apply", data=form(lib_id))
    assert r.status_code == 400 and "cover" in r.headers["hx-trigger"].lower()
    assert not (lib / "Gamma").exists() and len(list((lib / "Alpha").glob("*.cbz"))) == 2


async def test_apply_as_viewer_is_403(viewer, lib_id, lib):
    r = await viewer.post("/tools/combine/series/apply", data=form(lib_id), files={"cover": ("c.png", png(), "image/png")})
    assert r.status_code == 403
    assert (await viewer.post("/tools/combine/series/preview", data=form(lib_id))).status_code == 403


async def test_apply_with_bad_cover_is_400(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/apply", data=form(lib_id), files={"cover": ("c.png", b"nope", "image/png")})
    assert r.status_code == 400 and not (lib / "Gamma").exists()


async def test_apply_happy_path_with_upload(tapp, admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/apply", data=form(lib_id), files={"cover": ("c.png", png(), "image/png")})
    assert r.status_code == 200 and "combine-progress" in r.text
    await tapp.app.state.combine._task
    new = lib / "Gamma"
    assert sorted(p.name for p in new.glob("*.cbz")) == ["Gamma Vol 01 Ch 001.cbz", "Gamma Vol 01 Ch 002.cbz",
                                                       "Gamma Vol 02 Ch 001.cbz"]
    assert (new / "cover.png").exists() and not list((lib / "Alpha").glob("*.cbz"))
    done = await admin.get("/tools/combine/progress?was=1")
    assert "3 chapters" in done.text and "combine-changed" in done.headers["hx-trigger"]


async def test_apply_with_existing_cover_pick(tapp, admin, lib_id, lib):
    data = form(lib_id, cover_from="file:Beta/cover.png")
    r = await admin.post("/tools/combine/series/apply", data=data)
    assert r.status_code == 200
    await tapp.app.state.combine._task
    assert (lib / "Gamma" / "cover.png").read_bytes() == png((9, 9, 9))


async def test_apply_cover_from_unpicked_series_is_400(admin, lib_id, lib):
    data = form(lib_id, cover_from="file:Mixed/m.png")
    assert (await admin.post("/tools/combine/series/apply", data=data)).status_code == 400
    bad = form(lib_id, cover_from="kavita:999")
    assert (await admin.post("/tools/combine/series/apply", data=bad)).status_code == 400


async def test_apply_blocked_plan_is_400(admin, lib_id, lib):
    r = await admin.post("/tools/combine/series/apply", data=form(lib_id, target="Alpha"),
                         files={"cover": ("c.png", png(), "image/png")})
    assert r.status_code == 400 and "already exists" in r.headers["hx-trigger"]


async def test_covers_and_cards_boxes_swap_into_themselves(admin, lib_id, lib):
    """The form targets #series-plan; a child that inherited it dropped the covers into the result area (4.4.4)."""
    html = (await admin.get("/tools/cbz?mode=series")).text
    for box in ("series-covers", "series-cards"):
        tag = re.search(r'<div id="%s"[^>]*>' % box, html).group(0)
        assert 'hx-target="this"' in tag, tag
