"""Suwayomi Library page: every manga with cover, library (category) and source."""
import json

import httpx

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient

from .test_ui import ui  # noqa: F401 - logged-in browser fixture


def _node(mid, title, cat, sid="1", name="Good (EN)", obsolete=False, gone=False):
    source = None if gone else {"id": sid, "displayName": name, "extension": {"isObsolete": obsolete}}
    return {"id": mid, "title": title, "thumbnailUrl": None, "sourceId": sid, "source": source,
            "categories": {"nodes": [{"id": 1, "name": cat}]}}


NODES = [_node(1, "Alpha", "Regular"), _node(2, "Bravo", "Adult", "2", "Kagane (EN)", obsolete=True),
         _node(3, "Charlie", "Regular", "9", gone=True)]


def _client(handler):
    return AsyncSuwayomiClient("http://suwayomi.test", cache=TTLCache(60), transport=httpx.MockTransport(handler))


async def test_library_reports_deprecated_and_missing_sources():
    c = _client(lambda r: httpx.Response(200, json={"data": {"mangas": {"nodes": NODES}}}))
    got = {m["title"]: (m["source"], m["source_id"], m["deprecated"]) for m in await c.library()}
    assert got == {"Alpha": ("Good (EN)", "1", ""), "Bravo": ("Kagane (EN)", "2", "obsolete"),
                   "Charlie": ("", "9", "missing")}


async def test_page_lists_and_filters(app, ui):
    app.state.suwayomi.cache.invalidate()
    app.state.suwayomi._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": {"mangas": {"nodes": NODES}}})))

    def titles(text):
        return [t for t in ("Alpha", "Bravo", "Charlie") if f">{t}</a>" in text]

    page = (await ui.get("/suwayomi")).text
    assert titles(page) == ["Alpha", "Bravo", "Charlie"]
    assert "Missing source (id 9)" in page and "/thumb/1.png" in page and "http://suwayomi.test/manga/1" in page
    assert titles((await ui.get("/suwayomi?library=Regular")).text) == ["Alpha", "Charlie"]
    assert titles((await ui.get("/suwayomi?source=2")).text) == ["Bravo"]
    assert titles((await ui.get("/suwayomi?deprecated=1")).text) == ["Bravo", "Charlie"]
    assert titles((await ui.get("/suwayomi?deprecated=1&library=Regular")).text) == ["Charlie"]


async def test_page_survives_suwayomi_being_down(app, ui):
    app.state.suwayomi.cache.invalidate()
    app.state.suwayomi._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    r = await ui.get("/suwayomi")
    assert r.status_code == 200 and "Could not read your Suwayomi library" in r.text


async def test_links_use_the_public_address(app, ui):
    app.state.suwayomi.cache.invalidate()
    app.state.suwayomi._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": {"mangas": {"nodes": NODES}}})))
    await app.state.settings_store.set_many({"suwayomi.public_url": "https://suwayomi.example.com/"})

    for path in ("/suwayomi", "/tools/deprecated"):
        page = (await ui.get(path)).text
        assert "https://suwayomi.example.com/manga/2" in page, path
        assert "http://suwayomi.test/manga/" not in page, path
