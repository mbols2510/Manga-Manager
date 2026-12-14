"""A sample of AO3's "Download -> HTML" layout (what AO3-track-reader-V2 saves)."""
import base64

PIXEL = base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002000001"
                  "e221bc330000000049454e44ae426082")).decode()


def ao3_html(title="The Long Road", author="Some Author", work_id=12345, series=("Saga of Roads", 2), chapters=2,
             summary="A trip &amp; a half.", language="English", image=False) -> str:
    series_row = (f'<dt>Series:</dt><dd>Part <strong>{series[1]}</strong> of <a href="/series/9">{series[0]}</a></dd>'
                  if series else "")
    chaps = ""
    for i in range(1, chapters + 1):
        img = f'<p><img src="data:image/png;base64,{PIXEL}" alt="pixel"><img src="http://169.254.169.254/x.png" alt="remote"></p>' if image and i == 1 else ""
        chaps += (f'<div class="meta group"><h2 class="heading">Chapter {i}: Part {i}</h2>'
                  f'<blockquote class="userstuff"><p>Chapter note {i}</p></blockquote></div>'
                  f'<div class="userstuff"><p>Hello&nbsp;world {i}<br>second line &hellip; <i>emph</i></p>{img}'
                  f'<script>alert(1)</script></div>') if chapters > 1 else (
                  f'<div class="userstuff"><p>Only chapter. Hello&nbsp;world<br>line</p>{img}</div>')
    endnotes = ('<div class="meta" id="endnotes1"><h2 class="heading">End Notes</h2>'
                '<blockquote class="userstuff"><p>Thanks!</p></blockquote></div>') if chapters > 1 else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{title} - {author} - Some Fandom</title></head>
<body>
<div id="preface"><div class="meta"><h1>{title}</h1>
<div class="byline">by <a rel="author" href="https://archiveofourown.org/users/{author}">{author}</a></div>
<dl class="tags"><dt>Rating:</dt><dd><a href="/tags/1">Teen And Up Audiences</a></dd>
<dt>Archive Warning:</dt><dd><a>No Archive Warnings Apply</a></dd>
<dt>Fandom:</dt><dd><a>Some Fandom</a></dd>
<dt>Relationship:</dt><dd><a>A/B</a>, <a>C/D</a></dd>
<dt>Additional Tags:</dt><dd><a>Slow Burn</a></dd>
<dt>Language:</dt><dd>{language}</dd>
{series_row}
<dt>Stats:</dt><dd>Published: 2020-01-02 Updated: 2021-03-04 Words: 1,234 Chapters: {chapters}/?</dd></dl>
<p>Summary</p><blockquote class="userstuff"><p>{summary}</p></blockquote>
<p>Notes</p><blockquote class="userstuff"><p>Work notes</p></blockquote>
</div>
<div class="message"><p>Posted originally on the <a href="https://archiveofourown.org/">Archive of Our Own</a> at
<a href="https://archiveofourown.org/works/{work_id}">https://archiveofourown.org/works/{work_id}</a>.</p></div></div>
<div id="chapters" class="userstuff">{chaps}{endnotes}</div>
<div id="afterword"><div class="meta"><h2 class="heading toc-heading">Afterword</h2></div></div>
</body></html>
"""
