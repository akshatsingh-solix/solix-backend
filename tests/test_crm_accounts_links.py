"""CRM accounts, companies, contacts and links through the API (build spec §1, §2, §7): create, edit, move, merge, the
Needs linking queue, the link repair job (dry run, apply, undo) and who may see what. All data is invented."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio

import pytest
from fastapi.testclient import TestClient

import crm
import crm_links

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


def deal(name, company, owner="Pat Rep", **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": "Qualified", "Total Amount": "$50,000", "CreatedDate": "Mar 3, 2026",
            "Close Date": "Mar 31, 2027", "Deal Owner": owner, "Product(s)": "Solix Enterprise Archiving", "Pipeline": "S",
            "Deal Region": "North America", "DealType": "New Business", **kw}


COMPANIES = [
    {"Company name": "Northwind Traders LLC", "Company domain name": "northwind.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
    {"Company name": "Northwind Traders GmbH", "Company domain name": "northwind.example", "Country/Region": "Germany", "Company owner": "Hans Rep"},
    {"Company name": "Contoso Ltd", "Company domain name": "contoso.example", "Country/Region": "United Kingdom", "Company owner": "Hans Rep"},
    {"Company name": "Twin Co", "Country/Region": "United States"},
    {"Company name": "Twin Co", "Country/Region": "France"},
]
CONTACTS = [
    {"Contact ID": "k1", "Name": "Ana Weber", "Email": "ana@northwind.example", "Country": "Germany", "Contact owner": "Hans Rep"},
    {"Contact ID": "k2", "Name": "Ben Buyer", "Email": "ben@northwind.example", "Country": "United States", "Contact owner": "Pat Rep"},
    {"Contact ID": "k3", "Name": "Cara Chief", "Email": "cara@contoso.example", "Contact owner": "Hans Rep"},
]
DEALS = [
    deal("NW archive", "Northwind Traders LLC", contact="Ben Buyer"),
    deal("Contoso AI", "Contoso", owner="Hans Rep", **{"Contact Email": "cara@contoso.example"}),
    deal("Twin deal", "Twin Co", **{"Deal Region": ""}),
]


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    import storage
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


def one(db, coll, q):
    return run(db[coll].find_one(q, {"_id": 0}))


def acc(db, name):
    return one(db, "crm_companies", {"name": name})


# --- multi-entity accounts and their links ------------------------------------------------------------------------------

def test_two_entities_on_one_domain_keep_their_own_people_and_deals(app):
    client, db = app
    llc, gmbh = acc(db, "Northwind Traders LLC"), acc(db, "Northwind Traders GmbH")
    assert llc["id"] != gmbh["id"]
    assert one(db, "crm_contacts", {"email": "ana@northwind.example"})["company_id"] == gmbh["id"]
    assert one(db, "crm_contacts", {"email": "ben@northwind.example"})["company_id"] == llc["id"]
    d = client.get(f"/api/admin/crm/deals/{one(db, 'crm_deals', {'name': 'NW archive'})['id']}").json()
    assert d["company"]["id"] == llc["id"] and [c["name"] for c in d["contacts"]] == ["Ben Buyer"] and d["contacts"][0]["primary"]
    assert {l["kind"] for l in d["links"]} == {"deal_account", "deal_contact"} and all(l["linked_by"] == "auto" for l in d["links"])


def test_needs_linking_queue_accept_and_never_again(app):
    client, db = app
    q = client.get("/api/admin/crm/review/links", params={"kind": "deal_account"}).json()
    item = next(i for i in q["items"] if i["from"]["name"] == "Twin deal")
    assert len(item["suggestions"]) == 2 and item["current"]["to"]["placeholder"]
    us = next(s for s in item["suggestions"] if s["to"]["country"] == "United States")
    r = client.post(f"/api/admin/crm/review/links/{us['id']}", json={"action": "accept"})
    assert r.status_code == 200, r.text
    d = one(db, "crm_deals", {"name": "Twin deal"})
    assert d["company_id"] == us["to"]["id"]
    run(crm.relink())  # a rebuild keeps the person's choice and drops the parked placeholder
    assert one(db, "crm_deals", {"name": "Twin deal"})["company_id"] == us["to"]["id"]
    assert not one(db, "crm_companies", {"placeholder": True, "name": "Twin Co"})
    assert not any(i["from"]["name"] == "Twin deal" for i in client.get("/api/admin/crm/review/links").json()["items"])
    rejected = run(db.crm_links.count_documents({"from.id": d["id"], "status": "rejected"}))
    assert rejected == 1  # the French suggestion, never proposed again


def test_manual_links_survive_relink_and_rejections_stick(app):
    client, db = app
    d = one(db, "crm_deals", {"name": "Contoso AI"})
    cara = one(db, "crm_contacts", {"email": "cara@contoso.example"})
    auto = next(l for l in client.get("/api/admin/crm/links", params={"entity": f"deal:{d['id']}"}).json()["links"] if l["kind"] == "deal_contact")
    assert auto["to"]["id"] == cara["id"] and auto["origin"] == "auto"
    assert client.delete(f"/api/admin/crm/links/{auto['id']}").status_code == 200
    run(crm.relink())
    assert cara["id"] not in (one(db, "crm_deals", {"id": d["id"]}).get("contact_ids") or [])  # not re-proposed
    r = client.post("/api/admin/crm/links", json={"kind": "deal_contact", "from": {"obj": "deal", "id": d["id"]}, "to": {"obj": "contact", "id": cara["id"]},
                                                  "role": "champion", "primary": True})
    assert r.status_code == 201, r.text
    assert r.json()["origin"] == "manual" and r.json()["pinned"]
    run(crm.relink())
    full = client.get(f"/api/admin/crm/deals/{d['id']}").json()
    assert full["contacts"][0]["id"] == cara["id"] and full["contacts"][0]["role"] == "champion" and full["deal"]["primary_contact_id"] == cara["id"]
    bad = client.post("/api/admin/crm/links", json={"kind": "deal_contact", "from": {"obj": "contact", "id": cara["id"]}, "to": {"obj": "contact", "id": cara["id"]}})
    assert bad.status_code == 422


# --- creating and editing ------------------------------------------------------------------------------------------------

def test_company_with_accounts_in_several_geographies(app):
    client, db = app
    r = client.post("/api/admin/crm/organizations", json={"name": "Northwind Group", "domain": "northwind.example",
                                                           "account_ids": [acc(db, "Northwind Traders LLC")["id"]]})
    assert r.status_code == 201, r.text
    org = r.json()["organization"]
    assert client.post(f"/api/admin/crm/organizations/{org['id']}/accounts", json={"name": "Northwind Japan"}).status_code == 422  # geography needed
    jp = client.post(f"/api/admin/crm/organizations/{org['id']}/accounts", json={"name": "Northwind Japan KK", "country": "Japan"})
    assert jp.status_code == 201, jp.text
    assert jp.json()["organization_id"] == org["id"] and jp.json()["domain"] == "northwind.example" and jp.json()["origin"] == "markhub"
    gm = acc(db, "Northwind Traders GmbH")
    assert client.patch(f"/api/admin/crm/companies/{gm['id']}", json={"organization_id": org["id"]}).status_code == 200
    page = client.get(f"/api/admin/crm/organizations/{org['id']}").json()
    assert {a["country"] for a in page["accounts"]} == {"United States", "Germany", "Japan"}
    assert page["totals"]["accounts"] == 3 and page["totals"]["contacts"] == 2 and any(g["country"] == "Germany" for g in page["by_geography"])
    acct = client.get(f"/api/admin/crm/companies/{gm['id']}").json()
    assert acct["organization"]["id"] == org["id"] and {s["country"] for s in acct["siblings"]} == {"United States", "Japan"}
    lst = client.get("/api/admin/crm/organizations", params={"q": "northwind"}).json()["organizations"]
    assert lst[0]["accounts"] == 3 and set(lst[0]["countries"]) == {"United States", "Germany", "Japan"}
    run(crm.relink())  # the organisation cache is rebuilt from links, not lost
    assert acc(db, "Northwind Traders GmbH")["organization_id"] == org["id"]


def test_duplicate_account_warning_then_merge(app):
    client, db = app
    a = client.post("/api/admin/crm/companies", json={"name": "Fabrikam Inc.", "domain": "https://www.fabrikam.example/", "country": "USA"})
    assert a.status_code == 201 and a.json()["domain"] == "fabrikam.example" and a.json()["country"] == "United States"
    dup = client.post("/api/admin/crm/companies", json={"name": "Fabrikam", "domain": "fabrikam.example", "country": "United States"})
    assert dup.status_code == 409 and dup.json()["detail"]["duplicates"]
    b = client.post("/api/admin/crm/companies", json={"name": "Fabrikam", "domain": "fabrikam.example", "country": "United States", "industry": "Retail",
                                                      "force": True}).json()
    p = client.post("/api/admin/crm/contacts", json={"name": "Fay Fab", "email": "fay@fabrikam.example", "company_id": b["id"]})
    assert p.status_code == 201, p.text
    m = client.post("/api/admin/crm/companies/merge", json={"keep_id": a.json()["id"], "merge_ids": [b["id"]]})
    assert m.status_code == 200, m.text
    kept = one(db, "crm_companies", {"id": a.json()["id"]})
    assert kept["industry"] == "Retail" and "Fabrikam" in kept["aliases"]
    assert one(db, "crm_companies", {"id": b["id"]})["merged_into"] == kept["id"]  # kept, out of every list
    assert one(db, "crm_contacts", {"id": p.json()["id"]})["company_id"] == kept["id"]
    assert client.get(f"/api/admin/crm/companies/{b['id']}").json()["company"]["id"] == kept["id"]
    names = [c["name"] for c in client.get("/api/admin/crm/companies", params={"q": "fabrikam"}).json()["companies"]]
    assert names == ["Fabrikam Inc."]


def test_contact_create_move_and_merge(app):
    client, db = app
    contoso = acc(db, "Contoso Ltd")
    nw = acc(db, "Northwind Traders LLC")
    assert client.post("/api/admin/crm/contacts", json={"name": "No Account"}).status_code == 422
    c1 = client.post("/api/admin/crm/contacts", json={"name": "Dan Dup", "email": "dan@contoso.example", "company_id": contoso["id"]}).json()
    assert client.post("/api/admin/crm/contacts", json={"name": "Dan", "email": "DAN@contoso.example", "company_id": contoso["id"]}).status_code == 409
    c2 = client.post("/api/admin/crm/contacts", json={"name": "Daniel Dup", "company_id": contoso["id"], "title": "CTO"}).json()
    mv = client.patch(f"/api/admin/crm/contacts/{c1['id']}", json={"company_id": nw["id"]})
    assert mv.status_code == 200 and mv.json()["company_id"] == nw["id"] and mv.json()["company_history"][0]["company_id"] == contoso["id"]
    run(crm.relink())  # the email says Contoso; the person said Northwind, and that stands
    assert one(db, "crm_contacts", {"id": c1["id"]})["company_id"] == nw["id"]
    m = client.post("/api/admin/crm/contacts/merge", json={"keep_id": c1["id"], "merge_ids": [c2["id"]]})
    assert m.status_code == 200
    kept = client.get(f"/api/admin/crm/contacts/{c2['id']}").json()["contact"]
    assert kept["id"] == c1["id"] and kept["title"] == "CTO"


# --- who sees what -------------------------------------------------------------------------------------------------------

def test_reps_only_reach_contacts_and_accounts_in_their_scope(app):
    client, db = app
    rep = _user(client, "pat.rep@example.com", "sales")
    cara = one(db, "crm_contacts", {"email": "cara@contoso.example"})
    ben = one(db, "crm_contacts", {"email": "ben@northwind.example"})
    assert rep.get(f"/api/admin/crm/contacts/{cara['id']}").status_code == 404
    assert rep.get(f"/api/admin/crm/contacts/{ben['id']}").status_code == 200
    look = rep.get("/api/admin/crm/lookup", params={"email": "cara@contoso.example"}).json()
    assert look["contact"] is None and look["company"] is None and not look["deals"]
    contoso = acc(db, "Contoso Ltd")
    assert rep.get("/api/admin/crm/contacts", params={"company_id": contoso["id"]}).json()["contacts"] == []
    assert rep.get(f"/api/admin/crm/companies/{contoso['id']}").status_code == 404
    nw = acc(db, "Northwind Traders LLC")
    assert "Ben Buyer" in [c["name"] for c in rep.get("/api/admin/crm/contacts", params={"company_id": nw["id"]}).json()["contacts"]]
    assert rep.get("/api/admin/crm/links", params={"entity": f"contact:{cara['id']}"}).status_code == 404
    assert rep.patch(f"/api/admin/crm/contacts/{cara['id']}", json={"title": "x"}).status_code == 404
    assert rep.post("/api/admin/crm/repair/links", json={"dry_run": True}).status_code == 403
    assert all(i["from"]["obj"] != "contact" or i["from"]["id"] != cara["id"] for i in rep.get("/api/admin/crm/review/links").json()["items"])


# --- repair --------------------------------------------------------------------------------------------------------------

def test_repair_dry_run_apply_and_undo(app):
    client, db = app
    # A record as older imports left it: no origin, no fingerprints, unlinked, keyed the old way.
    run(db.crm_deals.insert_one({"id": "legacy-1", "name": "Legacy NW deal", "company_name": "Northwind Traders LLC", "company_key": "northwind traders",
                                 "stage": "qualified", "stage_group": "open", "amount": 1000.0, "created_date": "2025-01-01", "source": "csv",
                                 "in_source": True, "match_key": "mk:legacy", "owner": "Pat Rep"}))
    run(db.crm_companies.update_one({"name": "Contoso Ltd"}, {"$unset": {"origin": "", "fingerprints": ""}}))
    links_before = run(db.crm_links.count_documents({}))
    r = client.post("/api/admin/crm/repair/links", json={})
    assert r.status_code == 202 and r.json()["dry_run"] is True
    run(crm_links.work_repairs())
    dry = client.get(f"/api/admin/crm/repair/runs/{r.json()['id']}").json()
    assert dry["status"] == "done" and dry["report"]["before"]["deals_without_account"] >= 1 and dry["report"]["counts"]["would_add_links"] >= 1
    assert run(db.crm_links.count_documents({})) == links_before and "origin" not in one(db, "crm_deals", {"id": "legacy-1"})  # dry: nothing written
    ap = client.post("/api/admin/crm/repair/links", json={"dry_run": False}).json()
    assert client.post("/api/admin/crm/repair/links", json={"dry_run": True}).status_code == 409  # one at a time
    run(crm_links.work_repairs())
    done = client.get(f"/api/admin/crm/repair/runs/{ap['id']}").json()
    assert done["status"] == "done", done
    legacy = one(db, "crm_deals", {"id": "legacy-1"})
    assert legacy["origin"] == "digiprise_csv" and legacy["fingerprints"] and legacy["company_id"] == acc(db, "Northwind Traders LLC")["id"]
    assert one(db, "crm_companies", {"name": "Contoso Ltd"})["origin"] == "digiprise_csv"
    assert done["report"]["after"]["deals_without_account"] < done["report"]["before"]["deals_without_account"]
    assert run(db.crm_link_migrations.count_documents({"run_id": ap["id"]})) >= 1
    runs = client.get("/api/admin/crm/repair/runs").json()["runs"]
    assert next(x for x in runs if x["id"] == ap["id"])["can_undo"] and not next(x for x in runs if x["id"] == r.json()["id"])["can_undo"]
    u = client.post(f"/api/admin/crm/repair/runs/{ap['id']}/undo")
    assert u.status_code == 202
    run(crm_links.work_repairs())
    assert client.get(f"/api/admin/crm/repair/runs/{ap['id']}").json()["status"] == "undone"
    legacy = one(db, "crm_deals", {"id": "legacy-1"})
    assert "origin" not in legacy and "fingerprints" not in legacy and not legacy.get("company_id")
    assert "origin" not in one(db, "crm_companies", {"name": "Contoso Ltd"})
    assert client.post(f"/api/admin/crm/repair/runs/{ap['id']}/undo").status_code == 409


def test_repair_groups_accounts_into_companies(app):
    client, db = app
    # Two accounts of one business on one domain in two countries, not grouped yet.
    run(crm.ingest("company", [{"Company name": "Tailspin Toys Inc", "Company domain name": "tailspin.example", "Country/Region": "United States"},
                               {"Company name": "Tailspin Toys SARL", "Company domain name": "tailspin.example", "Country/Region": "France"}],
                   source="csv"))
    ap = client.post("/api/admin/crm/repair/links", json={"dry_run": False}).json()
    run(crm_links.work_repairs())
    rep = client.get(f"/api/admin/crm/repair/runs/{ap['id']}").json()
    assert rep["status"] == "done" and rep["report"]["counts"].get("accounts_grouped", 0) >= 2
    us, fr = acc(db, "Tailspin Toys Inc"), acc(db, "Tailspin Toys SARL")
    assert us["organization_id"] and us["organization_id"] == fr["organization_id"]
    org = one(db, "crm_organizations", {"id": us["organization_id"]})
    assert org["name"].startswith("Tailspin") and not org.get("suggested")
    client.post(f"/api/admin/crm/repair/runs/{ap['id']}/undo")
    run(crm_links.work_repairs())
    assert not acc(db, "Tailspin Toys Inc").get("organization_id") and not one(db, "crm_organizations", {"id": org["id"]})


def test_organisation_merge(app):
    client, db = app
    a = client.post("/api/admin/crm/organizations", json={"name": "Wingtip A"}).json()["organization"]
    b = client.post("/api/admin/crm/organizations", json={"name": "Wingtip B"}).json()["organization"]
    x = client.post(f"/api/admin/crm/organizations/{b['id']}/accounts", json={"name": "Wingtip Brazil", "country": "Brazil"}).json()
    assert client.post("/api/admin/crm/organizations/merge", json={"keep_id": a["id"], "merge_ids": [b["id"]]}).status_code == 200
    assert x["organization_id"] == b["id"] and acc(db, "Wingtip Brazil")["organization_id"] == a["id"]
    assert client.get(f"/api/admin/crm/organizations/{b['id']}").status_code == 404


def test_a_file_cut_at_the_export_limit_is_flagged(app, monkeypatch):
    client, db = app
    import csv
    import io
    monkeypatch.setattr(crm, "EXPORT_LIMITS", (2,))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["Contact ID", "Name", "Email"])
    w.writeheader()
    w.writerows([{"Contact ID": "lim1", "Name": "Lim One", "Email": "one@limit.example"}, {"Contact ID": "lim2", "Name": "Lim Two", "Email": "two@limit.example"}])
    data = buf.getvalue().encode()
    up = client.post("/api/admin/crm/uploads", json={"filename": "contacts.csv", "size": len(data)}).json()
    client.put(f"/api/admin/crm/uploads/{up['id']}", params={"offset": 0}, content=data)
    job = client.post(f"/api/admin/crm/uploads/{up['id']}/import", json={"object": "contact"}).json()
    run(crm.run_import(job["id"]))
    done = one(db, "crm_imports", {"id": job["id"]})
    assert done["status"] == "done" and "export limit" in done["warning"]
