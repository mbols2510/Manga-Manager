"""Collections (ported from tests/test_collections.py) plus the new fields, regex and remove-when-stale."""
import asyncio

import pytest
from sqlalchemy import select

from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.models import Outbox
from manga_manager.app.tools import collections as col
from manga_manager.app.tools.collections import CollectionsService, RuleError
from manga_manager.app.tools.collections_models import CollectionMember, CollectionRun


def view(**kw):
    return {"id": 1, "name": "Star Wars: Visions", "genres": ["Sci-Fi"], "tags": ["Clone Wars"], **kw}


def test_rule_matches():
    s = view()
    assert col.rule_matches({"keywords": ["clone"], "fields": ["tags"]}, s)
    assert not col.rule_matches({"keywords": ["clone"], "fields": ["genres"]}, s)
    assert col.rule_matches({"keywords": ["star wars"], "fields": ["name"]}, s)
    assert not col.rule_matches({"keywords": ["clone"], "fields": ["tags"], "match": "exact"}, s)
    assert col.rule_matches({"keywords": ["CLONE WARS"], "fields": ["tags"], "match": "exact"}, s)


def test_new_fields_are_searchable():
    s = col.series_view({"id": 1, "name": "Berserk", "localizedName": "ベルセルク", "libraryId": 5},
                        {"genres": [{"title": "Dark"}], "writers": [{"name": "Kentaro Miura"}],
                         "pencillers": [{"name": "Studio Gaga"}], "publicationStatus": 2, "ageRating": 9},
                        "Regular")
    rule = lambda field, kw, match="contains": {"keywords": [kw], "fields": [field], "match": match}   # noqa: E731
    assert col.rule_matches(rule("author", "miura"), s)
    assert col.rule_matches(rule("author", "studio gaga", "exact"), s)
    assert col.rule_matches(rule("status", "Completed", "exact"), s) and not col.rule_matches(rule("status", "Ongoing"), s)
    assert col.rule_matches(rule("age_rating", "mature"), s)
    assert col.rule_matches(rule("library", "regular", "exact"), s) and not col.rule_matches(rule("library", "other"), s)
    assert col.rule_matches(rule("name", "ベルセルク"), s)            # localized name is searched too
    assert not col.rule_matches(rule("genres", "miura"), s)


def test_regex_matching():
    s = view(name="Ranma 1/2")
    assert col.rule_matches({"keywords": [r"^ranma\s+\d"], "fields": ["name"], "match": "regex"}, s)
    assert not col.rule_matches({"keywords": [r"^ranma$"], "fields": ["name"], "match": "regex"}, s)
    assert col.rule_matches({"keywords": ["nope", r"sci-?fi"], "fields": ["genres"], "match": "regex"}, s)


@pytest.mark.parametrize("pattern", ["(", "[a-", "(a+)+$", "(.*)*x", "a" * 300])
def test_unsafe_or_invalid_regex_refused(pattern):
    with pytest.raises(RuleError):
        col.check_pattern(pattern)
    with pytest.raises(RuleError):
        col.clean_rule({"name": "r", "keywords": [pattern], "fields": ["name"], "match": "regex", "collection_id": 1})


def test_clean_rule():
    r = col.clean_rule({"name": " N ", "keywords": "a, b\n c", "fields": ["tags", "bogus"], "collection_id": "9",
                        "match": "weird", "remove_stale": True})
    assert r == {"name": "N", "keywords": ["a", "b", "c"], "fields": ["tags"], "match": "contains",
                 "collection_id": 9, "enabled": True, "remove_stale": True}
    for bad in ({"name": "", "keywords": ["a"], "fields": ["tags"], "collection_id": 1},
                {"name": "x", "keywords": [" "], "fields": ["tags"], "collection_id": 1},
                {"name": "x", "keywords": ["a"], "fields": [], "collection_id": 1},
                {"name": "x", "keywords": ["a"], "fields": ["tags"], "collection_id": "abc"}):
        with pytest.raises(RuleError):
            col.clean_rule(bad)


def test_parse_ids():
    assert col.parse_ids("5, 6;7") == {5, 6, 7} and col.parse_ids("") == set() and col.parse_ids([1, "2"]) == {1, 2}


def test_build_notification_groups_and_links():
    results = [
        {"rule": "Ranma", "collection_title": "Ranma ½", "added": [{"id": 1, "name": "Ranma A"}, {"id": 2, "name": "Ranma B"}]},
        {"rule": "Star Wars", "added": [{"id": 3, "name": "SW"}], "removed": [{"id": 4, "name": "Gone"}]},
        {"rule": "Empty", "added": []},
    ]
    msg = col.build_notification(results, "https://mm.example/")
    assert msg["title"] == "3 series added to collections, 1 removed"
    assert "**Ranma ½** · +2" in msg["message"] and "- SW" in msg["message"] and "- removed: Gone" in msg["message"]
    assert "Empty" not in msg["message"]
    assert msg["actions"][0]["url"] == "https://mm.example/tools/collections"
    assert "actions" not in col.build_notification(results)
    assert col.build_notification([{"rule": "x", "added": []}]) is None


def test_build_notification_truncates():
    added = [{"id": i, "name": "S" * 60 + str(i)} for i in range(200)]
    msg = col.build_notification([{"rule": "Big", "added": added}])
    assert len(msg["message"].encode()) <= 4096 and "more" in msg["message"]


# ------------------------------------------------------------------ the engine
def populate(k):
    k.series = [{"id": 1, "name": "Ranma 1/2", "libraryId": 5}, {"id": 2, "name": "Other", "libraryId": 5},
                {"id": 3, "name": "Ranma Extra", "libraryId": 9}]
    k.metadata = {1: {"genres": [{"title": "Comedy"}], "tags": [{"title": "Ranma"}]},
                  2: {"genres": [{"title": "Comedy"}], "tags": []},
                  3: {"genres": [], "tags": [{"title": "Ranma"}]}}
    k.collections = {6: {"title": "Ranma Collection", "series": set()}, 7: {"title": "Comedy", "series": set()}}


@pytest.fixture
def svc(tapp, fake_kavita) -> CollectionsService:
    populate(fake_kavita)
    return tapp.state.collections


async def add_rule(svc, **over):
    data = {"name": "Ranma", "keywords": ["ranma"], "fields": ["genres", "tags"], "collection_id": 6, **over}
    return await svc.add_rule(data)


def added(k):
    return [(b["collectionTagId"], b["seriesIds"]) for m, p, b in k.calls if p == "/api/Collection/update-for-series"]


async def test_run_adds_matching_in_selected_libraries(tapp, svc, library, fake_kavita):
    await tapp.state.settings_store.set_many({"col.library_ids": [library.id]})     # libraries-table id -> Kavita 5
    await add_rule(svc)
    entry = await svc.run(trigger="test")
    assert entry["status"] == "ok" and entry["series_scanned"] == 2
    res = entry["results"][0]
    assert [s["id"] for s in res["added"]] == [1] and res["collection_title"] == "Ranma Collection"
    assert added(fake_kavita) == [(6, [1])]
    hist = await svc.history()
    assert hist[0].trigger == "test" and hist[0].results[0]["rule"] == "Ranma"
    again = await svc.run()
    assert again["results"][0]["added"] == [] and again["results"][0]["already"] == 1     # only series not yet in
    assert added(fake_kavita) == [(6, [1])]


async def test_empty_scope_means_every_series(svc, fake_kavita):
    await add_rule(svc)
    entry = await svc.run()
    assert entry["series_scanned"] == 3 and sorted(s["id"] for s in entry["results"][0]["added"]) == [1, 3]


async def test_dry_run_changes_nothing(svc, fake_kavita):
    await add_rule(svc, remove_stale=True)
    entry = await svc.run(dry_run=True)
    assert added(fake_kavita) == [] and entry["dry_run"] and len(entry["results"][0]["added"]) == 2
    assert (await svc.history())[0].dry_run is True
    async with svc.sm() as s:
        assert (await s.execute(select(CollectionMember))).first() is None


async def test_run_without_kavita_records_error(tapp):
    unconfigured = AsyncKavitaClient("", "")
    s = CollectionsService(tapp.state.sessionmaker, unconfigured, tapp.state.settings_store)
    await add_rule(s)
    entry = await s.run()
    assert entry["status"] == "error" and "not configured" in entry["error"]
    assert (await s.history())[0].status == "error"


async def test_run_without_rules(svc):
    entry = await svc.run()
    assert entry["status"] == "error" and "No enabled rules" in entry["error"]


async def test_only_rule_and_disabled_rules(svc, fake_kavita):
    a = await add_rule(svc)
    b = await add_rule(svc, name="Comedy", keywords=["comedy"], collection_id=7)
    await svc.toggle_rule(b.id)
    entry = await svc.run()
    assert [r["rule"] for r in entry["results"]] == ["Ranma"]
    entry = await svc.run(only_rule=b.id, dry_run=True)       # a disabled rule can still be tried on its own
    assert [r["rule"] for r in entry["results"]] == ["Comedy"]
    assert len(entry["results"][0]["added"]) == 2


async def test_first_match_only(tapp, svc, fake_kavita):
    await tapp.state.settings_store.set_many({"col.first_match_only": True})
    await add_rule(svc)
    await add_rule(svc, name="Comedy", keywords=["comedy"], collection_id=7)
    entry = await svc.run()
    by = {r["rule"]: sorted(s["id"] for s in r["added"]) for r in entry["results"]}
    assert by == {"Ranma": [1, 3], "Comedy": [2]}           # series 1 is comedy too, but Ranma claimed it


async def test_rule_by_author_status_and_regex(svc, fake_kavita):
    fake_kavita.metadata[1].update(writers=[{"name": "Rumiko Takahashi"}], publicationStatus=2)
    fake_kavita.metadata[2].update(writers=[{"name": "Someone"}], publicationStatus=0)
    await add_rule(svc, name="Takahashi", keywords=["takahashi"], fields=["author"], collection_id=6)
    await add_rule(svc, name="Done", keywords=["^completed$"], fields=["status"], match="regex", collection_id=7)
    entry = await svc.run()
    by = {r["rule"]: [s["id"] for s in r["added"]] for r in entry["results"]}
    assert by == {"Takahashi": [1], "Done": [1]}


async def test_collection_lookup_failure_is_reported_not_fatal(svc, fake_kavita):
    await add_rule(svc)
    await add_rule(svc, name="Broken", keywords=["comedy"], collection_id=99)    # collection 99 does not exist
    entry = await svc.run()
    assert entry["results"][0]["error"] is None and sorted(s["id"] for s in entry["results"][0]["added"]) == [1, 3]
    assert entry["results"][1]["error"] and entry["status"] == "partial"


# ------------------------------------------------------------------ remove when a rule stops matching
async def test_stale_series_removed_only_when_asked_and_only_ours(svc, fake_kavita):
    rule = await add_rule(svc, remove_stale=True)
    fake_kavita.collections[6]["series"] |= {2}              # added by hand long ago: not ours, never touched
    first = await svc.run()
    assert sorted(s["id"] for s in first["results"][0]["added"]) == [1, 3]
    assert fake_kavita.collections[6]["series"] == {1, 2, 3}
    fake_kavita.metadata[1]["tags"] = []                     # series 1 no longer matches
    second = await svc.run()
    assert second["results"][0]["removed"] == [{"id": 1, "name": "Ranma 1/2"}]
    assert fake_kavita.collections[6]["series"] == {2, 3}
    async with svc.sm() as s:
        tracked = {m.series_id for m in (await s.execute(select(CollectionMember))).scalars()}
    assert tracked == {3}
    third = await svc.run()
    assert third["results"][0]["removed"] == []


async def test_without_remove_flag_nothing_is_taken_out(svc, fake_kavita):
    await add_rule(svc, remove_stale=False)
    await svc.run()
    fake_kavita.metadata[1]["tags"] = []
    entry = await svc.run()
    assert entry["results"][0]["removed"] == [] and 1 in fake_kavita.collections[6]["series"]


async def test_stale_dry_run_reports_but_keeps(svc, fake_kavita):
    await add_rule(svc, remove_stale=True)
    await svc.run()
    fake_kavita.metadata[1]["tags"] = []
    entry = await svc.run(dry_run=True)
    assert [s["id"] for s in entry["results"][0]["removed"]] == [1] and 1 in fake_kavita.collections[6]["series"]
    async with svc.sm() as s:
        assert 1 in {m.series_id for m in (await s.execute(select(CollectionMember))).scalars()}


async def test_series_kept_while_another_rule_for_the_collection_matches(svc, fake_kavita):
    await add_rule(svc, remove_stale=True)
    await add_rule(svc, name="Comedy too", keywords=["comedy"], collection_id=6)
    await svc.run()
    fake_kavita.metadata[1]["tags"] = []                    # no longer Ranma, still Comedy
    entry = await svc.run()
    assert entry["results"][0]["removed"] == [] and 1 in fake_kavita.collections[6]["series"]


async def test_series_deleted_from_kavita_is_forgotten(svc, fake_kavita):
    await add_rule(svc, remove_stale=True)
    await svc.run()
    fake_kavita.series = [s for s in fake_kavita.series if s["id"] != 3]
    entry = await svc.run()
    assert entry["results"][0]["removed"] == []
    async with svc.sm() as s:
        assert {m.series_id for m in (await s.execute(select(CollectionMember))).scalars()} == {1}


async def test_series_out_of_library_scope_is_left_alone(tapp, svc, library, fake_kavita):
    await add_rule(svc, remove_stale=True)
    await svc.run()                                         # no scope: 1 and 3 are added and tracked
    await tapp.state.settings_store.set_many({"col.library_ids": [library.id]})   # now only Kavita library 5
    entry = await svc.run()
    assert entry["results"][0]["removed"] == [] and fake_kavita.collections[6]["series"] == {1, 3}


async def test_removal_failure_keeps_tracking(svc, fake_kavita):
    await add_rule(svc, remove_stale=True)
    await svc.run()
    fake_kavita.metadata[1]["tags"] = []
    fake_kavita.fail_remove = True
    entry = await svc.run()
    assert entry["status"] == "partial" and entry["results"][0]["error"]
    async with svc.sm() as s:
        assert 1 in {m.series_id for m in (await s.execute(select(CollectionMember))).scalars()}
    fake_kavita.fail_remove = False
    assert [s["id"] for s in (await svc.run())["results"][0]["removed"]] == [1]


async def test_deleting_a_rule_forgets_its_members(svc):
    rule = await add_rule(svc)
    await svc.run()
    await svc.delete_rule(rule.id)
    async with svc.sm() as s:
        assert (await s.execute(select(CollectionMember))).first() is None


async def test_notification_goes_to_the_outbox(tapp, svc):
    await tapp.state.settings_store.set_many({"notify.ntfy_url": "http://ntfy.test", "col.topic": "cols"})
    await add_rule(svc)
    await svc.run()
    async with svc.sm() as s:
        row = (await s.execute(select(Outbox))).scalar_one()
    assert row.channel == "ntfy" and row.target == "cols" and "2 series added" in row.payload["raw"]["title"]


async def test_history_is_capped(tapp, svc):
    await add_rule(svc)
    for _ in range(col.MAX_HISTORY + 3):
        await svc.run(dry_run=True)
    async with svc.sm() as s:
        assert len((await s.execute(select(CollectionRun))).all()) == col.MAX_HISTORY


async def test_second_run_is_refused_while_running(svc):
    await add_rule(svc)
    await svc.lock.acquire()
    try:
        assert (await svc.run())["error"] == "A run is already in progress"
    finally:
        svc.lock.release()


# ------------------------------------------------------------------ pages
async def test_rule_pages_and_admin_only_writes(tapp, ui, viewer, fake_kavita):
    populate(fake_kavita)
    page = await ui.get("/tools/collections")
    assert page.status_code == 200 and "Add rule" in page.text and "No rules yet" in page.text
    form = await ui.get("/tools/collections/rules/new")
    assert "Ranma Collection" in form.text and "Regular expression" in form.text and "Author" in form.text
    ok = await ui.post("/tools/collections/rules", data={"name": "R", "keywords": "ranma\ninu", "fields": ["tags", "author"],
                                                         "match": "contains", "collection_id": "6", "enabled": "on",
                                                         "remove_stale": "on"})
    assert ok.status_code == 204
    rules = await tapp.state.collections.rules()
    assert rules[0].keywords == ["ranma", "inu"] and rules[0].remove_stale and rules[0].fields == ["tags", "author"]
    listing = (await ui.get("/tools/collections")).text
    assert "Ranma Collection" in listing and "Removes stale series" in listing
    bad = await ui.post("/tools/collections/rules", data={"name": "", "keywords": "a", "fields": ["tags"], "collection_id": "6"})
    assert bad.status_code == 422 and "Give the rule a name" in bad.text
    rx = await ui.post("/tools/collections/rules", data={"name": "x", "keywords": "(a+)+", "fields": ["name"], "match": "regex", "collection_id": "6"})
    assert rx.status_code == 422 and "repeats a repeated group" in rx.text
    rid = rules[0].id
    assert "ranma" in (await ui.get(f"/tools/collections/rules/{rid}/edit")).text
    assert (await ui.post(f"/tools/collections/rules/{rid}", data={"name": "R2", "keywords": "x", "fields": ["name"], "collection_id": "7", "enabled": "on"})).status_code == 204
    assert (await ui.post(f"/tools/collections/rules/{rid}/toggle")).status_code == 204
    assert (await tapp.state.collections.rules())[0].enabled is False
    # viewers can read, not write
    assert (await viewer.get("/tools/collections")).status_code == 200
    assert "Add rule" not in (await viewer.get("/tools/collections")).text
    for method, url in (("post", "/tools/collections/rules"), ("post", f"/tools/collections/rules/{rid}"),
                        ("post", f"/tools/collections/rules/{rid}/toggle"), ("delete", f"/tools/collections/rules/{rid}"),
                        ("post", "/tools/collections/run"), ("get", "/tools/collections/rules/new")):
        assert (await getattr(viewer, method)(url)).status_code == 403, url
    assert (await ui.delete(f"/tools/collections/rules/{rid}")).status_code == 204
    assert await tapp.state.collections.rules() == []
    assert (await ui.post("/tools/collections/rules/999/toggle")).status_code == 404


async def test_run_from_the_page_and_history(tapp, ui, fake_kavita):
    populate(fake_kavita)
    await add_rule(tapp.state.collections)
    r = await ui.post("/tools/collections/run", data={"dry_run": "1"})
    assert r.status_code == 200 and "col-status" in r.text
    for t in list(tapp.state.bg_tasks):
        await t
    hist = (await ui.get("/tools/collections/history")).text
    assert "dry run" in hist and "Ranma: 2 matched, 2 would be added" in hist
    st = await ui.get("/tools/collections/status?was=1")
    assert "runs-changed" in st.headers["hx-trigger"] and "dry run" in st.text
    assert added(fake_kavita) == []


async def test_scheduled_job_respects_enabled_and_interval(tapp, fake_kavita):
    populate(fake_kavita)
    await add_rule(tapp.state.collections)
    runner = tapp.state.runner
    job = runner.jobs["collections"]
    assert await job.gate() is None
    run_id = await runner.run("collections")
    assert isinstance(run_id, int) and fake_kavita.collections[6]["series"] == {1, 3}
    assert await job.gate() == "not due yet"
    await tapp.state.settings_store.set_many({"col.enabled": False})
    assert "disabled" in await job.gate()
