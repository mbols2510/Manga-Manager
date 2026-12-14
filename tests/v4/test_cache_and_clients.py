import asyncio

import httpx
import pytest

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient, KavitaError
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient, SuwayomiError


async def test_cache_ttl_and_single_flight():
    now = [0.0]
    cache = TTLCache(10, clock=lambda: now[0])
    calls = []

    async def loader():
        calls.append(1)
        await asyncio.sleep(0.01)
        return len(calls)

    results = await asyncio.gather(*(cache.get("k", loader) for _ in range(5)))
    assert results == [1] * 5 and len(calls) == 1
    now[0] = 9.9
    assert await cache.get("k", loader) == 1
    now[0] = 10.1
    assert await cache.get("k", loader) == 2
    cache.invalidate("k")
    assert await cache.get("k", loader) == 3


async def test_kavita_libraries_cached_and_typed(kavita, kstate):
    libs = await kavita.libraries()
    await kavita.libraries()
    assert [(l["id"], l["type"]) for l in libs] == [(1, "manga"), (2, "lightNovel")]
    assert libs[0]["folders"] == ["/manga/Regular"]
    assert kstate["calls"].count(("GET", "/api/Library/libraries")) == 1
    assert kstate["auths"] == 1


async def test_kavita_reauthenticates_on_401(kavita, kstate):
    kstate["expire_once"] = True
    await kavita.libraries()
    assert kstate["auths"] == 2


async def test_kavita_not_configured_and_http_errors():
    with pytest.raises(KavitaError, match="not configured"):
        await AsyncKavitaClient("", "").libraries()
    bad = AsyncKavitaClient("http://k.test", "key", transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(KavitaError, match="authentication failed"):
        await bad.libraries()


async def test_kavita_unreachable():
    def boom(request):
        raise httpx.ConnectError("down")
    with pytest.raises(KavitaError, match="unreachable"):
        await AsyncKavitaClient("http://k.test", "key", transport=httpx.MockTransport(boom)).libraries()


async def test_series_cache_shared_between_clients_and_invalidated_by_scan(kavita, kstate):
    await kavita.all_series()
    await kavita.all_series()
    assert kstate["calls"].count(("POST", "/api/Series/all-v2")) == 1
    kavita.cache.invalidate()
    await kavita.all_series()
    assert kstate["calls"].count(("POST", "/api/Series/all-v2")) == 2


async def test_suwayomi_categories_and_library_cached(suwayomi, sstate):
    cats = await suwayomi.categories()
    await suwayomi.categories()
    assert [(c["id"], c["name"], c["manga_count"]) for c in cats][:2] == [(1, "Regular", 12), (2, "Novels", 3)]
    lib = await suwayomi.library()
    assert lib[0]["categories"] == ["Regular"] and lib[0]["source"] == "S"
    assert len(sstate["calls"]) == 2


async def test_suwayomi_errors():
    with pytest.raises(SuwayomiError, match="not configured"):
        await AsyncSuwayomiClient("").categories()
    for status, text in ((401, "credentials"), (500, "HTTP 500")):
        c = AsyncSuwayomiClient("http://s.test", transport=httpx.MockTransport(lambda r, s=status: httpx.Response(s)))
        with pytest.raises(SuwayomiError, match=text):
            await c.categories()
    c = AsyncSuwayomiClient("http://s.test", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"errors": [{"message": "x"}]})))
    with pytest.raises(SuwayomiError, match="GraphQL error"):
        await c.categories()
