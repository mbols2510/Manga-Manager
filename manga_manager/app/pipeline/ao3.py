"""AO3 "Download -> HTML" files (as saved by AO3-track-reader-V2) -> valid EPUB 3, with the metadata read from the
HTML: title, authors, summary, notes, tags, language, dates, series and part number.

Ported from the tracker's TypeScript converter (services/tracker/src/epub/build.ts) so books converted here and books
written by the tracker itself land in the same folders with the same names. Pure functions, blocking: call through
asyncio.to_thread. Images are only kept when embedded as data: URIs; remote images are never fetched (an HTML file
in an intake folder must not make this server call out), they are replaced by their alt text.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from base64 import b64decode
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote_to_bytes
from xml.sax.saxutils import escape as _xml_escape

from bs4 import BeautifulSoup, Tag
from PIL import Image, ImageDraw, ImageFont

LANG = {
    "english": "en", "deutsch": "de", "français": "fr", "francais": "fr", "español": "es", "espanol": "es",
    "italiano": "it", "português": "pt", "português brasileiro": "pt-BR", "русский": "ru", "中文": "zh",
    "中文-普通话 國語": "zh", "日本語": "ja", "한국어": "ko", "nederlands": "nl", "polski": "pl", "svenska": "sv",
    "suomi": "fi", "bahasa indonesia": "id", "türkçe": "tr",
}
MEDIA_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_STRIP_TAGS = ("script", "style", "iframe", "object", "embed", "audio", "video", "form", "link", "meta", "noscript")
_STRIP_ATTRS = re.compile(r"^(on.*|align|bgcolor|border|width|height|style|class|id)$", re.I)


class Ao3Error(ValueError):
    pass


def esc(text: str) -> str:
    return _xml_escape(_BAD_XML.sub("", text), {'"': "&quot;"})


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def safe_name(name: str, fallback: str, max_bytes: int = 150) -> str:
    """A file or folder name that is safe on Linux, Windows and SMB shares and fits ext4's 255 bytes."""
    import unicodedata
    n = unicodedata.normalize("NFC", name or "")
    n = re.sub(r"[\x00-\x1f\x7f\\/:*?\"<>|]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip(" .")
    while len(n.encode()) > max_bytes:
        n = n[:-1]
    return n.rstrip() or fallback


@dataclass
class Chapter:
    title: str
    notes: str = ""
    body: str = ""
    end_notes: str = ""


@dataclass
class Work:
    title: str
    authors: list[str]
    work_id: int | None = None
    summary: str = ""
    notes: str = ""
    tags: list[tuple[str, list[str]]] = field(default_factory=list)
    language: str = "English"
    published: str | None = None
    updated: str | None = None
    series: tuple[str, int | None] | None = None
    chapters: list[Chapter] = field(default_factory=list)
    afterword: str = ""
    rating: str | None = None


def _xhtml(tag: Tag) -> str:
    """Inner markup of `tag` as well-formed XHTML: scripts and event handlers removed, void tags self-closed."""
    copy_ = copy.copy(tag)
    for bad in copy_.find_all(_STRIP_TAGS):
        bad.decompose()
    for el in copy_.find_all(True):
        for attr in list(el.attrs):
            if _STRIP_ATTRS.match(attr) and not (el.name == "img" and attr.lower() in ("width", "height")):
                del el.attrs[attr]
    return _BAD_XML.sub("", "".join(str(c) for c in copy_.contents))


def parse_ao3_html(html: str | bytes) -> Work:
    soup = BeautifulSoup(html, "html.parser")
    preface = soup.select_one("#preface .meta")
    if preface is None and soup.select_one("#chapters") is None:
        raise Ao3Error("this is not an AO3 HTML download (no #preface or #chapters)")
    preface = preface or soup
    h1 = preface.find("h1")
    title = clean(h1.get_text()) if h1 else ""
    if not title and soup.title:
        title = clean(soup.title.get_text()).split(" - ")[0]
    title = title or "Untitled"
    authors = [clean(a.get_text()) for a in preface.select(".byline a[rel=author]")]
    authors = [a for a in authors if a]
    if not authors:
        byline = preface.select_one(".byline")
        authors = [re.sub(r"^by\s+", "", clean(byline.get_text()), flags=re.I) or "Anonymous"] if byline else ["Anonymous"]
    work_id = None
    for a in soup.select("#preface .message a"):
        m = re.search(r"/works/(\d+)", a.get("href", ""))
        if m:
            work_id = int(m[1])
            break

    work = Work(title=title, authors=authors, work_id=work_id)
    dl = preface.select_one("dl.tags")
    for dt in (dl.find_all("dt", recursive=False) if dl else []):
        label = clean(dt.get_text()).rstrip(":")
        dd = dt.find_next_sibling("dd")
        if dd is None:
            continue
        low = label.lower()
        if low == "stats":
            text = dd.get_text(" ")
            m = re.search(r"Published:\s*(\S+)", text)
            work.published = m[1] if m else None
            m = re.search(r"(?:Updated|Completed):\s*(\S+)", text)
            work.updated = m[1] if m else None
            continue
        if low == "series":
            a = dd.find("a")
            m = re.search(r"Part\s+(\d+)", clean(dd.get_text()), re.I)
            if a:
                work.series = (clean(a.get_text()), int(m[1]) if m else None)
            continue
        links = [clean(a.get_text()) for a in dd.find_all("a") if clean(a.get_text())]
        values = links or ([clean(dd.get_text())] if clean(dd.get_text()) else [])
        if low == "language" and values:
            work.language = values[0]
        if low == "rating" and values:
            work.rating = values[0]
        work.tags.append((label, values))

    for p in preface.find_all("p"):
        text = clean(p.get_text())
        q = p.find_next_sibling("blockquote", class_="userstuff")
        if q is not None and text == "Summary":
            work.summary = _xhtml(q)
        elif q is not None and text == "Notes":
            work.notes = _xhtml(q)

    chapters_root = soup.select_one("#chapters")
    cur: Chapter | None = None
    for el in (chapters_root.find_all(True, recursive=False) if chapters_root else []):
        classes = el.get("class") or []
        eid = el.get("id") or ""
        heading = el.select_one("h2.heading")
        if "meta" in classes and heading is not None and not eid.startswith("endnotes"):
            cur = Chapter(title=clean(heading.get_text()))
            work.chapters.append(cur)
            for q in el.select("blockquote.userstuff"):
                cur.notes += f"<blockquote>{_xhtml(q)}</blockquote>"
        elif "meta" in classes and eid.startswith("endnotes"):
            if cur is None:
                cur = Chapter(title=title)
                work.chapters.append(cur)
            for q in el.select("blockquote.userstuff"):
                cur.end_notes += f"<blockquote>{_xhtml(q)}</blockquote>"
        elif el.name == "div":
            if cur is None:
                cur = Chapter(title=title)
                work.chapters.append(cur)
            cur.body += _xhtml(el)
    if not work.chapters:
        work.chapters.append(Chapter(title=title, body=_xhtml(chapters_root) if chapters_root else ""))

    after = soup.select_one("#afterword")
    if after is not None:
        after = copy.copy(after)
        for junk in after.select("p.message, h2.toc-heading"):
            junk.decompose()
        if clean(after.get_text()):
            work.afterword = _xhtml(after)
    return work


# ------------------------------------------------------------------ cover
# The AO3 / Calibre look (ported from AO3-track-reader-V2 services/tracker/src/epub/cover.ts, which reproduced the 3.x
# covers): a dark-red header with the white AO3 logo, a white band with the centred title and author between thin dark-red
# rules, and a dark-red foot. 750 x 1100. Lato (bundled, OFL) for Latin text; Noto Sans CJK / DejaVu for other scripts.
ASSETS = Path(__file__).parent / "assets" / "cover"
COVER_W, COVER_H = 750, 1100
COVER_RED = (153, 1, 0)              # #990100
_FALLBACK_FONTS = ("NotoSansCJK-Regular.ttc", "NotoSansCJKjp-Regular.otf", "NotoSans-Regular.ttf", "NotoSansJP-Regular.ttf",
                   "DejaVuSans.ttf")


@functools.lru_cache(maxsize=1)
def _fallback_path() -> str | None:
    """First installed font of the fallback list (CJK, Cyrillic, Greek, ...), searched under the usual font folders."""
    roots = [Path(p) for p in (os.environ.get("COVER_FONT_DIR"), "/usr/share/fonts", "/usr/local/share/fonts",
                               "/Library/Fonts", "C:/Windows/Fonts") if p]
    for name in _FALLBACK_FONTS:
        for root in roots:
            if root.is_dir():
                hit = next(root.rglob(name), None)
                if hit:
                    return str(hit)
    return None


@functools.lru_cache(maxsize=64)
def _face(path: str | None, size: int):
    try:
        return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
    except OSError:
        return ImageFont.load_default(size)


def _runs(text: str, size: int) -> list[tuple[str, object]]:
    """Split into (text, font) runs: Latin and punctuation in Lato, everything else in the fallback font."""
    lato, other = str(ASSETS / "Lato-Regular.ttf"), _fallback_path()
    runs: list[tuple[str, object]] = []
    for ch in text:
        font = _face(lato, size) if (ord(ch) < 0x250 or ch.isspace() or other is None) else _face(other, size)
        if runs and runs[-1][1] is font:
            runs[-1] = (runs[-1][0] + ch, font)
        else:
            runs.append((ch, font))
    return runs


def _width(text: str, size: int) -> float:
    return sum(f.getlength(t) for t, f in _runs(text, size))


def _wrap(text: str, size: int, max_w: float) -> list[str]:
    """Wrap on spaces, or between any characters for a very long word or a CJK run without spaces."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        nxt = f"{line} {word}" if line else word
        if _width(nxt, size) <= max_w:
            line = nxt
            continue
        if line:
            lines.append(line)
            line = ""
        if _width(word, size) <= max_w:
            line = word
            continue
        for ch in word:
            if _width(line + ch, size) <= max_w:
                line += ch
            else:
                lines.append(line)
                line = ch
    if line:
        lines.append(line)
    return lines


def _ellipsize(text: str, size: int, max_w: float) -> str:
    if _width(text, size) <= max_w:
        return text
    out = ""
    for ch in text:
        if _width(out + ch + "\u2026", size) > max_w:
            break
        out += ch
    return out + "\u2026"


def _draw_centered(draw: ImageDraw.ImageDraw, cx: float, baseline: float, text: str, size: int) -> None:
    runs = _runs(text, size)
    x = cx - sum(f.getlength(t) for t, f in runs) / 2
    for t, f in runs:
        draw.text((x, baseline), t, font=f, fill=(0, 0, 0), anchor="ls")
        x += f.getlength(t)


def render_cover(title: str, author: str, size: tuple[int, int] | None = None) -> bytes:
    """The generated cover for a work that has none of its own (the AO3 / Calibre card), as PNG bytes."""
    title = " ".join((title or "Untitled").split()) or "Untitled"
    author = " ".join((author or "Anonymous").split()) or "Anonymous"
    max_w = 630
    # biggest title size (up to 76 px) that fits in a few lines, and together with the author between header and foot
    px, lines = 76, _wrap(title, 76, max_w)

    def too_tall() -> bool:
        return px * 0.75 + (len(lines) - 1) * round(px * 1.18) + round(100 + px * 0.64) > 340
    while (len(lines) > (4 if px > 52 else 6) or any(_width(l, px) > max_w for l in lines) or too_tall()) and px > 30:
        px -= 4
        lines = _wrap(title, px, max_w)
    if len(lines) > 6:
        lines = [*lines[:5], _ellipsize(" ".join(lines[5:]), px, max_w)]
    lead = round(px * 1.18)
    a_px = 52
    while _width(author, a_px) > max_w and a_px > 28:
        a_px -= 2
    author_text = _ellipsize(author, a_px, max_w)
    gap = round(100 + px * 0.64)
    block = (len(lines) - 1) * lead + gap
    first = 455 - block / 2 + px * 0.35
    first = max(first, 336 + px * 0.75)          # clear of the header band
    first = min(first, 700 - block)              # and of the foot

    img = Image.new("RGB", (COVER_W, COVER_H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, COVER_W - 1, 287], fill=COVER_RED)
    d.rectangle([0, 292, COVER_W - 1, 295], fill=COVER_RED)
    d.rectangle([0, 726, COVER_W - 1, 729], fill=COVER_RED)
    d.rectangle([0, 734, COVER_W - 1, COVER_H - 1], fill=COVER_RED)
    logo = Image.open(ASSETS / "ao3-logo.png").convert("RGBA")
    logo.thumbnail((180, 160), Image.LANCZOS)         # fitted into the 180 x 160 box at (285, 65), centred
    img.paste(logo, (285 + (180 - logo.width) // 2, 65 + (160 - logo.height) // 2), logo)
    for i, line in enumerate(lines):
        _draw_centered(d, 375, first + i * lead, line, px)
    _draw_centered(d, 375, first + (len(lines) - 1) * lead + gap, author_text, a_px)
    if size and tuple(size) != (COVER_W, COVER_H):
        img = img.resize(size, Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


CSS = """body { margin: 0 5%; font-family: serif; line-height: 1.4; }
h1, h2, h3 { text-align: center; }
h2 { margin: 1.2em 0 .8em; }
p { margin: 0 0 .8em; }
img { max-width: 100%; height: auto; }
blockquote { margin: 1em 1.5em; }
.byline { text-align: center; }
.summary, .notes { margin: 1.2em 0; }
.tags { margin: 1.5em 0; padding: .8em 1em; border: 1px solid #888; }
.tags dt { font-weight: bold; margin-top: .5em; }
.tags dd { margin: 0 0 0 1em; }
.endnotes { margin-top: 2em; border-top: 1px solid #888; padding-top: .5em; }
.cover { text-align: center; margin: 0; padding: 0; }
.cover img { max-width: 100%; max-height: 100%; }
"""


def _doc(title: str, body: str, lang: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" '
            f'xml:lang="{lang}">\n<head>\n<meta charset="utf-8"/>\n<title>{esc(title)}</title>\n'
            '<link rel="stylesheet" type="text/css" href="stylesheet.css"/>\n</head>\n'
            f"<body>\n{body}\n</body>\n</html>\n")


def book_uuid(work_id: int | None, title: str) -> str:
    """Stable per work, so a re-download replaces the book in Kavita instead of adding a second one."""
    h = hashlib.sha1(f"ao3:{work_id or title}".encode()).hexdigest()
    return f"{h[:8]}-{h[8:12]}-5{h[13:16]}-a{h[17:20]}-{h[20:32]}"


def _embed_images(chapters: list[Chapter], files: dict[str, bytes], manifest: list[dict]) -> None:
    n = 0
    cache: dict[str, str | None] = {}

    def local(src: str) -> str | None:
        nonlocal n
        if src in cache:
            return cache[src]
        m = re.match(r"^data:([^;,]+)(;base64)?,(.*)$", src.replace("&amp;", "&"), re.S)
        ext = MEDIA_EXT.get(m[1].lower()) if m else None
        result = None
        if m and ext:
            try:
                data = b64decode(m[3]) if m[2] else unquote_to_bytes(m[3])
            except Exception:  # noqa: BLE001 - a damaged image is simply left out
                data = b""
            if data:
                n += 1
                name = f"img{n:04}.{ext}"
                files[f"OEBPS/images/{name}"] = data
                manifest.append({"id": f"img{n}", "href": f"images/{name}", "type": m[1].lower()})
                result = f"images/{name}"
        cache[src] = result
        return result

    def rewrite(html: str) -> str:
        def sub(m: re.Match) -> str:
            tag = m[0]
            src = re.search(r'\ssrc="([^"]*)"', tag)
            alt = re.search(r'\salt="([^"]*)"', tag)
            got = local(src[1]) if src else None
            if got:
                return f'<img src="{got}" alt="{alt[1] if alt else ""}"/>'
            return f"<span>{alt[1]}</span>" if alt and alt[1] else ""
        return re.sub(r"<img\b[^>]*>", sub, html)

    for c in chapters:
        c.notes, c.body, c.end_notes = rewrite(c.notes), rewrite(c.body), rewrite(c.end_notes)


def build_epub(work: Work, *, series: tuple[str, int | None] | None = None, work_id: int | None = None) -> bytes:
    series = series or work.series
    work_id = work_id or work.work_id
    lang = LANG.get(work.language.lower(), "en")
    author = ", ".join(work.authors)
    files: dict[str, bytes] = {}
    manifest: list[dict] = []
    spine: list[str] = []
    toc: list[tuple[str, str]] = []
    _embed_images(work.chapters, files, manifest)

    def add(id_: str, href: str, title: str, body: str, in_toc: bool = True) -> None:
        files[f"OEBPS/{href}"] = _doc(title, body, lang).encode()
        manifest.append({"id": id_, "href": href, "type": "application/xhtml+xml"})
        spine.append(id_)
        if in_toc:
            toc.append((title, href))

    files["OEBPS/cover.png"] = render_cover(work.title, author)
    manifest.append({"id": "cover-image", "href": "cover.png", "type": "image/png", "props": "cover-image"})
    add("cover", "cover.xhtml", "Cover", '<div class="cover"><img src="cover.png" alt="Cover"/></div>', False)

    rows = "".join(f"<dt>{esc(label)}:</dt><dd>{esc(', '.join(vals))}</dd>" for label, vals in work.tags)
    rows += (f"<dt>Published:</dt><dd>{esc(work.published)}</dd>" if work.published else "")
    rows += (f"<dt>Updated:</dt><dd>{esc(work.updated)}</dd>" if work.updated else "")
    add("info", "info.xhtml", work.title,
        f"<h1>{esc(work.title)}</h1><p class=\"byline\">by {esc(author)}</p>"
        + (f"<p class=\"byline\">Part {series[1] if series[1] is not None else '?'} of {esc(series[0])}</p>"
           if series else "")
        + f'<dl class="tags">{rows}</dl>'
        + (f'<div class="summary"><h3>Summary</h3>{work.summary}</div>' if work.summary else "")
        + (f'<div class="notes"><h3>Notes</h3>{work.notes}</div>' if work.notes else "")
        + (f'<p class="byline">Posted originally on the Archive of Our Own at '
           f'<a href="https://archiveofourown.org/works/{work_id}">https://archiveofourown.org/works/{work_id}</a>.</p>'
           if work_id else ""))
    toc[0] = ("Title page", toc[0][1])

    multi = len(work.chapters) > 1
    for i, c in enumerate(work.chapters, 1):
        name = c.title or f"Chapter {i}"
        add(f"ch{i}", f"chapter_{i:03}.xhtml", name,
            (f"<h2>{esc(name)}</h2>" if multi else "")
            + (f'<div class="notes"><h3>Chapter Notes</h3>{c.notes}</div>' if c.notes else "")
            + f'<div class="userstuff">{c.body}</div>'
            + (f'<div class="endnotes"><h3>Chapter End Notes</h3>{c.end_notes}</div>' if c.end_notes else ""))
    if work.afterword:
        add("afterword", "afterword.xhtml", "Afterword", f"<h2>Afterword</h2>{work.afterword}")

    uid = book_uuid(work_id, work.title)
    files["OEBPS/nav.xhtml"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" '
        f'xml:lang="{lang}"><head><meta charset="utf-8"/><title>Contents</title></head><body>'
        '<nav epub:type="toc" id="toc"><h1>Contents</h1><ol>'
        + "".join(f'<li><a href="{h}">{esc(t)}</a></li>' for t, h in toc) + "</ol></nav>"
        '<nav epub:type="landmarks" hidden="hidden"><ol><li><a epub:type="cover" href="cover.xhtml">Cover</a></li>'
        f'<li><a epub:type="bodymatter" href="{toc[0][1]}">Start</a></li></ol></nav></body></html>\n').encode()
    manifest.append({"id": "nav", "href": "nav.xhtml", "type": "application/xhtml+xml", "props": "nav"})
    files["OEBPS/toc.ncx"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f'<head><meta name="dtb:uid" content="urn:uuid:{uid}"/><meta name="dtb:depth" content="1"/>'
        '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>'
        f"<docTitle><text>{esc(work.title)}</text></docTitle><navMap>"
        + "".join(f'<navPoint id="np{i}" playOrder="{i}"><navLabel><text>{esc(t)}</text></navLabel>'
                  f'<content src="{h}"/></navPoint>' for i, (t, h) in enumerate(toc, 1))
        + "</navMap></ncx>\n").encode()
    manifest.append({"id": "ncx", "href": "toc.ncx", "type": "application/x-dtbncx+xml"})
    files["OEBPS/stylesheet.css"] = CSS.encode()
    manifest.append({"id": "css", "href": "stylesheet.css", "type": "text/css"})

    plain = clean(BeautifulSoup(f"<div>{work.summary}</div>", "html.parser").get_text(" "))
    date = (work.updated or work.published or "")[:10]
    subjects = ["Fanworks", *(v for label, vals in work.tags
                              if not re.match(r"^(language|collections?)$", label, re.I) for v in vals)]
    meta = [f"<dc:title>{esc(work.title)}</dc:title>"]
    meta += [f'<dc:creator opf:role="aut">{esc(a)}</dc:creator>' for a in work.authors]
    meta.append("<dc:publisher>Archive of Our Own</dc:publisher>")
    if plain:
        meta.append(f"<dc:description>{esc(plain)}</dc:description>")
    if date:
        meta.append(f"<dc:date>{esc(date)}</dc:date>")
    meta.append(f"<dc:language>{lang}</dc:language>")
    meta.append(f'<dc:identifier id="uid">urn:uuid:{uid}</dc:identifier>')
    if work_id:
        meta.append(f"<dc:source>https://archiveofourown.org/works/{work_id}</dc:source>")
    meta += [f"<dc:subject>{esc(s)}</dc:subject>" for s in dict.fromkeys(subjects)]
    if series:
        meta.append(f'<meta name="calibre:series" content="{esc(series[0])}"/>')
        if series[1] is not None:
            meta.append(f'<meta name="calibre:series_index" content="{series[1]}"/>')
        meta.append(f'<meta property="belongs-to-collection" id="series1">{esc(series[0])}</meta>')
        meta.append('<meta refines="#series1" property="collection-type">series</meta>')
        if series[1] is not None:
            meta.append(f'<meta refines="#series1" property="group-position">{series[1]}</meta>')
    meta.append('<meta name="cover" content="cover-image"/>')
    meta.append('<meta property="dcterms:modified">'
                + datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "</meta>")
    items = "".join(f'<item id="{m["id"]}" href="{m["href"]}" media-type="{m["type"]}"'
                    + (f' properties="{m["props"]}"' if m.get("props") else "") + "/>" for m in manifest)
    spine_xml = "".join(f'<itemref idref="{i}"/>' for i in spine)
    files["OEBPS/content.opf"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        f'unique-identifier="uid" xml:lang="{lang}"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
        f'xmlns:opf="http://www.idpf.org/2007/opf">{"".join(meta)}</metadata><manifest>{items}</manifest>'
        f'<spine toc="ncx">{spine_xml}</spine>'
        '<guide><reference type="cover" title="Cover" href="cover.xhtml"/></guide></package>\n').encode()
    files["META-INF/container.xml"] = (
        '<?xml version="1.0"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>\n").encode()

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            zf.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


def book_path(root, work: Work, fallback: str):
    """root/<series, or the work's title>/<NN - >title.epub, like the tracker names its books."""
    from pathlib import Path
    title = safe_name(work.title, fallback)
    folder = safe_name(work.series[0], f"series-{fallback}") if work.series else title
    prefix = f"{work.series[1]:02d} - " if work.series and work.series[1] is not None else ""
    return Path(root) / folder / f"{prefix}{title}.epub"


def convert_html(html: str | bytes) -> tuple[Work, bytes]:
    work = parse_ao3_html(html)
    return work, build_epub(work)


# ------------------------------------------------------------------ validation
def validate_epub(data: bytes) -> list[str]:
    """Structural problems of an EPUB (empty list = valid): zip, mimetype first and stored, container.xml, OPF with
    well-formed XML, every manifest item present, spine and cover references resolvable, XHTML parses."""
    problems: list[str] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ["not a zip file"]
    names = zf.namelist()
    if not names or names[0] != "mimetype":
        problems.append("mimetype is not the first entry")
    else:
        info = zf.getinfo("mimetype")
        if info.compress_type != zipfile.ZIP_STORED or zf.read("mimetype") != b"application/epub+zip":
            problems.append("mimetype is wrong or compressed")
    try:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        root = container.find(".//c:rootfile", ns)
        opf_path = root.get("full-path")
        opf = ET.fromstring(zf.read(opf_path))
    except (KeyError, ET.ParseError, AttributeError) as exc:
        return [*problems, f"container or package document unreadable: {exc}"]
    base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
    o = {"o": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
    ids = {}
    for item in opf.findall(".//o:manifest/o:item", o):
        ids[item.get("id")] = item
        href = item.get("href")
        if base + href not in names:
            problems.append(f"manifest item {href} is missing from the archive")
        elif item.get("media-type") == "application/xhtml+xml":
            try:
                ET.fromstring(zf.read(base + href))
            except ET.ParseError as exc:
                problems.append(f"{href} is not well-formed XML: {exc}")
    for ref in opf.findall(".//o:spine/o:itemref", o):
        if ref.get("idref") not in ids:
            problems.append(f"spine refers to unknown item {ref.get('idref')}")
    if opf.find(".//dc:title", o) is None or not (opf.findtext(".//dc:title", namespaces=o) or "").strip():
        problems.append("no title in the package metadata")
    if opf.find(".//dc:identifier", o) is None:
        problems.append("no identifier in the package metadata")
    return problems
