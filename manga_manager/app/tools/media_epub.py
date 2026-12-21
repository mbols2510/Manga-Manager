"""Repair an EPUB that Kavita lists under "Media Issues".

Only the fixes a file needs are applied (the Kavita wiki lists the same classes of problem as media errors):

* repack: `mimetype` must be the first entry, stored, and `META-INF/container.xml` must point at a package document;
* XML: XHTML, NCX, nav and the package document must be well-formed (bare `&`, HTML entities, unclosed tags, ...);
* references: manifest items, spine entries, the cover, guide entries and TOC entries that point at files that are not in
  the archive are dropped;
* images: pages that cannot be decoded are removed (with the `<img>` that shows them); an image whose bytes do not match
  its extension is renamed to the extension of its real format (the bytes stay, references are updated).

`needs_repair` lists what is wrong (empty = fine). `repair_epub` writes the repaired copy to `dst` and does not touch
`src`; a file that needs nothing is reported (empty report) and `dst` is not written. The result is re-opened and must pass
`needs_repair` before the call returns. Blocking code: call it through asyncio.to_thread.
"""
from __future__ import annotations

import html.entities
import io
import posixpath
import re
import threading
import warnings
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup
from PIL import Image

from .media_fix import RepairError

EPUB_MIME = b"application/epub+zip"
CONTAINER = "META-INF/container.xml"
XHTML_TYPES = {"application/xhtml+xml", "text/html"}
NCX_TYPE = "application/x-dtbncx+xml"
IMAGE_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".gif": "GIF", ".webp": "WEBP", ".bmp": "BMP",
                 ".tif": "TIFF", ".tiff": "TIFF"}
REAL_EXTENSION = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp", "BMP": ".bmp", "TIFF": ".tif"}
REAL_MIME = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
             ".tif": "image/tiff"}
TEXT_EXTENSIONS = {".opf", ".xhtml", ".html", ".htm", ".xml", ".ncx", ".css", ".svg", ".smil"}
KNOWN_PREFIXES = {"epub": "http://www.idpf.org/2007/ops", "xlink": "http://www.w3.org/1999/xlink",
                  "svg": "http://www.w3.org/2000/svg", "m": "http://www.w3.org/1998/Math/MathML"}
XHTML_NS = "http://www.w3.org/1999/xhtml"
SVG_CASE = {"viewbox": "viewBox", "preserveaspectratio": "preserveAspectRatio"}
XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}

_NS_LOCK = threading.Lock()          # ElementTree's namespace registry is global
_BARE_AMP = re.compile(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z_][\w.-]*);)")
_ENTITY = re.compile(r"&([A-Za-z][\w.-]*);")
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.I)


@dataclass
class EpubReport:
    repacked: bool = False
    xml_fixed: list[str] = field(default_factory=list)
    refs_removed: list[str] = field(default_factory=list)
    images_fixed: list[str] = field(default_factory=list)
    ids_renamed: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.repacked or self.xml_fixed or self.refs_removed or self.images_fixed or self.ids_renamed)

    def summary(self) -> str:
        bits = []
        if self.repacked:
            bits.append("repacked (mimetype/container)")
        if self.xml_fixed:
            bits.append(f"{len(self.xml_fixed)} XML file(s) fixed")
        if self.refs_removed:
            bits.append(f"{len(self.refs_removed)} broken reference(s) removed")
        if self.images_fixed:
            bits.append(f"{len(self.images_fixed)} image(s) fixed")
        if self.ids_renamed:
            bits.append(f"{len(self.ids_renamed)} manifest id(s) renamed")
        return ", ".join(bits) or "nothing to repair"


@dataclass
class _Result:
    reasons: list[str]
    report: EpubReport
    entries: list[tuple[str, bytes, bool]]      # (name, data, stored)


# ---------------------------------------------------------------------------- small helpers
def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _parse_ns(data: bytes) -> tuple[ET.Element, list[tuple[str, str]]]:
    """Strict parse; the namespace declarations are kept so the tree can be written back with its own prefixes."""
    prefixes: list[tuple[str, str]] = []
    root = None
    for event, value in ET.iterparse(io.BytesIO(data), events=("start-ns", "start")):
        if event == "start-ns":
            prefixes.append(value)
        elif root is None:
            root = value
    return root, prefixes


def _dump(root: ET.Element, prefixes: list[tuple[str, str]]) -> bytes:
    with _NS_LOCK:
        for prefix, uri in prefixes:
            if not re.fullmatch(r"ns\d+", prefix):
                ET.register_namespace(prefix, uri)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True, short_empty_elements=False)


def _parses(data: bytes) -> bool:
    try:
        ET.fromstring(data)
        return True
    except ET.ParseError:
        return False


def _light_fix(data: bytes) -> bytes:
    """Fixes that keep the document as it is: byte order mark, control characters, bare `&`, HTML entities."""
    text = _CTRL.sub("", _decode(data))
    text = _XML_DECL.sub("", text.lstrip("\ufeff \t\r\n"))

    def entity(m: re.Match) -> str:
        name = m.group(1)
        if name in XML_ENTITIES:
            return m.group(0)
        cp = html.entities.name2codepoint.get(name)
        return f"&#{cp};" if cp else f"&amp;{name};"
    text = _BARE_AMP.sub("&amp;", _ENTITY.sub(entity, text))
    return ('<?xml version="1.0" encoding="utf-8"?>\n' + text).encode("utf-8")


def _soup_fix(data: bytes) -> bytes:
    """Re-serialise a broken XHTML page through an HTML parser: unclosed tags, void elements, stray markup."""
    soup = BeautifulSoup(_XML_DECL.sub("", _decode(data).lstrip("\ufeff \t\r\n")), "html.parser")
    used: set[str] = set()
    for tag in soup.find_all(True):
        for key in list(tag.attrs):
            if key in SVG_CASE:
                tag.attrs[SVG_CASE[key]] = tag.attrs.pop(key)
            if ":" in key:
                used.add(key.split(":", 1)[0])
        if ":" in tag.name:
            used.add(tag.name.split(":", 1)[0])
    root = soup.find("html")
    if root is not None:
        root.attrs.setdefault("xmlns", XHTML_NS)
        for prefix in used:
            if prefix in KNOWN_PREFIXES:
                root.attrs.setdefault(f"xmlns:{prefix}", KNOWN_PREFIXES[prefix])
    return ('<?xml version="1.0" encoding="utf-8"?>\n' + soup.decode(formatter="minimal")).encode("utf-8")


def _fix_xml(name: str, data: bytes, xhtml: bool) -> bytes | None:
    """None when `data` already parses, the fixed bytes otherwise; RepairError when nothing helps."""
    if _parses(data):
        return None
    light = _light_fix(data)
    if _parses(light):
        return light
    if xhtml:
        soup = _soup_fix(data)
        if _parses(soup):
            return soup
    raise RepairError(f"{name} is not well-formed and cannot be repaired")


def _resolve(base_dir: str, href: str) -> str | None:
    """Archive path of a relative reference; None for remote or empty references."""
    if not href or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", href):
        return None
    href = unquote(href.split("#", 1)[0].split("?", 1)[0])
    return posixpath.normpath(posixpath.join(base_dir, href)) if href else None


def _remove(root: ET.Element, element: ET.Element) -> None:
    for parent in root.iter():
        if element in list(parent):
            parent.remove(element)
            return


def _decode_image(data: bytes):
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        img = Image.open(io.BytesIO(data))
        fmt = img.format
        if getattr(img, "n_frames", 1) > 1:
            img.seek(0)
        img.load()
    return img, fmt


# ---------------------------------------------------------------------------- analysis
def _read(src: Path):
    try:
        with zipfile.ZipFile(src) as z:
            infos = z.infolist()
            files: dict[str, bytes] = {}
            for i in infos:
                if not i.is_dir():
                    files[i.filename] = z.read(i)
    except (zipfile.BadZipFile, zlib.error, OSError, RuntimeError, NotImplementedError) as exc:
        raise RepairError(f"cannot read the archive: {exc}") from exc
    return infos, files


def _rootfiles(data: bytes) -> list[str]:
    root = ET.fromstring(data)
    return [e.get("full-path", "") for e in root.iter() if _local(e.tag) == "rootfile"]


def _container_xml(opf: str) -> bytes:
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            f'  <rootfiles><rootfile full-path="{opf}" media-type="application/oebps-package+xml"/></rootfiles>\n'
            '</container>\n').encode("utf-8")


def _analyse(src: Path) -> _Result:
    infos, files = _read(src)
    report = EpubReport()
    reasons: list[str] = []
    order = [n for n in files]

    # -- mimetype
    first = infos[0] if infos else None
    if not (first and first.filename == "mimetype" and first.compress_type == zipfile.ZIP_STORED
            and files.get("mimetype") == EPUB_MIME):
        reasons.append("mimetype is not the first, stored entry with the EPUB media type")
        report.repacked = True
    files["mimetype"] = EPUB_MIME

    # -- container.xml -> package document
    opf_path = None
    cont = files.get(CONTAINER)
    if cont is not None:
        fixed = None
        try:
            roots = _rootfiles(cont)
        except ET.ParseError:
            light = _light_fix(cont)
            try:
                roots, fixed = _rootfiles(light), light
            except ET.ParseError:
                roots = []
        valid = [r for r in roots if r in files]
        if valid:
            opf_path = valid[0]
            if fixed is not None:
                files[CONTAINER] = fixed
                report.xml_fixed.append(CONTAINER)
                reasons.append(f"{CONTAINER} is not well-formed")
    if opf_path is None:
        opfs = [n for n in order if n.lower().endswith(".opf")]
        if not opfs:
            raise RepairError("no package document (.opf) found")
        opf_path = opfs[0]
        files[CONTAINER] = _container_xml(opf_path)
        reasons.append(f"{CONTAINER} is missing or does not point at an existing package document")
        report.repacked = True

    # -- images: undecodable ones go, mismatching ones are renamed to match their real format
    removed_images: set[str] = set()
    renames: dict[str, str] = {}
    for name in list(files):
        want = IMAGE_FORMATS.get(posixpath.splitext(name)[1].lower())
        if not want:
            continue
        try:
            img, fmt = _decode_image(files[name])
        except Exception as exc:  # noqa: BLE001 - Pillow raises many different errors for bad data
            del files[name]
            removed_images.add(name)
            report.images_fixed.append(f"{name} removed (cannot be decoded)")
            reasons.append(f"image {name} cannot be decoded: {type(exc).__name__}")
            continue
        if fmt != want and not (fmt == "MPO" and want == "JPEG"):
            ext = REAL_EXTENSION.get(fmt)
            new = posixpath.splitext(name)[0] + ext if ext else None
            others = [n for n in files if n != name and posixpath.basename(n) == posixpath.basename(name)]
            if new is None or new in files or others:
                continue                      # unknown format, or a rename could hit another file: leave it alone
            renames[name] = new
            report.images_fixed.append(f"{name} renamed to {posixpath.basename(new)} (holds {fmt} data)")
            reasons.append(f"image {name} holds {fmt} data but is named like {want}")
    for old, new in renames.items():          # lossless: the bytes stay, the name and every reference change
        files[new] = files.pop(old)
        order[order.index(old)] = new
    if renames:
        for path in [n for n in files if posixpath.splitext(n)[1].lower() in TEXT_EXTENSIONS]:
            data = files[path]
            for old, new in renames.items():
                data = re.sub(rb"(?<![\w.%-])" + re.escape(posixpath.basename(old).encode()) + rb"(?!\w)",
                              posixpath.basename(new).encode(), data)
            files[path] = data
    renamed_to = {new: REAL_MIME[posixpath.splitext(new)[1]] for new in renames.values()}

    # -- package document
    opf_dir = posixpath.dirname(opf_path)
    data = files[opf_path]
    opf_changed = False
    try:
        opf, prefixes = _parse_ns(data)
    except ET.ParseError:
        light = _light_fix(data)
        try:
            opf, prefixes = _parse_ns(light)
        except ET.ParseError as exc:
            raise RepairError(f"package document {opf_path} cannot be repaired: {exc}") from exc
        opf_changed = True
        report.xml_fixed.append(opf_path)
        reasons.append(f"{opf_path} is not well-formed")
    manifest = next((e for e in opf if _local(e.tag) == "manifest"), None)
    spine = next((e for e in opf if _local(e.tag) == "spine"), None)
    if manifest is None or spine is None:
        raise RepairError("package document has no manifest or spine")

    dead: set[str] = set()                        # archive paths the package pointed at that are gone
    items: list[tuple[ET.Element, str | None]] = []
    for item in list(manifest):
        if _local(item.tag) != "item":
            continue
        target = _resolve(opf_dir, item.get("href", ""))
        if target is not None and target not in files:
            manifest.remove(item)
            dead.add(target)
            opf_changed = True
            report.refs_removed.append(f"manifest item {item.get('href')}")
            reasons.append(f"manifest item {item.get('href')} points at a missing file")
        else:
            if target in renamed_to and item.get("media-type") != renamed_to[target]:
                item.set("media-type", renamed_to[target])
                opf_changed = True
            items.append((item, target))
    # Kavita's EPUB reader matches <meta name="cover" content="x"> to a manifest id ignoring case: with both id="Cover" (a
    # page) and id="cover" (the image) it can pick the page and refuses the book ("manifest item ... is missing").
    cover_ids = {m.get("content") for m in opf.iter() if _local(m.tag) == "meta" and m.get("name") == "cover"}
    taken = {i.get("id") for i, _ in items if i.get("id")}
    for item, _target in items:
        old = item.get("id") or ""
        if old and old not in cover_ids and any(old.casefold() == c.casefold() for c in cover_ids if c and c in taken):
            new, n = f"{old}-page", 1
            while new in taken:
                n += 1
                new = f"{old}-page{n}"
            item.set("id", new)
            taken.add(new)
            for ref in [e for e in spine if _local(e.tag) == "itemref" and e.get("idref") == old]:
                ref.set("idref", new)
            opf_changed = True
            report.ids_renamed.append(f"{old} -> {new}")
            reasons.append(f"manifest id {old!r} differs from the cover id only by case")
    ids = {i.get("id") for i, _ in items if i.get("id")}
    for ref in [e for e in spine if _local(e.tag) == "itemref" and e.get("idref") not in ids]:
        spine.remove(ref)
        opf_changed = True
        report.refs_removed.append(f"spine entry {ref.get('idref')}")
        reasons.append(f"spine entry {ref.get('idref')} has no manifest item")
    if spine.get("toc") is not None and spine.get("toc") not in ids:
        del spine.attrib["toc"]
        opf_changed = True
        report.refs_removed.append("spine toc attribute")
        reasons.append("spine toc points at a missing manifest item")
    for meta in list(opf.iter()):
        if _local(meta.tag) == "meta" and meta.get("name") == "cover" and meta.get("content") not in ids:
            _remove(opf, meta)
            opf_changed = True
            report.refs_removed.append("cover meta")
            reasons.append("cover meta points at a missing manifest item")
        elif _local(meta.tag) == "reference":
            target = _resolve(opf_dir, meta.get("href", ""))
            if target is not None and target not in files:
                _remove(opf, meta)
                opf_changed = True
                report.refs_removed.append(f"guide entry {meta.get('href')}")
                reasons.append(f"guide entry {meta.get('href')} points at a missing file")

    by_id = {i.get("id"): (i, t) for i, t in items}
    readable = [t for r in spine if _local(r.tag) == "itemref" for i, t in [by_id.get(r.get("idref"), (None, None))]
                if i is not None and (i.get("media-type") in XHTML_TYPES or (t or "").lower().endswith((".xhtml", ".html", ".htm")))]
    if not readable:
        raise RepairError("no readable content document in the spine")

    # -- every XHTML / NCX / nav document must be well-formed; entries that point at removed files are dropped
    docs: dict[str, tuple[str, bool]] = {}        # path -> (kind, is_nav)
    for item, target in items:
        mt, props = item.get("media-type", ""), (item.get("properties") or "").split()
        if target is None:
            continue
        if mt in XHTML_TYPES or target.lower().endswith((".xhtml", ".html", ".htm")):
            docs[target] = ("xhtml", "nav" in props)
        elif mt == NCX_TYPE or target.lower().endswith(".ncx"):
            docs[target] = ("ncx", False)
    for path, (kind, is_nav) in docs.items():
        data = files[path]
        fixed = _fix_xml(path, data, kind == "xhtml")
        if fixed is not None:
            files[path] = fixed
            report.xml_fixed.append(path)
            reasons.append(f"{path} is not well-formed")
        mentions = [n for n in removed_images if posixpath.basename(n).encode() in files[path]]
        if not (dead or mentions):
            continue
        root, pfx = _parse_ns(files[path])
        base = posixpath.dirname(path)
        changed = 0
        if kind == "ncx" or is_nav:
            entry_tag, link_tag, attr = ("navPoint", "content", "src") if kind == "ncx" else ("li", "a", "href")
            for entry in [e for e in root.iter() if _local(e.tag) == entry_tag]:
                link = next((c for c in entry if _local(c.tag) == link_tag), None)
                href = link.get(attr, "") if link is not None else ""
                if _resolve(base, href) in dead:
                    _remove(root, entry)
                    changed += 1
                    report.refs_removed.append(f"TOC entry {href}")
                    reasons.append(f"TOC entry {href} points at a missing file")
        if kind == "xhtml" and removed_images:
            for el in [e for e in root.iter() if _local(e.tag) in ("img", "image")]:
                href = el.get("src") or el.get("{http://www.w3.org/1999/xlink}href") or el.get("href") or ""
                if _resolve(base, href) in removed_images:
                    _remove(root, el)
                    changed += 1
                    report.refs_removed.append(f"image reference {href} in {path}")
        if changed:
            files[path] = _dump(root, pfx)

    if opf_changed:
        files[opf_path] = _dump(opf, prefixes)

    # -- assemble: mimetype first and stored, the rest deflated
    entries = [("mimetype", EPUB_MIME, True)]
    for name in [CONTAINER] + [n for n in order if n not in ("mimetype", CONTAINER)]:
        if name in files and name != "mimetype":
            entries.append((name, files[name], False))
    return _Result(reasons, report, entries)


# ---------------------------------------------------------------------------- public API
def needs_repair(src: Path) -> list[str]:
    """What is wrong with the EPUB (empty list: nothing). Raises RepairError for a file that cannot be read at all."""
    return _analyse(Path(src)).reasons


def repair_epub(src: Path, dst: Path) -> EpubReport:
    """Write the repaired copy of `src` to `dst`. A file that needs nothing is reported with an empty report and `dst` is
    not written. Raises RepairError (and leaves no `dst`) when the file cannot be repaired."""
    src, dst = Path(src), Path(dst)
    result = _analyse(src)
    if not result.reasons:
        return result.report
    try:
        with zipfile.ZipFile(dst, "w") as out:
            for name, data, stored in result.entries:
                out.writestr(zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0)), data,
                             zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
        left = needs_repair(dst)
        if left:
            raise RepairError(f"repaired file still has problems: {left[0]}")
    except RepairError:
        dst.unlink(missing_ok=True)
        raise
    except OSError as exc:
        dst.unlink(missing_ok=True)
        raise RepairError(f"cannot write the repaired file: {exc}") from exc
    return result.report
