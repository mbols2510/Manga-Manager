"""Notification outbox: updates are queued in the `outbox` table and delivered with retry and backoff, so an
ntfy/Discord outage delays a message instead of silently losing it, and never blocks the file moves."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from .. import cover_links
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


def ntfy_target(cfg: dict, media: str = "manga") -> tuple[str, str]:
    """(server URL, access token) for a message. Novels may use their own server; the manga token is only sent
    along when they share the manga server. Empty URL = ntfy is off (or disabled)."""
    if not cfg.get("notify.ntfy_enabled", True) and not (media == "novel" and cfg.get("notify.novels_ntfy_url")):
        return "", ""
    if media == "novel" and cfg.get("notify.novels_ntfy_url"):
        return cfg["notify.novels_ntfy_url"].rstrip("/"), cfg.get("notify.novels_ntfy_token", "")
    token = cfg.get("notify.ntfy_token", "")
    if media == "novel" and cfg.get("notify.novels_ntfy_token"):
        token = cfg["notify.novels_ntfy_token"]
    return cfg["notify.ntfy_url"].rstrip("/"), token


def discord_hook(cfg: dict, media: str = "manga") -> str:
    if not cfg.get("notify.discord_enabled", True):
        return ""
    if media == "novel" and cfg.get("notify.novels_discord_webhook", "").strip():
        return cfg["notify.novels_discord_webhook"].strip()
    return cfg["notify.discord_webhook"].strip()


def token_of(cfg: dict) -> str:
    return ntfy_target(cfg)[1]


def emoji_icons(cfg: dict) -> dict:
    return {"new": cfg.get("notify.discord_emoji_new", ""), "replaced": cfg.get("notify.discord_emoji_replaced", ""),
            "duplicate": cfg.get("notify.discord_emoji_duplicate", "")}


def ntfy_headers(token: str) -> dict:
    token = token.strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def explain_http(channel: str, status: int, body: str, token_set: bool = True) -> str:
    """One clear sentence for a failed delivery, with the likely fix."""
    text = f"HTTP {status}: {body[:200]}"
    if channel == "ntfy" and status in (401, 403):
        hint = ("the server needs an access token and none is set. Set NTFY_TOKEN in .env or paste one under "
                "Settings > Notifications" if not token_set else
                "the access token was refused or may not publish to this topic. Check the token and the topic's access rules")
        return f"ntfy refused the message ({text}). Token problem: {hint}."
    if channel == "discord" and status in (401, 403, 404):
        return f"Discord refused the message ({text}). The webhook address is wrong or was deleted."
    return text


def unexpected(channel: str, exc: Exception) -> str:
    """Type name only: the text can quote a header or URL with a token in it, and viewers can read last_error."""
    log.warning("Unexpected %s sending a %s notification", type(exc).__name__, channel)
    return f"{type(exc).__name__}: could not send; check the {channel} address and token"


class OutboxService:
    def __init__(self, sessionmaker, settings: SettingsStore, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], datetime] = _now):
        self.sm, self.settings = sessionmaker, settings
        self._transport, self._sleep, self._clock = transport, sleep, clock
        self._secret: str | None = None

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
        if ntfy_target(cfg, media)[0]:
            default_topic = (cfg["notify.novels_ntfy_topic"] if media == "novel" else "") or cfg["notify.ntfy_topic"]
            rows.append(Outbox(channel="ntfy", target=topic or default_topic, payload=payload))
        if discord_hook(cfg, media):
            rows.append(Outbox(channel="discord", target="discord", payload=payload))
        async with self.sm() as s, s.begin():
            s.add_all(rows)
            await s.flush()
            return [r.id for r in rows]

    async def enqueue_raw(self, *, channel: str, target: str, message: dict) -> int | None:
        """Queue a ready-made message ({title, message, tags, priority, actions, click}), e.g. a tool's digest.
        Returns the outbox id, or None when that channel is not configured."""
        cfg = await self.settings.all()
        if channel == "ntfy" and not ntfy_target(cfg)[0]:
            return None
        if channel == "discord" and not discord_hook(cfg):
            return None
        row = Outbox(channel=channel, target=target, payload={"raw": message})
        async with self.sm() as s, s.begin():
            s.add(row)
            await s.flush()
            return row.id

    async def retry_failed(self) -> int:
        """Put every notification that gave up back in the queue (attempts reset, due now). Returns how many."""
        async with self.sm() as s, s.begin():
            rows = list((await s.execute(select(Outbox).where(Outbox.status == "failed"))).scalars())
            for r in rows:
                r.status, r.attempts, r.next_attempt_at, r.last_error = "pending", 0, self._clock(), None
        return len(rows)

    async def summary(self) -> dict:
        """{pending, failed, sent, last_error} for the Settings page."""
        from sqlalchemy import func
        async with self.sm() as s:
            counts = dict((await s.execute(select(Outbox.status, func.count()).group_by(Outbox.status))).all())
            last = (await s.execute(select(Outbox.last_error).where(Outbox.last_error.is_not(None))
                                    .order_by(Outbox.id.desc()).limit(1))).scalar_one_or_none()
        return {"pending": counts.get("pending", 0), "failed": counts.get("failed", 0),
                "sent": counts.get("sent", 0), "last_error": last}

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
                try:
                    error = await self._send(http, row, cfg)
                except Exception as exc:  # noqa: BLE001 - one bad row must not stop the queue
                    error = unexpected(row.channel, exc)
                sent_one = True
                async with self.sm() as s, s.begin():
                    db = await s.get(Outbox, row.id)
                    if error is None:
                        db.status, db.sent_at, db.last_error = "sent", self._clock(), None
                        out["sent"] += 1
                    else:
                        db.attempts += 1
                        db.last_error = error.replace("\x00", "")[:500]      # PostgreSQL refuses NUL in text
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
                try:
                    error = await self._send_digest(http, channel, target, title, message, cfg)
                except Exception as exc:  # noqa: BLE001
                    error = unexpected(channel, exc)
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
                url, token = ntfy_target(cfg)
                if not url:
                    return "ntfy is no longer configured"
                body = {"topic": target, "title": title, "message": message}
                if dash:
                    body["click"] = dash
                resp = await http.post(url, json=body, headers=ntfy_headers(token))
            else:
                hook = discord_hook(cfg)
                if not hook:
                    return "Discord is no longer configured"
                resp = await http.post(hook, json={"username": "Manga updates", "embeds": [
                    {"title": title, "description": message[:4000], "color": 0xF5C542}]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
        except httpx.LocalProtocolError as exc:      # its text quotes the header, token included
            return unexpected(channel, exc)
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else explain_http(channel, resp.status_code, resp.text, bool(token_of(cfg)))

    async def _cover_url(self, dash: str, p: dict) -> str:
        """Signed, login-free cover address for external clients (ntfy phone app, Discord's image proxy); needs the
        dashboard address (notify.dashboard_url) as the base, empty when that is not set."""
        if not dash:
            return ""
        if p.get("suwayomi_id") is not None and p.get("media") != "novel":
            kind, item = "thumb", p["suwayomi_id"]
        elif p.get("kavita_series_id") is not None:
            kind, item = "kcover", p["kavita_series_id"]
        else:
            return ""
        if self._secret is None:
            self._secret = await cover_links.load_secret(self.sm)
        return dash + cover_links.path(self._secret, kind, item)

    async def _send(self, http: httpx.AsyncClient, row: Outbox, cfg: dict) -> str | None:
        p = row.payload
        if "raw" in p:
            return await self._send_raw(http, row, cfg)
        dash = cfg["notify.dashboard_url"].rstrip("/")
        cover = await self._cover_url(dash, p)
        try:
            if row.channel == "ntfy":
                url, token = ntfy_target(cfg, p["media"])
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
                resp = await http.post(url, json=body, headers=ntfy_headers(token))
            elif row.channel == "discord":
                hook = discord_hook(cfg, p["media"])
                if not hook:
                    return "Discord is no longer configured"
                embed = build_embed(icons=emoji_icons(cfg), title=p["title"], is_new=p["is_new"], category=p["category"],
                                    chapters=p["chapters"], replaced=p["replaced"], duplicates=p["duplicates"],
                                    dashboard_url=dash, cover_url=cover, media=p["media"])
                resp = await http.post(hook, json={"username": "Novel updates" if p["media"] == "novel"
                                                   else "Manga updates", "embeds": [embed]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
            else:
                return f"unknown channel {row.channel}"
        except httpx.LocalProtocolError as exc:      # its text quotes the header, token included
            return unexpected(row.channel, exc)
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else explain_http(
            row.channel, resp.status_code, resp.text, bool(ntfy_target(cfg, p["media"])[1]))

    async def _send_raw(self, http: httpx.AsyncClient, row: Outbox, cfg: dict) -> str | None:
        m = row.payload["raw"]
        try:
            if row.channel == "ntfy":
                url, token = ntfy_target(cfg)
                if not url:
                    return "ntfy is no longer configured"
                body = {"topic": row.target, "title": m.get("title", ""), "message": m.get("message", ""),
                        "priority": m.get("priority", 3), "markdown": True}
                for key in ("tags", "actions", "click"):
                    if m.get(key):
                        body[key] = m[key]
                resp = await http.post(url, json=body, headers=ntfy_headers(token))
            elif row.channel == "discord":
                hook = discord_hook(cfg)
                if not hook:
                    return "Discord is no longer configured"
                resp = await http.post(hook, json={"username": "Manga updates", "embeds": [{
                    "title": m.get("title", "")[:250], "description": m.get("message", "")[:4000]}]})
                if resp.status_code == 429:
                    return f"Discord rate limited (retry after {resp.headers.get('retry-after', '?')}s)"
            else:
                return f"unknown channel {row.channel}"
        except httpx.LocalProtocolError as exc:      # its text quotes the header, token included
            return unexpected(row.channel, exc)
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}"
        return None if resp.status_code < 400 else explain_http(row.channel, resp.status_code, resp.text,
                                                                bool(ntfy_target(cfg)[1]))
