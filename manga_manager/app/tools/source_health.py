"""Source health: tell the user when a Suwayomi source keeps failing to update.

Read from Suwayomi's last library update, which says per manga whether it was refreshed or failed. A source is failing
when at least `health.min_failed` of its manga, and 30 % of the ones checked, failed. After two different updates in a
row one ntfy message goes out, and one more when it works again. State: `tool_state`, namespace "health".
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..clients.suwayomi import SuwayomiError
from .kv import KV

SHARE = 0.3
STREAK = 2


def tally(updates: list[dict]) -> dict[str, dict]:
    """{source: {failed, checked, titles}} of one library update; skipped and unfinished manga do not count."""
    out: dict[str, dict] = {}
    for u in updates:
        status = u.get("status")
        if status not in ("COMPLETE", "FAILED"):
            continue
        row = out.setdefault(u.get("source") or "Unknown source", {"failed": 0, "checked": 0, "titles": []})
        row["checked"] += 1
        if status == "FAILED":
            row["failed"] += 1
            row["titles"].append(u.get("title") or "")
    return out


def evaluate(previous: dict, counts: dict, minimum: int) -> tuple[dict, list[str], list[str]]:
    """-> (new state, sources to report as failing, sources that recovered)."""
    state = {k: dict(v) for k, v in previous.items()}
    broke, fixed = [], []
    for name, row in counts.items():
        old = state.get(name) or {}
        failing = row["failed"] >= minimum and row["failed"] >= SHARE * row["checked"]
        if failing:
            streak, alerted = old.get("streak", 0) + 1, old.get("alerted", False)
            if streak >= STREAK and not alerted:
                broke.append(name)
                alerted = True
            state[name] = {**row, "titles": sorted(row["titles"], key=str.casefold), "streak": streak, "alerted": alerted}
        elif row["checked"] - row["failed"] >= minimum or (not old.get("alerted") and name in state):
            # enough manga worked (a small partial update proves nothing about a source already reported)
            if old.get("alerted"):
                fixed.append(name)
            state.pop(name, None)
    return state, sorted(broke), sorted(fixed)


class SourceHealth:
    def __init__(self, *, sessionmaker, suwayomi, settings, outbox, on_outbox=None):
        self.suwayomi, self.settings = suwayomi, settings
        self.outbox, self.on_outbox = outbox, on_outbox
        self.kv = KV(sessionmaker, "health")

    async def failing(self) -> list[dict]:
        state = await self.kv.get("sources", {}) or {}
        rows = [{"source": k, **v} for k, v in state.items() if v.get("streak", 0) >= STREAK]
        return sorted(rows, key=lambda r: (-r["failed"], r["source"].casefold()))

    async def run(self) -> dict:
        cfg = await self.settings.all()
        if not cfg["health.enabled"]:
            return {"idle": True, "message": "source health is off"}
        try:
            status = await self.suwayomi.update_status()
        except SuwayomiError as exc:
            return {"idle": True, "message": f"Suwayomi unavailable, trying again: {exc}"}
        seen = await self.kv.get("seen")
        if status["running"] or not status["updates"] or status["stamp"] == seen:
            return {"idle": True, "message": "no new library update to read"}
        previous = await self.kv.get("sources", {}) or {}
        state, broke, fixed = evaluate(previous, tally(status["updates"]), max(1, int(cfg["health.min_failed"])))
        lines = [f"{n}: {state[n]['failed']} of {state[n]['checked']} manga failed to update" for n in broke]
        lines += [f"{n}: working again" for n in fixed]
        if lines and cfg["notify.ntfy_url"]:
            base = cfg["notify.dashboard_url"].rstrip("/")
            url = f"{base}/tools/deprecated" if base else ""
            title = "Source failing" if broke else "Source working again"
            message = {"title": title, "message": "\n".join(lines), "tags": ["warning" if broke else "white_check_mark"],
                       "priority": 3, "click": url,
                       "actions": [{"action": "view", "label": "Open list", "url": url}] if url else []}
            topic = cfg["health.topic"] or cfg["dc.topic"] or "Double_Chapters"
            if await self.outbox.enqueue_raw(channel="ntfy", target=topic, message=message) is not None and self.on_outbox:
                self.on_outbox()
        await self.kv.set("sources", state)
        await self.kv.set("seen", status["stamp"])
        await self.kv.set("checked", datetime.now(timezone.utc).isoformat())
        return {"idle": not (broke or fixed), "message": f"{len(broke)} source(s) failing, {len(fixed)} recovered"}
