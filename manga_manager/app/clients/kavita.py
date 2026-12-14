"""Async Kavita client (httpx)."""
from __future__ import annotations

import httpx

from ..cache import TTLCache


class KavitaError(Exception):
    pass


LIBRARY_TYPES = {0: "manga", 1: "comic", 2: "book", 3: "image", 4: "lightNovel", 5: "comicVine"}


class AsyncKavitaClient:
    def __init__(self, base_url: str, api_key: str, *, cache: TTLCache | None = None, plugin_name: str = "MangaManager",
                 timeout: float = 60.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.plugin_name = plugin_name
        self.cache = cache or TTLCache()
        self._token: str | None = None
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def authenticate(self) -> None:
        if not self.configured:
            raise KavitaError("Kavita is not configured (KAVITA_URL / KAVITA_API_KEY).")
        try:
            resp = await self._http.post(f"{self.base_url}/api/Plugin/authenticate",
                                         params={"apiKey": self.api_key, "pluginName": self.plugin_name})
        except httpx.HTTPError as exc:
            raise KavitaError(f"Kavita is unreachable at {self.base_url}: {exc}") from exc
        if resp.status_code >= 400:
            raise KavitaError(f"Kavita authentication failed (HTTP {resp.status_code}). Check KAVITA_API_KEY.")
        token = (resp.json() or {}).get("token")
        if not token:
            raise KavitaError("Kavita authentication returned no token.")
        self._token = token

    async def request(self, method: str, path: str, *, _retry: bool = True, **kwargs) -> httpx.Response:
        if not self._token:
            await self.authenticate()
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {self._token}"}
        try:
            resp = await self._http.request(method, f"{self.base_url}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise KavitaError(f"Kavita request {method} {path} failed: {exc}") from exc
        if resp.status_code == 401 and _retry:
            self._token = None
            return await self.request(method, path, _retry=False, **kwargs)
        if resp.status_code >= 400:
            raise KavitaError(f"Kavita {method} {path} failed: HTTP {resp.status_code} {resp.text[:300]}")
        return resp

    async def libraries(self) -> list[dict]:
        """[{id, name, type, folders: [path]}] (cached)."""
        async def load():
            raw = (await self.request("GET", "/api/Library/libraries")).json()
            return [{"id": int(d["id"]), "name": d.get("name", ""),
                     "type": LIBRARY_TYPES.get(d.get("type"), str(d.get("type"))),
                     "folders": list(d.get("folders") or [])} for d in raw]
        return await self.cache.get("kavita:libraries", load)

    async def all_series(self) -> list[dict]:
        """Every series visible to the API user, as raw DTOs (cached)."""
        async def load():
            body = {"statements": [], "combination": 1, "sortOptions": {"sortField": 1, "isAscending": True},
                    "limitTo": 0}
            resp = await self.request("POST", "/api/Series/all-v2", params={"PageNumber": 1, "PageSize": 0}, json=body)
            return resp.json()
        return await self.cache.get("kavita:series", load)

    async def scan_library(self, library_id: int, force: bool = False) -> None:
        await self.request("POST", "/api/Library/scan", params={"libraryId": library_id, "force": str(force).lower()})
        self.cache.invalidate("kavita:series")
