"""BE6: outbound, Radar and compliance fixes from MarkHub-how-it-works §7.

Outbound: the provider is chosen at send time, sends re-run the full gate, edits go back for approval, opener edits
reach the emails, A/B tests conclude, Instantly and Dripify stop when MarkHub pauses or stops, Instantly hand-offs carry
the footer and notice, the Instantly sending domain can be set, bounces and replies come back from Resend, an inbound
hook and IMAP. Compliance: stop buttons for every admin, the retention toggle for compliance, readable Art. 14
sources, erasure clears the outreach ledger. Radar: reps who see only their own accounts see only those everywhere,
provider tests are counted, cooldowns survive restarts, DNS fingerprints match whole names, intent size ranges,
draft deep dives, Digiprise "lost" ages out, Run now and the scheduled run, product fit from CRM wins, no crt.sh call
in tests. In-memory Mongo; invented people and companies only."""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")

import pytest
from fastapi.testclient import TestClient

import compliance
import database
import deliverability as dl
import ledger
import outbound

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


def db():
    return database.db


@pytest.fixture(scope="module")
def client(isolated_app):
    return isolated_app[0]


_ip = [10]


def _user(admin, email, role):
    r = admin.post("/api/admin/users", json={"email": email, "name": "Test Person", "role": role})
    assert r.status_code == 201, r.text
    c = TestClient(admin.app)
    _ip[0] += 1
    tok = c.post("/api/auth/login", json={"email": email, "password": r.json()["temporary_password"]}, headers={"X-Forwarded-For": f"192.0.2.{_ip[0]}"})
    assert tok.status_code == 200, tok.text
    c.headers.update({"Authorization": f"Bearer {tok.json()['access_token']}"})
    return c


async def _ok_gate(*a, **k):
    return {"ok": True, "reasons": [], "warnings": [], "region": "us", "policy": None}


def _contact(cid, email, **extra):
    run(db().contacts.update_one({"id": cid}, {"$setOnInsert": {"id": cid, "email": email, "name": "Pat Example", "first_name": "Pat", "title": "CIO",
                                                               "verified_at": "2099-01-01T00:00:00+00:00", "email_status": "valid", **extra}}, upsert=True))


def _enrollment(eid, cid, email, provider="dry_run", steps=2, **extra):
    _contact(cid, email)
    doc = {"id": eid, "contact_id": cid, "company_id": None, "sequence_id": "seq-be6", "variant": "A", "step_index": 0, "status": "active", "provider": provider,
           "approved_by": "reviewer@example.com", "email": email, "opener": "Opening line about records.", "channel": "email",
           "steps": [{"subject": f"s{i}", "body": f"Hi Pat,\n\nOpening line about records.\n\nb{i}", "day": i * 3} for i in range(steps)], "history": [], **extra}
    run(db().enrollments.insert_one(dict(doc)))
    return doc


def _settings(**kw):
    return {**run(compliance.outbound_settings()), **kw}


# --- provider chosen at send time ----------------------------------------------------------------------------------

def test_a_dry_run_enrollment_goes_out_for_real_once_sending_is_live(client, monkeypatch):
    import emailer
    sent = []

    async def fake_send(**kw):
        sent.append(kw["to"])
        return "<m-1@mail.example>"
    monkeypatch.setattr(emailer, "send_email", fake_send)
    monkeypatch.setattr(compliance, "gate", _ok_gate)
    enr = _enrollment("p-dry", "p-dry-c", "dry@initech.example", provider="dry_run")
    # Enrolled and stepped while sending was a dry run: simulated, reached nobody, account and ledger untouched.
    assert run(outbound.send_step(dict(enr), _settings(provider="dry_run"))) == "simulated"
    assert not run(ledger.entry({"email": "dry@initech.example"}))
    e = run(db().enrollments.find_one({"id": "p-dry"}, {"_id": 0}))
    assert e["step_index"] == 1
    # Go-live: the same enrollment now sends through SMTP, from the first step (the simulated one never arrived).
    monkeypatch.setenv("OUTBOUND_LIVE_SENDING", "1")
    run(db().enrollments.update_one({"id": "p-dry"}, {"$set": {"claim_until": None}}))
    e = run(db().enrollments.find_one({"id": "p-dry"}, {"_id": 0}))
    assert run(outbound.send_step(e, _settings(provider="smtp"))) == "sent"
    assert sent == ["dry@initech.example"]
    e = run(db().enrollments.find_one({"id": "p-dry"}, {"_id": 0}))
    assert e["provider"] == "smtp" and e["step_index"] == 1
    rows = run(db().sends.find({"enrollment_id": "p-dry"}, {"_id": 0}).to_list(5))
    assert len(rows) == 1 and rows[0]["status"] == "sent" and rows[0]["provider"] == "smtp"  # took the simulated row's place
    assert run(ledger.entry({"email": "dry@initech.example"}))


def test_a_started_live_sequence_keeps_its_provider():
    enr = {"provider": "smtp", "first_sent_at": "2026-12-01T09:00:00+00:00", "channel": "email"}
    assert outbound.resolve_provider(enr, {}, {"provider": "instantly"}) == "smtp"
    assert outbound.resolve_provider({"provider": "dry_run"}, {"provider": "instantly"}, {"provider": "smtp"}) == "instantly"
    assert outbound.resolve_provider({"channel": "linkedin"}, {}, {"provider": "smtp"}) == "dripify"


def test_sends_rerun_the_full_gate(client):
    # No account, no LIA: the gate that approval ran is run again at send time, and the send is held for a person.
    enr = _enrollment("p-gate", "p-gate-c", "gate@initech.example")
    assert run(outbound.send_step(dict(enr), _settings())) == "held"
    e = run(db().enrollments.find_one({"id": "p-gate"}, {"_id": 0}))
    assert e["status"] == "paused" and e["paused_from"] == "active" and "Held at send time" in e["history"][-1]["detail"]
    assert "Legitimate Interest" in e["history"][-1]["detail"] or "Not linked to an account" in e["history"][-1]["detail"]
    assert run(db().sends.count_documents({"enrollment_id": "p-gate"})) == 0


# --- edits ----------------------------------------------------------------------------------------------------------

def test_an_edit_sends_an_approved_draft_back_for_approval(client):
    _enrollment("p-edit", "p-edit-c", "edit@initech.example", status="scheduled", approved_at="2026-12-01T00:00:00+00:00",
                approval_record={"by": "reviewer@example.com"})
    r = client.patch("/api/admin/outbound/enrollments/p-edit", json={"action": "edit", "opener": "A new opening line about retention."})
    assert r.status_code == 200, r.text
    e = r.json()
    assert e["status"] == "pending_approval" and e["approved_by"] is None and e["approval_record"] is None
    # The opener lives in the email bodies SMTP sends: it changed there too.
    assert all("A new opening line about retention." in s["body"] and "Opening line about records." not in s["body"] for s in e["steps"])


def test_a_sending_sequence_cannot_be_edited(client):
    _enrollment("p-run", "p-run-c", "run@initech.example", first_sent_at="2026-12-01T09:00:00+00:00", step_index=1)
    r = client.patch("/api/admin/outbound/enrollments/p-run", json={"action": "edit", "opener": "Changed."})
    assert r.status_code == 409
    _enrollment("p-stop", "p-stop-c", "stop@initech.example", status="stopped")
    assert client.patch("/api/admin/outbound/enrollments/p-stop", json={"action": "edit", "opener": "Changed."}).status_code == 409


# --- Instantly and Dripify stop when MarkHub does ------------------------------------------------------------------

def _handed(eid, cid, email, provider="instantly", **extra):
    return _enrollment(eid, cid, email, provider=provider, handed_off_at="2026-12-01T09:00:00+00:00", step_index=2, first_sent_at="2026-12-01T09:00:00+00:00",
                       instantly_campaign="camp-1", **extra)


def test_pause_and_stop_reach_instantly(client):
    _handed("p-inst", "p-inst-c", "inst@initech.example")
    client.patch("/api/admin/outbound/enrollments/p-inst", json={"action": "pause", "reason": "Customer asked for a break"})
    item = run(db().ops_outbox.find_one({"target": "instantly_remove", "payload.enrollment_id": "p-inst"}, {"_id": 0}))
    assert item and item["payload"]["email"] == "inst@initech.example" and item["payload"]["campaign"] == "camp-1"
    e = run(db().enrollments.find_one({"id": "p-inst"}, {"_id": 0}))
    assert e["provider_removed_at"]
    # Instantly had reported step 1 sent: resuming hands over from step 2.
    run(db().sends.insert_one({"id": "p-inst-s1", "idem_key": "p-inst:1", "enrollment_id": "p-inst", "status": "delivered", "step": 1, "email": "inst@initech.example",
                               "sent_at": "2026-12-01T09:00:00+00:00"}))
    e = client.patch("/api/admin/outbound/enrollments/p-inst", json={"action": "resume"}).json()
    assert e["status"] == "active" and e["handed_off_at"] is None and e["step_index"] == 1


def test_objection_ooo_and_inbound_reach_the_provider(client, monkeypatch):
    _handed("p-obj", "p-obj-c", "obj@initech.example")
    c = run(db().contacts.find_one({"id": "p-obj-c"}, {"_id": 0}))
    run(outbound.handle_reply(c, "Not now, maybe next year.", source="manual", label="objection"))
    assert run(db().ops_outbox.find_one({"target": "instantly_remove", "payload.enrollment_id": "p-obj"}))
    _handed("p-ooo", "p-ooo-c", "ooo@initech.example")
    c = run(db().contacts.find_one({"id": "p-ooo-c"}, {"_id": 0}))
    run(outbound.handle_reply(c, "I am out of the office until Monday.", source="manual", label="ooo"))
    assert run(db().ops_outbox.find_one({"target": "instantly_remove", "payload.enrollment_id": "p-ooo"}))
    _handed("p-li", "p-li-c", "li@initech.example", provider="dripify", channel="linkedin", campaign="drip-9")
    run(db().contacts.update_one({"id": "p-li-c"}, {"$set": {"linkedin_url": "https://www.linkedin.com/in/pat-example-li"}}))
    run(outbound.on_inbound({"id": "lead-li", "email": "li@initech.example"}, "demo"))
    item = run(db().ops_outbox.find_one({"target": "dripify_remove", "payload.enrollment_id": "p-li"}, {"_id": 0}))
    assert item and item["payload"]["campaign"] == "drip-9"


def test_the_outbox_takes_the_person_out_of_the_campaign(client, monkeypatch):
    import ops
    calls = []

    async def fake(method, path, **kw):
        calls.append((method, path, kw.get("json")))
        if path == "/leads/list":
            return {"items": [{"id": "L1", "email": "gone@initech.example", "campaign": "camp-1"}, {"id": "L2", "email": "gone@initech.example", "campaign": "other"}]}
        return {}
    monkeypatch.setattr(outbound, "instantly_request", fake)
    monkeypatch.setenv("INSTANTLY_API_KEY", "k")
    run(ops.enqueue("instantly_remove", "enrollment_halted", {"email": "gone@initech.example", "campaign": "camp-1"}, key="t-remove"))
    run(ops.process_outbox(500))
    assert ("DELETE", "/leads/L1", None) in calls and ("DELETE", "/leads/L2", None) not in calls  # only that campaign
    assert calls[0][2]["campaign"] == "camp-1"


# --- Instantly hand-off carries footer and notice; sending domain ---------------------------------------------------

def test_instantly_handoff_carries_footer_address_and_notice(client, monkeypatch):
    seen = []

    async def fake(method, path, **kw):
        seen.append(kw["json"])
        return {"created_leads": [{"id": "inst-9"}]}
    monkeypatch.setattr(outbound, "instantly_request", fake)
    monkeypatch.setattr(compliance, "gate", _ok_gate)
    monkeypatch.setenv("OUTBOUND_LIVE_SENDING", "1")
    enr = _enrollment("p-foot", "p-foot-c", "foot@initech.example", provider="instantly", steps=3)
    run(db().contacts.update_one({"id": "p-foot-c"}, {"$set": {"source": "csv_import"}}))
    s = _settings(provider="instantly", instantly_campaign_id="camp-1", postal_address="1 Example Way, Sampletown")
    assert run(outbound.send_step(dict(enr), s)) == "handed_off"
    custom = seen[0]["leads"][0]["custom_variables"]
    assert "1 Example Way, Sampletown" in custom["body_1"] and "Unsubscribe" in custom["body_3"]
    assert "privacy notice" in custom["body_1"] and "privacy notice" not in custom["body_2"]  # Art. 14 on the first touch only
    assert "a business contact list" in custom["body_1"] and "csv_import" not in json.dumps(custom)
    assert run(db().contacts.find_one({"id": "p-foot-c"}))["notice_sent_at"]
    e = run(db().enrollments.find_one({"id": "p-foot"}, {"_id": 0}))
    assert e["instantly_campaign"] == "camp-1"


def test_instantly_sending_domain_can_be_set_and_is_learned(client):
    r = client.put("/api/admin/compliance/settings", json={"instantly_sending_domain": "Mail.Solix-Example.com"})
    assert r.status_code == 200 and r.json()["instantly_sending_domain"] == "mail.solix-example.com"
    assert client.put("/api/admin/compliance/settings", json={"instantly_sending_domain": "not a domain"}).status_code == 422
    run(compliance.save_outbound_settings({"instantly_sending_domain": None}))
    os.environ["INSTANTLY_WEBHOOK_SECRET"] = "hook-secret"
    _contact("p-dom-c", "dom@initech.example")
    client.post("/api/outbound/webhooks/instantly", json={"event_type": "email_opened", "lead_email": "dom@initech.example", "timestamp": "2026-12-02T10:00:00Z",
                                                         "email_account": "jo@out.solix-example.com"}, headers={"X-Solix-Webhook-Secret": "hook-secret"})
    assert run(compliance.outbound_settings())["instantly_sending_domain"] == "out.solix-example.com"


# --- A/B --------------------------------------------------------------------------------------------------------------

def test_ab_tests_are_checked_once_a_day_by_the_sender(client, monkeypatch):
    calls = []

    async def ab():
        calls.append(1)
    monkeypatch.setattr(outbound, "ab_update", ab)
    run(db().settings.delete_many({"key": "ab_update"}))
    run(outbound.tick())
    run(outbound.tick())
    assert calls == [1]


# --- kill switches and retention ---------------------------------------------------------------------------------------

def test_any_admin_can_stop_sending_but_not_restart_it(client):
    other = _user(client, "second.admin@example.com", "admin")
    assert other.put("/api/admin/compliance/settings", json={"paused": True}).status_code == 404  # the full settings stay core
    r = other.post("/api/admin/compliance/kill-switches", json={"paused": True, "enroll_hold": True, "reason": "Bounce spike"})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["paused"] and s["enroll_hold"] and "Bounce spike" in s["pause_reason"]
    assert other.post("/api/admin/compliance/kill-switches", json={"paused": False}).status_code == 403
    assert client.post("/api/admin/compliance/kill-switches", json={"paused": False, "enroll_hold": False}).json()["paused"] is False  # the owner can
    sales = _user(client, "rep.ks@example.com", "sales")
    assert sales.post("/api/admin/compliance/kill-switches", json={"paused": True}).status_code == 403


def test_compliance_can_switch_retention(client):
    comp = _user(client, "privacy.lead@example.com", "compliance")
    r = comp.put("/api/admin/compliance/retention", json={"enforce": True})
    assert r.status_code == 200, r.text
    assert r.json()["enforced"] is True
    assert run(compliance.outbound_settings())["retention_enforce"] is True
    comp.put("/api/admin/compliance/retention", json={"enforce": False})
    sales = _user(client, "rep.ret@example.com", "sales")
    assert sales.put("/api/admin/compliance/retention", json={"enforce": True}).status_code == 403


# --- Art. 14 sources and erasure -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("contact,expect", [
    ({"source": "csv_import"}, "a business contact list"), ({"source": "research"}, "public sources about your company"),
    ({"source": "leads_radar"}, "public sources about your company"), ({"source": "some_new_feed"}, "public business sources"),
    ({}, "public business sources"), ({"source": "research", "source_email": "hunter"}, "public sources about your company (your email address via Hunter.io"),
])
def test_art14_names_sources_in_plain_words(contact, expect):
    label = compliance.source_label(contact)
    assert label.startswith(expect) and "_" not in label


def test_erasure_clears_the_outreach_ledger(client):
    _contact("p-erase-c", "erase@initech.example", linkedin_url="https://www.linkedin.com/in/erase-me-123")
    run(ledger.record({"email": "erase@initech.example", "linkedin_url": "https://www.linkedin.com/in/erase-me-123"}, "email", "x"))
    run(ledger.record({"linkedin_url": "https://www.linkedin.com/in/erase-me-123"}, "linkedin", "y"))
    assert run(db().outreach_ledger.count_documents({"keys": "li:erase-me-123"}))
    rec = run(compliance.erase("erase@initech.example", "privacy@example.com"))
    assert rec["counts"]["outreach_ledger"] >= 1
    assert not run(db().outreach_ledger.find_one({"keys": {"$in": ["li:erase-me-123"] + ledger.keys_for({"email": "erase@initech.example"})}}))


# --- bounces and replies for SMTP and Resend ------------------------------------------------------------------------

SECRET = "whsec_" + base64.b64encode(b"resend-test-signing-key").decode()


def _svix(body: bytes, msg_id="msg_1", ts=None):
    ts = str(int(ts or time.time()))
    sig = base64.b64encode(hmac.new(b"resend-test-signing-key", f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": ts, "svix-signature": f"v1,{sig}", "content-type": "application/json"}


def _smtp_send(sid, email, ref, domain="mail.solix-example.com"):
    run(db().sends.insert_one({"id": sid, "idem_key": f"{sid}:1", "enrollment_id": sid, "contact_id": f"{sid}-c", "email": email, "status": "sent", "provider": "smtp",
                               "transport": "resend", "provider_ref": ref, "channel": "email", "sending_domain": domain,
                               "sent_at": datetime.now(timezone.utc).isoformat(), "step": 1}))


def test_resend_bounce_and_complaint_feed_the_guardrails(client, monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", SECRET)
    _contact("r-b-c", "bounce@initech.example")
    _smtp_send("r-b", "bounce@initech.example", "re_123")
    body = json.dumps({"type": "email.bounced", "data": {"email_id": "re_123", "to": ["bounce@initech.example"], "bounce": {"type": "Permanent", "subType": "General"}}}).encode()
    assert client.post("/api/outbound/webhooks/resend", content=body, headers={**_svix(body), "svix-signature": "v1,AAAA"}).status_code == 401
    r = client.post("/api/outbound/webhooks/resend", content=body, headers=_svix(body, "msg_b"))
    assert r.status_code == 200 and r.json()["matched_send"], r.text
    assert client.post("/api/outbound/webhooks/resend", content=body, headers=_svix(body, "msg_b")).json().get("duplicate")
    assert run(db().sends.find_one({"id": "r-b"}))["bounced"] is True
    assert run(compliance.is_suppressed("bounce@initech.example")) == "bounced"
    assert run(db().contacts.find_one({"id": "r-b-c"}))["email_status"] == "invalid"
    soft = json.dumps({"type": "email.bounced", "data": {"email_id": "re_9", "to": ["soft@initech.example"], "bounce": {"type": "Transient"}}}).encode()
    assert client.post("/api/outbound/webhooks/resend", content=soft, headers=_svix(soft, "msg_s")).json()["ignored"] == "soft bounce"
    _smtp_send("r-c", "spam@initech.example", "re_456")
    comp = json.dumps({"type": "email.complained", "data": {"email_id": "re_456", "to": ["spam@initech.example"]}}).encode()
    client.post("/api/outbound/webhooks/resend", content=comp, headers=_svix(comp, "msg_c"))
    sup = run(db().suppression.find_one({"email_hash": compliance.email_hash("spam@initech.example")}))
    assert sup["reason"] == "complaint" and sup["sending_domain"] == "mail.solix-example.com"
    table = run(dl.health(_settings(health_min_sends=10)))
    row = table["mail.solix-example.com"]
    assert row["bounces"] >= 1 and row["complaints"] >= 1


def test_old_resend_signatures_are_refused():
    body = b"{}"
    h = _svix(body, ts=time.time() - 3600)
    import inbound_email
    assert not inbound_email.svix_valid(SECRET, h["svix-id"], h["svix-timestamp"], body, h["svix-signature"])
    h = _svix(body)
    assert inbound_email.svix_valid(SECRET, h["svix-id"], h["svix-timestamp"], body, h["svix-signature"])


DSN = """From: Mail Delivery System <MAILER-DAEMON@mx.example>
To: replies@solix-example.com
Subject: Undelivered Mail Returned to Sender
Message-ID: <dsn-1@mx.example>
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="B"

--B
Content-Type: text/plain

This is the mail system. Your message could not be delivered.

--B
Content-Type: message/delivery-status

Reporting-MTA: dns; mx.example

Final-Recipient: rfc822; gone@initech.example
Action: failed
Status: 5.1.1

--B
Content-Type: text/rfc822-headers

Message-ID: <orig-77@mail.solix-example.com>
Subject: Records at Initech

--B--
"""


def test_an_smtp_delivery_report_is_a_bounce(client, monkeypatch):
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", "in-secret")
    _contact("i-b-c", "gone@initech.example")
    _smtp_send("i-b", "gone@initech.example", "<orig-77@mail.solix-example.com>")
    assert client.post("/api/outbound/webhooks/inbound-email", json={"raw": DSN}).status_code == 401
    r = client.post("/api/outbound/webhooks/inbound-email", json={"raw": DSN}, headers={"X-Solix-Webhook-Secret": "in-secret"})
    assert r.status_code == 200 and r.json()["kind"] == "bounce" and r.json()["bounces"] == 1, r.text
    assert run(db().sends.find_one({"id": "i-b"}))["bounced"] is True
    assert run(compliance.is_suppressed("gone@initech.example")) == "bounced"
    assert client.post("/api/outbound/webhooks/inbound-email", json={"raw": DSN}, headers={"X-Solix-Webhook-Secret": "in-secret"}).json().get("duplicate")


def test_an_smtp_reply_is_classified_and_acted_on(client, monkeypatch):
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", "in-secret")
    _enrollment("i-r", "i-r-c", "reply@initech.example", provider="smtp")
    body = {"from": "Pat Example <reply@initech.example>", "subject": "Re: Records at Initech", "message-id": "<rep-1@initech.example>",
            "text": "Please take me off this list.\n\nOn Mon, someone wrote:\n> Hi Pat"}
    r = client.post("/api/outbound/webhooks/inbound-email", json=body, headers={"X-Solix-Webhook-Secret": "in-secret"}).json()
    assert r["kind"] == "reply" and r["label"] == "unsubscribe"
    assert run(compliance.is_suppressed("reply@initech.example")) == "unsubscribed"
    rec = run(db().reply_log.find_one({"contact_id": "i-r-c"}, {"_id": 0}))
    assert rec["source"] == "email" and "wrote" not in rec["text"]  # the quoted original is left out
    form = client.post("/api/outbound/webhooks/inbound-email", data={"from": "stranger@elsewhere.example", "text": "hello", "subject": "hi"},
                       headers={"X-Solix-Webhook-Secret": "in-secret"}).json()
    assert form["kind"] == "unknown_sender"


def test_the_reply_mailbox_is_read_by_imap(client, monkeypatch):
    import inbound_email
    for k, v in (("IMAP_HOST", "imap.example"), ("IMAP_USER", "replies@solix-example.com"), ("IMAP_PASSWORD", "pw")):
        monkeypatch.setenv(k, v)
    _contact("m-b-c", "imapgone@initech.example")
    _smtp_send("m-b", "imapgone@initech.example", "<orig-88@mail.solix-example.com>")
    raw = DSN.replace("gone@initech.example", "imapgone@initech.example").replace("orig-77", "orig-88").replace("dsn-1", "dsn-2").encode()
    seen = []
    monkeypatch.setattr(inbound_email, "_imap_fetch", lambda limit: [(b"7", raw)])
    monkeypatch.setattr(inbound_email, "_imap_mark_seen", lambda uids: seen.extend(uids))
    out = run(inbound_email.poll_imap())
    assert out["bounces"] == 1 and seen == [b"7"]
    assert run(db().sends.find_one({"id": "m-b"}))["bounced"] is True
    out = run(inbound_email.poll_imap())  # the same message again (its mark-seen was lost): handled once
    assert out["bounces"] == 0 and seen == [b"7", b"7"]


# --- Radar: reps who see only their own accounts -----------------------------------------------------------------------

def _account(name, owner):
    import radar_service as rs

    async def go():
        c = await rs.get_or_create_company(name, domain=name.lower().replace(" ", "") + ".example", source="manual")
        await db().companies.update_one({"id": c["id"]}, {"$set": {"owner": owner}})
        await db().radar_research.insert_one({"id": f"r-{c['id']}", "company_id": c["id"], "status": "draft", "created_at": "2026-12-01T00:00:00+00:00"})
        return c["id"]
    return run(go())


def test_reps_who_see_only_their_own_accounts_see_only_those(client):
    import cache
    mine = _account("Own Things Ltd", "rep.own@example.com")
    theirs = _account("Other Things Ltd", "rep.other@example.com")
    client.put("/api/admin/radar/config", json={"reps_see_own_only": True})
    cache.clear()
    rep = _user(client, "rep.own@example.com", "sales")
    ids = {r["company_id"] for r in rep.get("/api/admin/radar/research", params={"status": "all"}).json()}
    assert theirs not in ids and mine in ids
    reps = rep.get("/api/admin/radar/reps").json()["reps"]
    assert all((r.get("owner") or "").lower() == "rep.own@example.com" for r in reps)
    assert rep.get("/api/admin/radar/legacy.json", params={"owner": "rep.other@example.com"}).status_code == 403
    names = {a["Company"] for a in rep.get("/api/admin/radar/legacy.json").json()["accounts"]}
    assert "Own Things Ltd" in names and "Other Things Ltd" not in names
    assert rep.get("/api/admin/radar/export.xlsx", params={"owner": "rep.other@example.com"}).status_code == 403
    assert rep.get("/api/admin/radar/digest/preview", params={"owner": "rep.other@example.com"}).status_code == 403
    assert rep.post(f"/api/admin/radar/accounts/{theirs}/signals", json={"type": "news", "title": "Something"}).status_code == 404
    assert rep.post(f"/api/admin/radar/accounts/{theirs}/research").status_code == 404
    assert rep.post(f"/api/admin/radar/accounts/{theirs}/promote", json={"email": "x@otherthings.example"}).status_code == 404
    assert rep.post(f"/api/admin/radar/accounts/{theirs}/confirm", json={"fields": ["industry"], "audit": True}).status_code == 404
    assert rep.patch(f"/api/admin/radar/research/r-{theirs}", json={"action": "save"}).status_code == 404
    assert rep.post(f"/api/admin/radar/accounts/{mine}/signals", json={"type": "news", "title": "Our own news"}).status_code == 201
    client.put("/api/admin/radar/config", json={"reps_see_own_only": False})
    cache.clear()


# --- Radar: providers ---------------------------------------------------------------------------------------------------

def test_a_provider_test_is_counted_and_refused_when_out_of_credits(client, monkeypatch):
    import providers as pv
    import radar_sources
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    calls = []

    async def fake(client_, q, n, recency):
        calls.append(q)
        return [{"url": "https://example.com", "title": "x"}]
    monkeypatch.setitem(radar_sources.SEARCH_ADAPTERS, "tavily", fake)
    run(db().provider_usage.delete_many({"pool": "tavily"}))
    pv.reset()
    out = run(radar_sources.probe("tavily"))
    assert out["ok"] and calls
    pv.reset()
    assert run(pv.usage("tavily"))["units"] == 1
    run(pv.set_usage("tavily", 1000))
    out = run(radar_sources.probe("tavily"))
    assert not out["ok"] and "save credits" in out["detail"] and len(calls) == 1


def test_provider_rests_survive_a_restart(client, monkeypatch):
    import httpx
    import providers as pv
    monkeypatch.setenv("TAVILY_API_KEY", "k2")
    spec = pv.SPEC_BY_NAME["tavily"]
    req = httpx.Request("GET", "https://api.example")
    exc = httpx.HTTPStatusError("402", request=req, response=httpx.Response(402, request=req))

    async def fail_then_wait():
        pv.failed("tavily", exc)
        await asyncio.sleep(0.05)
    run(fail_then_wait())
    assert pv.cooling(spec) == "out of credits"
    pv.reset(reload=True)  # a new process: memory is empty, the database remembers
    assert pv.cooling(spec) is None
    ok, why = run(pv.ready(spec))
    assert not ok and why == "out of credits"
    pv.reset()


def test_dns_fingerprints_match_whole_names():
    import radar_collectors as rc
    assert rc._fingerprint("10 us-smtp-inbound-1.mimecast.com.") == "mimecast"
    assert rc._fingerprint("v=spf1 include:_spf.mimecast.com ~all") == "mimecast"
    assert rc._fingerprint("documentum-prod.") == "opentext-documentum"
    for v in ("ad2.example.com", "cloud2.example.com", "seooptim.example", "notmimecast.com", "myevault.", "d2c.example.com", "xsmarsh.example"):
        assert rc._fingerprint(v) is None, v


@pytest.mark.parametrize("raw,n", [("1,001-5,000", 1001), ("5,000", 5000), ("1001 to 5000", 1001), ("10K+", 10000), ("10,001+", 10001), ("51 - 200", 51), ("", None), ("n/a", None)])
def test_intent_csv_size_ranges(raw, n):
    import radar_intent
    assert radar_intent._size(raw) == n


def test_draft_deep_dives_add_no_points():
    import radar_model as rm
    draft = rm.rollup([], research={"status": "draft", "score": 9})
    approved = rm.rollup([], research={"status": "approved", "score": 9})
    assert "deep_dive" not in draft["score_parts"] and approved["score_parts"]["deep_dive"] == 36


def test_a_digiprise_loss_ages_out(client):
    import radar_service as rs
    cid = _account("Lost Once Ltd", None)
    recent = (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat()  # past the cooling-off, inside two years
    run(db().companies.update_one({"id": cid}, {"$set": {"crm": {"last_closed_group": "lost", "last_closed_on": recent}}}))
    assert run(rs.recompute(cid))["status"] == "lost"
    old = (datetime.now(timezone.utc) - timedelta(days=900)).date().isoformat()
    run(db().companies.update_one({"id": cid}, {"$set": {"crm.last_closed_on": old}}))
    assert run(rs.recompute(cid))["status"] != "lost"
    # A person's "lost" is theirs: never re-derived.
    run(db().companies.update_one({"id": cid}, {"$set": {"status": "lost", "status_from_crm": None}}))
    assert run(rs.recompute(cid))["status"] == "lost"


# --- Radar: Run now and the scheduled run ---------------------------------------------------------------------------------

def test_run_now_does_not_take_the_scheduled_slot(client, monkeypatch):
    import ops
    monkeypatch.setenv("RADAR_DAILY_UTC", "05:00")
    now = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    run(db().ops_runs.delete_many({"job": "radar_daily"}))
    run(db().ops_runs.insert_one({"id": "manual", "job": "radar_daily", "by": "admin@example.com", "status": "ok", "started_at": now.replace(hour=6).isoformat()}))
    assert run(ops.radar_due(now)) is True  # a "Run now" at 06:00 leaves the day's scheduled run (and its digest) due
    run(db().ops_runs.insert_one({"id": "sched", "job": "radar_daily", "by": "schedule", "status": "ok", "started_at": now.replace(hour=7).isoformat()}))
    assert run(ops.radar_due(now)) is False


def test_one_radar_run_at_a_time(client, monkeypatch):
    import ops
    import radar_run
    run(db().settings.delete_many({"key": ops.RADAR_LEASE_KEY}))
    assert run(ops.take_radar_lease("run-a")) is True
    assert run(ops.take_radar_lease("run-b")) is False
    assert run(ops.radar_lease_holder()) == "run-a"
    with pytest.raises(radar_run.RadarBusy):
        run(radar_run.daily(("score",), by="admin@example.com"))
    monkeypatch.setattr(ops, "radar_due", lambda now=None: asyncio.sleep(0, result=True))
    assert run(ops.radar_schedule()) is False  # waits for the live run instead of starting alongside it
    assert client.post("/api/admin/radar/run", json={}).status_code == 409
    run(ops.release_radar_lease("run-a"))
    assert run(ops.radar_lease_holder()) is None


def test_resume_never_takes_over_a_live_run_or_another_kind(client):
    import radar_run
    now = datetime.now(timezone.utc)
    run(db().ops_runs.delete_many({"job": "radar_daily"}))
    import ops
    slot = ops.radar_slot(now)  # the live run started in today's slot, whatever time of day the test runs
    started = max(now - timedelta(minutes=30), slot + timedelta(seconds=1)) if slot else now - timedelta(minutes=30)
    run(db().ops_runs.insert_one({"id": "live", "job": "radar_daily", "by": "schedule", "status": "running", "started_at": started.isoformat(),
                                  "heartbeat_at": (now - timedelta(minutes=1)).isoformat(), "progress": {"steps_done": ["collect"]}}))
    me = {"id": "new", "by": "schedule", "started_at": now.isoformat(), "counts": {}}
    assert run(radar_run._resume_point(me)) == {}
    assert run(db().ops_runs.find_one({"id": "live"}))["status"] == "running"
    run(db().ops_runs.update_one({"id": "live"}, {"$set": {"heartbeat_at": (now - timedelta(minutes=40)).isoformat()}}))
    manual = {"id": "man", "by": "admin@example.com", "started_at": now.isoformat(), "counts": {}}
    assert run(radar_run._resume_point(manual)) == {}  # a Run now never inherits the scheduled run's progress
    assert run(radar_run._resume_point(me)) == {"steps_done": ["collect"]}


# --- product fit from the CRM -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,slug", [("SAP Active Archiving", "sap-archiving"), ("OEBS Data Access Pack", "oracle-oebs-archiving"),
                                       ("Application Retirement on Demand", "application-retirement"), ("Solix Academy", "services"),
                                       ("DataSense", "data-sense"), ("Emagia", None), ("Enterprise Archiving (Knowledgebase)", "enterprise-archiving")])
def test_crm_products_map_to_product_fit(name, slug):
    import product_fit
    assert product_fit.crm_product_slug(name) == slug


def test_a_crm_customer_gets_expansion_plays_not_a_repitch():
    import product_fit
    company = {"industry": "Banking", "crm": {"customer": True, "won_products": ["email-archiving"]}, "competitor_keys": ["mimecast"]}
    fit = product_fit.recommend(company, [])
    assert fit["customer"] is True and {"product": "email-archiving", "label": "Email Archiving"} in fit["owned"]
    assert fit["plays"] and all(p["product"] != "email-archiving" for p in fit["plays"])
    assert all(p["kind"] in ("up_sell", "cross_sell") for p in fit["plays"])


def test_won_deal_products_reach_the_radar_account(client):
    import crm
    run(db().crm_companies.insert_one({"id": "crm-pf", "name": "Fit Example Bank", "key": "fit example bank", "domain": "fitexample.example"}))
    run(db().crm_deals.insert_many([
        {"id": "d-pf1", "company_id": "crm-pf", "stage_group": "won", "amount": 1000, "closed_on": "2026-06-01", "line_products": ["Email Archiving", "Solix Academy"]},
        {"id": "d-pf2", "company_id": "crm-pf", "stage_group": "lost", "amount": 500, "closed_on": "2026-07-01", "products": ["SAP Active Archiving"]},
    ]))
    run(crm.rollup_companies())
    c = run(db().crm_companies.find_one({"id": "crm-pf"}, {"_id": 0}))
    assert c["won_products"] == ["Email Archiving", "Solix Academy"]
    s = crm.radar_summary(c)
    assert s["won_products"] == ["email-archiving", "services"] and s["customer"] is True


# --- no crt.sh from the test suite ---------------------------------------------------------------------------------------------

def test_dns_records_make_no_crtsh_call_when_keyless_sources_are_off(client, monkeypatch):
    import httpx
    import radar_collectors as rc
    called = []

    async def spy(*a, **k):
        called.append(a[1] if len(a) > 1 else k.get("url"))
        return None
    monkeypatch.setattr(rc, "_capped_get", spy)
    monkeypatch.setenv("RADAR_KEYLESS_SOURCES", "off")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as c:
            import dns.asyncresolver

            async def no_dns(self, *a, **k):
                import dns.resolver
                raise dns.resolver.NoAnswer()
            monkeypatch.setattr(dns.asyncresolver.Resolver, "resolve", no_dns)
            return await rc.dns_records(c, "initech.example")
    out = run(go())
    assert not called and "CERT" not in out
