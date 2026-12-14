"""SQLAlchemy 2 models for 4.x."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String,
                        Text, func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

LIBRARY_TYPES = ("manga", "novel", "fanfic")
ROLES = ("viewer", "admin")


class Base(DeclarativeBase):
    pass


def _now():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Library(Base):
    """Suwayomi category rule -> Kavita library -> folder."""
    __tablename__ = "libraries"
    __table_args__ = (CheckConstraint("type IN ('manga','novel','fanfic')", name="ck_libraries_type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    category_rule: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)  # name or fnmatch glob
    kavita_library_id: Mapped[int | None] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(String(10), nullable=False, server_default="manga")
    notify_topic: Mapped[str | None] = mapped_column(String(200))
    intake_path: Mapped[str | None] = mapped_column(Text)  # novel/fanfic: folder the intake engine watches
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('viewer','admin')", name="ck_users_role"),
                      Index("idx_users_username_ci", text("lower(username)"), unique=True))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(80), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(10), nullable=False, server_default="viewer")
    created_at: Mapped[datetime] = _now()


class Alias(Base):
    __tablename__ = "aliases"
    __table_args__ = (Index("idx_aliases_ci", text("lower(suwayomi_title)"), unique=True),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    suwayomi_title: Mapped[str] = mapped_column(Text, nullable=False)
    kavita_name: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")  # 0 normal,1 official,2 uncensored,3 both
    watch: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))  # "no official yet" entry
    updated_by: Mapped[str | None] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class Run(Base):
    """One execution of a job (pipeline run, cache refresh, ...)."""
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job: Mapped[str] = mapped_column(String(80), nullable=False)
    started_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="running")  # running|ok|error
    moved: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    covers: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    message: Mapped[str | None] = mapped_column(Text)
    details = mapped_column(JSONB)


class Update(Base):
    """A manga/novel that got new chapters (the activity feed and notification source)."""
    __tablename__ = "updates"
    __table_args__ = (Index("idx_updates_created", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = _now()
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    library_id: Mapped[int | None] = mapped_column(ForeignKey("libraries.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(Text, nullable=False)
    media: Mapped[str] = mapped_column(String(10), nullable=False, server_default="manga")
    is_new: Mapped[bool] = mapped_column(Boolean, nullable=False)
    chapters = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    source: Mapped[str | None] = mapped_column(Text)
    suwayomi_id: Mapped[int | None] = mapped_column(Integer)
    kavita_series_id: Mapped[int | None] = mapped_column(Integer)
    destination: Mapped[str | None] = mapped_column(Text)
    replaced = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    duplicates = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # one entry per file: {kind: move|trash, label, src, dst, size, trash_id} - what "undo last move" needs
    moves = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(10), nullable=False, server_default="active")  # active|undone


class AliasHidden(Base):
    """Manga hidden from the "no official yet" list."""
    __tablename__ = "alias_hidden"
    title_key: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)


class IgnoredItem(Base):
    """A Kavita library or Suwayomi category the admin chose to leave out of the Libraries page's Unmapped list."""
    __tablename__ = "ignored_items"
    __table_args__ = (CheckConstraint("source IN ('kavita','suwayomi')", name="ck_ignored_items_source"),)
    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(100), primary_key=True)   # Kavita library id / Suwayomi category id
    name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_at: Mapped[datetime] = _now()


class ChapterSource(Base):
    """Source rank of every chapter file the pipeline filed (preferred sources)."""
    __tablename__ = "chapter_sources"
    series_dir: Mapped[str] = mapped_column(Text, primary_key=True)
    file_name: Mapped[str] = mapped_column(Text, primary_key=True)
    chapter_key: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    suwayomi_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now()


class CoverUpload(Base):
    __tablename__ = "cover_uploads"
    series_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    suwayomi_id: Mapped[int] = mapped_column(Integer, nullable=False)
    image_mtime: Mapped[float] = mapped_column(Float, nullable=False)
    uploaded_at: Mapped[datetime] = _now()


class TrashItem(Base):
    """A file moved out of a library (replaced / dropped / overwritten); restorable until purged."""
    __tablename__ = "trash"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    original_path: Mapped[str] = mapped_column(Text, nullable=False)
    trash_path: Mapped[str] = mapped_column(Text, nullable=False)
    series_id: Mapped[int | None] = mapped_column(Integer)
    series_name: Mapped[str | None] = mapped_column(Text)
    library_id: Mapped[int | None] = mapped_column(Integer)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    reason: Mapped[str | None] = mapped_column(Text)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Outbox(Base):
    """Notifications waiting to be delivered (retry with backoff)."""
    __tablename__ = "outbox"
    __table_args__ = (Index("idx_outbox_due", "status", "next_attempt_at"),
                      CheckConstraint("status IN ('pending','sent','failed')", name="ck_outbox_status"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = _now()
    channel: Mapped[str] = mapped_column(String(20), nullable=False)  # ntfy|discord
    target: Mapped[str] = mapped_column(Text, nullable=False)         # topic or webhook key
    payload = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[datetime] = _now()
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Carry(Base):
    """Read progress to re-apply after Kavita rescans a series (survives restarts)."""
    __tablename__ = "carries"
    __table_args__ = (CheckConstraint("status IN ('pending','done','failed')", name="ck_carries_status"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = _now()
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    kavita_library_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kavita_series_id: Mapped[int] = mapped_column(Integer, nullable=False)
    series_name: Mapped[str] = mapped_column(Text, nullable=False)
    chapters_read = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    pages: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(10), nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
