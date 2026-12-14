"""Synthetic benchmark for moving alias chapters across mounts: 85 CBZ of ~15 MB, each needing a series-name change.

  python dev/bench_move.py [--files 85] [--mb 15] [--dir /tmp/bench] [--workers 4] [--keep]

Compares the 4.0.0-rc4 way (copy2, read ComicInfo, rebuild the zip with recompression, testzip, replace) with
the current way (atomic_move: one streaming raw copy with the ComicInfo entry replaced, cheap verify). rename()
is forced to fail with EXDEV so the copy path runs even when both folders are on one filesystem. Use --dir on a
real network share to see the effect of latency; on a local disk the numbers show CPU and extra passes only.
"""
from __future__ import annotations

import argparse
import errno
import os
import shutil
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from manga_manager.app.pipeline import comicinfo, moves   # noqa: E402

XML = "<ComicInfo><Series>Someone Stop Her! (Uncensored)</Series><Number>{n}</Number></ComicInfo>"
TARGET = "Someone Stop Her!"


def make_cbz(path: Path, n: int, mb: float) -> None:
    rnd = os.urandom(1 << 20)
    pages = max(1, int(mb * 2))                 # ~512 KB per page
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("ComicInfo.xml", XML.format(n=n))
        for i in range(pages):
            z.writestr(f"{i:03d}.jpg", rnd[i % 512:i % 512 + 512 * 1024] + i.to_bytes(4, "big"))


def legacy_set_series_name(path: Path, series: str) -> bool:
    """4.0.0-rc4 comicinfo.set_series_name: rebuild every entry, then a full testzip."""
    with zipfile.ZipFile(path) as zf:
        name = next(n for n in zf.namelist() if n.lower().rsplit("/", 1)[-1] == "comicinfo.xml")
        root = ElementTree.fromstring(comicinfo._read_capped(zf, name))
        root.find("Series").text = series
        new_xml = b'<?xml version="1.0" encoding="utf-8"?>\n' + ElementTree.tostring(root, encoding="utf-8")
        tmp = path.with_name(path.name + ".tmp")
        with zipfile.ZipFile(tmp, "w") as out:
            for info in zf.infolist():
                data = new_xml if info.filename == name else zf.read(info.filename)
                out.writestr(info, data, compress_type=info.compress_type)
    with zipfile.ZipFile(tmp) as check:
        assert check.testzip() is None
    os.replace(tmp, path)
    return True


def legacy_move(src: Path, dst: Path) -> None:
    tmp = dst.with_name("." + dst.name + ".mmtmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    src.unlink()
    if (comicinfo.read_comicinfo(dst).series or "") != TARGET:
        legacy_set_series_name(dst, TARGET)


def run(label: str, files: list[Path], dest: Path, fn, workers: int) -> float:
    t = time.monotonic()
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(lambda f: fn(f, dest / f.name), files))
    dt = time.monotonic() - t
    print(f"{label:<44}{dt:8.1f} s")
    return dt


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", type=int, default=85)
    ap.add_argument("--mb", type=float, default=15)
    ap.add_argument("--dir", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="mmbench-", dir=a.dir))
    try:
        def fresh(name: str) -> tuple[Path, Path, list[Path]]:
            src, dst = root / name / "downloads", root / name / "library"
            src.mkdir(parents=True), dst.mkdir()
            files = []
            for n in range(a.files):
                f = src / f"Someone Stop Her_Chapter {n}.cbz"
                shutil.copy2(master, f)
                files.append(f)
            return src, dst, files

        master = root / "master.cbz"
        make_cbz(master, 1, a.mb)
        print(f"{a.files} files of {master.stat().st_size / 1e6:.1f} MB in {root}, rename forced to EXDEV")
        real_rename = os.rename

        def exdev(*_a, **_k):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        os.rename = exdev
        try:
            _, d1, f1 = fresh("old")
            old = run("rc4: copy, read, rebuild zip, testzip (1 thread)", f1, d1, legacy_move, 1)
            results = {}
            for rnd in (1, 2):               # twice, in alternating order: disk write-back makes later runs slower
                for w in ((1, a.workers) if rnd == 1 else (a.workers, 1)):
                    _, d, f = fresh(f"new{w}-{rnd}")
                    results.setdefault(w, []).append(run(f"now: raw pass + cheap verify ({w} thread(s)), round {rnd}",
                                                         f, d, lambda s, d_: moves.atomic_move(s, d_, None, TARGET), w))
                    shutil.rmtree(d.parent, ignore_errors=True)
            new1, newn = min(results[1]), min(results[a.workers])
        finally:
            os.rename = real_rename
        bad = [p.name for p in d1.iterdir() if comicinfo.read_comicinfo(p).series != TARGET]
        assert not bad, bad
        with zipfile.ZipFile(next(d1.iterdir())) as z:
            assert z.testzip() is None
        print(f"speed-up vs rc4: {old / new1:.1f}x single thread, {old / newn:.1f}x with {a.workers} workers (best rounds)")
    finally:
        if not a.keep:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
