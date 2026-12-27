"""Async Suwayomi client (GraphQL over httpx)."""
from __future__ import annotations

import httpx

from ..cache import TTLCache


class SuwayomiError(Exception):
    pass


CATEGORIES_QUERY = """
query Categories { categories { nodes { id name order default mangas { totalCount } } } }
"""

LIBRARY_QUERY = """
query Library { mangas(condition: {inLibrary: true}) { nodes {
  id title thumbnailUrl sourceId inLibraryAt source { id displayName extension { isObsolete } }
  categories { nodes { id name } } } } }
"""


ACTIVITY_QUERY = """
query Activity($first: Int!, $offset: Int!) { mangas(condition: {inLibrary: true}, first: $first, offset: $offset) {
  totalCount nodes { id title source { id displayName } categories { nodes { name } }
  chapters { nodes { uploadDate fetchedAt } } } } }
"""

DOWNLOAD_QUEUE_QUERY = """
query DownloadQueue { downloadStatus { queue { state manga { id title } } } }
"""


LIBRARY_SOURCES_QUERY = """
query Sources { mangas(condition: {inLibrary: true}) { nodes { id title source { displayName } } } }
"""

CHAPTERS_QUERY = """
query Chapters($ids: [Int!]!) { mangas(filter: {id: {in: $ids}}) { nodes { id title source { displayName }
  chapters { nodes { id name chapterNumber scanlator isDownloaded } } } } }
"""

LIBRARY_STATUS_QUERY = """
query Status { mangas(condition: {inLibrary: true}) { nodes { id status highestNumberedChapter { chapterNumber } } } }
"""

UPDATE_STATUS_QUERY = """
query Health { lastUpdateTimestamp { timestamp } libraryUpdateStatus { jobsInfo { isRunning }
  mangaUpdates { status manga { title source { displayName } } } } }
"""

ALL_IDS_QUERY = "query AllIds { mangas { nodes { id } } }"

ENQUEUE_MUTATION = """
mutation Enqueue($ids: [Int!]!) { enqueueChapterDownloads(input: {ids: $ids}) { downloadStatus { state } } }
"""

DELETE_DOWNLOADS_MUTATION = """
mutation Drop($ids: [Int!]!) { deleteDownloadedChapters(input: {ids: $ids}) { chapters { id } } }
"""

SCAN_LIBRARY_QUERY = """
query ScanLibrary($first: Int!, $offset: Int!) { mangas(condition: {inLibrary: true}, first: $first, offset: $offset) {
  totalCount nodes { id title sourceId status updateStrategy unreadCount lastReadChapter { id } source { displayName }
  categories { nodes { id name includeInUpdate } } chapters { nodes { id isDownloaded } } } } }
"""

FETCH_CHAPTERS_MUTATION = """
mutation Fetch($id: Int!) { fetchMangaAndChapters(input: {id: $id, fetchChapters: true, fetchManga: false}) {
  chapters { id name chapterNumber isDownloaded } } }
"""

_SETTINGS_FIELDS = """globalUpdateInterval autoDownloadNewChapters excludeNotStarted excludeCompleted
  excludeUnreadChapters excludeEntryWithUnreadChapters maxSourcesInParallel"""
SERVER_SETTINGS_QUERY = "query Settings { settings { %s } }" % _SETTINGS_FIELDS
SET_SETTINGS_MUTATION = """
mutation SetSettings($settings: PartialSettingsTypeInput!) { setSettings(input: {settings: $settings}) {
  clientMutationId } }
"""

QUEUE_QUERY = """
query Queue { downloadStatus { state queue { state progress tries chapter { id name } manga { id title } } } }
"""
DEQUEUE_MUTATION = """
mutation Dequeue($ids: [Int!]!) { dequeueChapterDownloads(input: {ids: $ids}) { clientMutationId } }
"""
REORDER_MUTATION = """
mutation Top($id: Int!) { reorderChapterDownload(input: {chapterId: $id, to: 0}) { clientMutationId } }
"""

SOURCE_LIST_QUERY = "query SourceList { sources { nodes { id name lang iconUrl extension { pkgName } } } }"
EXTENSIONS_QUERY = """
query Extensions { extensions { nodes { pkgName name lang versionName hasUpdate isObsolete isInstalled } } }
"""
UPDATE_EXTENSIONS_MUTATION = """
mutation Update($ids: [String!]!) { updateExtensions(input: {ids: $ids, patch: {update: true}}) { clientMutationId } }
"""
ICON_PATH = "/api/v1/extension/icon/"
ICON_LIMIT = 512 * 1024
SLOW_TIMEOUT = 120.0     # calls that make Suwayomi go out to a source or an extension store

CATEGORY_FLAGS_QUERY = "query CategoryFlags { categories { nodes { id name includeInUpdate includeInDownload } } }"
SET_CATEGORY_MUTATION = """
mutation SetCategory($id: Int!, $inUpdate: IncludeOrExclude!, $inDownload: IncludeOrExclude!) {
  updateCategory(input: {id: $id, patch: {includeInUpdate: $inUpdate, includeInDownload: $inDownload}}) {
    clientMutationId } }
"""


def source_label(manga: dict) -> str:
    return manga["source"] or f"Missing source (id {manga['source_id']})"


def _deprecation(node: dict) -> str:
    if "source" in node and node["source"] is None:
        return "missing"
    extension = (node.get("source") or {}).get("extension") or {}
    return "obsolete" if extension.get("isObsolete") else ""


class AsyncSuwayomiClient:
    def __init__(self, base_url: str, username: str = "", password: str = "", *, cache: TTLCache | None = None,
                 timeout: float = 30.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.cache = cache or TTLCache()
        auth = httpx.BasicAuth(username, password) if username else None
        self._http = httpx.AsyncClient(timeout=timeout, auth=auth, transport=transport)

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def graphql(self, query: str, variables: dict | None = None, timeout: float | None = None) -> dict:
        if not self.configured:
            raise SuwayomiError("Suwayomi is not configured (SUWAYOMI_URL).")
        try:
            resp = await self._http.post(f"{self.base_url}/api/graphql",
                                         json={"query": query, "variables": variables or {}},
                                         timeout=timeout or httpx.USE_CLIENT_DEFAULT)
        except httpx.HTTPError as exc:
            raise SuwayomiError(f"Suwayomi is unreachable: {exc}") from exc
        if resp.status_code == 401:
            raise SuwayomiError("Suwayomi rejected the credentials (HTTP 401).")
        if resp.status_code >= 400:
            raise SuwayomiError(f"Suwayomi GraphQL returned HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            payload = resp.json()
        except ValueError as exc:      # a login page or proxy error instead of Suwayomi
            raise SuwayomiError("Suwayomi did not answer with JSON. Check SUWAYOMI_URL.") from exc
        if payload.get("errors"):
            raise SuwayomiError(f"Suwayomi GraphQL error: {payload['errors']}")
        return payload.get("data") or {}

    async def categories(self) -> list[dict]:
        """[{id, name, order, default, manga_count}] (cached)."""
        async def load():
            nodes = (await self.graphql(CATEGORIES_QUERY)).get("categories", {}).get("nodes", [])
            return [{"id": int(n["id"]), "name": n.get("name", ""), "order": n.get("order"),
                     "default": bool(n.get("default")),
                     "manga_count": int((n.get("mangas") or {}).get("totalCount") or 0)} for n in nodes]
        return await self.cache.get("suwayomi:categories", load)

    async def library(self) -> list[dict]:
        """In-library manga: [{id, title, source, source_id, deprecated, thumbnail_url, added, categories: [name]}] (cached).
        `added` is when the manga went into the library (epoch seconds, 0 when unknown).
        `deprecated` is "", "obsolete" (Suwayomi marks the extension obsolete) or "missing" (the source is gone)."""
        async def load():
            nodes = (await self.graphql(LIBRARY_QUERY)).get("mangas", {}).get("nodes", [])
            return [{"id": int(n["id"]), "title": n.get("title") or "", "thumbnail_url": n.get("thumbnailUrl"),
                     "source": (n.get("source") or {}).get("displayName") or "",
                     "source_id": str(n.get("sourceId") or (n.get("source") or {}).get("id") or ""),
                     "deprecated": _deprecation(n), "added": int(n.get("inLibraryAt") or 0),
                     "categories": [c["name"] for c in (n.get("categories") or {}).get("nodes", [])]} for n in nodes]
        return await self.cache.get("suwayomi:library", load)

    async def library_activity(self, batch: int = 40) -> list[dict]:
        """Every in-library manga with the newest chapter dates, fetched in batches (never cached; it is big):
        [{id, title, source, categories: [name], last_upload_ms, last_fetch_ms, chapters}]. Dates are epoch
        milliseconds (0 when unknown); every chapter counts, not only the highest-numbered one, because an
        official version of an older chapter is often uploaded later."""
        out: list[dict] = []
        offset, total = 0, None
        while total is None or offset < total:
            page = (await self.graphql(ACTIVITY_QUERY, {"first": batch, "offset": offset})).get("mangas") or {}
            nodes = page.get("nodes") or []
            total = int(page.get("totalCount") or 0)
            for n in nodes:
                ch = (n.get("chapters") or {}).get("nodes") or []
                uploads = [int(c["uploadDate"]) for c in ch if str(c.get("uploadDate") or "0").lstrip("-").isdigit()]
                fetches = [int(c["fetchedAt"]) for c in ch if str(c.get("fetchedAt") or "0").lstrip("-").isdigit()]
                out.append({"id": int(n["id"]), "title": n.get("title") or "",
                            "source": (n.get("source") or {}).get("displayName") or "",
                            "categories": [c["name"] for c in (n.get("categories") or {}).get("nodes", [])],
                            "last_upload_ms": max(uploads, default=0),
                            "last_fetch_ms": max(fetches, default=0) * 1000,   # fetchedAt is in seconds
                            "chapters": len(ch)})
            if not nodes:
                break
            offset += len(nodes)
        return out

    async def library_chapters(self, ids: list[int], batch: int = 25) -> list[dict]:
        """Chapters of the given manga, never cached: [{id, title, source, chapters: [{id, number, scanlator,
        downloaded}]}]."""
        out: list[dict] = []
        for i in range(0, len(ids), batch):
            nodes = (await self.graphql(CHAPTERS_QUERY, {"ids": ids[i:i + batch]})).get("mangas", {}).get("nodes", [])
            for n in nodes:
                out.append({"id": int(n["id"]), "title": n.get("title") or "",
                            "source": (n.get("source") or {}).get("displayName") or "",
                            "chapters": [{"id": int(c["id"]), "number": float(c.get("chapterNumber") or 0),
                                          "name": c.get("name") or "",
                                          "scanlator": c.get("scanlator") or "", "downloaded": bool(c.get("isDownloaded"))}
                                         for c in (n.get("chapters") or {}).get("nodes", [])]})
        return out

    async def library_status(self) -> dict[int, tuple[str, float]]:
        """{manga id: (publication status, highest chapter number)} of the library. Never cached."""
        nodes = (await self.graphql(LIBRARY_STATUS_QUERY)).get("mangas", {}).get("nodes", [])
        return {int(n["id"]): (n.get("status") or "",
                               float((n.get("highestNumberedChapter") or {}).get("chapterNumber") or 0)) for n in nodes}

    async def update_status(self) -> dict:
        """Suwayomi's last library update: {stamp, running, updates: [{status, title, source}]}. Never cached."""
        data = await self.graphql(UPDATE_STATUS_QUERY)
        status = data.get("libraryUpdateStatus") or {}
        return {"stamp": (data.get("lastUpdateTimestamp") or {}).get("timestamp"),
                "running": bool((status.get("jobsInfo") or {}).get("isRunning")),
                "updates": [{"status": u.get("status"), "title": (u.get("manga") or {}).get("title") or "",
                             "source": ((u.get("manga") or {}).get("source") or {}).get("displayName") or ""}
                            for u in status.get("mangaUpdates") or []]}

    async def all_manga_ids(self) -> set[int]:
        """Every manga id Suwayomi still knows, in the library or not. Never cached."""
        nodes = (await self.graphql(ALL_IDS_QUERY)).get("mangas", {}).get("nodes", [])
        return {int(n["id"]) for n in nodes}

    async def enqueue_downloads(self, chapter_ids: list[int]) -> None:
        if chapter_ids:
            # Suwayomi answers once every id shows up in its queue, which can take 30 s
            await self.graphql(ENQUEUE_MUTATION, {"ids": chapter_ids}, timeout=SLOW_TIMEOUT)

    async def delete_downloads(self, chapter_ids: list[int]) -> None:
        if chapter_ids:
            await self.graphql(DELETE_DOWNLOADS_MUTATION, {"ids": chapter_ids})

    async def ping(self) -> None:
        await self.graphql("{ __typename }")

    async def download_queue(self) -> list[dict]:
        """Chapters still queued/downloading: [{state, manga: {id, title}}]. Never cached."""
        data = await self.graphql(DOWNLOAD_QUEUE_QUERY)
        return list((data.get("downloadStatus") or {}).get("queue") or [])

    async def download_thumbnail(self, manga_id: int) -> bytes | None:
        """Cover via Suwayomi's REST endpoint (only when the thumbnail file is not on disk)."""
        try:
            resp = await self._http.get(f"{self.base_url}/api/v1/manga/{manga_id}/thumbnail")
        except httpx.HTTPError:
            return None
        return resp.content if resp.status_code < 400 and resp.content else None

    # ------------------------------------------------------------------ scanning
    async def scan_library(self, batch: int = 40) -> list[dict]:
        """In-library manga with what the scan's skip rules need. Paged, never cached."""
        out: list[dict] = []
        offset, total = 0, None
        while total is None or offset < total:
            page = (await self.graphql(SCAN_LIBRARY_QUERY, {"first": batch, "offset": offset})).get("mangas") or {}
            nodes = page.get("nodes") or []
            total = int(page.get("totalCount") or 0)
            for n in nodes:
                chapters = (n.get("chapters") or {}).get("nodes") or []
                ids = {int(c["id"]) for c in chapters}
                out.append({"id": int(n["id"]), "title": n.get("title") or "",
                            "source_id": str(n.get("sourceId") or ""),
                            "source": (n.get("source") or {}).get("displayName") or "",
                            "status": n.get("status") or "",
                            "categories": [{"id": int(c["id"]), "name": c.get("name") or "",
                                            "include": c.get("includeInUpdate") or "UNSET"}
                                           for c in (n.get("categories") or {}).get("nodes") or []],
                            "unread": int(n.get("unreadCount") or 0), "started": bool(n.get("lastReadChapter")),
                            "chapter_count": len(ids), "chapter_ids": ids,
                            "downloaded_ids": {int(c["id"]) for c in chapters if c.get("isDownloaded")},
                            "update_strategy": n.get("updateStrategy") or ""})
            if not nodes:
                break
            offset += len(nodes)
        return out

    async def fetch_chapters(self, manga_id: int) -> list[dict]:
        """Ask the source for the manga's chapters (Suwayomi stores them): [{id, number, name, downloaded}]."""
        data = await self.graphql(FETCH_CHAPTERS_MUTATION, {"id": manga_id}, timeout=SLOW_TIMEOUT)
        return [{"id": int(c["id"]), "number": float(c.get("chapterNumber") or 0), "name": c.get("name") or "",
                 "downloaded": bool(c.get("isDownloaded"))}
                for c in (data.get("fetchMangaAndChapters") or {}).get("chapters") or []]

    async def server_settings(self) -> dict:
        """Suwayomi's update and download settings, under its own names."""
        return dict((await self.graphql(SERVER_SETTINGS_QUERY)).get("settings") or {})

    async def set_server_settings(self, **values) -> None:
        await self.graphql(SET_SETTINGS_MUTATION, {"settings": values})

    # ------------------------------------------------------------------ downloader
    async def queue(self) -> dict:
        """{state: STARTED|STOPPED, items: [{chapter_id, manga_id, title, chapter, state, progress, tries}]}."""
        status = (await self.graphql(QUEUE_QUERY)).get("downloadStatus") or {}
        return {"state": status.get("state") or "",
                "items": [{"chapter_id": int(q["chapter"]["id"]), "manga_id": int(q["manga"]["id"]),
                           "title": q["manga"].get("title") or "", "chapter": q["chapter"].get("name") or "",
                           "state": q.get("state") or "", "progress": float(q.get("progress") or 0),
                           "tries": int(q.get("tries") or 0)} for q in status.get("queue") or []]}

    async def start_downloader(self) -> None:
        await self.graphql("mutation { startDownloader(input: {}) { clientMutationId } }")

    async def stop_downloader(self) -> None:
        await self.graphql("mutation { stopDownloader(input: {}) { clientMutationId } }")

    async def clear_downloader(self) -> None:
        await self.graphql("mutation { clearDownloader(input: {}) { clientMutationId } }")

    async def dequeue(self, chapter_ids: list[int]) -> None:
        if chapter_ids:
            await self.graphql(DEQUEUE_MUTATION, {"ids": chapter_ids})

    async def move_to_top(self, chapter_id: int) -> None:
        await self.graphql(REORDER_MUTATION, {"id": chapter_id})

    # ------------------------------------------------------------------ sources and extensions
    async def sources(self) -> list[dict]:
        """[{id, name, lang, icon_url, pkg}] (cached). Ids are too big for a number: kept as strings."""
        async def load():
            nodes = (await self.graphql(SOURCE_LIST_QUERY)).get("sources", {}).get("nodes", [])
            return [{"id": str(n["id"]), "name": n.get("name") or "", "lang": n.get("lang") or "",
                     "icon_url": n.get("iconUrl") or "", "pkg": (n.get("extension") or {}).get("pkgName") or ""}
                    for n in nodes]
        return await self.cache.get("suwayomi:sources", load)

    async def source_icon(self, source_id: str) -> tuple[bytes, str] | None:
        """(image, mime) of a source's icon. Only Suwayomi's own icon path is fetched."""
        url = next((s["icon_url"] for s in await self.sources() if s["id"] == source_id), "")
        if not url.startswith(ICON_PATH) or ".." in url or "%" in url:
            return None
        data = bytearray()
        try:
            async with self._http.stream("GET", f"{self.base_url}{url}") as resp:
                mime = resp.headers.get("content-type", "").split(";")[0].strip()
                if resp.status_code != 200 or not mime.startswith("image/"):
                    return None
                async for chunk in resp.aiter_bytes():
                    data += chunk
                    if len(data) > ICON_LIMIT:
                        return None
        except httpx.HTTPError:
            return None
        return bytes(data), mime

    async def extensions(self) -> list[dict]:
        """[{pkg, name, lang, version, has_update, obsolete, installed}]. Never cached."""
        nodes = (await self.graphql(EXTENSIONS_QUERY)).get("extensions", {}).get("nodes", [])
        return [{"pkg": n["pkgName"], "name": n.get("name") or "", "lang": n.get("lang") or "",
                 "version": n.get("versionName") or "", "has_update": bool(n.get("hasUpdate")),
                 "obsolete": bool(n.get("isObsolete")), "installed": bool(n.get("isInstalled"))} for n in nodes]

    async def refresh_extensions(self) -> None:
        await self.graphql("mutation { fetchExtensions(input: {}) { clientMutationId } }", timeout=SLOW_TIMEOUT)

    async def update_extensions(self, pkgs: list[str]) -> None:
        if pkgs:
            await self.graphql(UPDATE_EXTENSIONS_MUTATION, {"ids": pkgs}, timeout=SLOW_TIMEOUT)
            self.cache.invalidate()

    # ------------------------------------------------------------------ categories
    async def category_flags(self) -> list[dict]:
        """[{id, name, in_update, in_download}] with EXCLUDE|INCLUDE|UNSET. Never cached."""
        nodes = (await self.graphql(CATEGORY_FLAGS_QUERY)).get("categories", {}).get("nodes", [])
        return [{"id": int(n["id"]), "name": n.get("name") or "", "in_update": n.get("includeInUpdate") or "UNSET",
                 "in_download": n.get("includeInDownload") or "UNSET"} for n in nodes]

    async def set_category(self, category_id: int, in_update: str, in_download: str) -> None:
        await self.graphql(SET_CATEGORY_MUTATION,
                           {"id": category_id, "inUpdate": in_update, "inDownload": in_download})
