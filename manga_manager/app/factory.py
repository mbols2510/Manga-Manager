"""FastAPI app factory."""
from __future__ import annotations

import asyncio
import os
import time
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import func, select

from .. import __version__
from .api import aliases as aliases_api
from .api import backup as backup_api
from .api import discovery, health, jobs, libraries
from .api import pipeline as pipeline_api
from .api import settings as settings_api
from .cache import TTLCache
from .clients.kavita import AsyncKavitaClient
from .clients.suwayomi import AsyncSuwayomiClient
from .config import BootstrapSettings
from .database import make_engine, make_sessionmaker, run_migrations
from .models import User
from .pipeline.jobs import register_pipeline
from .pipeline.suwa_scan import ScanEngine
from . import home_ip, loop_watch
from .login_limit import LoginLimiter
from .runner import ALREADY_RUNNING, JobRunner
from .security import hash_password
from .tools.cbz_setup import register_cbz_tools
from .tools.setup import install_routes as install_tool_routes
from .tools.setup import register_tools
from .settings_store import SettingsStore
from .ui import install as install_ui

log = logging.getLogger(__name__)
req_log = logging.getLogger("manga_manager.requests")
SLOW_MS = float(os.environ.get("MM_SLOW_REQUEST_MS", "800"))


def create_app(settings: BootstrapSettings | None = None, *, kavita: AsyncKavitaClient | None = None,
               suwayomi: AsyncSuwayomiClient | None = None) -> FastAPI:
    cfg = settings or BootstrapSettings()
    if not cfg.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    engine = make_engine(cfg.database_url, cfg.db_schema)
    sessionmaker = make_sessionmaker(engine)
    cache = TTLCache(cfg.series_cache_ttl)  # shared by both clients
    kavita = kavita or AsyncKavitaClient(cfg.kavita_url, cfg.kavita_api_key, cache=cache)
    suwayomi = suwayomi or AsyncSuwayomiClient(cfg.suwayomi_url, cfg.suwayomi_username, cfg.suwayomi_password,
                                               cache=cache)
    runner = JobRunner(sessionmaker)

    async def refresh_series_cache() -> dict:
        kavita.cache.invalidate()
        warmed = {}
        for name, client, attr in (("kavita", kavita, "all_series"), ("suwayomi", suwayomi, "library")):
            if client.configured:
                warmed[name] = len(await getattr(client, attr)())
        return {"message": "caches refreshed", **warmed}

    runner.register("refresh-series-cache", refresh_series_cache)

    async def alias_sync_job() -> dict:
        """Keeps Aliases > No official yet / Missing Kavita source filled without anyone opening the page or a
        pipeline run having something to move."""
        from .services.aliases import run_sync
        state = await run_sync(app)
        if state["error"]:
            raise RuntimeError(state["error"])
        if state["unmatched"]:
            log.warning("alias sync: no Suwayomi category is named %s", ", ".join(state["unmatched"]))
        if not state["added"]:
            return {"idle": True, "message": "nothing to add"}
        return {"message": f"{len(state['added'])} manga added to the aliases", "added": len(state["added"])}

    async def alias_sync_gate() -> str | None:
        return None if suwayomi.configured else "Suwayomi is not configured"

    runner.register("alias-sync", alias_sync_job, interval=600, gate=alias_sync_gate, record_idle=False)
    settings_store = SettingsStore(sessionmaker)

    bg: set = set()

    async def _sync_after_save() -> None:
        # A save made while a sync is running must still get its own sync (it may have changed what to sync): wait for
        # the running one instead of dropping the request.
        while await runner.run("alias-sync") == ALREADY_RUNNING:
            await asyncio.sleep(0.05)

    def background_tasks() -> list:
        """Every fire-and-forget task the app started (they must not outlive the app: they hold DB connections)."""
        found = set(bg) | set(getattr(pipeline_service, "_tasks", ())) | set(getattr(tools_service, "_tasks", ()))
        found |= set(getattr(tools_service.doubles, "_tasks", ())) | set(getattr(app.state, "bg_tasks", ()))
        for t in (getattr(tools_service.doubles.bulk, "task", None),):
            if t is not None:
                found.add(t)
        return [t for t in found if not t.done()]

    def apply_live(values: dict) -> None:
        """Settings that something holds a copy of take effect on save, not at the next restart."""
        if "cache.series_ttl_seconds" in values:
            for c in (cache, kavita.cache, suwayomi.cache):
                c.ttl = max(0.0, float(values["cache.series_ttl_seconds"]))
        if {"pipeline.official_library", "pipeline.no_official_categories"} & values.keys():
            task = asyncio.create_task(_sync_after_save(), name="alias-sync-after-save")   # fill the list now
            bg.add(task)
            task.add_done_callback(bg.discard)
        if values.get("pipeline.approve_new") is False:
            pipeline_service.pipeline.scanner.reset_skips()      # held folders are looked at on the next run
        if "ui.mature_categories" in values:
            from .ui.frames import install_defaults
            install_defaults(app, values["ui.mature_categories"])

    settings_store.on_change(apply_live)
    pipeline_service = register_pipeline(runner, sessionmaker=sessionmaker, kavita=kavita, suwayomi=suwayomi,
                                         settings=settings_store, data_dir=cfg.data_dir)

    suwa_scan = ScanEngine(pipeline_service.pipeline.d)
    suwa_scan.busy = lambda: runner.is_running("suwayomi-scan")
    runner.register("suwayomi-scan", suwa_scan.job, interval=60, gate=suwa_scan.gate)

    tools_service = register_tools(runner, sessionmaker=sessionmaker, kavita=kavita, settings=settings_store,
                                   pipeline_service=pipeline_service, data_dir=cfg.data_dir, suwayomi=suwayomi)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if cfg.auto_migrate:
            await asyncio.to_thread(run_migrations, cfg.database_url, cfg.db_schema)
        if cfg.admin_username and cfg.admin_password:
            async with sessionmaker() as s, s.begin():
                if not (await s.execute(select(func.count()).select_from(User))).scalar_one():
                    s.add(User(username=cfg.admin_username, password_hash=hash_password(cfg.admin_password),
                               role="admin"))
                    log.info("created bootstrap admin %s", cfg.admin_username)
        try:
            stored = await settings_store.stored()
            if "cache.series_ttl_seconds" in stored:      # a saved value replaces SERIES_CACHE_TTL
                for c in (cache, kavita.cache, suwayomi.cache):
                    c.ttl = max(0.0, float(stored["cache.series_ttl_seconds"]))
        except Exception:  # noqa: BLE001
            log.warning("could not read the saved cache lifetime", exc_info=True)
        try:
            from .ui.frames import install_defaults
            await asyncio.to_thread(install_defaults, app, (await settings_store.get("ui.mature_categories")))
        except Exception:  # noqa: BLE001 - decoration only
            log.warning("cover frames could not be prepared", exc_info=True)
        runner.start()
        watchdog = asyncio.create_task(loop_watch.watch(), name="loop-watch")
        home = []
        lookup, app.state.login_limiter.home_networks = home_ip.parse_setting(os.environ.get("MM_HOME_IP", ""))
        if lookup:
            home.append(asyncio.create_task(home_ip.watch(app.state.login_limiter), name="home-ip"))
        try:
            yield
        finally:
            pending = [watchdog, *home, *background_tasks()]
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await runner.stop()
            await kavita.aclose()
            await suwayomi.aclose()
            await tools_service.metadata.client.aclose()
            await engine.dispose()

    app = FastAPI(title="Manga Manager", version=__version__, lifespan=lifespan)
    app.state.login_limiter = LoginLimiter()
    app.state.settings = cfg

    @app.middleware("http")
    async def timing(request, call_next):
        """How long every page took: a Server-Timing header on each response, INFO for /tools pages and WARNING for
        anything over MM_SLOW_REQUEST_MS (default 800), so a slow tab shows up in `docker logs`."""
        started = time.perf_counter()
        response = await call_next(request)
        ms = (time.perf_counter() - started) * 1000
        response.headers["Server-Timing"] = f"app;dur={ms:.0f}"
        path = request.url.path
        if not path.startswith(("/static/", "/ui/badge", "/health")):
            level = logging.WARNING if ms >= SLOW_MS else logging.INFO if path.startswith("/tools") else logging.DEBUG
            req_log.log(level, "%s %s -> %d in %.0f ms", request.method, path, response.status_code, ms)
        return response
    app.state.engine = engine
    app.state.sessionmaker = sessionmaker
    app.state.settings_store = settings_store
    app.state.pipeline = pipeline_service
    app.state.kavita = kavita
    app.state.suwayomi = suwayomi
    app.state.suwa_scan = suwa_scan
    app.state.runner = runner
    app.state.tools = tools_service
    for module in (health, libraries, discovery, settings_api, jobs, pipeline_api, aliases_api, backup_api):
        app.include_router(module.router)
    register_cbz_tools(app, runner, sessionmaker=sessionmaker, kavita=kavita, settings=settings_store,
                       outbox=pipeline_service.outbox, data_dir=cfg.data_dir)
    install_tool_routes(app)      # before the UI: /tools/* replaces the placeholder page
    install_ui(app)
    return app
