"""Pipeline configuration: DB settings + the `libraries` table (category rule -> library)."""
from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..models import Library
from ..settings_store import SettingsStore


@dataclass
class LibraryRule:
    id: int
    name: str
    category_rule: str
    kavita_library_id: int | None
    path: Path
    type: str = "manga"
    notify_topic: str | None = None
    intake_path: Path | None = None

    @property
    def label(self) -> str:
        return self.name

    def matches(self, category: str) -> bool:
        return fnmatchcase(category.strip().casefold(), self.category_rule.strip().casefold())

    @property
    def exact(self) -> bool:
        return not any(c in self.category_rule for c in "*?[")


def library_for_category(libraries: list[LibraryRule], categories: list[str]) -> LibraryRule | None:
    """Rule -> library: an exact category name beats a glob; among globs the longest (most specific) wins."""
    best: tuple[tuple[int, int, int], LibraryRule] | None = None
    for lib in libraries:
        if lib.type != "manga" or lib.kavita_library_id is None:
            continue
        for name in categories:
            if lib.matches(name):
                rank = (1 if lib.exact else 0, len(lib.category_rule), -lib.id)
                if best is None or rank > best[0]:
                    best = (rank, lib)
    return best[1] if best else None


@dataclass
class PipelineConfig:
    downloads: Path = Path("/suwayomi/downloads/mangas")
    thumbnails: Path = Path("/suwayomi/downloads/thumbnails")
    data_dir: Path = Path("/data")
    settle_seconds: int = 120
    approve_new: bool = True
    wait_for_whole_manga: bool = True
    check_download_queue: bool = True
    extensions: tuple[str, ...] = (".cbz",)
    official_library: str = "ADULT_OFFICIAL"
    no_official_categories: tuple[str, ...] = ("ADULT", "ADULT_COMPLETE")
    skip_recheck_seconds: int = 3600
    housekeeping_minutes: int = 360
    keep_days: int = 14
    align_series_name: bool = True
    move_workers: int = 4
    new_series_timeout: int = 300
    scan_delay: int = 10
    scan_bulk_enabled: bool = False
    scan_bulk_threshold: int = 5
    scan_poll_interval: int = 15
    scan_wait_timeout: int = 1800
    src_enabled: bool = True
    src_auto_detect: bool = True
    src_min_page_pct: int = 60
    covers_enabled: bool = True
    covers_lock: bool = True
    covers_write_file: bool = False
    covers_file_name: str = "cover.png"
    libraries: list[LibraryRule] = field(default_factory=list)

    def library_for_category(self, categories: list[str]) -> LibraryRule | None:
        return library_for_category(self.libraries, categories)

    def library_by_kavita_id(self, library_id: int) -> LibraryRule | None:
        return next((l for l in self.libraries if l.kavita_library_id == library_id), None)

    def library_by_id(self, library_id: int | None) -> LibraryRule | None:
        return next((l for l in self.libraries if l.id == library_id), None)


_MAP = {  # setting key -> attribute
    "pipeline.approve_new": "approve_new",
    "pipeline.settle_seconds": "settle_seconds", "pipeline.wait_for_whole_manga": "wait_for_whole_manga",
    "pipeline.check_download_queue": "check_download_queue", "pipeline.official_library": "official_library",
    "pipeline.skip_recheck_seconds": "skip_recheck_seconds", "pipeline.housekeeping_minutes": "housekeeping_minutes",
    "pipeline.keep_days": "keep_days", "pipeline.move_workers": "move_workers", "kavita.align_series_name": "align_series_name",
    "kavita.new_series_timeout": "new_series_timeout", "kavita.scan_delay": "scan_delay",
    "kavita.scan_bulk_enabled": "scan_bulk_enabled", "kavita.scan_bulk_threshold": "scan_bulk_threshold",
    "kavita.scan_poll_interval": "scan_poll_interval", "kavita.scan_wait_timeout": "scan_wait_timeout",
    "src.enabled": "src_enabled", "src.auto_detect": "src_auto_detect", "src.min_page_pct": "src_min_page_pct",
    "covers.enabled": "covers_enabled", "covers.lock": "covers_lock", "covers.write_file": "covers_write_file",
    "covers.file_name": "covers_file_name",
}


async def load_config(store: SettingsStore, sessionmaker: async_sessionmaker, data_dir: str | Path) -> PipelineConfig:
    values = await store.all()
    cfg = PipelineConfig(data_dir=Path(data_dir))
    for key, attr in _MAP.items():
        setattr(cfg, attr, values[key])
    if values["paths.suwayomi_downloads"]:
        cfg.downloads = Path(values["paths.suwayomi_downloads"])
    if values["paths.suwayomi_thumbnails"]:
        cfg.thumbnails = Path(values["paths.suwayomi_thumbnails"])
    cfg.extensions = tuple(e.lower() if e.startswith(".") else f".{e.lower()}" for e in values["pipeline.extensions"])
    cfg.no_official_categories = tuple(values["pipeline.no_official_categories"])
    async with sessionmaker() as s:
        rows = (await s.execute(select(Library).where(Library.enabled.is_(True)).order_by(Library.id))).scalars()
        cfg.libraries = [LibraryRule(r.id, r.name, r.category_rule, r.kavita_library_id, Path(r.path), r.type,
                                     r.notify_topic, Path(r.intake_path) if r.intake_path else None)
                           for r in rows]
    return cfg
