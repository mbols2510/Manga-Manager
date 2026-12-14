"""Notification outbox: updates are queued in the `outbox` table and delivered with retry and backoff, so an
ntfy/Discord outage delays a message instead of silently losing it, and never blocks the file moves."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from ..models import Outbox
from ..settings_store import SettingsStore
from .notify_text import build_embed, chapter_text, render_message, render_novel_message

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 8
BACKOFF_BASE = 60        # seconds; doubles per attempt, capped
BACKOFF_CAP = 3600


def backoff_seconds(attempts: int) -> int:
    return min(BACKOFF_BASE * 2 ** max(0, attempts - 1), BACKOFF_CAP)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class OutboxService:
    def __init__(self, sessionmaker, settings: SettingsStore, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], datetime] = _now):
        self.sm, self.settings = sessionmaker, settings
        self._transport, self._sleep, self._clock = transport, sleep, clock

    async def enqueue_update(self, *, title: str, is_new: bool, category: str, chapters: list[str],
                             suwayomi_id: int | None, replaced: list[str], duplicates: list[str],
                             media: str = "manga", topic: str | None = None) -> list[int]:
        """Queue one notification per configured channel (ntfy, Discord). Returns the outbox ids."""
        cfg = await self.settings.all()
        payload = {"title": title, "is_new": is_new, "category": category, "chapters": chapters,
                   "suwayomi_id": suwayomi_id, "replaced": replaced, "duplicates": duplicates, "media": media}
        rows = []
        if cfg["notify.ntfy_url"]:
            rows.append(Outbox(channel="ntfy", target=topic or cfg["notify.ntfy_topic"], payload=payload))
        if cfg["notify.discord_webhook"]:
            rows.append(Outbox(channel="discord", target="discord", payload=payload))
        async with self.sm() as s, s.begin():
            s.add_all(rows)
            await s.flush()
            return [r.id for r in rows]

    async def pending_count(self) -> int:
        async with self.sm() as s:
            return len((await s.execute(select(Outbox.id).where(Outbox.status == "pending"))).all())

    async def due_count(self) -> int:
        async with self.sm() as s:
            return len((await s.execute(select(Outbox.id).where(Outbox.status == "pending",
                                                                 Outbox.next_attempt_at <= self._clock()))).all())

    async def deliver_due(self, limit: int = 50) -> dict:
        async with self.sm() as s:
            rows = list((await s.execute(select(Outbox).where(Outbox.status == "pending",
                                                              Outbox.next_attempt_at <= self._clock())
                                         .order_by(Outbox.id).limit(limit))).scalars())
        out = {"sent": 0, "retry": 0, "failed": 0}
        if not rows:
            return out
        cfg = await self.settings.all()
        sent_one = False
        async with httpx.AsyncClient(timeout=20, transport=self._transport) as http:
            for row in rows:
                if sent_one and row.channel == "ntfy" and cfg["notify.delay_seconds"]:
                    await self._sleep(cfg["notify.delay_seconds"])      # ntfy pacing, as in 3.x
                error = await self._send(http, row, cfg)
                sent_one = True
                async with self.sm() as s, s.begin():
                    db = await s.get(Outbox, row.id)
                    if error is None:
                        db.status, db.sent_at, db.last_error = "sent", self._clock(), None
                        out["sent"] += 1
                    else:
                        db.attempts += 1
                        db.last_error = error[:500]
                        if db.attempts >= MAX_ATTEMPTS:
                            db.status = "failed"
                            out["failed"] += 1
                            log.error("Giving up on %s notification %s: %s", row.channel, row.id, error)
                        else:
                            db.next_attempt_at = self._clock() + timedelta(seconds=backoff_seconds(db.attempts))
                            out["retry"] += 1
        return out

    async def _send(self, http: httpx.AsyncClient, row: Outbox, cfg: dict) -> str | None:
        p = row.payload
        dash = cfg["notify.dashboard_url"].rstrip("/")
        cover = f"{dash}/thumb/{p['suwayomi_id']}.png" if dash and p.get("suwayomi_id") is not None else ""
        try:
            if row.channel == "ntfy":
                url = cfg["notify.ntfy_url"].rstrip("/")
                if not url:
                    return "ntfy is no longer configured"
                text = chapter_text(p["chapters"], p["replaced"], p["duplicates"], p["media"])
                render = render_novel_message if p["media"] == "novel" else render_message
                title, message = render(is_new=p["is_new"], category=p["category"], title=p["title"], chapter_text=text)
                body = {"topic": row.target, "title": title, "message": message}
                if dash:
                    body["click"] = dash
                if cover:
                    body.update(icon=cover, attach=cover, filename="cover.png")
                headers = {"Authorization": f"Bearer {cfg['notify.ntfy_token']}"} if cfg["notify.ntfy_token"] else {}
                resp = await http.post(url, json=body, headers=headers)
            elif row.channel == "discord":
                hook = cfg["notify.discord_webhook"].strip()
                if not hook:
                    return "Discord is no longer configured"
                embed = build_embed(title=p["title"], is_new=p["is_new"], category=p["category"],
                                    chapters=p["chapters"], replaced=p["replaced"], duplicates=p["duplicates"],
                                    dashboard_url=dash, cover_url=cover, media=p["media"])
                resp = await http.post(hook, json={"username": "Novel updates" if p["media"] == "novel"
                                                   else "Manga updates", "embeds": [embed]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
            else:
                return f"unknown channel {row.channel}"
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else f"HTTP {resp.status_code}: {resp.text[:200]}"
