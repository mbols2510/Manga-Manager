"""Tables of the tool tabs (Doubles, Missing, Workflow): a small key/value state store and the audit log."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class ToolState(Base):
    """Scan results, ignore lists, workflow steps: `namespace` is the tool (dc, miss, workflow)."""
    __tablename__ = "tool_state"
    namespace: Mapped[str] = mapped_column(String(40), primary_key=True)
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class AuditLog(Base):
    """Who or what did something that changes files or runs code (workflow step runs, trash, auto-resolve)."""
    __tablename__ = "audit_log"
    __table_args__ = (Index("idx_audit_at", "at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    actor: Mapped[str] = mapped_column(String(80), nullable=False)     # a username, or "system"
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    target: Mapped[str | None] = mapped_column(Text)
    detail = mapped_column(JSONB)
