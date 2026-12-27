"""One pipeline run: ready download folders -> Kavita libraries, scans queued, updates + notifications recorded.

Structure (ported from 3.x `Pipeline.run`, section 4 of docs/functions-and-workflows.md):

  scan (scandir fast path) -> [idle? return, no API call] -> load indexes -> alias sync
  -> decide per folder (pure, also used by preview) -> apply (atomic moves, trash, DB) -> queue scans
  -> hand the slow part (new-series link, read progress, covers) to the follow-up job.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..runner import CURRENT_RUN, TRIGGER
from ..settings_store import SettingsStore
from . import preferred, progress
from .aliases import AliasBook, load_alias_book, sync_aliases
from .approvals import Approvals
from ..tools.covers import file_source, load_links
from .comicinfo import (chapter_key, chapter_label, chapter_label_fast, chapter_sort_key, read_comicinfo,
                        set_series_name)
from .config import LibraryRule, PipelineConfig, load_config
from .covers import CoverStore
from .matching import ActiveDownloads, KavitaIndex, KSeries, SuwaManga, SuwayomiIndex
from .mounts import warn_layout
from .moves import MoveStats, atomic_move, to_trash
from .notify import OutboxService
from .scanner import DownloadScanner, FolderInfo
from .scans import ScanCoordinator
from .store import PipelineStore

log = logging.getLogger(__name__)


@dataclass
class Hooks:
    """Extension points for the Workflow tab (phase 5). All optional."""
    skip_category: Callable[[SuwaManga, LibraryRule], Awaitable[bool]] | None = None
    after_move: Callable[["Processed"], Awaitable[None]] | None = None
    after_run: Callable[[dict], Awaitable[None]] | None = None
    after_scans: Callable[[list["Processed"]], Awaitable[None]] | None = None   # scans queued; Media Issues watch


@dataclass
class Deps:
    sessionmaker: object
    kavita: object
    suwayomi: object
    settings: SettingsStore
    outbox: OutboxService
    data_dir: Path
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    on_followup: Callable[[], None] | None = None      # called when the follow-up job has work
    on_outbox: Callable[[], None] | None = None


@dataclass
class Decision:
    folder: FolderInfo
    action: str                      # move | drop | skip | wait | hold
    reason: str = ""
    title: str = ""
    manga: SuwaManga | None = None
    library: LibraryRule | None = None
    files: list[Path] = field(default_factory=list)
    labels: dict[Path, str] = field(default_factory=dict)
    chapters: list[str] = field(default_factory=list)
    destination: Path | None = None
    existing: KSeries | None = None
    replaced: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    display_title: str = ""
    plan: preferred.Plan | None = None
    rank: int = 0

    @property
    def is_new(self) -> bool:
        return self.existing is None

    def describe(self) -> dict:
        return {"folder": self.folder.name, "source": self.folder.source, "action": self.action, "reason": self.reason,
                "title": self.display_title or self.title, "library": self.library.name if self.library else None,
                "destination": str(self.destination) if self.destination else None,
                "new_series": self.is_new if self.action in ("move", "drop", "hold") else None,
                "files": [f.name for f in self.files], "chapters": self.chapters, "replaced": self.replaced,
                "duplicates": self.duplicates, "plan": self.plan.summary() if self.plan else None}


@dataclass
class Processed:
    title: str
    manga: SuwaManga
    library: LibraryRule
    chapters: list[str]
    destination: Path
    is_new: bool
    kavita_series: KSeries | None
    replaced: list[str]
    duplicates: list[str]
    display_title: str
    plan: preferred.Plan | None
    rank: int
    update_id: int | None = None
    moves: list[dict] = field(default_factory=list)
    stats: MoveStats | None = None


@dataclass
class RunCtx:
    cfg: PipelineConfig
    book: AliasBook
    suwa: SuwayomiIndex
    kavita: KavitaIndex
    downloading: ActiveDownloads | None


def _has_chapter(extensions, folder: Path) -> bool:
    """Blocking."""
    return folder.is_dir() and any(f.suffix.lower() in extensions and f.is_file() for f in folder.iterdir())


def _existing_chapters(extensions, labels: dict[Path, str], destination: Path) -> tuple[list[str], list[str]]:
    """Chapters of this batch that Kavita already has, as (replaced, duplicates). Blocking.

    replaced: a file with the same name is already there and gets overwritten. duplicates: Kavita has that chapter
    number under another file name; both files are kept. A chapter that is both counts as replaced."""
    if not destination.is_dir():
        return [], []
    incoming = {f.name for f in labels}
    names, keys = set(), set()
    for f in destination.iterdir():
        if f.is_file() and f.suffix.lower() in extensions:
            names.add(f.name)
            if f.name not in incoming:
                keys.add(chapter_key(chapter_label_fast(f)))
    replaced = {label for f, label in labels.items() if f.name in names}
    duplicates = {label for f, label in labels.items() if label not in replaced and chapter_key(label) in keys}
    return sorted(replaced, key=chapter_sort_key), sorted(duplicates, key=chapter_sort_key)


class Pipeline:
    def __init__(self, deps: Deps, hooks: Hooks | None = None):
        self.d = deps
        self.hooks = hooks or Hooks()
        self.store = PipelineStore(deps.sessionmaker)
        self.approvals = Approvals(deps.sessionmaker)
        self.scanner = DownloadScanner(Path("/nonexistent"), (".cbz",), 120, True)
        self.last_housekeeping: float | None = None
        self.covers_due = False
        self.progress: dict | None = None   # {stage, done, total, current} while a run is filing manga

    # ------------------------------------------------------------------ context
    async def _config(self) -> PipelineConfig:
        cfg = await load_config(self.d.settings, self.d.sessionmaker, self.d.data_dir)
        self.scanner.configure(cfg.downloads, cfg.extensions, cfg.settle_seconds, cfg.wait_for_whole_manga,
                               cfg.skip_recheck_seconds)
        return cfg

    async def _load_indexes(self, cfg: PipelineConfig) -> RunCtx:
        suwa = SuwayomiIndex([SuwaManga.from_dict(d) for d in await self.d.suwayomi.library()])
        kavita = KavitaIndex([KSeries.from_dto(d) for d in await self.d.kavita.all_series()])
        downloading = None
        if cfg.wait_for_whole_manga and cfg.check_download_queue:
            try:
                downloading = ActiveDownloads.from_queue(await self.d.suwayomi.download_queue())
            except Exception as exc:  # noqa: BLE001 - fall back to the folder timer alone
                log.warning("Could not read Suwayomi's download queue (%s); relying on the folder timer", exc)
        return RunCtx(cfg, await load_alias_book(self.d.sessionmaker, cfg), suwa, kavita, downloading)

    # ------------------------------------------------------------------ run
    async def run(self, *, dry_run: bool = False) -> dict:
        try:
            return await self._run(dry_run=dry_run)
        finally:
            if not dry_run:
                self.progress = None

    async def _run(self, *, dry_run: bool) -> dict:
        if TRIGGER.get() == "manual":
            self.scanner.reset_skips()          # "Check for downloads": look at everything again
        cfg = await self._config()
        scan = await asyncio.to_thread(self.scanner.scan, dry_run)
        waiting = [f.name for f in scan.waiting]
        if scan.ready and not dry_run:
            await asyncio.to_thread(warn_layout, cfg.downloads, [(l.name, l.path) for l in cfg.libraries])
        if scan.idle and not dry_run:
            # Fast path: nothing finished -> no Suwayomi or Kavita call at all.
            return {"idle": True, "message": f"idle: {scan.folders_seen} folder(s), none ready"
                    + (f", {len(waiting)} still downloading" if waiting else ""),
                    "moved": 0, "waiting": waiting, "api_calls": 0, "cache_hits": scan.cache_hits}
        rc = await self._load_indexes(cfg)
        if dry_run:
            return await self.preview(rc=rc, scan=scan)
        run_id = CURRENT_RUN.get()
        out = {"moved": 0, "new": 0, "skipped": [], "waiting": waiting, "errors": [], "scans": [], "chapters": 0}
        try:
            added = await sync_aliases(self.d.sessionmaker, cfg, rc.suwa.mangas)
            if added:
                rc.book = await load_alias_book(self.d.sessionmaker, cfg)
        except Exception as exc:  # noqa: BLE001 - never stop a run over this
            log.warning("Could not sync the official aliases: %s", exc)
        removed = await self.store.prune_updates(cfg.keep_days)
        if removed:
            log.info("Removed %d dashboard update(s) older than %d days", removed, cfg.keep_days)

        processed: list[Processed] = []
        run_started = time.monotonic()
        for done, folder in enumerate(scan.ready):
            self.progress = {"stage": "Sorting", "done": done, "total": len(scan.ready), "current": folder.name}
            try:
                d = await self.decide(folder, rc)
                if d.action in ("move", "drop"):
                    await self.approvals.forget(d.manga.id)
                if d.action == "drop":
                    await self.drop_all(d)
                    out["skipped"].append(d.reason)
                elif d.action == "move":
                    item = await self.apply(d, rc, run_id)
                    if item:
                        processed.append(item)
                        if self.hooks.after_move:
                            await self.hooks.after_move(item)
                elif d.action == "wait":
                    out["waiting"].append(d.title or folder.name)
                elif d.action == "hold" and (await load_alias_book(self.d.sessionmaker, rc.cfg)).kavita_name_for(d.title):
                    out["waiting"].append(d.title)     # aliased while this run was going: the next one files it
                elif d.action == "hold":
                    await self.approvals.hold({
                        "id": d.manga.id, "title": d.title, "source": d.manga.source or folder.source,
                        "library": d.library.name, "kavita_library_id": d.library.kavita_library_id,
                        "chapters": len(d.chapters), "folder": str(folder.path)})
                    out["skipped"].append(d.reason)
                    # approved while this run was looking at it: leave it for the run the approval asked for
                    if not await self.approvals.approved(d.manga.id):
                        self.scanner.mark_skipped(folder)
                else:
                    out["skipped"].append(d.reason)
                    self.scanner.mark_skipped(folder)
            except Exception as exc:  # noqa: BLE001 - one manga never stops the run
                log.exception("Failed to process %s", folder.path)
                out["errors"].append(f"{folder.name}: {exc}")
        out["moved"] = len(processed)
        out["new"] = sum(p.is_new for p in processed)
        out["chapters"] = sum(len(p.chapters) for p in processed)
        out["titles"] = [p.display_title for p in processed]
        moved_seconds = time.monotonic() - run_started
        scan_wait = 0.0
        if processed:
            t0 = time.monotonic()
            self.progress = {"stage": "Kavita scan", "done": len(scan.ready), "total": len(scan.ready), "current": ""}
            out["scans"] = await self._scans(processed, rc)
            scan_wait = time.monotonic() - t0
            if self.hooks.after_scans:
                try:
                    await self.hooks.after_scans(processed)
                except Exception:  # noqa: BLE001 - a side job never stops the run
                    log.exception("after_scans hook failed")
            self.covers_due = True
            if self.d.on_followup:
                self.d.on_followup()
            if self.d.on_outbox:
                self.d.on_outbox()
        totals = MoveStats()
        for p in processed:
            if p.stats:
                totals.merge(p.stats)
        if processed:
            out["timings"] = {**totals.as_dict(), "decide_and_move_seconds": round(moved_seconds, 2),
                              "scan_wait_seconds": round(scan_wait, 2)}
            log.info("Run timings: %s; decide+move %.1fs; Kavita scan wait %.1fs", totals.describe(), moved_seconds,
                     scan_wait)
        out["message"] = (f"{len(processed)} manga moved ({out['new']} new), {len(out['skipped'])} skipped, "
                          f"{len(out['waiting'])} waiting, {len(out['errors'])} error(s)"
                          + (f"; moving {totals.wall_seconds:.0f}s ({totals.copy_mb_s:.0f} MB/s per stream)"
                             if totals.copy_mb_s else ""))
        if self.hooks.after_run:
            await self.hooks.after_run(out)
        return out

    # ------------------------------------------------------------------ preview (simulate next run)
    async def preview(self, *, rc: RunCtx | None = None, scan=None) -> dict:
        """What the next run would do, and why, without changing anything (no move, DB write, scan, upload)."""
        cfg = rc.cfg if rc else await self._config()
        scan = scan or await asyncio.to_thread(self.scanner.scan, True)
        rc = rc or await self._load_indexes(cfg)
        items = [d.describe() for d in [await self.decide(f, rc, preview=True) for f in scan.ready]]
        for f in scan.waiting:
            items.append({"folder": f.name, "source": f.source, "action": "wait",
                          "reason": f"still downloading (changed less than {cfg.settle_seconds}s ago)",
                          "title": f.name, "library": None, "destination": None, "new_series": None,
                          "files": [n for n, _ in f.files], "chapters": [], "replaced": [], "duplicates": [],
                          "plan": None})
        moves = [i for i in items if i["action"] == "move"]
        return {"dry_run": True, "items": items, "would_move": len(moves),
                "would_skip": len([i for i in items if i["action"] in ("skip", "drop")]),
                "waiting": len([i for i in items if i["action"] in ("wait", "hold")]),
                "idle": not moves, "scans": self._preview_scans(items, rc),
                "message": f"{len(moves)} would be moved"}

    def _preview_scans(self, items: list[dict], rc: RunCtx) -> list[str]:
        coord = self._coordinator(rc, dry_run=True)
        for i in items:
            if i["action"] != "move":
                continue
            lib = next((l for l in rc.cfg.libraries if l.name == i["library"]), None)
            if lib is None:
                continue
            if i["new_series"]:
                coord.request_library(lib.kavita_library_id, "new series")
            else:
                s = rc.kavita.find(lib.kavita_library_id, i["title"], folder_name=Path(i["destination"]).name)
                if s:
                    coord.request_series(s.library_id, s.id, i["title"], own_scan=bool(i["replaced"]))
        return coord.planned()

    # ------------------------------------------------------------------ decide
    async def decide(self, folder: FolderInfo, rc: RunCtx, *, preview: bool = False) -> Decision:
        cfg, book = rc.cfg, rc.book
        files = self.scanner.ready_names(folder)
        d = Decision(folder, "skip", title=folder.name)
        if not files:
            d.action, d.reason = "skip", f"{folder.name}: no finished chapter yet"
            return d
        info = await asyncio.to_thread(read_comicinfo, files[0])
        suwa = rc.suwa.find(info.series, folder.name, source=folder.source)
        if suwa is None:
            d.reason = f"{folder.name}: not found in the Suwayomi library (ComicInfo series: {info.series!r})"
            log.warning(d.reason)
            return d
        d.title, d.manga = suwa.title, suwa
        if book.alias_pending(suwa.title):
            d.reason = f"{suwa.title}: waiting for its Kavita source (set it under Aliases), nothing moved"
            return d
        if rc.downloading is not None and rc.downloading.contains(suwa):
            left = rc.downloading.left(suwa)
            d.action, d.reason = "wait", f"{suwa.title}: Suwayomi still has {left or 'some'} chapter(s) queued or downloading"
            return d
        library = cfg.library_for_category(suwa.categories)
        if library is None:
            d.reason = f"{suwa.title}: categories {suwa.categories or '[none]'} don't match any library"
            log.warning(d.reason)
            return d
        d.library = library
        if self.hooks.skip_category and await self.hooks.skip_category(suwa, library):
            d.reason = f"{suwa.title}: category {library.label} is skipped by a workflow step, nothing moved"
            return d

        alias = book.kavita_name_for(suwa.title)
        # The alias goes first, on its own: a series left under the Suwayomi title (imported before the alias was
        # saved) must not win over it.
        existing = rc.kavita.find(library.kavita_library_id, alias) if alias else None
        existing = existing or rc.kavita.find(library.kavita_library_id, *filter(None, [suwa.title, info.series]),
                                              folder_name=folder.name)
        # Reuse the folder Kavita already knows, so a series never ends up split over two folders.
        dest_name = existing.folder_name if existing and existing.folder_name else folder.name
        d.existing, d.destination = existing, library.path / dest_name
        d.display_title = book.display_title(suwa.title, existing.name if existing else None)
        d.rank = book.source_rank(suwa.title)
        d.labels = {f: await asyncio.to_thread(chapter_label, f) for f in files}
        d.files = files
        d.chapters = sorted(set(d.labels.values()), key=chapter_sort_key)
        d.replaced, d.duplicates = await asyncio.to_thread(_existing_chapters, cfg.extensions, d.labels, d.destination)
        ranks = await self.store.source_ranks(str(d.destination))
        d.plan = await asyncio.to_thread(
            preferred.make_plan, enabled=cfg.src_enabled, extensions=cfg.extensions,
            min_page_pct=cfg.src_min_page_pct, ranks=ranks, labels=d.labels, destination=d.destination, rank=d.rank)
        for label in d.plan.replaced_labels:
            d.duplicates = [x for x in d.duplicates if x != label]
            if label not in d.replaced:
                d.replaced = sorted([*d.replaced, label], key=chapter_sort_key)
        for label, why in d.plan.flagged:
            log.warning("%s chapter %s: %s", suwa.title, label, why)
        d.action = "move"
        dropped = d.plan.dropped
        if dropped:
            keep = [f for f in files if f not in dropped]
            d.files = keep
            d.labels = {f: d.labels[f] for f in keep}
            d.chapters = sorted(set(d.labels.values()), key=chapter_sort_key)
            if not keep:
                d.action = "drop"
                d.reason = f"{suwa.title}: every chapter already exists from a higher-ranked source, nothing moved"
        if (d.action == "move" and cfg.approve_new and existing is None and not alias
                and not await asyncio.to_thread(_has_chapter, cfg.extensions, d.destination)
                and not await self.approvals.approved(suwa.id)):
            d.action, d.reason = "hold", f"{suwa.title}: new series, waiting for your approval on Updates"
        return d

    # ------------------------------------------------------------------ apply
    async def apply(self, d: Decision, rc: RunCtx, run_id: int | None) -> Processed | None:
        cfg = rc.cfg
        suwa, library, dest, existing = d.manga, d.library, d.destination, d.existing
        stats = MoveStats()
        landed, moves, errors = await self.land(
            cfg=cfg, library=library, dest=dest, existing=existing, series_name=existing.name if existing else d.title,
            files=d.files, labels=d.labels, plan=d.plan, rank=d.rank, suwayomi_id=suwa.id, run_id=run_id,
            align_to=existing.name if existing and cfg.align_series_name else None, stats=stats)
        await asyncio.to_thread(self._cleanup_empty, d.folder.path)
        if cfg.covers_write_file:
            link = (await load_links(self.d.sessionmaker)).get(existing.id) if existing else None
            if (source := file_source(link, suwa.id)) is not None:
                await CoverStore(cfg.thumbnails, self.d.suwayomi).write_cover_file(source, dest, cfg.covers_file_name)

        chapters = sorted({d.labels[f] for f in landed}, key=chapter_sort_key)
        item = Processed(d.title, suwa, library, chapters, dest, d.is_new, existing, d.replaced, d.duplicates,
                         d.display_title, d.plan, d.rank, moves=moves, stats=stats)
        item.update_id = await self.store.add_update(
            run_id=run_id, library_id=library.id, title=d.display_title, media="manga", is_new=item.is_new,
            chapters=chapters, source=suwa.source or d.folder.source, suwayomi_id=suwa.id,
            kavita_series_id=existing.id if existing else None, destination=str(dest), replaced=d.replaced,
            duplicates=d.duplicates, moves=moves)
        await self.d.outbox.enqueue_update(
            title=d.display_title, is_new=item.is_new, category=library.label, chapters=chapters,
            suwayomi_id=suwa.id, replaced=d.replaced, duplicates=d.duplicates, topic=library.notify_topic)
        for e in errors:
            log.warning("%s: %s", d.title, e)
        log.info("%s -> %s (%s, %s, %d chapter(s)); %s", d.title, dest, library.label,
                 "existing" if existing else "new", len(landed), stats.describe())
        return item

    async def drop_all(self, d: Decision) -> None:
        """Every incoming chapter is redundant: trash them (restorable) and clean up the download folder."""
        await self.trash_drops(d.plan, d.destination, d.existing.id if d.existing else None, d.title, d.library)
        await asyncio.to_thread(self._cleanup_empty, d.folder.path)

    async def trash_drops(self, plan: preferred.Plan, dest: Path, series_id, series_name, library) -> list[dict]:
        return [await self._trash(inc, original=dest / inc.name, src=inc, series_id=series_id,
                                  series_name=series_name, library=library, label=label,
                                  reason="lower-ranked source, a better file exists")
                for inc, _old, label in plan.drop]

    async def land(self, *, cfg: PipelineConfig, library: LibraryRule, dest: Path, existing: KSeries | None,
                   series_name: str, files: list[Path], labels: dict[Path, str], plan: preferred.Plan, rank: int,
                   suwayomi_id: int | None, run_id: int | None, align_to: str | None = None,
                   stats: MoveStats | None = None) -> tuple[list[Path], list[dict], list[str]]:
        """Put `files` into `dest`: persist read-progress carries, trash redundant incoming files, move atomically,
        then (only after the new chapters are in place) trash the old files they replace, record source ranks.
        `align_to`: Kavita's series name, written into each file's ComicInfo as it lands (in the same pass as the
        copy when the move crosses mounts). Files are moved by up to `cfg.move_workers` threads at once, network
        shares are latency bound. `stats` (optional) collects timings.
        Returns (landed files, move records for undo, per-file errors). Raises when nothing could be moved."""
        series_id = existing.id if existing else None
        moves: list[dict] = []
        errors: list[str] = []

        # 1. read progress to carry, persisted before anything moves (survives a crash between move and restore)
        entries: list[dict] = []
        if existing is not None:
            replacing = [(old.name, inc.name) for inc, old, _ in plan.replace if old.exists()]
            if replacing:
                entries += await progress.snapshot(self.d.kavita, existing.id, replacing)
            same = await asyncio.to_thread(
                lambda: {f.name: preferred.count_pages(f) for f in files if (dest / f.name).is_file()})
            if same:
                snap = await progress.snapshot(self.d.kavita, existing.id, [(n, n) for n in same])
                for e in snap:
                    e["overwrite"] = True
                entries += [e for e in snap if not (e["old_pages"] and same.get(e["new_name"]) == e["old_pages"])]
        if entries:
            await self.store.add_carry(run_id=run_id, library_id=library.kavita_library_id, series_id=existing.id,
                                       series_name=existing.name, entries=entries)

        # 2. files that a better source makes redundant go to the trash (nothing of the library changes)
        moves += await self.trash_drops(plan, dest, series_id, series_name, library)

        # 3. atomic moves: copy/rename to a temp name in the destination, then os.replace
        stats = stats if stats is not None else MoveStats()
        started = time.monotonic()
        gate = asyncio.Semaphore(max(1, cfg.move_workers))

        async def one(f: Path):
            backups: list[tuple[Path, int]] = []

            def backup(target: Path) -> None:
                backups.append(to_trash(target, cfg.data_dir, copy=True))

            async with gate:
                try:
                    res = await asyncio.to_thread(atomic_move, f, dest / f.name, backup, align_to)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Could not move %s", f)
                    return f, None, None, f"{f.name}: {exc}"
            entry = {"kind": "move", "label": labels[f], "src": str(f), "dst": str(res.dst), "size": res.size,
                     "trash_id": None}
            if backups:
                path, size = backups[0]
                entry["trash_id"] = await self.store.add_trash(
                    original=res.dst, trash_path=path, size=size, series_id=series_id, series_name=series_name,
                    library_id=library.kavita_library_id, reason="overwritten by a re-download")
            return f, res, entry, None

        landed: list[Path] = []
        for f, res, entry, err in await asyncio.gather(*(one(f) for f in files)):
            if err:
                errors.append(err)
                continue
            landed.append(f)
            stats.add(res)
            moves.append(entry)
        stats.wall_seconds += time.monotonic() - started
        if not landed:
            raise RuntimeError("; ".join(errors) or "nothing could be moved")

        # 4. only now, with the new chapters in place, the replaced old ones leave the library
        gone = []
        for inc, old, label in plan.replace:
            if inc in landed and old.exists():
                moves.append(await self._trash(old, original=old, src=None, series_id=series_id,
                                               series_name=series_name, library=library, label=label,
                                               reason="replaced by a preferred source"))
                gone.append(old.name)
        await self.store.forget_sources(str(dest), gone)
        await self.store.record_sources(str(dest), [(f.name, chapter_key(labels[f]), rank, suwayomi_id)
                                                    for f in landed])
        return landed, moves, errors

    async def _trash(self, source: Path, *, original: Path, src: Path | None, series_id, series_name, library,
                     label: str, reason: str) -> dict:
        path, size = await asyncio.to_thread(to_trash, source, self.d.data_dir, copy=False)
        tid = await self.store.add_trash(original=original, trash_path=path, size=size, series_id=series_id,
                                         series_name=series_name, library_id=library.kavita_library_id, reason=reason)
        return {"kind": "trash", "label": label, "src": str(src) if src else None, "dst": str(original),
                "size": size, "trash_id": tid}

    @staticmethod
    def _cleanup_empty(folder: Path) -> None:
        try:
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError as exc:
            log.debug("Could not remove %s: %s", folder, exc)

    @staticmethod
    def _align_series_name(files: list[Path], destination: Path, kavita_name: str) -> None:
        """New chapters carry the series name Kavita already uses, or they would become a second series."""
        changed = 0
        for f in files:
            changed += set_series_name(destination / f.name, kavita_name)    # reads ComicInfo once, no-op if equal
        if changed:
            log.info("Set series name to %r in %d chapter(s)", kavita_name, changed)

    # ------------------------------------------------------------------ scans
    def _coordinator(self, rc: RunCtx, dry_run: bool = False) -> ScanCoordinator:
        sizes: dict[int, int] = {}
        for s in rc.kavita.series:
            sizes[s.library_id] = sizes.get(s.library_id, 0) + 1
        c = rc.cfg
        return ScanCoordinator(self.d.kavita, sleep=self.d.sleep, scan_delay=c.scan_delay,
                               bulk_enabled=c.scan_bulk_enabled, bulk_threshold=c.scan_bulk_threshold,
                               library_sizes=sizes, poll_interval=c.scan_poll_interval,
                               wait_timeout=c.scan_wait_timeout, dry_run=dry_run)

    async def _scans(self, processed: list[Processed], rc: RunCtx) -> list[str]:
        """Ask Kavita to import the moved chapters, one scan at a time (each waits for Kavita to be free)."""
        coord = self._coordinator(rc)
        for p in processed:
            if p.is_new:
                coord.request_library(p.library.kavita_library_id, "new series")
        for p in processed:
            s = p.kavita_series
            if not p.is_new and s is not None:
                coord.request_series(s.library_id, s.id, p.title, own_scan=bool(p.replaced))
        return await coord.flush()
