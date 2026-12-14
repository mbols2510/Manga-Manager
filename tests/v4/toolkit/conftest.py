"""Fixtures of the CBZ editor / Combine / Collections tests: an app with a temp data dir, a stateful fake Kavita,
sample archives generated in temp dirs."""
from __future__ import annotations

import html
import io
import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.config import BootstrapSettings
from manga_manager.app.database import _url
from manga_manager.app.factory import create_app
from manga_manager.app.models import Library, User
from manga_manager.app.security import hash_password
from manga_manager.app.ui.session import _FAILS


# ------------------------------------------------------------------ archives
def cbz_bytes(info: dict | None = None, pages: list[bytes] | None = None, extra: dict | None = None,
              page_names: list[str] | None = None) -> bytes:
    buf = io.BytesIO()
    pages = pages if pages is not None else [b"\x89PNG-fake", b"\x89PNG-fake2"]
    with zipfile.ZipFile(buf, "w") as z:
        for i, data in enumerate(pages, 1):
            z.writestr(page_names[i - 1] if page_names else f"{i:03}.png", data)
        if info is not None:
            body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in info.items())
            z.writestr("ComicInfo.xml", f'<?xml version="1.0"?><ComicInfo>{body}</ComicInfo>')
        for n, data in (extra or {}).items():
            z.writestr(n, data)
    return buf.getvalue()


def write_cbz(path: Path, label: str, pages: int = 2, info: dict | None = None, **kw) -> Path:
    """A chapter whose page i holds b'<label>-p<i>' so merged order can be checked."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = cbz_bytes(info, [f"{label}-p{i}".encode() for i in range(1, pages + 1)], **kw)
    path.write_bytes(data)
    return path


def read_pages(path: Path) -> list[tuple[str, bytes]]:
    with zipfile.ZipFile(path) as z:
        return [(n, z.read(n)) for n in z.namelist() if n != "ComicInfo.xml"]


# ------------------------------------------------------------------ fake Kavita
class FakeKavita:
    """Series, metadata and collections; records every write."""

    def __init__(self):
        self.series = []                 # dto dicts
        self.metadata = {}               # id -> metadata dict
        self.collections = {}            # id -> {"title", "series": set}
        self.libraries = [{"id": 5, "name": "Regular", "type": 0, "folders": ["/manga/Regular"]},
                          {"id": 9, "name": "Other", "type": 0, "folders": ["/manga/Other"]}]
        self.calls = []                  # (method, path, body)
        self.progress = {}               # series id -> chapter dicts
        self.fail_remove = False
        self.transport = httpx.MockTransport(self._handle)

    def client(self) -> AsyncKavitaClient:
        return AsyncKavitaClient("http://kavita.test", "key", cache=TTLCache(0), transport=self.transport)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        import json
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, path, body))
        q = dict(req.url.params)
        if path == "/api/Plugin/authenticate":
            return httpx.Response(200, json={"token": "t"})
        if path == "/api/Library/libraries":
            return httpx.Response(200, json=self.libraries)
        if path == "/api/Series/all-v2":
            return httpx.Response(200, json=self.series)
        if path == "/api/Series/metadata":
            return httpx.Response(200, json=self.metadata.get(int(q["seriesId"]), {}))
        if path == "/api/Collection" and req.method == "GET":
            return httpx.Response(200, json=[{"id": i, "title": c["title"], "itemCount": len(c["series"])}
                                             for i, c in self.collections.items()])
        if path == "/api/Series/series-by-collection":
            c = self.collections.get(int(q["collectionId"]))
            return httpx.Response(200, json=[{"id": i} for i in sorted(c["series"])] if c else [])
        if path == "/api/Collection/update-for-series":
            if body["collectionTagId"] not in self.collections:
                return httpx.Response(404, text="no such collection")
            self.collections[body["collectionTagId"]]["series"] |= set(body["seriesIds"])
            return httpx.Response(200)
        if path == "/api/Collection/update-series":
            if self.fail_remove:
                return httpx.Response(500, text="boom")
            self.collections[body["tag"]["id"]]["series"] -= set(body["seriesIdsToRemove"])
            return httpx.Response(200)
        if path == "/api/Metadata/genres":
            return httpx.Response(200, json=[{"title": "Comedy"}, {"title": "Action"}])
        if path == "/api/Metadata/tags":
            return httpx.Response(200, json=[{"title": "Ranma"}])
        if path == "/api/Series/volumes":
            return httpx.Response(200, json=[{"id": 1, "chapters": self.progress.get(int(q["seriesId"]), [])}])
        if path in ("/api/Series/scan", "/api/Library/scan"):
            return httpx.Response(200)
        if path.startswith("/api/Server/"):
            return httpx.Response(404)
        return httpx.Response(404)

    def scans(self):
        return [(p, b) for m, p, b in self.calls if p in ("/api/Series/scan", "/api/Library/scan")]


@pytest.fixture
def fake_kavita():
    return FakeKavita()


# ------------------------------------------------------------------ app
@pytest.fixture(autouse=True)
def _reset_throttle():
    _FAILS.clear()
    yield


@pytest_asyncio.fixture
async def tapp(database_url, schema, fake_kavita, tmp_path):
    engine = create_engine(_url(database_url), connect_args={"options": f"-c search_path={schema}"})
    with engine.begin() as c:
        c.execute(text("TRUNCATE collection_rules, collection_runs, collection_members, runs, trash, carries "
                       "RESTART IDENTITY CASCADE"))
    engine.dispose()
    cfg = BootstrapSettings(DATABASE_URL=database_url, MM_DB_SCHEMA=schema, MM_AUTO_MIGRATE=False,
                            MM_DATA_DIR=str(tmp_path / "data"))
    app = create_app(cfg, kavita=fake_kavita.client())

    async def nosleep(_):
        return None
    app.state.combine.sleep = nosleep
    async with app.router.lifespan_context(app):
        async with app.state.sessionmaker() as s, s.begin():
            s.add(User(username="admin", password_hash=hash_password("adminpw"), role="admin"))
            s.add(User(username="viewer", password_hash=hash_password("viewerpw"), role="viewer"))
        yield app


async def _login(app, username, password):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    r = await c.post("/login", data={"username": username, "password": password})
    assert r.status_code == 303, r.text
    page = await c.get("/tools/cbz")
    c.csrf = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html.unescape(page.text)).group(1)
    c.headers.update({"X-CSRF-Token": c.csrf, "HX-Request": "true"})
    return c


@pytest_asyncio.fixture
async def ui(tapp):
    c = await _login(tapp, "admin", "adminpw")
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def viewer(tapp):
    c = await _login(tapp, "viewer", "viewerpw")
    yield c
    await c.aclose()


@pytest_asyncio.fixture
async def library(tapp, tmp_path):
    """A manga library folder registered in the libraries table (Kavita library 5)."""
    root = tmp_path / "manga" / "Regular"
    root.mkdir(parents=True)
    async with tapp.state.sessionmaker() as s, s.begin():
        row = Library(name="Regular", category_rule="Regular", kavita_library_id=5, path=str(root), type="manga")
        s.add(row)
        await s.flush()
        row_id = row.id
    return type("Lib", (), {"id": row_id, "root": root})()
