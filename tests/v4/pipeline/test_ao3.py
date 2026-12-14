"""AO3 HTML -> EPUB conversion: metadata from the HTML, valid structure, safe handling."""
import io
import zipfile
import xml.etree.ElementTree as ET

import pytest

from manga_manager.app.pipeline import ao3
from .ao3_sample import ao3_html


def test_parse_reads_metadata_from_the_html():
    w = ao3.parse_ao3_html(ao3_html())
    assert w.title == "The Long Road" and w.authors == ["Some Author"] and w.work_id == 12345
    assert w.series == ("Saga of Roads", 2) and w.language == "English"
    assert w.published == "2020-01-02" and w.updated == "2021-03-04"
    assert ("Fandom", ["Some Fandom"]) in w.tags and ("Relationship", ["A/B", "C/D"]) in w.tags
    assert "A trip &amp; a half." in w.summary and "Work notes" in w.notes
    assert [c.title for c in w.chapters] == ["Chapter 1: Part 1", "Chapter 2: Part 2"]
    assert "Chapter note 1" in w.chapters[0].notes and "Thanks!" in w.chapters[1].end_notes
    assert "<script" not in w.chapters[0].body and "<br/>" in w.chapters[0].body and "&nbsp;" not in w.chapters[0].body


def test_single_chapter_work_and_no_series():
    w = ao3.parse_ao3_html(ao3_html(chapters=1, series=None))
    assert len(w.chapters) == 1 and w.series is None and "Only chapter" in w.chapters[0].body


def test_multi_paragraph_summary_keeps_a_space_between_paragraphs_in_the_epub_description():
    html = ao3_html(summary="First paragraph.</p><p>Second paragraph.")
    _, data = ao3.convert_html(html)
    opf = zipfile.ZipFile(io.BytesIO(data)).read("OEBPS/content.opf").decode()
    assert "First paragraph. Second paragraph." in opf


def test_not_ao3_is_rejected():
    with pytest.raises(ao3.Ao3Error):
        ao3.parse_ao3_html("<html><body><p>hello</p></body></html>")


def test_epub_is_valid_and_carries_metadata():
    work, data = ao3.convert_html(ao3_html(image=True))
    assert ao3.validate_epub(data) == []
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert zf.namelist()[0] == "mimetype" and zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
    opf = zf.read("OEBPS/content.opf").decode()
    assert "<dc:title>The Long Road</dc:title>" in opf and "<dc:creator" in opf and "Some Author" in opf
    assert 'calibre:series" content="Saga of Roads"' in opf and 'series_index" content="2"' in opf
    assert "https://archiveofourown.org/works/12345" in opf and "<dc:language>en</dc:language>" in opf
    assert "Slow Burn" in opf and "<dc:date>2021-03-04</dc:date>" in opf
    # data: image embedded, remote image dropped to its alt text (nothing is ever fetched)
    names = zf.namelist()
    assert any(n.startswith("OEBPS/images/") for n in names)
    ch1 = zf.read("OEBPS/chapter_001.xhtml").decode()
    assert "169.254" not in ch1 and "<span>remote</span>" in ch1 and "images/img0001.png" in ch1
    for n in names:
        if n.endswith(".xhtml"):
            ET.fromstring(zf.read(n))               # every document is well-formed XML


def test_uuid_is_stable_per_work():
    _, a = ao3.convert_html(ao3_html())
    _, b = ao3.convert_html(ao3_html(summary="changed"))
    uid = lambda d: ET.fromstring(zipfile.ZipFile(io.BytesIO(d)).read("OEBPS/content.opf")).find(
        ".//{http://purl.org/dc/elements/1.1/}identifier").text
    assert uid(a) == uid(b)


def test_book_path_naming(tmp_path):
    w = ao3.parse_ao3_html(ao3_html())
    assert ao3.book_path(tmp_path, w, "x") == tmp_path / "Saga of Roads" / "02 - The Long Road.epub"
    solo = ao3.parse_ao3_html(ao3_html(series=None, title='Why: "bad" / names?'))
    assert ao3.book_path(tmp_path, solo, "x").parent.name == "Why bad names"
    assert ao3.safe_name("///", "fallback") == "fallback" and len(ao3.safe_name("é" * 200, "f").encode()) <= 150


def test_validate_epub_catches_damage():
    _, data = ao3.convert_html(ao3_html())
    assert ao3.validate_epub(b"nope") == ["not a zip file"]
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            if info.filename != "OEBPS/chapter_002.xhtml":
                zout.writestr(info, zin.read(info.filename))
    assert any("chapter_002" in p for p in ao3.validate_epub(out.getvalue()))


def test_xhtml_work_page_with_two_authors_and_series_as_ao3_serves_it():
    """A work page as AO3's Download -> HTML button serves it (XHTML doctype, two pseuds, curly quotes); the epub made
    from it was accepted by a real Kavita (series, authors, genres, cover)."""
    from pathlib import Path
    work, data = ao3.convert_html((Path(__file__).parent / "ao3_work_xhtml.html").read_text(encoding="utf-8"))
    assert work.title == "The Lantern Keeper's Apprentice" and work.authors == ["mirrorwren", "skyward_ink"]
    assert work.series == ("The Harbour Lights", 1) and work.work_id == 48127733 and work.language == "English"
    assert [c.title for c in work.chapters] == ["Chapter 1: The Letter", "Chapter 2: The Stair", "Chapter 3: Lit"]
    assert ao3.validate_epub(data) == []
