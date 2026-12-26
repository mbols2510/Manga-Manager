"""Official versions on Mangago and Comix: the tag in the chapter name, any earlier chapter of the same number."""
from datetime import datetime, timedelta, timezone

from manga_manager.app.tools.settings import TOOL_DEFAULTS
from manga_manager.app.tools.upgrades import find_upgrades, is_official

NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)


def ch(cid, num, scanlator="Unknown", name="", downloaded=True):
    return {"id": cid, "number": float(num), "scanlator": scanlator, "name": name or f"Ch.{num}",
            "downloaded": downloaded}


def manga(chapters):
    return {"id": 1, "title": "M", "source": "Mangago (EN)", "added": 0, "chapters": chapters}


def tagged(cid, num, downloaded=False):
    return ch(cid, num, "AkumaKira", f"Ch.{num} : [Official Translation]", downloaded)


def test_official_is_the_scanlator_or_a_bracket_tag_in_the_name():
    assert is_official("AkumaKira", "Ch.95 : [Official Translation]") and is_official("Official?")
    assert not is_official("Unknown", "Ch. 50 - An Official Debut")
    assert not is_official("unofficial", "Ch.1 [Official]") and not is_official("x", "Ch.1 [Unofficial]")


def test_default_sources():
    assert TOOL_DEFAULTS["upgrade.sources"][0] == ["MangaFire*", "Mangago*", "Comix*"]


def test_tagged_chapter_next_to_an_unknown_one_is_queued_once():
    _, st = find_upgrades([manga([ch(1, 95)])], {}, NOW, 7, 10)
    e = [manga([ch(1, 95), tagged(2, 95)])]
    found, st = find_upgrades(e, st, NOW, 7, 10)
    assert [c["chapter_id"] for c in found] == [2]
    assert find_upgrades(e, st, NOW, 7, 10)[0] == []


def test_both_versions_appearing_between_two_checks():
    _, st = find_upgrades([manga([ch(1, 1)])], {}, NOW, 7, 10)
    found, _ = find_upgrades([manga([ch(1, 1), ch(2, 2), tagged(3, 2)])], st, NOW, 7, 10)
    assert [c["chapter_id"] for c in found] == [3]


def test_first_sight_queues_nothing():
    found, _ = find_upgrades([manga([ch(1, 95), tagged(2, 95)])], {}, NOW, 7, 10)
    assert found == []


def test_state_from_before_the_update_does_not_queue_tagged_chapters_but_keeps_real_flips():
    old = {"1": {"seen": NOW.isoformat(), "known": [1, 2, 3], "off": [], "un": ["7.0"]}}
    e = [manga([ch(1, 95), tagged(2, 95), ch(3, 7, "official")])]
    found, st = find_upgrades(e, old, NOW, 7, 10)
    assert [c["chapter_id"] for c in found] == [3]
    assert find_upgrades(e, st, NOW, 7, 10)[0] == []


def test_a_re_listed_official_chapter_is_not_downloaded_again():
    _, st = find_upgrades([manga([ch(1, 5), tagged(2, 5, True)])], {}, NOW, 7, 10)
    found, _ = find_upgrades([manga([ch(1, 5), tagged(9, 5)])], st, NOW + timedelta(days=1), 7, 10)
    assert found == []


def test_first_run_after_the_update_records_tagged_rows_it_has_never_seen():
    old = {"1": {"seen": NOW.isoformat(), "known": [1], "off": [], "un": []}}
    found, _ = find_upgrades([manga([ch(1, 95), tagged(2, 95)])], old, NOW, 7, 10)
    assert found == []
