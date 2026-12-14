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
from .digest import build_digest, in_quiet_hours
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
                             media: str = "manga", topic: str | None = None,
                             kavita_series_id: int | None = None) -> list[int]:
        """Queue one notification per configured channel (ntfy, Discord). Returns the outbox ids."""
        cfg = await self.settings.all()
        payload = {"title": title, "is_new": is_new, "category": category, "chapters": chapters,
                   "suwayomi_id": suwayomi_id, "replaced": replaced, "duplicates": duplicates, "media": media}
        if kavita_series_id is not None:
            payload["kavita_series_id"] = kavita_series_id     # novels: the cover is Kavita's own
        rows = []
        if cfg["notify.ntfy_url"]:
            rows.append(Outbox(channel="ntfy", target=topic or cfg["notify.ntfy_topic"], payload=payload))
        if cfg["notify.discord_webhook"]:
            rows.append(Outbox(channel="discord", target="discord", payload=payload))
        async with self.sm() as s, s.begin():
            s.add_all(rows)
            await s.flush()
            return [r.id for r in rows]

    async def enqueue_raw(self, *, channel: str, target: str, message: dict) -> int | None:
        """Queue a ready-made message ({title, message, tags, priority, actions, click}), e.g. a tool's digest.
        Returns the outbox id, or None when that channel is not configured."""
        cfg = await self.settings.all()
        if channel == "ntfy" and not cfg["notify.ntfy_url"]:
            return None
        if channel == "discord" and not cfg["notify.discord_webhook"]:
            return None
        row = Outbox(channel=channel, target=target, payload={"raw": message})
        async with self.sm() as s, s.begin():
            s.add(row)
            await s.flush()
            return row.id

    async def enqueue_raw(self, *, channel: str, target: str, message: dict) -> int | None:
        """Queue a ready-made message ({title, message, tags, priority, actions, click}), e.g. a tool's digest.
        Returns the outbox id, or None when that channel is not configured."""
        cfg = await self.settings.all()
        if channel == "ntfy" and not cfg["notify.ntfy_url"]:
            return None
        if channel == "discord" and not cfg["notify.discord_webhook"]:
            return None
        row = Outbox(channel=channel, target=target, payload={"raw": message})
        async with self.sm() as s, s.begin():
            s.add(row)
            await s.flush()
            return row.id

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
        if self.quiet_now(cfg):
            out["quiet"] = True              # messages stay queued until the window ends
            return out
        if cfg["notify.digest"]:
            rows = await self._deliver_digests(rows, cfg, out)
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

    def quiet_now(self, cfg: dict) -> bool:
        return in_quiet_hours(cfg["notify.quiet_hours"], self._clock().astimezone())

    async def _deliver_digests(self, rows: list[Outbox], cfg: dict, out: dict) -> list[Outbox]:
        """Digest mode: several due update messages for one channel/topic go out as a single message (ntfy and
        Discord). Returns the rows that are still to be sent one by one (singles and everything that is not an
        update). A failed digest leaves its rows queued for the usual retry, one by one."""
        groups: dict[tuple[str, str], list[Outbox]] = {}
        for r in rows:
            if r.channel in ("ntfy", "discord") and "title" in r.payload and "raw" not in r.payload:
                groups.setdefault((r.channel, r.target), []).append(r)
        merged = {id(r) for g in groups.values() if len(g) > 1 for r in g}
        async with httpx.AsyncClient(timeout=20, transport=self._transport) as http:
            for (channel, target), group in groups.items():
                if len(group) < 2:
                    continue
                title, message = build_digest([r.payload for r in group])
                error = await self._send_digest(http, channel, target, title, message, cfg)
                if error:
                    log.warning("Digest of %d %s update(s) failed: %s", len(group), channel, error)
                    merged -= {id(r) for r in group}
                    continue
                async with self.sm() as s, s.begin():
                    for r in group:
                        db = await s.get(Outbox, r.id)
                        db.status, db.sent_at, db.last_error = "sent", self._clock(), "digest"
                out["sent"] += len(group)
                out["digests"] = out.get("digests", 0) + 1
        return [r for r in rows if id(r) not in merged]

    async def _send_digest(self, http: httpx.AsyncClient, channel: str, target: str, title: str, message: str,
                           cfg: dict) -> str | None:
        dash = cfg["notify.dashboard_url"].rstrip("/")
        try:
            if channel == "ntfy":
                url = cfg["notify.ntfy_url"].rstrip("/")
                if not url:
                    return "ntfy is no longer configured"
                body = {"topic": target, "title": title, "message": message}
                if dash:
                    body["click"] = dash
                headers = {"Authorization": f"Bearer {cfg['notify.ntfy_token']}"} if cfg["notify.ntfy_token"] else {}
                resp = await http.post(url, json=body, headers=headers)
            else:
                hook = cfg["notify.discord_webhook"].strip()
                if not hook:
                    return "Discord is no longer configured"
                resp = await http.post(hook, json={"username": "Manga updates", "embeds": [
                    {"title": title, "description": message[:4000], "color": 0xF5C542}]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else f"HTTP {resp.status_code}: {resp.text[:200]}"

    async def _send(self, http: httpx.AsyncClient, row: Outbox, cfg: dict) -> str | None:
        p = row.payload
        if "raw" in p:
            return await self._send_raw(http, row, cfg)
        dash = cfg["notify.dashboard_url"].rstrip("/")
        cover = f"{dash}/thumb/{p['suwayomi_id']}.png" if dash and p.get("suwayomi_id") is not None else ""
        try:
            if row.channel == "ntfy":
        if dash and p.get("kavita_series_id") is not None and p.get("suwayomi_id") is None:
            cover = f"{dash}/kcover/{p['kavita_series_id']}.png"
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

    async def _send_raw(self, http: httpx.AsyncClient, row: Outbox, cfg: dict) -> str | None:
        m = row.payload["raw"]
        try:
            if row.channel == "ntfy":
                url = cfg["notify.ntfy_url"].rstrip("/")
                if not url:
                    return "ntfy is no longer configured"
                body = {"topic": row.target, "title": m.get("title", ""), "message": m.get("message", ""),
                        "priority": m.get("priority", 3), "markdown": True}
                for key in ("tags", "actions", "click"):
                    if m.get(key):
                        body[key] = m[key]
                headers = {"Authorization": f"Bearer {cfg['notify.ntfy_token']}"} if cfg["notify.ntfy_token"] else {}
                resp = await http.post(url, json=body, headers=headers)
            elif row.channel == "discord":
                hook = cfg["notify.discord_webhook"].strip()
                if not hook:
                    return "Discord is no longer configured"
                resp = await http.post(hook, json={"username": "Manga updates", "embeds": [{
                    "title": m.get("title", "")[:250], "description": m.get("message", "")[:4000]}]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
            else:
                return f"unknown channel {row.channel}"
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else f"HTTP {resp.status_code}: {resp.text[:200]}"
