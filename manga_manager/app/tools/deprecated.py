"""Deprecated sources: what Suwayomi marks obsolete (or no longer has), and the weekly ntfy report about it."""
from __future__ import annotations

from datetime import datetime

from ..clients.suwayomi import SuwayomiError, source_label
from .doubles import digest_due, iso_week
from .kv import KV

REASONS = {"obsolete": "Extension is obsolete", "missing": "Source is no longer installed"}


def group_deprecated(manga: list[dict]) -> list[dict]:
    """[{source, source_id, reason, manga: [...]}], most manga first."""
    groups: dict[str, dict] = {}
    for m in manga:
        if m["deprecated"]:
            g = groups.setdefault(m["source_id"], {"source": source_label(m), "source_id": m["source_id"],
                                                   "reason": m["deprecated"], "manga": []})
            g["manga"].append(m)
    for g in groups.values():
        g["manga"].sort(key=lambda m: m["title"].casefold())
    return sorted(groups.values(), key=lambda g: (-len(g["manga"]), g["source"].casefold()))


class DeprecatedReport:
    def __init__(self, *, sessionmaker, suwayomi, settings, outbox, on_outbox=None):
        self.suwayomi, self.settings = suwayomi, settings
        self.outbox, self.on_outbox = outbox, on_outbox
        self.kv = KV(sessionmaker, "depr")

    async def notify_tick(self, now: datetime | None = None) -> dict:
        """Frequent check: this week's report once it is due. Nothing deprecated: nothing is sent."""
        cfg = await self.settings.all()
        if not (cfg["depr.notify_enabled"] and cfg["notify.ntfy_url"]):
            return {"idle": True, "message": "report is off or ntfy is not set"}
        now = now or datetime.now().astimezone()
        meta = await self.kv.get("meta", {}) or {}
        if not digest_due(now, int(cfg["depr.notify_weekday"]), int(cfg["depr.notify_hour"]), meta.get("lastWeek")):
            return {"idle": True, "message": "not due"}
        try:
            groups = group_deprecated(await self.suwayomi.library())
        except SuwayomiError as exc:
            return {"idle": True, "message": f"Suwayomi unavailable, trying again: {exc}"}
        if groups:
            total = sum(len(g["manga"]) for g in groups)
            base = cfg["notify.dashboard_url"].rstrip("/")
            url = f"{base}/tools/deprecated" if base else ""
            message = {"title": f"{total} manga on deprecated sources",
                       "message": "\n".join(f"{g['source']}: {len(g['manga'])} manga" for g in groups),
                       "tags": ["warning"], "priority": 3, "click": url,
                       "actions": [{"action": "view", "label": "Open list", "url": url}] if url else []}
            topic = cfg["depr.topic"] or cfg["dc.topic"] or "Double_Chapters"
            if await self.outbox.enqueue_raw(channel="ntfy", target=topic, message=message) is None:
                return {"idle": True, "message": "no ntfy server is set"}
            if self.on_outbox:
                self.on_outbox()
        await self.kv.set("meta", {"lastWeek": iso_week(now)})
        return {"idle": not groups, "message": f"{len(groups)} deprecated source(s) reported"}
