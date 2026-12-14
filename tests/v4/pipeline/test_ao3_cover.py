"""The generated EPUB cover: the AO3 / Calibre card (dark-red header with the white logo, white band with the title and
author, dark-red foot). Set COVER_SAMPLE_DIR to also write the sample PNGs there for a visual check."""
import io
import os
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from manga_manager.app.pipeline import ao3
from .ao3_sample import ao3_html

RED = (153, 1, 0)
SAMPLES = {
    "short": ("Broken Chains", "MizuTori"),
    "amp": ("AMP", "MizuTori"),
    "long": ("The Quiet Hours Between the Last Train and the First Light of an Unremarkable Tuesday in Late November",
             "A Very Long Author Name Writing Under Several Pseudonyms at Once, orphan_account"),
    "cjk": ("転生したら悪役令嬢の使用人だった件について", "作者名ミズトリ"),
    "mixed": ("Тихие часы and 夜明け", "Автор / 作者"),
    "word": ("Supercalifragilisticexpialidocious" * 3, "x"),
}


def px(img, x, y):
    return img.getpixel((x, y))


@pytest.mark.parametrize("key", SAMPLES)
def test_cover_layout_is_the_old_ao3_card(key):
    data = ao3.render_cover(*SAMPLES[key])
    img = Image.open(io.BytesIO(data)).convert("RGB")
    assert img.size == (ao3.COVER_W, ao3.COVER_H)
    assert Image.open(io.BytesIO(data)).format == "PNG"
    assert px(img, 5, 5) == RED and px(img, 740, 140) == RED          # dark-red header
    assert px(img, 5, 294) == RED and px(img, 5, 728) == RED          # the thin rules
    assert px(img, 5, 1000) == RED and px(img, 745, 1095) == RED      # dark-red foot
    assert px(img, 5, 320) == (255, 255, 255) and px(img, 745, 700) == (255, 255, 255)   # white band
    logo = [px(img, x, y) for x in range(285, 465) for y in range(65, 225)]
    assert sum(1 for c in logo if min(c) > 235) > 800                  # the white circular logo sits in the header
    band = [px(img, x, y) for x in range(60, 690, 3) for y in range(300, 725, 3)]
    assert any(max(c) < 60 for c in band)                              # text was drawn in black inside the band
    # nothing but white and black-ish text inside the band's margins: text never reaches the edges
    assert all(px(img, x, y) == (255, 255, 255) for x in (0, 1, 2, 3, 745, 746, 747, 749) for y in range(300, 725, 25))
    out = os.environ.get("COVER_SAMPLE_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / f"cover-{key}.png").write_bytes(data)


def test_titles_and_authors_with_odd_input_never_crash():
    for title, author in (("", ""), ("   ", None), ("\n\t", "x"), ("a" * 500, "b" * 500), ("😀 emoji", "★"), ("<&>", "'\"")):
        data = ao3.render_cover(title, author)
        assert Image.open(io.BytesIO(data)).size == (750, 1100)


def test_epub_uses_the_new_cover():
    _, data = ao3.convert_html(ao3_html())
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        cover = Image.open(io.BytesIO(z.read("OEBPS/cover.png"))).convert("RGB")
    assert cover.size == (750, 1100) and cover.getpixel((5, 5)) == RED and cover.getpixel((5, 500)) == (255, 255, 255)
