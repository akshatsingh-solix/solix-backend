"""Sales people (people.py): confirmed mailboxes, adding, editing, handing over and removing a person, and the history
of who owned each account and lead. Invented accounts and leads; the people are the Solix sales roster."""
import asyncio

import pytest
from fastapi.testclient import TestClient


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(scope="module")
def env(isolated_app):
    return isolated_app


def _team(client):
    return {m["email"]: m for m in client.get("/api/admin/people").json()["members"]}


def _company(db, cid, owner, owner_name, **extra):
    run(db.companies.insert_one({"id": cid, "name": f"Invented {cid}", "owner": owner, "owner_name": owner_name, "owner_basis": "manual",
                                 "signal_count": 1, "status": "new", "hq": {"country": "United States", "location": "Boston, MA"}, **extra}))


def test_confirmed_mailboxes_replace_the_guesses_once(env):
    client, db = env
    import people
    import radar_service as rs
    # A database that still has the earlier first.last guesses, with work on them.
    run(db.settings.update_one({"key": "team"}, {"$set": {"members": [
        {"name": "Samit Mandal", "email": "samit.mandal@solix.com"}, {"name": "Steve Morris", "email": "steve.morris@solix.com"},
        {"name": "Miranda Fernandez", "email": "miranda.fernandez@solix.com"}, {"name": "Brenda Goldstein", "email": "brenda.goldstein@solix.com"}]}}, upsert=True))
    run(db.settings.update_one({"key": "migrations"}, {"$unset": {"roster_emails_2026-12-15": ""}}, upsert=True))
    _company(db, "mb-1", "samit.mandal@solix.com", "Samit Mandal")
    run(db.leads.insert_one({"id": "mb-lead", "email": "pat@invented.example", "owner": "steve.morris@solix.com", "bdr": "Miranda Fernandez",
                             "bdr_email": "miranda.fernandez@solix.com"}))
    summary = run(people.ensure_roster_emails())
    assert {c["name"] for c in summary["changed"]} == {"Samit Mandal", "Steve Morris", "Miranda Fernandez"}
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    assert team["Samit Mandal"] == "samit.m@solix.com" and team["Steve Morris"] == "steven.morris@solix.com" and team["Miranda Fernandez"] == "miranda.f@solix.com"
    assert team["Brenda Goldstein"] == "brenda.goldstein@solix.com"  # not confirmed yet: unchanged
    assert team["Wisnu Pranajaya"] == "wpranajaya@solix.com" and team["Ann-Sophie Pauli"] == "annsophie.p@solix.com"  # missing roster people join
    assert run(db.companies.find_one({"id": "mb-1"}))["owner"] == "samit.m@solix.com"  # the work follows the corrected address
    lead = run(db.leads.find_one({"id": "mb-lead"}))
    assert lead["owner"] == "steven.morris@solix.com" and lead["bdr_email"] == "miranda.f@solix.com"
    assert run(people.ensure_roster_emails()) is None  # once per database
    view = _team(client)
    assert view["brenda.goldstein@solix.com"]["email_confirmed"] is False and view["samit.m@solix.com"]["email_confirmed"] is True


def test_add_edit_and_refuse_duplicates(env):
    client, db = env
    r = client.post("/api/admin/people", json={"name": "Jordan Invented", "email": "jordan.invented@solix.com", "role": "ae", "region": "USA",
                                                "reports_to": "Jason Russo", "bdr": "Marina Rincon"})
    assert r.status_code == 200, r.text
    me = _team(client)["jordan.invented@solix.com"]
    assert me["role"] == "ae" and me["bdr"] == "Marina Rincon" and me["holds"]["total"] == 0
    assert client.post("/api/admin/people", json={"name": "Someone Else", "email": "jordan.invented@solix.com"}).status_code == 409
    assert client.post("/api/admin/people", json={"name": "Jordan Invented", "email": "other@solix.com"}).status_code == 409
    _company(db, "ed-1", "jordan.invented@solix.com", "Jordan Invented")
    r = client.patch("/api/admin/people/jordan.invented@solix.com", json={"email": "j.invented@solix.com"})
    assert r.status_code == 200 and "j.invented@solix.com" in _team(client)
    assert run(db.companies.find_one({"id": "ed-1"}))["owner"] == "j.invented@solix.com"
    assert run(db.owner_history.count_documents({"record_id": "ed-1"})) == 0  # a corrected address is not a change of owner


def test_someone_holding_work_cannot_simply_be_deleted(env):
    client, db = env
    r = client.delete("/api/admin/people/j.invented@solix.com")
    assert r.status_code == 409 and "1 accounts" in r.json()["detail"]
    client.post("/api/admin/people", json={"name": "Temp Invented", "email": "temp.invented@solix.com"})
    r = client.delete("/api/admin/people/temp.invented@solix.com")
    assert r.status_code == 200
    body = r.json()
    assert "temp.invented@solix.com" not in {m["email"] for m in body["members"]}
    assert any(f["email"] == "temp.invented@solix.com" and f["reason"] == "removed" for f in body["former"])


def test_a_leaver_hands_everything_to_an_existing_rep(env):
    client, db = env
    import radar_service as rs
    run(rs.ensure_territory_atlas())
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    andy, bo = team["Andy Hebert"], team["Bo Deas"]
    _company(db, "ho-1", andy, "Andy Hebert")
    _company(db, "ho-2", andy, "Andy Hebert")
    run(db.leads.insert_one({"id": "ho-lead", "email": "lee@invented.example", "owner": andy}))
    held = client.get(f"/api/admin/people/{andy}/holdings").json()
    assert held["accounts"] >= 2 and held["leads"] >= 1 and held["states"] == 6 and held["named_accounts"] > 0
    r = client.post(f"/api/admin/people/{andy}/handover", json={"to_email": bo, "reason": "left", "note": "Last day 12 Dec"})
    assert r.status_code == 200, r.text
    moved = r.json()["result"]["moved"]
    assert moved["accounts"] >= 2 and moved["leads"] >= 1 and moved["states"] == 6
    assert run(db.companies.find_one({"id": "ho-1"}))["owner"] == bo and run(db.leads.find_one({"id": "ho-lead"}))["owner"] == bo
    terr = run(rs.territories())
    assert terr["us_states"]["MA"] == "Bo Deas" and not any(p["name"] == "Andy Hebert" for p in terr["roster"])
    assert all(n["rep"] != "Andy Hebert" for n in terr["named_accounts"])
    assert andy not in _team(client)
    former = client.get("/api/admin/people").json()["former"]
    assert any(f["name"] == "Andy Hebert" and f["successor"]["name"] == "Bo Deas" and f["note"] == "Last day 12 Dec" for f in former)
    # The history of whom each record was assigned to survives the hand-over.
    hist = client.get("/api/admin/people/history/owners", params={"entity": "company", "record_id": "ho-1"}).json()
    assert hist[0]["from_name"] == "Andy Hebert" and hist[0]["to_name"] == "Bo Deas" and "left" in hist[0]["reason"]
    assert client.get("/api/admin/people/history/owners", params={"email": andy}).json()
    assert any(d["name"] == "Andy Hebert" and d["covered_by"] == "Bo Deas" for d in client.get("/api/admin/radar/atlas").json()["departed"])
    assert client.post(f"/api/admin/people/{bo}/handover", json={"to_email": bo}).status_code == 422


def test_a_new_hire_takes_over_and_inherits_the_seat(env):
    client, db = env
    import radar_service as rs
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    keith = team["Keith Lee"]
    _company(db, "nh-1", keith, "Keith Lee")
    run(db.leads.insert_one({"id": "nh-bdr", "email": "kim@invented.example", "owner": keith}))
    marina = team["Marina Rincon"]
    run(db.leads.insert_one({"id": "nh-bdr2", "email": "max@invented.example", "owner": team["Steve Morris"], "bdr": "Marina Rincon", "bdr_email": marina}))
    r = client.post(f"/api/admin/people/{keith}/handover", json={"new_person": {"name": "Riley Invented", "email": "riley.invented@solix.com"}})
    assert r.status_code == 200, r.text
    terr = run(rs.territories())
    riley = next(p for p in terr["roster"] if p["name"] == "Riley Invented")
    assert riley["role"] == "ae" and riley["bdr"] == "Marina Rincon" and terr["us_states"]["TX"] == "Riley Invented"
    assert run(db.companies.find_one({"id": "nh-1"}))["owner"] == "riley.invented@solix.com"
    # A BDR leaving moves the leads they support, and the roster's BDR links.
    r = client.post(f"/api/admin/people/{marina}/handover", json={"to_email": team["Miranda Fernandez"]})
    assert r.status_code == 200 and r.json()["result"]["moved"]["bdr_leads"] == 1 and r.json()["result"]["moved"]["roster_links"] >= 3
    assert run(db.leads.find_one({"id": "nh-bdr2"}))["bdr"] == "Miranda Fernandez"
    assert next(p for p in run(rs.territories())["roster"] if p["name"] == "Riley Invented")["bdr"] == "Miranda Fernandez"


def test_book_move_without_leaving_keeps_the_person(env):
    client, db = env
    import radar_service as rs
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    _company(db, "rb-1", team["Ravi Summan"], "Ravi Summan")
    r = client.post(f"/api/admin/people/{team['Ravi Summan']}/handover", json={"to_email": team["Mike Hamm"], "reason": "rebalance", "remove": False})
    assert r.status_code == 200 and team["Ravi Summan"] in _team(client)
    assert run(db.companies.find_one({"id": "rb-1"}))["owner"] == team["Mike Hamm"]


def test_manual_owner_changes_are_kept_in_history(env):
    client, db = env
    import radar_service as rs
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    _company(db, "mh-1", None, None, owner_basis=None)
    assert client.patch("/api/admin/radar/accounts/mh-1", json={"owner": team["Tracy Blackburn"]}).status_code == 200
    rows = client.get("/api/admin/people/history/owners", params={"record_id": "mh-1"}).json()
    assert any(r["to_email"] == team["Tracy Blackburn"] and r["reason"] == "changed by hand" for r in rows)
    run(db.leads.insert_one({"id": "mh-lead", "email": "sam@invented.example", "name": "Sam Invented"}))
    assert client.patch("/api/admin/leads/mh-lead", json={"owner": team["Bo Deas"]}).status_code == 200
    rows = client.get("/api/admin/people/history/owners", params={"entity": "lead", "record_id": "mh-lead"}).json()
    assert rows and rows[0]["to_email"] == team["Bo Deas"] and rows[0]["by"]


def test_only_admins_change_the_team(env):
    client, db = env
    r = client.post("/api/admin/users", json={"email": "viewer.person@example.com", "name": "Viewer Person", "role": "viewer"})
    assert r.status_code == 201, r.text
    import server
    v = TestClient(server.app)
    tok = v.post("/api/auth/login", json={"email": "viewer.person@example.com", "password": r.json()["temporary_password"]}).json()["access_token"]
    v.headers.update({"Authorization": f"Bearer {tok}"})
    assert v.get("/api/admin/people").status_code == 200
    assert v.post("/api/admin/people", json={"name": "X Invented", "email": "x@solix.com"}).status_code == 403
    assert v.delete("/api/admin/people/bo.deas@solix.com").status_code == 403
