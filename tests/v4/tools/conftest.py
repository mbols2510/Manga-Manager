"""Fixtures for the tool-tab tests: a fake Kavita with files on disk, services built straight on the test schema."""
from __future__ import annotations

import json
import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.database import _url, make_engine, make_sessionmaker
from manga_manager.app.models import Library
from manga_manager.app.pipeline.notify import OutboxService
from manga_manager.app.pipeline.store import PipelineStore
from manga_manager.app.settings_store import SettingsStore
from manga_manager.app.tools.doubles import Doubles
from manga_manager.app.tools.missing import Checker


@pytest.fixture(autouse=True)
def _clean_tools(request):
    if "schema" in request.fixturenames:
        url, schema = request.getfixturevalue("database_url"), request.getfixturevalue("schema")
        engine = create_engine(_url(url), connect_args={"options": f"-c search_path={schema}"})
        with engine.begin() as c:
            c.execute(text("TRUNCATE tool_state, audit_log RESTART IDENTITY"))
        engine.dispose()
    yield


def chapter(cid, num, files):
    return {"id": cid, "number": str(num), "range": str(num), "sortOrder": num, "title": "", "isSpecial": False,
            "minNumber": num, "maxNumber": num, "pages": 2, "pagesRead": 0, "files": files}


class FakeKavita:
    """Kavita with series -> chapters; every request is recorded."""

    def __init__(self):
        self.series: dict[int, dict] = {}       # id -> {"name", "libraryId", "chapters": [...]}
        self.libraries = [{"id": 1, "name": "Regular", "type": 0, "folders": ["/manga/Regular"]}]
        self.scans: list[tuple[int, int]] = []
        self.busy: list = []
        self.broken: set[int] = set()
        self.marked: list[int] = []
        self.api: list[tuple[str, str]] = []
        self.transport = httpx.MockTransport(self._handle)

    def client(self) -> AsyncKavitaClient:
        return AsyncKavitaClient("http://kavita.test", "key", cache=TTLCache(0), transport=self.transport)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.api.append((request.method, path))
        if path == "/api/Plugin/authenticate":
            return httpx.Response(200, json={"token": "t"})
        if path == "/api/Library/libraries":
            return httpx.Response(200, json=self.libraries)
        if path == "/api/Series/all-v2":
            return httpx.Response(200, json=[{"id": i, "name": s["name"], "libraryId": s["libraryId"]}
                                             for i, s in self.series.items()])
        if path == "/api/Series/volumes":
            sid = int(request.url.params["seriesId"])
            if sid in self.broken:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, json=[{"id": 9, "chapters": self.series[sid]["chapters"]}])
        if path == "/api/Series/scan":
            body = json.loads(request.content)
            self.scans.append((body["libraryId"], body["seriesId"]))
            return httpx.Response(200)
        if path == "/api/Server/activity":
            return httpx.Response(404)
        if path == "/api/Server/is-task-running":
            return httpx.Response(200, json=bool(self.busy.pop(0)) if self.busy else False)
        if path == "/api/Reader/mark-multiple-read":
            self.marked.append(json.loads(request.content)["chapterIds"][0])
            return httpx.Response(200)
        if path == "/api/image/series-cover":
            return httpx.Response(200, content=b"\x89PNG-" + request.url.params["seriesId"].encode(),
                                  headers={"content-type": "image/png"})
        return httpx.Response(404)


class FakeNtfy:
    def __init__(self):
        self.received: list[dict] = []
        self.fail = False
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(503, text="down")
        self.received.append(json.loads(request.content))
        return httpx.Response(200)


@dataclass
class Env:
    sm: object
    settings: SettingsStore
    kavita: FakeKavita
    ntfy: FakeNtfy
    root: Path              # library folder as this container sees it (/manga/Regular in Kavita)
    data: Path
    dc: Doubles
    missing: Checker
    sleeps: list
    outbox_calls: list

    def file(self, rel: str, data: bytes = b"chapter contents", mtime: float | None = None) -> str:
        """Create a file in the library; returns the path as Kavita reports it."""
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return "/manga/Regular/" + rel


@pytest_asyncio.fixture
async def sm(database_url, schema):
    engine = make_engine(database_url, schema)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest_asyncio.fixture
async def env(sm, tmp_path):
    root, data = tmp_path / "kavita" / "Regular", tmp_path / "data"
    root.mkdir(parents=True)
    data.mkdir()
    async with sm() as s, s.begin():
        s.add(Library(name="Regular", category_rule="Regular*", kavita_library_id=1, path=str(root)))
    settings = SettingsStore(sm)
    await settings.set_many({"kavita.scan_delay": 0, "notify.delay_seconds": 0.0,
                             "notify.ntfy_url": "http://ntfy.test", "notify.dashboard_url": "https://m.example"})
    kavita, ntfy, sleeps, calls = FakeKavita(), FakeNtfy(), [], []

    async def sleep(seconds):
        sleeps.append(seconds)

    outbox = OutboxService(sm, settings, transport=ntfy.transport, sleep=sleep)
    dc = Doubles(sessionmaker=sm, kavita=kavita.client(), settings=settings, store=PipelineStore(sm), outbox=outbox,
                 data_dir=data, sleep=sleep, on_outbox=lambda: calls.append(1))
    missing = Checker(sessionmaker=sm, kavita=kavita.client(), settings=settings)
    return Env(sm, settings, kavita, ntfy, root, data, dc, missing, sleeps, calls)


# ------------------------------------------------------------------ whole app (pages)
@dataclass
class TApp:
    app: object
    kavita: FakeKavita
    ntfy: FakeNtfy
    root: Path
    data: Path

    def file(self, rel: str, data: bytes = b"chapter contents", mtime: float | None = None) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return "/manga/Regular/" + rel

    @property
    def tools(self):
        return self.app.state.tools


@pytest_asyncio.fixture
async def tapp(database_url, schema, tmp_path):
    from manga_manager.app.config import BootstrapSettings
    from manga_manager.app.factory import create_app
    from manga_manager.app.models import User
    from manga_manager.app.security import hash_password
    root, data = tmp_path / "kavita" / "Regular", tmp_path / "data"
    root.mkdir(parents=True)
    data.mkdir()
    kavita, ntfy = FakeKavita(), FakeNtfy()
    cfg = BootstrapSettings(DATABASE_URL=database_url, MM_DB_SCHEMA=schema, MM_AUTO_MIGRATE=False,
                            MM_DATA_DIR=str(data))
    app = create_app(cfg, kavita=kavita.client())
    async with app.router.lifespan_context(app):
        async with app.state.sessionmaker() as s, s.begin():
            s.add(User(username="admin", password_hash=hash_password("adminpw"), role="admin"))
            s.add(User(username="viewer", password_hash=hash_password("viewerpw"), role="viewer"))
            s.add(Library(name="Regular", category_rule="Regular*", kavita_library_id=1, path=str(root)))
        await app.state.settings_store.set_many({"kavita.scan_delay": 0})

        async def no_wait(_seconds):         # the tools poll Kavita with real sleeps (1.5 s x 10 per chapter): ~110 s of the suite
            await asyncio.sleep(0)
        for tool in (app.state.tools.doubles, getattr(app.state.tools, "combine", None)):
            if tool is not None and hasattr(tool, "sleep"):
                tool.sleep = no_wait
        yield TApp(app, kavita, ntfy, root, data)
