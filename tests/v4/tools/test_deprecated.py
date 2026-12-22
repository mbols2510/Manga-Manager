"""Tools > Deprecated: sources Suwayomi marks obsolete (or that are gone), with a weekly ntfy report."""
from datetime import datetime

import httpx

from manga_manager.app.cache import TTLCache
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient
from manga_manager.app.tools.deprecated import DeprecatedReport, group_deprecated


def _m(mid, source, sid, deprecated):
    return {"id": mid, "title": f"T{mid}", "source": source, "source_id": sid, "deprecated": deprecated, "categories": []}


def test_grouping_puts_the_biggest_source_first():
    groups = group_deprecated([_m(1, "Ok", "1", ""), _m(2, "", "9", "missing"), _m(3, "Kagane (EN)", "2", "obsolete"),
                               _m(4, "Kagane (EN)", "2", "obsolete")])
    assert [(g["source"], g["reason"], len(g["manga"])) for g in groups] == [
        ("Kagane (EN)", "obsolete", 2), ("Missing source (id 9)", "missing", 1)]


class Outbox:
    def __init__(self):
        self.sent = []

    async def enqueue_raw(self, **kw):
        self.sent.append(kw)
        return 1


class Settings:
    values = {"depr.notify_enabled": True, "depr.notify_weekday": 0, "depr.notify_hour": 9, "depr.topic": "",
              "dc.topic": "Doubles", "notify.ntfy_url": "http://ntfy", "notify.dashboard_url": "http://mm"}

    async def all(self):
        return self.values


class Kv(dict):
    async def get(self, key, default=None):
        return dict.get(self, key, default)

    async def set(self, key, value):
        self[key] = value


def _report(state):
    def handler(_):
        if state["status"] != 200:
            return httpx.Response(state["status"])
        source = {"id": "2", "displayName": "Kagane (EN)", "extension": {"isObsolete": state["obsolete"]}}
        return httpx.Response(200, json={"data": {"mangas": {"nodes": [
            {"id": 1, "title": "A", "sourceId": "2", "source": source, "categories": {"nodes": []}}]}}})
    client = AsyncSuwayomiClient("http://s", cache=TTLCache(0), transport=httpx.MockTransport(handler))
    report = DeprecatedReport(sessionmaker=None, suwayomi=client, settings=Settings(), outbox=Outbox())
    report.kv = Kv()
    return report


MONDAY_8 = datetime(2026, 12, 21, 8, 0).astimezone()
MONDAY_9 = datetime(2026, 12, 21, 9, 5).astimezone()


async def test_weekly_report_is_sent_once_a_week():
    r = _report({"status": 200, "obsolete": True})
    await r.notify_tick(MONDAY_8)
    assert not r.outbox.sent
    await r.notify_tick(MONDAY_9)
    await r.notify_tick(MONDAY_9)
    (sent,) = r.outbox.sent
    assert sent["channel"] == "ntfy" and sent["target"] == "Doubles"
    assert "Kagane (EN): 1 manga" in sent["message"]["message"]
    assert sent["message"]["click"] == "http://mm/tools/deprecated"


async def test_quiet_when_nothing_is_deprecated_and_retried_when_suwayomi_is_down():
    quiet = _report({"status": 200, "obsolete": False})
    await quiet.notify_tick(MONDAY_9)
    assert not quiet.outbox.sent and quiet.kv["meta"]["lastWeek"]
    state = {"status": 500, "obsolete": True}
    down = _report(state)
    assert (await down.notify_tick(MONDAY_9))["idle"] and "meta" not in down.kv
    state["status"] = 200
    await down.notify_tick(MONDAY_9)
    assert len(down.outbox.sent) == 1
