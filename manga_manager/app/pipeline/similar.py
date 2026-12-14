"""Which Kavita series does a Suwayomi title probably belong to? Decorations (Official), (Uncensored), [Digital] ... are
stripped first (the 3.x matching), then candidates are ranked by how alike the names are."""
from __future__ import annotations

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


def similar_series(title: str, series: list[dict], libraries: dict | None = None, limit: int = 5) -> list[dict]:
    """[{name, id, library, score, best}] best first. `series` are Kavita DTOs (name, id, libraryId, ...). The
    exact name of the title itself is skipped (it would be matched without an alias)."""
    libraries = libraries or {}
    own = title.strip().casefold()
    seen, out = set(), []
    for s in series:
        name = (s.get("name") or "").strip()
        if not name or name.casefold() == own or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        names = [name, s.get("originalName") or "", s.get("localizedName") or ""]
        sc = max(score(title, n) for n in names if n)
        if sc >= MIN:
            out.append({"name": name, "id": s.get("id"), "library": libraries.get(s.get("libraryId"), ""),
                        "score": sc})
    out.sort(key=lambda c: (-c["score"], len(c["name"]), c["name"].casefold()))
    out = out[:limit]
    for i, c in enumerate(out):
        c["best"] = i == 0 and c["score"] >= BEST
    return out
