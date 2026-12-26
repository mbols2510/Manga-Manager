"""Database access for the pipeline (source ranks, trash, cover uploads, updates, carries)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..models import Carry, ChapterSource, CoverUpload, TrashItem, Update


class PipelineStore:
    def __init__(self, sessionmaker: async_sessionmaker):
        self.sm = sessionmaker

    # ---- source ranks
    async def source_ranks(self, series_dir: str) -> dict[str, int]:
        async with self.sm() as s:
            rows = await s.execute(select(ChapterSource.file_name, ChapterSource.rank)
                                   .where(ChapterSource.series_dir == series_dir))
            return {n: int(r) for n, r in rows}

    async def record_sources(self, series_dir: str, entries: list[tuple[str, str, int, int | None]]) -> None:
        """entries: (file_name, chapter_key, rank, suwayomi_id)."""
        if not entries:
            return
        async with self.sm() as s, s.begin():
            for name, key, rank, sid in entries:
                stmt = insert(ChapterSource).values(series_dir=series_dir, file_name=name, chapter_key=key,
                                                    rank=rank, suwayomi_id=sid)
                await s.execute(stmt.on_conflict_do_update(
                    index_elements=["series_dir", "file_name"],
                    set_={"chapter_key": key, "rank": rank, "suwayomi_id": sid, "created_at": func.now()}))

    async def forget_sources(self, series_dir: str, names: list[str]) -> None:
        if names:
            async with self.sm() as s, s.begin():
                await s.execute(delete(ChapterSource).where(ChapterSource.series_dir == series_dir,
                                                            ChapterSource.file_name.in_(names)))

    # ---- trash
    async def add_trash(self, *, original: Path, trash_path: Path, size: int, series_id: int | None,
                        series_name: str | None, library_id: int | None, reason: str) -> str:
        tid = str(uuid.uuid4())
        async with self.sm() as s, s.begin():
            s.add(TrashItem(id=tid, original_path=str(original), trash_path=str(trash_path), size=size,
                            series_id=series_id, series_name=series_name, library_id=library_id, reason=reason))
        return tid

    async def get_trash(self, tid: str) -> TrashItem | None:
        async with self.sm() as s:
            return await s.get(TrashItem, tid)

    async def mark_restored(self, tid: str) -> None:
        async with self.sm() as s, s.begin():
            await s.execute(update(TrashItem).where(TrashItem.id == tid).values(restored_at=func.now()))

    # ---- covers
    async def cover_uploaded(self, series_id: int, suwayomi_id: int, image_mtime: float) -> bool:
        async with self.sm() as s:
            row = await s.get(CoverUpload, series_id)
        return bool(row) and row.suwayomi_id == suwayomi_id and row.image_mtime >= image_mtime

    async def cover_series_ids(self) -> set[int]:
        """Kavita series whose cover manga-manager has set."""
        async with self.sm() as s:
            return set((await s.execute(select(CoverUpload.series_id))).scalars())

    async def record_cover_upload(self, series_id: int, suwayomi_id: int, image_mtime: float) -> None:
        async with self.sm() as s, s.begin():
            stmt = insert(CoverUpload).values(series_id=series_id, suwayomi_id=suwayomi_id, image_mtime=image_mtime)
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["series_id"], set_={"suwayomi_id": suwayomi_id, "image_mtime": image_mtime,
                                                    "uploaded_at": func.now()}))

    # ---- updates
    async def add_update(self, **fields) -> int:
        async with self.sm() as s, s.begin():
            row = Update(**fields)
            s.add(row)
            await s.flush()
            return row.id

    async def get_update(self, update_id: int) -> Update | None:
        async with self.sm() as s:
            return await s.get(Update, update_id)

    async def prune_updates(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.sm() as s, s.begin():
            return (await s.execute(delete(Update).where(Update.created_at < cutoff))).rowcount

    async def unlinked_new_series(self, max_age_hours: int = 2) -> list[Update]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        async with self.sm() as s:
            return list((await s.execute(select(Update).where(
                Update.is_new.is_(True), Update.kavita_series_id.is_(None), Update.status == "active",
                Update.created_at > cutoff))).scalars())

    async def set_kavita_series(self, update_id: int, series_id: int) -> None:
        async with self.sm() as s, s.begin():
            await s.execute(update(Update).where(Update.id == update_id).values(kavita_series_id=series_id))

    # ---- carries
    async def add_carry(self, *, run_id: int | None, library_id: int, series_id: int, series_name: str,
                        entries: list[dict]) -> int:
        async with self.sm() as s, s.begin():
            row = Carry(run_id=run_id, kavita_library_id=library_id, kavita_series_id=series_id,
                        series_name=series_name, chapters_read=entries, pages=sum(e["old_pages"] for e in entries))
            s.add(row)
            await s.flush()
            return row.id

    async def pending_carries(self) -> list[Carry]:
        async with self.sm() as s:
            return list((await s.execute(select(Carry).where(Carry.status == "pending").order_by(Carry.id)))
                        .scalars())

    async def count_pending_carries(self) -> int:
        async with self.sm() as s:
            return (await s.execute(select(func.count()).select_from(Carry).where(Carry.status == "pending"))).scalar_one()

    async def update_carry(self, carry_id: int, *, entries: list[dict], status: str, attempts: int) -> None:
        async with self.sm() as s, s.begin():
            await s.execute(update(Carry).where(Carry.id == carry_id).values(
                chapters_read=entries, status=status, attempts=attempts,
                done_at=func.now() if status != "pending" else None))
