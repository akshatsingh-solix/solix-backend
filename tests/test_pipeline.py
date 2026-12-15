"""The EchoLocate journey read (pipeline.py): stages in order, gates with the spec's IDs, work waiting on a
person, connector sync state, and the access rule (a feature the user can't see comes back locked).

Invented companies and people only."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


@pytest.fixture(scope="module")
def env(isolated_app):
    client, db = isolated_app

    async def seed():
        await db.companies.insert_many([
            {"id": "acme", "name": "Acme Archive Ltd", "signal_count": 3, "score": 42, "status": "ready", "strength": "Strong", "owner": None, "excluded_reason": None, "surge": True},
            {"id": "beta", "name": "Beta Records plc", "signal_count": 1, "score": 12, "status": "new", "strength": "Weak", "owner": "rep@example.com", "excluded_reason": None},
            {"id": "gamma", "name": "Gamma Customer Co", "signal_count": 2, "score": 50, "status": "new", "excluded_reason": "Existing customer"},
        ])
        await db.company_signals.insert_one({"id": "s1", "company_id": "acme", "first_seen_at": _ago(2)})
        await db.contacts.insert_many([
            {"id": "c1", "company_id": "acme", "email": "pat@acme.example", "email_status": "valid", "created_at": _ago(1)},
            {"id": "c2", "company_id": "acme", "email": None, "email_status": "missing", "created_at": _ago(1)},
        ])
        await db.radar_research.insert_one({"id": "r1", "company_id": "acme", "status": "draft"})
        await db.enrollments.insert_many([
            {"id": "e1", "contact_id": "c1", "status": "pending_approval", "created_at": _ago(72), "grounding": {"ok": False}},
            {"id": "e2", "contact_id": "c1", "status": "active", "created_at": _ago(5)},
        ])
        await db.reply_log.insert_many([
            {"id": "rp1", "label": "needs_review", "review": {"status": "open"}, "received_at": _ago(30)},
            {"id": "rp2", "label": "interested", "received_at": _ago(3)},
        ])
        await db.leads.insert_one({"id": "l1", "email": "pat@acme.example", "tags": ["outbound"], "stage": "mql"})
        await db.webhook_events.insert_one({"id": "w1", "source": "instantly", "received_at": _ago(1)})

    run(seed())
    return client


def test_stages_follow_the_journey_with_spec_gate_ids(env):
    body = env.get("/api/admin/pipeline").json()
    assert [s["key"] for s in body["stages"]] == ["detect", "qualify", "compose", "send", "respond", "learn"]
    gate_ids = [g["id"] for s in body["stages"] for g in s["gates"]]
    for gid in ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9", "G10", "G11"):
        assert gid in gate_ids
    by = {s["key"]: s for s in body["stages"]}
    m = {x["key"]: x["value"] for x in by["detect"]["metrics"]}
    assert m["accounts"] == 3 and m["signals_7d"] == 1 and m["surging"] == 1 and m["contacts"] == 2
    q = {x["key"]: x["value"] for x in by["qualify"]["metrics"]}
    assert q["ready"] == 1 and q["above_floor"] == 1  # gamma is excluded, beta under the floor
    assert q["held"] == 1


def test_work_waiting_on_a_person_is_ranked_and_linked(env):
    body = env.get("/api/admin/pipeline").json()
    labels = {t["label"]: t for t in body["todo"]}
    assert labels["Drafts to approve"]["n"] == 1 and labels["Drafts to approve"]["tone"] == "fail"  # older than 48 h
    assert labels["Replies a person must classify"]["link"] == "/admin/outbound?tab=review"
    assert labels["Deep dives waiting for review"]["link"] == "/admin/radar?tab=review"
    assert labels["Strong accounts with no owner"]["n"] == 1
    tones = [t["tone"] for t in body["todo"]]
    assert tones == sorted(tones, key=lambda t: {"fail": 0, "warn": 1, "info": 2}[t])  # most urgent first


def test_kill_switch_blocks_without_a_signed_lia(env):
    by = {s["key"]: s for s in env.get("/api/admin/pipeline").json()["stages"]}
    g7 = next(g for g in by["send"]["gates"] if g["id"] == "G7")
    assert g7["state"] == "block"
    g6 = next(g for g in by["compose"]["gates"] if g["id"] == "G6")
    assert g6["state"] == "warn"  # the oldest draft is over 48 hours


def test_connectors_report_sync_state(env):
    rows = {c["key"]: c for c in env.get("/api/admin/pipeline").json()["connectors"]}
    assert {"radar", "seamless", "instantly", "dripify", "digiprise", "slack", "llm"} <= set(rows)
    assert rows["digiprise"]["status"] == "off"  # no URL configured in tests
    assert rows["instantly"]["status"] == "off"  # no API key, even though a webhook arrived
    assert rows["radar"]["direction"] == "in" and rows["digiprise"]["direction"] == "out"


def test_badges_count_what_waits(env):
    b = env.get("/api/admin/pipeline/badges").json()
    assert b["approvals"] == 1 and b["review"] == 1 and b["dives"] == 1
    assert b["pipeline"] == 3


def test_features_a_user_cannot_see_come_back_locked(env):
    import server

    r = env.post("/api/admin/users", json={"email": "editor@example.com", "name": "Ed Itor", "role": "editor"})
    assert r.status_code == 201, r.text
    c = TestClient(server.app)
    tok = c.post("/api/auth/login", json={"email": "editor@example.com", "password": r.json()["temporary_password"]}).json()["access_token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    uid = r.json()["user"]["id"]
    env.put(f"/api/admin/access/users/{uid}", json={"access": {"outbound": "none", "radar": "none", "compliance": "none"}})
    body = c.get("/api/admin/pipeline").json()
    assert all(s["locked"] and not s["metrics"] for s in body["stages"])
    assert body["control"] is None and body["todo"] == []
    assert "approvals" not in c.get("/api/admin/pipeline/badges").json()
