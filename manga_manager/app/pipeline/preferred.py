"""Preferred sources: official / uncensored versions replace the same chapter from a lower-ranked source.

Rank 0 is a normal source, 1 official, 2 uncensored, 3 both. A chapter that arrives from a higher-ranked source
than the file already in Kavita replaces it (the old file goes to the trash, restorable); a chapter from a
lower-ranked source than the file Kavita has is dropped the same way.

Within one source rank the chapter's scanlator decides (official > group > unofficial, read from the file name
"<scanlator>_<chapter>.cbz"); between two equal files the newest wins.

Between two files of one title rank, trashing needs both names to say clearly that they are the same chapter (see
`identity`: season, volume, number and every part marker); otherwise both are kept. Between title ranks the chapter
number decides, unless the names differ in part, season, volume or extra. A file with far fewer pages than the other
(or unreadable) never pushes it out.
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .comicinfo import chapter_key, chapter_label_fast, chapter_sort_key, read_comicinfo

RANK_LABELS = {0: "Normal", 1: "Official", 2: "Uncensored", 3: "Official uncensored"}
_OFFICIAL = re.compile(r"\bofficial\b", re.I)
_UNCENSORED = re.compile(r"\buncensored\b", re.I)
_OFFICIAL_TAG = re.compile(r"\[\s*official\b", re.I)     # "Ch.95 _ [Official Translation]"
_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")
# between files of one title rank at least this share of the pages is asked, whatever `src.min_page_pct` says
SAME_RANK_MIN_PCT = 50


def detect_rank(title: str | None) -> int:
    """1 for Official, 2 for Uncensored, 3 for both, in the Suwayomi title."""
    t = title or ""
    return (1 if _OFFICIAL.search(t) else 0) + (2 if _UNCENSORED.search(t) else 0)


# a head before "_" that holds one of these is the chapter's own name ("Season 2: Chapter 1" is saved with "_"), not
# a scanlator
_CHAPTER_WORDS = re.compile(r"(?<![a-z])(ch|chapter|ep|episode|vol|volume|season|s|part|pt|side story|extra|special)"
                            r"(?![a-z])\.?\s*\d*", re.I)
_NAME = re.compile(r"""^\s*
    (?:(?:season|s)\.?\s*(?P<season>\d+)[\s_,:-]*)?
    (?:(?:volume|vol|v)\.?\s*(?P<volume>\d+)[\s_,:-]*)?
    (?:(?:chapter|ch|episode|ep)(?![a-z])\.?\s*|\#\s*)?
    (?P<number>\d+(?:\.\d+)?)
    (?P<tail>.*)$""", re.I | re.X)
_EXTRA = re.compile(r"(?<![a-z])(extra|special|side|omake|notice|hiatus|announcement|afterword|prologue|epilogue|bonus|"
                    r"preview|teaser|raw)(?![a-z])", re.I)


def split_scanlator(name: str) -> tuple[str, str]:
    """("official", "Ch. 5") for "official_Ch. 5.cbz"; the scanlator is "" when the name has none."""
    stem = Path(name).stem
    head, sep, tail = stem.partition("_")
    if not sep or (_CHAPTER_WORDS.search(head) and re.search(r"\d|side|extra|special", head, re.I)):
        return "", stem
    return head, tail


def chapter_rank(name: str) -> int:
    """2 official, 1 a group or unknown, 0 unofficial."""
    head, rest = split_scanlator(name)
    scanlator = (head or rest.split(" ")[0]).casefold()      # also "Official Chapter 5.cbz"
    if "unofficial" in scanlator:
        return 0
    return 2 if "official" in scanlator or _OFFICIAL_TAG.search(name) else 1


def identity(name: str) -> tuple | None:
    """What a file name says it holds: (season, volume, number, part markers). None when it is not a plain chapter
    name; such a file is never treated as a duplicate of another."""
    rest = split_scanlator(name)[1]
    scanlator_then_name = re.match(r"(?i)^(?:un)?official\s+", rest)     # also "Official Chapter 5.cbz"
    m = _NAME.match(rest[scanlator_then_name.end():] if scanlator_then_name else rest)
    if not m:
        return None
    tail = m["tail"]
    marks = [f"n{float(n):g}" for n in re.findall(r"\d+(?:\.\d+)?", tail)]
    marks += [w.lower() for w in _EXTRA.findall(tail)]
    if suffix := re.match(r"(?i)\s*([a-d])(?![a-z'])(?!\s+[a-z])", tail):
        marks.append(suffix[1].lower())
    marks += [r.upper() for r in re.findall(r"(?i)(?<![a-z])(?:part|pt)\.?\s*([ivx]+)(?![a-z])", tail)]
    marks += re.findall(r"(?<![A-Za-z'])([IVX]+)[)\]]?\s*$", tail)
    return (int(m["season"] or 0), int(m["volume"] or 0), chapter_key(m["number"]), tuple(sorted(set(marks))))


_PART = re.compile(r"(?<![a-z])(part|pt|season|s)\.?\s*(\d+)", re.I)


def variant(name: str) -> tuple[str, ...]:
    """The loose markers (part 2, season 2, extra) that keep two files apart even between title ranks."""
    rest = split_scanlator(name)[1]
    marks = [f"{'s' if k.lower() in ('s', 'season') else 'p'}{int(n)}" for k, n in _PART.findall(rest)]
    return tuple(sorted(marks + [w.lower() for w in _EXTRA.findall(rest)]))


def _same_across_ranks(one: str, number: str, other: str, other_number: str) -> bool:
    a, b = identity(one), identity(other)
    if a and b and a[1] and b[1] and a[1] != b[1]:          # both name a volume, and not the same one
        return False
    return number == other_number and variant(one) == variant(other)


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
    existing: list[tuple[Path, str]] = []            # (file in Kavita, its chapter number)
    for f in sorted(destination.iterdir()) if destination.is_dir() else ():
        if f.is_file() and f.suffix.lower() in extensions and f.name not in incoming_names:
            known = identity(f.name)
            existing.append((f, known[2] if known else chapter_key(chapter_label_fast(f))))
    # Two versions of one chapter in the same batch: only the best (then newest) of them goes on.
    batch: dict[tuple, list[Path]] = {}
    for f, label in labels.items():
        known = identity(f.name)
        same = known and known[2] == chapter_key(label)          # the name and ComicInfo agree on the number
        batch.setdefault(known if same else ("file", f.name), []).append(f)
    pages: dict[Path, int] = {}

    def page_count(f: Path) -> int:
        if f not in pages:
            pages[f] = count_pages(f)
        return pages[f]

    def too_small(winner: Path, loser: Path, share: int) -> str:
        won, lost = page_count(winner), page_count(loser)
        if lost and (not won or won * 100 < lost * share):
            return f"{won} pages against {lost}, kept both"
        return ""

    same_rank_share = max(min_page_pct, SAME_RANK_MIN_PCT)
    for files in batch.values():
        if len(files) > 1:
            # an unreadable or much shorter file is left alone: it neither wins nor gets trashed
            longest = max(files, key=page_count)
            for f in [f for f in files if too_small(f, longest, same_rank_share)]:
                plan.flagged.append((labels[f], too_small(f, longest, same_rank_share)))
                files.remove(f)
            files.sort(key=lambda f: (chapter_rank(f.name), _mtime(f), f.name), reverse=True)
        best, label = files[0], labels[files[0]]
        for worse in files[1:]:
            plan.drop.append((worse, best, label))
        new_rank = (rank, chapter_rank(best.name))
        for old, old_number in existing:
            title_rank = ranks.get(old.name, 0)
            if title_rank == rank:
                known = identity(best.name)
                if not known or known != identity(old.name) or known[2] != chapter_key(label):
                    continue
            elif not _same_across_ranks(best.name, chapter_key(label), old.name, old_number):
                continue
            number = read_comicinfo(old).number
            if number and chapter_key(number) != chapter_key(label):
                continue                                 # the file itself says it is another chapter
            old_rank = (title_rank, chapter_rank(old.name))
            share = min_page_pct if title_rank != rank else same_rank_share
            newer = new_rank > old_rank or (new_rank == old_rank and _mtime(best) >= _mtime(old))
            winner, loser = (best, old) if newer else (old, best)
            if why := too_small(winner, loser, share):
                plan.flagged.append((label, why))
            elif newer:
                plan.replace.append((best, old, label))
            elif best not in plan.dropped:
                plan.drop.append((best, old, label))
    dropped = plan.dropped
    plan.replace = [r for r in plan.replace if r[0] not in dropped]
    return plan
