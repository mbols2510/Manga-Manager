import logging

from manga_manager.kavita import KavitaSeries
from manga_manager.suwayomi import SuwayomiManga

from test_pipeline import FakeKavita, FakeSuwayomi, build, env, make_cbz  # noqa: F401 (env is a fixture)


def test_a_run_logs_every_phase_including_the_waits(env, caplog):
    cfg, libs, _ = env
    make_cbz(cfg.downloads / "MangaDex (EN)" / "Solo Leveling" / "Ch 1.cbz", "Solo Leveling", "1")
    kavita = FakeKavita([])
    kavita.appear_on_scan = [KavitaSeries(7, "Solo Leveling", 1, False, "/x/Solo Leveling")]
    pipe, _history, _ = build(cfg, FakeSuwayomi([SuwayomiManga(42, "Solo Leveling", ["Regular"], "MangaDex")]), kavita)
    with caplog.at_level(logging.INFO):
        pipe.run()
    lines = [r.getMessage() for r in caplog.records]
    expected = ["Run started", "Checking 1 manga folder", "Folders checked: 1 moved", "Starting 1 Kavita scan",
                "Waiting for 1 new series to show up in Kavita", "Solo Leveling is in Kavita now",
                "Sending notifications for 1 manga", "Checking covers", "Covers checked"]
    at = -1
    for text in expected:     # each phase is logged, in this order
        at = next((i for i, l in enumerate(lines) if i > at and l.startswith(text)), None)
        assert at is not None, f"missing log line: {text!r} in {lines}"


def test_kavita_busy_wait_reports_how_long_it_waited(caplog):
    from manga_manager.kavita_scans import wait_until_free
    states = iter([True, True, False])
    with caplog.at_level(logging.INFO):
        wait_until_free(lambda: next(states), "series 1", sleep=lambda s: None, poll_interval=15)
    assert "Kavita is free again after 30s" in caplog.text
