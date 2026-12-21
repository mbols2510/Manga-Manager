"""EPUB repair: only the fixes a file needs, original untouched."""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from manga_manager.app.tools.media_epub import EpubReport, needs_repair, repair_epub
from manga_manager.app.tools.media_fix import RepairError

CONTAINER = ('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
             '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
             '</container>')
GOOD_XHTML = ('<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head>'
             '<body><p>Hello</p>{img}</body></html>')
BAD_XHTML = ('<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head>'
             '<body><p>Fish & chips<br>second line&nbsp;end</p></body></html>')
NCX = ('<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/>'
       '<docTitle><text>t</text></docTitle><navMap>'
       '<navPoint id="n1" playOrder="1"><navLabel><text>One</text></navLabel><content src="ch1.xhtml"/></navPoint>'
       '{extra}</navMap></ncx>')
NAV = ('<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
       '<head><title>nav</title></head><body><nav epub:type="toc"><ol><li><a href="ch1.xhtml">One</a></li>{extra}</ol></nav>'
       '</body></html>')


def picture(fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (20, 30), (200, 40, 40)).save(buf, fmt)
    return buf.getvalue()


def make_epub(tmp: Path, *, mimetype_first=True, bad_xhtml=False, missing_ref=False, bad_image=False,
              wrong_image=False, case_clash=False, name="book.epub") -> Path:
    manifest = ['<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>',
                '<item id="cover" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>']
    spine = ['<itemref idref="c1"/>']
    ncx_extra = nav_extra = ""
    entries = {"OEBPS/ch1.xhtml": (BAD_XHTML if bad_xhtml else GOOD_XHTML.format(img='<img src="cover.jpg" alt=""/>')).encode(),
               "OEBPS/cover.jpg": picture("JPEG")}
    if missing_ref:
        manifest.append('<item id="c2" href="gone.xhtml" media-type="application/xhtml+xml"/>')
        spine.append('<itemref idref="c2"/>')
        ncx_extra = '<navPoint id="n2" playOrder="2"><navLabel><text>Two</text></navLabel><content src="gone.xhtml"/></navPoint>'
        nav_extra = '<li><a href="gone.xhtml">Two</a></li>'
    if bad_image:
        manifest.append('<item id="p1" href="p1.png" media-type="image/png"/>')
        entries["OEBPS/p1.png"] = picture("PNG")[:40]                                  # truncated
        entries["OEBPS/ch1.xhtml"] = GOOD_XHTML.format(img='<img src="cover.jpg" alt=""/><img src="p1.png" alt=""/>').encode()
    if case_clash:
        manifest.append('<item id="Cover" href="cover.xhtml" media-type="application/xhtml+xml"/>')
        spine.insert(0, '<itemref idref="Cover"/>')
        entries["OEBPS/cover.xhtml"] = GOOD_XHTML.format(img='<img src="cover.jpg" alt=""/>').encode()
    if wrong_image:
        entries["OEBPS/cover.jpg"] = picture("PNG")                                   # PNG bytes, .jpg name
    opf = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier><dc:title>T</dc:title>'
           '<dc:language>en</dc:language><meta name="cover" content="cover"/></metadata>'
           f'<manifest>{"".join(manifest)}</manifest><spine toc="ncx">{"".join(spine)}</spine></package>')
    entries.update({"OEBPS/content.opf": opf.encode(), "OEBPS/toc.ncx": NCX.format(extra=ncx_extra).encode(),
                    "OEBPS/nav.xhtml": NAV.format(extra=nav_extra).encode(), "META-INF/container.xml": CONTAINER.encode()})
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / name
    with zipfile.ZipFile(path, "w") as z:
        if mimetype_first:
            z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        for n, data in entries.items():
            z.writestr(n, data, zipfile.ZIP_DEFLATED)
        if not mimetype_first:
            z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
    return path


def read(path: Path, name: str) -> bytes:
    with zipfile.ZipFile(path) as z:
        return z.read(name)


def test_valid_epub_needs_nothing(tmp_path):
    assert needs_repair(make_epub(tmp_path)) == []


def test_valid_epub_report_is_empty_and_dst_not_written(tmp_path):
    src, dst = make_epub(tmp_path), tmp_path / "out.epub"
    before = src.read_bytes()
    report = repair_epub(src, dst)
    assert isinstance(report, EpubReport) and not report.changed and report.summary() == "nothing to repair"
    assert not dst.exists() and src.read_bytes() == before


def test_mimetype_not_first_is_repacked(tmp_path):
    src, dst = make_epub(tmp_path, mimetype_first=False), tmp_path / "out.epub"
    assert needs_repair(src)
    report = repair_epub(src, dst)
    assert report.repacked
    with zipfile.ZipFile(dst) as z:
        first = z.infolist()[0]
        assert first.filename == "mimetype" and first.compress_type == zipfile.ZIP_STORED
        assert z.read("mimetype") == b"application/epub+zip"
    assert needs_repair(dst) == []


def test_missing_container_is_rebuilt_from_the_opf(tmp_path):
    src = make_epub(tmp_path)
    broken = tmp_path / "nocontainer.epub"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(broken, "w") as zout:
        for i in zin.infolist():
            if i.filename != "META-INF/container.xml":
                zout.writestr(i, zin.read(i))
    dst = tmp_path / "out.epub"
    assert repair_epub(broken, dst).repacked
    assert b"OEBPS/content.opf" in read(dst, "META-INF/container.xml")


def test_malformed_xhtml_is_fixed(tmp_path):
    src, dst = make_epub(tmp_path, bad_xhtml=True), tmp_path / "out.epub"
    assert any("ch1.xhtml" in r for r in needs_repair(src))
    report = repair_epub(src, dst)
    assert report.xml_fixed == ["OEBPS/ch1.xhtml"]
    root = ET.fromstring(read(dst, "OEBPS/ch1.xhtml"))
    text = "".join(root.itertext())
    assert "Fish & chips" in text and "second line" in text
    assert needs_repair(dst) == []


def test_missing_manifest_target_removed(tmp_path):
    src, dst = make_epub(tmp_path, missing_ref=True), tmp_path / "out.epub"
    report = repair_epub(src, dst)
    assert report.refs_removed
    assert b"gone.xhtml" not in read(dst, "OEBPS/content.opf") and b'idref="c2"' not in read(dst, "OEBPS/content.opf")
    assert b"gone.xhtml" not in read(dst, "OEBPS/toc.ncx") and b"gone.xhtml" not in read(dst, "OEBPS/nav.xhtml")
    assert b"ch1.xhtml" in read(dst, "OEBPS/toc.ncx") and b"ch1.xhtml" in read(dst, "OEBPS/nav.xhtml")
    assert needs_repair(dst) == []


def test_mislabeled_image_is_renamed_losslessly(tmp_path):
    src, dst = make_epub(tmp_path, wrong_image=True), tmp_path / "out.epub"
    assert needs_repair(src)
    report = repair_epub(src, dst)
    assert report.images_fixed
    with zipfile.ZipFile(dst) as z:
        names = z.namelist()
        assert "OEBPS/cover.png" in names and "OEBPS/cover.jpg" not in names
        assert z.read("OEBPS/cover.png") == picture("PNG")                      # the bytes are untouched
        assert b'src="cover.png"' in z.read("OEBPS/ch1.xhtml") and b"cover.jpg" not in z.read("OEBPS/ch1.xhtml")
        opf = z.read("OEBPS/content.opf")
        assert b'href="cover.png"' in opf and b"cover.jpg" not in opf
        assert re.search(rb'href="cover.png"[^>]*media-type="image/png"|media-type="image/png"[^>]*href="cover.png"', opf)
    assert needs_repair(dst) == []


def test_rename_is_skipped_when_it_could_hit_another_file(tmp_path):
    src = make_epub(tmp_path, wrong_image=True)
    with zipfile.ZipFile(src) as z:
        files = {i.filename: z.read(i) for i in z.infolist()}
    files["OEBPS/other/cover.jpg"] = picture("JPEG")                              # same old basename in another folder
    clash = tmp_path / "clash.epub"
    with zipfile.ZipFile(clash, "w") as z:
        z.writestr("mimetype", b"application/epub+zip", zipfile.ZIP_STORED)
        for n, d in files.items():
            if n != "mimetype":
                z.writestr(n, d)
    assert needs_repair(clash) == []                                              # nothing is touched, nothing is flagged


def test_undecodable_image_is_removed_with_its_references(tmp_path):
    src, dst = make_epub(tmp_path, bad_image=True), tmp_path / "out.epub"
    report = repair_epub(src, dst)
    assert report.images_fixed
    with zipfile.ZipFile(dst) as z:
        assert "OEBPS/p1.png" not in z.namelist()
    assert b"p1.png" not in read(dst, "OEBPS/content.opf") and b"p1.png" not in read(dst, "OEBPS/ch1.xhtml")
    assert b"cover.jpg" in read(dst, "OEBPS/ch1.xhtml")
    assert needs_repair(dst) == []


def test_not_a_zip_raises_repair_error(tmp_path):
    bad, dst = tmp_path / "bad.epub", tmp_path / "out.epub"
    bad.write_bytes(b"this is not a zip")
    with pytest.raises(RepairError):
        repair_epub(bad, dst)
    with pytest.raises(RepairError):
        needs_repair(bad)
    assert not dst.exists() and bad.read_bytes() == b"this is not a zip"


def test_no_content_document_raises(tmp_path):
    path, dst = tmp_path / "empty.epub", tmp_path / "out.epub"
    opf = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata/>'
           '<manifest><item id="c1" href="gone.xhtml" media-type="application/xhtml+xml"/></manifest>'
           '<spine><itemref idref="c1"/></spine></package>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OEBPS/content.opf", opf)
    before = path.read_bytes()
    with pytest.raises(RepairError, match="content document"):
        repair_epub(path, dst)
    assert not dst.exists() and path.read_bytes() == before


def test_manifest_id_that_differs_from_the_cover_id_only_by_case_is_renamed(tmp_path):
    src, dst = make_epub(tmp_path, case_clash=True), tmp_path / "out.epub"
    assert any("differs from the cover id" in r for r in needs_repair(src))
    report = repair_epub(src, dst)
    assert report.ids_renamed == ["Cover -> Cover-page"]
    opf = read(dst, "OEBPS/content.opf")
    assert b'id="Cover-page"' in opf and b'idref="Cover-page"' in opf and b'id="cover"' in opf and b'idref="Cover"' not in opf
    assert needs_repair(dst) == []


def test_a_lone_cover_id_is_not_touched(tmp_path):
    assert needs_repair(make_epub(tmp_path)) == []
