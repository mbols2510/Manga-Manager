"""Media Issues: repair CBZ and EPUB files that Kavita cannot read (a CBZ usually has pages with an unsupported image extension).

Two ways in, one repair:

* automatic: after a run moved chapters (`register_moved`, an engine hook) the follow-up of this tool waits for Kavita's
  scans, reads Kavita's "Media Issues" list and repairs every chapter it just moved that is listed there;
* by hand: the Media Issues tab lists the CBZ and EPUB files Kavita has trouble with (Preview) and repairs them (Fix now).

A CBZ repair re-saves every page as PNG (ComicInfo.xml is kept, other files are dropped, see `media_fix.py`). An EPUB repair
applies only the fixes the file needs (mimetype/container, malformed XML, broken references, bad images, see
`media_epub.py`; the Kavita wiki lists the same classes of problem under media errors). Either way the repair keeps the original
in the shared trash (restorable from the Doubles tab) and scans the series again; Kavita 0.9.2 drops the Media Issues entry
of a file it can read again by itself (checked live), so the list is not cleared. Each file is tried once: a chapter that is
still listed after the second scan is reported (log, dashboard, ntfy) and left alone.
"""
from __future__ import annotations

import asyncio
import logging
import os
import posixpath
from datetime import datetime, timezone
from pathlib import Path

from ..pipeline import progress
from ..pipeline.moves import atomic_move, tmp_name, to_trash
from ..pipeline.scans import wait_until_free
from .kv import KV, audit
from .media_epub import repair_epub
from .media_fix import RepairError, repair_cbz

log = logging.getLogger(__name__)

SETTLE_SECONDS = 20          # a file is judged this long after Kavita went idle (its scan result is written by then)
MAX_HISTORY = 50
STALE_PENDING_HOURS = 12     # entries Kavita never settled on (Kavita offline for long) are forgotten
CBZ_SUFFIXES = (".cbz", ".zip")
EPUB_SUFFIX = ".epub"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _age(stamp: str | None) -> float:
    try:
        return (_now() - datetime.fromisoformat(stamp)).total_seconds() if stamp else 1e9
    except ValueError:
        return 1e9


def path_key(path: str) -> str:
    """Case-insensitive, slash-insensitive comparison key of a file path."""
    return os.path.normpath((path or "").replace("\\", "/")).casefold()


def tail_key(path: str, parts: int = 2) -> str:
    """Last `parts` path components (series folder + file name): matches the same file seen under another mount."""
    bits = [b for b in (path or "").replace("\\", "/").split("/") if b]
    return "/".join(bits[-parts:]).casefold()


def error_path(err: dict) -> str:
    for k in ("filePath", "FilePath", "path"):
        if err.get(k):
            return str(err[k])
    return ""


def is_cbz(path: str) -> bool:
    return (path or "").lower().endswith(CBZ_SUFFIXES)


def is_epub(path: str) -> bool:
    return (path or "").lower().endswith(EPUB_SUFFIX)


def is_repairable(path: str) -> bool:
    return is_cbz(path) or is_epub(path)


def matches(entry_path: str, err_path: str) -> bool:
    return path_key(entry_path) == path_key(err_path) or tail_key(entry_path) == tail_key(err_path)


class MediaFixer:
    def __init__(self, *, sessionmaker, kavita, settings, store, outbox, data_dir, mapper, sleep=asyncio.sleep,
                 on_outbox=None):
        self.sm, self.kavita, self.settings, self.store = sessionmaker, kavita, settings, store
        self.outbox, self.data_dir, self.mapper, self.sleep = outbox, Path(data_dir), mapper, sleep
        self.on_outbox = on_outbox
        self.kv = KV(sessionmaker, "media")
        self.lock = asyncio.Lock()
        self.running = False

    # ------------------------------------------------------------------ state
    async def pending(self) -> list[dict]:
        return list(await self.kv.get("pending") or [])

    async def history(self) -> list[dict]:
        return list(await self.kv.get("history") or [])

    async def _log(self, status: str, file: str, detail: str = "", **extra) -> None:
        row = {"at": _iso(), "status": status, "file": file, "detail": detail, **extra}
        await self.kv.update("history", lambda h: ([row] + list(h or []))[:MAX_HISTORY], [])

    # ------------------------------------------------------------------ engine hook
    async def register_moved(self, processed) -> int:
        """Remember the CBZ and EPUB files a run just moved so the follow-up can look them up in Media Issues."""
        if not await self.settings.get("media.auto_fix"):
            return 0
        added = []
        for p in processed:
            for m in getattr(p, "moves", []) or []:
                dst = m.get("dst") if isinstance(m, dict) and m.get("kind") == "move" else None
                if dst and is_repairable(dst):
                    added.append({"path": str(dst), "library_id": p.library.kavita_library_id, "title": p.title,
                                  "state": "check", "added": _iso()})
        if not added:
            return 0

        def merge(cur):
            have = {path_key(e["path"]) for e in cur or []}
            return list(cur or []) + [e for e in added if path_key(e["path"]) not in have]
        await self.kv.update("pending", merge, [])
        return len(added)

    # ------------------------------------------------------------------ listing (Preview)
    async def issues(self) -> list[dict]:
        """Kavita's current Media Issues that are CBZ or EPUB files, with where the file really is."""
        errors = await self.kavita.media_errors()
        mapper = await self.mapper()
        series = await self._series_by_folder()
        out = []
        for e in errors:
            kpath = error_path(e)
            if not is_repairable(kpath):
                continue
            lib_id = self._library_of(mapper, kpath)
            local = mapper.to_local(kpath, lib_id) if lib_id is not None else os.path.normpath(kpath)
            out.append({"kavita_path": kpath, "path": local, "exists": os.path.isfile(local), "library_id": lib_id,
                        "comment": str(e.get("comment") or e.get("Comment") or ""),
                        "details": str(e.get("details") or e.get("Details") or "")[:300],
                        "series": self._series_for(series, kpath)})
        return out

    @staticmethod
    def _to_kavita(mapper, library_id: int | None, path: str) -> str:
        """A local file path as Kavita sees it (series folders from Kavita are in its own namespace)."""
        lib = mapper.libs.get(library_id)
        norm = os.path.normpath(path)
        if lib and lib.kavita_folders:
            root = os.path.normpath(lib.root)
            if norm == root or norm.startswith(root + os.sep):
                return os.path.normpath(os.path.join(lib.kavita_folders[0], os.path.relpath(norm, root)))
        return norm

    @staticmethod
    def _library_of(mapper, kpath: str) -> int | None:
        norm = os.path.normpath(kpath)
        for lib_id, lib in mapper.libs.items():
            for folder in [lib.root, *lib.kavita_folders]:
                f = os.path.normpath(folder)
                if norm == f or norm.startswith(f + os.sep):
                    return lib_id
        return None

    async def _series_by_folder(self) -> list[dict]:
        try:
            raw = await self.kavita.all_series()
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not list Kavita series for the media issue lookup: %s", exc)
            return []
        return [{"id": int(s["id"]), "name": s.get("name") or "", "library_id": int(s.get("libraryId") or 0),
                 "folder": os.path.normpath(s.get("folderPath") or s.get("lowestFolderPath") or "")}
                for s in raw if (s.get("folderPath") or s.get("lowestFolderPath"))]

    @staticmethod
    def _series_for(series: list[dict], file_path: str) -> dict | None:
        """The series whose folder holds the file (the deepest folder wins)."""
        folder = os.path.dirname(os.path.normpath(file_path))
        best = None
        for s in series:
            f = s["folder"]
            if folder == f or folder.startswith(f + os.sep):
                if best is None or len(f) > len(best["folder"]):
                    best = s
        return best

    # ------------------------------------------------------------------ the follow-up job
    async def run_pending(self) -> dict:
        """Judge the remembered chapters: repair the ones Kavita lists, verify the ones repaired earlier."""
        if self.lock.locked():
            return {"idle": True, "message": "already running"}
        async with self.lock:
            pend = await self.pending()
            if not pend:
                return {"idle": True, "message": "nothing to check"}
            self.running = True
            try:
                return await self._run_pending(pend)
            finally:
                self.running = False

    async def _run_pending(self, pend: list[dict]) -> dict:
        cfg = await self.settings.all()
        await progress.wait_for_scans(self.kavita, self.sleep, int(cfg["kavita.scan_poll_interval"]),
                                      int(cfg["kavita.scan_wait_timeout"]))
        errors = [e for e in await self.kavita.media_errors() if is_repairable(error_path(e))]
        listed = lambda path: next((e for e in errors if matches(path, error_path(e))), None)  # noqa: E731

        keep: list[dict] = []
        to_fix: list[dict] = []
        out = {"clean": 0, "fixed": 0, "failed": 0, "waiting": 0}
        for e in pend:
            stamp = e.get("fixed_at") if e["state"] == "fixed" else e.get("added")
            if _age(stamp) < SETTLE_SECONDS:
                keep.append(e)
                continue
            hit = listed(e["path"])
            if e["state"] == "check":
                if hit:
                    to_fix.append({**e, "error": hit})
                else:
                    out["clean"] += 1
            else:
                if hit:
                    await self._alert(e, "still listed in Media Issues after the repair and a second scan")
                    out["failed"] += 1
                else:
                    out["fixed"] += 1
                    await self._log("fixed", e["path"], "Kavita reads it again", title=e.get("title"))
                    await audit(self.sm, "system", "media.fixed", e.get("title"), {"file": e["path"]})
        out["waiting"] = len(keep)
        done = await self._fix(to_fix, cfg, out) if to_fix else []
        keep = [e for e in keep if _age(e.get("added")) < STALE_PENDING_HOURS * 3600] + done
        await self.kv.set("pending", keep)
        out["message"] = (f"{out['fixed']} repaired and confirmed, {out['failed']} still failing, "
                          f"{len(done)} repaired just now, {out['clean']} without issues")
        out["idle"] = not (out["fixed"] or out["failed"] or done)
        return out

    # ------------------------------------------------------------------ repair
    async def _fix(self, entries: list[dict], cfg: dict, out: dict) -> list[dict]:
        """Repair the files, then scan the affected series. Returns the entries now waiting for the second look
        (state "fixed")."""
        mapper = await self.mapper()
        repaired: list[dict] = []
        for e in entries:
            lib_id = e.get("library_id")
            local = mapper.to_local(e["path"], lib_id) if lib_id is not None else e["path"]
            if not os.path.isfile(local):
                await self._alert(e, f"the file is not at {local}")
                out["failed"] = out.get("failed", 0) + 1
                continue
            try:
                report = await self._repair_file(Path(local), lib_id, e, self._to_kavita(mapper, lib_id, local))
            except RepairError as exc:
                await self._alert(e, f"cannot be repaired: {exc}")
                out["failed"] = out.get("failed", 0) + 1
                continue
            except Exception as exc:  # noqa: BLE001
                log.exception("media repair of %s failed", local)
                await self._alert(e, f"repair failed: {exc}")
                out["failed"] = out.get("failed", 0) + 1
                continue
            await self._log("repaired", e["path"], report.summary(), title=e.get("title"))
            await audit(self.sm, "system", "media.repair", e.get("title"), {"file": e["path"], "report": report.summary()})
            repaired.append({k: v for k, v in e.items() if k != "error"})
        if not repaired:
            return []
        await self._scan(repaired, mapper, cfg)
        stamp = _iso()
        return [{**e, "state": "fixed", "fixed_at": stamp} for e in repaired]

    async def _repair_file(self, path: Path, library_id: int | None, entry: dict, kpath: str):
        """Blocking repair in a thread; the original goes to the trash, the fixed file replaces it atomically."""
        series = None
        try:
            series = self._series_for(await self._series_by_folder(), kpath)
        except Exception:  # noqa: BLE001
            pass
        tmp = tmp_name(path)
        try:
            if is_epub(str(path)):
                report = await asyncio.to_thread(self._repair_epub, path, tmp)
            else:
                report = await asyncio.to_thread(repair_cbz, path, tmp)
            backups: list[tuple[Path, int]] = []

            def backup(target: Path) -> None:
                backups.append(to_trash(target, self.data_dir, copy=True))

            def swap() -> None:
                if path.exists():
                    backup(path)
                os.replace(tmp, path)
            await asyncio.to_thread(swap)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if backups:
            trash_path, size = backups[0]
            await self.store.add_trash(original=path, trash_path=trash_path, size=size,
                                       series_id=series["id"] if series else None,
                                       series_name=series["name"] if series else entry.get("title"),
                                       library_id=library_id, reason="repaired for Kavita (Media Issues)")
        return report

    @staticmethod
    def _repair_epub(path: Path, tmp: Path):
        report = repair_epub(path, tmp)
        if not tmp.exists():                   # repair_epub writes nothing for a file that needs nothing
            raise RepairError("nothing to repair: Kavita lists it but nothing is wrong with the file structure")
        return report

    async def _scan(self, repaired: list[dict], mapper, cfg: dict) -> None:
        """One series scan per affected series (a library scan would not re-read an overwritten file)."""
        index = await self._series_by_folder()
        seen: set[int] = set()
        for e in repaired:
            s = self._series_for(index, self._to_kavita(mapper, e.get("library_id"), e["path"]))
            if s is None:
                await self._log("warning", e["path"], "series not found in Kavita; scan its library by hand")
                continue
            if s["id"] in seen:
                continue
            seen.add(s["id"])
            try:
                await wait_until_free(getattr(self.kavita, "is_scan_busy", None), f"series {s['id']}", sleep=self.sleep,
                                      poll_interval=int(cfg["kavita.scan_poll_interval"]),
                                      wait_timeout=int(cfg["kavita.scan_wait_timeout"]))
                await self.kavita.scan_series(s["library_id"], s["id"])
                log.info("Scanning Kavita series %s (%s) after repairing a file", s["id"], s["name"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not scan series %s after the repair: %s", s["id"], exc)

    # ------------------------------------------------------------------ by hand
    async def fix_now(self, *, actor: str = "admin", paths: list[str] | None = None) -> dict:
        """Repair every CBZ and EPUB currently listed in Kavita's Media Issues (or just `paths`)."""
        if self.lock.locked():
            return {"skipped": True, "message": "already running"}
        async with self.lock:
            self.running = True
            try:
                cfg = await self.settings.all()
                items = await self.issues()
                if paths is not None:
                    wanted = {path_key(p) for p in paths}
                    items = [i for i in items if path_key(i["kavita_path"]) in wanted]
                entries = [{"path": i["kavita_path"], "library_id": i["library_id"],
                            "title": (i["series"] or {}).get("name") or posixpath.basename(i["kavita_path"]),
                            "state": "check", "added": _iso(), "error": i} for i in items]
                out = {"failed": 0}
                done = await self._fix(entries, cfg, out) if entries else []
                if done:
                    have = {path_key(e["path"]) for e in done}
                    await self.kv.update("pending", lambda cur: [e for e in cur or [] if path_key(e["path"]) not in have]
                                         + done, [])
                await audit(self.sm, actor, "media.fix_now", None, {"listed": len(items), "repaired": len(done)})
                return {"listed": len(items), "repaired": len(done), "failed": out["failed"],
                        "message": f"{len(done)} of {len(items)} listed file(s) repaired, {out['failed']} failed"}
            finally:
                self.running = False

    # ------------------------------------------------------------------ alerts
    async def _alert(self, entry: dict, reason: str) -> None:
        name = posixpath.basename(entry["path"].replace("\\", "/"))
        log.warning("Media issue for %s: %s", entry["path"], reason)
        await self._log("failed", entry["path"], reason, title=entry.get("title"))
        cfg = await self.settings.all()
        if not (cfg["media.notify"] and self.outbox is not None):
            return
        base = str(cfg.get("notify.dashboard_url") or "").rstrip("/")
        message = {"title": f"Media issue: {entry.get('title') or name}",
                   "message": f"{name}: {reason}. It was tried once and is left as it is.",
                   "tags": ["warning"], "priority": 3, "click": f"{base}/tools/media" if base else ""}
        try:
            oid = await self.outbox.enqueue_raw(channel="ntfy", target=cfg["media.topic"] or "Media_Issues", message=message)
        except Exception:  # noqa: BLE001 - an alert must never break the repair job
            log.exception("could not queue the media issue alert")
            return
        if oid is not None and self.on_outbox:
            self.on_outbox()
