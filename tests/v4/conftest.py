import os
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient
from manga_manager.app.config import BootstrapSettings
from manga_manager.app.database import _url, run_migrations
from manga_manager.app.factory import create_app
from manga_manager.app.models import User
from manga_manager.app.security import hash_password

TABLES = ("libraries, settings, users, aliases, runs, updates, outbox, carries, alias_hidden, chapter_sources, "
          "cover_uploads, trash, ignored_items, tool_state")


@pytest.fixture(autouse=True)
def _no_real_mangaupdates(monkeypatch):
    """The app's job loops run in page tests: nothing may reach the real MangaUpdates."""
    from manga_manager.app.clients import mangaupdates
    monkeypatch.setattr(mangaupdates, "BASE_URL", "http://mangaupdates.invalid/v1")


KAVITA_LIBRARIES = [
    {"id": 1, "name": "Regular", "type": 0, "folders": ["/manga/Regular"]},
    {"id": 2, "name": "Novels", "type": 4, "folders": ["/books/Novels"]},
]
SUWAYOMI_CATEGORIES = [
    {"id": "1", "name": "Regular", "order": 1, "default": False, "mangas": {"totalCount": 12}},
    {"id": "2", "name": "Novels", "order": 2, "default": False, "mangas": {"totalCount": 3}},
    {"id": "3", "name": "Adult", "order": 3, "default": False, "mangas": {"totalCount": 0}},
]


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    return url


@pytest.fixture(scope="session")
def schema(database_url):
    name = "mm4_test_" + uuid.uuid4().hex[:8]
    run_migrations(database_url, name)
    yield name
    engine = create_engine(_url(database_url))
    try:
        with engine.begin() as c:
            # a connection a test leaked (idle in a transaction) would block this DROP for ever and hang the whole run
            c.execute(text("SET LOCAL lock_timeout = '20s'"))
            c.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
    except Exception:
        with engine.connect() as c:
            rows = c.execute(text("SELECT pid, state, wait_event_type, now() - xact_start AS xact_age, left(query, 120) "
                                  "FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")).all()
        print(f"DROP SCHEMA {name} blocked; other connections:", *rows, sep="\n  ")
        raise
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean(request):
    # only touch the DB for tests that use the schema fixture
    if "schema" in request.fixturenames:
        database_url = request.getfixturevalue("database_url")
        schema = request.getfixturevalue("schema")
        engine = create_engine(_url(database_url), connect_args={"options": f"-c search_path={schema}"})
        with engine.begin() as c:
            c.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
        engine.dispose()
    yield


def kavita_handler(state):
    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"].append((request.method, request.url.path))
        if request.url.path == "/api/Plugin/authenticate":
            state["auths"] += 1
            return httpx.Response(200, json={"token": f"tok{state['auths']}"})
        if state.get("expire_once") and request.headers.get("authorization") == "Bearer tok1":
            return httpx.Response(401)
        if request.url.path == "/api/Library/libraries":
            return httpx.Response(200, json=KAVITA_LIBRARIES)
        if request.url.path == "/api/Series/all-v2":
            return httpx.Response(200, json=[{"id": 1, "name": "A", "libraryId": 1}])
        return httpx.Response(404)
    return handler


def suwayomi_handler(state):
    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"].append(request.url.path)
        if state.get("status"):
            return httpx.Response(state["status"])
        query = request.content.decode()
        if "categories" in query and "mangas(condition" not in query:
            return httpx.Response(200, json={"data": {"categories": {"nodes": SUWAYOMI_CATEGORIES}}})
        return httpx.Response(200, json={"data": {"mangas": {"nodes": [
            {"id": 7, "title": "T", "thumbnailUrl": None, "source": {"id": "1", "displayName": "S"},
             "categories": {"nodes": [{"id": 1, "name": "Regular"}]}}]}}})
    return handler


@pytest.fixture
def kstate():
    return {"calls": [], "auths": 0}


@pytest.fixture
def sstate():
    return {"calls": []}


@pytest.fixture
def kavita(kstate):
    return AsyncKavitaClient("http://kavita.test", "key", cache=TTLCache(60),
                             transport=httpx.MockTransport(kavita_handler(kstate)))


@pytest.fixture
def suwayomi(sstate):
    return AsyncSuwayomiClient("http://suwayomi.test", cache=TTLCache(60),
                               transport=httpx.MockTransport(suwayomi_handler(sstate)))


@pytest_asyncio.fixture
async def app(database_url, schema, kavita, suwayomi):
    cfg = BootstrapSettings(DATABASE_URL=database_url, MM_DB_SCHEMA=schema, MM_AUTO_MIGRATE=False)
    app = create_app(cfg, kavita=kavita, suwayomi=suwayomi)
    async with app.router.lifespan_context(app):
        async with app.state.sessionmaker() as s, s.begin():
            s.add(User(username="admin", password_hash=hash_password("adminpw"), role="admin"))
            s.add(User(username="viewer", password_hash=hash_password("viewerpw"), role="viewer"))
        yield app


@pytest_asyncio.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 auth=("admin", "adminpw")) as c:
        yield c


@pytest_asyncio.fixture
async def viewer(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 auth=("viewer", "viewerpw")) as c:
        yield c


@pytest_asyncio.fixture
async def anon(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
