"""The CRM flows into Radar and the dashboards: Digiprise accounts become Radar accounts, their contacts become Radar
contacts, deals keep their lead source, and Home shows where the pipeline comes from.

Every name, domain and amount here is made up."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
from datetime import date, timedelta

import pytest

import crm
import radar

TODAY = date.today()
D = lambda days: (TODAY - timedelta(days=days)).strftime("%b %-d, %Y")

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


COMPANIES = [
    {"Company name": "Northwind Traders", "Company domain name": "northwind.example", "Country/Region": "Germany", "Industry": "Retail",
     "Number of Employees": "4200"},
    {"Company name": "Contoso Group", "Company domain name": "contoso.example", "Country/Region": "United States"},
    {"Company name": "Fabrikam Labs", "Company domain name": "fabrikam.example"},  # no deals: stays out of Radar
]
CONTACTS = [
    {"Name": "Ada North", "Email": "ada@northwind.example", "Company name": "Northwind Traders", "Job title": "CIO", "Contact ID": "k1",
     "MQL Source": "Marketing - website form", "Create Date": D(20)},
    {"Name": "Ben North", "Email": "ben@northwind.example", "Company name": "Northwind Traders", "Job title": "Records Manager", "Contact ID": "k2",
     "MQL Source": "Event - trade show list", "Create Date": D(40)},
    {"Name": "Cy Contoso", "Email": "cy@contoso.example", "Company name": "Contoso Group", "Job title": "Head of Data", "Contact ID": "k3"},
    {"Name": "Fay Fabrikam", "Email": "fay@fabrikam.example", "Company name": "Fabrikam Labs", "Job title": "CTO", "Contact ID": "k4"},
]


def deal(name, company, stage, amount, created, close, **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": created, "Close Date": close,
            "Deal Owner": "Pat Rep", "Product(s)": "Solix Application Retirement", "Pipeline": "S", "Deal Region": "Europe", "DealType": "New Business", **kw}


DEALS = [
    deal("Northwind archive", "Northwind Traders", "Closed Won", "$200,000", D(300), D(30), **{"Primary Deal Source": "Partner - Example SI"}),
    deal("Northwind retire", "Northwind Traders", "Qualified", "$90,000", D(50), D(-60),
         **{"Primary Deal Source": "Marketing", "Secondary Deal Source (Marketing)": "Web form fill"}),
    deal("Contoso pilot", "Contoso Group", "Closed Lost", "$40,000", D(500), D(400), **{"Primary Deal Source": "Sales"}),
]


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    # Radar found Contoso by itself, and someone added Cy by hand with a better title.
    import radar_service as rs
    contoso = run(rs.get_or_create_company("Contoso", domain="contoso.example", source="radar"))
    run(db.contacts.insert_one({"id": "radar-cy", "company_id": contoso["id"], "company": "Contoso", "name": "Cy Contoso", "email": "cy@contoso.example",
                                "title": "Chief Data Officer", "source": "manual"}))
    run(db.leads.insert_many([{"id": f"l{i}", "email": f"p{i}@lead.example", "channel": ch, "stage": st, "created_at": TODAY.isoformat()}
                              for i, (ch, st) in enumerate([("organic_search", "mql"), ("organic_search", "lead"), ("paid", "lead"), ("social", "sql")])]))
    for obj, rows in (("company", COMPANIES), ("contact", CONTACTS), ("deal", DEALS)):
        run(crm.ingest(obj, rows, source="csv", full_list=obj == "deal"))
    return client, db, contoso


def test_deals_keep_their_lead_source_apart_from_how_they_arrived(app):
    _, db, _ = app
    d = run(db.crm_deals.find_one({"name": "Northwind archive"}, {"_id": 0}))
    assert d["lead_source"] == "Partner" and d["source"] == "csv"
    m = run(db.crm_deals.find_one({"name": "Northwind retire"}, {"_id": 0}))
    assert m["lead_source"] == "Marketing" and crm.deal_lead_label(m) == "Web form fill"


def test_stored_deals_without_a_lead_source_get_one_at_startup(app):
    _, db, _ = app
    run(db.crm_deals.update_one({"name": "Contoso pilot"}, {"$unset": {"lead_source": ""}}))
    import crm_deals
    assert run(crm_deals._backfill_lead_source()) == 1
    assert run(db.crm_deals.find_one({"name": "Contoso pilot"}))["lead_source"] == "Sales"
    assert run(crm_deals._backfill_lead_source()) == 0


def test_crm_accounts_with_deals_join_radar_without_doubles(app):
    _, db, contoso = app
    run(crm.relink())
    nw = run(db.companies.find_one({"domains": "northwind.example"}, {"_id": 0}))
    assert nw and nw["source"] == "digiprise" and nw["hq"]["country"] == "Germany" and nw["industry"] == "Retail"
    assert nw["size_candidates"][0]["value"] == 4200 and nw["size_candidates"][0]["via"] == "digiprise"
    assert nw["crm"]["customer"] and nw["crm"]["open_deal_count"] == 1 and nw["crm"]["lead_sources"] == {"Partner": 1, "Marketing": 1}
    assert run(db.companies.count_documents({"domains": "contoso.example"})) == 1  # Radar's own account, linked
    c = run(db.companies.find_one({"id": contoso["id"]}, {"_id": 0}))
    assert c["crm"]["last_closed_group"] == "lost" and not c["crm"]["customer"]
    assert not run(db.companies.find_one({"domains": "fabrikam.example"}))  # no deals, not a customer
    crm_nw = run(db.crm_companies.find_one({"domain": "northwind.example"}, {"_id": 0}))
    assert crm_nw["radar_company_id"] == nw["id"]


def test_crm_contacts_become_radar_contacts(app):
    _, db, contoso = app
    nw = run(db.companies.find_one({"domains": "northwind.example"}, {"_id": 0}))
    people = run(db.contacts.find({"company_id": nw["id"]}, {"_id": 0}).to_list(10))
    assert {p["email"] for p in people} == {"ada@northwind.example", "ben@northwind.example"}
    ada = next(p for p in people if p["email"].startswith("ada"))
    assert ada["source"] == "digiprise" and ada["title"] == "CIO" and ada["crm"]["contact_id"] and ada["crm"]["lead_source"] == "Marketing - website form"
    import compliance
    assert compliance.source_label(ada) == "our customer records"
    cy = run(db.contacts.find({"email": "cy@contoso.example"}, {"_id": 0}).to_list(5))
    assert len(cy) == 1 and cy[0]["id"] == "radar-cy" and cy[0]["title"] == "Chief Data Officer" and cy[0]["crm"]["contact_id"]
    assert not run(db.contacts.find_one({"email": "fay@fabrikam.example"}))


def test_sync_runs_again_without_changes(app):
    _, db, _ = app
    accounts, people = run(db.companies.count_documents({})), run(db.contacts.count_documents({}))
    out = run(crm.relink())
    assert out["radar_accounts_created"] == 0 and out["radar_contacts_synced"] == 0
    assert run(db.companies.count_documents({})) == accounts and run(db.contacts.count_documents({})) == people


def test_radar_filters_by_crm_status(app):
    client, db, contoso = app
    nw = run(db.companies.find_one({"domains": "northwind.example"}, {"_id": 0}))
    assert radar.crm_match(nw, "customer") and radar.crm_match(nw, "open") and not radar.crm_match(nw, "winback")
    c = run(db.companies.find_one({"id": contoso["id"]}, {"_id": 0}))
    assert radar.crm_match(c, "winback") and not radar.crm_match(c, "none")
    r = client.get("/api/admin/radar/accounts", params={"crm": "customer"})
    assert r.status_code == 200 and [a["id"] for a in r.json()["items"]] == [nw["id"]]
    s = client.get("/api/admin/radar/summary").json()
    assert s["crm"]["customer"] == 1 and s["crm"]["winback"] == 1
    assert any(f["key"] == "winback" for f in client.get("/api/admin/radar/meta").json()["crm_filters"])


def test_lead_family_groups_both_sides_of_the_funnel():
    assert crm.lead_family("Web form fill") == "Website & inbound"
    assert crm.lead_family("Marketing - website form") == "Website & inbound"
    assert crm.lead_family("Event - trade show list") == "Events"
    assert crm.lead_family("Partner") == "Partners" and crm.lead_family("Sales") == "Sales & outbound"
    assert crm.lead_family("Marketing") == "Marketing" and crm.lead_family(None) == "Not recorded" and crm.lead_family("Zebra") == "Other"


def test_lead_flow_on_the_dashboard(app):
    client, _, _ = app
    r = client.get("/api/admin/crm/lead-flow", params={"days": 365})
    assert r.status_code == 200, r.text
    flow = r.json()
    by = {s["family"]: s for s in flow["sources"]}
    web = by["Website & inbound"]
    assert web["leads"] == 2 and web["mqls"] == 1 and web["contacts"] == 1 and web["deals"] == 1 and web["open_amount"] == 90000
    assert by["Partners"]["won_count"] == 1 and by["Partners"]["won_amount"] == 200000 and by["Partners"]["win_rate"] == 100.0
    assert by["Events"]["contacts"] == 1 and by["Paid"]["leads"] == 1
    assert flow["totals"]["leads"] == 4 and flow["funnel"][0]["label"] == "Inbound leads"
    home = client.get("/api/admin/home", params={"view": "executive"}).json()
    assert home["data"]["crm"]["open_count"] == 1 and home["data"]["lead_flow"]["totals"]["deals"] >= 1
    assert "lead_flow" in client.get("/api/admin/home", params={"view": "marketing"}).json()["data"]


def test_radar_accounts_off_only_links(app):
    _, db, _ = app
    run(crm.save_settings({"radar_accounts": "off"}))
    try:
        run(crm.ingest("company", [{"Company name": "Tailspin Toys", "Company domain name": "tailspin.example"}], source="csv"))
        run(crm.ingest("deal", DEALS + [deal("Tailspin deal", "Tailspin Toys", "Qualified", "$5,000", D(5), D(-5))], source="csv", full_list=True))
        run(crm.relink())
        assert not run(db.companies.find_one({"domains": "tailspin.example"}))
    finally:
        run(crm.save_settings({"radar_accounts": "deals"}))
    assert run(crm.promote_to_radar()) == 1


def test_first_start_queues_the_radar_sync_once(app):
    _, db, _ = app
    run(db.settings.delete_many({"key": "crm_migrations"}))
    run(db.crm_imports.delete_many({"object": "links"}))
    jid = run(crm.queue_radar_sync_once())
    job = run(db.crm_imports.find_one({"id": jid}, {"_id": 0}))
    assert job["status"] == "linking" and job["filename"] == "Sync CRM into Radar"
    assert run(crm.queue_radar_sync_once()) is None  # once per version
    run(crm.work())  # the import worker runs it like any rebuild
    done = run(db.crm_imports.find_one({"id": jid}, {"_id": 0}))
    assert done["status"] == "done" and "linked_radar_accounts_linked" in done["counts"]
