"""Tables of the Collections tool: rules, the series each rule put into a collection, and run history."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Integer, String, Text,
                        func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class CollectionRule(Base):
    """Files Kavita series into a collection when their metadata matches."""
    __tablename__ = "collection_rules"
    __table_args__ = (CheckConstraint("match IN ('contains','exact','regex')", name="ck_collection_rules_match"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    keywords = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    fields = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    match: Mapped[str] = mapped_column(String(10), nullable=False, server_default="contains")
    collection_id: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    remove_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CollectionMember(Base):
    """A series a rule put (or adopted) into a collection; only these are ever removed again."""
    __tablename__ = "collection_members"
    rule_id: Mapped[int] = mapped_column(ForeignKey("collection_rules.id", ondelete="CASCADE"), primary_key=True)
    series_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    collection_id: Mapped[int] = mapped_column(Integer, nullable=False)
    series_name: Mapped[str] = mapped_column(Text, nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CollectionRun(Base):
    __tablename__ = "collection_runs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, server_default="manual")
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String(10), nullable=False, server_default="ok")  # ok|partial|error
    series_scanned: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    duration_s: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    results = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    error: Mapped[str | None] = mapped_column(Text)
