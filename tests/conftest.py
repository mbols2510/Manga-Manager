import os

import pytest

from manga_manager.config import Config
from manga_manager.context import AppContext
from manga_manager.db import Database
from manga_manager.settings import Settings



def _worker_database(url: str, worker: str) -> tuple[str, str, str]:
    """(admin url, new database name, url of the new database) for one xdist worker."""
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(url)
    name = f"{parts.path.lstrip('/') or 'postgres'}_{worker}"
    return url, name, urlunsplit(parts._replace(path=f"/{name}"))


def pytest_configure(config):
    """With `pytest -n N` every worker gets its own database (a copy of TEST_DATABASE_URL's name + _gwN), so the legacy
    tests, which TRUNCATE shared tables, cannot trip over each other. Without -n nothing changes."""
    worker, url = os.environ.get("PYTEST_XDIST_WORKER"), os.environ.get("TEST_DATABASE_URL")
    if not worker or not url:
        return
    import psycopg
    admin, name, worker_url = _worker_database(url, worker)
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{name}"')
    os.environ["TEST_DATABASE_URL"] = worker_url
    config._mm_worker_db = (admin, name)


def pytest_unconfigure(config):
    target = getattr(config, "_mm_worker_db", None)
    if target:
        import psycopg
        try:
            with psycopg.connect(target[0], autocommit=True) as c:
                c.execute(f'DROP DATABASE IF EXISTS "{target[1]}" WITH (FORCE)')
        except Exception:  # noqa: BLE001 - a leftover test database is harmless
            pass


TABLES = "updates, cover_uploads, runs, aliases, users, settings, kv, activity"


@pytest.fixture(scope="session")
def _db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    db = Database.wait_for(url, timeout=30)
    db.init_schema()
    yield db
    db.close()


@pytest.fixture
def db(_db):
    with _db.connect() as c:
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY")
    return _db


@pytest.fixture
def ctx(db, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return AppContext(cfg=cfg, db=db, settings=Settings(db))


_shared = {}


def shared_db():
    """A clean Database for tests that build their History inline (legacy test style)."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    if "db" not in _shared:
        _shared["db"] = Database.wait_for(url, timeout=30)
        _shared["db"].init_schema()
    with _shared["db"].connect() as c:
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY")
    return _shared["db"]
