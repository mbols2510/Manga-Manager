"""Generate tiny sample CBZ/epub files under dev/samples (stdlib only).

    python3 dev/make_samples.py [target_dir]

Layout:  samples/manga/<Series>/<Series> - Chapter 001.cbz ...  (with ComicInfo.xml)
         samples/novels/<Series>/<Title>.epub
"""
from __future__ import annotations

import struct
import sys
import zipfile
import zlib
from pathlib import Path


def png(rgb: tuple[int, int, int], w: int = 32, h: int = 48) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def make_cbz(path: Path, series: str, number: str, pages: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    info = (f'<?xml version="1.0"?><ComicInfo><Series>{series}</Series><Number>{number}</Number>'
            f"<PageCount>{pages}</PageCount></ComicInfo>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for i in range(pages):
            z.writestr(f"{i + 1:03d}.png", png((40 * i % 256, 90, 160)))
        z.writestr("ComicInfo.xml", info)


def make_epub(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("content.opf",
                   '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                   f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">sample-{title}</dc:identifier>'
                   f"<dc:title>{title}</dc:title><dc:language>en</dc:language></metadata>"
                   '<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                   '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                   '<spine><itemref idref="c1"/></spine></package>')
        z.writestr("nav.xhtml", "<html xmlns='http://www.w3.org/1999/xhtml' xmlns:epub='http://www.idpf.org/2007/ops'><body>"
                   "<nav epub:type='toc'><ol><li><a href='c1.xhtml'>Start</a></li></ol></nav></body></html>")
        z.writestr("c1.xhtml", f"<html xmlns='http://www.w3.org/1999/xhtml'><body><p>{title}</p></body></html>")


def main(target: Path) -> None:
    for series in ("Sample Series A", "Sample Series B"):
        for n in (1, 2, 3):
            make_cbz(target / "manga" / series / f"{series} - Chapter {n:03d}.cbz", series, str(n))
    make_cbz(target / "manga" / "Sample Series A" / "Sample Series A - Chapter 003.5.cbz", "Sample Series A", "3.5")
    for title in ("Sample Novel Vol 1", "Sample Novel Vol 2"):
        make_epub(target / "novels" / "Sample Novel" / f"{title}.epub", title)
    print(f"samples written to {target}")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "samples")
