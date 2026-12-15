"""Gaps closed against the EchoLocate engineering spec (Nov 2026): weight changes a person approves (§12 step 7),
BDR auto-assign on hand-off (step 16), the confidence gate's buyer role and company size (G3), the Europe
per-account cap (G10), the sender refusing unapproved drafts (§3 state machine), the Priority 24-hour service level,
sequence lint (§10), and the go-live readiness list. Invented companies and people only."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


@pytest.fixture(scope="module")
def env(isolated_app):
    return isolated_app


# --- Learning: proposals wait for a person ----------------------------------------------------------------------

def test_weights_are_proposed_then_approved(env):
    client, db = env
    import outbound
    import radar_service as rs

    async def seed():
        await db.settings.delete_many({"key": "learning"})
        rows = []
        for i in range(30):
            good = i < 12
            rows.append({"id": f"lc{i}", "name": f"Invented Learn {i}", "status": "replied" if good else "not_a_fit",
                         "signal_types": ["competitor_job"] if good else ["news"]})
        await db.companies.insert_many(rows)
    run(seed())

    async def seed_types():
        for i in range(30):
            await db.companies.update_one({"id": f"lc{i}"}, {"$set": {"signal_types": ["competitor_job"] if i < 12 else ["news"],
                                                                      "status": "replied" if i < 12 else "not_a_fit"}})
    before = run(rs.radar_settings()).get("weights")
    counts = run(outbound.learn())
    assert counts.get("proposed", 0) >= 1 and not counts.get("changed")
    assert run(rs.radar_settings()).get("weights") == before  # nothing applied yet
    state = client.get("/api/admin/outbound/learn").json()
    prop = state["proposal"]
    assert prop["status"] == "pending" and prop["weights"] and state["auto_apply"] is False
    journey = client.get("/api/admin/pipeline").json()
    learn = next(s for s in journey["stages"] if s["key"] == "learn")
    assert learn["gates"][0]["state"] == "warn" and any("Signal-weight" in t["label"] for t in journey["todo"])
    r = client.post(f"/api/admin/outbound/learn/proposals/{prop['id']}", json={"approve": True})
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["decided_by"]
    assert run(rs.radar_settings()).get("weights") == prop["weights"]
    assert client.post(f"/api/admin/outbound/learn/proposals/{prop['id']}", json={"approve": True}).status_code == 409  # decided once
    # With auto-apply switched on, the next run applies straight away and records what it replaced.
    client.put("/api/admin/outbound/learn/settings", json={"auto_apply": True})
    run(seed_types())  # approving recomputed the accounts from their (absent) signals
    assert run(outbound.learn()).get("changed", 0) >= 1
    assert client.get("/api/admin/outbound/learn").json()["history"][-1]["by"].startswith("learning")
    run(db.companies.delete_many({"id": {"$regex": "^lc"}}))
    client.put("/api/admin/outbound/learn/settings", json={"auto_apply": False})


# --- Confidence gate and caps ------------------------------------------------------------------------------------

def _company(db, cid, **extra):
    doc = {"id": cid, "name": f"Invented {cid}", "signal_count": 3, "score": 60, "status": "ready", "excluded_reason": None, "owner": None,
           "hq": {"country": "United States", "location": "Austin, TX"}, **extra}
    run(db.companies.insert_one(dict(doc)))
    return doc


def _contact(cid, company_id, title="Chief Information Officer", country="United States"):
    return {"id": cid, "name": "Pat Invented", "email": f"{cid}@invented.example", "title": title, "company_id": company_id, "email_status": "valid",
            "lawful_basis": "legitimate_interest", "country": country}


def test_confidence_gate_needs_a_buyer_role_and_a_company_size(env):
    client, db = env
    import compliance
    sized = _company(db, "g3-sized", employees=8000)
    unsized = _company(db, "g3-unsized")
    reasons = lambda c, co: run(compliance.gate(c, co))["reasons"]  # noqa: E731
    assert not any("buyer role" in r or "company size" in r for r in reasons(_contact("g3a", sized["id"]), sized))
    assert any("not a buyer role" in r for r in reasons(_contact("g3b", sized["id"], title="Senior Account Executive"), sized))
    assert any("not a buyer role" in r for r in reasons(_contact("g3c", sized["id"], title="Talent Acquisition Partner"), sized))
    assert not any("buyer role" in r for r in reasons(_contact("g3d", sized["id"], title="Assistant Director, IT Infrastructure"), sized))
    assert any("company size" in r for r in reasons(_contact("g3e", unsized["id"]), unsized))


def test_europe_caps_emails_per_account(env):
    client, db = env
    import compliance
    uk = _company(db, "g10-uk", employees=5000, hq={"country": "United Kingdom", "location": "Leeds"})
    run(db.sends.insert_many([{"id": f"g10-{i}", "company_id": uk["id"], "channel": "email", "sent_at": _ago(1)} for i in range(100)]))
    r = run(compliance.gate(_contact("g10c", uk["id"], country="United Kingdom"), uk))["reasons"]
    assert any("Europe cap is 100" in x for x in r)
    us = _company(db, "g10-us", employees=5000)
    run(db.sends.insert_many([{"id": f"g10u-{i}", "company_id": us["id"], "channel": "email", "sent_at": _ago(1)} for i in range(100)]))
    assert not any("Europe cap" in x for x in run(compliance.gate(_contact("g10d", us["id"]), us))["reasons"])


# --- The sender refuses unapproved drafts --------------------------------------------------------------------------

def test_sender_refuses_a_draft_nobody_approved(env):
    client, db = env
    import compliance
    import outbound
    run(db.contacts.insert_one({"id": "na-c", "email": "na@invented.example", "name": "No Approval"}))
    run(db.enrollments.insert_one({"id": "na-e", "contact_id": "na-c", "company_id": None, "sequence_id": "x", "variant": "A", "step_index": 0, "status": "scheduled",
                                   "provider": "dry_run", "steps": [{"day": 0, "subject": "Hi", "body": "Hello"}], "history": []}))
    settings = run(compliance.outbound_settings())
    assert settings.get("approval_required", True)
    enr = run(db.enrollments.find_one({"id": "na-e"}, {"_id": 0}))
    assert run(outbound.send_step(enr, settings)) == "held"
    assert run(db.enrollments.find_one({"id": "na-e"}))["status"] == "pending_approval"
    assert run(db.sends.count_documents({"enrollment_id": "na-e"})) == 0


# --- BDR auto-assign ----------------------------------------------------------------------------------------------

def test_positive_reply_assigns_the_owners_bdr(env):
    client, db = env
    import outbound
    import radar_service as rs
    run(rs.ensure_territory_atlas())
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    co = _company(db, "bdr-co", employees=9000, owner=team["Andy Hebert"], owner_name="Andy Hebert", hq={"country": "United States", "location": "Boston, MA"})
    contact = {**_contact("bdr-c", co["id"]), "email": "bdr-person@invented.example"}
    run(db.contacts.insert_one(dict(contact)))
    rec = run(outbound.handle_reply(contact, "Interested, tell me more", source="test", label="interested"))
    lead = run(db.leads.find_one({"email": "bdr-person@invented.example"}, {"_id": 0}))
    assert lead["owner"] == team["Andy Hebert"] and lead["bdr"] == "Miranda Fernandez" and lead["bdr_email"] == team["Miranda Fernandez"]
    alerts = run(db.ops_outbox.find({"event": "reply_alert"}, {"_id": 0}).to_list(20))
    assert {a["payload"]["to"] for a in alerts} >= {team["Andy Hebert"], team["Miranda Fernandez"]}
    assert rec["label"] == "interested"


# --- Priority service level ---------------------------------------------------------------------------------------

def test_strong_account_waiting_over_a_day_is_flagged(env):
    client, db = env
    _company(db, "sla-co", employees=7000, strength="Strong", strength_since=_ago(30), status="ready")
    journey = client.get("/api/admin/pipeline").json()
    qualify = next(s for s in journey["stages"] if s["key"] == "qualify")
    sla = next(g for g in qualify["gates"] if g["id"] == "SLA")
    assert sla["state"] == "warn" and any("24 hours" in t["label"] for t in journey["todo"])


def test_recompute_stamps_when_the_tier_changed():
    import radar_model as rm
    import radar_service as rs
    tier = rs._compute({"id": "x", "name": "Invented Tier"}, [], None, False, [], rm.DEFAULT_TERRITORIES, [], {}, 30)["strength"]
    old = "2020-01-01T00:00:00+00:00"
    same = rs._compute({"id": "x", "name": "Invented Tier", "strength": tier, "strength_since": old}, [], None, False, [], rm.DEFAULT_TERRITORIES, [], {}, 30)
    moved = rs._compute({"id": "x", "name": "Invented Tier", "strength": "Strong" if tier != "Strong" else "Weak", "strength_since": old}, [], None, False, [], rm.DEFAULT_TERRITORIES, [], {}, 30)
    assert same["strength_since"] == old and moved["strength_since"] > old


# --- Sequence lint and the plain first email ----------------------------------------------------------------------

def test_first_email_has_no_link_and_lint_flags_one():
    import outbound
    first = outbound.PERSONA_SEQUENCE["steps"][0]
    assert "{resource_link}" not in first["body_a"] + first["body_b"] and "http" not in first["body_a"] + first["body_b"]
    assert outbound.lint_sequence(outbound.PERSONA_SEQUENCE) == []
    bad = {"steps": [{"day": 0, "body_a": "See https://example.com"}, {"day": 1, "body_a": "again"}]}
    warnings = outbound.lint_sequence(bad)
    assert any("link" in w for w in warnings) and any("1 day(s) apart" in w for w in warnings)


def test_shipped_first_email_with_a_link_is_updated(env):
    client, db = env
    import outbound
    run(db.sequences.insert_one({"id": str(uuid.uuid4()), "name": outbound.PERSONA_SEQUENCE["name"], "steps": [{**outbound.PERSONA_SEQUENCE["steps"][0], "body_b": outbound.OLD_FIRST_B}]}))
    seqs = client.get("/api/admin/outbound/sequences").json()
    persona = [s for s in seqs if s["name"] == outbound.PERSONA_SEQUENCE["name"]]
    assert persona and all("{resource_link}" not in s["steps"][0]["body_b"] for s in persona) and all(s["warnings"] == [] for s in persona)


# --- Go-live readiness ---------------------------------------------------------------------------------------------

def test_readiness_separates_sandbox_from_live(env, monkeypatch):
    client, db = env
    import golive

    async def fake_auth(domain):
        return {"domain": domain, "looked_up": True, "spf": "v=spf1 include:_spf.google.com ~all", "dmarc": "v=DMARC1; p=none", "dmarc_policy": "none", "dkim_selectors": ["google"]}
    monkeypatch.setattr(golive, "domain_auth", fake_auth)
    monkeypatch.setenv("EMAIL_FROM", "outreach@invented-mail.example")
    r = client.get("/api/admin/pipeline/readiness").json()
    keys = {c["key"]: c for c in r["checks"]}
    assert {"platform", "sandbox", "live"} == {c["group"] for c in r["checks"]}
    assert r["mode"] == "sandbox" and keys["dry_run"]["state"] == "ok"
    assert r["live_ready"] is False and keys["lia"]["state"] == "fail" and keys["dpia"]["state"] == "fail" and keys["lia"]["fix"]
    assert keys["switch"]["state"] == "info"
    client.put("/api/admin/compliance/settings", json={"dpia_ref": "DPIA-2026-11"})
    assert "no completion date" in {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}["dpia"]["detail"]
    # Recording the DPIA in Compliance clears that check.
    client.put("/api/admin/compliance/settings", json={"dpia_ref": "DPIA-2026-11", "dpia_date": "2026-11-20", "ropa_ref": "RoPA-7"})
    assert {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}["dpia"]["state"] == "ok"


def test_domain_auth_reads_spf_dmarc_and_dkim(monkeypatch):
    import cache
    import golive
    records = {"invented-mail.example": ["v=spf1 -all"], "_dmarc.invented-mail.example": ["v=DMARC1; p=reject; rua=mailto:d@invented-mail.example"],
               "google._domainkey.invented-mail.example": ["v=DKIM1; k=rsa; p=MIIB"]}

    async def fake_txt(client, name):
        return records.get(name, [])
    monkeypatch.setattr(golive, "_txt", fake_txt)
    cache.clear()
    a = run(golive.domain_auth("invented-mail.example"))
    assert a["spf"] and a["dmarc_policy"] == "reject" and a["dkim_selectors"] == ["google"] and a["looked_up"]
