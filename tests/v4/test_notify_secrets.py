"""ntfy / Discord: environment fallbacks, auth token, real test messages with a clear error, Retry failed."""
import json

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from manga_manager.app.database import make_engine, make_sessionmaker
from manga_manager.app.models import Outbox
from manga_manager.app.pipeline.notify import OutboxService
from manga_manager.app.settings_store import ENV_FALLBACKS, SettingsStore

from .test_ui import H, _login


@pytest_asyncio.fixture
async def sm(database_url, schema):
    engine = make_engine(database_url, schema)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def no_env(monkeypatch):
    for var in ENV_FALLBACKS:
        monkeypatch.delenv(var, raising=False)


async def test_env_is_the_fallback_when_the_database_has_no_value(sm, schema, no_env, monkeypatch):
    store = SettingsStore(sm)
    assert (await store.all())["notify.ntfy_token"] == ""
    monkeypatch.setenv("NTFY_TOKEN", "tk_env")
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example/")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setenv("NOVELS_DISCORD_WEBHOOK_URL", "https://discord.test/novels")
    monkeypatch.setenv("NTFY_ENABLED", "false")
    monkeypatch.setenv("DISCORD_EMOJI_NEW", "<:mm_new:1>")
    v = await store.all()
    assert v["notify.ntfy_token"] == "tk_env" and v["notify.ntfy_url"] == "https://ntfy.example"
    assert v["notify.discord_webhook"] == "https://discord.test/hook" and v["notify.ntfy_enabled"] is False
    assert v["notify.novels_discord_webhook"].endswith("/novels") and v["notify.discord_emoji_new"] == "<:mm_new:1>"
    assert (await store.sources())["notify.ntfy_token"] == "env"
    # saving a value wins; saving an empty one (the form does that for untouched fields) still falls back
    await store.set_many({"notify.ntfy_token": "saved"})
    assert (await store.all())["notify.ntfy_token"] == "saved" and (await store.sources())["notify.ntfy_token"] == "saved"
    await store.set_many({"notify.ntfy_token": ""})
    assert (await store.all())["notify.ntfy_token"] == "tk_env"


async def test_token_from_env_is_sent_and_a_403_names_the_missing_token(sm, schema, no_env, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.headers.get("authorization"), json.loads(request.content)))
        return httpx.Response(403, text="forbidden") if not request.headers.get("authorization") else httpx.Response(200)
    store = SettingsStore(sm)
    await store.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.delay_seconds": 0.0})
    box = OutboxService(sm, store, transport=httpx.MockTransport(handler))
    await box.enqueue_update(title="T", is_new=True, category="Regular", chapters=["1"], suwayomi_id=None,
                             replaced=[], duplicates=[])
    out = await box.deliver_due()
    assert out["retry"] == 1
    async with sm() as s:
        err = (await s.execute(select(Outbox.last_error))).scalar_one()
    assert "403" in err and "token" in err.lower() and "NTFY_TOKEN" in err
    monkeypatch.setenv("NTFY_TOKEN", "tk_env")
    async with sm() as s, s.begin():
        for r in (await s.execute(select(Outbox))).scalars():
            r.next_attempt_at = box._clock()
    assert (await box.deliver_due())["sent"] == 1
    assert seen[-1][0] == "Bearer tk_env"


async def test_failed_rows_can_be_requeued_and_are_then_delivered(sm, schema, no_env):
    fail = {"on": True}
    box = OutboxService(sm, SettingsStore(sm), transport=httpx.MockTransport(
        lambda r: httpx.Response(403 if fail["on"] else 200)))
    await box.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.delay_seconds": 0.0})
    await box.enqueue_update(title="T", is_new=False, category="Regular", chapters=["2"], suwayomi_id=None,
                             replaced=[], duplicates=[])
    async with sm() as s, s.begin():
        row = (await s.execute(select(Outbox))).scalar_one()
        row.attempts = 7
    await box.deliver_due()
    assert (await box.summary())["failed"] == 1
    fail["on"] = False
    assert await box.retry_failed() == 1
    s = await box.summary()
    assert s["failed"] == 0 and s["pending"] == 1
    assert (await box.deliver_due())["sent"] == 1 and (await box.summary())["sent"] == 1


async def test_novels_use_their_own_topic_and_webhook(sm, schema, no_env):
    got = []
    box = OutboxService(sm, SettingsStore(sm), transport=httpx.MockTransport(
        lambda r: (got.append((str(r.url), json.loads(r.content))), httpx.Response(200))[1]))
    await box.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.ntfy_topic": "Manga",
                                 "notify.novels_ntfy_topic": "Books", "notify.discord_webhook": "http://d.test/m",
                                 "notify.novels_discord_webhook": "http://d.test/n", "notify.delay_seconds": 0.0})
    await box.enqueue_update(title="B", is_new=True, category="Light novels", chapters=["1"], suwayomi_id=None,
                             replaced=[], duplicates=[], media="novel")
    await box.deliver_due()
    urls = {u: b for u, b in got}
    assert urls["http://ntfy.test"]["topic"] == "Books" and "http://d.test/n" in urls and "http://d.test/m" not in urls


async def test_emoji_settings_reach_the_discord_card(sm, schema, no_env):
    got = []
    box = OutboxService(sm, SettingsStore(sm), transport=httpx.MockTransport(
        lambda r: (got.append(json.loads(r.content)), httpx.Response(200))[1]))
    await box.settings.set_many({"notify.discord_webhook": "http://d.test/m", "notify.discord_emoji_new": "<:mm_new:1>"})
    await box.enqueue_update(title="B", is_new=True, category="Regular", chapters=["1"], suwayomi_id=None,
                             replaced=[], duplicates=[])
    await box.deliver_due()
    assert "<:mm_new:1>" in got[0]["embeds"][0]["description"]


async def test_settings_page_shows_token_state_sends_real_tests_and_retries(app, no_env, monkeypatch):
    c = await _login(app, "admin", "adminpw")
    store = app.state.settings_store
    page = (await c.get("/settings")).text
    assert "Access token: not set" in page and "Send a test message" in page
    sent = []

    def handler(request):
        sent.append((str(request.url), request.headers.get("authorization"), json.loads(request.content)))
        if "discord" in str(request.url):
            return httpx.Response(204)
        return httpx.Response(403, text="forbidden") if not request.headers.get("authorization") else httpx.Response(200)
    app.state.notify_transport = httpx.MockTransport(handler)
    await store.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.discord_webhook": "http://discord.test/hook"})
    r = await c.post("/settings/test/ntfy", headers=H(c))
    assert "Failed" in r.text and "HTTP 403" in r.text and "token" in r.text.lower()
    assert sent[-1][2]["title"] == "Manga Manager test"                    # a real message, not a health ping
    monkeypatch.setenv("NTFY_TOKEN", "tk")
    assert "Works" in (await c.post("/settings/test/ntfy", headers=H(c))).text and sent[-1][1] == "Bearer tk"
    assert "Access token: set (from the environment)" in (await c.get("/settings")).text
    d = await c.post("/settings/test/discord", headers=H(c))
    assert "Works" in d.text and sent[-1][2]["embeds"][0]["title"] == "Manga Manager test"
    assert "hook" not in d.text.replace("webhook", "")
    # retry failed
    async with app.state.sessionmaker() as s, s.begin():
        s.add(Outbox(channel="ntfy", target="t", payload={"raw": {"title": "x", "message": "y"}}, status="failed",
                     attempts=8, last_error="HTTP 403"))
    assert "1 gave up" in (await c.get("/settings")).text
    r = await c.post("/settings/outbox/retry", headers=H(c))
    assert "0 gave up" in r.text and "1 notification queued again" in r.headers["HX-Trigger"]
    await c.aclose()


async def test_covers_in_ntfy_and_discord_are_signed_and_use_the_dashboard_address(sm, schema, no_env):
    from manga_manager.app import cover_links
    got = []
    box = OutboxService(sm, SettingsStore(sm), transport=httpx.MockTransport(
        lambda r: (got.append((str(r.url), json.loads(r.content))), httpx.Response(200))[1]))
    await box.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.discord_webhook": "http://d.test/m",
                                 "notify.dashboard_url": "https://mm.example.org/", "notify.delay_seconds": 0.0})
    secret = await cover_links.load_secret(sm)
    await box.enqueue_update(title="M", is_new=True, category="Regular", chapters=["1"], suwayomi_id=7,
                             replaced=[], duplicates=[])
    await box.enqueue_update(title="N", is_new=True, category="Novels", chapters=["Vol 1"], suwayomi_id=None,
                             replaced=[], duplicates=[], media="novel", kavita_series_id=70)
    await box.deliver_due()
    bodies = {u: [] for u, _ in got}
    for u, b in got:
        bodies[u].append(b)
    ntfy, discord = bodies["http://ntfy.test"], bodies["http://d.test/m"]
    want_m = "https://mm.example.org" + cover_links.path(secret, "thumb", 7)
    want_n = "https://mm.example.org" + cover_links.path(secret, "kcover", 70)
    assert {b["attach"] for b in ntfy} == {want_m, want_n} and all(b["icon"] == b["attach"] for b in ntfy)
    assert {b["embeds"][0]["thumbnail"]["url"] for b in discord} == {want_m, want_n}
    assert "?s=" in want_m and len(want_m.split("?s=")[1]) == cover_links.SIG_LEN


async def test_no_cover_without_a_dashboard_address(sm, schema, no_env):
    got = []
    box = OutboxService(sm, SettingsStore(sm), transport=httpx.MockTransport(
        lambda r: (got.append(json.loads(r.content)), httpx.Response(200))[1]))
    await box.settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.delay_seconds": 0.0})
    await box.enqueue_update(title="M", is_new=True, category="Regular", chapters=["1"], suwayomi_id=7,
                             replaced=[], duplicates=[])
    await box.deliver_due()
    assert "attach" not in got[0]


@pytest.mark.parametrize("digest", [False, True])
async def test_one_broken_notification_does_not_stop_the_queue(sm, schema, no_env, digest):
    """Audit R5: an error that is not an httpx.HTTPError counts against its row only, without its text."""
    def handler(request):
        if b"broken" in request.content:
            raise ValueError("Invalid header value b'Bearer tk_secret\\n'")
        return httpx.Response(200)

    store = SettingsStore(sm)
    await store.set_many({"notify.ntfy_url": "https://ntfy.example", "notify.delay_seconds": 0,
                          "notify.digest": digest, "notify.quiet_hours": ""})
    update = {"title": "broken", "media": "manga", "is_new": False, "category": "c", "chapters": [], "replaced": [],
              "duplicates": []}
    async with sm() as s, s.begin():
        first = [Outbox(channel="ntfy", target="t", payload=update) for _ in range(2 if digest else 1)]
        good = Outbox(channel="ntfy", target="t", payload={"raw": {"message": "fine"}})
        s.add_all([*first, good])
    out = await OutboxService(sm, store, transport=httpx.MockTransport(handler)).deliver_due()
    assert out["sent"] == 1 and out["retry"] == len(first)
    async with sm() as s:
        rows = list((await s.execute(select(Outbox).where(Outbox.id.in_([r.id for r in first])))).scalars())
    assert all(r.attempts == 1 and r.last_error.startswith("ValueError") and "tk_secret" not in r.last_error
               for r in rows)


async def _deliver(sm, handler, settings):
    store = SettingsStore(sm)
    await store.set_many({"notify.ntfy_url": "https://ntfy.example", "notify.delay_seconds": 0,
                          "notify.digest": False, "notify.quiet_hours": "", **settings})
    async with sm() as s, s.begin():
        row = Outbox(channel="ntfy", target="t", payload={"raw": {"message": "m"}})
        s.add(row)
    await OutboxService(sm, store, transport=httpx.MockTransport(handler)).deliver_due()
    async with sm() as s:
        return await s.get(Outbox, row.id)


async def test_a_header_error_does_not_show_the_token(sm, schema, no_env):
    """Audit S8: httpx quotes the header value in LocalProtocolError, and viewers can read last_error."""
    def handler(request):
        raise httpx.LocalProtocolError("Illegal header value b'Bearer tk_secret\\nx'")
    row = await _deliver(sm, handler, {"notify.ntfy_token": "tk_secret"})
    assert row.last_error.startswith("LocalProtocolError") and "tk_secret" not in row.last_error


async def test_a_nul_byte_in_an_error_answer_is_saved(sm, schema, no_env):
    row = await _deliver(sm, lambda r: httpx.Response(500, content=b"bad\x00answer"), {})
    assert row.attempts == 1 and "badanswer" in row.last_error


def test_a_token_with_stray_whitespace_is_trimmed():
    from manga_manager.app.pipeline.notify import ntfy_headers
    assert ntfy_headers(" tk_secret\n") == {"Authorization": "Bearer tk_secret"} and ntfy_headers("\n") == {}
