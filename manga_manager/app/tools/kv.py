"""Async key/value state per tool namespace (JSONB), and the audit log writer."""
from __future__ import annotations

import copy
import logging
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from .models import AuditLog, ToolState

log = logging.getLogger(__name__)


class KV:
    def __init__(self, sessionmaker: async_sessionmaker, namespace: str):
        self.sm, self.ns = sessionmaker, namespace

    async def get(self, key: str, default: Any = None) -> Any:
        async with self.sm() as s:
            row = await s.get(ToolState, (self.ns, key))
        return default if row is None else row.value

    async def set(self, key: str, value: Any) -> None:
        async with self.sm() as s, s.begin():
            stmt = insert(ToolState).values(namespace=self.ns, key=key, value=value)
            await s.execute(stmt.on_conflict_do_update(index_elements=["namespace", "key"], set_={"value": value}))

    async def delete(self, key: str) -> None:
        async with self.sm() as s, s.begin():
            await s.execute(delete(ToolState).where(ToolState.namespace == self.ns, ToolState.key == key))

    async def update(self, key: str, fn, default: Any = None) -> Any:
        """Read-modify-write under a row lock so two writers cannot lose each other's change."""
        async with self.sm() as s, s.begin():
            stmt = insert(ToolState).values(namespace=self.ns, key=key, value=default).on_conflict_do_nothing()
            await s.execute(stmt)
            row = (await s.execute(select(ToolState).where(ToolState.namespace == self.ns, ToolState.key == key)
                                   .with_for_update())).scalar_one()
            new = fn(copy.deepcopy(row.value))
            row.value = new
            return new


async def audit(sessionmaker: async_sessionmaker, actor: str, action: str, target: str | None = None,
                detail: dict | None = None) -> None:
    """One audit row. Never raises: an audit failure must not undo or block the action it describes."""
    try:
        async with sessionmaker() as s, s.begin():
            s.add(AuditLog(actor=actor or "system", action=action, target=target, detail=detail))
    except Exception:  # noqa: BLE001
        log.exception("could not write the audit log (%s %s)", action, target)
