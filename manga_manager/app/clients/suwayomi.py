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
  id title thumbnailUrl source { id displayName } categories { nodes { id name } } } } }
"""


ACTIVITY_QUERY = """
query Activity($first: Int!, $offset: Int!) { mangas(condition: {inLibrary: true}, first: $first, offset: $offset) {
  totalCount nodes { id title source { id displayName } categories { nodes { name } }
  chapters { nodes { uploadDate fetchedAt } } } } }
"""

DOWNLOAD_QUEUE_QUERY = """
query DownloadQueue { downloadStatus { queue { state manga { id title } } } }
"""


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

    async def graphql(self, query: str, variables: dict | None = None) -> dict:
        if not self.configured:
            raise SuwayomiError("Suwayomi is not configured (SUWAYOMI_URL).")
        try:
            resp = await self._http.post(f"{self.base_url}/api/graphql",
                                         json={"query": query, "variables": variables or {}})
        except httpx.HTTPError as exc:
            raise SuwayomiError(f"Suwayomi is unreachable: {exc}") from exc
        if resp.status_code == 401:
            raise SuwayomiError("Suwayomi rejected the credentials (HTTP 401).")
        if resp.status_code >= 400:
            raise SuwayomiError(f"Suwayomi GraphQL returned HTTP {resp.status_code}: {resp.text[:300]}")
        payload = resp.json()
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
        """In-library manga: [{id, title, source, thumbnail_url, categories: [name]}] (cached)."""
        async def load():
            nodes = (await self.graphql(LIBRARY_QUERY)).get("mangas", {}).get("nodes", [])
            return [{"id": int(n["id"]), "title": n.get("title") or "", "thumbnail_url": n.get("thumbnailUrl"),
                     "source": (n.get("source") or {}).get("displayName") or "",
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
