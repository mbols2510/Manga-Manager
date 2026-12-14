"""Which Kavita series does a Suwayomi title probably belong to? Decorations (Official), (Uncensored), [Digital] ... are
stripped first (the 3.x matching), then candidates are ranked by how alike the names are.

This is O(titles x series) string work, so it is kept cheap: the series names are normalised once into an index that
is reused while the list does not change, length / letter-count bounds skip hopeless pairs before difflib runs, and
callers run it in a worker thread (`to_thread`) so the event loop stays free."""
from __future__ import annotations

import heapq
import threading
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from .comicinfo import normalize_title, stripped_title

BEST = 0.88        # at or above: prefill it
MIN = 0.55         # below: not worth listing


def score(title: str, name: str) -> float:
    a, b = stripped_title(title), stripped_title(name)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    if (a in b or b in a) and min(len(a), len(b)) >= 4:
        ratio = max(ratio, 0.8 + 0.15 * min(len(a), len(b)) / max(len(a), len(b)))
    return round(ratio, 4)


@dataclass(frozen=True)
class _Entry:
    name: str
    id: object
    library_id: object
    keys: tuple[str, ...]          # stripped, non-empty keys of name / originalName / localizedName


CANDIDATES = 30       # most letter-pair-alike candidates that go on to difflib
CONTAINED = 30        # and of the names containing the title (or contained in it), the closest in length


def _bigrams(key: str) -> set[str]:
    return {key[i:i + 2] for i in range(len(key) - 1)} or {key}


class SimilarIndex:
    """Series names normalised once, with an inverted index of letter pairs. `.query(title)` looks only at the few
    names that share the most letter pairs with the title (plus the ones that contain it), so a library of thousands
    of series costs milliseconds per title instead of a difflib run per series."""

    def __init__(self, series: list[dict]):
        self.entries: list[_Entry] = []
        self.memo: dict[tuple[str, int], list[dict]] = {}
        self.keys: list[tuple[int, str]] = []                  # (entry index, key)
        self.grams: list[int] = []                             # number of letter pairs of each key
        self.postings: dict[str, list[int]] = {}               # letter pair -> indexes into self.keys
        seen = set()
        for s in series:
            name = (s.get("name") or "").strip()
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            keys = tuple(dict.fromkeys(k for k in (stripped_title(n) for n in (
                name, s.get("originalName") or "", s.get("localizedName") or "") if n) if k))
            ei = len(self.entries)
            self.entries.append(_Entry(name, s.get("id"), s.get("libraryId"), keys))
            for k in keys:
                ki = len(self.keys)
                self.keys.append((ei, k))
                self.grams.append(len(_bigrams(k)))
                for bg in _bigrams(k):
                    self.postings.setdefault(bg, []).append(ki)

    def _candidates(self, a: str) -> set[int]:
        counts: Counter = Counter()
        for bg in _bigrams(a):
            counts.update(self.postings.get(bg, ()))
        grams = len(_bigrams(a))
        # long names share many pairs by chance: widen the raw pick, then rank it by Dice (2*shared / pairs of both)
        wide = counts.most_common(CANDIDATES * 4)
        picked = {ki for ki, _ in heapq.nlargest(CANDIDATES, wide, key=lambda kv: kv[1] * 2 / (grams + self.grams[kv[0]]))}
        if len(a) >= 4:
            near = [(abs(len(k) - len(a)), ki) for ki, (_, k) in enumerate(self.keys) if len(k) >= 4 and (a in k or k in a)]
            picked.update(ki for _, ki in heapq.nsmallest(CONTAINED, near))
        return picked

    def query(self, title: str, libraries: dict | None = None, limit: int = 5) -> list[dict]:
        """Memoised per (title, limit): the index is rebuilt when the series list changes, so a repeated page load
        with the same Kavita series and the same pending aliases is free. (Library names are applied afterwards.)"""
        memo = self.memo.get((title, limit))
        if memo is None:
            if len(self.memo) > 2000:
                self.memo.clear()
            memo = self.memo[(title, limit)] = self._query(title, limit)
        libraries = libraries or {}
        return [{"name": c["name"], "id": c["id"], "library": libraries.get(c["library_id"], ""), "score": c["score"],
                 "best": c["best"]} for c in memo]

    def _query(self, title: str, limit: int) -> list[dict]:
        own = title.strip().casefold()
        a = stripped_title(title)
        if not a:
            return []
        sm = SequenceMatcher(None)
        sm.set_seq2(a)                  # difflib indexes seq2: once per title, not once per candidate
        la = len(a)
        best: dict[int, float] = {}
        for ki in self._candidates(a):
            ei, key = self.keys[ki]
            sc = _pair(a, la, key, sm)
            if sc > best.get(ei, 0.0):
                best[ei] = sc
        out = [{"name": self.entries[ei].name, "id": self.entries[ei].id,
                "library_id": self.entries[ei].library_id, "score": sc}
               for ei, sc in best.items() if sc >= MIN and self.entries[ei].name.casefold() != own]
        out.sort(key=lambda c: (-c["score"], len(c["name"]), c["name"].casefold()))
        out = out[:limit]
        for i, c in enumerate(out):
            c["best"] = i == 0 and c["score"] >= BEST
        return out


def _pair(a: str, la: int, b: str, sm: SequenceMatcher) -> float:
    """score() of two stripped keys; 0.0 for pairs that cannot reach MIN (cheap bounds first)."""
    if a == b:
        return 1.0
    lb = len(b)
    contained = min(la, lb) >= 4 and (a in b or b in a)
    if not contained and 2 * min(la, lb) < MIN * (la + lb):       # real_quick_ratio, without the call
        return 0.0
    sm.set_seq1(b)
    if not contained and sm.quick_ratio() < MIN:
        return 0.0
    ratio = sm.ratio()
    if contained:
        ratio = max(ratio, 0.8 + 0.15 * min(la, lb) / max(la, lb))
    return round(ratio, 4)


_cache: tuple[tuple, SimilarIndex] | None = None
_lock = threading.Lock()


def index_for(series: list[dict]) -> SimilarIndex:
    """The index of this series list, rebuilt only when the list changed (Kavita's series list changes rarely)."""
    global _cache
    fingerprint = tuple((s.get("id"), s.get("name"), s.get("originalName"), s.get("localizedName"),
                         s.get("libraryId")) for s in series)
    with _lock:
        if _cache and _cache[0] == fingerprint:
            return _cache[1]
    idx = SimilarIndex(series)
    with _lock:
        _cache = (fingerprint, idx)
    return idx


def similar_series(title: str, series: list[dict], libraries: dict | None = None, limit: int = 5) -> list[dict]:
    """[{name, id, library, score, best}] best first. `series` are Kavita DTOs (name, id, libraryId, ...). The
    exact name of the title itself is skipped (it would be matched without an alias). Blocking: call through
    `asyncio.to_thread` from async code."""
    return index_for(series).query(title, libraries, limit)


def similar_many(titles: list[str], series: list[dict], libraries: dict | None = None, limit: int = 5) -> dict[str, list[dict]]:
    """similar_series for several titles over one index. Blocking."""
    idx = index_for(series)
    return {t: idx.query(t, libraries, limit) for t in titles}
