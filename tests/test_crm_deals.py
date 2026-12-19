"""CRM deals with product lines, the catalogue, pipelines, weighted value, quotas and approvals (build spec §3, §4, §7):
the worked example, backward / skipped / won / lost moves, currency, the line mandate, product inference, the product
repair job (dry run, apply, undo), the Needs product lines queue, the weighted waterfall and approvals. All data is
invented."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import cache
import crm
import crm_deals
import crm_lines as cl
import crm_links
import crm_model as cm

_loop = asyncio.new_event_loop()
TODAY = date.today()


def run(coro):
    return _loop.run_until_complete(coro)


def D(days):
    return (TODAY - timedelta(days=days)).strftime("%b %d, %Y")


def deal(name, company, stage="Qualified", amount="$100,000", product="Solix Enterprise Archiving", owner="Pat Rep", **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": D(30), "Close Date": D(-60),
            "Deal Owner": owner, "Product(s)": product, "Pipeline": "S", "Deal Region": "North America", "DealType": "New Business", **kw}


COMPANIES = [
    {"Company name": "Fabrikam Inc", "Company domain name": "fabrikam.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
    {"Company name": "Tailspin Ltd", "Company domain name": "tailspin.example", "Country/Region": "United Kingdom", "Company owner": "Pat Rep"},
]
CONTACTS = [
    {"Contact ID": "p1", "Name": "Dana Doe", "Email": "dana@fabrikam.example", "Contact owner": "Pat Rep"},
    {"Contact ID": "p2", "Name": "Eli Roe", "Email": "eli@tailspin.example", "Contact owner": "Pat Rep"},
]
DEALS = [
    deal("Single archive", "Fabrikam Inc"),
    deal("Multi product", "Fabrikam Inc", amount="$90,000", product="Solix Masking; Test Data Management / Solix Data Lake"),
    deal("Split by type", "Tailspin Ltd", amount="$100,000", product="Solix Active Archiving", LicenseAmount="$70,000", ServiceAmount="$20,000",
         SupportAmount="$10,000"),
    deal("Unknown token", "Tailspin Ltd", amount="$40,000", product="Quantum Widget Suite"),
    deal("No product at pricing", "Tailspin Ltd", stage="Pricing Negotiation", amount="$80,000", product=""),
    deal("VVP deal", "Fabrikam Inc", Pipeline="VVP"),
    deal("Odd pipeline", "Fabrikam Inc", Pipeline="Moonshot Ventures"),
    deal("Won archive", "Fabrikam Inc", stage="Closed Won", product="Solix Application Retirement", **{"Close Date": D(5)}),
]


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    run(db.settings.update_one({"key": "team"}, {"$set": {"members": [
        {"name": "Pat Rep", "email": "pat.rep@example.com", "reports_to": "Mia Boss"}, {"name": "Mia Boss", "email": "mia.boss@example.com"}]}},
        upsert=True))
    cache.bump("crm")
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


def one(db, name):
    return run(db.crm_deals.find_one({"name": name}, {"_id": 0}))


def ids(db, name):
    return run(db.crm_companies.find_one({"name": name}, {"_id": 0}))["id"]


def contact_id(db, email):
    return run(db.crm_contacts.find_one({"email": email}, {"_id": 0}))["id"]


def pipelines():
    return {p["key"]: {**p, "stages": cl.default_stages()} for p in cl.default_pipelines()}


def catalogue(extra=()):
    return cl.Catalogue([{**p, "id": uuid.uuid4().hex} for p in cl.default_catalogue()] + list(extra))


# --- the weighting rule (spec §4) -----------------------------------------------------------------------------------------

WORKED = {"family_overrides": {"commercial": {"Services": {"presentation": 0.4, "pricing": 0.8}}}}
LINES = [{"id": "a", "product": "Enterprise Archiving", "family": "Archiving", "value_usd": 100000},
         {"id": "b", "product": "Services", "family": "Services", "value_usd": 50000}]


@pytest.mark.parametrize("stage,group,arch,svc,total", [
    ("qualified", "open", 20000, 10000, 30000), ("presentation", "open", 30000, 20000, 50000), ("pricing", "open", 75000, 40000, 115000),
    ("contract", "open", 90000, 45000, 135000), ("won", "won", 100000, 50000, 150000), ("lost", "lost", 0, 0, 0), ("no_opp", "no_opp", 0, 0, 0)])
def test_worked_example(stage, group, arch, svc, total):
    d = cl.weigh({"stage": stage, "stage_group": group, "lines": LINES, "amount": 150000, "owner": "Pat Rep"}, pipelines()["commercial"], WORKED)
    assert [x["weighted"] for x in d["weighting"]["lines"]] == [arch, svc] and d["weighted_amount"] == total
    assert d["probability"] == round(total / 150000, 4)
    if stage == "presentation":
        assert d["weighting"]["lines"][1] == {"line_id": "b", "family": "Services", "pct": 0.4, "rep_factor": 1.0, "weighted": 20000, "override": True}


def test_backward_and_skipped_moves_and_the_open_cap():
    pl = pipelines()["commercial"]
    w = lambda st: cl.weigh({"stage": st, "stage_group": "open", "lines": LINES, "amount": 150000}, pl, WORKED)["weighted_amount"]
    assert w("qualified") < w("pricing") and w("contract") > w("pricing") > w("presentation")  # skip jumps, back lowers
    hot = {"rep_factors": {"Pat Rep": {"*": 1.5}}}
    d = cl.weigh({"stage": "contract", "stage_group": "open", "lines": LINES, "amount": 150000, "owner": "Pat Rep"}, pl, hot)
    assert d["weighted_amount"] == round(150000 * 0.95, 2) and all(x.get("capped") for x in d["weighting"]["lines"])  # 0.9 x 1.5 capped at 0.95
    off = {**pl, "rep_factor_mode": "off"}
    assert cl.weigh({"stage": "qualified", "stage_group": "open", "lines": LINES, "amount": 150000, "owner": "Pat Rep"}, off, hot)["weighted_amount"] == 30000
    per_line = {"rep_factors": {"pat rep": {"Services": 0.5}}}
    d = cl.weigh({"stage": "qualified", "stage_group": "open", "lines": LINES, "amount": 150000, "owner": "Pat Rep"}, pl, per_line)
    assert [x["weighted"] for x in d["weighting"]["lines"]] == [20000, 5000]


def test_a_deal_without_lines_is_weighed_as_one_line():
    d = cl.weigh({"stage": "pricing", "stage_group": "open", "amount": 1000, "product_families": ["Services"]}, pipelines()["commercial"], WORKED)
    assert d["weighted_amount"] == 800 and d["weighting"]["lines"][0]["family"] == "Services"
    d = cl.weigh({"stage": "pricing", "stage_group": "open", "amount": None}, pipelines()["commercial"], {})
    assert d["weighted_amount"] is None and d["probability"] == 0.75


def test_learned_rep_factor_shrinks_towards_one_and_is_clamped():
    today = TODAY.isoformat()
    closed = lambda owner, g, n: [{"owner": owner, "stage_group": g, "closed_on": (TODAY - timedelta(days=10)).isoformat()} for _ in range(n)]
    deals = closed("Ace", "won", 20) + closed("Ace", "lost", 0) + closed("Bea", "won", 5) + closed("Bea", "lost", 15) + closed("Cy", "won", 1)
    deals += [{"owner": "Old", "stage_group": "won", "closed_on": "2015-01-01"}]
    out = cl.learned_factors(deals, today)
    team = 26 / 41
    assert out["team_win_rate"] == round(team, 4)
    ace = 1 + (1 / team - 1) * 20 / 40
    assert out["factors"]["ace"] == round(min(1.25, ace), 4)
    bea = 1 + (0.25 / team - 1) * 20 / 40
    assert out["factors"]["bea"] == round(max(0.75, bea), 4) == 0.75  # clamped
    assert out["factors"]["cy"] == round(1 + (1 / team - 1) * 1 / 21, 4)  # one deal barely moves it
    assert "old" not in out["factors"]  # older than 24 months
    pl = {**pipelines()["commercial"], "rep_factor_mode": "learned"}
    assert cl.rep_factor(pl, "Bea", "Archiving", {"learned": out}) == 0.75


def test_currency_conversion_on_a_line():
    fx = {"USD": 1.0, "EUR": 1.1}
    line = cl.build_line({"qty": 2, "unit_price": 1000, "discount_pct": 10, "currency": "eur"}, {"id": "p", "name": "Masking", "family": "Data management"},
                         fx, "2026-12-18T00:00:00")
    assert line["value"] == 1800 and line["value_usd"] == 1980 and line["fx_rate"] == 1.1 and line["fx_at"] == "2026-12-18T00:00:00"
    flat = cl.build_line({"value": 500}, {"id": "p", "name": "Masking", "family": "Data management"}, fx, "t")
    assert flat["value_usd"] == 500 and flat["currency"] == "USD"
    with pytest.raises(ValueError):
        cl.build_line({"value": 5, "currency": "XYZ"}, {"id": "p", "name": "Masking"}, fx, "t")


# --- product inference (spec §3) ------------------------------------------------------------------------------------------

def test_inference_single_product_is_applied():
    r = cl.infer({"products": ["Solix Enterprise Archiving"], "amount": 100000}, catalogue())
    assert r["auto"] and [(x["product"], x["family"], x["value_usd"], x["confidence"]) for x in r["lines"]] == [
        ("Enterprise Archiving", "Archiving", 100000, 0.95)]
    assert not r["lines"][0]["confirmed"] and r["lines"][0]["source"] == "inferred" and "Products field" in r["lines"][0]["evidence"][0]


def test_inference_multi_with_every_separator_splits_evenly_and_needs_review():
    raw = "Masking, Test Data Management / Data Lake | Connectors + Enterprise AI & DataAsk and Training"
    r = cl.infer({"products_raw": raw, "amount": 70000}, catalogue())
    assert [x["product"] for x in r["lines"]] == ["Connectors", "Data Lake", "DataAsk", "Enterprise AI", "Masking", "Test Data Management", "Training"]
    assert sum(x["value_usd"] for x in r["lines"]) == 70000 and {x["value_usd"] for x in r["lines"]} == {10000}
    assert r["multi"] and r["split_guessed"] and not r["auto"]


def test_inference_by_list_price_ratio():
    cat = cl.Catalogue([{"id": "a", "name": "Alpha Archive", "family": "Archiving", "kind": "license", "list_price": 300},
                        {"id": "b", "name": "Beta Mask", "family": "Data management", "kind": "license", "list_price": 100}])
    r = cl.infer({"products": ["Alpha Archive; Beta Mask"], "amount": 1000}, cat)
    assert [x["value_usd"] for x in r["lines"]] == [750, 250]


def test_inference_aliases_fuzzy_and_name_only():
    cat = catalogue()
    r = cl.infer({"products": ["TDM"], "amount": 10}, cat)
    assert r["lines"][0]["product"] == "Test Data Management" and r["lines"][0]["confidence"] == 0.9 and r["auto"]
    r = cl.infer({"products": ["Aplication Retirment"], "amount": 10}, cat)
    assert r["lines"][0]["product"] == "Application Retirement" and r["lines"][0]["confidence"] == 0.75 and not r["auto"]
    r = cl.infer({"products": [], "name": "Northwind - test data management rollout", "amount": 10}, cat)
    assert r["lines"][0]["product"] == "Test Data Management" and r["lines"][0]["confidence"] == 0.6 and not r["auto"]
    assert "Deal name mentions" in r["lines"][0]["evidence"][0]
    r = cl.infer({"products": ["Enterprise Archiving"], "name": "Masking add-on", "amount": 10}, cat)
    assert [x["product"] for x in r["lines"]] == ["Enterprise Archiving"] and r["hints"][0]["product"] == "Masking"  # a hint, not a line
    r = cl.infer({"products": [], "notes": "Asked about application retirement for their old ERP", "amount": 10}, cat)
    assert r["lines"][0]["product"] == "Application Retirement"
    r = cl.infer({"products": ["Archiving"], "amount": 10}, cl.Catalogue([{"id": "x", "name": "Email Archiving", "family": "Archiving"},
                                                                         {"id": "y", "name": "File Archiving", "family": "Archiving"}]))
    assert not r["lines"] and r["unknown"] == ["Archiving"]  # fits two products equally: not guessed


def test_inference_uses_the_licence_services_support_split():
    r = cl.infer({"products": ["Active Archiving"], "amount": 100000, "license_amount": 70000, "service_amount": 20000, "support_amount": 10000}, catalogue())
    assert [(x["product"], x["family"], x["value_usd"]) for x in r["lines"]] == [("Active Archiving", "Archiving", 70000), ("Services", "Services", 20000),
                                                                                 ("Support", "Archiving", 10000)]
    assert r["auto"]
    r = cl.infer({"products": ["Active Archiving; Masking; Training"], "amount": 100, "license_amount": 60, "service_amount": 40}, catalogue())
    assert [(x["product"], x["value_usd"]) for x in r["lines"]] == [("Active Archiving", 30), ("Masking", 30), ("Training", 40)]
    r = cl.infer({"products": ["Active Archiving"], "amount": 100, "license_amount": 50, "service_amount": 20}, catalogue())
    assert not r["auto"] and any(f.startswith("Lines add up") for f in r["flags"])  # flagged, never applied


def test_product_family_and_region_fixes():
    assert cm.product_family("Solix Academy") == "Services" and cm.product_family("AI Agent Studio") == "Enterprise AI"
    assert cm.product_family("Lakehouse") == "Data management" and cm.product_family("SAP Data Access Pack") == "Archiving"
    assert cm.region(None, "Germany") == "Europe" and cm.region(None, "Atlantis") == "Not recorded"  # no longer "Europe"
    assert cm.forecast_category("Committed") == "commit" and cm.forecast_category("Upside") == "best_case"
    assert cm.forecast_category("Not forecasted") == "omitted" and cm.forecast_category("") is None


def test_legacy_cut_off_and_stalled_days_come_from_settings():
    d = cm.normalise_deal({"name": "x", "stage_raw": "Qualified", "created_date": "2021-05-01", "entered_stage_date": "2026-01-01"},
                          today="2026-12-18", legacy_before="2022-01-01", stalled_days=400)
    assert d["legacy"] and not d["stalled"]
    d = cm.normalise_deal({"name": "x", "stage_raw": "Qualified", "created_date": "2021-05-01", "entered_stage_date": "2026-01-01"},
                          today="2026-12-18", stalled_days=60)
    assert not d["legacy"] and d["stalled"]


# --- imports: pipelines and lines ------------------------------------------------------------------------------------------

def test_import_tags_products_and_maps_pipelines(app):
    client, db = app
    single = one(db, "Single archive")
    assert single["product_review"] == "auto" and single["amount_source"] == "lines" and single["amount"] == 100000
    assert single["lines"][0]["family"] == "Archiving" and single["weighted_amount"] == 20000 and single["source_amount"] == 100000
    multi = one(db, "Multi product")
    assert multi["product_review"] == "pending" and len(multi["lines"]) == 3 and multi["amount"] == 90000
    split = one(db, "Split by type")
    assert [x["value_usd"] for x in split["lines"]] == [70000, 20000, 10000] and split["product_review"] == "auto"
    unknown = one(db, "Unknown token")
    assert not unknown.get("lines") and unknown["product_review"] == "pending" and unknown["amount"] == 40000
    assert one(db, "VVP deal")["pipeline_key"] == "vvp" and single["pipeline_key"] == "commercial"
    odd = one(db, "Odd pipeline")
    p = run(db.crm_pipelines.find_one({"key": odd["pipeline_key"]}, {"_id": 0}))
    assert p["active"] is False and p["unmapped"] and p["name"] == "Moonshot Ventures"
    again = run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert again["unchanged"] == len(DEALS)  # inferred lines are stable from one import to the next


def test_analytics_by_product_line_uses_line_values(app):
    client, db = app
    r = client.get("/api/admin/crm/analytics", params={"group": "family", "preset": "all", "stage_group": "open"}).json()
    rows = {x["label"]: x for x in r["rows"]}
    assert rows["Archiving"]["open_amount"] == 100000 + 70000 + 10000 + 100000 + 100000  # single, split licence + support, VVP, odd pipeline
    assert rows["Services"]["open_amount"] == 20000 and rows["Data management"]["open_amount"] == 90000
    assert rows["Unassigned"]["open_amount"] == 40000 + 80000 and rows["Unassigned"]["open_count"] == 2
    assert "Unassigned" in r["notes"][0]


# --- creating and editing deals (spec §7) ---------------------------------------------------------------------------------

def _product(client, name):
    return next(p for p in client.get("/api/admin/crm/products").json()["products"] if p["name"] == name)


def test_create_deal_needs_account_contact_and_lines(app):
    client, db = app
    acct, dana = ids(db, "Fabrikam Inc"), contact_id(db, "dana@fabrikam.example")
    base = {"name": "New archive", "company_id": acct, "primary_contact_id": dana, "pipeline": "commercial", "stage": "qualified"}
    r = client.post("/api/admin/crm/deals", json=base)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "lines_required"
    early = client.post("/api/admin/crm/deals", json={**base, "name": "Early idea", "stage": "appointment"})
    assert early.status_code == 201, early.text  # before require_lines_from, no lines needed
    arch, svc = _product(client, "Enterprise Archiving"), _product(client, "Services")
    lines = [{"product_id": arch["id"], "qty": 2, "unit_price": 40000}, {"product_id": svc["id"], "value": 10000, "currency": "EUR"}]
    r = client.post("/api/admin/crm/deals", json={**base, "lines": lines, "close_date": (TODAY + timedelta(days=40)).isoformat()})
    assert r.status_code == 201, r.text
    out = r.json()
    d = out["deal"]
    eur = crm_deals.cl.DEFAULT_FX["EUR"]
    assert d["amount"] == round(80000 + 10000 * eur, 2) and d["amount_source"] == "lines" and d["origin"] == "markhub" and d["version"] == 1
    assert d["weighted_amount"] == round(d["amount"] * 0.2, 2) and d["forecast_category"] == "pipeline" and d["mandate"]
    assert d["company_id"] == acct and d["primary_contact_id"] == dana and out["contacts"][0]["primary"]
    assert {l["kind"] for l in out["links"]} == {"deal_account", "deal_contact"} and all(l["linked_by"] == "you" for l in out["links"])
    assert out["pipeline"]["key"] == "commercial" and next(s for s in out["stages"] if s["key"] == "pricing")["pct"] == 0.75
    created = next(e for e in out["events"] if e["kind"] == "created")
    assert created["amount_after"] == d["amount"] and created["weighted_after"] == d["weighted_amount"]
    assert client.post("/api/admin/crm/deals", json={**base, "company_id": "nope", "lines": lines}).status_code == 404


def test_amount_is_the_sum_of_lines_and_line_endpoints(app):
    client, db = app
    d = one(db, "New archive")
    r = client.patch(f"/api/admin/crm/deals/{d['id']}", json={"amount": 5})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "amount_from_lines"
    mask = _product(client, "Masking")
    r = client.post(f"/api/admin/crm/deals/{d['id']}/lines", json={"product_id": mask["id"], "value": 20000})
    assert r.status_code == 201, r.text
    after = r.json()["deal"]
    assert after["amount"] == round(d["amount"] + 20000, 2) and after["version"] == d["version"] + 1
    ev = next(e for e in r.json()["events"] if e["kind"] == "lines_changed")
    assert ev["amount_before"] == d["amount"] and ev["amount_after"] == after["amount"] and ev["weighted_after"] == after["weighted_amount"]
    line = next(x for x in after["lines"] if x["product"] == "Masking")
    r = client.patch(f"/api/admin/crm/deals/{d['id']}/lines/{line['id']}", json={"value": 30000})
    assert r.status_code == 200 and r.json()["deal"]["amount"] == round(d["amount"] + 30000, 2)
    r = client.delete(f"/api/admin/crm/deals/{d['id']}/lines/{line['id']}")
    assert r.status_code == 200 and r.json()["deal"]["amount"] == d["amount"]
    for x in one(db, "New archive")["lines"][1:]:
        assert client.delete(f"/api/admin/crm/deals/{d['id']}/lines/{x['id']}").status_code == 200
    last = one(db, "New archive")["lines"][0]
    r = client.delete(f"/api/admin/crm/deals/{d['id']}/lines/{last['id']}")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "lines_required"  # a qualified deal keeps at least one line


def test_move_returns_the_weighted_delta_and_records_it(app):
    client, db = app
    d = one(db, "New archive")
    r = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "pricing"})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["weighted_before"] == d["weighted_amount"] and m["weighted_after"] == round(d["amount"] * 0.75, 2)
    assert m["weighted_delta"] == round(m["weighted_after"] - m["weighted_before"], 2) and m["deal"]["forecast_category"] == "best_case"
    back = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "presentation"}).json()
    assert back["weighted_delta"] < 0
    won = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "won"}).json()
    assert won["weighted_after"] == d["amount"] and won["deal"]["closed_on"] == TODAY.isoformat()
    lost = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "lost", "reason": "Budget"}).json()
    assert lost["weighted_after"] == 0 and one(db, "New archive")["loss_reason"] == "Budget"
    evs = run(db.crm_deal_events.find({"deal_id": d["id"], "field": "stage"}, {"_id": 0}).to_list(20))
    assert [e["kind"] for e in sorted(evs, key=lambda e: e["detected_at"])][-4:] == ["advanced", "moved_back", "won", "lost"]
    assert all("weighted_before" in e and "amount_after" in e for e in evs)
    assert client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "stalled"}).status_code == 422  # a flag, not a stage


def test_legacy_deals_are_exempt_until_edited(app):
    client, db = app
    d = one(db, "No product at pricing")
    assert d["stage"] == "pricing" and not d.get("lines") and not d.get("mandate")
    r = client.patch(f"/api/admin/crm/deals/{d['id']}", json={"next_step": "Call the CFO", "note": "Spoke to procurement"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["needs_lines"] and out["deal"]["mandate"]  # now the rule applies: "Add product values"
    assert next(e for e in out["events"] if e["kind"] == "note")["text"] == "Spoke to procurement"  # the note text is kept
    r = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "contract"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "lines_required"
    arch = _product(client, "Enterprise Archiving")
    assert client.post(f"/api/admin/crm/deals/{d['id']}/lines", json={"product_id": arch["id"], "value": 80000}).status_code == 201
    r = client.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "contract"})
    assert r.status_code == 200 and r.json()["weighted_after"] == 72000
    assert not one(db, "No product at pricing").get("needs_lines")


def test_patch_owner_recomputes_owner_active_and_forecast_category(app):
    client, db = app
    d = one(db, "VVP deal")
    run(db.settings.update_one({"key": "team"}, {"$push": {"former": {"name": "Gone Rep", "email": "gone@example.com"}}}))
    cache.bump("crm")
    r = client.patch(f"/api/admin/crm/deals/{d['id']}", json={"owner": "Gone Rep", "forecast_category": "commit"})
    assert r.status_code == 200
    nd = one(db, "VVP deal")
    assert nd["owner"] == "Gone Rep" and nd["owner_active"] is False and nd["forecast_category"] == "commit"
    assert nd["local_edits"]["forecast_category"]["value"] == "commit"
    r = client.patch(f"/api/admin/crm/deals/{d['id']}", json={"owner": "Pat Rep"})
    assert one(db, "VVP deal")["owner_active"] is True


# --- the Needs product lines queue ------------------------------------------------------------------------------------------

def test_review_queue_accept_with_values_and_reject(app):
    client, db = app
    q = client.get("/api/admin/crm/review/products").json()
    names = {i["deal"]["name"] for i in q["items"]}
    assert {"Multi product", "Unknown token"} <= names
    item = next(i for i in q["items"] if i["deal"]["name"] == "Multi product")
    assert len(item["lines"]) == 3 and item["flags"]
    edited = [{"id": x["id"], "value": v} for x, v in zip(item["lines"], (50000, 30000, 10000))]
    r = client.post(f"/api/admin/crm/review/products/{item['deal']['id']}", json={"action": "accept", "lines": edited})
    assert r.status_code == 200, r.text
    d = r.json()["deal"]
    assert d["amount"] == 90000 and all(x["confirmed"] for x in d["lines"]) and d["product_review"] == "done"
    assert [x["value_usd"] for x in d["lines"]] == [50000, 30000, 10000] and all(x["source"] == "inferred" for x in d["lines"])
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert [x["value_usd"] for x in one(db, "Multi product")["lines"]] == [50000, 30000, 10000]  # an import keeps accepted lines
    split = one(db, "Split by type")
    r = client.post(f"/api/admin/crm/review/products/{split['id']}", json={"action": "reject"})
    assert r.status_code == 200
    rej = one(db, "Split by type")
    assert not rej.get("lines") and rej["amount"] == 100000 and rej["product_review"] == "rejected"  # back to the imported amount
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert not one(db, "Split by type").get("lines")  # never proposed again by an import
    assert client.post(f"/api/admin/crm/review/products/{one(db, 'Unknown token')['id']}", json={"action": "accept"}).status_code == 422


def test_suggest_products_for_a_new_deal(app):
    client, _ = app
    r = client.post("/api/admin/crm/products/suggest", json={"name": "Retire the old ERP", "text": "They also want test data management",
                                                             "products": "Application Retirement; TDM", "amount": 60000}).json()
    assert [(x["product"], x["value_usd"]) for x in r["lines"]] == [("Application Retirement", 30000), ("Test Data Management", 30000)]
    r = client.post("/api/admin/crm/products/suggest", json={"name": "Application retirement of the old ERP, then test data management"}).json()
    assert {x["product"] for x in r["lines"]} == {"Application Retirement", "Test Data Management"} and all("value_usd" not in x for x in r["lines"])


def test_catalogue_and_product_lines_are_editable(app):
    client, db = app
    rep = _user(client, "cat.rep@example.com", "sales")
    assert rep.post("/api/admin/crm/products", json={"name": "Widget", "family": "Archiving"}).status_code == 403
    assert client.post("/api/admin/crm/products", json={"name": "Widget", "family": "Robotics"}).status_code == 422
    r = client.put("/api/admin/crm/product-lines", json={"lines": [{"name": "Robotics"}, {"name": "Emagia", "active": False}]})
    assert {f["name"]: f["active"] for f in r.json()["lines"]}["Robotics"] is True and {f["name"]: f["active"] for f in r.json()["lines"]}["Emagia"] is False
    w = client.post("/api/admin/crm/products", json={"name": "Widget", "family": "Robotics", "aliases": ["wdg"], "list_price": 1000})
    assert w.status_code == 201 and client.post("/api/admin/crm/products", json={"name": "widget", "family": "Robotics"}).status_code == 409
    p = client.patch(f"/api/admin/crm/products/{w.json()['id']}", json={"list_price": 2000}).json()
    assert p["list_price"] == 2000
    lines = client.get("/api/admin/crm/products").json()["families"]
    assert next(f for f in lines if f["name"] == "Robotics")["products"] == 1


def test_moving_a_product_to_another_line_moves_its_deal_lines(app):
    client, db = app
    arch = _product(client, "Application Retirement")
    r = client.patch(f"/api/admin/crm/products/{arch['id']}", json={"family": "Archiving"})
    assert r.status_code == 200
    assert one(db, "Won archive")["lines"][0]["family"] == "Archiving"
    client.patch(f"/api/admin/crm/products/{arch['id']}", json={"family": "Application retirement"})
    assert one(db, "Won archive")["lines"][0]["family"] == "Application retirement"


# --- the product repair job --------------------------------------------------------------------------------------------------

def test_product_repair_dry_run_apply_and_undo(app):
    client, db = app
    target = one(db, "Unknown token")
    assert not target.get("lines")
    r = client.post("/api/admin/crm/repair/products", json={})
    assert r.status_code == 202 and r.json()["dry_run"] is True and r.json()["kind"] == "products"
    run(crm_links.work_repairs())
    dry = client.get(f"/api/admin/crm/repair/runs/{r.json()['id']}").json()
    assert dry["status"] == "done" and dry["report"]["counts"]["would_products_added"] == 1 and dry["report"]["counts"]["would_applied_auto"] >= 1
    assert not one(db, "Unknown token").get("lines") and not run(db.crm_products.find_one({"name": "Quantum Widget Suite"}))  # nothing written
    ap = client.post("/api/admin/crm/repair/products", json={"dry_run": False}).json()
    assert client.post("/api/admin/crm/repair/products", json={"dry_run": True}).status_code == 409
    run(crm_links.work_repairs())
    done = client.get(f"/api/admin/crm/repair/runs/{ap['id']}").json()
    assert done["status"] == "done", done
    fixed = one(db, "Unknown token")
    assert fixed["lines"][0]["product"] == "Quantum Widget Suite" and fixed["product_review"] == "auto" and fixed["amount"] == 40000
    assert done["report"]["after"]["with_lines"] > done["report"]["before"]["with_lines"]
    assert one(db, "Multi product")["product_review"] == "done"  # accepted lines are never touched
    runs = client.get("/api/admin/crm/repair/runs").json()["runs"]
    assert next(x for x in runs if x["id"] == ap["id"])["can_undo"]
    assert client.post(f"/api/admin/crm/repair/runs/{ap['id']}/undo").status_code == 202
    run(crm_links.work_repairs())
    assert client.get(f"/api/admin/crm/repair/runs/{ap['id']}").json()["status"] == "undone"
    back = one(db, "Unknown token")
    assert not back.get("lines") and back["amount"] == 40000 and back["product_review"] == "pending"
    assert not run(db.crm_products.find_one({"name": "Quantum Widget Suite"}))
    assert not run(db.crm_deal_events.find_one({"deal_id": target["id"], "source": "repair"}))


# --- approvals -------------------------------------------------------------------------------------------------------------

def test_discount_above_threshold_needs_the_managers_approval(app):
    client, db = app
    rep = _user(client, "pat.rep@example.com", "sales")
    acct, eli = ids(db, "Tailspin Ltd"), contact_id(db, "eli@tailspin.example")
    arch = _product(client, "Enterprise Archiving")
    r = rep.post("/api/admin/crm/deals", json={"name": "Discounted", "company_id": acct, "primary_contact_id": eli, "stage": "pricing",
                                               "lines": [{"product_id": arch["id"], "qty": 1, "unit_price": 100000, "discount_pct": 20}]})
    assert r.status_code == 201, r.text
    d = r.json()["deal"]
    assert d["amount"] == 80000 and d["approval"]["status"] == "pending" and d["approval"]["approver"] == "mia.boss@example.com"
    assert run(db.crm_inbox.find_one({"user_email": "mia.boss@example.com", "kind": "approval_requested"}))
    r = rep.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "contract"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "approval_pending"
    assert rep.post(f"/api/admin/crm/deals/{d['id']}/approval", json={"action": "approve"}).status_code == 403  # not their own
    r = client.post(f"/api/admin/crm/deals/{d['id']}/approval", json={"action": "approve", "note": "OK for Q4"})
    assert r.status_code == 200 and r.json()["approval"]["status"] == "approved"
    assert run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "approval_approved"}))
    assert rep.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "contract"}).status_code == 200
    line = one(db, "Discounted")["lines"][0]
    rep.patch(f"/api/admin/crm/deals/{d['id']}/lines/{line['id']}", json={"discount_pct": 30})  # more than was approved: asks again
    assert one(db, "Discounted")["approval"]["status"] == "pending"
    rep.patch(f"/api/admin/crm/deals/{d['id']}/lines/{line['id']}", json={"discount_pct": 10})  # under the threshold: nothing to approve
    assert not one(db, "Discounted").get("approval")
    assert rep.post(f"/api/admin/crm/deals/{d['id']}/approval", json={"action": "request"}).status_code == 422
    kinds = {e["kind"] for e in run(db.crm_deal_events.find({"deal_id": d["id"]}, {"_id": 0}).to_list(50))}
    assert {"approval_requested", "approval_approved"} <= kinds


# --- pipelines, weighting settings, quotas -------------------------------------------------------------------------------------

def test_japan_is_not_a_pipeline_of_its_own():
    import crm_lines as cl
    ps = cl.default_pipelines()
    assert "japan" not in {p["key"] for p in ps}
    for deal in ({"pipeline": "Japan"}, {"pipeline": "JP"}, {"pipeline_id": "9"}, {"pipeline_key": "japan"}):
        assert cl.pipeline_key_of(deal, ps) == "commercial", deal


def test_a_stored_japan_pipeline_is_folded_into_commercial(app):
    client, db = app
    import crm_deals
    d = one(db, "Single archive")
    run(db.crm_pipelines.insert_one({"key": "japan", "label": "Japan", "digiprise_id": "9", "stages": []}))
    run(db.crm_deals.update_one({"id": d["id"]}, {"$set": {"pipeline_key": "japan", "pipeline": "Japan"}}))
    run(crm_deals.ensure_seed())
    run(crm_deals.reweigh_all("test"))
    assert run(db.crm_pipelines.find_one({"key": "japan"})) is None
    assert one(db, "Single archive")["pipeline_key"] == "commercial"
    keys = {p["key"] for p in client.get("/api/admin/crm/pipelines").json()["pipelines"]}
    assert "japan" not in keys

def test_pipelines_are_seeded_and_editable(app):
    client, db = app
    ps = {p["key"]: p for p in client.get("/api/admin/crm/pipelines").json()["pipelines"]}
    assert {"commercial", "vvp", "partner_pursuits"} <= set(ps) and "japan" not in ps and ps["commercial"]["digiprise_id"] == "7"
    assert "stalled" not in {s["key"] for s in ps["commercial"]["stages"]} and ps["commercial"]["require_lines_from"] == "qualified"
    d = one(db, "Single archive")
    r = client.put("/api/admin/crm/pipelines", json={"pipelines": [{"key": "commercial", "stages": [{"key": "qualified", "pct": 0.25}]}]})
    assert r.status_code == 200, r.text
    nd = one(db, "Single archive")
    assert nd["weighted_amount"] == 25000
    ev = run(db.crm_deal_events.find_one({"deal_id": d["id"], "kind": "reweighted"}, {"_id": 0}))
    assert ev["weighted_before"] == 20000 and ev["weighted_after"] == 25000
    assert client.put("/api/admin/crm/pipelines", json={"pipelines": [{"key": "commercial", "stages": [{"key": "won", "pct": 0.5}]}]}).status_code == 422
    client.put("/api/admin/crm/pipelines", json={"pipelines": [{"key": "commercial", "stages": [{"key": "qualified", "pct": 0.2}]}]})
    odd = one(db, "Odd pipeline")
    r = client.put("/api/admin/crm/pipelines", json={"pipelines": [{"key": "vvp", "aliases": ["vvp", "moonshot ventures"]}]})
    assert r.status_code == 200 and one(db, "Odd pipeline")["pipeline_key"] == "vvp" != odd["pipeline_key"]


def test_weighting_settings_overrides_and_rep_factors(app):
    client, db = app
    assert client.put("/api/admin/crm/weighting", json={"family_overrides": {"commercial": {"Archiving": {"won": 0.5}}}}).status_code == 422
    r = client.put("/api/admin/crm/weighting", json={"family_overrides": {"commercial": {"Archiving": {"qualified": 0.3}}},
                                                       "rep_factors": {"Pat Rep": {"*": 1.1}}})
    assert r.status_code == 200, r.text
    assert r.json()["family_overrides"]["commercial"]["Archiving"]["qualified"] == 0.3
    d = one(db, "Single archive")
    assert d["weighted_amount"] == round(100000 * 0.3 * 1.1, 2) and d["weighting"]["lines"][0]["rep_factor"] == 1.1
    r = client.put("/api/admin/crm/weighting", json={"rep_factor_mode": "off"})
    assert set(r.json()["rep_factor_mode"].values()) == {"off"} and one(db, "Single archive")["weighted_amount"] == 30000
    client.put("/api/admin/crm/weighting", json={"family_overrides": {}, "rep_factors": {}, "rep_factor_mode": "manual"})
    assert one(db, "Single archive")["weighted_amount"] == 20000


def test_quotas(app):
    client, _ = app
    rep = _user(client, "quota.rep@example.com", "sales")
    assert rep.put("/api/admin/crm/quotas", json={"quotas": []}).status_code == 403
    r = client.put("/api/admin/crm/quotas", json={"quotas": [{"owner_email": "Pat.Rep@example.com", "period": "2026-Q4", "amount_usd": 500000},
                                                            {"owner_email": "mia.boss@example.com", "period": "2026-Q4", "amount_usd": 300000},
                                                            {"owner_email": "pat.rep@example.com", "period": "2026-Q4", "amount_usd": 100000,
                                                             "family": "Archiving"}]})
    assert r.status_code == 200, r.text
    assert r.json()["team"] == [{"period": "2026-Q4", "amount_usd": 800000}]
    assert client.put("/api/admin/crm/quotas", json={"quotas": [{"owner_email": "a@b.c", "period": "Q4", "amount_usd": 1}]}).status_code == 422
    client.put("/api/admin/crm/quotas", json={"quotas": [{"owner_email": "mia.boss@example.com", "period": "2026-Q4", "amount_usd": 0}]})
    assert client.get("/api/admin/crm/quotas", params={"period": "2026-Q4"}).json()["team"][0]["amount_usd"] == 500000


# --- the weighted waterfall ----------------------------------------------------------------------------------------------------

def test_weighted_waterfall_reconciles_exactly(app):
    client, db = app
    start = (TODAY - timedelta(days=10)).isoformat()
    m = client.get("/api/admin/crm/movement", params={"preset": "custom", "start": start, "end": (TODAY + timedelta(days=120)).isoformat()}).json()
    w = m["weighted_waterfall"]
    steps = {s["key"]: s["amount"] for s in w["steps"]}
    assert w["reconciles"]
    assert round(steps["start"] + sum(steps[k] for k in ("new", "advanced", "value_up", "value_down", "slipped", "won", "lost")), 2) == steps["end"]
    end = (TODAY + timedelta(days=120)).isoformat()
    deals = client.get("/api/admin/crm/deals", params={"per_page": 500}).json()["deals"]
    now = round(sum(d["weighted_amount"] or 0 for d in deals if d["stage_group"] == "open" and d.get("close_date") and d["close_date"] <= end), 2)
    assert steps["end"] == now  # the end is today's weighted pipeline due by then
    assert steps["new"] > 0 and steps["won"] < 0


def test_waterfall_steps_from_events():
    s, e = "2026-11-01", "2026-11-30"
    deals = [
        {"id": "a", "stage_group": "open", "weighted_amount": 75, "close_date": "2026-11-20", "amount": 100},     # advanced 20 -> 75
        {"id": "b", "stage_group": "won", "weighted_amount": 100, "close_date": "2026-11-10", "amount": 100},      # won from 90
        {"id": "c", "stage_group": "open", "weighted_amount": 30, "close_date": "2027-02-01", "amount": 100},      # slipped out
        {"id": "n", "stage_group": "open", "weighted_amount": 20, "close_date": "2026-11-25", "amount": 100},      # new in the period
        {"id": "v", "stage_group": "open", "weighted_amount": 40, "close_date": "2026-11-25", "amount": 200},      # value up 20 -> 40
        {"id": "l", "stage_group": "lost", "weighted_amount": 0, "close_date": "2026-11-25", "amount": 100},       # lost from 30
        {"id": "z", "stage_group": "open", "weighted_amount": 50, "close_date": "2026-11-25", "amount": 100},      # no change
    ]
    ev = lambda did, at, kind, field=None, frm=None, to=None, wb=None, wa=None: {"deal_id": did, "at": at, "detected_at": at + "T00", "kind": kind,
                                                                                  "field": field, "from": frm, "to": to, "weighted_before": wb, "weighted_after": wa}
    events = [ev("a", "2026-11-05", "advanced", "stage", "qualified", "pricing", 20, 75), ev("b", "2026-11-10", "won", "stage", "contract", "won", 90, 100),
              ev("c", "2026-11-12", "pushed_out", "close_date", "2026-11-28", "2027-02-01", 30, 30),
              {"deal_id": "n", "at": "2026-11-03", "detected_at": "x", "kind": "created", "weighted_after": 20},
              ev("v", "2026-11-15", "lines_changed", "lines", 1, 2, 20, 40), ev("l", "2026-11-16", "lost", "stage", "presentation", "lost", 30, 0),
              ev("a", "2026-12-05", "amount_up", "amount", 100, 100, 75, 75)]
    for x in events:
        for k in ("weighted_before", "weighted_after"):
            if x.get(k) is None:
                x.pop(k, None)
    out = cl.weighted_waterfall(deals, events, s, e)
    st = {x["key"]: x["amount"] for x in out["steps"]}
    assert st == {"start": 20 + 90 + 30 + 20 + 30 + 50, "new": 20, "advanced": 55, "value_up": 20, "value_down": 0, "slipped": -30, "won": -90, "lost": -30,
                  "end": 75 + 20 + 40 + 50}
    assert out["reconciles"]


# --- fixes ---------------------------------------------------------------------------------------------------------------------

def test_a_kept_local_stage_edit_recomputes_weight_and_close_day(app):
    client, db = app
    d = one(db, "Won archive")
    target = one(db, "Single archive")
    r = client.post(f"/api/admin/crm/deals/{target['id']}/move", json={"stage": "won"})
    assert r.status_code == 200
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))  # an older export still says Qualified
    kept = one(db, "Single archive")
    assert kept["stage"] == "won" and kept["stage_group"] == "won" and kept["closed_on"] == TODAY.isoformat()
    assert kept["weighted_amount"] == kept["amount"] and kept["probability"] == 1.0
    _ = d


def test_legacy_cut_off_setting_survives_the_next_import(app):
    client, db = app
    assert client.put("/api/admin/crm/settings", json={"legacy_before": (TODAY - timedelta(days=10)).isoformat()}).status_code == 200
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert one(db, "Multi product")["legacy"] is True  # created 30 days ago, before the cut-off
    client.put("/api/admin/crm/settings", json={"legacy_before": cm.LEGACY_BEFORE})
    run(crm.ingest("deal", DEALS, source="csv", full_list=True))
    assert one(db, "Multi product")["legacy"] is False


def test_scope_on_deal_writes(app):
    client, db = app
    other = _user(client, "zed.other@example.com", "sales")
    d = one(db, "VVP deal")
    assert other.patch(f"/api/admin/crm/deals/{d['id']}", json={"next_step": "x"}).status_code == 404
    assert other.post(f"/api/admin/crm/deals/{d['id']}/move", json={"stage": "pricing"}).status_code == 404
    assert other.get("/api/admin/crm/review/products").json()["total"] == 0
