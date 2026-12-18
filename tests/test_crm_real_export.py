"""Patterns found by loading the real Digiprise export of 16 Dec 2026 (locally, never committed) through the import path,
each reproduced with invented names, domains and amounts: CSV quoting, owner IDs that are names, junk contact names and
deal types, the email-domain column, twin deals spelled differently, storage per record, and the linking and review-queue
rules tuned on that data (spec §11, build notes "BE-DATA")."""
import os
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ["OPS_LOOP"] = "0"
os.environ.setdefault("RADAR_KEYLESS_SOURCES", "off")

import asyncio
import csv

import pytest
from mongomock_motor import AsyncMongoMockClient

import cache
import crm
import crm_deals
import crm_insights
import crm_links
import crm_model as cm
import crm_sync
import database

LOOP = asyncio.new_event_loop()
run = LOOP.run_until_complete
ADMIN = {"email": "admin@example.com", "role": "admin", "name": "Admin"}


@pytest.fixture(autouse=True)
def db():
    fresh = AsyncMongoMockClient()["realexp_" + os.urandom(4).hex()]
    prev = database.db
    database.db = fresh
    cache.clear()
    run(crm.ensure_indexes())
    yield fresh
    database.db = prev
    cache.clear()


def imp(obj, rows, **kw):
    kw.setdefault("relink_after", False)
    return run(crm.ingest(obj, rows, source="csv", **kw))


def one(db, coll, q):
    return run(db[coll].find_one(q, {"_id": 0}))


def find(db, coll, q):
    return run(db[coll].find(q, {"_id": 0}).to_list(None))


def deal(name, company, stage="Qualified", amount="$100,000", created="Mar 3, 2026", close="Mar 31, 2027", **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": created,
            "Close Date": close, "Deal Owner": "Pat Rep", "Product(s)": "Solix Application Retirement", "Pipeline": "S",
            "Deal Region": "North America", "DealType": "Net New Prospect", **kw}


# --- Reading the file -------------------------------------------------------------------------------------------------------

def test_escaped_quotes_and_multiline_values_keep_one_row_per_record(tmp_path):
    """A header line with no quotes made the sniffer pick doublequote=False, and every "" inside a value then split the row
    (the real company file read 1,173 rows too many, the contact file 4,497)."""
    path = tmp_path / "companies.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Company name", "Company domain name", "Company owner", "Description", "Owner User Id"])
        w.writerow(["Quillon Labs", "quillon.example", "Pat Rep", 'They call it "the vault",\nand say "no" to cloud', "--"])
        w.writerow(["Brevik Foods", "brevik.example", "--", 'One "quoted" word', "None"])
        w.writerow(["Talmor Group", "talmor.example", "Sam Rep", "Plain", "--"])
    fh, reader = crm._open_csv(str(path))
    try:
        rows = list(reader)
    finally:
        fh.close()
    assert len(rows) == 3 and rows[0]["Description"].startswith('They call it "the vault",\n')
    assert crm.preview_file(str(path), "company")["rows"] == 3
    fh, reader = crm._open_csv(str(path))
    try:
        c = run(crm.ingest("company", reader, source="csv", relink_after=False))
    finally:
        fh.close()
    assert c["read"] == 3 and c["added"] == 3


def test_semicolon_files_still_work(tmp_path):
    path = tmp_path / "deals.csv"
    path.write_text('Deal Name;Deal Stage;Total Amount\nQuillon archive;Qualified;"$1,000"\n', encoding="utf-8")
    fh, reader = crm._open_csv(str(path))
    try:
        rows = list(reader)
    finally:
        fh.close()
    assert rows == [{"Deal Name": "Quillon archive", "Deal Stage": "Qualified", "Total Amount": "$1,000"}]


# --- Values -----------------------------------------------------------------------------------------------------------------

def test_export_blanks_stage_suffixes_pipeline_and_forecast_categories():
    raw, _ = cm.read_row("deal", {**deal("Quillon AI", "Quillon Labs", stage="Closed Won (S)", **{
        "Forecast category": "Closed won", "Currency Code": "--", "contact": "None", "Next step": "N/A", "Pipeline": "S"}),
        'Date entered "Closed Won (S)"': "Jun 4, 2026", "Close Date": "--"}, cm.build_mapping("deal", list(deal("x", "y").keys()) + [
            "Forecast category", "Currency Code", "contact", "Next step", 'Date entered "Closed Won (S)"']))
    d = cm.normalise_deal(raw, today="2026-12-18")
    assert d["stage"] == "won" and d["forecast_category"] == "commit" and d["currency"] == "USD" and d["currency_assumed"]
    assert d["closed_on"] == "2026-06-04" and not d["contact_names"] and not d.get("next_step") and d["pipeline"] == "S"
    for raw_fc, want in (("Committed", "commit"), ("Probable", "best_case"), ("Upside", "best_case"), ("Pipeline", "pipeline"),
                         ("Not forecasted", "omitted"), ("Closed No Opp", "omitted"), ("Closed Lost", "omitted")):
        assert cm.forecast_category(raw_fc) == want


def test_contact_names_without_letters_are_not_people():
    assert cm.contact_names("― ―") == [] and cm.contact_names("...") == [] and cm.contact_names("-") == []
    assert cm.contact_names("Jane Buyer") == ["Jane Buyer"] and cm.contact_names("力 山本") == ["力 山本"]


def test_hand_typed_deal_types_are_flagged_and_counted_on_data_health(db):
    for raw, typ in (("Net New Prospect", "New business"), ("Existing Customer: Upsell / Cross-sell", "Upsell / cross-sell"),
                     ("Existing Customer: Services Only", "Services"), ("Existing Customer: Renewal", "Renewal"), ("Net new customer", "New business")):
        n = cm.normalise_deal({"name": "x", "deal_type_raw": raw})
        assert n["deal_type"] == typ and not n["deal_type_check"]
    n = cm.normalise_deal({"name": "x", "deal_type_raw": "20 TB storage"})
    assert n["deal_type"] == "Other" and n["deal_type_check"] and any("not one of Digiprise's types" in w for w in n["warnings"])
    assert cm.normalise_deal({"name": "x", "deal_type_raw": "Direct"})["deal_type_check"]  # a guess at New business: checked by a person
    assert cm.normalise_deal({"name": "x"})["deal_type"] == "Not recorded"
    imp("deal", [deal("Quillon archive", "Quillon Labs", DealType="Joint with a partner"), deal("Brevik AI", "Brevik Foods")])
    h = run(crm_insights.data_health(ADMIN))
    item = next(i for i in h["items"] if i["key"] == "deal_type_check")
    assert item["value"] == 1 and item["fix"]["link"]
    assert "deal_type_check" not in one(db, "crm_deals", {"name": "Brevik AI"})  # no blank flags stored


def test_contact_email_domain_column_and_last_modified_are_read(db):
    m = cm.build_mapping("contact", ["Contact ID", "Name", "Email", "company_domain", "hs_email_domain", "lastmodifieddate"])
    assert m["hs_email_domain"] == "email_domain_raw" and m["lastmodifieddate"] == "last_modified" and m["company_domain"] == "company_domain_raw"
    imp("company", [{"Company name": "Talmor Group", "Company domain name": "talmor.example", "Country/Region": "Norway"}])
    imp("contact", [{"Contact ID": "77001", "Name": "Ola Nord", "Email": "--", "company_domain": "--", "hs_email_domain": "talmor.example",
                     "Company name": "--", "lastmodifieddate": "Dec 1, 2026 9:15 AM"}])
    c = one(db, "crm_contacts", {"external_id": "77001"})
    assert c["email_domain"] == "talmor.example" and "last_modified" not in c  # read for the sync, not stored
    run(crm.relink())
    assert one(db, "crm_contacts", {"external_id": "77001"})["company_id"] == one(db, "crm_companies", {"domain": "talmor.example"})["id"]


# --- Owners -----------------------------------------------------------------------------------------------------------------

def test_owner_user_id_holding_names_seeds_the_person_named_not_the_company_owner(db):
    imp("company", [
        {"Company name": f"Firm {i}", "Company domain name": f"firm{i}.example", "Company owner": owner, "Owner User Id": uid}
        for i, (owner, uid) in enumerate([("Pat Rep", "Lee Admin"), ("Pat Rep", "Lee Admin"), ("Sam Rep", "Lee Admin"),
                                          ("Pat Rep", "4411"), ("Sam Rep", "4411"),
                                          ("Pat Rep", "U77"), ("Pat Rep", "U77"), ("Pat Rep", "U77"), ("Pat Rep", "U77"), ("Sam Rep", "U77"),
                                          ("Sam Rep", "Kim Lead (Deactivated User)")])])
    run(crm_sync.seed_owner_map())
    owners = {o["user_id"]: o for o in find(db, "crm_owner_map", {})}
    assert owners["Lee Admin"]["name"] == "Lee Admin", "an ID column holding a name was mapped to the company's other owner"
    assert owners["Kim Lead (Deactivated User)"]["name"] == "Kim Lead"
    assert "4411" not in owners, "an ID whose records disagree on the owner was guessed"
    assert owners["U77"]["name"] == "Pat Rep"  # 4 of 5 records agree (>= 80%)
    assert cm.is_user_id("PREP") and cm.is_user_id("1042") and not cm.is_user_id("Pat Rep") and not cm.is_user_id("pat@example.com")



def test_shadow_owner_keeps_the_owner_column_when_the_id_column_holds_another_name(db):
    imp("company", [{"Company name": "Firm A", "Company domain name": "firma.example", "Company owner": "Pat Rep", "Owner User Id": "Lee Admin"}])
    run(crm_sync.seed_owner_map())
    maps = run(crm_sync.load_maps())
    named = maps.apply("company", {"owner_raw": "Pat Rep", "owner_user_id": "Lee Admin"})
    assert named["owner_raw"] == "Pat Rep", "a name in the ID column replaced the record's owner: a shadow conflict on most companies"
    assert maps.apply("company", {"owner_raw": None, "owner_user_id": "Lee Admin"})["owner_raw"] == "Lee Admin"



def test_shadow_compares_the_amount_digiprise_sent_not_the_sum_of_split_lines(db):
    row = deal("Orvik Retire", "Orvik Oil", amount="$100,000")
    imp("deal", [row])
    run(db.crm_deals.update_one({}, {"$set": {"amount": 100000.4, "amount_source": "lines", "source_amount": 100000.0}}))
    counts = run(crm_sync.classify("deal", [row], "run1", run(crm_sync.load_maps()), run(crm.settings())))
    assert counts.get("claim") == 1 and not counts.get("conflicts"), "cents lost splitting the amount over products showed as a conflict"

# --- Identity -----------------------------------------------------------------------------------------------------------------

def test_twin_deals_spelled_differently_are_unchanged_on_reimport(db):
    rows = [deal("Brevik - Archive", "Brevik Foods"), deal("BREVIK Archive", "Brevik Foods")]
    assert imp("deal", rows)["added"] == 2
    events = len(find(db, "crm_deal_events", {}))
    again = imp("deal", rows)
    assert again.get("unchanged") == 2 and not again.get("updated"), again
    assert len(find(db, "crm_deal_events", {})) == events, "the twins swapped names: rename events on every import"
    assert {d["name"] for d in find(db, "crm_deals", {})} == {"Brevik - Archive", "BREVIK Archive"}


def test_accounts_and_contacts_do_not_store_fingerprints_and_still_match_again(db):
    imp("company", [{"Company name": "Quillon Labs", "Company domain name": "quillon.example"}])
    contact = {"Name": "Ana Silva", "Company name": "Quillon Labs", "Phone Number": "+1 555 0100 2233"}
    imp("contact", [contact])
    again = imp("contact", [contact])
    assert again.get("unchanged") == 1 and len(find(db, "crm_contacts", {})) == 1
    assert "fingerprints" not in one(db, "crm_contacts", {}) and "fingerprints" not in one(db, "crm_companies", {})
    imp("deal", [deal("Quillon archive", "Quillon Labs")])
    assert one(db, "crm_deals", {})["fingerprints"]  # deals keep theirs


def test_repair_does_not_rewrite_contact_fingerprints(db):
    imp("contact", [{"Name": "Ana Silva", "Company name": "Quillon Labs", "Phone Number": "+1 555 0100 2233"}])
    run(db.crm_contacts.update_many({}, {"$set": {"fingerprints": ["np:old"]}}))  # stored by an older version
    counts = run(crm_links.backfill(None, True))
    assert not counts.get("contact_backfilled"), counts


# --- Linking rules tuned on the real data ---------------------------------------------------------------------------------------

def test_contact_on_a_domain_whose_account_has_a_longer_name_is_linked(db):
    imp("company", [{"Company name": "Zentro Pharma", "Company domain name": "zentro.example", "Country/Region": "United States"},
                    {"Company name": "Zentro", "Company domain name": "zentro-labs.example", "Country/Region": "United Kingdom"},
                    {"Company name": "Brightwell", "Company domain name": "brightwell.example", "Country/Region": "Ireland"}])
    imp("contact", [{"Contact ID": "1", "Name": "Ivy Shore", "Email": "ivy@zentro.example", "Company name": "Zentro"},
                    {"Contact ID": "2", "Name": "Rex Hale", "Email": "rex@zentro.example", "Company name": "Brightwell"}])
    run(crm.relink())
    pharma = one(db, "crm_companies", {"domain": "zentro.example"})["id"]
    ivy = one(db, "crm_contacts", {"external_id": "1"})
    assert ivy["company_id"] == pharma and "similar_name" in ivy["company_link"]["evidence"]
    rex = one(db, "crm_contacts", {"external_id": "2"})
    assert not rex.get("company_id"), "the domain says one company and the name a different one: a person decides"
    assert find(db, "crm_links", {"kind": "contact_account", "from.id": rex["id"], "status": "suggested"})
    assert crm_links.similar_names("acme", "acme pharma") and crm_links.similar_names("acme pharmaceuticals", "acme pharmaceutical")
    assert not crm_links.similar_names("abb", "abbvie") and not crm_links.similar_names("apex", "vertex")


@pytest.mark.parametrize("batch", [500, 1])
def test_company_rows_merged_on_one_domain_keep_the_other_name_for_deals(db, monkeypatch, batch):
    monkeypatch.setattr(crm, "BATCH", batch)  # same batch, and a later batch of the same file
    rows = [{"Company name": "Tessaro Foods", "Company domain name": "tessaro.example"},
            {"Company name": "Tessaro Food Ingredients", "Company domain name": "tessaro.example"},
            {"Company name": "TESSARO FOODS INC", "Company domain name": "tessaro.example"}]
    imp("company", rows)
    acc = one(db, "crm_companies", {})
    assert len(find(db, "crm_companies", {})) == 1 and acc["aliases"] == ["Tessaro Food Ingredients"]
    again = imp("company", rows)
    assert again.get("unchanged") == 1 and one(db, "crm_companies", {})["aliases"] == ["Tessaro Food Ingredients"], again
    imp("deal", [deal("Tessaro retire", "Tessaro Food Ingredients")])
    run(crm.relink())
    d = one(db, "crm_deals", {})
    assert d["company_id"] == acc["id"], "a deal naming the second company row went to a placeholder"
    counts = run(crm_sync.classify("company", rows, "run1", run(crm_sync.load_maps()), run(crm.settings())))
    assert counts.get("claim") == 3 and not counts.get("conflicts"), "the shadow report called the merged-in name a conflict"


def test_contact_in_a_country_without_an_account_goes_to_the_account_in_its_region(db):
    imp("company", [{"Company name": "Orvex", "Company domain name": "orvex.example", "Country/Region": "United States"},
                    {"Company name": "Orvex", "Company domain name": "orvex.example", "Country/Region": "United Kingdom"}])
    imp("contact", [{"Contact ID": "1", "Name": "Lena Brandt", "Email": "lena@orvex.example", "Country": "Germany"},
                    {"Contact ID": "2", "Name": "Tom Grey", "Email": "tom@orvex.example"}])
    run(crm.relink())
    uk = one(db, "crm_companies", {"country": "United Kingdom"})["id"]
    lena = one(db, "crm_contacts", {"external_id": "1"})
    assert lena["company_id"] == uk and "region" in lena["company_link"]["evidence"] and lena["company_link"]["confidence"] == 0.9
    assert not one(db, "crm_contacts", {"external_id": "2"}).get("company_id")  # no country: still a person's call


def test_deal_goes_to_the_same_name_account_digiprise_counts_deals_on(db):
    imp("company", [{"Company name": "Halvor Systems", "Company domain name": "halvor.example", "Country/Region": "United States", "associateddeals": "--"},
                    {"Company name": "Halvor Systems", "Company domain name": "halvor.example", "Country/Region": "Canada", "associateddeals": "2"}])
    imp("deal", [deal("Halvor archive", "Halvor Systems", **{"Deal Region": "--"})])
    run(crm.relink())
    d = one(db, "crm_deals", {"name": "Halvor archive"})
    ca = one(db, "crm_companies", {"country": "Canada"})["id"]
    assert d["company_id"] == ca
    link = one(db, "crm_links", {"kind": "deal_account", "from.id": d["id"], "status": "active"})
    assert "digiprise_deals" in link["evidence"]


def test_single_same_name_account_in_another_country_with_deals_is_linked(db):
    imp("company", [{"Company name": "Pellam", "Company domain name": "pellam.example", "Country/Region": "France", "associateddeals": "3"},
                    {"Company name": "Corvel", "Company domain name": "corvel.example", "Country/Region": "France"}])
    imp("deal", [deal("Pellam AI", "Pellam", **{"Country/Region": "Spain"}), deal("Corvel AI", "Corvel", **{"Country/Region": "Spain"})])
    run(crm.relink())
    assert one(db, "crm_deals", {"name": "Pellam AI"})["company_id"] == one(db, "crm_companies", {"name": "Pellam"})["id"]
    corvel = one(db, "crm_deals", {"name": "Corvel AI"})
    assert one(db, "crm_companies", {"id": corvel["company_id"]}).get("placeholder"), "no Digiprise deals and another country: reviewed"


def test_deal_whose_company_name_matches_no_account_gets_similar_names_suggested(db):
    imp("company", [{"Company name": "Quorvia Pharmaceuticals", "Company domain name": "quorvia.example", "associateddeals": "1"},
                    {"Company name": "Quorvia Foods", "Company domain name": "quorviafoods.example"}])
    imp("deal", [deal("Quorvia retirement", "Quorvia Pharmaceutical")])
    run(crm.relink())
    d = one(db, "crm_deals", {"name": "Quorvia retirement"})
    assert one(db, "crm_companies", {"id": d["company_id"]}).get("placeholder")  # never linked on a similar name alone
    sug = find(db, "crm_links", {"kind": "deal_account", "from.id": d["id"], "status": "suggested"})
    pharma = one(db, "crm_companies", {"name": "Quorvia Pharmaceuticals"})["id"]
    assert sug and sug[0]["to"]["id"] == pharma and "similar_name" in sug[0]["evidence"] and sug[0]["confidence"] < 0.9


def test_same_name_accounts_on_one_domain_label_are_grouped_under_one_company(db):
    imp("company", [{"Company name": "Nexaro", "Company domain name": "nexaro.example", "Country/Region": "United States"},
                    {"Company name": "Nexaro", "Company domain name": "nexaro.de", "Country/Region": "Germany"},
                    {"Company name": "Saldo", "Company domain name": "saldo.example", "Country/Region": "Italy"},
                    {"Company name": "Saldo", "Company domain name": "saldogroup.example", "Country/Region": "Spain"}])
    plan = run(crm_links.plan_links())
    run(crm_links.plan_orgs(plan))
    assert plan.counts["companies_created"] == 1 and plan.counts["accounts_grouped"] == 2
    assert plan.counts["companies_suggested"] == 1  # two domains with different names: suggested only


# --- Review queues ------------------------------------------------------------------------------------------------------------

def test_closed_deals_with_no_amount_stay_out_of_the_product_queue(db):
    imp("deal", [deal("Talmor lost", "Talmor Group", stage="Closed Lost", amount="--", **{"Product(s)": "Solix EAI; Masking"}),
                 deal("Talmor no opp", "Talmor Group", stage="Closed No Opp", amount="$0", **{"Product(s)": "Masking"}),
                 deal("Talmor open", "Talmor Group", amount="--", **{"Product(s)": "Masking"}),
                 deal("Talmor lost value", "Talmor Group", stage="Closed Lost", amount="$50,000", **{"Product(s)": "Solix EAI; Masking"})])
    lost = one(db, "crm_deals", {"name": "Talmor lost"})
    assert lost.get("product_review") is None and lost.get("product_proposal")  # the proposal stays on the deal
    assert one(db, "crm_deals", {"name": "Talmor no opp"}).get("product_review") is None
    assert one(db, "crm_deals", {"name": "Talmor open"})["product_review"] == "pending"
    assert one(db, "crm_deals", {"name": "Talmor lost value"})["product_review"] == "pending"  # a value split a person checks
    q = run(crm_deals.review_products(ADMIN, stage_group=None, owner=None, page=1, per_page=50))
    assert q["total"] == 2


def test_contact_review_queue_puts_people_with_deals_first(db):
    imp("company", [{"Company name": "Zentro Pharma", "Company domain name": "zentro.example"},
                    {"Company name": "Brightwell", "Company domain name": "brightwell.example"}])
    imp("contact", [{"Contact ID": str(i), "Name": f"Person {i}", "Email": f"p{i}@zentro.example", "Company name": "Brightwell",
                     "Last Activity Date": f"Jan {i}, 2026", "associateddeals": "1" if i == 2 else "--"} for i in range(1, 5)])
    run(crm.relink())
    q = run(crm_links.review_links(ADMIN, kind="contact_account", page=1, per_page=50))
    order = [one(db, "crm_contacts", {"id": g["from"]["id"]})["external_id"] for g in q["items"]]
    assert order == ["2", "4", "3", "1"], order  # with deals first, then the most recently active


def test_analytics_by_pipeline_shows_the_pipeline_name_not_its_key(db):
    imp("deal", [deal("Orvane renewal", "Orvane Labs"), deal("Kestrel archive", "Kestrel Foods", Pipeline="VVP")])
    res = run(crm.analytics(ADMIN, f=crm.Filters(), group="pipeline", basis="created_date"))
    labels = {r["key"]: r["label"] for r in res["rows"]}
    assert labels == {"commercial": "Commercial", "vvp": "VVP"}, labels  # 'S' in the export is the Commercial pipeline
