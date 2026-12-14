"""Coordinated Kavita scans (ported from 3.x, async).

During one run scan requests are only collected; flush() submits them one at a time, each only once Kavita is not
busy with another scan. Duplicate requests are combined; a library scan supersedes that library's series scans;
with bulk on, a library with more than `bulk_threshold` updated series gets one library scan; libraries are
handled smallest first.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)
Sleep = Callable[[float], Awaitable[None]]
LOG_EVERY = 30


async def wait_until_free(check, what: str, *, sleep: Sleep, poll_interval: int = 15, wait_timeout: int = 1800) -> None:
    """Poll `await check()` (True = Kavita busy) until it is False, for at most `wait_timeout` seconds. A failing
    check counts as busy; after the timeout it returns anyway."""
    if check is None:
        return
    poll_interval = max(1, poll_interval)
    waited, logged_at = 0, None
    while True:
        try:
            busy, reason = await check(), "Kavita is busy with another scan"
        except Exception as exc:  # noqa: BLE001
            busy, reason = True, f"could not read Kavita's scan state ({exc})"
        if not busy:
            if waited:
                log.info("Kavita is free again after %ss; scanning %s", waited, what)
            return
        if waited >= wait_timeout:
            log.warning("Kavita still not free after %ss; scanning %s anyway", waited, what)
            return
        step = min(poll_interval, wait_timeout - waited)
        if logged_at is None or waited - logged_at >= LOG_EVERY:
            log.info("Waiting before scanning %s (waited %ss of at most %ss): %s", what, waited, wait_timeout, reason)
            logged_at = waited
        await sleep(step)
        waited += step


class ScanCoordinator:
    def __init__(self, client, *, sleep: Sleep, scan_delay: int = 0, bulk_enabled: bool = False,
                 bulk_threshold: int = 5, library_sizes: dict[int, int] | None = None, poll_interval: int = 15,
                 wait_timeout: int = 1800, dry_run: bool = False):
        self.client, self.sleep = client, sleep
        self.scan_delay, self.bulk_enabled, self.bulk_threshold = scan_delay, bulk_enabled, bulk_threshold
        self.library_sizes = library_sizes or {}
        self.poll_interval, self.wait_timeout, self.dry_run = max(1, poll_interval), wait_timeout, dry_run
        self._libraries: dict[int, str] = {}
        self._series: dict[int, dict[int, str]] = {}
        self._must: dict[int, set[int]] = {}      # series whose replaced files need their own scan

    def request_library(self, library_id: int, reason: str = "") -> None:
        self._libraries.setdefault(library_id, reason)

    def request_series(self, library_id: int, series_id: int, title: str = "", *, own_scan: bool = False) -> None:
        """own_scan: chapter files of this series were replaced. A library scan does not re-read an overwritten
        file of a series it already knows (real Kavita: the new page count only shows after a series scan), so the
        series is scanned on its own even when its library gets a scan too."""
        self._series.setdefault(library_id, {}).setdefault(series_id, title)
        if own_scan:
            self._must.setdefault(library_id, set()).add(series_id)

    def plan(self) -> list[tuple[str, Callable[[], Awaitable[None]]]]:
        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        for lib in sorted(set(self._libraries) | set(self._series), key=lambda l: (self.library_sizes.get(l, 0), l)):
            series = self._series.get(lib, {})
            if lib in self._libraries:
                reason = f" ({self._libraries[lib]})" if self._libraries[lib] else ""
                steps.append((f"library {lib}{reason}", lambda lib=lib: self.client.scan_library(lib)))
                steps += self._own_scans(lib, series)
            elif self.bulk_enabled and len(series) > self.bulk_threshold:
                steps.append((f"library {lib} ({len(series)} updated series)",
                              lambda lib=lib: self.client.scan_library(lib)))
                steps += self._own_scans(lib, series)
            else:
                for sid, title in series.items():
                    steps.append((f"series {sid} ({title})", lambda lib=lib, sid=sid: self.client.scan_series(lib, sid)))
        return steps

    def _own_scans(self, lib: int, series: dict[int, str]) -> list[tuple[str, Callable[[], Awaitable[None]]]]:
        return [(f"series {sid} ({series[sid]}, replaced files)", lambda lib=lib, sid=sid: self.client.scan_series(lib, sid))
                for sid in series if sid in self._must.get(lib, ())]

    def planned(self) -> list[str]:
        return [what for what, _ in self.plan()]

    async def flush(self) -> list[str]:
        """Submit everything collected. Returns the descriptions of the scans that were started."""
        steps = self.plan()
        self._libraries.clear()
        self._series.clear()
        self._must.clear()
        if self.dry_run:
            return [what for what, _ in steps]
        started = []
        for i, (what, start) in enumerate(steps):
            if i and self.scan_delay:
                await self.sleep(self.scan_delay)
            await wait_until_free(getattr(self.client, "is_scan_busy", None), what, sleep=self.sleep,
                                  poll_interval=self.poll_interval, wait_timeout=self.wait_timeout)
            log.info("Scanning Kavita %s (%d/%d)", what, i + 1, len(steps))
            try:
                await start()
                started.append(what)
            except Exception as exc:  # noqa: BLE001 - one failed scan shouldn't stop the others
                log.warning("Kavita scan of %s failed: %s", what, exc)
        return started
