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
    for _ in range(50):
        await asyncio.sleep(0.05)
        async with app.state.sessionmaker() as s:
            if (await s.execute(select(Alias.suwayomi_title))).scalars().all():
                break
    async with app.state.sessionmaker() as s:
        assert (await s.execute(select(Alias.suwayomi_title))).scalars().all() == ["Fresh"]
