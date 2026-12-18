"""CRM v2 end to end, through the HTTP API: one journey from a Digiprise-shaped CSV copy to a live two-way connection.

Import (companies with accounts in several countries, contacts, multi-product deals with badly tagged products) -> link
repair and product repair (dry run, apply, undo, apply) -> a new company, a second-geography account, a contact and a
deal with two product lines -> stage moves with weighted values and events -> a product-line override and a rep factor
-> a task and its overdue notification -> the discount approval flow -> forecast, home and the movement waterfall
reconcile -> a two-pane Compare query reconciles with them and carries the quality block -> a Copilot turn (scripted
model) answers a comparison from its tools with checked numbers, saves a report after confirmation and never sees
another rep's records -> the Digiprise connection goes shadow against a fake Digiprise, claims, then two_way with the
push echo, and nothing is duplicated anywhere.

The steps share one in-memory database and run in order (pytest.ini pins a module to one worker). All data is
invented: names, domains and amounts only mimic the patterns of a real export."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import csv
import io
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import cache
import crm
import crm_copilot as cc
import crm_links
import crm_metrics as mx
import crm_model as cm
import crm_sync
import crm_work
import ops

_loop = asyncio.new_event_loop()
TODAY = date.today()
Q_START, Q_END = (date.fromisoformat(x) for x in mx.preset_period("this_quarter", TODAY.isoformat()))
API = "/api/admin/crm"
S: dict = {}  # what one step hands the next


def run(coro):
    return _loop.run_until_complete(coro)


def fmt(d: date) -> str:
    return d.strftime("%b %d, %Y")


def ago(days: int) -> str:
    return fmt(TODAY - timedelta(days=days))


# --- the CSV copy, shaped like a Digiprise export ------------------------------------------------------------------------------

COMPANIES = [
    {"Company name": "Halvard Systems Inc", "Company domain name": "halvard.example", "Country/Region": "United States", "Company owner": "Pat Rep",
     "Owner User Id": "Pat Rep", "associateddeals": "2"},
    {"Company name": "Halvard Systems GmbH", "Company domain name": "halvard.example", "Country/Region": "Germany", "Company owner": "Pat Rep",
     "Owner User Id": "Pat Rep", "associateddeals": "1"},
    {"Company name": "Brightwater Labs", "Company domain name": "brightwater.example", "Country/Region": "United Kingdom", "Company owner": "Pat Rep",
     "associateddeals": "2"},
    {"Company name": "Brightwater Labs", "Company domain name": "brightwater.example", "Country/Region": "United Kingdom", "Industry": "Biotech"},
    {"Company name": "Orchid Freight KK", "Company domain name": "orchid.example", "Country/Region": "Japan", "Company owner": "Zed Other",
     "associateddeals": "1"},
]
CONTACTS = [
    {"Contact ID": "c-101", "Name": "Hana Hollis", "Email": "hana@halvard.example", "Country": "United States", "Contact owner": "Pat Rep"},
    {"Contact ID": "c-102", "Name": "Gerd Gruber", "Email": "gerd@halvard.example", "Country": "Germany", "Contact owner": "Pat Rep"},
    {"Contact ID": "c-103", "Name": "Bea Brook", "Email": "bea@brightwater.example", "Contact owner": "Pat Rep"},
    {"Contact ID": "c-104", "Name": "Oki Ota", "Email": "oki@orchid.example", "Contact owner": "Zed Other"},
]


def deal(name, company, stage, amount, products, owner="Pat Rep", close=None, created=None, **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "Product(s)": products,
            "CreatedDate": created or ago(45), "Close Date": close or fmt(Q_END), "Deal Owner": owner, "Pipeline": "S",
            "Deal Region": "North America", "DealType": "Net New Prospect", **kw}


DEALS = [
    # Two products in one field, split by the export's licence / service amounts.
    deal("Halvard archive", "Halvard Systems Inc", "Qualified", "$150,000", "Solix EAI; Services", contact="Hana Hollis",
         LicenseAmount="$100,000", ServiceAmount="$50,000"),
    # A misspelt product.
    deal("Halvard DE retirement", "Halvard Systems GmbH", "Pricing Negotiation", "$60,000", "Aplication Retirment", contact="Gerd Gruber",
         **{"Deal Region": "Europe", "Country/Region": "Germany"}),
    deal("Brightwater lake", "Brightwater Labs", "Closed Won", "$80,000", "Solix Data Lake", close=fmt(TODAY - timedelta(days=2)),
         contact="Bea Brook", **{"Deal Region": "Europe"}),
    # A product nobody has heard of, and three products with odd separators.
    deal("Brightwater mystery", "Brightwater Labs", "Presentation Scheduled", "$40,000", "Quantum Widget Suite", **{"Deal Region": "Europe"}),
    deal("Brightwater bundle", "Brightwater Labs", "Qualified", "$90,000", "Solix Masking / Test Data Management;Solix Data Lake",
         **{"Deal Region": "Europe"}),
    deal("Orchid migration", "Orchid Freight KK", "Qualified", "$70,000", "Solix EAI", owner="Zed Other", contact="Oki Ota",
         **{"Deal Region": "APAC"}),
]


def _csv(rows) -> bytes:
    keys = []
    for r in rows:
        keys += [k for k in r if k not in keys]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=keys)
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


def upload_and_import(client, db, rows, name, obj, **kw) -> dict:
    data = _csv(rows)
    up = client.post(f"{API}/uploads", json={"filename": name, "size": len(data)})
    assert up.status_code == 201, up.text
    uid = up.json()["id"]
    assert client.put(f"{API}/uploads/{uid}", params={"offset": 0}, content=data).json()["received"] == len(data)
    pv = client.post(f"{API}/uploads/{uid}/preview", json={}).json()
    assert pv["object"] == obj, pv
    job = client.post(f"{API}/uploads/{uid}/import", json={"object": obj, **kw})
    assert job.status_code == 200, job.text
    run(crm.run_import())
    return one(db, "crm_imports", {"id": job.json()["id"]})


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    run(db.settings.update_one({"key": "team"}, {"$set": {"members": [
        {"name": "Pat Rep", "email": "pat.rep@example.com", "reports_to": "Mia Boss"},
        {"name": "Mia Boss", "email": "mia.boss@example.com"},
        {"name": "Zed Other", "email": "zed.other@example.com"}]}}, upsert=True))
    cache.bump("crm")
    yield client, db
    cc.LLM = None


_users: dict = {}


def user(admin, email, role="sales", seniority=None):
    if email in _users:
        return _users[email]
    r = admin.post("/api/admin/users", json={"email": email, "name": email.split("@")[0].replace(".", " ").title(), "role": role})
    assert r.status_code == 201, r.text
    if seniority:
        assert admin.put(f"/api/admin/access/users/{r.json()['user']['id']}", json={"seniority": seniority}).status_code == 200
    import server
    c = TestClient(server.app)
    tok = c.post("/api/auth/login", json={"email": email, "password": r.json()["temporary_password"]}).json()["access_token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    _users[email] = c
    return c


def one(db, coll, q):
    return run(db[coll].find_one(q, {"_id": 0}))


def deal_named(db, name):
    return one(db, "crm_deals", {"name": name})


def counts(db) -> dict:
    return {c: run(db[c].count_documents({"merged_into": {"$exists": False}})) for c in ("crm_deals", "crm_companies", "crm_contacts")}


def no_duplicates(db):
    """Every live record once: one deal per name, one account per name and country, one contact per email, one ID per record."""
    deals = run(db.crm_deals.find({"merged_into": {"$exists": False}, "deleted": {"$ne": True}}, {"_id": 0, "name": 1}).to_list(None))
    names = [d["name"] for d in deals]
    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)
    accts = run(db.crm_companies.find({"merged_into": {"$exists": False}, "placeholder": {"$ne": True}}, {"_id": 0, "name": 1, "country": 1})
                .to_list(None))
    keys = [(a["name"], a.get("country")) for a in accts]
    assert len(keys) == len(set(keys)), keys
    emails = [c["email"] for c in run(db.crm_contacts.find({"merged_into": {"$exists": False}, "email": {"$nin": [None, ""]}},
                                                          {"_id": 0, "email": 1}).to_list(None))]
    assert len(emails) == len(set(emails)), emails
    ext = run(db.crm_external_ids.find({}, {"_id": 0, "obj": 1, "markhub_id": 1, "external_id": 1}).to_list(None))
    per_record = [(e["obj"], e["markhub_id"]) for e in ext]
    assert len(per_record) == len(set(per_record)), "a record holds two Digiprise IDs"


# --- 1. Import the CSV copy ---------------------------------------------------------------------------------------------------

def test_01_import_the_digiprise_csv_copy(app):
    client, db = app
    for rows, name, obj in ((COMPANIES, "Company.csv", "company"), (CONTACTS, "Contact.csv", "contact"), (DEALS, "Deal.csv", "deal")):
        S.setdefault("imports", {})[obj] = upload_and_import(client, db, rows, name, obj)
    jobs = {j["object"]: j for j in client.get(f"{API}/imports").json()}
    assert {o: j["status"] for o, j in jobs.items()} == {"company": "done", "contact": "done", "deal": "done"}
    assert jobs["company"]["counts"]["added"] == 4 and jobs["company"]["counts"]["merged_duplicates"] == 1  # the repeated Brightwater row
    assert jobs["contact"]["counts"]["added"] == 4 and jobs["deal"]["counts"]["added"] == 6
    us, de = one(db, "crm_companies", {"name": "Halvard Systems Inc"}), one(db, "crm_companies", {"name": "Halvard Systems GmbH"})
    assert us["id"] != de["id"] and us["domain"] == de["domain"] == "halvard.example"  # one domain, two countries: two accounts
    assert one(db, "crm_companies", {"name": "Brightwater Labs"})["industry"] == "Biotech"  # duplicate rows merged field by field
    assert deal_named(db, "Halvard archive")["company_id"] == us["id"] and deal_named(db, "Halvard DE retirement")["company_id"] == de["id"]
    S["acct"] = {a["name"]: a["id"] for a in run(db.crm_companies.find({}, {"_id": 0, "name": 1, "id": 1}).to_list(None))}
    assert one(db, "crm_contacts", {"email": "hana@halvard.example"})["company_id"] == us["id"]
    assert one(db, "crm_contacts", {"email": "gerd@halvard.example"})["company_id"] == de["id"]  # the country picks the German entity
    # Bad product tags: a misspelling and an unknown product wait for review; a clean multi-product field is split by the export's amounts.
    arch = deal_named(db, "Halvard archive")
    assert [(x["product"], x["kind"], x["value_usd"]) for x in arch["lines"]] == [("Enterprise AI", "license", 100000), ("Services", "service", 50000)]
    assert all(not x["confirmed"] for x in arch["lines"])
    for name in ("Halvard DE retirement", "Brightwater mystery"):
        d = deal_named(db, name)
        assert not d.get("lines") and d["product_review"] == "pending", name
    # The same file again changes nothing.
    again = upload_and_import(client, db, DEALS, "Deal.csv", "deal")
    assert again["counts"].get("added", 0) == 0 and again["counts"].get("unchanged") == 6, again["counts"]
    assert counts(db) == {"crm_deals": 6, "crm_companies": 4, "crm_contacts": 4}
    no_duplicates(db)


# --- 2. Link repair and product repair: dry run, apply, undo, apply --------------------------------------------------------------

def _repair(client, kind, dry_run):
    r = client.post(f"{API}/repair/{kind}", json={"dry_run": dry_run})
    assert r.status_code == 202, r.text
    run(crm_links.work_repairs())
    out = client.get(f"{API}/repair/runs/{r.json()['id']}").json()
    assert out["status"] == "done", out
    return out


def _undo(client, run_id):
    assert client.post(f"{API}/repair/runs/{run_id}/undo").status_code == 202
    run(crm_links.work_repairs())
    assert client.get(f"{API}/repair/runs/{run_id}").json()["status"] == "undone"


def _snapshot(db):
    return {"links": run(db.crm_links.count_documents({})), "orgs": run(db.crm_organizations.count_documents({})),
            "org_of": {a["name"]: a.get("organization_id") for a in run(db.crm_companies.find({}, {"_id": 0, "name": 1, "organization_id": 1})
                                                                                          .to_list(None))},
            "lines": {d["name"]: [x["product"] for x in d.get("lines") or []] for d in run(db.crm_deals.find({}, {"_id": 0}).to_list(None))},
            "products": run(db.crm_products.count_documents({}))}


def test_02_link_repair_dry_run_apply_undo_apply(app):
    client, db = app
    before = _snapshot(db)
    dry = _repair(client, "links", True)
    assert dry["report"]["counts"]["would_companies_created"] == 1 and dry["report"]["counts"]["would_accounts_grouped"] == 2
    assert _snapshot(db) == before  # a dry run writes nothing
    first = _repair(client, "links", False)
    rep = first["report"]
    assert rep["before"]["companies"] == 0 and rep["after"]["companies"] == 1 and rep["after"]["accounts_in_company"] == 2
    assert rep["after"]["deals_with_account"] == 6 and rep["after"]["contacts_with_account"] == 4
    grouped = _snapshot(db)["org_of"]
    assert grouped["Halvard Systems Inc"] and grouped["Halvard Systems Inc"] == grouped["Halvard Systems GmbH"]  # one company, two geographies
    assert not grouped["Brightwater Labs"] and not grouped["Orchid Freight KK"]
    assert next(r for r in client.get(f"{API}/repair/runs").json()["runs"] if r["id"] == first["id"])["can_undo"]
    _undo(client, first["id"])
    assert _snapshot(db) == before  # undo puts every link and company back
    second = _repair(client, "links", False)
    after = _snapshot(db)
    assert after["orgs"] == 1 and after["org_of"]["Halvard Systems Inc"] == after["org_of"]["Halvard Systems GmbH"]
    org = client.get(f"{API}/organizations/{after['org_of']['Halvard Systems Inc']}").json()
    assert {g["country"] for g in org["by_geography"]} == {"United States", "Germany"} and org["totals"]["accounts"] == 2
    S["halvard_org"] = org["organization"]["id"]
    assert counts(db) == {"crm_deals": 6, "crm_companies": 4, "crm_contacts": 4}
    no_duplicates(db)
    _ = second


def test_03_product_repair_dry_run_apply_undo_apply(app):
    client, db = app
    before = _snapshot(db)
    dry = _repair(client, "products", True)
    assert dry["report"]["new_products"] == [{"name": "Quantum Widget Suite", "family": "Other"}]
    assert _snapshot(db) == before  # nothing written, not even the new product
    first = _repair(client, "products", False)
    rep = first["report"]
    assert rep["before"]["with_lines"] == 4 and rep["after"]["with_lines"] == 6 and rep["after"]["needs_review"] < rep["before"]["needs_review"]
    assert "Unassigned" in rep["before"]["open_won_amount_by_line"] and "Unassigned" not in rep["after"]["open_won_amount_by_line"]
    fixed = _snapshot(db)["lines"]
    assert fixed["Halvard DE retirement"] == ["Application Retirement"] and fixed["Brightwater mystery"] == ["Quantum Widget Suite"]
    assert fixed["Halvard archive"] == before["lines"]["Halvard archive"]  # good lines are left alone
    _undo(client, first["id"])
    assert _snapshot(db) == before
    _repair(client, "products", False)
    assert _snapshot(db)["lines"] == fixed
    # The even split of the bundle waits in Needs product lines: the rep puts the real values in.
    q = client.get(f"{API}/review/products").json()
    item = next(i for i in q["items"] if i["deal"]["name"] == "Brightwater bundle")
    vals = {"Data Lake": 50000, "Masking": 25000, "Test Data Management": 15000}
    r = client.post(f"{API}/review/products/{item['deal']['id']}", json={"action": "accept",
                                                                         "lines": [{"id": x["id"], "value": vals[x["product"]]} for x in item["lines"]]})
    assert r.status_code == 200, r.text
    d = r.json()["deal"]
    assert d["amount"] == 90000 and all(x["confirmed"] for x in d["lines"]) and d["product_review"] == "done"
    assert not any(i["deal"]["name"] == "Brightwater bundle" for i in client.get(f"{API}/review/products").json()["items"])
    # An import after the repair keeps the repaired and accepted lines and adds nothing.
    again = upload_and_import(client, db, DEALS, "Deal.csv", "deal")
    assert again["counts"].get("added", 0) == 0
    assert _snapshot(db)["lines"] == fixed and [x["value_usd"] for x in deal_named(db, "Brightwater bundle")["lines"]] == [50000, 25000, 15000]
    no_duplicates(db)


# --- 3. A new company, a second-geography account, a contact and a two-line deal ------------------------------------------------

def _product(client, name):
    return next(p for p in client.get(f"{API}/products").json()["products"] if p["name"] == name)


def test_04_create_company_accounts_contact_and_a_two_line_deal(app):
    client, db = app
    pat = user(client, "pat.rep@example.com")
    user(client, "mia.boss@example.com", seniority="manager")
    user(client, "zed.other@example.com")
    r = pat.post(f"{API}/organizations", json={"name": "Lumen Retail Group", "domain": "lumen.example"})
    assert r.status_code == 201, r.text
    org = r.json()["organization"]
    us = pat.post(f"{API}/organizations/{org['id']}/accounts", json={"country": "United States", "owner": "Pat Rep"})
    assert us.status_code == 201, us.text
    assert pat.post(f"{API}/organizations/{org['id']}/accounts", json={"name": "Lumen Retail SAS"}).status_code == 422  # country required
    fr = pat.post(f"{API}/organizations/{org['id']}/accounts", json={"name": "Lumen Retail SAS", "country": "France", "owner": "Pat Rep"})
    assert fr.status_code == 201, fr.text
    us, fr = us.json(), fr.json()
    assert us["organization_id"] == fr["organization_id"] == org["id"] and us["domain"] == fr["domain"] == "lumen.example"
    assert us["country"] == "United States" and fr["country"] == "France" and us["origin"] == "markhub"
    detail = pat.get(f"{API}/organizations/{org['id']}").json()
    assert {g["country"] for g in detail["by_geography"]} == {"United States", "France"}
    c = pat.post(f"{API}/contacts", json={"name": "Lea Laurent", "email": "lea@lumen.example", "company_id": fr["id"]})
    assert c.status_code == 201, c.text
    assert pat.post(f"{API}/contacts", json={"name": "Lea L", "email": "LEA@lumen.example", "company_id": fr["id"]}).status_code == 409
    lea = c.json()
    arch, svc = _product(client, "Enterprise Archiving"), _product(client, "Services")
    body = {"name": "Lumen archive", "company_id": fr["id"], "primary_contact_id": lea["id"], "pipeline": "commercial", "stage": "qualified",
            "close_date": (Q_END - timedelta(days=3)).isoformat(),
            "lines": [{"product_id": arch["id"], "qty": 2, "unit_price": 50000}, {"product_id": svc["id"], "value": 50000}]}
    r = pat.post(f"{API}/deals", json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    d = out["deal"]
    assert d["amount"] == 150000 and d["amount_source"] == "lines" and d["weighted_amount"] == 30000 and d["owner"] == "Pat Rep"
    assert [(x["product"], x["value_usd"]) for x in d["lines"]] == [("Enterprise Archiving", 100000), ("Services", 50000)]
    assert d["company_id"] == fr["id"] and out["organization"]["id"] == org["id"] and out["contacts"][0]["primary"]
    created = next(e for e in out["events"] if e["kind"] == "created")
    assert created["weighted_after"] == 30000 and created["amount_after"] == 150000
    assert pat.post(f"{API}/deals", json={**body, "name": "Again", "lines": []}).status_code == 422  # qualified needs product lines
    S.update(org=org["id"], us=us["id"], fr=fr["id"], lea=lea["id"], deal=d["id"])
    assert counts(db) == {"crm_deals": 7, "crm_companies": 6, "crm_contacts": 5}
    no_duplicates(db)


def test_05_stage_moves_change_the_weighted_value_and_write_events(app):
    client, db = app
    pat = user(client, "pat.rep@example.com")
    did = S["deal"]
    steps = [("presentation", 30000, 45000), ("technical_evaluation", 45000, 75000), ("pricing", 75000, 112500), ("presentation", 112500, 45000),
             ("pricing", 45000, 112500)]
    for stage, before, after in steps:
        r = pat.post(f"{API}/deals/{did}/move", json={"stage": stage})
        assert r.status_code == 200, r.text
        m = r.json()
        assert (m["weighted_before"], m["weighted_after"], m["weighted_delta"]) == (before, after, after - before), (stage, m)
    d = pat.get(f"{API}/deals/{did}").json()
    assert d["deal"]["forecast_category"] == "best_case" and d["deal"]["probability"] == 0.75
    evs = sorted(run(db.crm_deal_events.find({"deal_id": did, "field": "stage"}, {"_id": 0}).to_list(50)), key=lambda e: e["detected_at"])
    assert [e["kind"] for e in evs] == ["advanced", "advanced", "advanced", "moved_back", "advanced"]
    assert [(e["weighted_before"], e["weighted_after"]) for e in evs] == [(b, a) for _, b, a in steps]
    assert all(e["amount_before"] == e["amount_after"] == 150000 for e in evs)
    assert run(db.crm_inbox.count_documents({"kind": "deal_moved", "entity.id": did, "user_email": "pat.rep@example.com"})) == 0  # not for your own move


def test_06_product_line_override_and_rep_factor(app):
    client, db = app
    did = S["deal"]
    r = client.put(f"{API}/weighting", json={"family_overrides": {"commercial": {"Services": {"pricing": 0.5}}}, "rep_factors": {"Pat Rep": {"*": 1.1}}})
    assert r.status_code == 200, r.text
    d = deal_named(db, "Lumen archive")
    by = {x["family"]: x for x in d["weighting"]["lines"]}
    assert by["Archiving"]["weighted"] == 82500 and by["Archiving"]["rep_factor"] == 1.1  # 100,000 x 0.75 x 1.1
    assert by["Services"]["weighted"] == 27500 and by["Services"]["override"] is True    # 50,000 x 0.5 x 1.1
    assert d["weighted_amount"] == 110000 and d["probability"] == round(110000 / 150000, 4)
    ev = one(db, "crm_deal_events", {"deal_id": did, "kind": "reweighted"})
    assert ev["weighted_before"] == 112500 and ev["weighted_after"] == 110000
    assert client.get(f"{API}/deals/{did}").json()["deal"]["weighted_amount"] == 110000


# --- 4. Work: a task that goes overdue, and the discount approval ---------------------------------------------------------------

def test_07_task_and_overdue_notification(app):
    client, db = app
    pat, zed = user(client, "pat.rep@example.com"), user(client, "zed.other@example.com")
    did = S["deal"]
    r = pat.post(f"{API}/tasks", json={"type": "call", "title": "Call Lea about the pilot", "deal_id": did, "priority": "high",
                                       "due_at": (TODAY - timedelta(days=3)).isoformat()})
    assert r.status_code == 201, r.text
    task = r.json()
    assert task["company_id"] == S["fr"] and task["owner_email"] == "pat.rep@example.com"
    mine = pat.get(f"{API}/tasks").json()
    assert mine["counts"].get("overdue") == 1 and mine["tasks"][0]["deal_name"] == "Lumen archive" and mine["tasks"][0]["bucket"] == "overdue"
    assert not zed.get(f"{API}/tasks").json()["tasks"] and zed.patch(f"{API}/tasks/{task['id']}", json={"status": "done"}).status_code == 404
    unread = pat.get("/api/admin/inbox/count").json()["unread"]
    out = run(crm_work.maintain())  # what the ops loop runs every few minutes
    assert out["tasks"] >= 1, out
    inbox = pat.get("/api/admin/inbox").json()
    late = [i for i in inbox["items"] if i["kind"] == "task_overdue" and i["entity"]["id"] == task["id"]]
    assert len(late) == 1 and late[0]["title"] == "Overdue: Call Lea about the pilot" and not late[0]["read"]
    assert inbox["unread"] > unread and pat.get("/api/admin/inbox/count").json()["unread"] == inbox["unread"]
    assert not any(i["kind"] == "task_overdue" for i in zed.get("/api/admin/inbox").json()["items"])  # own items only
    run(crm_work.maintain())
    assert run(db.crm_inbox.count_documents({"kind": "task_overdue", "entity.id": task["id"]})) == 1  # once per task
    assert pat.post("/api/admin/inbox/read", json={"ids": [late[0]["id"]]}).json()["marked"] == 1
    done = pat.patch(f"{API}/tasks/{task['id']}", json={"status": "done", "outcome": "Pilot agreed"}).json()
    assert done["status"] == "done"
    tl = pat.get(f"{API}/activities", params={"deal_id": did}).json()["activities"]
    assert any(a.get("task_id") == task["id"] and a["type"] == "call" for a in tl)


def test_08_discount_approval_flow(app):
    client, db = app
    pat, mia = user(client, "pat.rep@example.com"), user(client, "mia.boss@example.com")
    did = S["deal"]
    arch = next(x for x in deal_named(db, "Lumen archive")["lines"] if x["product"] == "Enterprise Archiving")
    r = pat.patch(f"{API}/deals/{did}/lines/{arch['id']}", json={"discount_pct": 20})
    assert r.status_code == 200, r.text
    d = r.json()["deal"]
    assert d["amount"] == 130000 and d["approval"]["status"] == "pending" and d["approval"]["approver"] == "mia.boss@example.com"
    assert d["weighted_amount"] == 66000 + 27500  # 80,000 x 0.75 x 1.1 + 50,000 x 0.5 x 1.1
    asked = [i for i in mia.get("/api/admin/inbox").json()["items"] if i["kind"] == "approval_requested"]
    assert len(asked) == 1 and asked[0]["entity"]["id"] == did
    r = pat.post(f"{API}/deals/{did}/move", json={"stage": "contract"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "approval_pending"
    assert pat.post(f"{API}/deals/{did}/approval", json={"action": "approve"}).status_code == 403  # not your own deal's discount
    r = mia.post(f"{API}/deals/{did}/approval", json={"action": "approve", "note": "Fine for the pilot"})
    assert r.status_code == 200 and r.json()["approval"]["status"] == "approved"
    assert any(i["kind"] == "approval_approved" and i["entity"]["id"] == did for i in pat.get("/api/admin/inbox").json()["items"])
    m = pat.post(f"{API}/deals/{did}/move", json={"stage": "contract"}).json()
    assert m["weighted_before"] == 93500 and m["weighted_after"] == round(130000 * 0.95, 2)  # 0.9 x 1.1 is capped at 0.95 on both lines
    assert all(x.get("capped") for x in m["weighting"]["lines"]) and m["deal"]["forecast_category"] == "commit"
    kinds = [e["kind"] for e in run(db.crm_deal_events.find({"deal_id": did}, {"_id": 0}).to_list(100))]
    assert {"approval_requested", "approval_approved", "lines_changed"} <= set(kinds)
    S["lumen_weighted"] = m["weighted_after"]


# --- 5. Forecast, home and the movement waterfall agree; Compare agrees with them --------------------------------------------------

def _open_deals(client):
    deals = client.get(f"{API}/deals", params={"per_page": 500}).json()["deals"]
    return [d for d in deals if d["stage_group"] == "open" and Q_START.isoformat() <= (d.get("close_date") or "") <= Q_END.isoformat()]


def test_09_forecast_home_and_movement_reconcile(app):
    client, db = app
    pat = user(client, "pat.rep@example.com")
    q = cm.quarter_of(TODAY.isoformat())
    r = client.put(f"{API}/quotas", json={"quotas": [{"owner_email": "pat.rep@example.com", "period": q, "amount_usd": 500000},
                                                      {"owner_email": "zed.other@example.com", "period": q, "amount_usd": 200000}]})
    assert r.status_code == 200, r.text
    open_now = _open_deals(client)
    weighted = round(sum(d["weighted_amount"] for d in open_now), 2)
    assert weighted == 253000  # 33,000 + 49,500 + 13,200 + 19,800 (rep factor 1.1) + 14,000 (Zed) + 123,500 (Lumen)
    f = client.get(f"{API}/forecast").json()
    c = f["cards"]
    assert (c["won"], c["commit"], c["best_case"], c["pipeline"], c["weighted"], c["quota"]) == (80000, 130000, 60000, 350000, weighted, 700000)
    assert c["commit"] + c["best_case"] + c["pipeline"] == round(sum(d["amount"] for d in open_now), 2)
    for k in ("won", "commit", "best_case", "pipeline", "weighted"):
        assert round(sum(m[k] for m in f["by_month"]), 2) == c[k], k
        assert round(sum(r[k] for r in f["by_rep"]), 2) == c[k], k
    pat_f = next(r for r in f["by_rep"] if r["owner"] == "Pat Rep")
    assert (pat_f["won"], pat_f["weighted"], pat_f["quota"]) == (80000, 239000, 500000)
    # The rep's home shows the same figures as the rep's forecast row.
    h = pat.get(f"{API}/home", params={"persona": "rep"}).json()
    k = h["kpis"]
    assert k["won"]["value"] == pat_f["won"] and k["won"]["quota"] == pat_f["quota"] and k["weighted"]["value"] == pat_f["weighted"]
    assert (k["commit"]["value"], k["best_case"]["value"], k["pipeline"]["value"]) == (pat_f["commit"], pat_f["best_case"], pat_f["pipeline"])
    assert k["open"]["value"] == pat_f["commit"] + pat_f["best_case"] + pat_f["pipeline"] and h["quality"]["included"] == 6
    assert pat.get(f"{API}/forecast").json()["cards"]["weighted"] == pat_f["weighted"]  # the rep's own forecast is their row
    assert [t["title"] for t in h["tasks"]["overdue"]] == []  # the overdue task was done
    # The leader's home: same totals, and its waterfall is the quarter's /movement waterfall.
    lead = client.get(f"{API}/home", params={"persona": "leader"}).json()
    assert lead["kpis"]["won"]["value"] == c["won"] and lead["kpis"]["weighted"]["value"] == c["weighted"] and lead["bookings"]["period"]["quota"] == 700000
    m = client.get(f"{API}/movement", params={"preset": "this_quarter"}).json()["weighted_waterfall"]
    assert lead["movement"]["steps"] == m["steps"] and lead["movement"]["end"] == c["weighted"]
    steps = {x["key"]: (x["amount"], x["count"]) for x in m["steps"]}
    assert m["reconciles"] and round(sum(a for key, (a, _) in steps.items() if key != "end"), 2) == steps["end"][0] == weighted
    # Lumen: +15,000 +30,000 +37,500 -67,500 +67,500 (moves) and +30,000 to contract; the rep factor lifted Pat's four imports.
    assert steps["advanced"] == (112500, 6) and steps["value_up"] == (10500, 4)
    assert steps["value_down"] == (-19000, 2)  # Lumen: the Services override (-2,500) and the discount (-16,500)
    assert steps["slipped"] == (0, 0) and steps["lost"] == (0, 0)


def test_10_compare_two_panes_reconcile_and_carry_quality(app):
    client, db = app
    pat = user(client, "pat.rep@example.com")
    f = client.get(f"{API}/forecast").json()
    pat_f = next(r for r in f["by_rep"] if r["owner"] == "Pat Rep")
    body = {"measures": ["won", "open", "weighted", "count"], "group_by": "owner", "date_basis": "close_date", "date_range": {"preset": "this_quarter"},
            "compare": [{"label": "Pat only", "filters": {"owner": ["Pat Rep"]}}]}
    r = client.post(f"{API}/query", json=body)
    assert r.status_code == 200, r.text
    res = r.json()
    assert [p["label"] for p in res["panes"]] == ["Current", "Pat only"]
    whole, pats = res["panes"][0]["totals"], res["panes"][1]["totals"]
    c = f["cards"]
    assert (whole["won"], whole["weighted"], whole["open"]) == (c["won"], c["weighted"], c["commit"] + c["best_case"] + c["pipeline"])
    assert (pats["won"], pats["weighted"], pats["open"]) == (pat_f["won"], pat_f["weighted"], pat_f["commit"] + pat_f["best_case"] + pat_f["pipeline"])
    for key in ("won", "open", "weighted", "count"):
        assert round(sum(row["values"][key] for row in res["rows"]), 2) == res["totals"][key] == whole[key], key
    assert res["deltas"][0]["weighted"]["abs"] == round(whole["weighted"] - pats["weighted"], 2)
    # The quality block: on the answer and on each pane, counting the same deals.
    for qb in (res["quality"], res["panes"][0]["quality"], res["panes"][1]["quality"]):
        assert {"included", "excluded", "assumed_usd", "unconfirmed_lines", "ambiguous_links"} <= set(qb)
    assert res["panes"][0]["quality"]["included"] == whole["count"] == 7 and res["panes"][1]["quality"]["included"] == pats["count"] == 6
    assert res["quality"]["unconfirmed_lines"] == 5  # imported lines nobody has confirmed (the bundle and Lumen are confirmed)
    # The same query as Pat sees only Pat: the first pane equals the admin's "Pat only" pane.
    mine = pat.post(f"{API}/query", json=body).json()
    assert mine["panes"][0]["totals"] == pats and {row["label"] for row in mine["rows"]} == {"Pat Rep"}
    assert "Pat Rep" in client.post(f"{API}/query/csv", json=body).text
    S["compare_body"] = body
