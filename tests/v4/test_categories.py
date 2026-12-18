"""Mature / blur categories match by glob or name prefix, like libraries do (ADULT_COMPLETE is 18+)."""
from datetime import datetime, timezone

from manga_manager.app.categories import is_mature, matches_any
from manga_manager.app.models import Library, Update
from manga_manager.app.pipeline.notify_text import build_embed, render_message
from manga_manager.app.settings_store import DEFAULTS

from .test_ui import H, _reset_throttle, ui  # noqa: F401


def test_glob_and_plain_name_matching():
    assert matches_any(["adult*", "hentai*"], "ADULT_COMPLETE") and matches_any(["adult*"], "Adult")
    assert matches_any(["Adult"], "ADULT_COMPLETE") and matches_any(["Adult"], "adult 18+")   # plain name = prefix
    assert not matches_any(["Adult"], "Adulting") and not matches_any(["adult*"], "Regular")
    assert matches_any(["*hentai"], "x_hentai") and matches_any(["[ab]dult"], "adult")
    assert not matches_any([], "Adult") and not matches_any(["adult*"], "")
    assert is_mature("ADULT_OFFICIAL") and is_mature("Hentai") and not is_mature("Regular")


def test_defaults_are_globs():
    mature = DEFAULTS["ui.mature_categories"][0]
    assert mature[:2] == ["adult*", "hentai*"]
    # fanfiction / novel libraries named like "+18 Fanfiction" are 18+ too (badge and frame), plain ones are not
    assert matches_any(mature, "+18 Fanfiction") and matches_any(mature, "Adult 18+") and not matches_any(mature, "Fanfiction")
    assert DEFAULTS["ui.blur_categories"][0] == ["hentai*"]


def test_notification_text_treats_adult_prefix_as_mature():
    e = build_embed(title="T", is_new=False, category="ADULT_COMPLETE", chapters=["1"], replaced=[], duplicates=[])
    assert e["color"] == 0xE4002B and "18+" in e["author"]["name"]
    title, _ = render_message(is_new=True, category="ADULT_COMPLETE", title="T", chapter_text="")
    assert "Adult" in title


async def test_adult_complete_gets_badge_and_frame_on_updates_and_aliases(app, ui, tmp_path):
    async with app.state.sessionmaker() as s, s.begin():
        lib = Library(name="ADULT_COMPLETE", category_rule="ADULT_COMPLETE", kavita_library_id=4, path=str(tmp_path / "x"))
        s.add(lib)
        await s.flush()
        s.add(Update(library_id=lib.id, title="Finished", media="manga", is_new=False, chapters=["1"], suwayomi_id=9,
                     created_at=datetime.now(timezone.utc)))
    page = (await ui.get("/updates")).text
    assert "18+" in page and 'class="framed"' in page and "/frame/adult-complete/0?v=" in page
    assert (await ui.get("/frame/adult-complete/0")).status_code == 200
    aliases = (await ui.get("/aliases")).text
    assert '"adult*"' in aliases                                          # patterns reach the page script
    assert "function catMatch" in (await ui.get("/static/aliases.js")).text
