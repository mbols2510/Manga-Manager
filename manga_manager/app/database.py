"""Async SQLAlchemy engine/session helpers and programmatic Alembic upgrade."""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _url(url: str, driver: str = "postgresql+psycopg") -> str:
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return driver + "://" + url[len(prefix):]
    raise ValueError(f"unsupported database url: {url.split('://')[0]}://...")


def _connect_args(schema: str | None) -> dict:
    return {"options": f"-c search_path={schema}"} if schema else {}


def make_engine(url: str, schema: str | None = None) -> AsyncEngine:
    return create_async_engine(_url(url), connect_args=_connect_args(schema), pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


def run_migrations(url: str, schema: str | None = None, revision: str = "head") -> None:
    """Blocking; call from a thread (asyncio.to_thread) inside async code. revision="base" downgrades everything."""
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    engine = create_engine(_url(url), connect_args=_connect_args(schema))
    try:
        with engine.begin() as conn:
            if schema:
                conn.exec_driver_sql(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            cfg.attributes["connection"] = conn
            (command.downgrade if revision == "base" else command.upgrade)(cfg, revision)
    finally:
        engine.dispose()
