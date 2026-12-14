"""Notification texts (ntfy message, Discord embed). Pure functions, ported unchanged from 3.x."""
from __future__ import annotations

from datetime import datetime

from ..categories import matches_any

GOLD, RED, GREEN = 0xF5C542, 0xE4002B, 0x4CC38A
LABELS = {"new": "New", "replaced": "Replaced", "duplicate": "Duplicate"}
FALLBACK_ICONS = {"new": "\U0001F7E9", "replaced": "\U0001F7E7", "duplicate": "\U0001F7EA"}   # green/orange/purple square
MATURE = ("adult*", "hentai*")


def _number(text: str) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def chapter_ranges(chapters: list[str]) -> str:
    """["95", "96", "90"] -> "90, 95–96". Non-integer chapter names are listed as they are."""
    nums = [_number(c) for c in chapters]
    if not chapters or any(n is None or n != int(n) for n in nums):
        return ", ".join(chapters)
    values = sorted({int(n) for n in nums})
    out, i = [], 0
    while i < len(values):
        j = i
        while j + 1 < len(values) and values[j + 1] - values[j] == 1:
            j += 1
        out.append(str(values[i]) if i == j else f"{values[i]}–{values[j]}")
        i = j + 1
    return ", ".join(out)


def build_embed(*, title: str, is_new: bool, category: str, chapters: list[str], replaced: list[str],
                duplicates: list[str], dashboard_url: str = "", cover_url: str = "", media: str = "manga",
                icons: dict[str, str] | None = None, when: datetime | None = None) -> dict:
    icons = {**FALLBACK_ICONS, **{k: v for k, v in (icons or {}).items() if v}}
    replaced_set, duplicate_set = set(replaced), set(duplicates) - set(replaced)
    groups: dict[str, list[str]] = {"new": [], "replaced": [], "duplicate": []}
    for c in chapters:
        groups["replaced" if c in replaced_set else "duplicate" if c in duplicate_set else "new"].append(c)
    novel = media == "novel"
    rows = [f"{icons[k]} **{LABELS[k]}** · {', '.join(v) if novel else 'Ch. ' + chapter_ranges(v)}"
            for k, v in groups.items() if v]
    mature = matches_any(MATURE, category) or (novel and "18" in category)
    color = GOLD if is_new else RED if mature else GREEN
    stamp = (when or datetime.now()).strftime("%d %b %H:%M")
    head = f"{'NEW SERIES · ' if is_new else ''}{category.upper() or ('NOVEL' if novel else 'MANGA')}{' · 18+' if mature and "18" not in category else ''} · {stamp}"
    name = f"[{title}]({dashboard_url})" if dashboard_url else title
    embed = {"color": color, "author": {"name": head}, "description": f"## {name}\n" + "\n".join(rows),
             "footer": {"text": f"{category or 'Novel'} updates" if novel else "Manga updates"}}
    if cover_url:
        embed["thumbnail"] = {"url": cover_url}
    return embed


_TITLES = {
    ("Yes", "Regular"): "\U0001F389 New Manga Added \U0001F389",
    ("Yes", "Adult"): "\U0001F51E New Adult Manga Added \U0001F51E",
    ("Yes", "Hentai"): "\U0001F51E New Hentai Manga Added \U0001F51E",
    ("Yes", None): "\U0001F4DA New Manga Added \U0001F4DA",
    ("No", "Regular"): "\U0001F389 Manga Updated \U0001F389",
    ("No", "Adult"): "\U0001F51E Adult Manga Updated \U0001F51E",
    ("No", "Hentai"): "\U0001F51E Hentai Manga Updated \U0001F51E",
    ("No", None): "\U0001F4DA Manga Updated \U0001F4DA",
}
_LINES = {
    ("Yes", "Regular"): '\U0001F389 The New Manga: "{t}" Has Been Added \U0001F389',
    ("Yes", "Adult"): '\U0001F51E The New Adult Manga: "{t}" Has Been Added \U0001F51E',
    ("Yes", "Hentai"): '\U0001F51E The New Hentai Manga: "{t}" Has Been Added \U0001F51E',
    ("Yes", None): '\U0001F4DA The New Manga: "{t}" Has Been Added \U0001F4DA',
    ("No", "Regular"): '\U0001F389 The Manga: "{t}" Has Been Updated \U0001F389',
    ("No", "Adult"): '\U0001F51E The Adult Manga: "{t}" Has Been Updated \U0001F51E',
    ("No", "Hentai"): '\U0001F51E The Hentai Manga: "{t}" Has Been Updated \U0001F51E',
    ("No", None): '\U0001F4DA The Manga: "{t}" Has Been Updated \U0001F4DA',
}


def render_message(*, is_new: bool, category: str, title: str, chapter_text: str) -> tuple[str, str]:
    """(title, message) exactly as the MangaUpdates template would produce them."""
    new = "Yes" if is_new else "No"
    cat = ("Adult" if matches_any(("adult*",), category) else "Hentai" if matches_any(("hentai*",), category)
           else category if category in ("Regular", "Adult", "Hentai") else None)
    message = _LINES[(new, cat)].format(t=title)
    if chapter_text:
        message += "\n\nCHAPTERS:\n" + chapter_text
    return _TITLES[(new, cat)], message.strip()


def render_novel_message(*, is_new: bool, category: str, title: str, chapter_text: str) -> tuple[str, str]:
    """Same layout as the manga text, with the library name (Fanfiction, +18 Fanfiction, Light novels) instead of "Manga"."""
    mature = "18" in category
    icon = "\U0001F51E" if mature else "\U0001F389" if not is_new else "\U0001F4DA"
    label = category or "Novel"
    head = f"{icon} New {label} Added {icon}" if is_new else f"{icon} {label} Updated {icon}"
    line = (f'{icon} The New {label}: "{title}" Has Been Added {icon}' if is_new
            else f'{icon} The {label}: "{title}" Has Been Updated {icon}')
    message = line + ("\n\nBOOKS:\n" + chapter_text if chapter_text else "")
    return head, message.strip()


def chapter_text(chapters: list[str], replaced: list[str] | None = None, duplicates: list[str] | None = None,
                 media: str = "manga", status: bool = True) -> str:
    replaced_set, duplicate_set = set(replaced or []), set(duplicates or [])
    lines = []
    for c in chapters:
        mark = ""
        if status:
            mark = " (Replaced)" if c in replaced_set else " (Duplicate)" if c in duplicate_set else " (New)"
        lines.append(f"\u25CF {c}{mark}\n" if media == "novel" else f"\u25CF Chapter: {c}{mark}\n")
    return "".join(lines)
