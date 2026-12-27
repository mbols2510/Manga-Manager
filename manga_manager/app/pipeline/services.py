"""Service functions behind the dashboard actions: undo last move, re-run a chapter, move chapters into an alias
series, preview preferred-source replacements."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import func, select

from ..models import Library, Update
from . import preferred, progress
from .aliases import load_alias_book
from .comicinfo import chapter_label, chapter_sort_key, normalize_title, set_series_name
from .engine import Pipeline, _existing_chapters
from .matching import KavitaIndex, KSeries
from .moves import atomic_move

log = logging.getLogger(__name__)


class ServiceError(Exception):
    pass


def _restore(trash_path: Path, target: Path) -> None:
    atomic_move(trash_path, target)


def _settle_folder(folder: Path) -> None:
    """A recreated download folder gets a fresh mtime; give it its newest file's, so the next run does not wait
    settle_seconds for a download that finished long ago."""
    try:
        newest = max((f.stat().st_mtime for f in folder.iterdir()), default=None)
        if newest is not None:
            os.utime(folder, (newest, newest))
    except OSError:
        pass


async def undo_update(p: Pipeline, update_id: int, *, chapters: list[str] | None = None, scan: bool = True,
                      force: bool = False) -> dict:
    """Put the files of an update back where they came from: new chapters return to the download folder, files that
    were overwritten or replaced are restored from the trash. `chapters` limits it to some chapter labels.
    A file that changed since the move (size differs) is left alone unless force. Idempotent; mtimes are kept, so
    the next run treats the restored downloads as settled."""
    row = await p.store.get_update(update_id)
    if row is None:
        raise ServiceError(f"update {update_id} does not exist")
    if row.status != "active":
        raise ServiceError(f"update {update_id} was already undone")
    if not row.moves:
        raise ServiceError("this update has no recorded moves (it was created before undo existed)")
    wanted = set(chapters) if chapters else None
    entries = [m for m in row.moves if wanted is None or m.get("label") in wanted]
    if not entries:
        raise ServiceError("none of the chapters belong to this update")
    done, restored, errors, left = 0, 0, [], []

    # 1. new files go back to the download folder, backups of overwritten files go back into the library
    for m in (e for e in entries if e["kind"] == "move"):
        src, dst = Path(m["src"]), Path(m["dst"])
        if not dst.exists():
            if src.exists():
                done += 1          # already back (a repeated undo)
                if m.get("trash_id"):   # an earlier attempt may have failed between the two steps below
                    item = await p.store.get_trash(m["trash_id"])
                    if item and not item.restored_at and Path(item.trash_path).exists():
                        try:
                            await asyncio.to_thread(_restore, Path(item.trash_path), dst)
                            await p.store.mark_restored(item.id)
                            restored += 1
                        except Exception as exc:  # noqa: BLE001
                            errors.append(f"{dst.name}: {exc}")
                            left.append(m)
            else:
                errors.append(f"{dst.name}: not in the library any more")
                left.append(m)
            continue
        if not force and dst.stat().st_size != m["size"]:
            errors.append(f"{dst.name}: changed since it was moved (use force to undo anyway)")
            left.append(m)
            continue
        try:
            await asyncio.to_thread(atomic_move, dst, src)
            done += 1
            if m.get("trash_id"):
                item = await p.store.get_trash(m["trash_id"])
                if item and Path(item.trash_path).exists():
                    await asyncio.to_thread(_restore, Path(item.trash_path), dst)
                    await p.store.mark_restored(item.id)
                    restored += 1
                else:
                    errors.append(f"{dst.name}: the file it overwrote is no longer in the trash")
            await p.store.forget_sources(str(dst.parent), [dst.name])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{dst.name}: {exc}")
            left.append(m)

    # 2. files the move put in the trash (replaced old chapters, redundant incoming files)
    for m in (e for e in entries if e["kind"] == "trash"):
        item = await p.store.get_trash(m["trash_id"])
        target = Path(m["src"]) if m.get("src") else Path(m["dst"])
        if item is None or item.restored_at or not Path(item.trash_path).exists():
            if target.exists():
                restored += 1      # already restored
            else:
                errors.append(f"{target.name}: no longer in the trash")
                left.append(m)
            continue
        try:
            await asyncio.to_thread(_restore, Path(item.trash_path), target)
            await p.store.mark_restored(item.id)
            restored += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target.name}: {exc}")
            left.append(m)

    for folder in {Path(m["src"]).parent for m in entries if m.get("src")}:
        await asyncio.to_thread(_settle_folder, folder)

    # 3. bookkeeping
    remaining = [m for m in row.moves if m not in entries] + left
    async with p.store.sm() as s, s.begin():
        u = await s.get(Update, update_id)
        u.moves = remaining
        u.chapters = sorted({m["label"] for m in remaining if m.get("label")}, key=chapter_sort_key)
        if not remaining:
            u.status = "undone"
    if row.is_new and not remaining:
        try:
            Path(row.destination).rmdir()          # an empty folder would only confuse Kavita
        except OSError:
            pass
    out = {"undone": done, "restored": restored, "errors": errors, "scan": None}
    if scan and (done or restored):
        out["scan"] = await _scan_after(p, row)
    return out


async def _scan_after(p: Pipeline, row: Update) -> str:
    async with p.store.sm() as s:
        lib = await s.get(Library, row.library_id) if row.library_id else None
    if lib is None or lib.kavita_library_id is None:
        return "no library to scan"
    try:
        if row.kavita_series_id:
            await p.d.kavita.scan_series(lib.kavita_library_id, row.kavita_series_id)
            return f"series {row.kavita_series_id}"
        await p.d.kavita.scan_library(lib.kavita_library_id)
        return f"library {lib.kavita_library_id}"
    except Exception as exc:  # noqa: BLE001
        return f"scan failed: {exc}"


async def rerun_update(p: Pipeline, update_id: int, *, chapters: list[str] | None = None,
                       trigger: Callable[[], None] | None = None, force: bool = False) -> dict:
    """Re-run a chapter (or a whole update): undo it, then start a pipeline run that picks the restored downloads up
    again. `trigger` starts the run in the background (the job runner's pipeline job)."""
    out = await undo_update(p, update_id, chapters=chapters, scan=False, force=force)
    row = await p.store.get_update(update_id)
    if out["undone"] and row.suwayomi_id is not None:
        await p.approvals.approve(row.suwayomi_id)     # asked for by hand: a new series must not wait again
    p.scanner.reset_skips()
    if trigger and out["undone"]:
        trigger()
    out["rerun"] = bool(trigger and out["undone"])
    return out


async def preview_preferred(p: Pipeline, suwayomi_title: str) -> dict:
    """What the preferred-source rules would do with the downloads of this title waiting in Suwayomi's folder."""
    cfg = await p._config()
    rc = await p._load_indexes(cfg)
    rank = rc.book.source_rank(suwayomi_title)
    out = {"rank": rank, "rank_label": preferred.RANK_LABELS.get(rank, "Normal"), "folders": [], "message": ""}
    if not rank:
        out["message"] = "This title isn't marked as official or uncensored, so nothing is replaced."
        return out
    scan = await asyncio.to_thread(p.scanner.scan, True)
    wanted = normalize_title(suwayomi_title)
    for folder in [*scan.ready, *scan.waiting]:
        if normalize_title(folder.name) != wanted:
            continue
        d = await p.decide(_all_ready(folder), rc, preview=True)
        if d.plan is not None:
            out["folders"].append({"folder": folder.name, "files": len(d.chapters), **d.plan.summary()})
    if not out["folders"]:
        out["message"] = ("No downloaded chapters of this title are waiting in Suwayomi's folder right now. "
                          f"New {preferred.RANK_LABELS[rank].lower()} chapters will replace the same chapter from a normal source.")
    else:
        n = sum(f["replace"] for f in out["folders"])
        out["message"] = f"{n} existing file(s) would be replaced; the old ones go to the trash."
    return out


def _all_ready(folder):
    """A copy of the folder whose files all count as settled (previews ignore the settle time)."""
    from dataclasses import replace
    return replace(folder, files=[(n, 0.0) for n, _ in folder.files])


async def reprocess_alias(p: Pipeline, suwayomi_title: str, apply: bool = False) -> dict:
    """Move chapters that were filed under a Suwayomi name into the Kavita series its alias points to.

    When Suwayomi renames a series its chapters can end up in a folder of their own, which Kavita shows as a second
    series. With apply=False nothing changes: the result only lists what would move."""
    cfg = await p._config()
    book = await load_alias_book(p.d.sessionmaker, cfg)
    kav_name = book.kavita_name_for(suwayomi_title)
    out = {"applied": False, "moves": [], "message": ""}
    if book.alias_pending(suwayomi_title):
        out["message"] = f"“{suwayomi_title}” is still waiting for its Kavita source. Set it first."
        return out
    if not kav_name:
        out["message"] = f"There is no alias for “{suwayomi_title}”."
        return out
    index = KavitaIndex([KSeries.from_dto(x) for x in await p.d.kavita.all_series()])
    library = series = None
    for lib in cfg.libraries:
        if lib.type != "manga" or lib.kavita_library_id is None:
            continue
        series = index.find(lib.kavita_library_id, kav_name)
        if series and series.folder_name:
            library = lib
            break
    if library is None:
        out["message"] = (f"“{kav_name}” isn't in Kavita yet, so there is nothing to move the chapters into. "
                          "Scan the library in Kavita first, or rename the folder.")
        return out

    async with p.store.sm() as s:
        rows = list((await s.execute(select(Update).where(
            func.lower(Update.title).in_([suwayomi_title.casefold(), kav_name.casefold()]),
            Update.status == "active"))).scalars())
    target = library.path / series.folder_name
    wanted = normalize_title(suwayomi_title)
    sources: dict[Path, list[int]] = {}
    for r in rows:
        if r.destination:
            sources.setdefault(Path(r.destination), []).append(r.id)
    if library.path.is_dir() and wanted:
        for d in library.path.iterdir():
            if d.is_dir() and normalize_title(d.name) == wanted:
                sources.setdefault(d, [])
    rank = book.source_rank(suwayomi_title)
    moved_total = 0
    for source, ids in sorted(sources.items()):
        if source == target or library.path not in source.parents:
            continue
        files = sorted(f for f in source.iterdir()
                       if f.is_file() and f.suffix.lower() in cfg.extensions) if source.is_dir() else []
        labels = {f: await asyncio.to_thread(chapter_label, f) for f in files}
        replaced, _ = await asyncio.to_thread(_existing_chapters, cfg.extensions, labels, target)
        ranks = await p.store.source_ranks(str(target))
        plan = await asyncio.to_thread(
            preferred.make_plan, enabled=cfg.src_enabled, extensions=cfg.extensions, min_page_pct=cfg.src_min_page_pct,
            ranks=ranks, labels=labels, destination=target, rank=rank)
        replaced = sorted({*replaced, *plan.replaced_labels}, key=chapter_sort_key)
        if files or ids:
            out["moves"].append({"from": source.name, "to": target.name, "files": len(files), "replaced": len(replaced)})
        if not apply:
            continue
        keep = [f for f in files if f not in plan.dropped]
        if keep or plan.drop:
            if keep:
                landed, _moves, _errs = await p.land(
                    cfg=cfg, library=library, dest=target, existing=series, series_name=series.name, files=keep,
                    labels={f: labels[f] for f in keep}, plan=plan, rank=rank, suwayomi_id=None, run_id=None,
                    align_to=series.name if cfg.align_series_name else None)
                moved_total += len(landed)
            else:
                await p.trash_drops(plan, target, series.id, series.name, library)
        if source.is_dir() and not any(f.suffix.lower() in cfg.extensions for f in source.iterdir()):
            for cover in source.glob(f"{cfg.covers_file_name.rsplit('.', 1)[0]}.*"):   # Move Manga's cover file
                if all(f == cover for f in source.iterdir()):
                    cover.unlink(missing_ok=True)
            await asyncio.to_thread(p._cleanup_empty, source)
        async with p.store.sm() as s, s.begin():
            for uid in ids:
                u = await s.get(Update, uid)
                u.title, u.destination, u.kavita_series_id = book.display_title(suwayomi_title, series.name), \
                    str(target), series.id
    moved = sum(m["files"] for m in out["moves"])
    if not out["moves"]:
        out["message"] = f"Nothing to move: no other folder holds chapters of “{suwayomi_title}”."
    elif apply:
        out["applied"] = True
        out["message"] = f"Moved {moved} chapter file(s) into “{series.name}”."
        if moved_total:
            try:
                await p.d.kavita.scan_library(library.kavita_library_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("Kavita scan after reprocessing %r failed: %s", suwayomi_title, exc)
                out["message"] += " The Kavita scan failed, so scan the library there."
    else:
        out["message"] = f"{moved} chapter file(s) would move into “{series.name}”."
    return out
