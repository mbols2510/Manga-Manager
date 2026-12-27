"""Tools > Covers: everyone reads, admins change links."""
from manga_manager.app.tools.covers import load_links

from ..test_ui import H, _login
from .test_pages import admin, viewer  # noqa: F401 - fixtures

SUWA = [{"id": 8, "title": "Berserk", "source": {"displayName": "MangaDex"}, "categories": {"nodes": []}}]


def fake_library(tapp):
    covers = tapp.tools.covers
    tapp.kavita.series[3] = {"name": "Berserk", "libraryId": 1, "chapters": []}

    async def library():
        return [{"id": 8, "title": "Berserk", "source": "MangaDex", "categories": [], "thumbnail_url": None}]
    covers.suwayomi = type("S", (), {"library": staticmethod(library)})()


async def test_page_lists_series_and_the_tab(tapp, admin, viewer):
    fake_library(tapp)
    for client in (admin, viewer):
        page = await client.get("/tools/covers")
        assert page.status_code == 200 and "Berserk" in page.text and 'href="/tools/covers"' in page.text
    assert "Unhook" not in (await viewer.get("/tools/covers")).text


async def test_link_unhook_automatic_and_monthly(tapp, admin):
    fake_library(tapp)
    sm = tapp.app.state.sessionmaker
    r = await admin.post("/tools/covers/3/link", data={"manga": "Berserk - MangaDex #8"}, headers=H(admin))
    assert r.status_code == 200 and (await load_links(sm))[3]["manga_id"] == 8
    await admin.post("/tools/covers/3/unhook", headers=H(admin))
    assert (await load_links(sm))[3]["unhooked"]
    await admin.post("/tools/covers/3/auto", headers=H(admin))
    link = (await load_links(sm))[3]
    assert not link["unhooked"] and link["manga_id"] is None
    await admin.post("/tools/covers/3/monthly", data={"on": "on"}, headers=H(admin))
    assert (await load_links(sm))[3]["monthly"]
    bad = await admin.post("/tools/covers/3/link", data={"manga": "nonsense"}, headers=H(admin))
    assert "Pick a manga from the list" in bad.headers["HX-Trigger"]


async def test_viewer_cannot_change(tapp, viewer):
    for action in ("3/link", "3/unhook", "3/auto", "3/monthly", "3/set", "run"):
        r = await viewer.post(f"/tools/covers/{action}", headers=H(viewer))
        assert r.status_code == 403, action


async def test_jobs_are_registered(tapp):
    assert {"covers", "covers-now"} <= set(tapp.app.state.runner.jobs)


def fake_mangas(tapp, mangas, fail=False):
    covers = tapp.tools.covers
    tapp.kavita.series[3] = {"name": "Berserk", "libraryId": 1, "chapters": []}

    async def library():
        if fail:
            raise RuntimeError("Suwayomi did not answer")
        return mangas
    covers.suwayomi = type("S", (), {"library": staticmethod(library)})()


SHELF = [
    {"id": 8, "title": "Berserk", "source": "MangaDex", "categories": [], "thumbnail_url": None},
    {"id": 9, "title": "Berserk Deluxe", "source": "Other", "categories": [], "thumbnail_url": None},
    {"id": 10, "title": "Vagabond", "source": "MangaDex", "categories": [], "thumbnail_url": None},
]


async def test_search_matches_every_word_in_title_or_source(tapp, admin):
    fake_mangas(tapp, SHELF)
    r = await admin.get("/tools/covers/3/search", params={"manga": "BERSERK mangadex"})
    assert r.status_code == 200
    assert 'hx-post="/tools/covers/3/link"' in r.text and "/thumb/8.png" in r.text
    assert "Berserk - MangaDex #8" in r.text
    assert "/thumb/9.png" not in r.text and "/thumb/10.png" not in r.text


async def test_search_returns_at_most_fifteen(tapp, admin):
    fake_mangas(tapp, [{**SHELF[0], "id": i} for i in range(1, 30)])
    r = await admin.get("/tools/covers/3/search", params={"manga": "berserk"})
    assert r.text.count('hx-post="/tools/covers/3/link"') == 15


async def test_empty_query_returns_no_buttons(tapp, admin):
    fake_mangas(tapp, SHELF)
    for params in ({"manga": ""}, {}, {"manga": "   "}):
        r = await admin.get("/tools/covers/3/search", params=params)
        assert r.status_code == 200 and "/link" not in r.text and "No manga match" not in r.text


async def test_query_without_match_says_so(tapp, admin):
    fake_mangas(tapp, SHELF)
    r = await admin.get("/tools/covers/3/search", params={"manga": "nothing like this"})
    assert "No manga match" in r.text and "/link" not in r.text


async def test_search_says_when_suwayomi_is_down(tapp, admin):
    fake_mangas(tapp, SHELF, fail=True)
    r = await admin.get("/tools/covers/3/search", params={"manga": "berserk"})
    assert r.status_code == 200 and "Could not reach Suwayomi" in r.text


async def test_picker_and_search_are_admin_only(tapp, admin, viewer):
    fake_mangas(tapp, SHELF)
    picker = await admin.get("/tools/covers/3/picker")
    assert picker.status_code == 200 and 'hx-get="/tools/covers/3/search"' in picker.text
    for path in ("/tools/covers/3/picker", "/tools/covers/3/search?manga=berserk"):
        assert (await viewer.get(path)).status_code == 403, path


async def test_list_has_no_datalist_and_a_picker_button(tapp, admin):
    fake_mangas(tapp, SHELF)
    text = (await admin.get("/tools/covers")).text
    assert "<datalist" not in text and 'hx-get="/tools/covers/3/picker"' in text


async def test_picker_opens_in_a_dialog_so_it_is_visible_from_any_row(tapp, admin):
    fake_mangas(tapp, SHELF)
    text = (await admin.get("/tools/covers")).text
    assert '<dialog class="modal" id="cv-dialog"' in text and 'class="modal-body" id="cv-picker"' in text
    picker = (await admin.get("/tools/covers/3/picker")).text
    assert "autofocus" in picker and "data-close" in picker
    linked = await admin.post("/tools/covers/3/link", data={"manga": "Berserk - Source #1"}, headers=H(admin))
    assert "mm-saved" in linked.headers["HX-Trigger"]
