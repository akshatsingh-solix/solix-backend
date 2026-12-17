"""CRM: Digiprise exports in, linked records, movement, comparisons, reports, EchoLocate gates and owner-only controls.

Rows use the real Digiprise column names with made-up values."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import csv
import hashlib
import hmac
import io
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import crm
import crm_model as cm

TODAY = date.today()
D = lambda days: (TODAY - timedelta(days=days)).strftime("%b %-d, %Y")  # Digiprise writes "Mar 27, 2025"


_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


COMPANIES = [
    {"Company name": "Acme Holdings Inc.", "Company domain name": "acme.com", "Company owner": "Pat Rep", "Country/Region": "United States",
     "Industry": "Banking", "Annual Revenue": "1200", "Type": "Customer"},
    {"Company name": "Globex", "Company domain name": "globex.io", "Country/Region": "UK", "Industry": "Retail"},
    {"Company name": "Acme Holdings", "Company domain name": "acme.com", "Number of Employees": "5000"},  # same company again: fills blanks only
    {"Company name": "Initech", "Company domain name": "", "Country/Region": "India"},
]
CONTACTS = [
    {"Name": "Jane Buyer", "Email": "jane@acme.com", "Company name": "Acme Holdings", "Job title": "CIO", "Contact ID": "c1"},
    {"Name": "Sam Lead", "Email": "sam@globex.io", "Company name": "Globex", "Job title": "IT Director", "Contact ID": "c2"},
    {"Name": "No Company", "Email": "nobody@gmail.com", "Contact ID": "c3"},
]


def deal(name, company, stage, amount, created, close, owner="Pat Rep", product="Solix Application Retirement", **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": created, "Close Date": close,
            "Deal Owner": owner, "Product(s)": product, "Pipeline": "S", "Deal Region": "North America", "DealType": "New Business", **kw}


DEALS = [
    deal("Acme archive", "Acme Holdings", "Closed Won", "$300,000", D(400), D(20), contact="Jane Buyer"),
    deal("Acme retire", "Acme Holdings", "Qualified", "$120,000", D(60), D(-40), product="Solix Email Archiving;Solix Application Retirement"),
    deal("Globex AI", "Globex", "Closed Lost", "$80,000", D(200), D(30), owner="SAM SELLER (Deactivated User)", product="Solix EAI"),
    deal("Globex old", "Globex", "Closed Won", "$10,000", "Jan 5, 2012", "Feb 1, 2012"),
    deal("No stage import", "--", "--", "$99,000,000", D(100), "--"),
    deal("Initech pilot", "Initech", "Closed No Opp (S)", "", D(90), D(10), owner=""),
]
DEALS[0]["Date entered \"Closed Won (S)\""] = "Mar 27, 2025"  # the migration stamp must not move the win


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    import storage  # the one-time clean-up of 17 Dec 2026 is done in this database
    run(db.settings.update_one({"key": "storage_migrations"}, {"$addToSet": {"done": storage.ONE_TIME}}, upsert=True))
    for obj, rows in (("company", COMPANIES), ("contact", CONTACTS), ("deal", DEALS)):
        run(crm.ingest(obj, rows, source="csv", full_list=obj == "deal"))
    return client, db


def _user(admin, email, role):
    r = admin.post("/api/admin/users", json={"email": email, "name": email.split("@")[0].replace(".", " ").title(), "role": role})
    assert r.status_code == 201, r.text
    import server
    c = TestClient(server.app)
    tok = c.post("/api/auth/login", json={"email": email, "password": r.json()["temporary_password"]}).json()["access_token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    return c


# --- rules -------------------------------------------------------------------------------------------------------------

def test_values_from_old_and_new_exports():
    assert cm.money("$300,000") == 300000 and cm.money("") is None and cm.money("--") is None
    assert cm.parse_date("Mar 27, 2025") == "2025-03-27" and cm.parse_date("--") is None
    assert cm.stage_of("Closed Won")["group"] == "won" and cm.stage_of(None)["group"] == "review"
    name, active = cm.owner_name("SAM SELLER (Deactivated User)")
    assert name == "Sam Seller" and active is False
    assert cm.company_key("Acme Holdings Inc.") == cm.company_key("acme holdings")


def test_close_date_wins_over_migration_stamp():
    d = cm.normalise_deal({"name": "x", "stage_raw": "Closed Won", "close_date": "2019-05-01", "won_date": "2025-03-27", "created_date": "2019-01-01"},
                          today=TODAY.isoformat())
    assert d["closed_on"] == "2019-05-01" and d["legacy"]


# --- import and links --------------------------------------------------------------------------------------------------

def test_import_links_deals_companies_and_contacts(app):
    _, db = app
    acme = run(db.crm_companies.find_one({"domain": "acme.com"}, {"_id": 0}))
    assert acme["employees"] == 5000 and acme["industry"] == "Banking"  # merged, nothing lost
    assert "phone" not in acme and "description" not in acme and "extra" not in acme  # not kept: MarkHub doesn't use them
    deals = run(db.crm_deals.find({"company_id": acme["id"]}, {"_id": 0}).to_list(10))
    assert {d["name"] for d in deals} == {"Acme archive", "Acme retire"}
    jane = run(db.crm_contacts.find_one({"email": "jane@acme.com"}, {"_id": 0}))
    assert jane["company_id"] == acme["id"]
    assert acme["is_customer"] and acme["open_deal_count"] == 1
    initech = run(db.crm_companies.find_one({"name": "Initech"}, {"_id": 0}))
    assert initech  # a company with no domain still links by name


def test_reimport_is_idempotent_and_records_changes(app):
    _, db = app
    again = run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert again["unchanged"] == len(DEALS) and not again.get("events")
    moved = [dict(r) for r in DEALS]
    moved[1]["Deal Stage"] = "Contract/Agreement"
    moved[1]["Total Amount"] = "$150,000"
    out = run(crm.ingest("deal", moved, source="csv", full_list=True))
    assert out["updated"] == 1 and out["events"] == 2
    kinds = {e["kind"] for e in run(db.crm_deal_events.find({"source": "csv"}, {"_id": 0}).to_list(10))}
    assert kinds == {"advanced", "amount_up"}
    gone = run(crm.ingest("deal", moved[:-1], source="csv", full_list=True))
    assert run(db.crm_deals.find_one({"name": "Initech pilot"}))["in_source"] is False and gone["rows"] == len(DEALS) - 1
    run(crm.ingest("deal", moved, source="csv", full_list=True))  # back again
    assert run(db.crm_deals.find_one({"name": "Initech pilot"}))["in_source"] is True


# --- what users see ----------------------------------------------------------------------------------------------------

def test_overview_keeps_bad_rows_out_of_totals(app):
    client, _ = app
    k = client.get("/api/admin/crm/overview").json()["kpis"]
    assert k["needs_review_count"] == 1 and k["open_amount"] < 1_000_000  # the $99M row with no stage is held for review
    assert k["won_ytd"] >= 0 and "win_rate_12m" in k


def test_comparison_by_rep_and_product(app):
    client, _ = app
    r = client.get("/api/admin/crm/analytics", params={"group": "family", "preset": "last_12_months", "compare": "prev"}).json()
    labels = {row["label"] for row in r["rows"]}
    assert "Application retirement" in labels
    by_rep = client.get("/api/admin/crm/analytics", params={"group": "owner", "preset": "all"}).json()
    sam = next(row for row in by_rep["rows"] if row["label"] == "Sam Seller")
    assert sam["lost_count"] == 1
    csv_out = client.get("/api/admin/crm/export/analytics.csv", params={"group": "owner"})
    assert csv_out.status_code == 200 and "Sam Seller" in csv_out.text


def test_movement_waterfall_balances(app):
    client, _ = app
    m = client.get("/api/admin/crm/movement", params={"preset": "last_90_days"}).json()
    w = {s["key"]: s for s in m["waterfall"]}
    total = w["start"]["amount"] + sum(w[k]["amount"] for k in ("created", "won", "lost", "no_opp", "other"))
    assert round(total, 2) == round(w["end"]["amount"], 2)


def test_deal_edit_is_kept_logged_and_sent_to_digiprise(app):
    client, db = app
    d = run(db.crm_deals.find_one({"name": "Acme retire"}, {"_id": 0}))
    r = client.patch(f"/api/admin/crm/deals/{d['id']}", json={"next_step": "Send SOW", "note": "Call went well"})
    assert r.status_code == 200, r.text
    full = client.get(f"/api/admin/crm/deals/{d['id']}").json()
    assert full["deal"]["next_step"] == "Send SOW" and any(e["kind"] == "note" for e in full["events"])
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))  # an older export does not wipe the edit
    assert run(db.crm_deals.find_one({"id": d["id"]}))["next_step"] == "Send SOW"


def test_reports_from_templates(app):
    client, _ = app
    t = client.get("/api/admin/crm/reports").json()
    assert len(t["templates"]) >= 5
    r = client.post("/api/admin/crm/reports", json={"name": "Won by rep", "config": t["templates"][0]["config"]})
    assert r.status_code == 201
    assert any(x["name"] == "Won by rep" for x in client.get("/api/admin/crm/reports").json()["reports"])


def test_lookup_for_lead_and_account_drawers(app):
    client, _ = app
    r = client.get("/api/admin/crm/lookup", params={"email": "jane@acme.com"}).json()
    assert r["company"]["name"].startswith("Acme") and r["contact"]["email"] == "jane@acme.com" and r["deals"]


# --- EchoLocate -------------------------------------------------------------------------------------------------------

def test_echolocate_never_emails_open_deals_or_customers(app):
    reasons, _ = run(crm.gate_findings("someone@acme.com", None))
    assert reasons and any("deal" in r.lower() or "customer" in r.lower() for r in reasons)
    reasons, _ = run(crm.gate_findings("someone@globex.io", None))  # lost 30 days ago: cooling off
    assert reasons
    reasons, _ = run(crm.gate_findings("x@brand-new-prospect.com", None))
    assert reasons == []


# --- who sees what -----------------------------------------------------------------------------------------------------

def test_reps_see_their_own_deals_only(app):
    client, _ = app
    rep = _user(client, "pat.rep@example.com", "sales")
    names = {d["name"] for d in rep.get("/api/admin/crm/deals", params={"per_page": 100}).json()["deals"]}
    assert names and all(n != "Globex AI" for n in names)
    assert rep.get("/api/admin/crm/connection").status_code == 404
    assert rep.put("/api/admin/crm/settings", json={}).status_code == 404


def test_core_controls_are_hidden_from_other_admins(app):
    client, _ = app
    other = _user(client, "second.admin@example.com", "admin")
    assert other.get("/api/admin/crm/connection").status_code == 404
    assert other.get("/api/admin/core").status_code == 404
    assert other.post("/api/admin/crm/uploads", json={"filename": "x.csv", "size": 10}).status_code == 404
    assert other.post("/api/admin/users", json={"email": "evil@example.com", "name": "E", "role": "admin"}).status_code in (403, 404)
    assert other.get("/api/admin/crm/overview").status_code == 200  # the CRM itself is open to admins
    me = client.get("/api/auth/me").json()
    assert me.get("owner") is True
    # The owner hands one control to admins, then takes it back.
    assert client.put("/api/admin/core", json={"delegated": ["crm_data"]}).status_code == 200
    assert other.post("/api/admin/crm/uploads", json={"filename": "x.csv", "size": 10}).status_code == 201
    client.put("/api/admin/core", json={"delegated": []})
    assert other.post("/api/admin/crm/uploads", json={"filename": "x.csv", "size": 10}).status_code == 404


# --- uploads and the Digiprise connection ------------------------------------------------------------------------------

def test_chunked_upload_preview_and_import(app):
    client, db = app
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(DEALS[0].keys()))
    w.writeheader()
    w.writerow(deal("Upload deal", "Umbrella", "Qualified", "$5,000", D(5), D(-30)))
    data = buf.getvalue().encode()
    up = client.post("/api/admin/crm/uploads", json={"filename": "deals.csv", "size": len(data)}).json()
    half = len(data) // 2
    assert client.put(f"/api/admin/crm/uploads/{up['id']}", params={"offset": 0}, content=data[:half]).status_code == 200
    assert client.put(f"/api/admin/crm/uploads/{up['id']}", params={"offset": half}, content=data[half:]).json()["received"] == len(data)
    pv = client.post(f"/api/admin/crm/uploads/{up['id']}/preview", json={}).json()
    assert pv["object"] == "deal" and pv["mapped_count"] >= 8 and not pv["missing_critical"]
    job = client.post(f"/api/admin/crm/uploads/{up['id']}/import", json={"object": "deal"}).json()
    run(crm.run_import(job["id"]))
    assert run(db.crm_deals.find_one({"name": "Upload deal"}))


def test_webhook_needs_a_valid_signature(app):
    client, db = app
    r = client.put("/api/admin/crm/connection", json={"webhook_enabled": True, "rotate_webhook_secret": True})
    assert r.status_code == 200, r.text
    secret = r.json()["webhook_secret_once"]
    assert "webhook_secret_once" not in client.get("/api/admin/crm/connection").json()  # shown once
    body = json.dumps({"object": "deal", "event": "updated", "id": "dp-77",
                       "properties": {"dealname": "Hooked deal", "dealstage": "Qualified", "amount": "7000", "createdate": TODAY.isoformat()}}).encode()
    assert client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-Digiprise-Signature": "bad"}).status_code == 401
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    ok = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-Digiprise-Signature": sig})
    assert ok.status_code == 200, ok.text
    assert run(db.crm_deals.find_one({"external_id": "dp-77"}))["amount"] == 7000
    assert client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-Digiprise-Signature": sig}).json()["duplicates"] == 1
    # A second change to the same record is not a retry.
    body2 = body.replace(b'"7000"', b'"9000"')
    sig2 = hmac.new(secret.encode(), body2, hashlib.sha256).hexdigest()
    assert client.post("/api/integrations/digiprise/webhook", content=body2, headers={"X-Digiprise-Signature": sig2}).json()["duplicates"] == 0
    assert run(db.crm_deals.find_one({"external_id": "dp-77"}))["amount"] == 9000
    assert run(db.crm_deals.count_documents({"name": "Hooked deal"})) == 1


def test_home_and_golive_show_the_crm(app):
    client, _ = app
    home = client.get("/api/admin/home", params={"view": "manager"}).json()
    assert home["data"]["crm"]["open_count"] >= 1
    checks = {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}
    assert checks["crm_data"]["state"] == "ok" and checks["digiprise_sync"]["state"] == "info"


def _upload(client, rows, name):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    w.writeheader()
    for r in rows:
        w.writerow(r)
    data = buf.getvalue().encode()
    up = client.post("/api/admin/crm/uploads", json={"filename": name, "size": len(data)}).json()
    assert client.put(f"/api/admin/crm/uploads/{up['id']}", params={"offset": 0}, content=data).status_code == 200
    client.post(f"/api/admin/crm/uploads/{up['id']}/preview", json={})
    return up["id"]


def test_import_cut_short_continues_from_its_checkpoint(app, monkeypatch):
    client, db = app
    rows = [{"Company name": f"Resume Co {i}", "Company domain name": f"resume{i}.example", "Industry": "Retail"}
            for i in range(1, 1201)]
    uid = _upload(client, rows, "companies.csv")
    job = client.post(f"/api/admin/crm/uploads/{uid}/import", json={"object": "company"}).json()
    assert job["total_rows"] == 1200
    # The server dies after the first batch: the job is left "running" and the disk is wiped.
    real_flush_batch = crm.BATCH
    calls = {"n": 0}
    orig = crm.ingest

    async def dying(*a, **kw):
        prog = kw["progress"]

        async def stop_after_first(counts, read):
            await prog(counts, read)
            calls["n"] += 1
            raise SystemExit  # not an Exception: like the process being killed
        kw["progress"] = stop_after_first
        return await orig(*a, **kw)
    monkeypatch.setattr(crm, "ingest", dying)
    with pytest.raises(SystemExit):
        run(crm.run_import(job["id"]))
    monkeypatch.setattr(crm, "ingest", orig)
    cur = run(db.crm_imports.find_one({"id": job["id"]}))
    assert cur["status"] == "running" and cur["rows_done"] == real_flush_batch
    os.remove(crm._upload_path(uid))
    run(db.crm_imports.update_one({"id": job["id"]}, {"$set": {"heartbeat_at": "2000-01-01T00:00:00+00:00"}}))  # no heartbeat since
    listed = next(j for j in client.get("/api/admin/crm/imports").json() if j["id"] == job["id"])
    assert listed["stalled"] and listed["can_resume"]
    run(crm.run_import())
    cur = run(db.crm_imports.find_one({"id": job["id"]}))
    assert cur["status"] == "done", cur
    assert cur["resumed_from"] == real_flush_batch and cur["counts"]["added"] == 1200 and cur["counts"]["read"] == 1200
    assert run(db.crm_companies.count_documents({"name": {"$regex": "^Resume Co "}})) == 1200
    assert not run(db.crm_upload_parts.count_documents({"upload_id": uid}))  # cleaned up once done


def test_imports_run_companies_first_and_can_be_resumed_or_stopped(app):
    client, db = app
    contacts = _upload(client, [{"Name": "Ola Order", "Email": "ola@order.example", "Company name": "Order Co", "Contact ID": "ct-order"}], "contacts.csv")
    companies = _upload(client, [{"Company name": "Order Co", "Company domain name": "order.example"}], "companies.csv")
    j1 = client.post(f"/api/admin/crm/uploads/{contacts}/import", json={"object": "contact"}).json()
    j2 = client.post(f"/api/admin/crm/uploads/{companies}/import", json={"object": "company"}).json()
    run(crm.run_import())
    a, b = (run(db.crm_imports.find_one({"id": j})) for j in (j1["id"], j2["id"]))
    assert a["status"] == b["status"] == "done"
    assert b["rows_finished_at"] < a["rows_finished_at"]  # companies went first
    co = run(db.crm_companies.find_one({"name": "Order Co"}))
    assert run(db.crm_contacts.find_one({"email": "ola@order.example"}))["company_id"] == co["id"]
    assert client.post(f"/api/admin/crm/imports/{j1['id']}/resume").status_code == 409  # finished
    third = _upload(client, [{"Company name": "Stop Co", "Company domain name": "stop.example"}], "companies.csv")
    j3 = client.post(f"/api/admin/crm/uploads/{third}/import", json={"object": "company"}).json()
    assert client.post(f"/api/admin/crm/imports/{j3['id']}/cancel").json()["status"] == "cancelled"
    run(crm.run_import())
    assert not run(db.crm_companies.find_one({"name": "Stop Co"}))
    assert client.post(f"/api/admin/crm/imports/{j3['id']}/resume").json()["status"] == "queued"
    run(crm.run_import())
    assert run(db.crm_companies.find_one({"name": "Stop Co"}))


def test_rebuild_links_runs_in_the_background(app):
    client, db = app
    r = client.post("/api/admin/crm/relink").json()
    assert r["status"] == "linking"
    assert client.post("/api/admin/crm/relink").json()["message"] == "Already rebuilding"
    run(crm.run_import())
    job = run(db.crm_imports.find_one({"id": r["id"]}))
    assert job["status"] == "done" and "linked_deals_linked" in job["counts"]


def test_startup_and_imports_survive_a_full_database():
    from pymongo.errors import OperationFailure
    import server

    async def full():
        raise OperationFailure("you are over your space quota, using 512 MB of 512 MB", code=8000)
    assert run(server._step("indexes", full())) is None  # logged, start-up carries on
    assert crm.db_full(OperationFailure("over your space quota", code=8000))
    assert crm._compact({"id": "1", "name": "A", "phone": None, "tags": [], "extra": {}, "in_source": True}) == {"id": "1", "name": "A", "in_source": True}
