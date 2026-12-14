import pytest


async def test_health_is_public(anon):
    r = await anon.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


async def test_auth_and_roles(anon, viewer, client, tmp_path):
    assert (await anon.get("/api/libraries")).status_code == 401
    assert (await viewer.get("/api/libraries")).status_code == 200
    body = {"name": "R", "category_rule": "Regular", "path": str(tmp_path)}
    assert (await viewer.post("/api/libraries", json=body)).status_code == 403
    assert (await client.post("/api/libraries", json=body)).status_code == 201
    assert (await viewer.get("/api/discovery/kavita-libraries")).status_code == 403
    assert (await viewer.put("/api/settings", json={})).status_code == 403
    wrong = await anon.get("/api/libraries", auth=("admin", "wrong"))
    assert wrong.status_code == 401


async def test_library_crud_and_validation(client, tmp_path):
    good = tmp_path / "Regular"
    good.mkdir()
    body = {"name": "Regular", "category_rule": "Regular", "kavita_library_id": 1, "path": str(good),
            "type": "manga", "notify_topic": "manga"}
    r = await client.post("/api/libraries", json=body)
    assert r.status_code == 201
    lib = r.json()
    assert lib["id"] == 1 and lib["enabled"] is True and lib["notify_topic"] == "manga"

    dup = await client.post("/api/libraries", json=body)
    assert dup.status_code == 409

    missing = await client.post("/api/libraries", json={**body, "category_rule": "X", "path": str(tmp_path / "nope")})
    assert missing.status_code == 422 and "does not exist" in missing.json()["detail"][0]
    rel = await client.post("/api/libraries", json={**body, "category_rule": "X", "path": "rel"})
    assert rel.status_code == 422
    badtype = await client.post("/api/libraries", json={**body, "category_rule": "X", "type": "comic"})
    assert badtype.status_code == 422
    blank = await client.post("/api/libraries", json={**body, "category_rule": "  "})
    assert blank.status_code == 422

    assert (await client.get(f"/api/libraries/{lib['id']}")).json()["name"] == "Regular"
    assert (await client.get("/api/libraries/99")).status_code == 404

    novels = tmp_path / "Novels"
    novels.mkdir()
    patched = await client.patch(f"/api/libraries/{lib['id']}",
                                 json={"path": str(novels), "type": "novel", "enabled": False, "notify_topic": None})
    assert patched.status_code == 200
    out = patched.json()
    assert (out["path"], out["type"], out["enabled"], out["notify_topic"]) == (str(novels), "novel", False, None)
    assert out["category_rule"] == "Regular"  # untouched
    assert (await client.patch(f"/api/libraries/{lib['id']}", json={"path": str(tmp_path / "gone")})).status_code == 422
    assert (await client.patch(f"/api/libraries/{lib['id']}", json={"type": None})).status_code == 422
    assert (await client.patch("/api/libraries/99", json={"enabled": True})).status_code == 404

    other = await client.post("/api/libraries", json={**body, "category_rule": "Other"})
    clash = await client.patch(f"/api/libraries/{other.json()['id']}", json={"category_rule": "Regular"})
    assert clash.status_code == 409

    assert len((await client.get("/api/libraries")).json()) == 2
    assert (await client.delete(f"/api/libraries/{lib['id']}")).status_code == 204
    assert (await client.delete(f"/api/libraries/{lib['id']}")).status_code == 404
    assert len((await client.get("/api/libraries")).json()) == 1


async def test_discovery_flags_unmapped(client, tmp_path):
    kav = (await client.get("/api/discovery/kavita-libraries")).json()
    assert [(k["id"], k["mapped"]) for k in kav] == [(1, False), (2, False)]
    swy = (await client.get("/api/discovery/suwayomi-categories")).json()
    assert [(c["name"], c["mapped"]) for c in swy] == [("Regular", False), ("Novels", False), ("Adult", False)]

    (tmp_path / "r").mkdir()
    (tmp_path / "a").mkdir()
    r1 = await client.post("/api/libraries", json={"name": "Regular", "category_rule": "regular",
                                                    "kavita_library_id": 1, "path": str(tmp_path / "r")})
    await client.post("/api/libraries", json={"name": "Adult", "category_rule": "Adul*", "path": str(tmp_path / "a")})

    kav = (await client.get("/api/discovery/kavita-libraries")).json()
    assert [(k["id"], k["mapped"], k["mapping_id"]) for k in kav] == [(1, True, r1.json()["id"]), (2, False, None)]
    swy = (await client.get("/api/discovery/suwayomi-categories")).json()
    assert {c["name"]: c["mapped"] for c in swy} == {"Regular": True, "Novels": False, "Adult": True}
    only = (await client.get("/api/discovery/suwayomi-categories", params={"unmapped_only": "true"})).json()
    assert [c["name"] for c in only] == ["Novels"]
    only = (await client.get("/api/discovery/kavita-libraries", params={"unmapped_only": "true"})).json()
    assert [k["id"] for k in only] == [2]


async def test_discovery_reports_upstream_failure(client, sstate):
    sstate["status"] = 500
    r = await client.get("/api/discovery/suwayomi-categories")
    assert r.status_code == 502 and "HTTP 500" in r.json()["detail"]


async def test_settings_api(client, viewer):
    assert (await viewer.get("/api/settings")).json()["run.interval_minutes"] == 15
    r = await client.put("/api/settings", json={"run.interval_minutes": 20})
    assert r.status_code == 200 and r.json()["run.interval_minutes"] == 20
    assert (await client.put("/api/settings", json={"bogus": 1})).status_code == 422


async def test_jobs_api(client, viewer):
    jobs = (await viewer.get("/api/jobs")).json()
    names = [j["name"] for j in jobs]
    assert names[:4] == ["refresh-series-cache", "alias-sync", "pipeline", "pipeline-followup"] and "outbox" in names
    assert {"dc-scan", "dc-trash", "dc-digest", "missing"} <= set(names)
    assert (await client.post("/api/jobs/nope/run")).status_code == 404
    assert (await viewer.post("/api/jobs/refresh-series-cache/run")).status_code == 403
    r = await client.post("/api/jobs/refresh-series-cache/run")
    assert r.status_code == 202
    runs = (await viewer.get("/api/jobs/runs")).json()
    assert runs[0]["id"] == r.json()["run_id"] and runs[0]["status"] == "ok"
    assert runs[0]["details"] == {"kavita": 1, "suwayomi": 1}
