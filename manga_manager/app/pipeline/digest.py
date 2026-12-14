"""Digest mode and quiet hours for the notification outbox (pure helpers)."""
from __future__ import annotations

import re
from datetime import datetime, time

from .notify_text import chapter_ranges

_SPAN = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*[-–]\s*(\d{1,2})(?::(\d{2}))?\s*$")


def parse_quiet_hours(spec: str) -> tuple[time, time] | None:
    """"22:00-07:00" (or "22-7") -> (start, end); empty or invalid -> None (no quiet hours)."""
    m = _SPAN.match(spec or "")
    if not m:
        return None
    h1, m1, h2, m2 = int(m[1]), int(m[2] or 0), int(m[3]), int(m[4] or 0)
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None
    start, end = time(h1, m1), time(h2, m2)
    return None if start == end else (start, end)


def in_quiet_hours(spec: str, local: datetime) -> bool:
    """True while `local` is inside the window; a window may wrap midnight (22:00-07:00)."""
    span = parse_quiet_hours(spec)
    if span is None:
        return False
    start, end = span
    now = local.time().replace(second=0, microsecond=0)
    return start <= now < end if start < end else (now >= start or now < end)


def build_digest(payloads: list[dict], *, max_lines: int = 25) -> tuple[str, str]:
    """(title, message) summarising several update payloads: one line per series with its chapters."""
    lines = []
    for p in payloads[:max_lines]:
        novel = p.get("media") == "novel"
        chapters = p.get("chapters") or []
        text = ", ".join(chapters) if novel else chapter_ranges(chapters)
        what = ("new series" if p.get("is_new") else "") or ""
        extra = f" ({what})" if what else ""
        lines.append(f"- {p['title']}{extra}: {('' if novel or not text else 'ch. ')}{text}".rstrip(": "))
    if len(payloads) > max_lines:
        lines.append(f"... and {len(payloads) - max_lines} more")
    n = len(payloads)
    return f"{n} updates", "\n".join(lines)
