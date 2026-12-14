"""Tiny async TTL cache shared by the Kavita and Suwayomi clients."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any


class TTLCache:
    """get(key, loader): serves a cached value for `ttl` seconds; concurrent misses share one load."""

    def __init__(self, ttl: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.ttl = ttl
        self._clock = clock
        self._data: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._refreshing: dict[str, asyncio.Future] = {}

    async def get(self, key: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        hit = self._data.get(key)
        if hit and self._clock() - hit[0] < self.ttl:
            return hit[1]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self._data.get(key)
            if hit and self._clock() - hit[0] < self.ttl:
                return hit[1]
            value = await loader()
            self._data[key] = (self._clock(), value)
            return value

    async def get_soft(self, key: str, loader: Callable[[], Awaitable[Any]], wait: float = 2.0, default: Any = None) -> Any:
        """For page renders: never make a page wait for a slow upstream. A fresh value is returned as it is; a stale one is
        returned at once while a refresh runs in the background; with nothing cached the load is awaited for at most
        `wait` seconds (it keeps running and fills the cache) and `default` is returned on timeout or failure."""
        if self.ttl <= 0:               # caching is off: nothing stale to serve
            try:
                return await asyncio.wait_for(self.get(key, loader), wait)
            except Exception:  # noqa: BLE001
                return default
        hit = self._data.get(key)
        if hit and self._clock() - hit[0] < self.ttl:
            return hit[1]
        task = self._refreshing.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(self.get(key, loader))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())      # a failed refresh is not an error here
            self._refreshing[key] = task
        if hit:
            return hit[1]
        try:
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except Exception:  # noqa: BLE001 - timeout or upstream error: the page renders without it
            return default

    def invalidate(self, key: str | None = None) -> None:
        if key is None:
            self._data.clear()
        else:
            self._data.pop(key, None)
