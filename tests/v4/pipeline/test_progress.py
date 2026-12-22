"""Live progress of the sort run, shown on the Updates page."""
from .conftest import make_cbz, sm_


async def test_progress_counts_each_manga_and_clears(env):
    for name in ("A", "B"):
        make_cbz(env.downloads / "Src" / name / "1.cbz", name, "1")
    env.suwa.mangas = [sm_(1, "A", ["Regular"]), sm_(2, "B", ["Regular"])]
    seen = []
    decide = env.pipe.decide

    async def spy(folder, rc):
        seen.append(dict(env.pipe.progress))
        if len(seen) == 2:
            raise RuntimeError("boom")
        return await decide(folder, rc)
    env.pipe.decide = spy

    out = await env.run()

    assert [(p["stage"], p["done"], p["total"]) for p in seen] == [("Sorting", 0, 2), ("Sorting", 1, 2)]
    assert seen[0]["current"] in ("A", "B")
    assert len(out["errors"]) == 1 and env.pipe.progress is None
