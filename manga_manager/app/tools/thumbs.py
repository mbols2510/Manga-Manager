"""Thumbnail cleanup: Suwayomi names a cover file after the manga id (`51988.jpg`). When that id is no longer known to
Suwayomi the file is an orphan. Orphans are MOVED to `<data>/thumb-trash/<batch>/` (restorable, purged after
`thumbs.keep_days`), never deleted outright.

Only files named `<digits>.<image extension>` are ever looked at, so NAS clutter (`@eaDir`, `Thumbs.db`) is ignored.
Safety: nothing happens when Suwayomi returns no ids, when the folder is missing, or when the run would remove more than
`thumbs.max_percent` of the files (a broken answer must not wipe the covers); files younger than an hour are left alone.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..clients.suwayomi import SuwayomiError
from .kv import KV, audit

log = logging.getLogger(__name__)
NAME = re.compile(r"^(\d+)\.(jpe?g|png|webp|gif|bmp|avif)$", re.I)
MIN_AGE_SECONDS = 3600
MIN_GUARD_FILES = 20        # the percentage guard only applies from this many orphans up


def resolve_dir(configured: str, default: Path) -> Path:
    """The thumbnails folder; falls back to a case-insensitive match of the last name (Thumbnails vs thumbnails)."""
    p = Path(configured) if configured else default
    if p.is_dir():
        return p
    try:
        for sibling in p.parent.iterdir():
            if sibling.name.casefold() == p.name.casefold() and sibling.is_dir():
                return sibling
    except OSError:
        pass
    return p


def scan_dir(directory: Path) -> tuple[dict[int, Path], int]:
    """{manga id: file} for the cover files, and how many other entries were ignored."""
    found: dict[int, Path] = {}
    other = 0
    with os.scandir(directory) as it:
        for e in it:
            m = NAME.match(e.name)
            if m and e.is_file():
                found[int(m[1])] = Path(e.path)
            else:
                other += 1
    return found, other


def pick_orphans(files: dict[int, Path], known: set[int], now: float, max_percent: float) -> tuple[list[Path], str | None]:
    """(orphan files, refusal reason or None)."""
    if not known:
        return [], "Suwayomi returned no manga ids; nothing was removed"
    orphans = []
    for i, f in sorted(files.items()):
        if i in known:
            continue
        try:
            if now - f.stat().st_mtime < MIN_AGE_SECONDS:
                continue
        except OSError:
            continue
        orphans.append(f)
    if len(orphans) >= MIN_GUARD_FILES and len(orphans) * 100 > max_percent * len(files):
        return [], (f"{len(orphans)} of {len(files)} files look like orphans, more than the {max_percent:g}% limit "
                    "(thumbs.max_percent); nothing was removed")
    return orphans, None


class ThumbnailCleaner:
    def __init__(self, *, sessionmaker, suwayomi, settings, data_dir, default_dir: Path):
        self.sm, self.suwayomi, self.settings = sessionmaker, suwayomi, settings
        self.data_dir, self.default_dir = Path(data_dir), default_dir
        self.kv = KV(sessionmaker, "thumbs")
        self.lock = asyncio.Lock()
        self.running = False

    @property
    def trash_root(self) -> Path:
        return self.data_dir / "thumb-trash"

    async def result(self, dry: bool = False) -> dict:
        return await self.kv.get("preview" if dry else "result") or {"checked": None, "error": None, "dry": False, "orphans": [], "files": 0,
                                                "ignored": 0, "refused": None, "moved": 0, "batch": None, "dir": None}

    async def batches(self) -> list[dict]:
        return list(await self.kv.get("batches") or [])

    async def run(self, dry: bool = False, actor: str = "system") -> dict:
        if self.lock.locked():
            return {**await self.result(dry), "skipped": True}
        async with self.lock:
            self.running = True
            try:
                result = await self._run(dry, actor)
            except Exception as exc:  # noqa: BLE001
                log.exception("thumbnail cleanup failed")
                result = {**await self.result(dry), "error": str(exc)}
            finally:
                self.running = False
            await self.kv.set("preview" if dry else "result", result)
        return result

    async def _run(self, dry: bool, actor: str) -> dict:
        if not self.suwayomi.configured:
            raise SuwayomiError("Suwayomi is not configured (SUWAYOMI_URL)")
        cfg = await self.settings.all()
        directory = resolve_dir(cfg["paths.suwayomi_thumbnails"], self.default_dir)
        if not await asyncio.to_thread(directory.is_dir):
            raise FileNotFoundError(f"thumbnails folder not found: {directory}")
        files, ignored = await asyncio.to_thread(scan_dir, directory)
        if cfg["thumbs.scope"] == "library":
            known = {m["id"] for m in await self.suwayomi.library()}
        else:
            known = await self.suwayomi.all_manga_ids()
        orphans, refused = pick_orphans(files, known, time.time(), float(cfg["thumbs.max_percent"]))
        out = {"checked": datetime.now(timezone.utc).isoformat(), "error": None, "dry": dry, "files": len(files),
               "ignored": ignored, "refused": refused, "dir": str(directory), "moved": 0, "batch": None,
               "orphans": [{"id": int(f.stem), "name": f.name, "size": f.stat().st_size} for f in orphans
                           if f.exists()]}
        if dry or refused or not orphans:
            return out
        batch = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = self.trash_root / batch
        moved = await asyncio.to_thread(self._move, orphans, dest)
        out.update(moved=len(moved), batch=batch)
        if moved:
            entry = {"batch": batch, "at": out["checked"], "dir": str(directory), "files": [f.name for f in moved],
                     "size": sum(o["size"] for o in out["orphans"]), "restored": False}
            await self.kv.update("batches", lambda b: ([entry] + list(b or []))[:50], default=[])
            await audit(self.sm, actor, "thumbs.cleanup", batch, {"files": len(moved)})
            log.info("Moved %d orphan thumbnail(s) to %s", len(moved), dest)
        return out

    @staticmethod
    def _move(files: list[Path], dest: Path) -> list[Path]:
        dest.mkdir(parents=True, exist_ok=True)
        moved = []
        for f in files:
            try:
                shutil.move(str(f), dest / f.name)
                moved.append(f)
            except OSError:
                log.exception("could not move %s", f)
        return moved

    async def restore(self, batch: str, actor: str = "system") -> dict:
        entries = await self.batches()
        entry = next((b for b in entries if b["batch"] == batch and not b.get("restored")), None)
        if entry is None or not re.fullmatch(r"\d{8}-\d{6}", batch):
            raise ValueError("Unknown or already restored batch")
        src, target = self.trash_root / batch, Path(entry["dir"])

        def do() -> int:
            n = 0
            for name in entry["files"]:
                if NAME.match(name) and (src / name).exists() and not (target / name).exists():
                    shutil.move(str(src / name), target / name)
                    n += 1
            return n

        n = await asyncio.to_thread(do)
        await self.kv.update("batches", lambda b: [{**x, "restored": True} if x["batch"] == batch else x
                                                   for x in (b or [])], default=[])
        await asyncio.to_thread(self._sweep)
        await audit(self.sm, actor, "thumbs.restore", batch, {"files": n})
        return {"restored": n}

    def _sweep(self) -> None:
        if self.trash_root.is_dir():
            for d in self.trash_root.iterdir():
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()

    async def purge_old(self) -> dict:
        days = int(await self.settings.get("thumbs.keep_days") or 0)
        if days <= 0:
            return {"idle": True, "message": "retention is off"}
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        gone = 0
        for b in await self.batches():
            if b.get("purged") or datetime.fromisoformat(b["at"]) > cutoff:
                continue
            d = self.trash_root / b["batch"]
            if re.fullmatch(r"\d{8}-\d{6}", b["batch"]) and d.is_dir():
                await asyncio.to_thread(shutil.rmtree, d, True)
            await self.kv.update("batches", lambda bs, n=b["batch"]: [{**x, "purged": True} if x["batch"] == n else x
                                                                       for x in (bs or [])], default=[])
            gone += 0 if b.get("restored") else 1
        return {"idle": not gone, "message": f"{gone} old thumbnail batch(es) purged", "purged": gone}

    async def due(self) -> bool:
        if not bool(await self.settings.get("thumbs.enabled")):
            return False
        checked = (await self.result()).get("checked")
        if not checked:
            return True
        days = max(1, int(await self.settings.get("thumbs.every_days") or 7))
        return (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds() >= days * 86400
