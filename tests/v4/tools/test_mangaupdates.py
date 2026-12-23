"""MangaUpdates: rate limits, matching, verdicts, Kavita status, and the tab."""
import json
from types import SimpleNamespace

import httpx
import pytest

from manga_manager.app.clients import mangaupdates as mu
from manga_manager.app.settings_store import SettingsStore
from manga_manager.app.tools import metadata as md
from manga_manager.app.tools import settings as _register  # noqa: F401
from manga_manager.app.tools.metadata_ui import series_id

from .test_pages import H, admin  # noqa: F401 - fixtures


class Clock:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    async def sleep(self, s):
        self.slept.append(s)
        self.now += s


def client(handler, clock):
    return mu.AsyncMangaUpdatesClient(transport=httpx.MockTransport(handler), sleep=clock.sleep, clock=clock)


async def test_requests_are_spaced_and_identify_the_app():
    clock, seen = Clock(), []

    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, json={"results": []})
    c = client(handler, clock)
    await c.search("a")
    await c.search("b")
    assert clock.slept == [mu.MIN_INTERVAL] and mu.MIN_INTERVAL >= 0.5
    assert seen[0].startswith("MangaManager/") and "github.com" in seen[0]


async def test_retry_after_is_honoured_then_gives_up():
    clock, answers = Clock(), [httpx.Response(429, headers={"Retry-After": "7"}),
                               httpx.Response(200, json={"results": []})]
    await client(lambda r: answers.pop(0), clock).search("a")
    assert 7 in clock.slept
    with pytest.raises(mu.MangaUpdatesBusy):
        await client(lambda r: httpx.Response(503), Clock()).search("a")
    far = Clock()
    with pytest.raises(mu.MangaUpdatesBusy):
        await client(lambda r: httpx.Response(429, headers={"Retry-After": "3600"}), far).search("a")
    assert far.slept == []


def hit(i, title, type="Manhwa", alt=""):
    return {"id": i, "title": title, "hit_title": alt or title, "type": type, "year": "", "url": ""}


def test_only_an_unambiguous_exact_title_links_itself():
    assert md.pick_match([hit(1, "Solo Leveling"), hit(2, "Solo Leveling (Novel)", "Novel"),
                          hit(3, "Solo Leveling: Ragnarok")], ["Solo Leveling"]) == 1
    assert md.pick_match([hit(4, "Na Honjaman", alt="Solo Leveling")], ["solo leveling!"]) == 4
    assert md.pick_match([hit(1, "Twin"), hit(2, "Twin")], ["Twin"]) is None
    assert md.pick_match([hit(1, "Something else")], ["Twin"]) is None
    assert md.clean_title("Governess (Official) [Uncensored]") == "Governess"
    assert md.clean_title("Re:Zero (Season 2)") == "Re:Zero (Season 2)"


@pytest.mark.parametrize("text,want", [
    ("200 Chapters (Complete)\n15 Volumes (Complete)", "complete"), ("S1 (Complete)\nS2 (Ongoing)", "ongoing"),
    ("45 Chapters (Hiatus)", "hiatus"), ("3 Volumes (Cancelled)", "cancelled"), ("", None), ("12 Chapters", None)])
def test_parse_status(text, want):
    assert md.parse_status(text) == want


def test_verdicts():
    def v(status, latest, have, statuses=()):
        return md.verdict({"data": {"status_text": status, "latest_chapter": latest}, "have": have,
                           "statuses": list(statuses)})
    assert v("(Complete)", 100, 100)["key"] == "finished"
    assert v("(Complete)", 100, 80)["key"] == "missing"
    assert v("(Ongoing)", 90, 80)["key"] == "behind"
    assert v("(Ongoing)", 80, 80)["key"] == "quiet"
    assert md.verdict({"statuses": ["ON_HIATUS"]}) == {"key": "hiatus", "label": "On hiatus", "url": "",
                                                       "source": "Suwayomi"}
    assert md.verdict({"statuses": ["UNKNOWN"]}) is None and md.verdict(None) is None
    assert md.kavita_status("complete", 80, 100) == md.ENDED and md.kavita_status("complete", 100, 100) == md.COMPLETED


def test_the_chapter_count_in_the_status_beats_a_stray_latest_chapter():
    assert md.known_chapters({"status_text": "120 Chapters (Complete)", "latest_chapter": 0}) == 120
    assert md.known_chapters({"status_text": "17 Chapters (Ongoing)", "latest_chapter": 23}) == 23
    assert md.known_chapters({"status_text": "3 Volumes (Complete)\n\nS2: 40 Chapters", "latest_chapter": 31}) == 31
    v = md.verdict({"data": {"status_text": "94 Chapters (Ongoing)", "latest_chapter": 17}, "have": 40})
    assert v["key"] == "behind"


def test_season_counts_add_up():
    assert md.known_chapters({"status_text": "S1: 80 Chapters (Complete)\nS2: 70 Chapters (Complete)"}) == 150


async def test_a_long_retry_after_holds_and_a_web_page_is_an_error():
    clock, sent = Clock(), []
    c = client(lambda r: sent.append(1) or httpx.Response(429, headers={"Retry-After": "3600"}), clock)
    for _ in range(2):
        with pytest.raises(mu.MangaUpdatesBusy):
            await c.search("a")
    assert len(sent) == 1
    with pytest.raises(mu.MangaUpdatesError):
        await client(lambda r: httpx.Response(200, text="<html>maintenance</html>"), Clock()).search("a")


async def test_a_pick_made_during_a_run_survives(env):
    await env.settings.set_many({"mu.max_per_run": 10, "status.sync": False})

    class Picking(MangaUpdates):
        async def series(self, sid):
            if sid == 5:
                await m.kv.update("solo leveling", lambda old: {**old, "id": 77, "how": "manual"}, default={})
            return await super().series(sid)
    m = md.Metadata(sessionmaker=env.sm, suwayomi=Suwayomi(), kavita=Kavita(), client=Picking(),
                    settings=env.settings, data_dir=env.data)
    await m.run()
    row = (await m.entries())["solo leveling"]
    assert row["id"] == 77 and row["how"] == "manual" and not row.get("data")


async def test_a_very_long_title_does_not_stop_the_run(env):
    await env.settings.set_many({"mu.max_per_run": 10, "status.sync": False})
    long = "I Was Reincarnated " * 12

    class Long(Suwayomi):
        async def library(self):
            return [{"id": 1, "title": long + "One", "categories": ["Regular"]},
                    {"id": 2, "title": long + "Two", "categories": ["Regular"]}]
    m = md.Metadata(sessionmaker=env.sm, suwayomi=Long(), kavita=Kavita(), client=MangaUpdates(),
                    settings=env.settings, data_dir=env.data)
    out = await m.run()
    assert out["error"] is None and out["looked_up"] == 2
    assert len(await m.entries()) == 2 and md.row_key(long + "One") in await m.entries()


async def test_the_buttons_on_the_tab(admin, tapp):
    m = tapp.tools.metadata
    m.client = MangaUpdates()
    await m.kv.set("solo leveling", {"name": "Solo Leveling", "present": True, "searched": "2026-01-01T00:00:00+00:00",
                                     "how": "", "candidates": [hit(5, "Solo Leveling")]})
    h = H(admin)
    page = await admin.get("/tools/mangaupdates")
    assert "This one" in page.text and "Ignore" in page.text
    r = await admin.post("/tools/mangaupdates/ignore", headers=h, data={"key": "solo leveling"})
    assert r.status_code == 200 and (await m.entries())["solo leveling"]["how"] == "none"
    assert "Stop ignoring" in (await admin.get("/tools/mangaupdates?show=ignored")).text
    r = await admin.post("/tools/mangaupdates/unignore", headers=h, data={"key": "solo leveling"})
    assert r.status_code == 200 and (await m.entries())["solo leveling"]["how"] == ""
    r = await admin.post("/tools/mangaupdates/pick", headers=h, data={"key": "solo leveling", "series": "5"})
    assert r.status_code == 200 and (await m.entries())["solo leveling"]["how"] == "manual"
    linked = await admin.get("/tools/mangaupdates?show=linked")
    assert "Unlink" in linked.text and "What a link does" in linked.text
    r = await admin.post("/tools/mangaupdates/unlink", headers=h, data={"key": "solo leveling"})
    assert r.status_code == 200 and (await m.entries())["solo leveling"]["how"] == "unlinked"


async def test_an_ignored_manga_gets_no_status(env):
    await env.settings.set_many({"mu.max_per_run": 10})
    kavita = Kavita()
    m = md.Metadata(sessionmaker=env.sm, suwayomi=Suwayomi(), kavita=kavita, client=MangaUpdates(),
                    settings=env.settings, data_dir=env.data)
    await m.ignore("solo leveling", "admin")
    await m.run()
    assert not kavita.updates


async def test_unlink_stays_unlinked_and_offers_candidates(env):
    await env.settings.set_many({"mu.max_per_run": 10, "status.sync": False})
    m = md.Metadata(sessionmaker=env.sm, suwayomi=Suwayomi(), kavita=Kavita(), client=MangaUpdates(),
                    settings=env.settings, data_dir=env.data)
    await m.run()
    await m.unlink("solo leveling", "admin")
    row = (await m.entries())["solo leveling"]
    assert row["how"] == "unlinked" and not row["id"] and not row["data"] and row["candidates"][0]["id"] == 5
    await m.kv.update("solo leveling", lambda old: {**old, "searched": "2000-01-01T00:00:00+00:00"}, default={})
    await m.run()                                                # searched again, still not linked by itself
    row = (await m.entries())["solo leveling"]
    assert row["how"] == "unlinked" and not row["id"] and row["candidates"]
    assert await m.covers() == {"solo leveling": 1, "unknown thing": 2}
    await m.pick("solo leveling", 5, "admin")
    assert (await m.entries())["solo leveling"]["how"] == "manual"


def test_the_address_of_a_series_page_holds_its_id():
    assert series_id("https://www.mangaupdates.com/series/6z1uqw7/solo-leveling") == 15180124327
    assert series_id(" 42 ") == 42 and series_id("solo") is None


# ------------------------------------------------------------------ the whole run
class Suwayomi:
    configured = True

    async def library(self):
        return [{"id": 1, "title": "Solo Leveling (Official)", "categories": ["Regular"]},
                {"id": 2, "title": "Unknown Thing", "categories": ["Regular"]}]

    async def library_status(self):
        return {1: ("ONGOING", 200.0), 2: ("ON_HIATUS", 4.0)}


class Kavita:
    def __init__(self):
        self.meta = {7: {"seriesId": 7, "publicationStatus": 0, "publicationStatusLocked": False, "summary": "s"},
                     8: {"seriesId": 8, "publicationStatus": 0, "publicationStatusLocked": True}}
        self.updates = []

    async def all_series(self):
        return [{"id": 7, "name": "Solo Leveling", "libraryId": 1}, {"id": 8, "name": "Unknown Thing", "libraryId": 1}]

    async def series_metadata(self, sid):
        return dict(self.meta[sid])

    async def update_series_metadata(self, metadata):
        self.updates.append(metadata)
        self.meta[metadata["seriesId"]] = metadata


class MangaUpdates:
    def __init__(self):
        self.calls = []

    async def aclose(self):
        pass

    async def search(self, title):
        self.calls.append(("search", title))
        return [hit(5, "Solo Leveling")] if title == "Solo Leveling" else [hit(9, "Unknown Thing Two")]

    async def series(self, sid):
        self.calls.append(("series", sid))
        return {"id": sid, "title": "Solo Leveling", "titles": [], "type": "Manhwa", "url": "u",
                "status_text": "200 Chapters (Complete)", "latest_chapter": 200.0}


async def test_run_links_asks_and_sets_the_status(env):
    await env.settings.set_many({"mu.max_per_run": 10})
    client, kavita = MangaUpdates(), Kavita()
    m = md.Metadata(sessionmaker=env.sm, suwayomi=Suwayomi(), kavita=kavita, client=client,
                    settings=env.settings, data_dir=env.data)
    out = await m.run()
    assert out["looked_up"] == 2 and out["statuses"] == 1 and out["error"] is None
    rows = await m.entries()
    assert rows["solo leveling"]["how"] == "auto" and rows["unknown thing"]["candidates"][0]["id"] == 9
    (sent,) = kavita.updates
    assert sent["publicationStatus"] == md.COMPLETED and sent["publicationStatusLocked"] and sent["summary"] == "s"
    assert kavita.meta[8]["publicationStatus"] == 0              # locked by hand: left alone

    before = list(client.calls)
    again = await m.run()
    assert again["looked_up"] == 0 and client.calls == before and len(kavita.updates) == 1   # cached

    await m.pick("unknown thing", 9, "admin")
    await m.run()
    assert (await m.entries())["unknown thing"]["how"] == "manual"


async def test_the_tab_and_stale_render(admin):
    assert (await admin.get("/tools/mangaupdates")).status_code == 200
    assert (await admin.get("/tools/mangaupdates?show=linked")).status_code == 200
    assert (await admin.get("/tools/stale?why=hiatus")).status_code == 200
