"""Title matching over snapshots of the Suwayomi library and the Kavita series list (ported from 3.x)."""
from __future__ import annotations

import ntpath
import posixpath
from dataclasses import dataclass, field

from .comicinfo import normalize_title, stripped_title


@dataclass
class SuwaManga:
    id: int
    title: str
    categories: list[str] = field(default_factory=list)
    source: str = ""
    thumbnail_url: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "SuwaManga":
        return cls(int(d["id"]), d.get("title") or "", list(d.get("categories") or []), d.get("source") or "",
                   d.get("thumbnail_url"))


@dataclass
class ActiveDownloads:
    """Manga that still have chapters queued or downloading in Suwayomi."""
    ids: set[int] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)
    chapters: dict[int | str, int] = field(default_factory=dict)

    def contains(self, manga: SuwaManga) -> bool:
        return manga.id in self.ids or normalize_title(manga.title) in self.titles

    def left(self, manga: SuwaManga) -> int:
        return self.chapters.get(manga.id) or self.chapters.get(normalize_title(manga.title), 0)

    @classmethod
    def from_queue(cls, queue: list[dict]) -> "ActiveDownloads":
        result = cls()
        for entry in queue:
            if str(entry.get("state") or "").upper() not in {"QUEUED", "DOWNLOADING"}:
                continue
            manga = entry.get("manga") or {}
            if manga.get("id") is not None:
                key: int | str = int(manga["id"])
                result.ids.add(key)
            else:
                key = normalize_title(manga.get("title") or "")
            if manga.get("title"):
                result.titles.add(normalize_title(manga["title"]))
            result.chapters[key] = result.chapters.get(key, 0) + 1
        return result


@dataclass
class KSeries:
    id: int
    name: str
    library_id: int
    cover_locked: bool
    folder_path: str = ""
    original_name: str = ""
    localized_name: str = ""

    @property
    def folder_name(self) -> str:
        """Last path component of the series folder (works for Windows and POSIX paths)."""
        path = (self.folder_path or "").rstrip("\\/")
        if not path:
            return ""
        return ntpath.basename(path) if "\\" in path else posixpath.basename(path)

    @classmethod
    def from_dto(cls, dto: dict) -> "KSeries":
        return cls(id=int(dto["id"]), name=dto.get("name") or "", library_id=int(dto.get("libraryId") or 0),
                   cover_locked=bool(dto.get("coverImageLocked")),
                   folder_path=dto.get("folderPath") or dto.get("lowestFolderPath") or "",
                   original_name=dto.get("originalName") or "", localized_name=dto.get("localizedName") or "")


class SuwayomiIndex:
    def __init__(self, mangas: list[SuwaManga]):
        self.mangas = mangas
        self.by_id = {m.id: m for m in mangas}
        self._exact: dict[str, list[SuwaManga]] = {}
        self._loose: dict[str, list[SuwaManga]] = {}
        self._stripped: dict[str, list[SuwaManga]] = {}
        for m in mangas:
            self._exact.setdefault(m.title.casefold(), []).append(m)
            self._loose.setdefault(normalize_title(m.title), []).append(m)
            self._stripped.setdefault(stripped_title(m.title), []).append(m)

    def match(self, *titles: str | None, source: str | None = None) -> tuple[SuwaManga | None, str]:
        """(manga, how) with how in exact/loose/stripped/none. exact and loose prefer a hit from `source` when a
        title exists more than once; stripped (decorations removed) is only accepted when unambiguous."""
        for how, table, key_fn in (("exact", self._exact, str.casefold), ("loose", self._loose, normalize_title)):
            for title in titles:
                if not title:
                    continue
                hits = table.get(key_fn(title), [])
                if not hits:
                    continue
                if len(hits) > 1 and source:
                    same = [h for h in hits if normalize_title(h.source) == normalize_title(source)]
                    if same:
                        return same[0], how
                return hits[0], how
        for title in titles:
            hits = self._stripped.get(stripped_title(title), []) if title else []
            if len(hits) == 1:
                return hits[0], "stripped"
        return None, "none"

    def find(self, *titles: str | None, source: str | None = None) -> SuwaManga | None:
        return self.match(*titles, source=source)[0]


class KavitaIndex:
    def __init__(self, series: list[KSeries]):
        self.series = series

    def find(self, library_id: int, *titles: str | None, folder_name: str | None = None) -> KSeries | None:
        """Exact name, loose name, folder name, then decoration-stripped name (only if unambiguous)."""
        candidates = [s for s in self.series if s.library_id == library_id]
        wanted_exact = {t.casefold() for t in titles if t}
        wanted_loose = {normalize_title(t) for t in titles if t} - {""}

        def names(s: KSeries) -> list[str]:
            return [n for n in (s.name, s.original_name, s.localized_name) if n]

        for s in candidates:
            if {n.casefold() for n in names(s)} & wanted_exact:
                return s
        for s in candidates:
            if {normalize_title(n) for n in names(s)} & wanted_loose:
                return s
        if folder_name:
            key = normalize_title(folder_name)
            for s in candidates:
                if key and normalize_title(s.folder_name) == key:
                    return s
        wanted_stripped = {stripped_title(t) for t in [*titles, folder_name] if t} - {""}
        hits = [s for s in candidates
                if {stripped_title(n) for n in [*names(s), s.folder_name] if n} & wanted_stripped]
        return hits[0] if len(hits) == 1 else None
