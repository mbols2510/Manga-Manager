"""Preferred sources: official / uncensored versions replace the same chapter from a lower-ranked source.

Rank 0 is a normal source, 1 official, 2 uncensored, 3 both. A chapter that arrives from a higher-ranked source
than the file already in Kavita replaces it (the old file goes to the trash, restorable); a chapter from a
lower-ranked source than the file Kavita has is dropped the same way.

Within one source rank the chapter's scanlator decides (official > group > unofficial, read from the file name
"<scanlator>_<chapter>.cbz"); between two equal files the newest wins. Files whose names differ in a part, season
or extra marker are never treated as the same chapter.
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


_PART = re.compile(r"(?<![a-z])(part|pt|season|s)\.?\s*(\d+)", re.I)
_EXTRA = re.compile(r"(?<![a-z])(extra|special|side|omake|notice|afterword|prologue|epilogue|bonus)(?![a-z])", re.I)


def split_scanlator(name: str) -> tuple[str, str]:
    """("official", "Ch. 5") for "official_Ch. 5.cbz"; the scanlator is "" when the name has none."""
    stem = Path(name).stem
    head, sep, tail = stem.partition("_")
    return (head, tail) if sep else ("", stem)


def chapter_rank(name: str) -> int:
    """2 official, 1 a group or unknown, 0 unofficial."""
    head, rest = split_scanlator(name)
    scanlator = (head or rest.split(" ")[0]).casefold()      # also "Official Chapter 5.cbz"
    if "unofficial" in scanlator:
        return 0
    return 2 if "official" in scanlator else 1


def variant(name: str) -> tuple[str, ...]:
    """The markers that make two files with one chapter number different content (part 2, season 2, extra)."""
    rest = split_scanlator(name)[1]
    marks = [f"{'s' if k.lower() in ('s', 'season') else 'p'}{int(n)}" for k, n in _PART.findall(rest)]
    return tuple(sorted(marks + [w.lower() for w in _EXTRA.findall(rest)]))


def _mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:            # gone since the scan: the move reports it
        return 0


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
    if not enabled:
        return plan
    incoming_names = {f.name for f in labels}
    existing: dict[tuple, list[Path]] = {}
    for f in (destination.iterdir() if destination.is_dir() else ()):
        if f.is_file() and f.suffix.lower() in extensions and f.name not in incoming_names:
            existing.setdefault((chapter_key(chapter_label_fast(f)), variant(f.name)), []).append(f)
    # Two versions of one chapter in the same batch: only the best (then newest) of them goes on.
    batch: dict[tuple, list[Path]] = {}
    for f, label in labels.items():
        batch.setdefault((chapter_key(label), variant(f.name)), []).append(f)
    for key, files in batch.items():
        if len(files) > 1:
            files.sort(key=lambda f: (chapter_rank(f.name), _mtime(f), f.name), reverse=True)
        best, label = files[0], labels[files[0]]
        for worse in files[1:]:
            plan.drop.append((worse, best, label))
        new_rank = (rank, chapter_rank(best.name))
        for old in existing.get(key, []):
            old_rank = (ranks.get(old.name, 0), chapter_rank(old.name))
            if new_rank >= old_rank:
                new_pages, old_pages = count_pages(best), count_pages(old)
                if old_pages and new_pages * 100 < old_pages * min_page_pct:
                    plan.flagged.append((label, f"{new_pages} pages against {old_pages}, kept both"))
                else:
                    plan.replace.append((best, old, label))
            elif (best, old, label) not in plan.drop and best not in plan.dropped:
                plan.drop.append((best, old, label))
    dropped = plan.dropped
    plan.replace = [r for r in plan.replace if r[0] not in dropped]
    return plan
