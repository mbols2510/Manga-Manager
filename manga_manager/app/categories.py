"""Matching of library / Suwayomi category names against the patterns saved in settings (mature, blur, ...).

A pattern is a case-insensitive glob (`adult*`, `*hentai`). A plain name (no `*`, `?`, `[`) matches that exact name and
also names that continue it after a separator, so the old default "Adult" still covers ADULT_COMPLETE and "Adult 18+"."""
from __future__ import annotations

from fnmatch import fnmatchcase

_SEPARATORS = "_- ."


def glob_matches(pattern: str, name: str) -> bool:
    """Case-insensitive exact name or glob, no prefix rule (Suwayomi category lists: ADULT is not ADULT_OFFICIAL)."""
    p, n = pattern.strip().casefold(), name.strip().casefold()
    return bool(p and n) and fnmatchcase(n, p)


def pattern_matches(pattern: str, name: str) -> bool:
    p, n = pattern.strip().casefold(), name.strip().casefold()
    if not p or not n:
        return False
    if any(c in p for c in "*?["):
        return fnmatchcase(n, p)
    return n == p or (n.startswith(p) and n[len(p)] in _SEPARATORS)


def matching_pattern(patterns, *names: str) -> str | None:
    """The first pattern that matches any of the names, or None."""
    for p in patterns or []:
        if any(pattern_matches(str(p), n) for n in names if n):
            return str(p)
    return None


def matches_any(patterns, *names: str) -> bool:
    return matching_pattern(patterns, *names) is not None


def is_mature(category: str, patterns=("adult*", "hentai*")) -> bool:
    return matches_any(patterns, category)
