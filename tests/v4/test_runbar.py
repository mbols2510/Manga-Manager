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


def test_updates_refresh_covers_the_top_of_the_page():
    """The counters, summary and newest-series card sit in #ustats, which a run change reloads with the list; a change
    seen while the reader is scrolled down is kept for the next poll instead of being dropped."""
    from pathlib import Path
    ui = Path(__file__).resolve().parents[2] / "manga_manager/app/ui"
    page = (ui / "templates/updates.html").read_text()
    assert 'id="ustats"' in page
    assert page.index('id="ustats"') < page.index("update-stats") < page.index("_runbar.html")
    js = (ui / "static/app.js").read_text()
    assert 'select: "#ustats"' in js and "if (sig === null || now === sig || refresh()) sig = now;" in js
