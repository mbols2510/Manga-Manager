"""Ports of tests/test_kavita_scans.py: coordinated Kavita scans, bulk library scans, scan-state client."""
import logging

import pytest

from manga_manager.app.clients.kavita import KavitaError
from manga_manager.app.pipeline.scans import ScanCoordinator

from .conftest import FakeKavita


class FakeClient:
    """Records submissions; `busy` is a list of answers popped per check (then free)."""

    def __init__(self, busy=()):
        self.busy = list(busy)
        self.calls = []
        self.checks = 0

    async def is_scan_busy(self):
        self.checks += 1
        if self.busy:
            answer = self.busy.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return False

    async def scan_library(self, library_id, force=False):
        self.calls.append(("library", library_id))

    async def scan_series(self, library_id, series_id):
        self.calls.append(("series", library_id, series_id))


def make(client=None, **kw):
    client = client or FakeClient()
    sleeps = []

    async def sleep(s):
        sleeps.append(s)
    kw.setdefault("scan_delay", 0)
    return ScanCoordinator(client, sleep=sleep, **kw), client, sleeps


async def test_waits_while_busy_then_submits(caplog):
    coord, client, sleeps = make(FakeClient(busy=[True, True, False]), poll_interval=15)
    coord.request_series(1, 10, "A")
    with caplog.at_level(logging.INFO):
        await coord.flush()
    assert client.calls == [("series", 1, 10)] and sleeps == [15, 15]
    assert "busy" in caplog.text.lower()


async def test_next_scan_waits_again_between_submissions():
    coord, client, sleeps = make(FakeClient(busy=[False, True, False]), poll_interval=5)
    coord.request_series(1, 10, "A")
    coord.request_series(1, 11, "B")
    await coord.flush()
    assert client.calls == [("series", 1, 10), ("series", 1, 11)] and sleeps == [5]


async def test_duplicate_requests_combined():
    coord, client, _ = make()
    coord.request_series(1, 10, "A")
    coord.request_series(1, 10, "A")
    coord.request_library(2)
    coord.request_library(2)
    await coord.flush()
    assert sorted(client.calls) == [("library", 2), ("series", 1, 10)]


async def test_api_error_is_unknown_state_and_retried():
    coord, client, sleeps = make(FakeClient(busy=[KavitaError("boom"), False]), poll_interval=7)
    coord.request_series(1, 10, "A")
    await coord.flush()
    assert client.calls == [("series", 1, 10)] and sleeps == [7]


async def test_gives_up_waiting_after_timeout_and_still_scans():
    coord, client, sleeps = make(FakeClient(busy=[True] * 100), poll_interval=10, wait_timeout=30)
    coord.request_series(1, 10, "A")
    await coord.flush()
    assert client.calls == [("series", 1, 10)] and sum(sleeps) == 30


async def test_scan_delay_between_submissions_only():
    coord, client, sleeps = make(scan_delay=60)
    coord.request_series(1, 10, "A")
    coord.request_series(1, 11, "B")
    await coord.flush()
    assert sleeps == [60]


def six(coord, lib=1, n=6, start=100):
    for i in range(n):
        coord.request_series(lib, start + i, f"S{i}")


async def test_bulk_over_threshold_becomes_one_library_scan():
    coord, client, _ = make(bulk_enabled=True, bulk_threshold=5)
    six(coord)
    await coord.flush()
    assert client.calls == [("library", 1)]


async def test_exactly_threshold_scans_individually():
    coord, client, _ = make(bulk_enabled=True, bulk_threshold=5)
    six(coord, n=5)
    await coord.flush()
    assert client.calls == [("series", 1, 100 + i) for i in range(5)]


async def test_bulk_disabled_by_default():
    coord, client, _ = make()
    six(coord, n=20)
    await coord.flush()
    assert len(client.calls) == 20 and all(c[0] == "series" for c in client.calls)


async def test_series_counted_once_even_with_many_chapters():
    coord, client, _ = make(bulk_enabled=True, bulk_threshold=5)
    for _ in range(4):
        six(coord, n=5)
    await coord.flush()
    assert all(c[0] == "series" for c in client.calls) and len(client.calls) == 5


async def test_thresholds_are_per_library_and_smallest_library_first():
    coord, client, _ = make(bulk_enabled=True, bulk_threshold=2, library_sizes={1: 500, 2: 50, 3: 10})
    six(coord, lib=1, n=3, start=100)       # over -> library scan
    six(coord, lib=2, n=2, start=200)       # at threshold -> individual
    coord.request_series(3, 300, "x")       # individual, smallest library
    await coord.flush()
    assert client.calls == [("series", 3, 300), ("series", 2, 200), ("series", 2, 201), ("library", 1)]


async def test_library_scan_replaces_individual_scans_of_that_library():
    coord, client, _ = make()
    coord.request_series(1, 10, "A")
    coord.request_series(2, 20, "B")
    coord.request_library(1)
    await coord.flush()
    assert client.calls == [("library", 1), ("series", 2, 20)]


async def test_series_with_replaced_files_keeps_its_own_scan_after_the_library_scan():
    """Real Kavita: a library scan (new series) does not re-read an overwritten file of a known series."""
    coord, client, _ = make()
    coord.request_series(1, 10, "A", own_scan=True)
    coord.request_series(1, 11, "B")
    coord.request_library(1, "new series")
    await coord.flush()
    assert client.calls == [("library", 1), ("series", 1, 10)]


async def test_only_libraries_with_requests_are_scanned():
    coord, client, _ = make(library_sizes={1: 5, 2: 1, 3: 9}, bulk_enabled=True, bulk_threshold=0)
    coord.request_series(3, 1, "A")
    await coord.flush()
    assert client.calls == [("library", 3)]


async def test_dry_run_scans_nothing_but_reports_the_plan():
    coord, client, _ = make(dry_run=True)
    coord.request_series(1, 1, "A")
    coord.request_library(2)
    planned = await coord.flush()
    assert client.calls == [] and client.checks == 0 and len(planned) == 2


async def test_failed_scan_does_not_stop_others():
    coord, client, _ = make()
    orig = client.scan_series

    async def flaky(lib, sid):
        if sid == 1:
            raise RuntimeError("x")
        await orig(lib, sid)
    client.scan_series = flaky
    coord.request_series(1, 1, "A")
    coord.request_series(1, 2, "B")
    await coord.flush()
    assert client.calls == [("series", 1, 2)]


async def test_client_without_busy_check_just_scans():
    class Old:
        def __init__(self):
            self.calls = []

        async def scan_series(self, lib, sid):
            self.calls.append(sid)
    old = Old()
    coord, _, _ = make(old)
    coord.request_series(1, 5, "A")
    await coord.flush()
    assert old.calls == [5]


async def test_wait_logs_first_poll_then_every_30_seconds(caplog):
    coord, client, sleeps = make(FakeClient(busy=[True] * 8 + [False]), poll_interval=15)
    coord.request_series(1, 10, "A")
    with caplog.at_level(logging.INFO):
        await coord.flush()
    assert sleeps == [15] * 8 and caplog.text.count("Waiting before scanning") == 4


# ---------------------------------------------------------------- the real async client against the fake server
async def test_client_busy_when_any_scan_task_running():
    k = FakeKavita()
    k.busy = [True]
    assert await k.client().is_scan_busy() is True


async def test_client_free_and_activity_404_falls_back_and_is_remembered():
    k = FakeKavita()
    client = k.client()
    assert await client.is_scan_busy() is False
    await client.is_scan_busy()
    assert [p for _, p in k.api].count("/api/Server/activity") == 1


async def test_client_activity_with_delayed_scans_means_busy():
    import httpx
    from manga_manager.app.cache import TTLCache
    from manga_manager.app.clients.kavita import AsyncKavitaClient

    def handler(request):
        if request.url.path == "/api/Plugin/authenticate":
            return httpx.Response(200, json={"token": "t"})
        assert request.url.path == "/api/Server/activity", "delayed scans skip the task checks"
        return httpx.Response(200, json={"active": [], "delayed": [{"name": "ScanSeries"}]})
    client = AsyncKavitaClient("http://k", "key", cache=TTLCache(1), transport=httpx.MockTransport(handler))
    assert await client.is_scan_busy() is True


async def test_client_error_raises():
    k = FakeKavita()
    k.busy = ["error"]
    with pytest.raises(KavitaError):
        await k.client().is_scan_busy()


async def test_client_stops_asking_after_first_running_task():
    k = FakeKavita()
    k.busy = [True]
    await k.client().is_scan_busy()
    assert [p for _, p in k.api].count("/api/Server/is-task-running") == 1


async def test_upload_prefers_file_then_falls_back_to_base64_and_probes_once():
    k = FakeKavita()
    k.upload_by_file = False
    client = k.client()
    from .conftest import jpeg_bytes
    # base64 body is JSON: the fake only asserts image bytes on the multipart route, so just count requests
    assert await client.upload_series_cover(5, jpeg_bytes(), mime="image/jpeg") == "base64"
    assert await client.upload_series_cover(6, jpeg_bytes(), mime="image/jpeg") == "base64"
    assert [p for _, p in k.api].count("/api/Upload/upload-by-file") == 1, "only probes upload-by-file once"
    k2 = FakeKavita()
    assert await k2.client().upload_series_cover(5, jpeg_bytes(), mime="image/jpeg") == "file"
    assert ("cover", 5, True) in k2.calls


# ---------------------------------------------------------------- Kavita 0.9.2's /api/Server/activity
def _activity_client(body):
    import httpx
    from manga_manager.app.cache import TTLCache
    from manga_manager.app.clients.kavita import AsyncKavitaClient

    def handler(request):
        if request.url.path == "/api/Plugin/authenticate":
            return httpx.Response(200, json={"token": "t"})
        if request.url.path == "/api/Server/activity":
            return httpx.Response(200, json=body)
        return httpx.Response(200, json=False)
    return AsyncKavitaClient("http://k", "key", cache=TTLCache(1), transport=httpx.MockTransport(handler))


IDLE_092 = {"bootId": "x", "running": [], "scheduled": [], "scheduledTotal": 0, "scheduledFolderScans": [],
            "upcoming": [{"taskId": "cleanup", "cron": "0 0 * * *"}], "recentJobs": [{"correlationId": "a"}],
            "recentEntries": [{"name": "Info"}]}


async def test_092_idle_activity_with_history_and_cron_lists_is_not_busy():
    assert await _activity_client(IDLE_092).is_scan_busy() is False


async def test_092_running_or_scheduled_scans_mean_busy():
    assert await _activity_client({**IDLE_092, "running": [{"name": "ScanProgress"}]}).is_scan_busy() is True
    assert await _activity_client({**IDLE_092, "scheduled": [{"jobId": "37"}], "scheduledTotal": 1}).is_scan_busy() is True
    assert await _activity_client({**IDLE_092, "scheduledFolderScans": [{"x": 1}]}).is_scan_busy() is True
