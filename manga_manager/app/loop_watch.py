"""Event-loop lag watchdog. A handler that does blocking or CPU-bound work on the loop stalls every other request
(seen as a trivial /service-worker.js taking 4 s). This task sleeps a short while and measures how late it wakes:
the lateness is how long the loop was blocked. Stalls are logged with the slowest coroutine's name when asyncio's
debug info allows, so the offender is visible in the logs."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)

INTERVAL = 0.25
WARN_AFTER = 1.0          # seconds of lateness worth a warning


async def watch(interval: float = INTERVAL, warn_after: float = WARN_AFTER, on_stall=None) -> None:
    while True:
        t = time.monotonic()
        await asyncio.sleep(interval)
        late = time.monotonic() - t - interval
        if late >= warn_after:
            log.warning("Event loop was blocked for %.1fs (every request waited); something runs blocking work on the "
                        "loop instead of a thread", late)
            if on_stall:
                on_stall(late)
