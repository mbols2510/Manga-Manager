"""The two queries this release added, parsed from Suwayomi's answer shape (checked against a real server)."""
import httpx

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient


def client(data):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"data": data}))
    return AsyncSuwayomiClient("http://s.test", cache=TTLCache(0), transport=transport)


async def test_library_status():
    nodes = [{"id": 1, "status": "ONGOING", "highestNumberedChapter": {"chapterNumber": 148.0}},
             {"id": 2, "status": "UNKNOWN", "highestNumberedChapter": None}]
    assert await client({"mangas": {"nodes": nodes}}).library_status() == {1: ("ONGOING", 148.0), 2: ("UNKNOWN", 0.0)}


async def test_update_status():
    data = {"lastUpdateTimestamp": {"timestamp": "1798021879187"}, "libraryUpdateStatus": {
        "jobsInfo": {"isRunning": False},
        "mangaUpdates": [{"status": "FAILED", "manga": {"title": "T", "source": {"displayName": "Kagane (EN)"}}},
                         {"status": "COMPLETE", "manga": {"title": "U", "source": None}}]}}
    out = await client(data).update_status()
    assert out["stamp"] == "1798021879187" and out["running"] is False
    assert out["updates"][0] == {"status": "FAILED", "title": "T", "source": "Kagane (EN)"}
