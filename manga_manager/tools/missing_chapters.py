"""Missing tab: lists Kavita manga series whose whole chapter numbers have gaps (issue #16).

A background job scans Kavita and caches the result in kv namespace "miss"; the page only reads the cache.
"""
from __future__ import annotations


def find_missing(chapters: list[dict]) -> list[int]:
    """Whole chapter numbers absent between the lowest and highest one, from KavitaClient.series_chapters().

    Decimals (20.1) are ignored, volume-only (-100000) and special chapters are skipped,
    and a file covering a range (minNumber..maxNumber) counts for every number in it.
    """
    have: set[int] = set()
    for c in chapters:
        lo, hi = c.get("minNumber"), c.get("maxNumber")
        if c.get("isSpecial") or lo is None or lo < 0 or lo != int(lo):
            continue
        have.update(range(int(lo), int(hi if hi is not None else lo) + 1))
    return [n for n in range(min(have), max(have) + 1) if n not in have] if have else []


def to_ranges(nums: list[int]) -> list[list[int]]:
    """[3, 7, 8, 9] -> [[3, 3], [7, 9]] (input sorted)."""
    out: list[list[int]] = []
    for n in nums:
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out
