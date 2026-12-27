"""Fixtures for the pipeline tests: stateful fake Kavita/Suwayomi servers behind httpx.MockTransport, temp dirs."""
from __future__ import annotations

import io
import json
import os
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
import pytest_asyncio
from PIL import Image

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient
from manga_manager.app.database import make_engine, make_sessionmaker
from manga_manager.app.models import Library
from manga_manager.app.pipeline.engine import Deps, Hooks, Pipeline
from manga_manager.app.pipeline.followup import FollowUp
from manga_manager.app.pipeline.notify import OutboxService
from manga_manager.app.settings_store import SettingsStore


# ------------------------------------------------------------------ files
def make_cbz(path: Path, series: str, number: str, old: bool = True, pages: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ComicInfo.xml", f"<?xml version='1.0'?><ComicInfo><Series>{escape(series)}</Series>"
                                     f"<Number>{escape(number)}</Number></ComicInfo>")
        for i in range(pages):
            zf.writestr(f"{i + 1:03}.jpg", b"fake")
    if old:  # a finished download: the chapter and its manga folder haven't changed for an hour
        past = time.time() - 3600
        os.utime(path, (past, past))
        if all(f.stat().st_mtime <= past for f in path.parent.iterdir()):
            os.utime(path.parent, (past, past))
    return path


def jpeg_bytes(color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 60), color).save(buf, format="JPEG")
    return buf.getvalue()


def ks(sid: int, name: str, lib: int, locked: bool, folder: str, **extra) -> dict:
    """A Kavita series DTO."""
    return {"id": sid, "name": name, "libraryId": lib, "coverImageLocked": locked, "folderPath": folder, **extra}


def sm_(mid: int, title: str, categories: list[str], source: str = "") -> dict:
    """A Suwayomi library entry (GraphQL node)."""
    return {"id": mid, "title": title, "thumbnailUrl": None, "source": {"id": "1", "displayName": source},
            "categories": {"nodes": [{"id": 1, "name": c} for c in categories]}}


# ------------------------------------------------------------------ fake servers
class FakeKavita:
    """Stateful Kavita. `calls` keeps the 3.x style tuples (scan_library, scan_series, cover); `api` every request."""

    def __init__(self, series=()):
        self.series = list(series)
        self.appear_on_scan: list[dict] = []
        self.calls: list[tuple] = []
        self.api: list[tuple[str, str]] = []
        self.busy: list = []              # answers per busy check: True / False / "error"
        self.chapters_fn = None           # (series_id) -> list of chapter dicts
        self.writes: list[tuple] = []
        self.scan_series_fails: set[int] = set()
        self.upload_by_file = True
        self.scanned = False
        self.token_calls = 0
        self.transport = httpx.MockTransport(self._handle)

    def client(self) -> AsyncKavitaClient:
        return AsyncKavitaClient("http://kavita.test", "key", cache=TTLCache(60), transport=self.transport)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.api.append((request.method, path))
        if path == "/api/Plugin/authenticate":
            self.token_calls += 1
            return httpx.Response(200, json={"token": "t"})
        if path == "/api/Library/libraries":
            return httpx.Response(200, json=[])
        if path == "/api/Series/all-v2":
            return httpx.Response(200, json=list(self.series))
        if path == "/api/Library/scan":
            lib = int(request.url.params["libraryId"])
            self.calls.append(("scan_library", lib))
            self.scanned = True
            self.series.extend(s for s in self.appear_on_scan if s["libraryId"] == lib)
            return httpx.Response(200)
        if path == "/api/Series/scan":
            body = json.loads(request.content)
            if body["seriesId"] in self.scan_series_fails:
                return httpx.Response(500, text="busy")
            self.calls.append(("scan_series", body["libraryId"], body["seriesId"]))
            self.scanned = True
            return httpx.Response(200)
        if path == "/api/Server/activity":
            return httpx.Response(404)
        if path == "/api/Server/is-task-running":
            if request.url.params["methodName"] == "ScanSeries":
                self._answer = self.busy.pop(0) if self.busy else False
                if self._answer == "error":
                    return httpx.Response(500, text="boom")
                return httpx.Response(200, json=self._answer)
            return httpx.Response(200, json=False)
        if path == "/api/Series/volumes":
            if self.chapters_fn is None:
                return httpx.Response(200, json=[])
            chapters = self.chapters_fn(int(request.url.params["seriesId"]))
            if chapters is None:
                return httpx.Response(500, text="kavita down")
            return httpx.Response(200, json=[{"id": 3, "chapters": chapters}])
        if path == "/api/Reader/progress":
            b = json.loads(request.content)
            self.writes.append(("progress", b["chapterId"], b["pageNum"]))
            return httpx.Response(200)
        if path == "/api/Reader/mark-multiple-read":
            self.writes.append(("read", json.loads(request.content)["chapterIds"][0]))
            return httpx.Response(200)
        if path == "/api/Upload/upload-by-file":
            if not self.upload_by_file:
                return httpx.Response(404)
            assert b"\xff\xd8" in request.content and b"image/jpeg" in request.content, "original image uploaded"
            return httpx.Response(200, text='"coverupload_x.jpg"')
        if path == "/api/Upload/series":
            body = json.loads(request.content)
            self.calls.append(("cover", body["id"], body["lockCover"]))
            for s in self.series:
                if s["id"] == body["id"]:
                    s["coverImageLocked"] = body["lockCover"]
            return httpx.Response(200)
        return httpx.Response(404)


class FakeSuwayomi:
    def __init__(self, mangas=()):
        self.mangas = list(mangas)
        self.queue: list[dict] = []
        self.queue_fails = False
        self.api: list[str] = []
        self.thumb = jpeg_bytes((0, 0, 200))
        self.transport = httpx.MockTransport(self._handle)

    def client(self) -> AsyncSuwayomiClient:
        return AsyncSuwayomiClient("http://suwayomi.test", cache=TTLCache(60), transport=self.transport)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.api.append(request.url.path)
        if request.url.path.endswith("/thumbnail"):
            return httpx.Response(200, content=self.thumb)
        query = json.loads(request.content)["query"]
        if "downloadStatus" in query:
            if self.queue_fails:
                return httpx.Response(500)
            return httpx.Response(200, json={"data": {"downloadStatus": {"queue": self.queue}}})
        if "mangas(condition" in query:
            return httpx.Response(200, json={"data": {"mangas": {"nodes": self.mangas}}})
        return httpx.Response(200, json={"data": {"__typename": "Query"}})


class FakeNtfy:
    """ntfy + Discord endpoints for the outbox."""

    def __init__(self):
        self.fail = 0
        self.received: list[tuple[str, dict]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            self.fail -= 1
            return httpx.Response(503, text="down")
        self.received.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200)


# ------------------------------------------------------------------ environment
@dataclass
class Env:
    sm: object
    settings: SettingsStore
    downloads: Path
    thumbs: Path
    data: Path
    libs: dict
    kavita: FakeKavita
    suwa: FakeSuwayomi
    ntfy: FakeNtfy
    sleeps: list
    pipe: Pipeline
    follow: FollowUp
    outbox: OutboxService
    tmp: Path

    async def run(self, **kw) -> dict:
        return await self.pipe.run(**kw)

    async def run_all(self) -> dict:
        """The run plus its deferred follow-up (what the two jobs do one after the other)."""
        out = await self.pipe.run()
        out["followup"] = await self.follow.run()
        return out

    async def updates(self):
        from sqlalchemy import select
        from manga_manager.app.models import Update
        async with self.sm() as s:
            return list((await s.execute(select(Update).order_by(Update.id))).scalars())


@pytest_asyncio.fixture
async def sm(database_url, schema):
    engine = make_engine(database_url, schema)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest_asyncio.fixture
async def env(sm, tmp_path):
    downloads = tmp_path / "downloads" / "mangas"
    thumbs = tmp_path / "downloads" / "thumbnails"
    data = tmp_path / "data"
    for p in (downloads, thumbs, data):
        p.mkdir(parents=True)
    libs = {name: tmp_path / "kavita" / name for name in ("Regular", "Adult", "Hentai")}
    async with sm() as s, s.begin():
        for i, (name, path) in enumerate(libs.items(), start=1):
            path.mkdir(parents=True)
            s.add(Library(name=name, category_rule=f"{name}*", kavita_library_id=i, path=str(path)))
    settings = SettingsStore(sm)
    await settings.set_many({"paths.suwayomi_downloads": str(downloads), "paths.suwayomi_thumbnails": str(thumbs),
                             "kavita.scan_delay": 0, "notify.delay_seconds": 0.0, "pipeline.approve_new": False})
    kavita, suwa, ntfy, sleeps = FakeKavita(), FakeSuwayomi(), FakeNtfy(), []

    async def sleep(seconds):
        sleeps.append(seconds)

    outbox = OutboxService(sm, settings, transport=ntfy.transport, sleep=sleep)
    deps = Deps(sm, kavita.client(), suwa.client(), settings, outbox, data, sleep=sleep)
    pipe = Pipeline(deps, Hooks())
    yield Env(sm, settings, downloads, thumbs, data, libs, kavita, suwa, ntfy, sleeps, pipe, FollowUp(pipe), outbox,
              tmp_path)
