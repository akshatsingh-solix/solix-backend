"""CRM linkage (build spec §2, defects L1-L11): Digiprise-shaped CSV and API rows through crm.ingest and relink, asserting the
correct links. Ported from the linkage audit's reproduction suite; each test is one failure mode it found. All names,
domains and amounts are invented."""
import os
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ["OPS_LOOP"] = "0"
os.environ.setdefault("RADAR_KEYLESS_SOURCES", "off")

import asyncio
import pytest
from mongomock_motor import AsyncMongoMockClient

import database
import cache
import crm
import crm_links
import crm_model as cm

LOOP = asyncio.new_event_loop()
run = LOOP.run_until_complete


@pytest.fixture(autouse=True)
def db():
    fresh = AsyncMongoMockClient()["linkage_" + os.urandom(4).hex()]
    prev = database.db
    database.db = fresh
    cache.clear()
    run(crm.ensure_indexes())
    yield fresh
    database.db = prev
    cache.clear()


def imp(obj, rows, **kw):
    return run(crm.ingest(obj, rows, source="csv", **kw))


def find(db, coll, q):
    return run(db[coll].find(q, {"_id": 0}).to_list(None))


def one(db, coll, q):
    return run(db[coll].find_one(q, {"_id": 0}))


def deal(name, company, stage="Qualified", amount="$100,000", created="Mar 3, 2026", close="Mar 31, 2027", **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": created,
            "Close Date": close, "Deal Owner": "Pat Rep", "Product(s)": "Solix Application Retirement", "Pipeline": "Commercial",
            "Deal Region": "North America", "DealType": "New Business", **kw}


# --- F1 multi-geo: same domain, different legal entities ---------------------------------------------------------

def test_F1a_multigeo_with_ids_contact_goes_to_its_own_entity(db):
    imp("company", [
        {"Company ID": "101", "Company name": "Kitachi Ventara LLC", "Company domain name": "kitachiventara.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
        {"Company ID": "102", "Company name": "Kitachi Ventara GmbH", "Company domain name": "kitachiventara.example", "Country/Region": "Germany", "Company owner": "Hans Rep"},
    ])
    imp("contact", [{"Contact ID": "c1", "Name": "Anna Weber", "Email": "anna.weber@kitachiventara.example", "Company name": "Kitachi Ventara GmbH",
                     "Country": "Germany", "Associated Company ID": "102"}])
    anna = one(db, "crm_contacts", {"email": "anna.weber@kitachiventara.example"})
    assert anna["company_id"] == one(db, "crm_companies", {"external_id": "102"})["id"], "German contact linked to the US entity (first company on the domain wins)"


def test_F1b_multigeo_deal_by_name_goes_to_right_entity(db):
    imp("company", [
        {"Company ID": "101", "Company name": "Kitachi Ventara LLC", "Company domain name": "kitachiventara.example", "Country/Region": "United States"},
        {"Company ID": "102", "Company name": "Kitachi Ventara GmbH", "Company domain name": "kitachiventara.example", "Country/Region": "Germany",
         "associateddeals": "1"},
    ])
    imp("deal", [deal("KV US archive", "Kitachi Ventara LLC")])
    d = one(db, "crm_deals", {"name": "KV US archive"})
    assert d["company_id"] == one(db, "crm_companies", {"external_id": "101"})["id"], "US deal linked to GmbH: both strip to key 'kitachi ventara'"


def test_F1c_multigeo_without_ids_entities_not_collapsed(db):
    c = imp("company", [
        {"Company name": "Kitachi Ventara LLC", "Company domain name": "kitachiventara.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
        {"Company name": "Kitachi Ventara GmbH", "Company domain name": "kitachiventara.example", "Country/Region": "Germany", "Company owner": "Hans Rep"},
    ])
    rows = find(db, "crm_companies", {})
    assert len(rows) == 2, f"two legal entities collapsed into one record {[(r['name'], r.get('country'), r.get('owner')) for r in rows]}; counts={c}"
    assert c["added"] == 2 and not c.get("merged_duplicates"), c  # truthful counts


# --- F2 name collisions after legal-suffix stripping -------------------------------------------------------------

def test_F2_company_key_collision_links_deal_to_wrong_company(db):
    imp("company", [
        {"Company ID": "201", "Company name": "Apex Group Ltd", "Company domain name": "apexgroup.example", "Country/Region": "Bermuda", "associateddeals": "3"},
        {"Company ID": "202", "Company name": "Apex Inc.", "Company domain name": "apex.example", "Country/Region": "United States"},
    ])
    imp("deal", [deal("Apex Inc retirement", "Apex Inc.")])
    d = one(db, "crm_deals", {"name": "Apex Inc retirement"})
    assert cm.company_key("Apex Group Ltd") != cm.company_key("Apex Inc."), "'Apex Group Ltd' and 'Apex Inc.' share key 'apex'"
    assert d["company_id"] == one(db, "crm_companies", {"external_id": "202"})["id"]


def test_F2b_company_key_mangles_names():
    assert cm.company_key("The Co-operative Bank") == "co operative bank", cm.company_key("The Co-operative Bank")
    assert cm.company_key("SA Flux Networks") != cm.company_key("Flux Networks Ltd")


# --- F3 deal company spelled differently: placeholder instead of the real company --------------------------------

def _ibm(db):
    imp("company", [{"Company ID": "301", "Company name": "International Bizness Machinery Corporation", "Company domain name": "ibx.example",
                     "Country/Region": "United States", "Company owner": "Pat Rep"}])
    imp("contact", [{"Contact ID": "c31", "Name": "Jon Doh", "Email": "jdoe@ibx.example", "Company name": "IBX"}])
    imp("deal", [deal("IBX archive swap", "IBX", **{"Contact Email": "jdoe@ibx.example"})])


def test_F3_deal_with_alias_name_creates_placeholder(db):
    _ibm(db)
    real = one(db, "crm_companies", {"external_id": "301"})
    d = one(db, "crm_deals", {"name": "IBX archive swap"})
    ph = find(db, "crm_companies", {"created_from": "deal"})
    assert not ph and d["company_id"] == real["id"], f"deal went to placeholder {[p['name'] for p in ph]}; contact on the deal is at ibx.example"


def test_F3b_placeholder_hides_open_deal_from_echolocate_gate(db):
    _ibm(db)
    reasons, _ = run(crm.gate_findings("new.prospect@ibx.example", None))
    assert reasons, "open deal at IBX sits on the domainless placeholder, so outreach to ibx.example is NOT blocked"


def test_F3c_placeholder_survives_when_company_imported_later(db):
    imp("deal", [deal("Late company deal", "Globexa Corporation")])
    imp("company", [{"Company ID": "302", "Company name": "Globexa Corporation", "Company domain name": "globexa.example"}])
    rows = find(db, "crm_companies", {"key": "globexa"})
    d = one(db, "crm_deals", {"name": "Late company deal"})
    real = one(db, "crm_companies", {"external_id": "302"})
    assert len(rows) == 1 and d["company_id"] == real["id"], f"{len(rows)} Globexa records; deal on {'real' if d['company_id']==real['id'] else 'placeholder'}"


def test_F3d_deal_with_blank_company_but_known_contact_is_orphaned(db):
    imp("company", [{"Company ID": "303", "Company name": "Acme", "Company domain name": "acme.example"}])
    imp("contact", [{"Contact ID": "c33", "Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme"}])
    imp("deal", [deal("Acme no company col", "", **{"Contact Email": "jane@acme.example"})])
    d = one(db, "crm_deals", {"name": "Acme no company col"})
    assert d.get("company_id") == one(db, "crm_companies", {"external_id": "303"})["id"], "deal orphaned although its contact is at Acme"


# --- F4 non-Latin (Japan pipeline) names -------------------------------------------------------------------------

def test_F4a_japanese_company_name_deal_orphaned(db):
    imp("company", [{"Company ID": "401", "Company name": "株式会社架空製作所", "Company domain name": "kakuu.co.jp", "Country/Region": "Japan"}])
    imp("deal", [deal("架空 アーカイブ", "株式会社架空製作所", **{"Pipeline": "Japan", "Deal Region": "APAC"})])
    d = one(db, "crm_deals", {"name": "架空 アーカイブ"})
    assert cm.company_key("株式会社架空製作所") != "", "company_key strips every non-ASCII character -> ''"
    assert d.get("company_id") == one(db, "crm_companies", {"external_id": "401"})["id"], "Japanese deal has no company and no placeholder"


def test_F4b_japanese_contacts_without_email_collapse(db):
    c = imp("contact", [{"Name": "山田 太郎", "Company name": "株式会社架空製作所", "Job title": "部長"},
                        {"Name": "佐藤 花子", "Company name": "架空自動車株式会社", "Job title": "課長"}])
    n = run(db.crm_contacts.count_documents({}))
    assert n == 2, f"two different Japanese people merged into {n} record (np key = fingerprint('', '')); counts={c}"


# --- F5 domain handling ------------------------------------------------------------------------------------------

def test_F5a_public_suffix_collapse():
    assert cm.domain_of("qzt.gov.au") == "qzt.gov.au", cm.domain_of("qzt.gov.au")
    assert cm.domain_of("taro@docomo.ne.jp") == "docomo.ne.jp", cm.domain_of("taro@docomo.ne.jp")
    assert cm.domain_of("www.qcb.co.th") == "qcb.co.th", cm.domain_of("www.qcb.co.th")


def test_F5b_gov_agencies_merge_into_one_company(db):
    imp("company", [{"Company name": "Taxation Office of Nowhere", "Company domain name": "qzt.gov.au"},
                    {"Company name": "Department of Widgets", "Company domain name": "qzw.gov.au"}])
    assert run(db.crm_companies.count_documents({})) == 2, "both agencies keyed dom:gov.au -> one record"


def test_F5c_regional_free_mail_links_to_mail_provider(db):
    imp("company", [{"Company ID": "501", "Company name": "Ly Mail Corporation", "Company domain name": "yahoo.co.jp"},
                    {"Company ID": "502", "Company name": "Sumida Mizuho Lending Corporation", "Company domain name": "smlc.co.jp"}])
    imp("contact", [{"Contact ID": "c51", "Name": "Kenta Satou", "Email": "kenta.satou@yahoo.co.jp", "Company name": "Sumida Mizuho Lending Corporation"}])
    k = one(db, "crm_contacts", {"external_id": "c51"})
    assert cm.is_free_mail("yahoo.co.jp")
    assert k["company_id"] == one(db, "crm_companies", {"external_id": "502"})["id"], "SMLC contact with a yahoo.co.jp address linked to Ly Mail Corporation"


# --- F6 Digiprise associations ignored ---------------------------------------------------------------------------

def test_F6a_contact_company_id_column_is_ignored(db):
    imp("company", [{"Company ID": "601", "Company name": "Kitachi Ventara GmbH", "Company domain name": "kitachiventara.example"},
                    {"Company ID": "602", "Company name": "Infosyz Limited", "Company domain name": "infosyz.example"}])
    imp("contact", [{"Contact ID": "c61", "Name": "Raj Kumaran", "Email": "raj.kumaran@infosyz.example", "Company name": "Kitachi Ventara GmbH",
                     "Associated Company ID": "601"}])
    mapping = cm.build_mapping("contact", ["Contact ID", "Name", "Email", "Company name", "Associated Company ID"])
    r = one(db, "crm_contacts", {"external_id": "c61"})
    assert "Associated Company ID" in mapping and mapping["Associated Company ID"], f"contact export's company-ID column is unmapped: {mapping}"
    assert r["company_id"] == one(db, "crm_companies", {"external_id": "601"})["id"], "Digiprise said company 601; MarkHub linked by email domain"


def test_F6b_deal_contact_ids_column_is_ignored():
    m = cm.build_mapping("deal", ["Deal Name", "Associated Contact IDs", "Associated Contact", "Associated Company", "Associated Company ID", "Record ID"])
    assert any(v and "contact" in v and "id" in v for v in m.values()), f"no deal field for Digiprise contact IDs: {m}"


# --- F7 deal -> contacts -----------------------------------------------------------------------------------------

def _people(db):
    imp("company", [{"Company ID": "701", "Company name": "Acme", "Company domain name": "acme.example"},
                    {"Company ID": "702", "Company name": "Globexa", "Company domain name": "globexa.example"}])
    imp("contact", [{"Contact ID": "c71", "Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme"},
                    {"Contact ID": "c72", "Name": "Raj Kumaran", "Email": "raj@acme.example", "Company name": "Acme"},
                    {"Contact ID": "c73", "Name": "Jon Smyth", "Email": "jon.smyth@globexa.example", "Company name": "Globexa"},
                    {"Contact ID": "c74", "Name": "Old Champion", "Email": "old@acme.example", "Company name": "Acme", "IS_DELETED": "true"}])


def test_F7a_comma_separated_contacts_not_linked(db):
    _people(db)
    imp("deal", [deal("Acme two buyers", "Acme", **{"Associated Contact": "Jane Buyer, Raj Kumaran"})])
    d = one(db, "crm_deals", {"name": "Acme two buyers"})
    assert len(d.get("contact_ids") or []) == 2, f"contact_names={d.get('contact_names')} contact_ids={d.get('contact_ids')}"


def test_F7b_case_difference_not_linked(db):
    _people(db)
    imp("deal", [deal("Acme lower", "Acme", **{"Associated Contact": "jane buyer"})])
    d = one(db, "crm_deals", {"name": "Acme lower"})
    assert d.get("contact_ids"), "name matched with $in on the raw name, so case/spacing differences never match"


def test_F7c_same_name_other_company_linked(db):
    _people(db)
    imp("deal", [deal("Acme with John", "Acme", **{"Associated Contact": "Jon Smyth"})])
    d = one(db, "crm_deals", {"name": "Acme with John"})
    globex_john = one(db, "crm_contacts", {"external_id": "c73"})
    assert globex_john["id"] not in (d.get("contact_ids") or []), "Acme deal linked to Globexa's Jon Smyth (only candidate wins regardless of company)"


def test_F7d_deleted_contact_linked_and_shown(db):
    _people(db)
    imp("deal", [deal("Acme old champ", "Acme", **{"Contact Email": "old@acme.example"})])
    d = one(db, "crm_deals", {"name": "Acme old champ"})
    old = one(db, "crm_contacts", {"external_id": "c74"})
    assert old["id"] not in (d.get("contact_ids") or []), "deleted contact linked to deal (get_deal does not filter deleted)"


def test_F7e_contact_ids_not_cleared_when_source_drops_contacts(db):
    _people(db)
    imp("deal", [deal("Acme churn", "Acme", **{"Contact Email": "jane@acme.example"})])
    imp("deal", [deal("Acme churn", "Acme", **{"Contact Email": ""})])
    d = one(db, "crm_deals", {"name": "Acme churn"})
    assert not d.get("contact_ids"), "stale contact_ids kept: _link_deal_contacts only visits deals that still list contacts"


# --- F8 identity drift: duplicates on re-import -------------------------------------------------------------------

def test_F8a_contact_reimport_with_id_column_duplicates(db):
    imp("contact", [{"Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme"}])
    imp("contact", [{"Contact ID": "c81", "Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme"}])
    n = run(db.crm_contacts.count_documents({"email": "jane@acme.example"}))
    assert n == 1, f"{n} records for jane@acme.example (email:... then dp:c81)"
    jane = one(db, "crm_contacts", {"email": "jane@acme.example"})
    assert jane["external_id"] == "c81" and one(db, "crm_external_ids", {"obj": "contact", "external_id": "c81"})["markhub_id"] == jane["id"]


def test_F8b_company_reimport_with_id_column_duplicates(db):
    imp("company", [{"Company name": "Acme", "Company domain name": "acme.example"}])
    imp("company", [{"Company ID": "801", "Company name": "Acme", "Company domain name": "acme.example"}])
    n = run(db.crm_companies.count_documents({"domain": "acme.example"}))
    assert n == 1, f"{n} company records for acme.example"


def test_F8c_company_rename_duplicates_deal_and_splits_history(db):
    imp("deal", [deal("Initech pilot", "Initech", amount="$50,000")], full_list=True)
    imp("deal", [deal("Initech pilot", "Initech Software", amount="$60,000")], full_list=True)
    live = find(db, "crm_deals", {"name": "Initech pilot", "in_source": {"$ne": False}})
    allr = find(db, "crm_deals", {"name": "Initech pilot"})
    assert len(allr) == 1, f"{len(allr)} deal records ({len(live)} live): rename of the company changed the deal match_key; amount change lost as 'removed'+'created'"


def test_F8d_row_order_swaps_identical_key_deals(db):
    a = deal("Acme renewal", "Acme", amount="$10,000")
    b = deal("Acme renewal", "Acme", amount="$90,000")
    imp("deal", [a, b])
    imp("deal", [b, a])
    ev = find(db, "crm_deal_events", {"kind": {"$in": ["amount_up", "amount_down", "up", "down"]}})
    ev = ev or find(db, "crm_deal_events", {"field": "amount"})
    assert not ev, f"re-ordering the same export produced {len(ev)} fake amount movements"


def test_F8e_markhub_created_deal_never_matches_digiprise_twin(db):
    imp("company", [{"Company ID": "805", "Company name": "Acme", "Company domain name": "acme.example"}])
    n = cm.normalise_deal({"name": "Acme new", "company_name": "Acme", "stage_raw": "Qualified", "created_date": crm._today()})
    n.update({"id": "mh1", "match_key": "markhub:x", "source": "markhub", "in_source": True})
    run(database.db.crm_deals.insert_one(dict(n)))
    imp("deal", [deal("Acme new", "Acme", created=cm.parse_date(crm._today()) and __import__('datetime').date.today().strftime("%b %-d, %Y"))])
    assert run(database.db.crm_deals.count_documents({"name": "Acme new"})) == 1, "MarkHub-created deal and its Digiprise copy are two deals"


# --- F9 links are not editable / not sticky ----------------------------------------------------------------------

def test_F9_manual_link_fix_overwritten_by_relink(db):
    _ibm(db)
    real = one(db, "crm_companies", {"external_id": "301"})
    d = one(db, "crm_deals", {"name": "IBX archive swap"})
    run(db.crm_deals.update_one({"id": d["id"]}, {"$set": {"company_id": real["id"]}}))  # what a 'fix link' tool would do
    run(crm.relink())
    assert one(db, "crm_deals", {"id": d["id"]})["company_id"] == real["id"], "relink silently reverts a manual company link"


# --- F10 in-file company duplicates overwrite instead of fill blanks ---------------------------------------------

def test_F10_same_domain_second_row_overwrites(db):
    imp("company", [{"Company name": "Acme Holdings Inc.", "Company domain name": "acme.example", "Company owner": "Pat Rep", "Industry": "Banking"},
                    {"Company name": "Acme Holdings", "Company domain name": "acme.example", "Company owner": "Hans Rep", "Industry": "Insurance"}])
    c = one(db, "crm_companies", {"domain": "acme.example"})
    assert (c["owner"], c["industry"]) == ("Pat Rep", "Banking"), f"later row overwrote: {(c['owner'], c['industry'])} (code comment says 'later rows only fill blanks')"
    assert run(db.crm_companies.count_documents({})) == 1


def test_F2_deal_link_only(db):
    imp("company", [
        {"Company ID": "201", "Company name": "Apex Group Ltd", "Company domain name": "apexgroup.example", "associateddeals": "3"},
        {"Company ID": "202", "Company name": "Apex Inc.", "Company domain name": "apex.example"},
    ])
    imp("deal", [deal("Apex Inc retirement", "Apex Inc.")])
    d = one(db, "crm_deals", {"name": "Apex Inc retirement"})
    got = one(db, "crm_companies", {"id": d["company_id"]})["name"]
    assert got == "Apex Inc.", f"deal for 'Apex Inc.' linked to {got!r}"


def test_CONTROL_happy_path(db):
    imp("company", [{"Company ID": "1", "Company name": "Acme", "Company domain name": "acme.example"}])
    imp("contact", [{"Contact ID": "c1", "Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme"}])
    imp("deal", [deal("Acme ok", "Acme", **{"Associated Company ID": "1", "Contact Email": "jane@acme.example"})])
    d = one(db, "crm_deals", {"name": "Acme ok"}); co = one(db, "crm_companies", {"external_id": "1"})
    assert d["company_id"] == co["id"] and d["contact_ids"] == [one(db, "crm_contacts", {"email": "jane@acme.example"})["id"]]


# --- F11 Digiprise API-shaped field names (future live connection) ----------------------------------------------

def test_F11a_api_company_domain_and_owner_unmapped():
    m = cm.build_mapping("company", ["companyId", "companyName", "domainName", "industry", "city", "phone", "ownerUserId"])
    assert m.get("domainName") == "domain_raw" and m.get("ownerUserId"), f"Digiprise API company fields unmapped: {m}"


def test_F11b_api_deal_pipeline_stage_contacts_unmapped():
    m = cm.build_mapping("deal", ["dealId", "dealName", "pipelineId", "stageId", "ownerId", "amount", "companyId", "contactIds", "leadSourceId"])
    missing = [h for h in ("pipelineId", "stageId", "ownerId", "contactIds", "leadSourceId") if not m.get(h)]
    assert not missing, f"unmapped Digiprise deal fields {missing}; mapping={m}"


def test_F11c_api_contact_company_id_unmapped():
    m = cm.build_mapping("contact", ["contactId", "firstName", "lastName", "email", "companyId", "contactStatusId", "contactSourceId", "ownerUserId"])
    assert m.get("companyId"), f"contact->company association from Digiprise is dropped: {m}"


# --- F12 names that strip to an empty company_key ----------------------------------------------------------------

def test_F12_company_named_only_legal_words_orphans_deal(db):
    imp("deal", [deal("Group deal", "The Group Co.")])
    d = one(db, "crm_deals", {"name": "Group deal"})
    assert d.get("company_id"), f"company_key({'The Group Co.'!r}) == {cm.company_key('The Group Co.')!r}: deal orphaned, no placeholder"


# --- F13 switching from CSV to the API --------------------------------------------------------------------------

def test_F13_csv_to_api_switch_duplicates_deals(db):
    imp("deal", [deal("Acme retire", "Acme", created="Mar 3, 2026")])
    imp("deal", [{**deal("Acme retire", "Acme", created="Mar 3, 2026"), "Deal ID": "D-9001"}])
    n = run(db.crm_deals.count_documents({"name": "Acme retire"}))
    assert n == 1, f"{n} deals: the CSV copy (mk:) and the ID-bearing record (dp:D-9001) never reconcile"
    d = one(db, "crm_deals", {"name": "Acme retire"})
    ext = one(db, "crm_external_ids", {"obj": "deal", "external_id": "D-9001"})
    assert ext["markhub_id"] == d["id"] and ext["claimed_by"] == "import" and d["origin"] == "digiprise_csv"



# --- More of the same rules ------------------------------------------------------------------------------------------

def test_claim_by_api_rows_and_webhook_shapes(db):
    """API field names (camelCase) claim records first imported from a CSV without IDs; nothing is duplicated."""
    imp("company", [{"Company name": "Umbrella Pharma", "Company domain name": "umbrella.example", "Country/Region": "United States"}])
    imp("contact", [{"Name": "Uma Lead", "Email": "uma@umbrella.example", "Company name": "Umbrella Pharma"}])
    run(crm.ingest("company", [{"companyId": "9101", "companyName": "Umbrella Pharma", "domainName": "umbrella.example", "ownerUserId": "77"}], source="api"))
    run(crm.ingest("contact", [{"contactId": "9201", "firstName": "Uma", "lastName": "Lead", "email": "uma@umbrella.example", "companyId": "9101"}],
                   source="api"))
    assert run(db.crm_companies.count_documents({})) == 1 and run(db.crm_contacts.count_documents({})) == 1
    co = one(db, "crm_companies", {"domain": "umbrella.example"})
    assert co["external_id"] == "9101" and co["owner_user_id"] == "77" and co["origin"] == "digiprise_csv"
    assert one(db, "crm_external_ids", {"obj": "company", "external_id": "9101"})["claimed_by"] == "sync"
    uma = one(db, "crm_contacts", {"email": "uma@umbrella.example"})
    assert uma["company_id"] == co["id"] and uma["company_link"]["origin"] == "digiprise"
    assert run(crm_links.resolve_external("contact", "9201")) == uma["id"]


def test_deal_contact_ids_association_wins(db):
    imp("company", [{"Company ID": "11", "Company name": "Acme", "Company domain name": "acme.example"}])
    imp("contact", [{"Contact ID": "c11", "Name": "Jane Buyer", "Email": "jane@acme.example"},
                    {"Contact ID": "c12", "Name": "Raj Kumaran", "Email": "raj@acme.example"}])
    imp("deal", [deal("Acme by ids", "Acme", **{"Associated Company ID": "11", "Associated Contact IDs": "c12;c11"})])
    d = one(db, "crm_deals", {"name": "Acme by ids"})
    ids = {one(db, "crm_contacts", {"external_id": x})["id"] for x in ("c11", "c12")}
    assert set(d["contact_ids"]) == ids and d["primary_contact_id"] in ids
    rows = find(db, "crm_links", {"from.id": d["id"]})
    assert {r["origin"] for r in rows} == {"digiprise"} and {r["kind"] for r in rows} == {"deal_account", "deal_contact"}


def test_names_never_key_to_empty_and_suffixes_only_at_the_end():
    assert cm.company_key("Group Holdings") == "group holdings"
    assert cm.company_key("The Limited") == "limited"
    assert cm.company_key("Acme Pvt. Ltd.") == "acme"
    assert cm.company_key("Ltd Products Inc") == "ltd products"
    assert cm.name_key("山田 太郎") == "山田 太郎"
    assert cm.domain_of("gov.au") is None and cm.domain_of("someone@dept.gov.uk") == "dept.gov.uk"


def test_relink_twice_changes_nothing(db):
    _people(db)
    imp("deal", [deal("Acme pair", "Acme", **{"Associated Contact": "Jane Buyer / raj kumaran"})])
    before = sorted(r["id"] for r in find(db, "crm_links", {}))
    plan = run(crm_links.plan_links())
    assert plan.size() == 0, (plan.link_new, plan.link_set, plan.link_del, dict(plan.sets))
    run(crm.relink())
    assert sorted(r["id"] for r in find(db, "crm_links", {})) == before


def test_ambiguous_name_goes_to_review_not_to_a_guess(db):
    imp("company", [{"Company name": "Twin Co", "Country/Region": "United States"}, {"Company name": "Twin Co", "Country/Region": "France"}])
    imp("deal", [deal("Twin deal", "Twin Co", **{"Deal Region": ""})])
    d = one(db, "crm_deals", {"name": "Twin deal"})
    acc = one(db, "crm_companies", {"id": d["company_id"]})
    assert acc["placeholder"] is True  # parked, visible in the queue
    sugg = find(db, "crm_links", {"from.id": d["id"], "status": "suggested"})
    assert len(sugg) == 2 and all(s["origin"] == "auto" for s in sugg)


def test_placeholder_merges_and_alias_is_remembered(db):
    imp("deal", [deal("Alias deal", "Globexa Intl")])
    imp("company", [{"Company ID": "g1", "Company name": "Globexa Corporation", "Company domain name": "globexa.example"}])
    imp("contact", [{"Contact ID": "gc1", "Name": "Gil Buyer", "Email": "gil@globexa.example"}])
    imp("deal", [deal("Alias deal", "Globexa Intl", **{"Contact Email": "gil@globexa.example"})])
    d = one(db, "crm_deals", {"name": "Alias deal"})
    real = one(db, "crm_companies", {"external_id": "g1"})
    assert d["company_id"] == real["id"] and "Globexa Intl" in (real.get("aliases") or [])
    assert not find(db, "crm_companies", {"placeholder": True})
    imp("deal", [deal("Second alias deal", "Globexa Intl", created="Apr 1, 2026")])  # the alias now links by name
    assert one(db, "crm_deals", {"name": "Second alias deal"})["company_id"] == real["id"]
