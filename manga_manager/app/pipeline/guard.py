"""Per-job connection guard. A job only needs the connections it uses: moving needs Suwayomi + Kavita + the paths;
notifications are queued in the outbox and retried, so ntfy/Discord being down never pauses file moves."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

# job -> required checks
REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "pipeline": ("suwayomi", "kavita", "paths"),
    "pipeline-followup": ("kavita", "suwayomi"),
    "intake": ("kavita",),
    "outbox": (),
}

Check = Callable[[], Awaitable[None]]


class ConnectionGuard:
    def __init__(self, checks: dict[str, Check], *, ttl: float = 20.0, timeout: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self.checks, self.ttl, self.timeout, self._clock = checks, ttl, timeout, clock
        self._cache: dict[str, tuple[float, str | None]] = {}

    async def _run(self, name: str) -> str | None:
        hit = self._cache.get(name)
        if hit and self._clock() - hit[0] < self.ttl:
            return hit[1]
        try:
            await asyncio.wait_for(self.checks[name](), self.timeout)
            error = None
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        self._cache[name] = (self._clock(), error)
        return error

    async def status(self, names: tuple[str, ...] | None = None) -> dict[str, str | None]:
        names = names if names is not None else tuple(self.checks)
        results = await asyncio.gather(*(self._run(n) for n in names if n in self.checks))
        return dict(zip([n for n in names if n in self.checks], results))

    async def offline_for(self, job: str) -> dict[str, str]:
        """{check: error} for the connections `job` needs that are down (empty = go ahead)."""
        status = await self.status(REQUIREMENTS.get(job, ()))
        return {k: v for k, v in status.items() if v}

    def reset(self) -> None:
        self._cache.clear()
