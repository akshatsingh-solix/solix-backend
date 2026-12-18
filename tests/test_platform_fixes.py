"""Platform and lead fixes (spec §9): idempotency never keeps credentials, CORS, sign-in timing, sessions end on
password change and sign-out, stored-secret keys, default role templates, the dead-man's switch, the form inbox,
the public form endpoint, concurrent beacons, chat captures and human stage decisions.
In-process against an in-memory Mongo; invented people only."""
import asyncio
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


def _user(admin, email, role):
    r = admin.post("/api/admin/users", json={"email": email, "name": "Test Person", "role": role})
    assert r.status_code == 201, r.text
    c = TestClient(admin.app)
    tok = c.post("/api/auth/login", json={"email": email, "password": r.json()["temporary_password"]}, headers={"X-Forwarded-For": "192.0.2.80"})
    assert tok.status_code == 200, tok.text
    c.headers.update({"Authorization": f"Bearer {tok.json()['access_token']}"})
    return c, r.json()


# --- idempotency ---------------------------------------------------------------------------------------------------

@pytest.fixture()
def idem_app(monkeypatch):
    import database
    import resilience
    store = AsyncMongoMockClient()["idem_secret_test"]
    monkeypatch.setattr(database, "db", store)
    a = FastAPI()
    calls = {"n": 0}

    @a.post("/api/admin/users")
    async def make_user():
        calls["n"] += 1
        return {"user": {"id": "u1"}, "temporary_password": f"pw-{calls['n']}"}

    @a.post("/api/auth/login")
    async def login():
        calls["n"] += 1
        return {"access_token": f"tok-{calls['n']}"}

    @a.post("/api/admin/plain")
    async def plain():
        calls["n"] += 1
        return {"made": calls["n"]}

    a.add_middleware(resilience.Idempotency)
    a.calls, a.store = calls, store
    return a


def test_idempotency_never_stores_or_replays_a_secret(idem_app):
    c = TestClient(idem_app)
    h = {"Idempotency-Key": "k-secret", "Authorization": "Bearer a"}
    first = c.post("/api/admin/users", headers=h)
    assert first.json()["temporary_password"] == "pw-1"
    again = c.post("/api/admin/users", headers=h)
    assert again.status_code == 409 and again.json()["code"] == "already_done" and "pw-1" not in again.text
    assert idem_app.calls["n"] == 1  # still ran only once
    rows = run(idem_app.store.idempotency.find({}, {"_id": 0}).to_list(10))
    assert rows and all("body" not in r and r.get("redacted") for r in rows)


def test_sign_in_is_never_kept_by_idempotency(idem_app):
    c = TestClient(idem_app)
    h = {"Idempotency-Key": "k-login"}
    assert c.post("/api/auth/login", headers=h).json() == {"access_token": "tok-1"}
    assert c.post("/api/auth/login", headers=h).json() == {"access_token": "tok-2"}
    assert run(idem_app.store.idempotency.count_documents({})) == 0


def test_plain_answers_are_still_replayed(idem_app):
    c = TestClient(idem_app)
    h = {"Idempotency-Key": "k-plain", "Authorization": "Bearer a"}
    assert c.post("/api/admin/plain", headers=h).json() == c.post("/api/admin/plain", headers=h).json() == {"made": 1}


def test_secret_detection():
    import resilience
    assert resilience.is_secret_body(b'{"items": [{"token": "abc"}]}', "application/json")
    assert not resilience.is_secret_body(b'{"token": null, "ok": true}', "application/json")
    assert not resilience.is_secret_body(b'{"has_token": true}', "application/json")
    assert not resilience.is_secret_body(b"hello", "text/plain")


# --- CORS ----------------------------------------------------------------------------------------------------------

def test_cors_open_default_never_allows_credentials(monkeypatch):
    import server
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    assert server.cors_settings() == {"allow_origins": ["*"], "allow_credentials": False}
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example")
    assert server.cors_settings() == {"allow_origins": ["https://a.example", "https://b.example"], "allow_credentials": True}
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,*")
    assert server.cors_settings()["allow_credentials"] is False


# --- sign-in -------------------------------------------------------------------------------------------------------

def test_unknown_email_costs_one_password_check(app, monkeypatch):
    admin, _ = app
    import auth
    seen = []
    real = auth.verify_password_async

    async def counting(plain, hashed):
        seen.append(hashed)
        return await real(plain, hashed)
    monkeypatch.setattr(auth, "verify_password_async", counting)
    anon = TestClient(admin.app)
    r = anon.post("/api/auth/login", json={"email": "nobody.here@example.com", "password": "Whatever-123"}, headers={"X-Forwarded-For": "192.0.2.81"})
    assert r.status_code == 401 and len(seen) == 1  # as slow as a wrong password


def test_sign_out_and_password_change_end_sessions(app):
    admin, _ = app
    c, body = _user(admin, "session.person@example.com", "sales")
    assert c.get("/api/auth/me").status_code == 200
    assert c.post("/api/auth/logout").status_code == 204
    assert c.get("/api/auth/me").status_code == 401
    # Sign in twice (two devices), change the password on one: the other ends, this one gets a fresh token.
    anon = TestClient(admin.app)
    login = lambda pw: anon.post("/api/auth/login", json={"email": "session.person@example.com", "password": pw},  # noqa: E731
                                 headers={"X-Forwarded-For": "192.0.2.82"}).json()["access_token"]
    one, two = login(body["temporary_password"]), login(body["temporary_password"])
    h1, h2 = {"Authorization": f"Bearer {one}"}, {"Authorization": f"Bearer {two}"}
    r = anon.post("/api/auth/password", json={"current_password": body["temporary_password"], "new_password": "Brand-new-pass-77"}, headers=h1)
    assert r.status_code == 200
    assert anon.get("/api/auth/me", headers=h2).status_code == 401
    assert anon.get("/api/auth/me", headers=h1).status_code == 401
    assert anon.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"}).status_code == 200


def test_admin_reset_ends_the_persons_sessions(app):
    admin, _ = app
    c, body = _user(admin, "reset.person@example.com", "viewer")
    assert c.get("/api/auth/me").status_code == 200
    r = admin.patch(f"/api/admin/users/{body['user']['id']}", json={"reset_password": True})
    assert r.status_code == 200
    assert c.get("/api/auth/me").status_code == 401


# --- stored secrets ------------------------------------------------------------------------------------------------

def test_stored_secrets_survive_a_new_key_and_move_to_it(app, monkeypatch):
    _, db = app
    import crm_sync
    from cryptography.fernet import Fernet
    monkeypatch.delenv("MARKHUB_SECRET_KEY", raising=False)
    monkeypatch.delenv("MARKHUB_SECRET_KEY_OLD", raising=False)
    old = crm_sync._encrypt("s3-secret-value")  # saved before the separate key existed (keyed from JWT_SECRET)
    run(db.settings.update_one({"key": "filestore"}, {"$set": {"secret_enc": old}}, upsert=True))
    monkeypatch.setenv("MARKHUB_SECRET_KEY", "a-separate-key-for-stored-secrets")
    assert crm_sync._decrypt(old) == "s3-secret-value"  # still readable
    assert run(crm_sync.reencrypt_secrets()) == 1
    fresh = run(db.settings.find_one({"key": "filestore"}))["secret_enc"]
    assert fresh != old and Fernet(crm_sync._fernet_keys()[0]).decrypt(fresh.encode()) == b"s3-secret-value"
    # JWT_SECRET can now rotate without breaking it.
    monkeypatch.setenv("JWT_SECRET", "a-rotated-login-secret")
    assert crm_sync._decrypt(fresh) == "s3-secret-value"
    assert run(crm_sync.reencrypt_secrets()) == 0
    # Rotating the new key itself: the old value goes in MARKHUB_SECRET_KEY_OLD.
    monkeypatch.setenv("MARKHUB_SECRET_KEY", "the-next-key")
    assert crm_sync._decrypt(fresh) is None
    monkeypatch.setenv("MARKHUB_SECRET_KEY_OLD", "a-separate-key-for-stored-secrets")
    assert crm_sync._decrypt(fresh) == "s3-secret-value"
    run(db.settings.delete_one({"key": "filestore"}))


# --- role templates ------------------------------------------------------------------------------------------------

def test_default_roles_dont_see_settings_internals(app):
    admin, _ = app
    for role in ("sales", "viewer", "editor", "compliance"):
        c, _ = _user(admin, f"templ.{role}@example.com", role)
        assert c.get("/api/auth/me").json()["access"]["settings"] == "none"
        for path in ("/api/admin/ops/health", "/api/admin/notifications", "/api/admin/settings", "/api/admin/internal"):
            assert c.get(path).status_code == 403, (role, path)
        assert c.get("/api/admin/team").status_code == 200  # owner pickers still work
        assert c.post("/api/admin/internal/this-browser", json={"internal": False}).status_code != 403
    assert admin.get("/api/admin/ops/health").status_code == 200


# --- dead-man's switch ---------------------------------------------------------------------------------------------

def test_health_page_never_pings_the_dead_mans_switch(app, monkeypatch):
    admin, _ = app
    import ops
    pings = []

    async def ping():
        pings.append(1)
    monkeypatch.setattr(ops, "_deadman", ping)
    assert admin.get("/api/admin/ops/health").status_code == 200
    assert pings == []
    run(ops.tick(("watchdog",)))
    assert pings == [1]


# --- form inbox ----------------------------------------------------------------------------------------------------

def test_inbox_search_is_text_and_export_is_safe(app):
    admin, db = app
    import uuid as _uuid
    run(db.submissions.insert_one({"id": str(_uuid.uuid4()), "type": "contact", "email": "csv.test@example.com", "name": "=HYPERLINK(1)",
                                   "company": "Paren (Test) Co", "message": "\tcmd", "created_at": "2026-12-01T00:00:00+00:00"}))
    r = admin.get("/api/admin/submissions", params={"q": "(Test"})
    assert r.status_code == 200 and r.json()["total"] == 1
    assert admin.get("/api/admin/submissions", params={"q": "a+(b"}).status_code == 200
    assert admin.get("/api/admin/chats", params={"q": "(("}).status_code == 200
    csv_text = admin.get("/api/admin/submissions/export", params={"q": "csv.test"}).text
    assert "'=HYPERLINK(1)" in csv_text and "'\tcmd" in csv_text
    assert admin.post("/api/admin/submissions/no-such-id/internal", json={"internal": True}).status_code == 404


# --- public form endpoint ------------------------------------------------------------------------------------------

def test_public_forms_refuse_internal_types_bots_and_floods(app):
    admin, db = app
    anon = TestClient(admin.app)
    for t in ("trial", "event", "chat"):
        assert anon.post("/api/submissions", json={"type": t, "email": "x@corp.example"}).status_code == 422
    r = anon.post("/api/submissions", json={"type": "demo", "email": "bot@spam.example", "website": "http://spam.example"},
                  headers={"X-Forwarded-For": "198.51.100.9"})
    assert r.status_code == 201
    assert run(db.submissions.count_documents({"email": "bot@spam.example"})) == 0
    assert run(db.leads.count_documents({"email": "bot@spam.example"})) == 0
    codes = [anon.post("/api/submissions", json={"type": "newsletter", "email": f"n{i}@flood.example"},
                       headers={"X-Forwarded-For": "198.51.100.10"}).status_code for i in range(12)]
    assert codes[:10] == [201] * 10 and codes[10:] == [429, 429]
    codes = [anon.post("/api/submissions", json={"type": "newsletter", "email": "same@flood.example"},
                       headers={"X-Forwarded-For": f"198.51.100.{20 + i}"}).status_code for i in range(6)]
    assert codes[:5] == [201] * 5 and codes[5] == 429


# --- visitor ingest ------------------------------------------------------------------------------------------------

def test_concurrent_beacons_lose_nothing(app):
    _, db = app
    import intent
    vid = "visitor-race-0001"
    batch = lambda i: [{"type": "page_view", "path": f"/products/page-{i}"}]  # noqa: E731

    async def many():
        await asyncio.gather(*(intent.ingest(vid, f"s{i % 2}", batch(i), {}) for i in range(6)))
    run(many())
    v = run(db.visitors.find_one({"id": vid}))
    assert v["events_count"] == 6 and v["pages_count"] == 6 and v["rev"] == 6
    assert run(db.events.count_documents({"visitor_id": vid})) == 6


def test_a_beacon_that_loses_the_race_recomputes(app, monkeypatch):
    _, db = app
    import intent
    vid = "visitor-race-0002"
    run(intent.ingest(vid, "s1", [{"type": "page_view", "path": "/a"}], {}))
    real = intent.get_scoring_settings
    state = {"bumped": False}

    async def sneaky():  # another process writes between this batch's read and its write
        out = await real()
        if not state["bumped"]:
            state["bumped"] = True
            await db.visitors.update_one({"id": vid}, {"$inc": {"rev": 1, "events_count": 1}, "$set": {"lead_id": "lead-x"}})
        return out
    monkeypatch.setattr(intent, "get_scoring_settings", sneaky)
    monkeypatch.setattr(intent, "rollup_lead", lambda *a, **k: asyncio.sleep(0))
    run(intent.ingest(vid, "s1", [{"type": "page_view", "path": "/b"}], {}))
    v = run(db.visitors.find_one({"id": vid}))
    assert v["events_count"] == 3 and v["lead_id"] == "lead-x"  # the other writer's change survives
    assert run(db.events.count_documents({"visitor_id": vid})) == 2  # this batch's events stored once


# --- chat captures and stage decisions -----------------------------------------------------------------------------

def test_repeated_chat_captures_count_once(app):
    _, db = app
    import chat_leads
    sid = "chat-session-capture-1"
    run(chat_leads.capture(sid, {"email": "cap.person@corp.example", "interest": "enterprise-archiving"}, trusted=True, alert=False))
    lead = run(db.leads.find_one({"email": "cap.person@corp.example"}))
    first_scores = dict(lead["direct_scores"])
    run(chat_leads.capture(sid, {"name": "Cap Person"}, trusted=True, alert=False))
    run(chat_leads.capture(sid, {"company": "Corp Example"}, trusted=True, alert=False))
    lead = run(db.leads.find_one({"email": "cap.person@corp.example"}))
    assert lead["submissions_count"] == 1 and lead["name"] == "Cap Person"
    assert all(lead["direct_scores"].get(k, 0) <= v for k, v in first_scores.items())  # no new points


def test_bookings_link_the_chat_visitor(app):
    _, db = app
    import chat
    import chat_leads
    sid = "chat-session-booking-1"
    run(chat_leads.capture(sid, {"email": "booker@corp.example"}, trusted=True, alert=False, visitor_id="visitor-booker-01"))
    run(chat.create_demo_request(sid, {"email": "booker@corp.example", "name": "Book Er"}))
    lead = run(db.leads.find_one({"email": "booker@corp.example"}))
    assert "visitor-booker-01" in lead["visitor_ids"]


def test_a_person_demoting_a_lead_keeps_it_demoted(app):
    admin, db = app
    import intent
    anon = TestClient(admin.app)
    anon.post("/api/submissions", json={"type": "demo", "email": "demote.me@corp.example", "interest": "sap-archiving"}, headers={"X-Forwarded-For": "198.51.100.40"})
    lead = run(db.leads.find_one({"email": "demote.me@corp.example"}))
    assert lead["stage"] == "mql"
    r = admin.patch(f"/api/admin/leads/{lead['id']}", json={"stage": "lead", "reason": "student"})
    assert r.status_code == 200
    run(intent.rollup_lead(lead["id"]))
    assert run(db.leads.find_one({"id": lead["id"]}))["stage"] == "lead"
    # A new hand-raise makes it an MQL again.
    anon.post("/api/submissions", json={"type": "contact", "email": "demote.me@corp.example"}, headers={"X-Forwarded-For": "198.51.100.41"})
    assert run(db.leads.find_one({"id": lead["id"]}))["stage"] == "mql"


def test_a_manual_mql_records_its_product(app):
    admin, db = app
    anon = TestClient(admin.app)
    anon.post("/api/submissions", json={"type": "newsletter", "email": "manual.mql@corp.example", "interest": "sap-archiving"},
              headers={"X-Forwarded-For": "198.51.100.42"})
    lead = run(db.leads.find_one({"email": "manual.mql@corp.example"}))
    assert lead["stage"] == "lead"
    admin.patch(f"/api/admin/leads/{lead['id']}", json={"stage": "mql"})
    lead = run(db.leads.find_one({"id": lead["id"]}))
    assert lead["mql_product"] == lead.get("primary_product") and lead["mql_line"] == lead.get("primary_line")
