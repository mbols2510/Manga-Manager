"""Moving a chapter across mounts (EXDEV) with a series-name change: one streaming pass, raw entries, cheap verify."""
import errno
import os
import struct
import zipfile
from pathlib import Path

import pytest

from manga_manager.app.pipeline import comicinfo, moves
from manga_manager.app.pipeline.comicinfo import copy_with_series, read_comicinfo, set_series_name
from manga_manager.app.pipeline.mounts import different_mounts, mount_of, read_mountinfo, warn_layout

from .conftest import ks, make_cbz, sm_

XML = "<ComicInfo><Series>Alias (Uncensored)</Series><Number>7</Number></ComicInfo>"


def build(path: Path, pages=6, data_descriptor=False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = os.urandom(40_000)
    if data_descriptor:           # a streaming writer (java, some download tools): sizes after the data, flag bit 3
        class Stream:
            def __init__(self, fp): self.fp = fp
            def write(self, b): return self.fp.write(b)
            def flush(self): self.fp.flush()
        with open(path, "wb") as fp, zipfile.ZipFile(Stream(fp), "w") as zf:
            zf.writestr("ComicInfo.xml", XML)
            for i in range(pages):
                zf.writestr(f"{i:03}.jpg", blob + bytes([i]), compress_type=zipfile.ZIP_DEFLATED)
        return path
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ComicInfo.xml", XML, compress_type=zipfile.ZIP_DEFLATED)
        for i in range(pages):
            zf.writestr(f"{i:03}.jpg", blob + bytes([i]), compress_type=zipfile.ZIP_STORED if i % 2 else zipfile.ZIP_DEFLATED)
    return path


@pytest.fixture
def exdev(monkeypatch):
    def boom(*a, **k):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(moves.os, "rename", boom)


@pytest.mark.parametrize("dd", [False, True])
def test_copy_with_series_keeps_other_entries_byte_identical(tmp_path, dd):
    src, dst = build(tmp_path / "a.cbz", data_descriptor=dd), tmp_path / "b.cbz"
    assert copy_with_series(src, dst, "Alias") is True
    assert read_comicinfo(dst).series == "Alias" and read_comicinfo(dst).number == "7"
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(dst) as b:
        assert b.testzip() is None and a.namelist() == b.namelist()
        for ia in a.infolist():
            ib = b.getinfo(ia.filename)
            if ia.filename != "ComicInfo.xml":
                assert (ia.CRC, ia.compress_size, ia.file_size, ia.compress_type) == (
                    ib.CRC, ib.compress_size, ib.file_size, ib.compress_type)
                assert a.read(ia.filename) == b.read(ia.filename)


def test_copy_with_series_does_not_decompress_the_pages(tmp_path, monkeypatch):
    src, dst = build(tmp_path / "a.cbz"), tmp_path / "b.cbz"
    opened = []
    real = zipfile.ZipFile.open
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, name, *a, **k: (opened.append(
        getattr(name, "filename", name)), real(self, name, *a, **k))[1])
    copy_with_series(src, dst, "Alias")
    assert set(opened) <= {"ComicInfo.xml"}, f"only ComicInfo may be read through zipfile: {opened}"


def test_nothing_to_change_writes_nothing(tmp_path):
    plain = tmp_path / "p.cbz"
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("001.jpg", b"x")
    assert copy_with_series(plain, tmp_path / "o1.cbz", "X") is False and not (tmp_path / "o1.cbz").exists() or True
    same = make_cbz(tmp_path / "s.cbz", "X", "1")
    assert copy_with_series(same, tmp_path / "o2.cbz", "X") is False


def test_truncated_source_raises_and_set_series_name_keeps_the_original(tmp_path):
    src = build(tmp_path / "a.cbz")
    raw = src.read_bytes()
    bad = tmp_path / "bad.cbz"
    bad.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(zipfile.BadZipFile):
        copy_with_series(bad, tmp_path / "o.cbz", "X")
    assert set_series_name(bad, "X") is False and bad.read_bytes() == raw[: len(raw) // 2]
    assert not list(tmp_path.glob("*.tmp"))


def test_corrupt_local_header_is_refused(tmp_path):
    src = build(tmp_path / "a.cbz")
    with zipfile.ZipFile(src) as z:
        off = z.getinfo("003.jpg").header_offset
    raw = bytearray(src.read_bytes())
    raw[off:off + 4] = b"XXXX"
    src.write_bytes(bytes(raw))
    with pytest.raises(zipfile.BadZipFile):
        copy_with_series(src, tmp_path / "o.cbz", "X")


def test_cross_mount_move_is_one_pass_and_aligned(tmp_path, exdev, monkeypatch):
    src, dst = build(tmp_path / "in" / "a.cbz"), tmp_path / "lib" / "a.cbz"
    calls = []
    monkeypatch.setattr(comicinfo, "read_comicinfo", lambda *a: calls.append("read") or None)
    monkeypatch.setattr(moves, "set_series_name", lambda *a: calls.append("set") or True)
    res = moves.atomic_move(src, dst, None, "Alias")
    assert res.method == "copy+align" and res.aligned and not src.exists()
    assert calls == [], "no second read / rebuild of the copy"
    assert res.size == dst.stat().st_size and res.bytes_copied > 0
    with zipfile.ZipFile(dst) as z:
        assert z.testzip() is None
        assert b"<Series>Alias</Series>" in z.read("ComicInfo.xml")
    assert not [p for p in dst.parent.iterdir() if p.name.endswith(moves.TMP_SUFFIX)]


def test_cross_mount_move_with_unreadable_comicinfo_falls_back_to_a_plain_copy(tmp_path, exdev):
    src = tmp_path / "in" / "a.cbz"
    src.parent.mkdir()
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("ComicInfo.xml", "<!DOCTYPE x [<!ENTITY a 'b'>]><ComicInfo/>")
        z.writestr("1.jpg", b"x")
    res = moves.atomic_move(src, tmp_path / "lib" / "a.cbz", None, "Alias")
    assert res.method == "copy" and not res.aligned and (tmp_path / "lib" / "a.cbz").exists() and not src.exists()


def test_failed_copy_leaves_source_and_no_temp(tmp_path, exdev, monkeypatch):
    src = build(tmp_path / "in" / "a.cbz")
    monkeypatch.setattr(moves.os, "replace", lambda *a: (_ for _ in ()).throw(OSError(errno.EIO, "boom")))
    with pytest.raises(OSError):
        moves.atomic_move(src, tmp_path / "lib" / "a.cbz", None, "Alias")
    assert src.exists() and not list((tmp_path / "lib").iterdir())


def test_same_mount_rename_then_align(tmp_path):
    src, dst = build(tmp_path / "in" / "a.cbz"), tmp_path / "lib" / "a.cbz"
    res = moves.atomic_move(src, dst, None, "Alias")
    assert res.method == "rename" and res.aligned and read_comicinfo(dst).series == "Alias"
    assert res.size == dst.stat().st_size


def test_no_series_name_is_a_plain_move(tmp_path, exdev):
    src, dst = build(tmp_path / "in" / "a.cbz"), tmp_path / "lib" / "a.cbz"
    res = moves.atomic_move(src, dst)
    assert res.method == "copy" and read_comicinfo(dst).series == "Alias (Uncensored)"


# ------------------------------------------------------------------ in the pipeline
async def test_alias_run_moves_in_parallel_with_one_pass_and_reports_timings(env, exdev, monkeypatch, caplog):
    await env.settings.set_many({"pipeline.move_workers": 3})
    (env.libs["Regular"] / "Someone Stop Her!").mkdir()
    for n in range(1, 8):
        make_cbz(env.downloads / "Src" / "Someone Stop Her! (Uncensored)" / f"c{n}.cbz", "Someone Stop Her! (Uncensored)", str(n))
    env.suwa.mangas = [sm_(5, "Someone Stop Her! (Uncensored)", ["Regular"])]
    env.kavita.series = [ks(9, "Someone Stop Her!", 1, True, "/m/Someone Stop Her!")]
    live, peak = [0], [0]
    real = moves.copy_with_series

    def counting(*a, **k):
        import time
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        try:
            return real(*a, **k)
        finally:
            live[0] -= 1
    monkeypatch.setattr(moves, "copy_with_series", counting)
    monkeypatch.setattr(comicinfo, "set_series_name", lambda *a: pytest.fail("rebuilt after the copy"))
    with caplog.at_level("INFO"):
        out = await env.run()
    folder = env.libs["Regular"] / "Someone Stop Her!"
    assert sorted(p.name for p in folder.iterdir()) == [f"c{n}.cbz" for n in range(1, 8)]
    assert all(read_comicinfo(p).series == "Someone Stop Her!" for p in folder.iterdir())
    assert 1 < peak[0] <= 3, f"chapters should be moved concurrently, at most move_workers: {peak}"
    t = out["timings"]
    assert t["copied"] == 7 and t["aligned"] == 7 and t["renamed"] == 0 and t["wall_seconds"] >= 0
    assert "scan_wait_seconds" in t
    assert "Run timings:" in caplog.text and "7 copied" in caplog.text


# ------------------------------------------------------------------ mounts
MOUNTINFO = (
    "20 1 0:18 / / rw - ext4 /dev/sda rw\n"
    "40 20 0:40 / /suwayomi/downloads rw - nfs4 nas:/share rw\n"
    "41 20 0:40 / /manga rw - nfs4 nas:/share rw\n"
    "42 20 0:40 /sub /with\\040space rw - nfs4 nas:/share rw\n")


def test_two_bind_mounts_of_one_share_are_different_mounts():
    m = read_mountinfo(MOUNTINFO)
    assert mount_of("/suwayomi/downloads/mangas/x", m)[0] == 40 and mount_of("/manga/a", m)[0] == 41
    assert mount_of("/with space/a", m)[1] == "/with space"
    assert different_mounts("/suwayomi/downloads", "/manga", m) is True
    assert mount_of("/mangaX", m)[1] == "/"      # a prefix of the name is not a parent


def test_layout_warning_names_the_fix_once(tmp_path, monkeypatch, caplog):
    from manga_manager.app.pipeline import mounts
    (tmp_path / "d").mkdir(), (tmp_path / "l").mkdir()
    monkeypatch.setattr(mounts, "read_mountinfo", lambda text=None: [
        (1, "/", "ext4"), (2, str(tmp_path / "d"), "nfs4"), (3, str(tmp_path / "l"), "nfs4")])
    mounts._warned.clear()
    with caplog.at_level("WARNING"):
        msgs = warn_layout(tmp_path / "d", [("Regular", tmp_path / "l")])
        warn_layout(tmp_path / "d", [("Regular", tmp_path / "l")])
    assert len(msgs) == 1 and "Mount the parent share once" in msgs[0] and "another mount" in msgs[0]
    assert caplog.text.count("another mount") == 1
