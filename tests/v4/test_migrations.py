from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from manga_manager.app.database import _url, run_migrations
from manga_manager.app.models import Base

EXPECTED = {"libraries", "settings", "users", "aliases", "runs", "updates", "outbox", "carries", "alembic_version"}


def _engine(database_url, schema):
    return create_engine(_url(database_url), connect_args={"options": f"-c search_path={schema}"})


def test_schema_has_all_tables(database_url, schema):
    engine = _engine(database_url, schema)
    assert EXPECTED <= set(inspect(engine).get_table_names(schema=schema))
    engine.dispose()


def test_default_suwayomi_category_starts_out_ignored(database_url, schema):
    engine = _engine(database_url, schema)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM ignored_items WHERE source='suwayomi' AND external_id='0'")
                            ).scalar_one() in (0, 1)       # other tests truncate the table; the migration seeds one
    engine.dispose()
    name = "mm4_test_mig_seed"
    run_migrations(database_url, name)
    eng = _engine(database_url, name)
    try:
        with eng.connect() as conn:
            assert conn.execute(text("SELECT name FROM ignored_items WHERE source='suwayomi' AND external_id='0'")
                                ).scalar_one() == "Default"
    finally:
        eng.dispose()
        with create_engine(_url(database_url)).begin() as c:
            c.execute(text(f'DROP SCHEMA "{name}" CASCADE'))


def test_models_match_migrations(database_url, schema):
    engine = _engine(database_url, schema)
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True, "compare_server_default": False})
        diff = compare_metadata(ctx, Base.metadata)
    engine.dispose()
    assert diff == []


def test_upgrade_is_idempotent_and_downgrade_works(database_url):
    name = "mm4_test_mig_x1"
    engine = create_engine(_url(database_url))
    try:
        run_migrations(database_url, name)
        run_migrations(database_url, name)  # already at head
        assert "libraries" in inspect(_engine(database_url, name)).get_table_names(schema=name)
        run_migrations(database_url, name, revision="base")
        assert inspect(_engine(database_url, name)).get_table_names(schema=name) == ["alembic_version"]
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        engine.dispose()
