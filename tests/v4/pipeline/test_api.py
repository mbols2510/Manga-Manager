"""Pipeline endpoints and job registration in the app factory."""
from .conftest import make_cbz


async def test_pipeline_jobs_are_registered(client):
    names = {j["name"] for j in (await client.get("/api/jobs")).json()}
    assert {"pipeline", "pipeline-followup", "outbox", "refresh-series-cache"} <= names


async def test_preview_status_and_permissions(app, client, viewer, anon, tmp_path):
    downloads = tmp_path / "dl"
    downloads.mkdir()
    make_cbz(downloads / "Src" / "Mystery" / "1.cbz", "Mystery", "1")
    await app.state.settings_store.set_many({"paths.suwayomi_downloads": str(downloads)})
    out = (await viewer.get("/api/pipeline/preview")).json()
    assert out["dry_run"] and out["items"][0]["action"] == "skip" and out["would_move"] == 0
    status = (await viewer.get("/api/pipeline/status")).json()
    assert status["carries_pending"] == 0 and set(status["guard"]) == {"suwayomi", "kavita", "paths"}
    assert (await anon.get("/api/pipeline/preview")).status_code == 401
    assert (await viewer.post("/api/pipeline/updates/1/undo", json={})).status_code == 403
    assert (await client.post("/api/pipeline/updates/999/undo", json={})).status_code == 409
    assert (await client.post("/api/pipeline/updates/999/rerun", json={})).status_code == 409
