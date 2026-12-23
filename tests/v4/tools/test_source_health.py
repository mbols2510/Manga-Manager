"""Source health: two failing library updates in a row make one alert, recovery makes one more."""
from manga_manager.app.pipeline.notify import OutboxService  # noqa: F401
from manga_manager.app.tools import settings as _register  # noqa: F401
from manga_manager.app.tools.source_health import SourceHealth, evaluate, tally


def updates(source, failed, ok, skipped=0):
    return ([{"source": source, "title": f"f{i}", "status": "FAILED"} for i in range(failed)]
            + [{"source": source, "title": f"o{i}", "status": "COMPLETE"} for i in range(ok)]
            + [{"source": source, "title": f"s{i}", "status": "SKIPPED"} for i in range(skipped)])


def test_tally_ignores_skipped():
    assert tally(updates("A", 2, 3, skipped=5))["A"] == {"failed": 2, "checked": 5, "titles": ["f0", "f1"]}


def test_alert_after_two_updates_and_once():
    state, broke, fixed = evaluate({}, tally(updates("Kagane", 15, 0)), 3)
    assert broke == [] and state["Kagane"]["streak"] == 1
    state, broke, _ = evaluate(state, tally(updates("Kagane", 15, 0)), 3)
    assert broke == ["Kagane"]
    state, broke, fixed = evaluate(state, tally(updates("Kagane", 15, 0)), 3)
    assert broke == [] and fixed == []
    state, _, fixed = evaluate(state, tally(updates("Kagane", 0, 1)), 3)      # one manga updated: proves little
    assert fixed == [] and "Kagane" in state
    state, _, fixed = evaluate(state, tally(updates("Kagane", 0, 10)), 3)
    assert fixed == ["Kagane"] and state == {}


def test_a_few_failures_among_many_are_not_an_outage():
    state, broke, _ = evaluate({}, tally(updates("MangaFire", 3, 50)), 3)
    assert state == {} and broke == []


class Suwayomi:
    def __init__(self):
        self.stamp, self.running, self.updates = 1, False, updates("Kagane", 4, 0)

    async def update_status(self):
        return {"stamp": self.stamp, "running": self.running, "updates": self.updates}


class Outbox:
    def __init__(self):
        self.sent = []

    async def enqueue_raw(self, **kw):
        self.sent.append(kw)
        return 1


async def test_run_reads_each_update_once(env):
    suwa, outbox = Suwayomi(), Outbox()
    health = SourceHealth(sessionmaker=env.sm, suwayomi=suwa, settings=env.settings, outbox=outbox)
    await health.run()
    await health.run()                                  # the same update again must not count twice
    assert outbox.sent == [] and await health.failing() == []
    suwa.stamp, suwa.running = 2, True
    await health.run()
    assert outbox.sent == []
    suwa.running = False
    await health.run()
    (sent,) = outbox.sent
    assert sent["target"] == "Double_Chapters" and "Kagane: 4 of 4" in sent["message"]["message"]
    assert [r["source"] for r in await health.failing()] == ["Kagane"]
