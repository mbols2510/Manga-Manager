"""Brand-new series wait for the owner: which Suwayomi manga are held, and which were let through."""
from __future__ import annotations

import asyncio
import os

from sqlalchemy.ext.asyncio import async_sessionmaker

from ..tools.kv import KV

_EMPTY = {"approved": [], "pending": {}}


class Approvals:
    def __init__(self, sessionmaker: async_sessionmaker):
        self.kv = KV(sessionmaker, "approvals")     # one row, so every change is atomic

    async def _state(self) -> dict:
        return await self.kv.get("state", _EMPTY)

    async def _change(self, fn) -> None:
        def apply(state):
            fn(state)
            return state
        await self.kv.update("state", apply, _EMPTY)

    async def approved(self, id: int) -> bool:
        return id in (await self._state())["approved"]

    async def hold(self, entry: dict) -> None:
        def fn(state):
            if entry["id"] not in state["approved"]:
                state["pending"][str(entry["id"])] = entry
        await self._change(fn)

    async def approve(self, id: int) -> None:
        def fn(state):
            state["pending"].pop(str(id), None)
            if id not in state["approved"]:
                state["approved"].append(id)
        await self._change(fn)

    async def forget(self, id: int) -> None:
        """Drop a waiting entry (it has an alias now, or it moved for another reason)."""
        if str(id) in (await self._state())["pending"]:
            await self._change(lambda state: state["pending"].pop(str(id), None))

    async def pending(self) -> list[dict]:
        """The held series by title. Entries whose download folder is gone are dropped."""
        entries = list((await self._state())["pending"].values())
        here = await asyncio.to_thread(lambda: [os.path.isdir(e["folder"]) for e in entries])
        for entry, exists in zip(entries, here):
            if not exists:
                await self.forget(entry["id"])
        return sorted((e for e, exists in zip(entries, here) if exists), key=lambda e: e["title"].casefold())
