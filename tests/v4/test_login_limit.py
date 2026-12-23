"""Audit S1-S3: the login limit on /login and HTTP Basic, and the addresses it relies on."""
import asyncio

import httpx
import pytest

from manga_manager.app.login_limit import Blocked, LoginLimiter


def fail():
    async def verify():
        await asyncio.sleep(0)
        return None
    return verify


def ok():
    async def verify():
        await asyncio.sleep(0)
        return "user"
    return verify


async def guess(limiter, ip, name="admin", verify=None):
    try:
        return "ok" if await limiter.check(ip, name, verify or fail()) else "wrong"
    except Blocked:
        return "blocked"


async def test_eight_failures_per_address_and_name():
    lim = LoginLimiter()
    assert [await guess(lim, "1.1.1.1") for _ in range(9)] == ["wrong"] * 8 + ["blocked"]
    assert await guess(lim, "1.1.1.1", verify=ok()) == "blocked"
    assert await guess(lim, "2.2.2.2") == "wrong"


async def test_parallel_guesses_do_not_slip_past():
    lim = LoginLimiter()
    got = await asyncio.gather(*(guess(lim, "1.1.1.1") for _ in range(20)))
    assert got.count("wrong") == 8 and got.count("blocked") == 12


async def test_parallel_correct_requests_all_succeed():
    lim = LoginLimiter()
    assert await asyncio.gather(*(guess(lim, "1.1.1.1", verify=ok()) for _ in range(40))) == ["ok"] * 40


async def test_name_variants_share_one_counter():
    lim = LoginLimiter()
    for name in ["admin", "Admin", " admin ", "ADMIN"] * 2:
        await guess(lim, "1.1.1.1", name)
    assert await guess(lim, "1.1.1.1", "admin") == "blocked"


async def test_thirty_failures_per_name_across_addresses():
    lim = LoginLimiter()
    got = [await guess(lim, f"10.0.{i}.1") for i in range(31)]
    assert got == ["wrong"] * 30 + ["blocked"]
    assert await guess(lim, "9.9.9.9", "someone-else") == "wrong"


async def test_parallel_guesses_from_many_addresses_stop_at_thirty():
    lim = LoginLimiter()
    got = await asyncio.gather(*(guess(lim, f"10.0.{i}.1") for i in range(50)))
    assert got.count("wrong") == 30


async def test_known_and_home_addresses_skip_the_name_cap():
    lim = LoginLimiter()
    assert await guess(lim, "5.5.5.5", verify=ok()) == "ok"
    lim.home_ip = "7.7.7.7"
    for i in range(30):
        await guess(lim, f"10.0.{i}.1")
    assert await guess(lim, "8.8.8.8", verify=ok()) == "blocked"
    assert await guess(lim, "5.5.5.5", verify=ok()) == "ok"
    assert await guess(lim, "7.7.7.7", verify=ok()) == "ok"
    # exempt from the name cap only
    assert [await guess(lim, "7.7.7.7") for _ in range(9)][-1] == "blocked"


async def test_failures_expire_and_the_table_stays_small():
    now = [0.0]
    lim = LoginLimiter(clock=lambda: now[0], max_keys=50)
    for _ in range(8):
        await guess(lim, "1.1.1.1")
    for i in range(200):
        await guess(lim, f"10.1.{i}.1", "x" * 5000 + str(i % 3))
    assert lim.size() <= 100 and all(len(k[-1]) <= 64 for k in lim.keys())  # names are cut
    assert await guess(lim, "1.1.1.1") == "blocked"      # flooding does not evict a blocked address
    now[0] = 601
    assert await guess(lim, "1.1.1.1") == "wrong"


async def test_api_basic_login_is_limited(anon):
    codes = [(await anon.get("/api/libraries", auth=("admin", "nope"))).status_code for _ in range(9)]
    assert codes == [401] * 8 + [429]
    r = await anon.get("/api/libraries", auth=("admin", "adminpw"))
    assert r.status_code == 429 and r.headers["retry-after"] == "600"


async def test_login_form_and_api_share_the_limit(anon):
    for _ in range(8):
        await anon.post("/login", data={"username": "admin", "password": "nope"})
    assert (await anon.get("/api/libraries", auth=("admin", "adminpw"))).status_code == 429


async def test_password_hashing_leaves_the_event_loop_free(monkeypatch):
    import threading
    from manga_manager.app import security
    seen = []
    monkeypatch.setattr(security, "verify_password", lambda p, s: seen.append(threading.current_thread()) or True)
    assert await security.verify_password_async("a", "b")
    assert seen[0] is not threading.main_thread()


async def _client_seen_by_app(forwarded_for, trusted):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    seen = {}

    async def app(scope, receive, send):
        seen["ip"] = scope["client"][0]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    transport = httpx.ASGITransport(app=ProxyHeadersMiddleware(app, trusted_hosts=trusted),
                                    client=("192.168.128.120", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        await c.get("/", headers={"X-Forwarded-For": forwarded_for})
    return seen["ip"]


async def test_default_proxy_trust_ignores_a_faked_address():
    from manga_manager.app.__main__ import DEFAULT_FORWARDED_ALLOW_IPS as trusted
    assert await _client_seen_by_app("1.2.3.4, 203.0.113.9", trusted) == "203.0.113.9"
    assert await _client_seen_by_app("1.2.3.4, 203.0.113.9, 172.71.0.1", trusted + ",172.64.0.0/13") == "203.0.113.9"


def test_parse_trace():
    from manga_manager.app.home_ip import parse_trace
    assert parse_trace("fl=1\nip=203.0.113.9\nts=2\n") == "203.0.113.9"
    assert parse_trace("<html>ip=nonsense</html>") is None and parse_trace("ip=nonsense\n") is None


async def test_home_lookup_keeps_the_last_value_on_failure():
    from manga_manager.app.home_ip import refresh
    lim = LoginLimiter()
    await refresh(lim, httpx.MockTransport(lambda r: httpx.Response(200, text="ip=203.0.113.9\n")))
    assert lim.home_ip == "203.0.113.9"
    for bad in (httpx.Response(500), httpx.Response(200, text="junk")):
        await refresh(lim, httpx.MockTransport(lambda r: bad))
        assert lim.home_ip == "203.0.113.9"

    def boom(request):
        raise httpx.ConnectError("down")
    await refresh(lim, httpx.MockTransport(boom))
    assert lim.home_ip == "203.0.113.9"


async def test_a_success_does_not_reset_guesses_from_a_shared_address():
    lim = LoginLimiter()
    for _ in range(7):
        await guess(lim, "1.1.1.1")
    assert await guess(lim, "1.1.1.1", verify=ok()) == "ok"
    assert [await guess(lim, "1.1.1.1") for _ in range(2)] == ["wrong", "blocked"]


async def test_random_user_names_from_one_address_are_stopped():
    lim = LoginLimiter()
    got = [await guess(lim, "1.1.1.1", f"user{i}") for i in range(31)]
    assert got == ["wrong"] * 30 + ["blocked"]
    lim.home_ip = "7.7.7.7"
    assert [await guess(lim, "7.7.7.7", f"user{i}") for i in range(31)][-1] == "wrong"


async def test_an_error_while_checking_is_not_a_wrong_password():
    lim = LoginLimiter()

    async def broken():
        raise OSError("database is restarting")

    for _ in range(40):
        with pytest.raises(OSError):
            await lim.check("1.1.1.1", "admin", broken)
    assert await guess(lim, "1.1.1.1", verify=ok()) == "ok"


async def test_home_networks_are_home():
    from manga_manager.app.home_ip import parse_setting
    auto, networks = parse_setting(" auto, 2001:db8:1200::/56 ,198.51.100.7, nonsense ")
    assert auto and [str(n) for n in networks] == ["2001:db8:1200::/56", "198.51.100.7/32"]
    assert parse_setting("") == (False, []) and parse_setting("2001:db8::1/56")[1][0].prefixlen == 56
    lim = LoginLimiter()
    lim.home_networks = networks
    for i in range(30):
        await guess(lim, f"10.0.{i}.1")
    assert await guess(lim, "2001:db8:1200:ff::5", verify=ok()) == "ok"
    assert await guess(lim, "198.51.100.7", verify=ok()) == "ok"
    assert await guess(lim, "2001:db8:1200:100::5", verify=ok()) == "blocked"
    assert await guess(lim, "?", verify=ok()) == "blocked"


async def test_too_many_waiting_checks_are_refused_except_from_home_and_known():
    lim = LoginLimiter()
    assert await guess(lim, "5.5.5.5", verify=ok()) == "ok"
    lim.home_ip = "7.7.7.7"
    release = asyncio.Event()

    async def slow():
        await release.wait()

    queued = [asyncio.create_task(guess(lim, f"10.0.{i}.1", f"u{i}", slow)) for i in range(40)]
    await asyncio.sleep(0.05)
    assert sum(t.done() for t in queued) == 8        # 32 wait, the rest are refused at once
    assert await guess(lim, "9.9.9.9", "new") == "blocked"
    others = [asyncio.create_task(guess(lim, ip, verify=ok())) for ip in ("5.5.5.5", "7.7.7.7")]
    assert await asyncio.gather(*others) == ["ok", "ok"]
    release.set()
    await asyncio.gather(*queued)
    assert await guess(lim, "9.9.9.9", "new") == "wrong"      # a refusal was not counted, and the queue drained


async def test_ipv6_addresses_count_by_their_64():
    lim = LoginLimiter()
    got = [await guess(lim, f"2001:db8:1:2::{i:x}") for i in range(1, 10)]
    assert got == ["wrong"] * 8 + ["blocked"]
    assert await guess(lim, "2001:db8:1:3::1") == "wrong"
    for i in range(8):
        await guess(lim, "::ffff:192.0.2.1")
    assert await guess(lim, "192.0.2.1") == "blocked" and await guess(lim, "::ffff:192.0.2.2") == "wrong"


async def test_home_lookup_survives_any_error():
    from manga_manager.app.home_ip import refresh
    lim = LoginLimiter()

    def boom(request):
        raise RuntimeError("not an httpx error")
    await refresh(lim, httpx.MockTransport(boom))
    assert lim.home_ip is None
