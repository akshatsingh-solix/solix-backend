"""Digiprise connection contract (build spec §6), against a fake Digiprise API and webhook.

The CSV copy is imported first; then the same records arrive through the API, the webhook, or come back as the echo of
MarkHub's own pushes. Paging, cursors, 429 with Retry-After, 5xx, webhook retries, create echoes, the CSV-then-API claim
through shadow mode, and two edits in the same minute. All names, domains and IDs are invented."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import hashlib
import hmac
import json
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

import cache
import crm
import crm_push
import crm_sync
import ops

_loop = asyncio.new_event_loop()
TODAY = date.today().isoformat()


def run(c):
    return _loop.run_until_complete(c)


CSV_COMPANIES = [{"Company name": "Acme Holdings Inc.", "Company domain name": "acme.example", "Company owner": "Pat Rep", "Country/Region": "United States"},
                 {"Company name": "Globex", "Company domain name": "globex.example", "Country/Region": "UK"}]
CSV_CONTACTS = [{"Name": "Jane Buyer", "Email": "jane@acme.example", "Company name": "Acme Holdings"}]  # an export without IDs
CSV_DEALS = [{"Deal Name": "Acme archive", "Associated Company": "Acme Holdings", "Deal Stage": "Qualified", "Total Amount": "$120,000",
              "CreatedDate": "Jan 5, 2026", "Close Date": "Mar 1, 2027", "Deal Owner": "Pat Rep", "Product(s)": "Solix EAI"},
             {"Deal Name": "Globex AI", "Associated Company": "Globex", "Deal Stage": "Closed Won", "Total Amount": "$80,000",
              "CreatedDate": "Feb 5, 2025", "Close Date": "Jun 1, 2025", "Deal Owner": "Pat Rep", "Product(s)": "Solix EAI"}]

# The same records as an API would send them. A: names CSV aliases already know. B: Digiprise's own API names.
API_A = {
    "company": [{"id": 501, "name": "Acme Holdings Inc.", "domain": "acme.example", "owner": "Pat Rep"},
                {"id": 502, "name": "Globex", "domain": "globex.example"}],
    "contact": [{"id": 901, "name": "Jane Buyer", "email": "jane@acme.example", "company": "Acme Holdings"}],
    "deal": [{"id": 7001, "dealname": "Acme archive", "company": "Acme Holdings", "stage": "Qualified", "amount": 120000,
              "createdate": "2026-01-05", "closedate": "2027-03-01", "owner": "Pat Rep", "company_id": 501, "updated_at": "2026-12-01T09:00:00Z"},
             {"id": 7002, "dealname": "Globex AI", "company": "Globex", "stage": "Closed Won", "amount": 80000,
              "createdate": "2025-02-05", "closedate": "2025-06-01", "owner": "Pat Rep", "company_id": 502, "updated_at": "2026-12-01T09:00:00Z"}],
}
API_B = {
    "company": [{"companyId": 501, "companyName": "Acme Holdings Inc.", "domainName": "acme.example", "ownerUserId": "PREP", "city": "Austin"}],
    "contact": [{"contactId": 901, "firstName": "Jane", "lastName": "Buyer", "email": "jane@acme.example", "companyName": "Acme Holdings", "contactOwner": "PREP"}],
    "deal": [{"dealId": 7001, "opportunityName": "Acme archive", "accountId": 501, "pipelineId": 7, "stageId": 42, "amount": 120000,
              "closeDate": "2027-03-01", "createdDate": "2026-01-05", "opportunityOwner": "PREP", "probability": 25, "modifiedDate": "2026-12-02T10:00:00Z"}],
}
OBJ = {"deals": "deal", "companies": "company", "contacts": "contact"}
ID = {"deal": "dealId", "company": "companyId", "contact": "contactId"}


class FakeDigiprise:
    """Pages (page/limit or cursor), the updated-since filter, scripted failures (429 with Retry-After, 5xx, 400),
    creates that return the new ID and echo the record on the next pull, updates, anonymise and events."""

    def __init__(self, data=None, page_style="page"):
        self.data = {k: [dict(r) for r in v] for k, v in (data or {}).items()}
        self.page_style = page_style
        self.calls, self.writes, self.fail = [], [], []
        self.next_id = 7100

    def handler(self, req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        params = dict(req.url.params)
        body = json.loads(req.content or b"null") if req.method != "GET" else None
        self.calls.append((req.method, req.url.path, params, body, dict(req.headers)))
        if self.fail:
            status, hdrs = self.fail.pop(0)
            return httpx.Response(status, headers=hdrs, json={"error": "scripted"})
        if req.method == "GET":
            obj = OBJ.get(parts[0])
            recs = self.data.get(obj, [])
            since = params.get("updated_since")
            if since:
                recs = [r for r in recs if (r.get("modifiedDate") or r.get("updated_at") or "9") >= since]
            size = int(params.get("limit", 200))
            if self.page_style == "cursor":
                start = int(params.get("cursor") or 0)
                page = recs[start:start + size]
                nxt = str(start + size) if start + size < len(recs) else None
                return httpx.Response(200, json={"data": page, "next_cursor": nxt})
            p = int(params.get("page", 1))
            return httpx.Response(200, json={"data": recs[(p - 1) * size: p * size]})
        obj = OBJ.get(parts[0])
        self.writes.append((req.method, req.url.path, body, req.headers.get("Idempotency-Key")))
        if req.method == "POST" and len(parts) == 1 and obj:
            self.next_id += 1
            echo = {**body, ID[obj]: self.next_id, "createdDate": TODAY, "modifiedDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            self.data.setdefault(obj, []).append(echo)
            return httpx.Response(201, json={ID[obj]: self.next_id})
        return httpx.Response(200, json={"ok": True})


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


@pytest.fixture()
def db(app, monkeypatch):
    client, db = app
    for c in ("crm_deals", "crm_companies", "crm_contacts", "crm_deal_events", "crm_webhook_events", "ops_outbox", "crm_external_ids", "crm_links",
              "crm_sync_shadow", "crm_sync_conflicts", "crm_owner_map", "crm_pipelines", "leads"):
        run(db[c].delete_many({}))
    run(db.settings.delete_many({"key": {"$in": ["digiprise_connection", "integrations", "digiprise_maps"]}}))
    run(db.settings.update_one({"key": "team"}, {"$set": {"members": [{"name": "Pat Rep", "email": "pat.rep@example.com"}]}}, upsert=True))
    cache.clear()
    run(crm.ensure_indexes())
    for obj, rows in (("company", CSV_COMPANIES), ("contact", CSV_CONTACTS), ("deal", CSV_DEALS)):
        run(crm.ingest(obj, rows, source="csv", relink_after=False))
    run(crm.relink())
    waits = []

    async def no_sleep(s):
        waits.append(s)
    monkeypatch.setattr(crm_sync, "_sleep", no_sleep)
    return client, db, waits


def connect(db, monkeypatch, fake, **cfg):
    real = httpx.AsyncClient
    monkeypatch.setattr(crm_sync.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(fake.handler)))
    cfg = {"mode": "pull", "base_url": "https://dp.example", **cfg}
    run(db.settings.update_one({"key": "digiprise_connection"}, {"$set": cfg}, upsert=True))
    cache.bump("crm")
    return fake


def counts(db):
    return {c: run(db[c].count_documents({})) for c in ("crm_deals", "crm_companies", "crm_contacts")}


def state(db):
    return run(db.settings.find_one({"key": "digiprise_connection"})).get("state") or {}


def deliver_all():
    """Run the outbox until nothing is due (ops.process_outbox, the path the ops loop takes)."""
    for _ in range(10):
        c = run(ops.process_outbox())
        if not any(c.values()):
            return
        run(asyncio.sleep(0))


# --- 1. CSV first, then the API: no duplicates -------------------------------------------------------------------------

def test_1_api_after_csv_does_not_duplicate(db, monkeypatch):
    client, d, _ = db
    before = counts(d)
    connect(d, monkeypatch, FakeDigiprise(API_A))
    out = run(crm_sync.sync())
    assert counts(d) == before, out
    assert out["deal"]["claimed"] == 2 and out["company"]["claimed"] == 2 and out["contact"]["claimed"] == 1
    ext = run(d.crm_external_ids.find_one({"obj": "deal", "external_id": "7001"}))
    assert ext["claimed_by"] == "sync" and run(d.crm_deals.find_one({"id": ext["markhub_id"]}))["name"] == "Acme archive"
    run(crm_sync.sync())  # again: still no copies
    assert counts(d) == before


# --- 2. Digiprise's own field names and IDs ------------------------------------------------------------------------------

def test_2_digiprise_native_field_names_and_maps(db, monkeypatch):
    client, d, _ = db
    connect(d, monkeypatch, FakeDigiprise(API_B))
    out = run(crm_sync.sync())
    deal = run(d.crm_deals.find_one({"external_id": "7001"}, {"_id": 0}))
    comp = run(d.crm_companies.find_one({"external_id": "501"}, {"_id": 0}))
    assert deal and deal["name"] == "Acme archive" and deal["stage"] == "qualified"  # unmapped stage ID: the stored stage stays
    assert deal["owner"] == "Pat Rep" and deal["owner_user_id"] == "PREP"  # unmapped owner ID: the stored owner stays
    assert comp and comp["domain"] == "acme.example" and comp["owner_user_id"] == "PREP"
    assert out["deal"].get("unmapped_stages") == 1 and out["deal"].get("unmapped_owners") == 1
    assert "7:42" in state(d)["unmapped"]["stages"] and "PREP" in state(d)["unmapped"]["owners"]
    # The owner maps the stage and the owner; the next pull reads them.
    r = client.put("/api/admin/crm/connection/maps", json={"owners": [{"user_id": "PREP", "email": "pat.rep@example.com"}],
                                                          "stages": [{"pipeline": "commercial", "stage": "presentation", "digiprise_stage_id": "42"}]})
    assert r.status_code == 200, r.text
    assert any(o["user_id"] == "PREP" and o["email"] == "pat.rep@example.com" for o in r.json()["owners"])
    run(crm_sync.sync(full=True))
    deal = run(d.crm_deals.find_one({"external_id": "7001"}, {"_id": 0}))
    contact = run(d.crm_contacts.find_one({"external_id": "901"}, {"_id": 0}))
    assert deal["stage"] == "presentation" and deal["pipeline_key"] == "commercial" and deal["owner"] == "Pat Rep"
    assert contact["owner"] == "Pat Rep" and contact["name"] == "Jane Buyer"
    assert counts(d) == {"crm_deals": 2, "crm_companies": 2, "crm_contacts": 1}


def test_owner_map_is_seeded_from_the_exports(db, monkeypatch):
    client, d, _ = db
    run(crm.ingest("company", [{"Company name": "Initech", "Company domain name": "initech.example", "Company owner": "Pat Rep", "Owner User Id": "U77"}],
                   source="csv"))
    assert run(crm_sync.seed_owner_map()) >= 1
    e = run(d.crm_owner_map.find_one({"key": "u77"}, {"_id": 0}))
    assert e["name"] == "Pat Rep" and e["email"] == "pat.rep@example.com" and e["source"] == "csv"
    client.put("/api/admin/crm/connection/maps", json={"owners": [{"user_id": "U77", "email": "mia@example.com"}]})
    run(crm_sync.seed_owner_map())  # a person's entry is never overwritten
    assert run(d.crm_owner_map.find_one({"key": "u77"}))["email"] == "mia@example.com"


# --- 3. Page cap: honest partial, resumable cursor, Digiprise watermark --------------------------------------------------

def test_3_page_cap_is_partial_and_resumes_from_the_cursor(db, monkeypatch):
    client, d, _ = db
    many = {"deal": [{"id": 8000 + i, "dealname": f"D{i}", "company": "Globex", "stage": "Qualified", "createdate": "2026-01-01",
                      "modifiedDate": f"2026-11-{10 + i:02d}T08:00:00Z"} for i in range(10)]}
    fake = connect(d, monkeypatch, FakeDigiprise(many), page_size=2, max_pages=2, objects=["deal"])
    out = run(crm_sync.sync())
    got = lambda: run(d.crm_deals.count_documents({"external_id": {"$regex": "^80"}}))  # noqa: E731
    st = state(d)
    assert got() == 4 and out["partial"] and out["deal"]["partial"]
    assert st["last_sync"]["ok"] is False and st["last_sync"]["partial"] is True
    assert not (st.get("watermark") or {}).get("deal") and st["cursor"]["deal"]["page"] == 3
    run(crm_sync.sync())
    run(crm_sync.sync())
    st = state(d)
    assert got() == 10 and st["last_sync"]["ok"] is True and not (st.get("cursor") or {}).get("deal")
    assert st["watermark"]["deal"] == "2026-11-19T08:00:00"  # Digiprise's newest change, not MarkHub's clock
    fake.calls.clear()
    run(crm_sync.sync())
    assert fake.calls[0][2]["updated_since"] == "2026-11-19T08:00:00"
    assert run(d.crm_deals.count_documents({})) == 12


def test_cursor_paging(db, monkeypatch):
    client, d, _ = db
    many = {"contact": [{"id": 950 + i, "name": f"Person {i}", "email": f"p{i}@globex.example"} for i in range(5)]}
    connect(d, monkeypatch, FakeDigiprise(many, page_style="cursor"), page_style="cursor", page_size=2, objects=["contact"])
    out = run(crm_sync.sync())
    assert out["contact"]["complete"] and out["contact"]["pages"] == 3
    assert run(d.crm_contacts.count_documents({"external_id": {"$regex": "^95"}})) == 5


# --- 4. 429 and 5xx: backoff that honours Retry-After ----------------------------------------------------------------------

def test_4_rate_limit_and_server_errors_are_retried(db, monkeypatch):
    client, d, waits = db
    fake = connect(d, monkeypatch, FakeDigiprise(API_A), objects=["deal"])
    fake.fail = [(429, {"Retry-After": "7"}), (503, {})]
    out = run(crm_sync.sync())
    assert out["deal"]["complete"] and not out["deal"].get("error")
    assert waits[0] == 7 and len(waits) == 2
    # Still failing after every retry: the run stops, says so, and the next run starts where it was.
    fake.fail = [(429, {"Retry-After": "1"})] * 10
    out = run(crm_sync.sync(full=True))
    assert out["deal"]["error"] and out["partial"] and state(d)["last_sync"]["ok"] is False


# --- 5. Webhook: retries after a failed ingest are not lost; CSV deals are claimed ------------------------------------------

def _hook(db):
    run(db.settings.update_one({"key": "digiprise_connection"}, {"$set": {"mode": "pull", "webhook_enabled": True,
                                                                         "webhook_secret_enc": crm_sync._encrypt("s3cret")}}, upsert=True))


def test_5_webhook_retry_after_failed_ingest_is_not_dropped(db, monkeypatch):
    client, d, _ = db
    _hook(d)
    body = json.dumps({"event_id": "ev-1", "object": "deal", "event": "deal.updated",
                       "data": {"id": 7001, "dealname": "Acme archive", "company": "Acme Holdings", "stage": "Pricing negotiation", "createdate": "2026-01-05"}}).encode()
    real = crm.ingest

    async def boom(*a, **k):
        raise RuntimeError("database blip")
    monkeypatch.setattr(crm, "ingest", boom)
    r0 = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"})
    assert r0.status_code == 503
    assert run(d.crm_webhook_events.find_one({"key": "ev-1"}))["status"] == "failed"
    monkeypatch.setattr(crm, "ingest", real)
    r = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"})
    assert r.status_code == 200 and r.json()["duplicates"] == 0
    assert run(d.crm_deals.find_one({"name": "Acme archive"}))["stage"] == "pricing"
    assert client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"}).json()["duplicates"] == 1


def test_6_webhook_for_a_csv_deal_claims_it(db, monkeypatch):
    client, d, _ = db
    _hook(d)
    n0 = run(d.crm_deals.count_documents({}))
    body = json.dumps({"event_id": "ev-2", "object": "deal", "event": "deal.updated",
                       "data": {"id": 7001, "dealname": "Acme archive", "company": "Acme Holdings", "stage": "Pricing negotiation", "createdate": "2026-01-05"}}).encode()
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    r = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-Digiprise-Signature": sig})
    assert r.status_code == 200 and r.json()["deal"]["claimed"] == 1
    assert run(d.crm_deals.count_documents({})) == n0


def test_webhook_delete_resolves_through_the_id_map(db, monkeypatch):
    client, d, _ = db
    connect(d, monkeypatch, FakeDigiprise(API_A))
    run(crm_sync.sync())  # claims the CSV records
    _hook(d)
    body = json.dumps([{"event_id": "del-1", "object": "contact", "event": "contact.deleted", "data": {"id": 901}},
                       {"event_id": "del-2", "object": "deal", "event": "deal.deleted", "data": {"id": 7001}}]).encode()
    r = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"})
    assert r.status_code == 200 and r.json()["deleted"] == 2
    assert run(d.crm_contacts.find_one({"email": "jane@acme.example"}))["in_source"] is False
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}))
    assert deal["in_source"] is False and run(d.crm_deal_events.find_one({"deal_id": deal["id"], "kind": "removed"}))


def test_webhook_relinks_only_the_touched_records(db, monkeypatch):
    client, d, _ = db
    _hook(d)
    calls = {"all": 0, "some": []}
    import crm_links
    real_all, real_some = crm_links.link_all, crm_links.link_some

    async def link_all(*a, **k):
        calls["all"] += 1
        return await real_all(*a, **k)

    async def link_some(deal_ids=(), contact_ids=()):
        calls["some"].append((list(deal_ids), list(contact_ids)))
        return await real_some(deal_ids, contact_ids)
    monkeypatch.setattr(crm_links, "link_all", link_all)
    monkeypatch.setattr(crm_links, "link_some", link_some)
    body = json.dumps({"event_id": "ev-3", "object": "deal", "event": "deal.updated",
                       "data": {"id": 7002, "dealname": "Globex AI", "company": "Globex", "stage": "Closed Won", "createdate": "2025-02-05"}}).encode()
    assert client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"}).status_code == 200
    globex = run(d.crm_deals.find_one({"name": "Globex AI"}))["id"]
    assert calls["all"] == 0 and calls["some"] == [([globex], [])]


def test_webhook_off_and_shadow(db, monkeypatch):
    client, d, _ = db
    body = json.dumps({"event_id": "ev-9", "object": "deal", "data": {"id": 7009, "dealname": "Shadow deal", "stage": "Qualified"}}).encode()
    run(d.settings.update_one({"key": "digiprise_connection"}, {"$set": {"mode": "off", "webhook_enabled": True,
                                                                        "webhook_secret_enc": crm_sync._encrypt("s3cret")}}, upsert=True))
    assert client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"}).status_code == 503
    run(d.settings.update_one({"key": "digiprise_connection"}, {"$set": {"mode": "shadow"}}))
    r = client.post("/api/integrations/digiprise/webhook", content=body, headers={"X-MarkHub-Key": "s3cret"})
    assert r.status_code == 200 and r.json()["shadow"] and not run(d.crm_deals.find_one({"name": "Shadow deal"}))


# --- Shadow mode, the report, the claim (the first-connect runbook) ----------------------------------------------------------

def test_shadow_report_then_claim_then_pull(db, monkeypatch):
    client, d, _ = db
    api = {**API_A, "deal": API_A["deal"] + [{"id": 7050, "dealname": "Only in Digiprise", "company": "Globex", "stage": "Qualified",
                                                 "createdate": "2026-03-01"}]}
    api["deal"][1] = {**api["deal"][1], "amount": 95000}  # a field conflict
    connect(d, monkeypatch, FakeDigiprise(api), mode="shadow")
    run(d.crm_contacts.insert_one({"id": "mh-only", "name": "Made in MarkHub", "email": "new@globex.example", "origin": "markhub"}))
    before = counts(d)
    r = client.post("/api/admin/crm/connection/sync", json={})
    assert r.status_code == 202 and r.json()["queued"]
    run(crm_sync.run_queued())
    assert counts(d) == before and not run(d.crm_external_ids.count_documents({}))  # shadow writes nothing
    rep = client.get("/api/admin/crm/connection/reconcile").json()
    c = rep["run"]["counts"]
    assert rep["run"]["complete"]
    assert c["deal"]["claim"] == 2 and c["deal"]["new"] == 1 and c["deal"]["conflicts"] == 1
    assert c["company"]["claim"] == 2 and c["contact"]["claim"] == 1 and c["contact"]["markhub_only"] == 1
    conflict = client.get("/api/admin/crm/connection/reconcile", params={"status": "conflicts"}).json()["rows"][0]
    assert conflict["conflicts"][0]["field"] == "amount" and conflict["conflicts"][0]["digiprise"] == 95000
    # Claim: the Digiprise IDs go onto the CSV records.
    r = client.post("/api/admin/crm/connection/claim", json={})
    assert r.status_code == 202 and r.json()["counts"]["deal_claimed"] == 2
    acme = run(d.crm_deals.find_one({"name": "Acme archive"}))
    assert acme["external_id"] == "7001" and run(d.crm_external_ids.find_one({"external_id": "7001"}))["claimed_by"] == "sync"
    # Then pull: updates, one new deal, no copies.
    client.put("/api/admin/crm/connection", json={"mode": "pull"})
    out = run(crm_sync.sync())
    assert out["deal"]["added"] == 1 and out["deal"].get("claimed", 0) == 0
    assert counts(d)["crm_deals"] == before["crm_deals"] + 1 and counts(d)["crm_companies"] == before["crm_companies"]


# --- Push (two_way): the outbox, idempotency, echoes, dead letters ---------------------------------------------------------

def _two_way(client, d, monkeypatch, fake):
    connect(d, monkeypatch, fake)
    run(crm_sync.sync())  # claim the CSV records through the pull
    r = client.put("/api/admin/crm/connection", json={"mode": "two_way"})
    assert r.status_code == 200 and r.json()["mode"] == "two_way"


def test_7_two_edits_in_the_same_minute_are_two_pushes_with_the_digiprise_id(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    assert client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-04-01"}).status_code == 200
    assert client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-05-01"}).status_code == 200
    items = run(d.ops_outbox.find({"target": "digiprise"}, {"_id": 0}).sort("created_at", 1).to_list(None))
    assert len(items) == 2, "the second edit in the same minute was swallowed"
    v = run(d.crm_deals.find_one({"id": deal["id"]}))["version"]
    assert [i["key"] for i in items] == [f"{deal['id']}:{v - 1}", f"{deal['id']}:{v}"]
    assert all(i["payload"]["fields"] == {"close_date": i["payload"]["fields"]["close_date"]} for i in items)  # only what changed
    deliver_all()
    puts = [w for w in fake.writes if w[0] == "PUT"]
    assert [w[1] for w in puts] == ["/deals/7001", "/deals/7001"]
    assert [w[2]["closeDate"] for w in puts] == ["2027-04-01", "2027-05-01"] and puts[0][2]["dealId"] == "7001"
    assert puts[0][3] == items[0]["key"]  # Idempotency-Key
    assert run(d.ops_outbox.count_documents({"status": "sent"})) == 2


def test_8_markhub_created_deal_round_trip(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    acme = run(d.crm_companies.find_one({"domain": "acme.example"}))
    jane = run(d.crm_contacts.find_one({"email": "jane@acme.example"}))
    r = client.post("/api/admin/crm/deals", json={"name": "New Acme expansion", "company_id": acme["id"], "primary_contact_id": jane["id"],
                                                  "stage": "appointment", "amount": 50000})
    assert r.status_code == 201, r.text
    deliver_all()
    post = next(w for w in fake.writes if w[0] == "POST" and w[1] == "/deals")
    assert post[2]["opportunityName"] == "New Acme expansion" and post[2]["accountId"] == "501"
    mine = run(d.crm_deals.find_one({"name": "New Acme expansion"}))
    ext = run(d.crm_external_ids.find_one({"obj": "deal", "markhub_id": mine["id"]}))
    assert ext["claimed_by"] == "push_ack" and mine["external_id"] == ext["external_id"]
    run(crm_sync.sync(full=True))  # Digiprise echoes the new deal
    assert run(d.crm_deals.count_documents({"name": "New Acme expansion"})) == 1


def test_markhub_created_deal_echo_without_push_is_claimed(db, monkeypatch):
    client, d, _ = db
    acme = run(d.crm_companies.find_one({"domain": "acme.example"}))
    jane = run(d.crm_contacts.find_one({"email": "jane@acme.example"}))
    r = client.post("/api/admin/crm/deals", json={"name": "Acme renewal", "company_id": acme["id"], "primary_contact_id": jane["id"],
                                                  "stage": "appointment", "amount": 10000})
    assert r.status_code == 201, r.text
    connect(d, monkeypatch, FakeDigiprise({"deal": [{"id": 7200, "dealname": "Acme renewal", "company": "Acme Holdings", "stage": "Appointment scheduled",
                                                     "createdate": TODAY, "amount": 10000}]}), objects=["deal"])
    run(crm_sync.sync())
    assert run(d.crm_deals.count_documents({"name": "Acme renewal"})) == 1


def test_company_and_contact_pushes(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    run(d.crm_owner_map.insert_one({"key": "prep", "user_id": "PREP", "email": "pat.rep@example.com"}))
    cache.bump("crm")
    acme = run(d.crm_companies.find_one({"domain": "acme.example"}))
    assert client.patch(f"/api/admin/crm/companies/{acme['id']}", json={"industry": "Banking"}).status_code == 200
    r = client.post("/api/admin/crm/contacts", json={"name": "Raj Kumar", "email": "raj@acme.example", "company_id": acme["id"], "owner": "Pat Rep"})
    assert r.status_code == 201, r.text
    deliver_all()
    put = next(w for w in fake.writes if w[1] == "/companies/501")
    assert put[2] == {"industry": "Banking", "companyId": "501"}
    post = next(w for w in fake.writes if w[1] == "/contacts")
    assert post[2]["firstName"] == "Raj" and post[2]["lastName"] == "Kumar" and post[2]["companyId"] == "501" and post[2]["contactOwner"] == "PREP"
    assert run(d.crm_contacts.find_one({"email": "raj@acme.example"}))["external_id"]


def test_record_from_digiprise_without_an_id_waits_for_the_claim(db, monkeypatch):
    client, d, _ = db
    fake = connect(d, monkeypatch, FakeDigiprise(API_A), mode="two_way")
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-04-01"})
    deliver_all()
    assert run(d.ops_outbox.find_one({"target": "digiprise"}))["status"] == "held"
    assert not [w for w in fake.writes if w[0] == "POST"], "a CSV deal must never be created again in Digiprise"
    assert client.get("/api/admin/crm/connection/health").json()["outbox"]["held"] == 1
    run(crm_sync.sync())  # the pull claims it (any claim releases held pushes)
    assert run(crm_push.release_held()) == 1
    deliver_all()
    assert [w[1] for w in fake.writes] == ["/deals/7001"]


def test_push_retries_then_dead_letters_then_replays(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-04-01"})
    fake.fail = [(503, {"Retry-After": "120"})]
    run(ops.process_outbox())
    item = run(d.ops_outbox.find_one({"target": "digiprise"}))
    wait = datetime.fromisoformat(item["next_attempt_at"]) - datetime.now(timezone.utc)
    assert item["status"] == "pending" and item["attempts"] == 1 and wait > timedelta(seconds=100)
    fake.fail = [(400, {})]
    run(d.ops_outbox.update_one({"id": item["id"]}, {"$set": {"next_attempt_at": "2000-01-01"}}))
    run(ops.process_outbox())
    assert run(d.ops_outbox.find_one({"id": item["id"]}))["status"] == "dead_letter"
    dl = client.get("/api/admin/crm/connection/dead-letters").json()
    assert dl["dead_letter"] == 1 and client.get("/api/admin/crm/connection/health").json()["outbox"]["dead_letter"] == 1
    assert client.post(f"/api/admin/crm/connection/dead-letters/{item['id']}/replay").json()["replayed"] == 1
    deliver_all()
    assert run(d.ops_outbox.find_one({"id": item["id"]}))["status"] == "sent"


def test_pushes_wait_in_pull_mode_and_go_when_two_way_is_on(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-04-01"})
    client.put("/api/admin/crm/connection", json={"mode": "pull"})
    client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-06-01"})  # pull mode: nothing queued
    deliver_all()
    assert run(d.ops_outbox.find_one({"target": "digiprise"}))["status"] == "held"
    assert run(d.ops_outbox.count_documents({"target": "digiprise"})) == 1
    client.put("/api/admin/crm/connection", json={"mode": "two_way"})
    deliver_all()
    assert [w[2]["closeDate"] for w in fake.writes] == ["2027-04-01"]


# --- Conflicts: per field, to the second ------------------------------------------------------------------------------------

def test_same_minute_double_edit_last_writer_wins_to_the_second(db, monkeypatch):
    client, d, _ = db
    connect(d, monkeypatch, FakeDigiprise(API_A))
    run(crm_sync.sync())
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    assert client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"stage": "appointment"}).status_code == 200
    edit_at = run(d.crm_deals.find_one({"id": deal["id"]}))["local_edits"]["stage"]["at"]
    t = datetime.fromisoformat(edit_at)
    stamp = lambda s: (t + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    rec = {**API_A["deal"][0], "stage": "Pricing negotiation"}
    # Digiprise changed the stage 20 seconds before MarkHub did: MarkHub's edit stays.
    run(crm.ingest("deal", [{**rec, "updated_at": stamp(-20)}], source="api"))
    assert run(d.crm_deals.find_one({"id": deal["id"]}))["stage"] == "appointment"
    # Digiprise changed it again 20 seconds after MarkHub, in the same minute: Digiprise wins.
    run(crm.ingest("deal", [{**rec, "updated_at": stamp(20)}], source="api"))
    after = run(d.crm_deals.find_one({"id": deal["id"]}))
    assert after["stage"] == "pricing" and "stage" not in (after.get("local_edits") or {})
    logged = run(d.crm_sync_conflicts.find({"record_id": deal["id"]}, {"_id": 0}).sort("at", 1).to_list(None))
    assert [c["winner"] for c in logged] == ["markhub", "digiprise"] and [c["reason"] for c in logged] == ["markhub_newer", "digiprise_newer"]
    assert client.get("/api/admin/crm/connection/conflicts").json()["total"] == 2


def test_unchanged_digiprise_field_keeps_the_markhub_edit_and_ties_go_to_the_owner(db, monkeypatch):
    client, d, _ = db
    deal = run(d.crm_deals.find_one({"name": "Acme archive"}, {"_id": 0}))
    client.patch(f"/api/admin/crm/deals/{deal['id']}", json={"close_date": "2027-09-01", "next_step": "Send proposal"})
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Digiprise changed something else later; its close date is still the old one: MarkHub's close date stays, no conflict.
    run(crm.ingest("deal", [{**CSV_DEALS[0], "LastModifiedDate": later}], source="csv"))
    kept = run(d.crm_deals.find_one({"id": deal["id"]}))
    assert kept["close_date"] == "2027-09-01" and kept["next_step"] == "Send proposal"
    assert not run(d.crm_sync_conflicts.count_documents({}))
    # Both changed the close date, no Digiprise time: a tie, and Digiprise owns the close date.
    run(crm.ingest("deal", [{**CSV_DEALS[0], "Close Date": "Dec 1, 2027"}], source="csv"))
    assert run(d.crm_deals.find_one({"id": deal["id"]}))["close_date"] == "2027-12-01"
    assert run(d.crm_sync_conflicts.find_one({}))["reason"] == "owner_digiprise"


def test_account_edit_is_protected_from_an_older_export(db, monkeypatch):
    client, d, _ = db
    acme = run(d.crm_companies.find_one({"domain": "acme.example"}))
    client.patch(f"/api/admin/crm/companies/{acme['id']}", json={"industry": "Banking"})
    run(crm.ingest("company", CSV_COMPANIES[:1], source="csv"))
    assert run(d.crm_companies.find_one({"id": acme["id"]}))["industry"] == "Banking"


# --- The other touchpoints: MQLs, the Radar owner, erasure, events ------------------------------------------------------------

def test_mql_becomes_a_digiprise_contact(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    cid = run(crm_push.lead({"id": "l1", "email": "Sam@Globex.example", "name": "Sam Lee", "company": "Globex", "stage": "mql"}))
    con = run(d.crm_contacts.find_one({"id": cid}))
    assert con["lead_status"] == "MQL" and con["origin"] == "markhub" and con["company_id"] == run(d.crm_companies.find_one({"domain": "globex.example"}))["id"]
    run(crm_push.lead({"id": "l2", "email": "jane@acme.example", "stage": "sql"}))  # someone Digiprise already has: an update
    deliver_all()
    post = next(w for w in fake.writes if w[1] == "/contacts")
    assert post[2]["email"] == "sam@globex.example" and post[2]["leadStatus"] == "MQL" and post[2]["companyId"] == "502"
    assert next(w for w in fake.writes if w[1] == "/contacts/901")[2] == {"leadStatus": "SQL", "contactId": "901"}


def test_radar_owner_change_pushes_the_account_owner(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    run(d.settings.update_one({"key": "team"}, {"$push": {"members": {"name": "Mia Boss", "email": "mia.boss@example.com"}}}))
    run(d.crm_owner_map.insert_one({"key": "mboss", "user_id": "MBOSS", "email": "mia.boss@example.com"}))
    cache.clear()
    acme = run(d.crm_companies.find_one({"domain": "acme.example"}))
    assert run(crm_push.account_owner({"crm": {"company_id": acme["id"]}}, "mia.boss@example.com", "admin@example.com"))
    deliver_all()
    assert next(w for w in fake.writes if w[1] == "/companies/501")[2] == {"ownerUserId": "MBOSS", "companyId": "501"}
    assert run(d.crm_companies.find_one({"id": acme["id"]}))["local_edits"]["owner"]["from"] == "Pat Rep"


def test_erasure_anonymises_by_contact_id(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_A)
    _two_way(client, d, monkeypatch, fake)
    import compliance
    run(compliance.erase("jane@acme.example", "admin@example.com"))
    con = run(d.crm_contacts.find_one({"external_id": "901"}))
    assert con["erased"] and "email" not in con and con["name"] == "Erased contact"
    deliver_all()
    w = next(w for w in fake.writes if w[1] == "/contacts/901/anonymise")
    assert w[2] == {"contactId": "901", "anonymise": True} and "jane" not in json.dumps(w)
    run(crm_sync.sync(full=True))  # a later pull never brings the person back
    assert run(d.crm_contacts.find_one({"external_id": "901"}))["name"] == "Erased contact"


def test_lead_events_use_the_same_connection(db, monkeypatch):
    client, d, _ = db
    fake = connect(d, monkeypatch, FakeDigiprise(), mode="off", events_url="https://dp.example/events", push_events=True,
                   token_enc=crm_sync._encrypt("tok-123456789"))
    run(ops.digiprise("reply.received", {"email": "x@globex.example", "label": "interested"}, key="r1"))
    deliver_all()
    m, path, body, key = fake.writes[0]
    assert path == "/events" and body["event"] == "reply.received" and key == "r1"
    assert fake.calls[0][4]["authorization"] == "Bearer tok-123456789"


# --- One config: legacy fallbacks, the background task, health and go-live ----------------------------------------------------

def test_legacy_settings_fold_into_the_one_connection(db, monkeypatch):
    client, d, _ = db
    run(d.settings.update_one({"key": "integrations"}, {"$set": {"digiprise_url": "https://old.example/api/events", "digiprise_enabled": True}}, upsert=True))
    monkeypatch.setenv("DIGIPRISE_TOKEN", "old-token-123456")
    c = client.get("/api/admin/crm/connection").json()
    assert c["events_url"] == "https://old.example/api/events" and c["push_events"] and c["token_set"] and c["token_source"] == "environment"
    assert len(c["deprecated"]) == 2 and "token" not in c
    assert run(ops.integrations())["digiprise_url"] == "https://old.example/api/events"
    # An older screen saving the Integrations fields writes them onto the one connection.
    client.put("/api/admin/ops/integrations", json={"slack": {}, "digiprise_url": "https://new.example/events", "digiprise_enabled": False})
    c = client.get("/api/admin/crm/connection").json()
    assert c["events_url"] == "https://new.example/events" and c["push_events"] is False
    # An older config with only `enabled` is pull mode.
    run(d.settings.update_one({"key": "digiprise_connection"}, {"$unset": {"mode": ""}, "$set": {"enabled": True}}))
    assert client.get("/api/admin/crm/connection").json()["mode"] == "pull"


def test_sync_now_queues_and_the_ops_loop_never_pulls_inline(db, monkeypatch):
    client, d, _ = db
    fake = connect(d, monkeypatch, FakeDigiprise(API_A))
    assert client.post("/api/admin/crm/connection/sync", json={}).json() == {"queued": True, "started": False}
    assert not fake.calls and state(d)["queued"]["by"] == "admin@example.com"
    assert run(crm_sync.maybe_sync()) is False and not fake.calls  # only starts the background task (none in this process)
    run(crm_sync.run_queued())
    assert fake.calls and "queued" not in state(d) and "lease" not in state(d)
    run(d.settings.update_one({"key": "digiprise_connection"}, {"$set": {"mode": "off"}}))
    assert client.post("/api/admin/crm/connection/sync", json={}).status_code == 409


def test_health_and_go_live_read_the_one_config(db, monkeypatch):
    client, d, _ = db
    checks = {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}
    assert checks["digiprise_sync"]["state"] == "info"
    connect(d, monkeypatch, FakeDigiprise(API_A), page_size=1, max_pages=1, objects=["deal"])
    run(crm_sync.sync())
    h = client.get("/api/admin/crm/connection/health").json()
    assert h["mode"] == "pull" and h["partial"] and not h["ok"] and h["objects"]["deal"]["resuming"]
    checks = {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}
    assert checks["digiprise_sync"]["state"] == "warn"
    run(crm_sync.sync())
    run(crm_sync.sync())
    h = client.get("/api/admin/crm/connection/health").json()
    assert h["ok"] and h["objects"]["deal"]["watermark"] == "2026-12-01T09:00:00" and h["lag_hours"] < 1
    checks = {c["key"]: c for c in client.get("/api/admin/pipeline/readiness").json()["checks"]}
    assert checks["digiprise_sync"]["state"] == "ok"
    rows = {r["key"]: r for r in client.get("/api/admin/pipeline").json()["connectors"]}
    assert rows["digiprise_pull"]["direction"] == "in" and "behind Digiprise" in rows["digiprise_pull"]["detail"]


def test_test_fills_the_maps_from_digiprise_lists(db, monkeypatch):
    client, d, _ = db
    fake = FakeDigiprise(API_B)
    real_handler = fake.handler

    def handler(req):
        p = req.url.path
        if p == "/owners":
            return httpx.Response(200, json={"data": [{"USERID": "PREP", "name": "Pat Rep"}, {"USERID": "ZZ9", "name": "Nobody Known"}]})
        if p == "/stages":
            return httpx.Response(200, json={"data": [{"stageId": 42, "stageName": "Qualified", "pipelineId": 7},
                                                      {"stageId": 43, "stageName": "Closed Won", "pipelineId": 7}]})
        if p == "/deal-sources":
            return httpx.Response(200, json={"data": [{"sourceId": 3, "sourceName": "Webinar"}]})
        if re.fullmatch(r"/(pipelines|contact-sources|contact-statuses)", p):
            return httpx.Response(404)
        return real_handler(req)
    fake.handler = handler
    connect(d, monkeypatch, fake, token_enc=crm_sync._encrypt("tok-123456789"))
    out = client.post("/api/admin/crm/connection/test").json()
    assert out["ok"] and out["maps"]["owners"]["filled"] == 2 and out["maps"]["stages"]["filled"] == 2
    assert "opportunityName" in out["objects"]["deal"]["mapped"] and out["objects"]["deal"]["modified_field"] == "modifiedDate"
    m = client.get("/api/admin/crm/connection/maps").json()
    assert {(s["stage"], s["digiprise_stage_id"]) for s in m["stages"] if s["pipeline"] == "commercial" and s.get("digiprise_stage_id")} == {
        ("qualified", "42"), ("won", "43")}
    assert m["deal_sources"] == {"3": "Webinar"} and m["owners_without_email"] == 1
    run(crm_sync.sync())
    assert run(d.crm_deals.find_one({"external_id": "7001"}))["stage"] == "qualified"
