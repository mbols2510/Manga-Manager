"""Media Issues: the CBZ repair, and the follow-up that repairs chapters a run moved when Kavita lists them."""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.kavita import AsyncKavitaClient
from manga_manager.app.pipeline.notify import OutboxService
from manga_manager.app.pipeline.store import PipelineStore
from manga_manager.app.settings_store import SettingsStore
from manga_manager.app.tools import settings as tool_settings  # noqa: F401  (registers the media.* defaults)
from manga_manager.app.tools.doubles import LibMap, PathMapper
from manga_manager.app.tools.media_fix import RepairError, repair_cbz
from manga_manager.app.tools.media_issues import MediaFixer, _iso, is_repairable, matches

from .test_media_epub import make_epub


def img(fmt="JPEG", mode="RGB", size=(30, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, (10, 120, 200) if mode == "RGB" else 128).save(buf, fmt)
    return buf.getvalue()


def make(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


def names(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        return sorted(z.namelist())


# ------------------------------------------------------------------ the repair itself
def test_unsupported_extensions_become_png_and_comicinfo_is_kept(tmp_path):
    src = make(tmp_path / "c.cbz", {"ComicInfo.xml": b"<ComicInfo><Series>S</Series></ComicInfo>",
                                    "001.jpg": img(), "002.jfif": img(), "003.xyz": img("PNG"), "004.webp": img("WEBP")})
    out = tmp_path / "out.cbz"
    rep = repair_cbz(src, out)
    assert names(out) == ["001.png", "002.png", "003.png", "004.png", "ComicInfo.xml"]
    assert rep.converted == 4 and rep.dropped == [] and rep.comicinfo
    with zipfile.ZipFile(out) as z:
        assert z.read("ComicInfo.xml") == b"<ComicInfo><Series>S</Series></ComicInfo>"
        assert all(Image.open(io.BytesIO(z.read(n))).format == "PNG" for n in z.namelist() if n.endswith(".png"))


def test_non_images_are_dropped_and_real_pngs_are_kept_byte_for_byte(tmp_path):
    png = img("PNG")
    src = make(tmp_path / "c.cbz", {"ComicInfo.xml": b"<x/>", "001.png": png, "002.jpg": img(), "Thumbs.db": b"junk",
                                    "notes.txt": b"hello", "__MACOSX/._001.png": b"x"})
    out = tmp_path / "out.cbz"
    rep = repair_cbz(src, out)
    assert names(out) == ["001.png", "002.png", "ComicInfo.xml"]
    assert rep.kept == 1 and rep.converted == 1 and sorted(rep.dropped) == ["Thumbs.db", "__MACOSX/._001.png", "notes.txt"]
    with zipfile.ZipFile(out) as z:
        assert z.read("001.png") == png


def test_png_named_file_with_jpeg_content_is_converted(tmp_path):
    src = make(tmp_path / "c.cbz", {"001.png": img("JPEG")})
    out = tmp_path / "out.cbz"
    rep = repair_cbz(src, out)
    assert rep.converted == 1 and rep.kept == 0
    with zipfile.ZipFile(out) as z:
        assert Image.open(io.BytesIO(z.read("001.png"))).format == "PNG"


def test_name_collisions_keep_both_pages(tmp_path):
    src = make(tmp_path / "c.cbz", {"001.jpg": img(), "001.gif": img("GIF", "P")})
    out = tmp_path / "out.cbz"
    repair_cbz(src, out)
    assert names(out) == ["001.png", "001__1.png"]


def test_exotic_modes_and_animation_become_png(tmp_path):
    cmyk, anim = io.BytesIO(), io.BytesIO()
    Image.new("CMYK", (20, 20)).save(cmyk, "JPEG")
    frames = [Image.new("P", (20, 20), i) for i in range(3)]
    frames[0].save(anim, "GIF", save_all=True, append_images=frames[1:])
    src = make(tmp_path / "c.cbz", {"1.jpg": cmyk.getvalue(), "2.gif": anim.getvalue()})
    out = tmp_path / "out.cbz"
    assert repair_cbz(src, out).converted == 2


def test_a_broken_page_aborts_and_leaves_nothing_behind(tmp_path):
    src = make(tmp_path / "c.cbz", {"001.jpg": img(), "002.jpg": b"not an image at all"})
    out = tmp_path / "out.cbz"
    with pytest.raises(RepairError, match="002.jpg"):
        repair_cbz(src, out)
    assert not out.exists()


def test_no_pages_and_not_a_zip_are_refused(tmp_path):
    out = tmp_path / "out.cbz"
    with pytest.raises(RepairError, match="no image page"):
        repair_cbz(make(tmp_path / "a.cbz", {"ComicInfo.xml": b"<x/>", "x.bogus": b"zz"}), out)
    (tmp_path / "b.cbz").write_bytes(b"this is not a zip")
    with pytest.raises(RepairError, match="cannot read"):
        repair_cbz(tmp_path / "b.cbz", out)
    assert not out.exists()


def test_path_matching_survives_another_mount():
    assert matches("/manga/Regular/S/Ch 1.cbz", "/MANGA/regular/s/ch 1.CBZ")
    assert matches("/data/lib/S/Ch 1.cbz", "/manga/Regular/S/Ch 1.cbz")
    assert not matches("/manga/Regular/S/Ch 1.cbz", "/manga/Regular/S/Ch 2.cbz")


# ------------------------------------------------------------------ the service
class Kv3:
    """Kavita with a Media Issues list and a series; every request is recorded."""

    def __init__(self, root: Path):
        self.root = root
        self.errors: list[dict] = []
        self.cleared = 0
        self.scans: list[tuple[int, int]] = []
        self.busy_polls: list[bool] = []
        self.order: list[str] = []
        self.series = [{"id": 7, "name": "Series", "libraryId": 1, "folderPath": "/manga/Regular/Series"}]
        self.transport = httpx.MockTransport(self._handle)

    def client(self):
        return AsyncKavitaClient("http://k", "key", cache=TTLCache(0), transport=self.transport)

    def _handle(self, r: httpx.Request) -> httpx.Response:
        p = r.url.path
        if p == "/api/Plugin/authenticate":
            return httpx.Response(200, json={"token": "t"})
        if p == "/api/Server/media-errors":
            return httpx.Response(200, json=list(self.errors))
        if p == "/api/Server/clear-media-alerts":
            self.cleared += 1
            self.errors.clear()
            self.order.append("clear")
            return httpx.Response(200)
        if p == "/api/Series/all-v2":
            return httpx.Response(200, json=self.series)
        if p == "/api/Series/scan":
            b = json.loads(r.content)
            self.scans.append((b["libraryId"], b["seriesId"]))
            self.order.append("scan")
            return httpx.Response(200)
        if p == "/api/Server/activity":
            return httpx.Response(200, json={"running": [], "scheduled": [], "scheduledTotal": 0,
                                             "upcoming": [{"taskId": "cleanup"}], "recentJobs": [{"x": 1}]})
        if p == "/api/Server/is-task-running":
            return httpx.Response(200, json=False)
        return httpx.Response(404)


class Ntfy:
    def __init__(self):
        self.received = []
        self.transport = httpx.MockTransport(lambda r: (self.received.append(json.loads(r.content)), httpx.Response(200))[1])


@pytest.fixture
async def fx(sm, tmp_path):
    from sqlalchemy import text
    async with sm() as s, s.begin():
        await s.execute(text("TRUNCATE tool_state, audit_log, trash RESTART IDENTITY"))
    root, data = tmp_path / "lib", tmp_path / "data"
    root.mkdir()
    data.mkdir()
    kavita, ntfy, sleeps = Kv3(root), Ntfy(), []

    async def sleep(s):
        sleeps.append(s)
    settings = SettingsStore(sm)
    await settings.set_many({"notify.ntfy_url": "http://ntfy.test", "notify.delay_seconds": 0.0})
    outbox = OutboxService(sm, settings, transport=ntfy.transport, sleep=sleep)

    async def mapper():
        return PathMapper([LibMap(1, "Regular", str(root), ["/manga/Regular"])])
    fixer = MediaFixer(sessionmaker=sm, kavita=kavita.client(), settings=settings, store=PipelineStore(sm), outbox=outbox,
                       data_dir=data, mapper=mapper, sleep=sleep)
    return fixer, kavita, root, data, ntfy, settings


def broken_chapter(root: Path, name="Chapter 1.cbz") -> tuple[Path, str]:
    path = make(root / "Series" / name, {"ComicInfo.xml": b"<ComicInfo/>", "001.jpg": img(), "002.jpe": img(),
                                         "Thumbs.db": b"x"})
    return path, f"/manga/Regular/Series/{name}"


def old(entry: dict, **kw) -> dict:
    return {**entry, "added": "2020-01-01T00:00:00+00:00", **kw}


class P:      # what the engine hook gets: a Processed with moves
    def __init__(self, dst: str, lib=1):
        self.moves = [{"kind": "move", "dst": dst}, {"kind": "trash", "dst": "/x.cbz"}]
        self.title = "Series"
        self.library = type("L", (), {"kavita_library_id": lib})()


async def test_a_moved_chapter_listed_in_media_issues_is_repaired_then_rescanned(fx):
    fixer, kavita, root, data, ntfy, _ = fx
    path, kpath = broken_chapter(root)
    assert await fixer.register_moved([P(str(path)), P(str(root / "Series" / "notes.txt"))]) == 1
    await fixer.kv.update("pending", lambda cur: [old(e) for e in cur], [])
    kavita.errors = [{"filePath": kpath, "comment": "unsupported image", "extension": ".cbz"}]

    out = await fixer.run_pending()

    assert out["idle"] is False and not out["failed"]
    assert names(path) == ["001.png", "002.png", "ComicInfo.xml"]
    assert kavita.cleared == 0 and kavita.scans == [(1, 7)], "the series is scanned again; the list is not cleared"
    trashed = list((data / "trash").rglob("Chapter 1.cbz"))
    assert len(trashed) == 1 and "002.jpe" in names(trashed[0]), "the original is kept in the trash"
    assert [e["state"] for e in await fixer.pending()] == ["fixed"]

    # second look: Kavita reads it now and has dropped its entry
    kavita.errors.clear()
    await fixer.kv.update("pending", lambda cur: [{**e, "fixed_at": "2020-01-01T00:00:00+00:00"} for e in cur], [])
    out = await fixer.run_pending()
    assert out["fixed"] == 1 and await fixer.pending() == []
    assert [h["status"] for h in await fixer.history()][:2] == ["fixed", "repaired"]
    assert ntfy.received == []


async def test_a_chapter_that_is_not_listed_is_just_forgotten(fx):
    fixer, kavita, root, *_ = fx
    path, _kpath = broken_chapter(root)
    await fixer.register_moved([P(str(path))])
    await fixer.kv.update("pending", lambda cur: [old(e) for e in cur], [])
    before = path.read_bytes()
    out = await fixer.run_pending()
    assert out["clean"] == 1 and await fixer.pending() == [] and path.read_bytes() == before
    assert kavita.cleared == 0 and kavita.scans == []


async def test_a_fresh_entry_waits_for_kavita_to_settle(fx):
    fixer, kavita, root, *_ = fx
    path, kpath = broken_chapter(root)
    await fixer.register_moved([P(str(path))])
    kavita.errors = [{"filePath": kpath}]
    out = await fixer.run_pending()
    assert out["waiting"] == 1 and kavita.cleared == 0 and len(await fixer.pending()) == 1


async def test_still_listed_after_the_repair_alerts_once_and_is_dropped(fx):
    fixer, kavita, root, data, ntfy, _ = fx
    path, kpath = broken_chapter(root)
    await fixer.kv.set("pending", [old({"path": str(path), "library_id": 1, "title": "Series", "state": "fixed"},
                                       fixed_at="2020-01-01T00:00:00+00:00")])
    kavita.errors = [{"filePath": kpath}]
    out = await fixer.run_pending()
    assert out["failed"] == 1 and await fixer.pending() == []
    assert kavita.cleared == 0, "no second repair attempt"
    await fixer.outbox.deliver_due()
    assert len(ntfy.received) == 1 and "Chapter 1.cbz" in ntfy.received[0]["message"]


async def test_an_unrepairable_file_is_left_alone_and_reported(fx):
    fixer, kavita, root, data, ntfy, _ = fx
    path = make(root / "Series" / "Bad.cbz", {"001.jpg": b"corrupt"})
    await fixer.register_moved([P(str(path))])
    await fixer.kv.update("pending", lambda cur: [old(e) for e in cur], [])
    kavita.errors = [{"filePath": "/manga/Regular/Series/Bad.cbz"}]
    before = path.read_bytes()
    out = await fixer.run_pending()
    assert out["failed"] == 1 and path.read_bytes() == before and kavita.cleared == 0
    assert not list(root.rglob("*.mmtmp")) and await fixer.pending() == []


async def test_auto_fix_off_registers_nothing(fx):
    fixer, _, root, _, _, settings = fx
    await settings.set_many({"media.auto_fix": False})
    path, _ = broken_chapter(root)
    assert await fixer.register_moved([P(str(path))]) == 0 and await fixer.pending() == []


async def test_only_cbz_and_epub_files_are_looked_at_and_fix_now_repairs_what_is_listed(fx):
    fixer, kavita, root, *_ = fx
    path, kpath = broken_chapter(root)
    kavita.errors = [{"filePath": kpath, "comment": "x"}, {"filePath": "/manga/Regular/Series/book.pdf"}]
    issues = await fixer.issues()
    assert [i["path"] for i in issues] == [str(path)] and issues[0]["series"]["id"] == 7 and issues[0]["exists"]
    out = await fixer.fix_now()
    assert out["repaired"] == 1 and names(path) == ["001.png", "002.png", "ComicInfo.xml"]
    assert kavita.order == ["scan"] and kavita.cleared == 0
    assert [e["state"] for e in await fixer.pending()] == ["fixed"]



# ------------------------------------------------------------------ EPUB
def broken_epub(root: Path, name="Book.epub") -> tuple[Path, str]:
    path = make_epub(root / "Series", mimetype_first=False, bad_xhtml=True, name=name)
    return path, f"/manga/Regular/Series/{name}"


def test_is_repairable_covers_cbz_zip_and_epub():
    assert all(is_repairable(p) for p in ("a.cbz", "a.ZIP", "b.epub", "b.EPUB")) and not is_repairable("a.pdf")


async def test_issues_lists_epub_files(fx):
    fixer, kavita, root, *_ = fx
    path, kpath = broken_epub(root)
    kavita.errors = [{"filePath": kpath, "comment": "bad epub"}, {"filePath": "/manga/Regular/Series/x.pdf"}]
    issues = await fixer.issues()
    assert [i["path"] for i in issues] == [str(path)] and issues[0]["exists"] and issues[0]["series"]["id"] == 7


async def test_fix_now_repairs_epub_and_trashes_original(fx):
    fixer, kavita, root, data, *_ = fx
    path, kpath = broken_epub(root)
    original = path.read_bytes()
    kavita.errors = [{"filePath": kpath}]
    out = await fixer.fix_now()
    assert out["repaired"] == 1 and out["failed"] == 0
    assert path.read_bytes() != original
    with zipfile.ZipFile(path) as z:
        assert z.infolist()[0].filename == "mimetype" and z.infolist()[0].compress_type == zipfile.ZIP_STORED
    trashed = list((data / "trash").rglob("Book.epub"))
    assert len(trashed) == 1 and trashed[0].read_bytes() == original
    assert kavita.scans == [(1, 7)] and kavita.cleared == 0
    assert [e["state"] for e in await fixer.pending()] == ["fixed"]
    assert (await fixer.history())[0]["status"] == "repaired"


async def test_register_moved_remembers_epub(fx):
    fixer, kavita, root, *_ = fx
    path, kpath = broken_epub(root)
    assert await fixer.register_moved([P(str(path)), P(str(root / "Series" / "notes.pdf"))]) == 1
    await fixer.kv.update("pending", lambda cur: [old(e) for e in cur], [])
    kavita.errors = [{"filePath": kpath}]
    out = await fixer.run_pending()
    assert not out["failed"] and kavita.scans == [(1, 7)]
    assert zipfile.ZipFile(path).infolist()[0].filename == "mimetype"


async def test_epub_that_needs_nothing_is_reported_not_rewritten(fx):
    fixer, kavita, root, data, *_ = fx
    path = make_epub(root / "Series", name="Fine.epub")
    before = path.read_bytes()
    kavita.errors = [{"filePath": "/manga/Regular/Series/Fine.epub"}]
    out = await fixer.fix_now()
    assert out["repaired"] == 0 and out["failed"] == 1
    assert path.read_bytes() == before and not list((data / "trash").rglob("Fine.epub")) and kavita.scans == []
    hist = await fixer.history()
    assert hist[0]["status"] == "failed" and "nothing to repair" in hist[0]["detail"]
    assert not list(root.rglob("*.mmtmp"))
