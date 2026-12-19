"""CRM work management, notifications and insights (build spec §5, §7, §11, §12): tasks, activities and the timeline,
the CRM inbox (dedupe, preferences, own items only) and every notification generator, signals with one-click actions,
home KPIs per persona, quota pace, forecast with weekly snapshots, the board, global search scope, the generic query
with comparison panes, Data health, and the people map built from the editable roster. All data is invented."""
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
from fastapi.testclient import TestClient

import cache
import crm
import crm_insights
import crm_metrics as mx
import crm_model as cm
import crm_work

_loop = asyncio.new_event_loop()
TODAY = date.today()
Q_START, Q_END = (date.fromisoformat(x) for x in mx.preset_period("this_quarter", TODAY.isoformat()))


def run(coro):
    return _loop.run_until_complete(coro)


def fmt(d: date) -> str:
    return d.strftime("%b %d, %Y")


def D(days):
    return fmt(TODAY - timedelta(days=days))


def deal(name, company, stage, amount, owner="Pat Rep", close=None, created=None, **kw):
    return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": created or D(30),
            "Close Date": close or fmt(Q_END), "Deal Owner": owner, "Product(s)": "Solix Enterprise Archiving", "Pipeline": "S",
            "Deal Region": "North America", "DealType": "New Business", **kw}


COMPANIES = [
    {"Company name": "Northwind Traders", "Company domain name": "northwind.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
    {"Company name": "Contoso Pharma", "Company domain name": "contoso.example", "Country/Region": "United Kingdom", "Company owner": "Zed Other"},
]
CONTACTS = [
    {"Contact ID": "w1", "Name": "Nora North", "Email": "nora@northwind.example", "Contact owner": "Pat Rep"},
    {"Contact ID": "w2", "Name": "Cara Cont", "Email": "cara@contoso.example", "Contact owner": "Zed Other"},
]
DEALS = [
    deal("Alpha won", "Northwind Traders", "Closed Won", "$100,000", close=fmt(TODAY), contact="Nora North"),
    deal("Bravo commit", "Northwind Traders", "Contract/Agreement", "$200,000", **{"Forecast category": "Committed"}),
    deal("Charlie best case", "Northwind Traders", "Pricing Negotiation", "$50,000", **{"Forecast category": "Probable"}),
    deal("Delta overdue", "Northwind Traders", "Qualified", "$30,000", close=D(10), created=D(400)),
    deal("Echo lost", "Northwind Traders", "Closed Lost", "$40,000", close=fmt(TODAY)),
    deal("Zed deal", "Contoso Pharma", "Qualified", "$70,000", owner="Zed Other"),
    deal("Legacy win", "Northwind Traders", "Closed Won", "$999", close="Mar 1, 2015", created="Jan 1, 2015"),
    deal("No stage row", "Northwind Traders", "--", "$5,000"),
]


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(crm.ensure_indexes())
    run(db.settings.update_one({"key": "team"}, {"$set": {"members": [
        {"name": "Pat Rep", "email": "pat.rep@example.com", "reports_to": "Mia Boss"}, {"name": "Mia Boss", "email": "mia.boss@example.com"},
        {"name": "Zed Other", "email": "zed.other@example.com"}]}}, upsert=True))
    cache.bump("crm")
    for obj, rows in (("company", COMPANIES), ("contact", CONTACTS), ("deal", DEALS)):
        run(crm.ingest(obj, rows, source="csv", full_list=obj == "deal"))
    q = cm.quarter_of(TODAY.isoformat())
    client.put("/api/admin/crm/quotas", json={"quotas": [{"owner_email": "pat.rep@example.com", "period": q, "amount_usd": 400000},
                                                         {"owner_email": "zed.other@example.com", "period": q, "amount_usd": 100000}]})
    cache.bump("crm")
    return client, db


_users = {}


def _user(admin, email, role, seniority=None):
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


def did(db, name):
    return run(db.crm_deals.find_one({"name": name}, {"_id": 0, "id": 1}))["id"]


# --- metrics rules -----------------------------------------------------------------------------------------------------------

def test_metric_rules_count_once_and_flag_what_is_uncertain():
    t = TODAY.isoformat()
    deals = [
        {"id": "a", "external_id": "X1", "stage_group": "won", "amount": 100, "closed_on": t, "currency_assumed": True},
        {"id": "b", "external_id": "X1", "stage_group": "won", "amount": 100, "closed_on": t},  # same Digiprise deal twice
        {"id": "c", "stage_group": "lost", "amount": 300, "closed_on": t},
        {"id": "d", "stage_group": "no_opp", "amount": 50, "closed_on": t},
        {"id": "e", "stage_group": "open", "amount": 70, "overdue": True, "weighted_amount": 7},
        {"id": "f", "stage_group": "open", "amount": 30, "weighted_amount": 3, "company_id": "ph", "lines": [{"id": "l", "confirmed": False, "value_usd": 30}]},
        {"id": "g", "stage_group": "review", "amount": 9e6},
        {"id": "h", "stage_group": "won", "amount": 5, "closed_on": "2015-01-01", "legacy": True},
    ]
    kept, excl = mx.clean(deals, mx.Options(include_legacy=False))
    assert excl == {"duplicate": 1, "no_stage": 1, "legacy": 1}
    m = mx.measure([(d, 1.0) for d in kept])
    assert m["won_amount"] == 100 and m["win_rate"] == 0.5 and m["win_rate_value"] == 0.25  # no-opp left out of win rate
    assert m["no_opp_count"] == 1 and m["open_amount"] == 30 and m["overdue_amount"] == 70
    assert mx.measure([(d, 1.0) for d in kept], mx.Options(include_overdue=True))["open_amount"] == 100
    q = mx.quality(kept, excl, {"ph"})
    assert q["included"] == 5 and q["assumed_usd"] == 1 and q["unconfirmed_lines"] == 1 and q["excluded"]["overdue"] == 1
    assert q["ambiguous_links"] == 5  # no account, or a placeholder account
    assert mx.line_parts({"id": "z", "amount": 10}, "family") == [("Unassigned", {"id": "z", "amount": 10})]
    future = {"stage_group": "won", "closed_on": "2999-01-01", "entered_stage_date": "2020-01-02"}
    assert mx.closed_on(future, t) == "2020-01-02"  # never a date in the future


def test_pace_maths():
    p = mx.pace(50, 100, "2026-10-01", "2026-12-31", "2026-11-15")
    assert p["attainment"] == 0.5 and p["status"] in ("ahead", "close") and p["needed_per_week"] > 0
    assert mx.pace(10, None, "2026-10-01", "2026-12-31", "2026-11-15")["status"] == "no_quota"


# --- people map --------------------------------------------------------------------------------------------------------------

def test_people_map_reads_the_editable_roster_and_handed_over_people_are_not_active(app):
    client, db = app
    run(db.settings.update_one({"key": "territories"}, {"$set": {"roster": [{"name": "Rory Roster", "reports_to": "Mia Boss"},
                                                                           {"name": "Hank Handed"}]}}, upsert=True))
    run(db.settings.update_one({"key": "team"}, {"$push": {"former": {"name": "Hank Handed", "email": "hank@example.com",
                                                                     "successor": {"name": "Pat Rep", "email": "pat.rep@example.com"}}}}))
    cache.bump("crm")
    people = run(crm.people_map())
    assert people[cm.name_key("Rory Roster")]["reports_to"] == "Mia Boss"
    assert people[cm.name_key("Hank Handed")]["active"] is False
    assert people[cm.name_key("Pat Rep")]["active"] is True
    assert run(crm.manager_of("Rory Roster"))["name"] == "Mia Boss"


# --- inbox ---------------------------------------------------------------------------------------------------------------------

def test_inbox_dedupe_prefs_and_own_items_only(app):
    client, db = app
    pat = _user(client, "pat.rep@example.com", "sales")
    zed = _user(client, "zed.other@example.com", "sales")
    ent = {"obj": "deal", "id": "d-1"}
    assert run(crm_work.notify("pat.rep@example.com", "no_touch", "Ping", entity=ent))
    assert not run(crm_work.notify("pat.rep@example.com", "no_touch", "Ping again", entity=ent))  # once a day per kind and record
    assert not run(crm_work.notify("pat.rep@example.com", "deal_moved", "Me", entity=ent, actor="pat.rep@example.com"))  # not for your own change
    r = pat.get("/api/admin/inbox").json()
    assert r["unread"] >= 1 and any(i["title"] == "Ping" for i in r["items"]) and r["now"]
    assert not any(i["title"] == "Ping" for i in zed.get("/api/admin/inbox").json()["items"])
    item = next(i for i in r["items"] if i["title"] == "Ping")
    assert zed.post("/api/admin/inbox/read", json={"ids": [item["id"]]}).json()["marked"] == 0  # someone else's: untouched
    assert pat.post("/api/admin/inbox/read", json={"ids": [item["id"]]}).json()["marked"] == 1
    assert pat.get("/api/admin/inbox", params={"since": r["now"]}).json()["items"] == []
    # Preferences: a kind switched off is not delivered; the digest is off by default.
    prefs = pat.get("/api/admin/inbox/prefs").json()
    assert prefs["digest"] is False and prefs["kinds"]["mention"]["on"] is True
    prefs = pat.put("/api/admin/inbox/prefs", json={"kinds": {"mention": False}, "digest": True}).json()
    assert prefs["kinds"]["mention"]["on"] is False and prefs["digest"] is True
    assert not run(crm_work.notify("pat.rep@example.com", "mention", "Muted", entity=ent))
    pat.put("/api/admin/inbox/prefs", json={"kinds": {"mention": True}, "digest": False})
    assert run(crm_work.notify("pat.rep@example.com", "mention", "Heard", entity=ent))
    assert pat.get("/api/admin/inbox/count").json()["unread"] >= 1
    assert pat.put("/api/admin/inbox/prefs", json={"kinds": {"nonsense": False}}).status_code == 422


# --- tasks and the timeline -------------------------------------------------------------------------------------------------------

def test_tasks_undo_and_timeline_with_outreach_read_through(app):
    client, db = app
    pat = _user(client, "pat.rep@example.com", "sales")
    zed = _user(client, "zed.other@example.com", "sales")
    alpha = did(db, "Alpha won")
    t = pat.post("/api/admin/crm/tasks", json={"type": "call", "title": "Call Nora", "deal_id": alpha, "due_at": TODAY.isoformat(), "priority": "high"})
    assert t.status_code == 201, t.text
    t = t.json()
    assert t["company_id"] and t["owner_email"] == "pat.rep@example.com"
    mine = pat.get("/api/admin/crm/tasks").json()
    assert mine["counts"]["today"] >= 1 and any(x["id"] == t["id"] and x["deal_name"] == "Alpha won" for x in mine["tasks"])
    assert not any(x["id"] == t["id"] for x in zed.get("/api/admin/crm/tasks").json()["tasks"])
    assert zed.patch(f"/api/admin/crm/tasks/{t['id']}", json={"status": "done"}).status_code == 404
    assert zed.post("/api/admin/crm/tasks", json={"title": "Peek", "deal_id": alpha}).status_code == 404  # not their deal
    done = pat.patch(f"/api/admin/crm/tasks/{t['id']}", json={"status": "done", "outcome": "Spoke to Nora"}).json()
    assert done["status"] == "done" and done["done_at"]
    tl = pat.get("/api/admin/crm/activities", params={"deal_id": alpha}).json()["activities"]
    assert any(a.get("task_id") == t["id"] and a["type"] == "call" for a in tl)
    pat.patch(f"/api/admin/crm/tasks/{t['id']}", json={"status": "open"})  # Undo
    tl = pat.get("/api/admin/crm/activities", params={"deal_id": alpha}).json()["activities"]
    assert not any(a.get("task_id") == t["id"] for a in tl)
    # EchoLocate emails and replies to the deal's people show on the timeline, read through.
    nora = run(db.crm_contacts.find_one({"email": "nora@northwind.example"}, {"_id": 0, "id": 1}))["id"]
    run(db.crm_deals.update_one({"id": alpha}, {"$addToSet": {"contact_ids": nora}}))
    run(db.sends.insert_one({"id": "s1", "email": "nora@northwind.example", "sent_at": "2026-01-02T10:00:00+00:00", "subject": "Archive costs",
                             "status": "sent"}))
    run(db.reply_log.insert_one({"id": "r1", "email": "nora@northwind.example", "received_at": "2026-01-03T10:00:00+00:00", "label": "interested",
                                 "text": "Tell me more"}))
    cache.bump("crm")
    tl = pat.get("/api/admin/crm/activities", params={"deal_id": alpha}).json()["activities"]
    outreach = [a for a in tl if a["source"] == "echolocate"]
    assert {a["direction"] for a in outreach} == {"in", "out"} and all(a["read_only"] for a in outreach)
    assert run(db.crm_activities.count_documents({"source": "echolocate"})) == 0  # never copied
    a = pat.post("/api/admin/crm/activities", json={"type": "meeting", "text": "Demo with @mia.boss@example.com", "deal_id": alpha, "duration_min": 45})
    assert a.status_code == 201
    assert run(db.crm_inbox.find_one({"user_email": "mia.boss@example.com", "kind": "mention"}))
    summary = pat.get("/api/admin/crm/activities/summary").json()
    assert summary["by_type"].get("meeting", 0) >= 1
    assert pat.post("/api/admin/crm/activities", json={"type": "note", "text": "Orphan"}).status_code == 422
    assert pat.delete(f"/api/admin/crm/tasks/{t['id']}").status_code == 204


def test_deal_notes_go_to_the_timeline_and_old_notes_are_copied_once(app):
    client, db = app
    bravo = did(db, "Bravo commit")
    assert client.patch(f"/api/admin/crm/deals/{bravo}", json={"note": "Legal is reviewing"}).status_code == 200
    acts = run(db.crm_activities.find({"deal_id": bravo, "type": "note"}, {"_id": 0}).to_list(10))
    assert [a["text"] for a in acts] == ["Legal is reviewing"]
    ev = run(db.crm_deal_events.find_one({"deal_id": bravo, "kind": "note"}, {"_id": 0}))
    assert ev and ev["text"] == "Legal is reviewing"  # history keeps it too
    run(db.crm_deal_events.insert_one({"id": "old-note", "deal_id": bravo, "kind": "note", "text": "From before", "at": "2026-01-01", "by": "x@example.com"}))
    assert run(crm_work.migrate_notes()) == 2
    assert run(crm_work.migrate_notes()) == 0  # once
    assert run(db.crm_activities.count_documents({"deal_id": bravo, "type": "note"})) == 2  # the new note was not copied twice


# --- notification generators -------------------------------------------------------------------------------------------------------

def test_assignment_move_and_task_notifications(app):
    client, db = app
    zed_deal = did(db, "Zed deal")
    client.patch(f"/api/admin/crm/deals/{zed_deal}", json={"owner": "Pat Rep"})
    assert run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "deal_assigned", "entity.id": zed_deal}))
    client.post(f"/api/admin/crm/deals/{zed_deal}/move", json={"stage": "presentation"})
    assert run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "deal_moved", "entity.id": zed_deal}))
    client.patch(f"/api/admin/crm/deals/{zed_deal}", json={"owner": "Zed Other"})
    # Imports bring owner changes too: the ops loop turns them into notifications.
    run(db.crm_deal_events.insert_one({"id": "imp-1", "deal_id": zed_deal, "kind": "owner_changed", "field": "owner", "source": "csv",
                                       "at": TODAY.isoformat(), "detected_at": "2999-01-01T00:00:00"}))
    run(db.crm_inbox.delete_many({"kind": "deal_assigned", "user_email": "zed.other@example.com"}))
    assert run(crm_work.events_to_inbox("2000-01-01")) >= 1
    # Tasks due today and overdue.
    run(db.crm_tasks.insert_many([{"id": "t-today", "type": "todo", "title": "Today one", "status": "open", "owner_email": "pat.rep@example.com",
                                   "due_at": TODAY.isoformat()},
                                  {"id": "t-late", "type": "todo", "title": "Late one", "status": "open", "owner_email": "pat.rep@example.com",
                                   "due_at": (TODAY - timedelta(days=3)).isoformat()}]))
    assert run(crm_work.tasks_due()) == 2
    assert run(crm_work.tasks_due()) == 0  # deduped
    kinds = {i["kind"] for i in run(db.crm_inbox.find({"user_email": "pat.rep@example.com"}, {"_id": 0}).to_list(200))}
    assert {"task_due", "task_overdue"} <= kinds


def test_import_and_sync_results_notify_admins(app):
    client, db = app
    run(db.crm_imports.insert_many([{"id": "imp-ok", "status": "done", "object": "deal", "finished_at": "2999-01-01T00:00:00", "counts": {"added": 3}},
                                    {"id": "imp-bad", "status": "failed", "object": "contact", "finished_at": "2999-01-01T00:00:00", "error": "bad file"}]))
    run(db.settings.update_one({"key": "digiprise_connection"}, {"$set": {"state.last_sync": {"at": "2999-01-01T00:00:01", "ok": False}}}, upsert=True))
    assert run(crm_work.imports_finished("2998-12-31")) == 3
    rows = run(db.crm_inbox.find({"user_email": "admin@example.com"}, {"_id": 0}).to_list(50))
    assert {"import_finished", "import_failed"} <= {r["kind"] for r in rows}
    assert run(crm_work.imports_finished("2998-12-31")) == 0


def test_weekly_quota_pace(app):
    client, db = app
    run(db.settings.update_one({"key": "crm_work"}, {"$unset": {"quota_week": ""}}, upsert=True))
    assert run(crm_work.quota_pace()) == 2
    msg = run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "quota_pace"}, {"_id": 0}))
    assert "100,000" in msg["body"] and "400,000" in msg["body"]
    assert run(crm_work.quota_pace()) == 0  # once a week


def test_digest_is_off_by_default_and_sends_when_switched_on(app, monkeypatch):
    client, db = app
    import emailer
    sent = []

    async def fake_send(**kw):
        sent.append(kw)
        return "id"
    monkeypatch.setattr(emailer, "email_provider", lambda: "smtp")
    monkeypatch.setattr(emailer, "send_email", fake_send)
    run(db.settings.update_one({"key": "crm_work"}, {"$unset": {"digest_day": ""}}, upsert=True))
    assert run(crm_work.digest()) == 0  # nobody switched it on
    run(db.users.update_one({"email": "pat.rep@example.com"}, {"$set": {"inbox_digest": True}}))
    run(db.settings.update_one({"key": "crm_work"}, {"$unset": {"digest_day": ""}}))
    run(crm_work.notify("pat.rep@example.com", "quota_pace", "Digest me", dedupe="digest-test"))
    assert run(crm_work.digest()) == 1 and sent[0]["to"] == "pat.rep@example.com"
    run(db.users.update_one({"email": "pat.rep@example.com"}, {"$unset": {"inbox_digest": ""}}))


# --- signals -----------------------------------------------------------------------------------------------------------------------

def test_signals_open_notify_stay_dismissed_and_clear(app):
    client, db = app
    pat = _user(client, "pat.rep@example.com", "sales")
    zed = _user(client, "zed.other@example.com", "sales")
    delta = did(db, "Delta overdue")
    acc = run(db.crm_deals.find_one({"id": delta}, {"_id": 0, "company_id": 1}))["company_id"]
    run(db.companies.insert_one({"id": "radar-nw", "name": "Northwind", "surge": True}))
    run(db.crm_companies.update_one({"id": acc}, {"$set": {"radar_company_id": "radar-nw"}}))
    run(db.companies.insert_one({"id": "radar-cust", "name": "Wingtip", "product_fit": [{"kind": "cross_sell", "fit": 90, "label": "eDiscovery",
                                                                                       "reasons": ["follows Email Archiving"]}]}))
    run(db.crm_companies.insert_one({"id": "acc-cust", "name": "Wingtip Toys", "is_customer": True, "radar_company_id": "radar-cust", "owner": "Pat Rep"}))
    run(db.crm_signals.delete_many({}))
    out = run(crm_work.compute_signals())
    assert out["added"] >= 3 and out["notified"] == 0  # the first run seeds quietly: nobody gets a flood on day one
    run(db.crm_signals.delete_many({"deal_id": delta}))
    out = run(crm_work.compute_signals())
    assert out["added"] >= 3 and out["notified"] >= 2
    sig = pat.get("/api/admin/crm/signals", params={"deal_id": delta}).json()["signals"]
    rules = {s["rule"] for s in sig}
    assert {"close_date_passed", "no_touch", "radar_intent"} <= rules
    for s in sig:
        assert s["action"]["type"] and s["action"]["label"]
    close = next(s for s in sig if s["rule"] == "close_date_passed")
    assert close["action"]["method"] == "PATCH" and close["action"]["body"]["close_date"]
    assert run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "close_date_passed", "entity.id": delta}))
    assert run(db.crm_inbox.find_one({"user_email": "pat.rep@example.com", "kind": "radar_signal", "entity.id": delta}))
    assert not zed.get("/api/admin/crm/signals", params={"deal_id": delta}).json()["signals"]  # scoped
    assert zed.patch(f"/api/admin/crm/signals/{close['id']}", json={"status": "dismissed"}).status_code == 404
    nt = next(s for s in sig if s["rule"] == "no_touch")
    assert pat.patch(f"/api/admin/crm/signals/{nt['id']}", json={"status": "dismissed"}).json()["status"] == "dismissed"
    run(crm_work.compute_signals())
    assert run(db.crm_signals.find_one({"id": nt["id"]}))["status"] == "dismissed"  # stays dismissed while it holds
    cross = client.get("/api/admin/crm/signals", params={"kind": "opportunity", "company_id": "acc-cust"}).json()["signals"]
    assert [x["rule"] for x in cross] == ["cross_sell"] and cross[0]["action"]["type"] == "create_deal"
    # Log a touch: the no-touch condition clears and the signal goes.
    pat.post("/api/admin/crm/activities", json={"type": "call", "text": "Checked in", "deal_id": delta})
    run(crm_work.compute_signals())
    assert not run(db.crm_signals.find_one({"key": f"no_touch:deal:{delta}"}))
    # Fix the close date: that one clears too.
    client.patch(f"/api/admin/crm/deals/{delta}", json={"close_date": (TODAY + timedelta(days=20)).isoformat()})
    run(crm_work.compute_signals())
    assert not run(db.crm_signals.find_one({"key": f"close_date_passed:deal:{delta}"}))
    client.patch(f"/api/admin/crm/deals/{delta}", json={"close_date": (TODAY - timedelta(days=10)).isoformat()})


# --- insights ------------------------------------------------------------------------------------------------------------------------

def test_rep_home_kpis_on_fixture_data(app):
    client, db = app
    pat = _user(client, "pat.rep@example.com", "sales")
    h = pat.get("/api/admin/crm/home", params={"persona": "rep"}).json()
    k = h["kpis"]
    assert k["won"]["value"] == 100000 and k["won"]["quota"] == 400000 and k["won"]["attainment"] == 0.25
    assert k["commit"]["value"] == 200000 and k["best_case"]["value"] == 50000
    assert k["win_rate"]["value"] == 0.5 and k["win_rate"]["value_based"] == round(100000 / 140000, 4)
    assert k["overdue"]["count"] == 1  # Delta: open with a past close date, left out of open pipeline
    assert h["pace"]["quota"] == 400000 and h["pace"]["needed_per_week"] is not None
    assert h["quality"]["excluded"].get("legacy") == 1 and h["quality"]["excluded"].get("no_stage") == 1
    assert "tasks" in h and "mini_board" in h and isinstance(h["deals_that_need_you"], list)
    assert all(d["owner"] == "Pat Rep" for d in h["closing_this_month"])


def test_manager_and_leader_home(app):
    client, db = app
    mia = _user(client, "mia.boss@example.com", "sales", seniority="manager")
    m = mia.get("/api/admin/crm/home", params={"persona": "manager"}).json()
    assert m["scope"] == "team"
    assert {r["owner"] for r in m["reps"]} == {"Pat Rep"}  # Zed is not on Mia's team
    pat_row = m["reps"][0]
    assert pat_row["won"] == 100000 and pat_row["quota"] == 400000 and pat_row["commit"] == 200000
    lead = client.get("/api/admin/crm/home", params={"persona": "leader"}).json()
    assert lead["bookings"]["period"]["won"] == 100000 and lead["bookings"]["period"]["quota"] == 500000
    assert lead["kpis"]["coverage"]["value"] is not None
    assert len(lead["revenue_12m"]) == 12 and lead["top_deals"] and "customer_health" in lead
    assert {r["family"] for r in lead["bookings_by_family"]}
    assert lead["movement"]["reconciles"] is True
    assert isinstance(lead["stage_conversion"], list) and lead["stage_conversion"][0]["from"]


def test_forecast_by_month_rep_and_family_with_snapshots_and_calls(app):
    client, db = app
    run(db.crm_forecast_snapshots.delete_many({}))
    assert run(crm_insights.forecast_snapshot())
    assert run(crm_insights.forecast_snapshot()) is None  # once a week
    f = client.get("/api/admin/crm/forecast").json()
    c = f["cards"]
    assert c["won"] == 100000 and c["commit"] == 200000 and c["best_case"] == 50000 and c["quota"] == 500000
    assert c["left_to_target"] == 400000
    assert sum(m["commit"] for m in f["by_month"]) == 200000 and len(f["by_month"]) == 3
    pat = next(r for r in f["by_rep"] if r["owner"] == "Pat Rep")
    assert pat["won"] == 100000 and pat["quota"] == 400000
    assert sum(r["commit"] for r in f["by_family"]) == 200000
    assert f["snapshots"] and f["snapshots"][-1]["commit"] == 200000
    period = f["period"]["key"]
    zed = _user(client, "zed.other@example.com", "sales")
    assert zed.put("/api/admin/crm/forecast/call", json={"owner": "Pat Rep", "period": period, "amount": 1}).status_code == 403
    mia = _user(client, "mia.boss@example.com", "sales", seniority="manager")
    r = mia.put("/api/admin/crm/forecast/call", json={"owner": "Pat Rep", "period": period, "amount": 260000, "note": "Bravo lands"})
    assert r.status_code == 200
    again = mia.put("/api/admin/crm/forecast/call", json={"owner": "Pat Rep", "period": period, "amount": 240000}).json()
    assert again["history"][-1]["amount"] == 260000
    f = mia.get("/api/admin/crm/forecast").json()
    assert next(r for r in f["by_rep"] if r["owner"] == "Pat Rep")["call"] == 240000
    assert all(r["owner"] == "Pat Rep" for r in f["by_rep"])
    assert f["snapshots"][-1]["commit"] == 200000  # the team's share of the snapshot


def test_pace_endpoint_and_executive_home_card(app):
    client, db = app
    p = client.get("/api/admin/crm/pace").json()
    assert p["pace"]["won"] == 100000 and p["pace"]["quota"] == 500000
    assert {r["owner"] for r in p["reps"]} >= {"Pat Rep", "Zed Other"}
    h = client.get("/api/admin/home", params={"view": "executive"}).json()
    assert h["dashboard"] == "executive" and h["data"]["crm"]["pace"]["quota"] == 500000


def test_board_columns_follow_the_pipeline(app):
    client, db = app
    b = client.get("/api/admin/crm/board", params={"pipeline": "commercial"}).json()
    keys = [c["key"] for c in b["columns"]]
    assert "contract" in keys and "won" in keys and "lost" in keys
    contract = next(c for c in b["columns"] if c["key"] == "contract")
    assert contract["amount"] == 200000 and contract["deals"][0]["name"] == "Bravo commit"
    won = next(c for c in b["columns"] if c["key"] == "won")
    assert [d["name"] for d in won["deals"]] == ["Alpha won"]  # the 2015 win is not on the board
    assert client.get("/api/admin/crm/board", params={"pipeline": "nope"}).status_code == 404


def test_search_is_scoped(app):
    client, db = app
    pat = _user(client, "pat.rep@example.com", "sales")
    zed = _user(client, "zed.other@example.com", "sales")
    r = client.get("/api/admin/crm/search", params={"q": "contoso"}).json()
    assert r["accounts"] and r["contacts"] and r["deals"]
    mine = pat.get("/api/admin/crm/search", params={"q": "contoso"}).json()
    assert not mine["accounts"] and not mine["contacts"] and not mine["deals"]
    theirs = zed.get("/api/admin/crm/search", params={"q": "contoso"}).json()
    assert theirs["accounts"] and theirs["contacts"] and [d["name"] for d in theirs["deals"]] == ["Zed deal"]
    assert pat.get("/api/admin/crm/search", params={"q": "nora"}).json()["contacts"]
    assert client.get("/api/admin/crm/search", params={"q": "("}).status_code == 422  # too short
    assert client.get("/api/admin/crm/search", params={"q": "(("}).status_code == 200  # escaped, never a regex error


def test_generic_query_with_compare_panes_deltas_and_saved_report(app):
    client, db = app
    body = {"measures": ["won", "won_count", "win_rate", "pipeline_created", "coverage"], "group_by": "owner",
            "date_basis": "closed_on", "date_range": {"preset": "this_quarter"},
            "compare": [{"shift": "prev"}, {"label": "Pat only", "filters": {"owner": ["Pat Rep"]}}]}
    r = client.post("/api/admin/crm/query", json=body)
    assert r.status_code == 200, r.text
    res = r.json()
    assert len(res["panes"]) == 3 and res["totals"]["won"] == 100000 and res["totals"]["won_count"] == 1
    assert res["totals"]["coverage"] is not None
    pat = next(x for x in res["rows"] if x["label"] == "Pat Rep")
    assert pat["values"]["won"] == 100000 and pat["deltas"][0]["won"]["abs"] == 100000 and pat["deltas"][0]["won"]["significant"] is False
    assert res["quality"]["included"] >= 1 and "excluded" in res["quality"]
    # Allow-listed only: unknown measures, filters or operators are refused.
    assert client.post("/api/admin/crm/query", json={"measures": ["$where"]}).status_code == 422
    assert client.post("/api/admin/crm/query", json={"measures": ["won"], "filters": {"$where": ["1"]}}).status_code == 422
    assert client.post("/api/admin/crm/query", json={"measures": ["won"], "filters": {"owner": {"$regex": ".*"}}}).status_code == 422
    assert client.post("/api/admin/crm/query", json={"measures": ["won"], "filters": {"owner": {"gte": 3}}}).status_code == 422
    rng = client.post("/api/admin/crm/query", json={"measures": ["count"], "filters": {"amount": {"gte": 60000}}, "group_by": "none"}).json()
    assert rng["totals"]["count"] == 3  # Alpha, Bravo, Zed
    conv = client.post("/api/admin/crm/query", json={"measures": ["conversion"], "conversion": {"from": "qualified", "to": "pricing"},
                                                     "date_basis": "created_date"}).json()
    assert 0 < conv["totals"]["conversion"] < 1
    csv_r = client.post("/api/admin/crm/query/csv", json=body)
    assert csv_r.status_code == 200 and "Pat Rep" in csv_r.text and "change vs" in csv_r.text
    # Saved as a report: the payload is stored and runs in the reader's own scope.
    rep = client.post("/api/admin/crm/reports", json={"name": "Q bookings by rep", "shared": True, "query": body})
    assert rep.status_code == 201, rep.text
    out = client.get(f"/api/admin/crm/reports/{rep.json()['id']}/run").json()
    assert out["totals"]["won"] == 100000
    zed = _user(client, "zed.other@example.com", "sales")
    assert zed.get(f"/api/admin/crm/reports/{rep.json()['id']}/run").json()["totals"]["won"] == 0
    assert client.post("/api/admin/crm/reports", json={"name": "bad", "query": {"measures": ["nope"]}}).status_code == 422


def test_analytics_is_a_wrapper_with_the_quality_block(app):
    client, db = app
    a = client.get("/api/admin/crm/analytics", params={"group": "owner", "preset": "this_quarter"}).json()
    assert a["quality"]["included"] >= 1 and a["total"]["won_amount"] == 100000
    over = client.get("/api/admin/crm/analytics", params={"group": "none", "preset": "all", "basis": "close_date"}).json()
    incl = client.get("/api/admin/crm/analytics", params={"group": "none", "preset": "all", "basis": "close_date", "include_overdue": True}).json()
    assert incl["total"]["open_amount"] - over["total"]["open_amount"] == 30000


def test_data_health(app):
    client, db = app
    h = client.get("/api/admin/crm/data-health").json()
    items = {i["key"]: i for i in h["items"]}
    assert items["confirmed_account"]["value"] >= 6 and items["confirmed_account"]["fix"]["link"]
    assert items["no_stage"]["value"] == 1 and items["confirmed_lines"]["total"] == h["deals"]
    assert 0 <= items["with_contact"]["pct"] <= 1


def test_sol_tools_are_registered_read_only_and_routed():
    import markhub_tools  # noqa: F401
    import tool_registry as tr
    for name in ("crm_forecast", "crm_quota_pace", "crm_signals", "crm_account_get", "crm_contact_get", "crm_pipeline_board"):
        t = tr.REGISTRY.tools[name]
        assert t.access == "read" and t.feature == "crm"
    import tool_router_eval
    assert tool_router_eval.evaluate()["gates_passed"]


# --- computed pages are cached, and a change shows at once ----------------------------------------------------------------------

def test_home_is_computed_once_and_a_change_shows_at_once(app, monkeypatch):
    """On a tenth of a CPU a page computed on every visit held every other request up: the same page is served from
    memory, and any CRM write (a task, a deal edit) drops it so the next read is fresh."""
    client, db = app
    calls = {"n": 0}
    real = crm_insights.home

    async def counted(*a, **kw):
        calls["n"] += 1
        return await real(*a, **kw)

    monkeypatch.setattr(crm_insights, "home", counted)
    cache.bump("crm_view")
    pat = _user(client, "pat.rep@example.com", "sales")
    first = pat.get("/api/admin/crm/home", params={"persona": "rep"}).json()
    assert pat.get("/api/admin/crm/home", params={"persona": "rep"}).json() == first
    assert calls["n"] == 1
    client.get("/api/admin/crm/home", params={"persona": "leader"})  # another person, another page
    assert calls["n"] == 2
    t = pat.post("/api/admin/crm/tasks", json={"type": "call", "title": "Cache check", "deal_id": did(db, "Bravo commit"), "due_at": TODAY.isoformat()})
    assert t.status_code == 201
    after = pat.get("/api/admin/crm/home", params={"persona": "rep"}).json()
    assert calls["n"] == 3 and any(x["id"] == t.json()["id"] for x in after["tasks"]["today"])
    deals_gen = cache.generation("crm")
    bravo = did(db, "Bravo commit")
    assert client.patch(f"/api/admin/crm/deals/{bravo}", json={"next_step": "Send the order form"}).status_code == 200
    assert cache.generation("crm") > deals_gen  # a record write reloads the shared deal data too
    pat.get("/api/admin/crm/home", params={"persona": "rep"})
    assert calls["n"] == 4


def test_a_failed_write_keeps_the_cache():
    import crm_view
    g = cache.generation("crm_view"), cache.generation("crm")
    crm_view.invalidate_on_write("POST", "/api/admin/crm/tasks", 422)
    crm_view.invalidate_on_write("GET", "/api/admin/crm/deals", 200)
    crm_view.invalidate_on_write("POST", "/api/admin/leads", 200)
    assert (cache.generation("crm_view"), cache.generation("crm")) == g
    crm_view.invalidate_on_write("PATCH", "/api/admin/crm/tasks/x", 200)
    assert cache.generation("crm_view") > g[0] and cache.generation("crm") == g[1]
