"""Async Kavita client (httpx)."""
from __future__ import annotations

import base64

import httpx

from ..cache import TTLCache


class KavitaError(Exception):
    pass


def activity_is_busy(body) -> bool:
    """Does a /api/Server/activity answer mean a scan is running or queued?

    Kavita 0.9.2 answers with `running`, `scheduled` (delayed scans), `scheduledTotal` and `scheduledFolderScans`, plus
    always-filled informational lists (`upcoming` cron jobs, `recentJobs`, `recentEntries`) that must NOT count.
    Older dev builds only returned lists of pending work, where any non-empty list meant busy."""
    if not isinstance(body, dict):
        return bool(body)
    keys = ("running", "scheduled", "scheduledTotal", "scheduledFolderScans")
    if any(k in body for k in keys):
        return any(bool(body.get(k)) if isinstance(body.get(k), (list, int, float)) else False for k in keys)
    return any(isinstance(v, list) and v for v in body.values())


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

    async def request(self, method: str, path: str, *, _retry: bool = True, check: bool = True,
                      **kwargs) -> httpx.Response:
        if not self._token:
            await self.authenticate()
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {self._token}"}
        try:
            resp = await self._http.request(method, f"{self.base_url}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise KavitaError(f"Kavita request {method} {path} failed: {exc}") from exc
        if resp.status_code == 401 and _retry:
            self._token = None
            return await self.request(method, path, _retry=False, check=check, **kwargs)
        if check and resp.status_code >= 400:
            raise KavitaError(f"Kavita {method} {path} failed: HTTP {resp.status_code} {resp.text[:300]}")
        return resp

    async def libraries(self, *, wait: float | None = None) -> list[dict]:
        """[{id, name, type, folders: [path]}] (cached). `wait`: for page renders, give up after that many seconds
        (or serve the stale list at once) and return [] instead of blocking the page on a slow Kavita."""
        async def load():
            raw = (await self.request("GET", "/api/Library/libraries")).json()
            return [{"id": int(d["id"]), "name": d.get("name", ""),
                     "type": LIBRARY_TYPES.get(d.get("type"), str(d.get("type"))),
                     "folders": list(d.get("folders") or [])} for d in raw]
        if wait is not None:
            return await self.cache.get_soft("kavita:libraries", load, wait, [])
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

    async def ping(self) -> None:
        """Cheap reachability + auth check that bypasses the cache (used by the connection guard)."""
        await self.request("GET", "/api/Library/libraries")

    async def scan_series(self, library_id: int, series_id: int) -> None:
        await self.request("POST", "/api/Series/scan",
                           json={"libraryId": library_id, "seriesId": series_id, "forceUpdate": False})

    SCAN_TASKS = ("ScanSeries", "ScanLibrary", "ScanLibraries", "ScanFolder")
    _activity_supported: bool | None = None

    async def is_scan_busy(self) -> bool:
        """True while Kavita runs (or has queued) a scan. Raises KavitaError when that cannot be told.

        /api/Server/activity (0.9.2+) also lists delayed scans; it is used when present and skipped for good
        after a 404. /api/Server/is-task-running only knows running/queued tasks. Needs an admin user."""
        if self._activity_supported is not False:
            resp = await self.request("GET", "/api/Server/activity", check=False)
            if resp.status_code == 404:
                self._activity_supported = False
            elif resp.status_code >= 400:
                raise KavitaError(f"Kavita reading scan activity failed: HTTP {resp.status_code}")
            else:
                self._activity_supported = True
                busy = activity_is_busy(resp.json())
                if busy:
                    return True
        for task in self.SCAN_TASKS:
            resp = await self.request("GET", "/api/Server/is-task-running",
                                      params={"methodName": task, "queue": "scan"})
            if resp.json() is True:
                return True
        return False

    async def media_errors(self) -> list[dict]:
        """Kavita's "Media Issues" page: files it could not read (`filePath`, `comment`, `details`, `extension`...)."""
        body = (await self.request("GET", "/api/Server/media-errors")).json()
        return [e for e in body if isinstance(e, dict)] if isinstance(body, list) else []

    async def series_metadata(self, series_id: int) -> dict:
        return (await self.request("GET", "/api/Series/metadata", params={"seriesId": series_id})).json()

    async def update_series_metadata(self, metadata: dict) -> None:
        """`metadata` is the whole object series_metadata returned, edited: Kavita replaces it as given."""
        await self.request("POST", "/api/Series/metadata", json={"seriesMetadata": metadata})

    async def series_chapters(self, series_id: int) -> list[dict]:
        """Flat chapter list as Kavita reports it (id, volumeId, pages, pagesRead, files). Never cached."""
        resp = await self.request("GET", "/api/Series/volumes", params={"seriesId": series_id})
        return [{**ch, "volumeId": ch.get("volumeId", vol.get("id"))}
                for vol in resp.json() or [] for ch in vol.get("chapters") or []]

    async def set_chapter_progress(self, library_id: int, series_id: int, volume_id: int, chapter_id: int,
                                   page: int) -> None:
        await self.request("POST", "/api/Reader/progress",
                           json={"libraryId": library_id, "seriesId": series_id, "volumeId": volume_id,
                                 "chapterId": chapter_id, "pageNum": page})

    async def mark_chapter_read(self, series_id: int, chapter_id: int) -> None:
        await self.request("POST", "/api/Reader/mark-multiple-read",
                           json={"seriesId": series_id, "volumeIds": [], "chapterIds": [chapter_id]})

    _upload_by_file_supported: bool | None = None

    async def upload_series_cover(self, series_id: int, image: bytes, lock: bool = True,
                                  mime: str = "image/png") -> str:
        """Set a series cover; returns the method used ('file' or 'base64' for Kavita < 0.9.1)."""
        if self._upload_by_file_supported is not False:
            ext = mime.split("/")[-1].replace("jpeg", "jpg")
            resp = await self.request("POST", "/api/Upload/upload-by-file", check=False,
                                      files={"file": (f"series{series_id}.{ext}", image, mime)})
            if resp.status_code in (404, 405):
                self._upload_by_file_supported = False
            elif resp.status_code >= 400:
                raise KavitaError(f"Kavita staging cover for series {series_id} failed: HTTP {resp.status_code}")
            else:
                self._upload_by_file_supported = True
                file_name = resp.text.strip().strip('"')
                await self.request("POST", "/api/Upload/series",
                                   json={"id": series_id, "fileName": file_name, "url": "", "lockCover": lock})
                return "file"
        await self.request("POST", "/api/Upload/series",
                           json={"id": series_id, "url": base64.b64encode(image).decode("ascii"), "lockCover": lock})
        return "base64"

    async def series_cover(self, series_id: int) -> tuple[bytes, str]:
        """(image bytes, content type) of a series cover (novels: made from the epub)."""
        resp = await self.request("GET", "/api/Image/series-cover", params={"seriesId": series_id})
        return resp.content, (resp.headers.get("content-type") or "image/png").split(";")[0]
