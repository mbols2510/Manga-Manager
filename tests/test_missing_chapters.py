import pytest

from manga_manager.tools.missing_chapters import find_missing, to_ranges


def ch(lo, hi=None, special=False):
    return {"minNumber": lo, "maxNumber": lo if hi is None else hi, "isSpecial": special}


def test_gap_inside_run():
    assert find_missing([ch(1), ch(2), ch(5)]) == [3, 4]


def test_no_gaps_before_first_chapter():
    assert find_missing([ch(125), ch(127)]) == [126]
    assert find_missing([ch(0), ch(100), ch(102)]) == [101]  # 0 is a prologue, not the start of the run
    assert find_missing([ch(0), ch(1), ch(3)]) == [2]


def test_decimals_ignored_both_ways():
    assert find_missing([ch(1), ch(1.5), ch(2)]) == []
    assert find_missing([ch(1), ch(2.5), ch(4)]) == [2, 3]


def test_ranged_file_covers_its_range():
    assert find_missing([ch(1), ch(2, 4), ch(5)]) == []


def test_volume_only_and_specials_skipped():
    assert find_missing([ch(-100000), ch(3, special=True)]) == []
    assert find_missing([]) == []


def test_to_ranges():
    assert to_ranges([3, 7, 8, 9]) == [[3, 3], [7, 9]]
    assert to_ranges([]) == []


# ---- Checker + API (need Postgres) ----
from pathlib import Path

from flask import Flask

from manga_manager.kavita import KavitaError, KavitaSeries
from manga_manager.tools import missing_chapters as mc


def series(sid, name, lib):
    return KavitaSeries(id=sid, name=name, library_id=lib, cover_locked=False)


class FakeKavita:
    chapters = {1: [ch(1), ch(4)], 2: [ch(1), ch(2)], 3: [ch(1), ch(3)], 4: [ch(1), ch(6)]}
    libs = [{"id": 1, "type": 0}, {"id": 2, "type": 2}, {"id": 3, "type": 0}]
    broken = ()
    error = KavitaError

    def libraries(self):
        return self.libs

    def all_series(self):
        return [series(1, "Beta", 1), series(2, "Complete", 1), series(3, "Novel", 2), series(4, "Alpha", 3)]

    covers = 0

    def series_cover(self, sid):
        FakeKavita.covers += 1
        return b"\x89PNG-" + str(sid).encode(), "image/png"

    def series_chapters(self, sid):
        if sid in self.broken:
            raise self.error("boom")
        return self.chapters[sid]


@pytest.fixture
def checker(ctx, monkeypatch):
    monkeypatch.setattr(mc.Checker, "client", lambda self: FakeKavita())
    return mc.Checker(ctx)


def test_run_keeps_manga_libraries_with_gaps_sorted_by_count(checker, ctx):
    result = checker.run()
    assert [(s["name"], s["count"], s["missing"]) for s in result["series"]] == [
        ("Alpha", 4, [[2, 5]]), ("Beta", 2, [[2, 3]])]
    assert ctx.db.kv_get("miss", "result")["series"] == result["series"]


def test_library_setting_overrides_type(checker, ctx):
    ctx.settings.set_many({"miss.library_ids": "2"})
    assert [s["name"] for s in checker.run()["series"]] == ["Novel"]  # library 2 is not Manga-type but was asked for


def test_failing_series_is_skipped(checker):
    FakeKavita.broken = (1,)
    try:
        assert [s["name"] for s in checker.run()["series"]] == ["Alpha"]
    finally:
        FakeKavita.broken = ()


def test_malformed_chapter_response_is_skipped_too(checker):
    FakeKavita.broken, FakeKavita.error = (1,), ValueError  # e.g. response.json() on a cut-off body
    try:
        assert [s["name"] for s in checker.run()["series"]] == ["Alpha"]
    finally:
        FakeKavita.broken, FakeKavita.error = (), KavitaError


def test_kavita_error_keeps_previous_result(checker, ctx, monkeypatch):
    checker.run()
    monkeypatch.setattr(mc.Checker, "client", lambda self: (_ for _ in ()).throw(KavitaError("down")))
    result = checker.run()
    assert result["error"] == "down" and len(result["series"]) == 2


@pytest.fixture
def api(ctx, checker):
    app = Flask(__name__, template_folder=str(Path(mc.__file__).parents[1] / "templates"))
    app.add_url_rule("/", "index", lambda: "")
    app.add_url_rule("/logout", "logout", lambda: "", methods=["POST"])
    app.add_url_rule("/settings", "core.settings_page", lambda: "")
    app.context_processor(lambda: {"has_endpoint": lambda name: name in app.view_functions})
    app.register_blueprint(mc.init(ctx))
    checker.run()
    return app.test_client()


def test_ignore_roundtrip(api):
    assert api.post("/api/missing/ignore/4").get_json()["ignored"] == [4]
    api.post("/api/missing/ignore/4")
    api.post("/api/missing/ignore/999")  # not in the result: harmless
    status = api.get("/api/missing/status").get_json()
    assert {s["name"]: s["ignored"] for s in status["series"]} == {"Alpha": True, "Beta": False}
    assert status["ignored_count"] == 1
    assert api.delete("/api/missing/ignore/4").get_json()["ignored"] == [999]
    assert api.get("/api/missing/status").get_json()["ignored_count"] == 0


def test_page_renders(api):
    r = api.get("/missing")
    assert r.status_code == 200 and b"Missing chapters" in r.data


def test_dashboard_links_open_missing_count(ctx):
    from manga_manager.history import History
    from manga_manager.web import create_app
    ctx.db.kv_set("miss", "result", {"checked": None, "error": None, "series": [
        {"id": 1, "name": "A", "library_id": 1, "missing": [[2, 2]], "count": 1},
        {"id": 2, "name": "B", "library_id": 1, "missing": [[3, 3]], "count": 1}]})
    c = create_app(ctx.cfg, History(ctx.db), None, None, ctx=ctx).test_client()
    assert "2 series missing chapters" in c.get("/").data.decode()
    ctx.db.kv_set("miss", "ignored", [1])
    html = c.get("/").data.decode()
    assert "1 series missing chapters" in html and 'href="/missing"' in html
    ctx.db.kv_set("miss", "ignored", [1, 2])
    assert "series missing chapters" not in c.get("/").data.decode()


def test_check_now_runs_even_when_schedule_is_off(api, ctx):
    import time
    ctx.settings.set_many({"miss.enabled": False})
    ctx.db.kv_delete("miss", "result")
    assert api.post("/api/missing/check").get_json()["started"] is True
    for _ in range(50):
        if ctx.db.kv_get("miss", "result"):
            break
        time.sleep(0.1)
    assert len(ctx.db.kv_get("miss", "result")["series"]) == 2


def test_all_lookups_failing_keeps_previous_result(checker):
    checker.run()
    FakeKavita.broken = (1, 2, 3, 4)
    try:
        result = checker.run()
    finally:
        FakeKavita.broken = ()
    assert result["error"] and len(result["series"]) == 2


def test_failed_lookup_keeps_that_series_previous_entry(checker):
    checker.run()
    FakeKavita.broken = (1,)
    try:
        assert [s["name"] for s in checker.run()["series"]] == ["Alpha", "Beta"]
    finally:
        FakeKavita.broken = ()


def test_run_prunes_ignored_ids_of_series_that_are_gone(checker):
    checker.set_ignored({4, 999})
    checker.run()
    assert checker.ignored() == {4}


def test_concurrent_ignores_lose_nothing(checker):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(checker.ignore, range(100, 140)))
    assert checker.ignored() == set(range(100, 140))
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(checker.unignore, range(100, 140)))
    assert checker.ignored() == set()


def test_cover_is_proxied_and_cached(api):
    FakeKavita.covers = 0
    r = api.get("/api/missing/cover/4")
    assert r.status_code == 200 and r.mimetype == "image/png" and r.data == b"\x89PNG-4"
    assert api.get("/api/missing/cover/4").data == b"\x89PNG-4" and FakeKavita.covers == 1


def test_page_uses_script_root_for_api(api):
    html = api.get("/missing", environ_overrides={"SCRIPT_NAME": "/manga"}).data.decode()
    assert 'window.MISS_API = "/manga/api/missing"' in html
