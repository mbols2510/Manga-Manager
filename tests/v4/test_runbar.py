"""Run bar: live progress and the last sort's summary."""
from manga_manager.app.models import Run

from .test_ui import ui  # noqa: F401 - logged-in browser fixture


async def test_runbar_shows_progress_then_last_summary(app, ui):
    async with app.state.sessionmaker() as s, s.begin():
        from datetime import datetime, timezone
        s.add(Run(job="pipeline", status="ok", moved=38, details={"errors": ["x", "y"]},
                  finished_at=datetime.now(timezone.utc)))
        s.add(Run(job="pipeline", status="ok", message="idle: nothing", details={"idle": True},
                  finished_at=datetime.now(timezone.utc)))
    page = (await ui.get("/updates/status")).text
    assert "Last sort: 38 sorted, 2 failed" in page and 'role="progressbar"' not in page

    app.state.pipeline.pipeline.progress = {"stage": "Sorting", "done": 12, "total": 40, "current": "Some Title"}
    page = (await ui.get("/updates/status")).text
    assert "Sorting 12 of 40" in page and "Some Title" in page and 'aria-valuenow="12"' in page and "every 2s" in page
