"""Aliases: similar Kavita series suggestions, the alias-sync job, and the Settings categories taking effect at once."""
import asyncio

from sqlalchemy import select

from manga_manager.app.models import Alias
from manga_manager.app.pipeline.similar import similar_series, score

from .test_ui import H, _reset_throttle, ui  # noqa: F401

KAVITA = [{"id": 1, "name": "Someone Stop Her!", "libraryId": 1}, {"id": 2, "name": "Someone Else", "libraryId": 1},
          {"id": 3, "name": "Totally Different", "libraryId": 2}, {"id": 4, "name": "Someone Stop Her Now", "libraryId": 1}]


def test_decorations_are_stripped_and_candidates_ranked():
    got = similar_series("Someone Stop Her! (Uncensored)", KAVITA, {1: "Regular", 2: "Adult"})
    assert got[0]["name"] == "Someone Stop Her!" and got[0]["score"] == 1.0 and got[0]["best"] is True
    assert got[0]["library"] == "Regular"
    assert "Totally Different" not in [c["name"] for c in got]
    assert [c["name"] for c in got].index("Someone Stop Her Now") > 0 and got[1]["best"] is False
    assert score("Title [Digital] (Official)", "Title") == 1.0
    assert similar_series("Nothing Alike Here", KAVITA) == []
    assert similar_series("Someone Stop Her!", KAVITA)[0]["name"] != "Someone Stop Her!"   # same name needs no alias


async def test_pending_alias_gets_a_suggestion_and_the_similar_endpoint_works(app, ui, kstate, sstate, monkeypatch):
    async def all_series():
        return KAVITA

    async def library():
        return [{"id": 1, "title": "Someone Stop Her! (Uncensored)", "categories": ["ADULT_OFFICIAL"], "source": "",
                 "thumbnail_url": None},
                {"id": 2, "title": "Plain Adult", "categories": ["ADULT"], "source": "", "thumbnail_url": None},
                {"id": 3, "title": "Done Adult", "categories": ["ADULT_COMPLETE"], "source": "", "thumbnail_url": None}]

    async def libs():
        return [{"id": 1, "name": "Regular", "type": 0, "folders": []}, {"id": 2, "name": "Adult", "type": 0, "folders": []}]
    monkeypatch.setattr(app.state.kavita, "all_series", all_series)
    monkeypatch.setattr(app.state.kavita, "libraries", libs)
    monkeypatch.setattr(app.state.suwayomi, "library", library)
    data = (await ui.get("/aliases/suggestions")).json()
    assert data["sync"]["error"] is None and sorted(data["sync"]["added"]) == ["Done Adult", "Plain Adult", "Someone Stop Her! (Uncensored)"]
    best = data["similar"]["Someone Stop Her! (Uncensored)"][0]
    assert best["name"] == "Someone Stop Her!" and best["library"] == "Regular" and best["best"]
    assert {m["title"]: m["official"] for m in data["manga"]}["Someone Stop Her! (Uncensored)"] is True
    r = (await ui.get("/aliases/similar", params={"title": "Someone Stop Her! [Digital]"})).json()
    assert r["items"][0]["name"] == "Someone Stop Her!"
    assert "kav-suggest" in (await ui.get("/aliases")).text and 'id="alias-sync"' in (await ui.get("/aliases")).text


async def test_sync_job_runs_on_schedule_and_reports_unmatched_categories(app, ui, monkeypatch):
    async def library():
        return [{"id": 5, "title": "Fresh", "categories": ["ADULT_COMPLETE"], "source": "", "thumbnail_url": None}]
    monkeypatch.setattr(app.state.suwayomi, "library", library)
    assert "alias-sync" in app.state.runner.jobs and app.state.runner.jobs["alias-sync"].interval
    await app.state.runner.run("alias-sync")
    async with app.state.sessionmaker() as s:
        rows = {a.suwayomi_title: a.watch for a in (await s.execute(select(Alias))).scalars()}
    assert rows == {"Fresh": True}
    await app.state.settings_store.set_many({"pipeline.no_official_categories": ["ADULT_COMPLETE", "NOPE"]})
    from manga_manager.app.services.aliases import run_sync
    assert (await run_sync(app))["unmatched"] == ["ADULT_OFFICIAL", "NOPE"]
    # globs work like library rules, and saving the setting fills the list at once (no restart, no page visit)
    async with app.state.sessionmaker() as s, s.begin():
        await s.execute(Alias.__table__.delete())
    await app.state.settings_store.set_many({"pipeline.no_official_categories": ["ADULT*"]})
    for _ in range(400):      # up to 20 s: the sync runs in the background, slow on a busy CI runner
        await asyncio.sleep(0.05)
        async with app.state.sessionmaker() as s:
            if (await s.execute(select(Alias.suwayomi_title))).scalars().all():
                break
    async with app.state.sessionmaker() as s:
        assert (await s.execute(select(Alias.suwayomi_title))).scalars().all() == ["Fresh"]


# ------------------------------------------------------------------ performance: 5000 series x 100 aliases
import random
import time


def _big_library(n=5000):
    rnd = random.Random(7)
    words = ("blade dragon love school night academy hero witch cooking sword maid demon boss office time wife husband "
             "secret contract king queen cat dog world garden river moon star iron glass paper winter summer").split()
    return [{"id": i, "name": " ".join(rnd.choice(words).title() for _ in range(rnd.randint(2, 5))) + f" {i}",
             "libraryId": 1 + i % 3} for i in range(n)]


def test_similar_series_handles_a_big_library_fast_and_keeps_the_right_answer():
    from manga_manager.app.pipeline import similar
    series = _big_library()
    titles = [f"{series[i * 37]['name']} (Uncensored)" for i in range(100)]
    similar._cache = None
    t = time.perf_counter()
    got = similar.similar_many(titles, series, {1: "A"})
    cold = time.perf_counter() - t
    assert all(got[t_][0]["name"] == series[i * 37]["name"] and got[t_][0]["best"] for i, t_ in enumerate(titles))
    # 5 s, not 1 s: a busy shared CI runner (or --cpus 2) makes the ~0.5 s run take over a second; the regression it guards is ~19 s
    assert cold < 5.0, f"100 titles x 5000 series took {cold:.2f}s (was ~19s with one difflib run per pair)"
    t = time.perf_counter()
    similar.similar_many(titles, series, {1: "A"})      # same list, same titles: index and answers reused
    assert time.perf_counter() - t < 1.0


async def test_suggestions_with_a_huge_library_do_not_block_other_requests(app, ui, kstate, sstate, monkeypatch):
    series = _big_library()
    library = [{"id": 100 + i, "title": f"{series[i * 37]['name']} (Uncensored)", "categories": ["ADULT_OFFICIAL"],
                "source": "", "thumbnail_url": None} for i in range(100)]

    async def all_series():
        return series

    async def libs():
        return [{"id": 1, "name": "Regular", "type": 0, "folders": []}]

    async def suwa_library():
        return library
    monkeypatch.setattr(app.state.kavita, "all_series", all_series)
    monkeypatch.setattr(app.state.kavita, "libraries", libs)
    monkeypatch.setattr(app.state.suwayomi, "library", suwa_library)
    from manga_manager.app.pipeline import similar
    similar._cache = None
    real_query = similar.SimilarIndex._query

    def slow_query(self, title, limit):          # make the work long enough that running it on the loop is obvious
        time.sleep(0.02)
        return real_query(self, title, limit)
    monkeypatch.setattr(similar.SimilarIndex, "_query", slow_query)
    await ui.get("/service-worker.js")                           # warm up the route

    worst = 0.0
    stop = asyncio.Event()

    async def ping():
        nonlocal worst
        while not stop.is_set():
            t = time.perf_counter()
            assert (await ui.get("/service-worker.js")).status_code == 200
            worst = max(worst, time.perf_counter() - t)
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            worst = max(worst, time.perf_counter() - t - 0.01)      # how late the loop woke us: it was blocked

    pinger = asyncio.create_task(ping())
    t = time.perf_counter()
    data = (await ui.get("/aliases/suggestions")).json()
    took = time.perf_counter() - t
    stop.set()
    await pinger
    assert len(data["similar"]) == 100 and all(v[0]["best"] for v in data["similar"].values())
    assert took >= 2.0, "the slowed-down ranking should have taken at least 100 x 20 ms"
    assert worst < 0.5, f"a trivial request waited {worst:.2f}s while suggestions ran: the loop was blocked"
