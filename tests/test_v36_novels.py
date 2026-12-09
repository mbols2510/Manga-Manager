"""3.6.0: light novel epubs are filed into their own Kavita libraries (work in progress, off by default)."""
import os
import time

from manga_manager.config import Config, NovelLibrary, load_config
from manga_manager.kavita import KavitaSeries
from manga_manager.novels import NovelMover, safe_name

from test_pipeline import FakeKavita, FakeNotifier, env  # noqa: F401


class Hist:
    def __init__(self):
        self.updates = []

    def add_update(self, **kw):
        self.updates.append(kw)
        return len(self.updates)

    def novel_updates_without_series(self):
        return [{"id": i + 1, **u} for i, u in enumerate(self.updates) if not u.get("kavita_series_id")]

    def set_kavita_series(self, update_id, series_id):
        self.updates[update_id - 1]["kavita_series_id"] = series_id


def setup(tmp_path, enabled=True):
    inp, lib = tmp_path / "in" / "light", tmp_path / "lib" / "Light novels"
    inp.mkdir(parents=True); lib.mkdir(parents=True)
    cfg = Config(novels_enabled=enabled, settle_seconds=60, scan_delay=0,
                 novel_libraries=[NovelLibrary("Light novels", inp, 4, lib)])
    return cfg, inp, lib


def epub(folder, name, age=3600):
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / name
    f.write_bytes(b"PK epub")
    t = time.time() - age
    os.utime(f, (t, t))
    return f


def mover(cfg, kavita=None):
    kavita = kavita or FakeKavita([])
    hist, notifier = Hist(), FakeNotifier()
    return NovelMover(cfg, kavita, hist, notifier, sleep=lambda s: None), kavita, hist, notifier


def test_new_series_epubs_are_moved_scanned_recorded_and_announced(tmp_path):
    cfg, inp, lib = setup(tmp_path)
    epub(inp / "Re: Zero", "Volume 1.epub"); epub(inp / "Re: Zero", "Volume 2.epub")
    m, kavita, hist, notifier = mover(cfg)
    kavita.appear_on_scan = [KavitaSeries(11, "Re: Zero", 4, False, str(lib / "Re Zero"))]
    out = m.run()
    assert [u.title for u in out] == ["Re: Zero"] and out[0].is_new
    assert sorted(p.name for p in (lib / "Re Zero").iterdir()) == ["Volume 1.epub", "Volume 2.epub"]
    assert not (inp / "Re: Zero").exists(), "empty input folder removed"
    assert ("scan_library", 4) in kavita.calls
    row = hist.updates[0]
    assert row["media"] == "novel" and row["category"] == "Light novels" and row["chapters"] == ["Volume 1", "Volume 2"]
    assert row["kavita_series_id"] == 11
    assert notifier.sent[0]["is_new"] is True and notifier.sent[0]["chapters"] == ["Volume 1", "Volume 2"]


def test_existing_series_reuses_its_folder_and_only_scans_the_series(tmp_path):
    cfg, inp, lib = setup(tmp_path)
    (lib / "Mushoku Tensei").mkdir()
    (lib / "Mushoku Tensei" / "Volume 1.epub").write_bytes(b"old")
    epub(inp / "Mushoku Tensei", "Volume 1.epub"); epub(inp / "Mushoku Tensei", "Volume 2.epub")
    m, kavita, hist, _ = mover(cfg, FakeKavita([KavitaSeries(8, "Mushoku Tensei", 4, True, str(lib / "Mushoku Tensei"))]))
    out = m.run()
    assert not out[0].is_new and out[0].replaced == ["Volume 1.epub"]
    assert (lib / "Mushoku Tensei" / "Volume 1.epub").read_bytes() == b"PK epub"
    assert ("scan_series", 4, 8) in kavita.calls and ("scan_library", 4) not in kavita.calls
    assert hist.updates[0]["replaced"] == ["Volume 1"]


def test_folder_still_changing_or_empty_is_left_alone(tmp_path):
    cfg, inp, lib = setup(tmp_path)
    epub(inp / "Busy", "Volume 1.epub", age=5)                 # written 5 s ago, settle is 60 s
    (inp / "Empty").mkdir()
    epub(inp / "Partial", "Volume 1.epub"); epub(inp / "Partial", "Volume 2.epub.part", age=5)
    m, kavita, hist, _ = mover(cfg)
    assert m.run() == [] and not kavita.calls and not hist.updates
    assert (inp / "Busy" / "Volume 1.epub").exists() and (inp / "Partial" / "Volume 1.epub").exists()


def test_disabled_missing_input_and_dry_run_change_nothing(tmp_path):
    cfg, inp, lib = setup(tmp_path, enabled=False)
    epub(inp / "A", "Volume 1.epub")
    assert mover(cfg)[0].run() == [] and (inp / "A" / "Volume 1.epub").exists()
    cfg.novels_enabled = True; cfg.dry_run = True
    assert mover(cfg)[0].run() == [] and (inp / "A" / "Volume 1.epub").exists()
    cfg.dry_run = False; cfg.novel_libraries[0].input_dir = tmp_path / "nope"
    assert mover(cfg)[0].run() == []


def test_safe_name():
    assert safe_name('A: B/C?') == "A B C" and safe_name("  ..x.. ") == "x"


def test_novels_config(tmp_path):
    path = tmp_path / "c.yml"
    base = "libraries: [{category: R, kavita_library_id: 1, path: /m}]\n"
    path.write_text(base, encoding="utf-8")
    assert load_config(path).novels_enabled is False and load_config(path).novel_libraries == []
    path.write_text(base + "novels:\n  enabled: true\n  libraries:\n"
                    "    - {label: Light novels, input: /n/in, kavita_library_id: 4, path: /n/lib}\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.novels_enabled and cfg.novel_libraries[0].label == "Light novels" and cfg.novel_libraries[0].kavita_library_id == 4


def test_dashboard_filters_novels_from_manga_and_lists_novel_libraries(env):
    from manga_manager.covers import CoverStore
    from manga_manager.history import History
    from manga_manager.web import create_app
    from conftest import shared_db
    cfg, *_ = env
    cfg.novels_enabled = True
    cfg.novel_libraries = [NovelLibrary("Fanfiction", cfg.downloads, 5, cfg.downloads)]
    history = History(shared_db())
    history.add_update(title="Manga A", category="Regular", is_new=True, chapters=["1"], suwayomi_id=3)
    history.add_update(title="Novel B", category="Fanfiction", is_new=True, chapters=["Volume 1"], media="novel")
    client = create_app(cfg, history, CoverStore(cfg.suwayomi_thumbnails, None), None).test_client()
    assert [i["title"] for i in client.get("/api/updates?media=novel").get_json()["items"]] == ["Novel B"]
    assert [i["title"] for i in client.get("/api/updates?media=manga").get_json()["items"]] == ["Manga A"]
    assert client.get("/api/updates").get_json()["total"] == 2
    html = client.get("/").data.decode()
    assert 'data-media="novel"' in html and 'data-lib="Fanfiction"' in html
    cfg.novels_enabled = False
    assert 'data-media="novel"' not in create_app(cfg, history, CoverStore(cfg.suwayomi_thumbnails, None), None).test_client().get("/").data.decode()


def test_novel_notification_text_uses_the_library_name():
    from manga_manager.notifier import Notifier, render_novel_message
    t, m = render_novel_message(is_new=True, category="Fanfiction", title="AMP", chapter_text="● AMP (New)\n")
    assert "New Fanfiction Added" in t and '"AMP"' in m and "Manga" not in t + m and "BOOKS:" in m
    t, _ = render_novel_message(is_new=False, category="+18 Fanfiction", title="AMP", chapter_text="")
    assert t == "\U0001F51E +18 Fanfiction Updated \U0001F51E"
    n = Notifier("http://x", "T", template="MangaUpdates", media="novel")
    assert n.template == "" and n.chapter_text(["Vol 1"]) == "● Vol 1 (New)\n"


def test_novel_discord_card_has_no_manga_wording():
    from manga_manager.discord import build_embed, GOLD
    e = build_embed(title="AMP", is_new=True, category="+18 Fanfiction", chapters=["AMP"], replaced=[], duplicates=[], media="novel")
    assert e["color"] == GOLD and e["footer"]["text"] == "+18 Fanfiction updates"
    assert "Ch." not in e["description"] and "MANGA" not in e["author"]["name"] and "+18 FANFICTION" in e["author"]["name"]


def test_novel_notification_settings(tmp_path):
    path = tmp_path / "c.yml"
    base = "libraries: [{category: R, kavita_library_id: 1, path: /m}]\nntfy:\n  url: http://a\n  token: tok\n"
    path.write_text(base + "novels:\n  ntfy_topic: Nov\n  discord_webhook_url: http://hook\n", encoding="utf-8")
    cfg = load_config(path)
    assert (cfg.novels_ntfy_url, cfg.novels_ntfy_topic, cfg.novels_ntfy_token, cfg.novels_discord_webhook_url) == ("http://a", "Nov", "tok", "http://hook")
    path.write_text(base + "novels:\n  ntfy_url: https://other\n  ntfy_topic: Nov\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.novels_ntfy_url == "https://other" and cfg.novels_ntfy_token == ""     # the manga token stays with its server


def test_novel_updates_show_the_kavita_cover_and_get_linked_later(env):
    from manga_manager.covers import CoverStore
    from manga_manager.history import History
    from manga_manager.web import create_app
    from conftest import shared_db
    cfg, *_ = env
    history = History(shared_db())
    uid = history.add_update(title="Novel C", category="Fanfiction", is_new=True, chapters=["Vol 1"], media="novel",
                             kavita_library_id=5, destination="/books/Fanfiction/Novel C")
    client = create_app(cfg, history, CoverStore(cfg.suwayomi_thumbnails, None), None,
                        kavita_cover=lambda sid: (b"\xff\xd8img" + str(sid).encode(), "image/jpeg")).test_client()
    assert client.get("/api/updates?media=novel").get_json()["items"][0]["thumbnail"] is None
    assert client.get("/kcover/77.png").status_code == 404          # not a series the dashboard lists
    # the next run finds the series in Kavita and links it
    cfg2 = Config(novels_enabled=True, novel_libraries=[])
    NovelMover(cfg2, FakeKavita([KavitaSeries(77, "Novel C", 5, False, "/books/Fanfiction/Novel C")]), history,
               FakeNotifier(), sleep=lambda s: None)._link_series()
    assert client.get("/api/updates?media=novel").get_json()["items"][0]["thumbnail"] == "kcover/77.png"
    r = client.get("/kcover/77.png")
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.data.endswith(b"77")


def test_novel_without_kavita_cover_helper_is_a_404(env):
    from manga_manager.covers import CoverStore
    from manga_manager.history import History
    from manga_manager.web import create_app
    from conftest import shared_db
    cfg, *_ = env
    history = History(shared_db())
    history.add_update(title="Novel D", category="Fanfiction", is_new=True, chapters=["Vol 1"], media="novel", kavita_series_id=5)
    client = create_app(cfg, history, CoverStore(cfg.suwayomi_thumbnails, None), None).test_client()
    assert client.get("/kcover/5.png").status_code == 404


def test_novel_notifications_carry_the_kavita_cover(tmp_path):
    from manga_manager.auth import ThumbSigner
    from manga_manager.notifier import Notifier
    from manga_manager.discord import build_embed
    signer = ThumbSigner("s")
    assert signer.kpath(7).startswith("kcover/7.png?s=") and signer.kpath(7) != signer.path(7).replace("thumb", "kcover")
    assert signer.verify(7, signer.sign(7, "kavita:"), "kavita:") and not signer.verify(7, signer.sign(7), "kavita:") and not signer.verify(7, signer.sign(7, "kavita:"))
    posted = {}
    import manga_manager.notifier as nm
    class R: ok = True
    nm.requests.post = lambda **kw: posted.update(kw) or R()
    n = Notifier("http://ntfy", "T", token="x", dashboard_url="https://mm.test", media="novel", delay=0,
                 thumb_path=lambda sid: f"kcover/{sid}.png")
    assert n.send(title="AMP", is_new=True, category="Fanfiction", chapters=["AMP"], suwayomi_id=42)
    assert posted["json"]["attach"] == "https://mm.test/kcover/42.png" and posted["json"]["icon"] == "https://mm.test/kcover/42.png"
    e = build_embed(title="AMP", is_new=True, category="Fanfiction", chapters=["AMP"], replaced=[], duplicates=[],
                    cover_url="https://mm.test/kcover/42.png", media="novel")
    assert e["thumbnail"]["url"] == "https://mm.test/kcover/42.png"


def test_novel_notification_gets_the_series_id_for_the_cover(tmp_path):
    cfg, inp, lib = setup(tmp_path)
    epub(inp / "Re: Zero", "Volume 1.epub")
    m, kavita, hist, notifier = mover(cfg)
    kavita.appear_on_scan = [KavitaSeries(11, "Re: Zero", 4, False, str(lib / "Re Zero"))]
    m.run()
    assert notifier.sent[0]["suwayomi_id"] == 11
