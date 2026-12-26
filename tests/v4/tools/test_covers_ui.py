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
