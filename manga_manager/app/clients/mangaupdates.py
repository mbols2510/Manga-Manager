"""Async MangaUpdates client (https://api.mangaupdates.com/, public endpoints only).

Their Acceptable Use Policy: identify the app and a contact in the User-Agent, about 2 searches per second at most,
honour `Retry-After` on 429 / 503, cache what you get and credit MangaUpdates with a link. This client sends one
request at a time, at least `MIN_INTERVAL` seconds apart.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from ... import __version__

BASE_URL = "https://api.mangaupdates.com/v1"
USER_AGENT = f"MangaManager/{__version__} (+https://github.com/mbols2510/Manga-Manager)"
MIN_INTERVAL = 1.5          # well under their 2 searches per second
MAX_WAIT = 120              # asked to wait longer than this: give up for now and try in a later run
ATTEMPTS = 3


class MangaUpdatesError(Exception):
    pass


class MangaUpdatesBusy(MangaUpdatesError):
    """Still over the limit (429) or the service is busy (503): stop asking for now."""


def retry_after(value: str | None, attempt: int) -> float:
    try:
        return max(float(value), 1.0)
    except (TypeError, ValueError):
        pass
    try:                                        # the other allowed form: an HTTP date
        return max((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds(), 1.0)
    except (TypeError, ValueError):
        return 10.0 * (attempt + 1)


class AsyncMangaUpdatesClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep,
                 clock=time.monotonic, min_interval: float = MIN_INTERVAL):
        self._http = httpx.AsyncClient(base_url=BASE_URL, timeout=30.0, transport=transport,
                                       headers={"User-Agent": USER_AGENT})
        self.sleep, self.clock, self.min_interval = sleep, clock, min_interval
        self._lock = asyncio.Lock()
        self._last: float | None = None
        self._blocked_until = 0.0          # a long Retry-After holds for later calls too

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        async with self._lock:
            if self.clock() < self._blocked_until:
                raise MangaUpdatesBusy("MangaUpdates asked to wait; trying again later")
            for attempt in range(ATTEMPTS):
                if self._last is not None:
                    wait = self.min_interval - (self.clock() - self._last)
                    if wait > 0:
                        await self.sleep(wait)
                try:
                    resp = await self._http.request(method, path, **kwargs)
                except httpx.HTTPError as exc:
                    raise MangaUpdatesError(f"MangaUpdates is unreachable: {exc}") from exc
                finally:
                    self._last = self.clock()
                if resp.status_code in (429, 503):
                    delay = retry_after(resp.headers.get("Retry-After"), attempt)
                    if delay > MAX_WAIT or attempt == ATTEMPTS - 1:
                        self._blocked_until = self.clock() + delay
                        raise MangaUpdatesBusy(f"MangaUpdates asked to slow down (HTTP {resp.status_code})")
                    await self.sleep(delay)
                    continue
                if resp.status_code >= 400:
                    raise MangaUpdatesError(f"MangaUpdates returned HTTP {resp.status_code}")
                try:
                    return resp.json()
                except ValueError as exc:       # e.g. a maintenance page
                    raise MangaUpdatesError("MangaUpdates sent something that is not data") from exc

    async def search(self, title: str, perpage: int = 10) -> list[dict]:
        """[{id, title, hit_title, type, year, url}], best hit first."""
        data = await self._request("POST", "/series/search", json={"search": title, "perpage": perpage})
        out = []
        for row in data.get("results") or []:
            r = row.get("record") or {}
            if r.get("series_id") is not None:
                out.append({"id": int(r["series_id"]), "title": r.get("title") or "",
                            "hit_title": row.get("hit_title") or "", "type": r.get("type") or "",
                            "year": r.get("year") or "", "url": r.get("url") or ""})
        return out

    async def series(self, series_id: int) -> dict:
        """{id, title, titles, type, url, status_text, latest_chapter}."""
        r = await self._request("GET", f"/series/{int(series_id)}")
        return {"id": int(r.get("series_id") or series_id), "title": r.get("title") or "",
                "titles": [a.get("title") or "" for a in r.get("associated") or []], "type": r.get("type") or "",
                "url": r.get("url") or "", "status_text": r.get("status") or "",
                "latest_chapter": float(r.get("latest_chapter") or 0)}
