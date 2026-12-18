"""Storage: retention, staying under the target share of the database plan, the import guard and deleting CRM data."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import crm
import storage

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


def ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


def fake_usage(monkeypatch, pcts):
    """Usage readings in turn (the last repeats)."""
    seq = list(pcts)

    async def usage(fresh=False):
        p = seq.pop(0) if len(seq) > 1 else seq[0]
        return {"used_bytes": int(p * 512 * storage.MB / 100), "used_mb": round(p * 5.12, 1), "pct": p, "limit_mb": 512, "target_pct": 55,
                "ceiling_pct": 60, "room_mb": round((60 - p) * 5.12, 1)}
    monkeypatch.setattr(storage, "usage", usage)


def test_normal_retention_keeps_recent_records(app, monkeypatch):
    _, db = app
    fake_usage(monkeypatch, [30])
    run(db.ops_runs.insert_many([{"job": "x", "status": "ok", "started_at": ago(100).isoformat()},
                                 {"job": "x", "status": "ok", "started_at": ago(2).isoformat()},
                                 {"job": "x", "status": "running", "started_at": ago(100).isoformat()}]))
    run(db.web_cache.insert_many([{"key": "old", "at": ago(40)}, {"key": "new", "at": ago(1)}]))
    run(db.leads.insert_one({"id": "keep-lead", "email": "k@x.example", "created_at": ago(3000).isoformat()}))
    state = run(storage.housekeep("test"))
    assert state["removed"]["ops_runs"] == 1 and state["removed"]["web_cache"] == 1
    assert run(db.ops_runs.count_documents({"status": "running"})) == 1  # a running job is never removed
    assert run(db.leads.find_one({"id": "keep-lead"}))  # business records are never pruned
    assert not state["shortened"]


def test_over_target_shortens_least_valuable_first_and_stops_at_target(app, monkeypatch):
    _, db = app
    run(db.seo_cache.insert_many([{"kind": "k", "key": f"s{i}", "at": ago(20).isoformat()} for i in range(3)]))
    run(db.llm_calls.insert_one({"at_dt": ago(300), "agent": "x"}))
    # 70% before; after the first shortened rule removes something, 50%.
    fake_usage(monkeypatch, [70, 70, 50])
    state = run(storage.housekeep("test"))
    assert "seo_cache" in state["shortened"] and "llm_calls" not in state["shortened"]
    assert run(db.llm_calls.count_documents({})) == 1  # the AI call log, last in line, was not touched


def test_import_needs_room_and_pauses_at_the_ceiling(app, monkeypatch):
    fake_usage(monkeypatch, [50])
    small, big = run(storage.room_for("company", 1000)), run(storage.room_for("contact", 200000))
    assert small["ok"] and not big["ok"] and big["need_mb"] > 100
    fake_usage(monkeypatch, [61])
    with pytest.raises(storage.StorageFull):
        run(storage.check_ceiling())


def test_owner_only_and_crm_data_can_be_deleted(app, monkeypatch):
    client, db = app
    fake_usage(monkeypatch, [40])
    run(db.crm_contacts.insert_one({"id": "c1", "email": "a@b.example"}))
    run(db.crm_deals.insert_one({"id": "d1", "name": "x"}))
    run(db.companies.insert_one({"id": "radar-1", "name": "R", "crm": {"company_id": "x"}}))
    run(db.settings.update_one({"key": "crm"}, {"$set": {"key": "crm", "cooling_off_days": 30}}, upsert=True))
    assert client.get("/api/admin/storage").status_code == 200
    r = client.post("/api/admin/storage/crm/delete", json={"confirm": "yes"})
    assert r.status_code == 422
    assert client.post("/api/admin/storage/crm/delete", json={"confirm": "DELETE CRM DATA"}).status_code == 200
    assert not run(db.crm_contacts.count_documents({})) and not run(db.crm_deals.count_documents({}))
    assert "crm" not in run(db.companies.find_one({"id": "radar-1"}))
    assert run(db.settings.find_one({"key": "crm"}))["cooling_off_days"] == 30  # rules kept
    # another admin doesn't see storage at all
    a = client.post("/api/admin/users", json={"email": "other.admin@example.com", "name": "Other Admin", "role": "admin"})
    assert a.status_code == 201, a.text
    import server
    other = TestClient(server.app)
    tok = other.post("/api/auth/login", json={"email": "other.admin@example.com", "password": a.json()["temporary_password"]}).json()["access_token"]
    other.headers.update({"Authorization": f"Bearer {tok}"})
    assert other.get("/api/admin/storage").status_code == 404
    assert TestClient(server.app).get("/api/admin/storage").status_code == 401  # signed out


def test_start_up_never_deletes_crm_data(app, monkeypatch):
    # The one-time purge of 17 Dec 2026 is gone: a restart keeps every CRM record, marker or not (spec §6).
    _, db = app
    fake_usage(monkeypatch, [40])

    async def no_wait(_):
        return None
    monkeypatch.setattr(storage.asyncio, "sleep", no_wait)
    run(db.settings.delete_one({"key": "storage_migrations"}))
    run(db.crm_companies.insert_one({"id": "co1", "name": "Kept import"}))
    run(storage.startup_tasks())
    run(storage.startup_tasks())
    assert run(db.crm_companies.count_documents({"id": "co1"})) == 1
    assert not hasattr(storage, "ONE_TIME")


def test_imports_do_not_wait_for_a_clean_up_marker(app, monkeypatch):
    client, db = app
    fake_usage(monkeypatch, [40])
    run(db.settings.delete_one({"key": "storage_migrations"}))
    up = client.post("/api/admin/crm/uploads", json={"filename": "c.csv", "size": 20}).json()
    client.put(f"/api/admin/crm/uploads/{up['id']}", params={"offset": 0}, content=b"Company name\nAcme\n")
    assert client.post(f"/api/admin/crm/uploads/{up['id']}/import", json={"object": "company"}).status_code == 200


def test_owner_delete_resets_the_digiprise_pull(app, monkeypatch):
    client, db = app
    fake_usage(monkeypatch, [40])
    run(db.settings.update_one({"key": "digiprise_connection"}, {"$set": {"state.watermark": {"deal": "2026-12-01T00:00:00"}}}, upsert=True))
    run(db.crm_external_ids.insert_one({"obj": "deal", "system": "digiprise", "external_id": "1", "markhub_id": "gone"}))
    r = client.post("/api/admin/storage/crm/delete", json={"confirm": "DELETE CRM DATA"})
    assert r.status_code == 200, r.text
    assert not (run(db.settings.find_one({"key": "digiprise_connection"})).get("state") or {}).get("watermark")
    assert not run(db.crm_external_ids.count_documents({}))
