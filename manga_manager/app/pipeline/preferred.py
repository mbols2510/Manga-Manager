"""Preferred sources: official / uncensored versions replace the same chapter from a lower-ranked source.

Rank 0 is a normal source, 1 official, 2 uncensored, 3 both. A chapter that arrives from a higher-ranked source
than the file already in Kavita replaces it (the old file goes to the trash, restorable); a chapter from a
lower-ranked source than the file Kavita has is dropped the same way. Equal ranks keep both (a duplicate).
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .comicinfo import chapter_key, chapter_label_fast, chapter_sort_key

RANK_LABELS = {0: "Normal", 1: "Official", 2: "Uncensored", 3: "Official uncensored"}
_OFFICIAL = re.compile(r"\bofficial\b", re.I)
_UNCENSORED = re.compile(r"\buncensored\b", re.I)
_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")


def detect_rank(title: str | None) -> int:
    """1 for Official, 2 for Uncensored, 3 for both, in the Suwayomi title."""
    t = title or ""
    return (1 if _OFFICIAL.search(t) else 0) + (2 if _UNCENSORED.search(t) else 0)


def count_pages(path: Path) -> int:
    try:
        with zipfile.ZipFile(path) as zf:
            return sum(1 for n in zf.namelist() if n.lower().endswith(_IMAGE_EXT))
    except (zipfile.BadZipFile, OSError):
        return 0


@dataclass
class Plan:
    replace: list[tuple[Path, Path, str]] = field(default_factory=list)   # (incoming, old file in Kavita, label)
    drop: list[tuple[Path, Path, str]] = field(default_factory=list)      # (incoming, better file in Kavita, label)
    flagged: list[tuple[str, str]] = field(default_factory=list)          # (label, why both files are kept)

    @property
    def replaced_labels(self) -> set[str]:
        return {label for _, _, label in self.replace}

    @property
    def dropped(self) -> set[Path]:
        return {incoming for incoming, _, _ in self.drop}

    def summary(self) -> dict:
        return {"replace": len(self.replace), "drop": len(self.drop), "flagged": len(self.flagged),
                "replace_chapters": sorted({l for _, _, l in self.replace}, key=chapter_sort_key),
                "flagged_chapters": [f"{l}: {why}" for l, why in self.flagged]}


def make_plan(*, enabled: bool, extensions: tuple[str, ...], min_page_pct: int, ranks: dict[str, int],
              labels: dict[Path, str], destination: Path, rank: int) -> Plan:
    """`ranks` = stored source rank per file name in `destination` (see PipelineStore.source_ranks). Blocking."""
    plan = Plan()
    if not enabled or not destination.is_dir():
        return plan
    incoming_names = {f.name for f in labels}
    existing: dict[str, list[Path]] = {}
    for f in destination.iterdir():
        if f.is_file() and f.suffix.lower() in extensions and f.name not in incoming_names:
            existing.setdefault(chapter_key(chapter_label_fast(f)), []).append(f)
    if not existing:
        return plan
    for incoming, label in labels.items():
        for old in existing.get(chapter_key(label), []):
            old_rank = ranks.get(old.name, 0)
            if rank > old_rank:
                new_pages, old_pages = count_pages(incoming), count_pages(old)
                if old_pages and new_pages * 100 < old_pages * min_page_pct:
                    plan.flagged.append((label, f"{new_pages} pages against {old_pages}, kept both"))
                else:
                    plan.replace.append((incoming, old, label))
            elif old_rank > rank:
                plan.drop.append((incoming, old, label))
    return plan
