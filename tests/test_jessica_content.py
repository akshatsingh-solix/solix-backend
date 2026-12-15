"""Jessica (nextlevel.ai) leads and conversations, and content tagging of www.solix.com pages.

Jessica: the webhook's key, loose field matching, one lead per conversation, linking to the visitor through the
chat_start the tag records, interest from a conversation without an email, sandbox conversations kept internal.
Content: every page event carries its type and buying stage, pages not in the map are classified on the spot (with
the WordPress post type and terms the plugin prints), and leads add up the content their visitors read.
In-process against an in-memory Mongo. Invented people only."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


KEY = "test-jessica-key"
URL = "/api/integrations/jessica/leads"
BEACON = {"Content-Type": "text/plain", "X-Forwarded-For": "192.0.2.92"}


@pytest.fixture
def jc(app, monkeypatch):
    monkeypatch.setenv("JESSICA_INTAKE_SECRET", KEY)
    monkeypatch.delenv("JESSICA_INTAKE_ALERTS", raising=False)
    return TestClient(app[0].app)


def beacon(client, vid, events, sid="s-j1"):
    body = {"visitor_id": vid, "session_id": sid, "context": {"site": "www.solix.com", "origin": "https://www.solix.com", "v": "2.1.0"}, "events": events}
    assert client.post("/api/track", content=json.dumps(body), headers=BEACON).status_code == 204


# --- Jessica ------------------------------------------------------------------------------------------------------

def test_jessica_needs_its_key(app, monkeypatch):
    anon = TestClient(app[0].app)
    monkeypatch.delenv("JESSICA_INTAKE_SECRET", raising=False)
    assert anon.post(URL, json={"email": "a@example.com"}).status_code == 503
    monkeypatch.setenv("JESSICA_INTAKE_SECRET", KEY)
    assert anon.post(URL, json={"email": "a@example.com"}).status_code == 401
    assert anon.post(URL, json={"email": "a@example.com"}, headers={"X-MarkHub-Key": "nope"}).status_code == 401
    # Connection test: the right key with an empty body stores nothing.
    assert anon.post(URL, json={}, headers={"X-MarkHub-Key": KEY}).status_code == 422
    assert anon.post(URL, json={}, headers={"Authorization": f"Bearer {KEY}"}).status_code == 422


def test_a_jessica_lead_joins_the_visitors_journey_through_chat_start(app, jc, monkeypatch):
    _, db = app
    import server
    alerts = []

    async def fake_notify(doc):
        alerts.append(doc["email"])

    monkeypatch.setattr(server, "notify_lead", fake_notify)
    vid = "vis-jessica-0001"
    beacon(jc, vid, [{"type": "page_view", "path": "/products/application-retirement-solution/", "meta": {"title": "Application Retirement"}},
                     {"type": "chat_start", "path": "/products/application-retirement-solution/", "meta": {"jessica_user": "jx-user-77", "jessica_session": "room-abc"}}])
    # nextlevel.ai's own shape: nested, its own field names, no MarkHub visitor id.
    hook = {"event": "lead.captured", "data": {"conversation": {"id": "conv-1001", "user_id": "jx-user-77"},
                                              "contact": {"firstName": "Mira", "lastName": "Kovac", "emailAddress": "mira.kovac@example.com",
                                                          "companyName": "Example Health", "phone": "+1 555 0100"},
                                              "summary": "Wants to retire 40 legacy Oracle EBS apps before an audit; asked about pricing.",
                                              "page_url": "https://www.solix.com/products/application-retirement-solution/"}}
    r = jc.post(URL, json=hook, headers={"X-MarkHub-Key": KEY})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["lead"] and out["visitor_linked"]
    sub = run(db.submissions.find_one({"email": "mira.kovac@example.com"}))
    assert sub["type"] == "chat" and sub["source"] == "solix.com" and sub["form"] == "jessica" and sub["name"] == "Mira Kovac"
    assert alerts == []  # observed only, like the solix.com forms
    lead = run(db.leads.find_one({"email": "mira.kovac@example.com"}))
    assert vid in lead["visitor_ids"]
    assert (lead.get("product_scores") or {}).get("application-retirement", 0) > 0

    # The same conversation again (it grew): updated, not a second lead.
    hook["data"]["summary"] += " Booked a call."
    again = jc.post(URL, json=hook, headers={"X-MarkHub-Key": KEY}).json()
    assert again.get("duplicate") and run(db.submissions.count_documents({"email": "mira.kovac@example.com"})) == 1
    conv = run(db.jessica_conversations.find_one({"conversation_id": "conv-1001"}))
    assert conv["deliveries"] == 2 and conv["summary"].endswith("Booked a call.")

    # The lead drawer shows the conversation.
    admin, _ = app
    detail = admin.get(f"/api/admin/leads/{lead['id']}").json()
    assert any(t["kind"] == "chat" for t in detail["timeline"]) and detail["jessica"][0]["conversation_id"] == "conv-1001"


def test_an_email_typed_in_the_chat_and_a_transcript_list(jc, app):
    _, db = app
    r = jc.post(URL, headers={"X-MarkHub-Key": KEY}, json={"session_id": "s-2002", "transcript": [
        {"role": "assistant", "content": "How can I help?"},
        {"role": "user", "content": "We need SAP archiving. Reach me at tomas.reed@example.org"}]})
    assert r.status_code == 201 and r.json()["lead"]
    assert run(db.submissions.find_one({"email": "tomas.reed@example.org"}))["type"] == "chat"


def test_a_conversation_without_an_email_still_counts_toward_interest(jc, app):
    _, db = app
    vid = "vis-jessica-0002"
    beacon(jc, vid, [{"type": "chat_start", "path": "/", "meta": {"jessica_session": "room-xyz"}}], sid="s-j2")
    r = jc.post(URL, headers={"X-MarkHub-Key": KEY}, json={"session_id": "room-xyz", "summary": "Asked how mainframe archiving works."})
    assert r.status_code == 201 and not r.json()["lead"] and r.json()["visitor_linked"]
    step = run(db.events.find_one({"visitor_id": vid, "type": "chat_topic"}))
    assert step and "mainframe-archiving" in step["topics"] and step["meta"]["via"] == "jessica"
    # Sent again: the interest is counted once.
    jc.post(URL, headers={"X-MarkHub-Key": KEY}, json={"session_id": "room-xyz", "summary": "Asked how mainframe archiving works."})
    assert run(db.events.count_documents({"visitor_id": vid, "type": "chat_topic"})) == 1


def test_sandbox_conversations_are_test_traffic(jc, app):
    _, db = app
    jc.post(URL, headers={"X-MarkHub-Key": KEY}, json={"conversation_id": "c-sbx", "email": "qa.person@example.net",
                                                       "page_url": "http://100.59.114.135/solix.com/products/data-sense/"})
    sub = run(db.submissions.find_one({"email": "qa.person@example.net"}))
    assert sub.get("internal") is True


def test_health_reports_jessica(app, monkeypatch):
    admin, _ = app
    monkeypatch.setenv("JESSICA_INTAKE_SECRET", KEY)
    j = admin.get("/api/admin/tracking/sites").json()["jessica"]
    assert j["configured"] and j["conversations_7d"] >= 3 and j["leads_7d"] >= 2 and "hint" not in j


def test_erasure_removes_jessica_conversations(app):
    admin, db = app
    r = admin.post("/api/admin/compliance/erasure", json={"email": "tomas.reed@example.org", "confirm": True})
    assert r.status_code in (200, 201), r.text
    assert run(db.jessica_conversations.count_documents({"email": "tomas.reed@example.org"})) == 0


# --- content tagging ----------------------------------------------------------------------------------------------

def test_events_carry_content_type_and_stage(app):
    _, db = app
    anon = TestClient(app[0].app)
    vid = "vis-content-0001"
    beacon(anon, vid, [
        {"type": "page_view", "path": "/kb/what-is-data-archiving/", "meta": {"title": "What is data archiving"}},
        {"type": "resource_view", "path": "/resources/white-papers/enterprise-ai-a-fourth-generation-data-platform/", "meta": {"title": "Enterprise AI"}},
        {"type": "resource_download", "path": "/documents/datasheets/data-ask.pdf"},
        # Not in the map: an answer page, typed from the WordPress post type and mapped from its title and tags.
        {"type": "page_view", "path": "/products/answers/how-to-archive-sap-ecc-before-s4hana/",
         "meta": {"title": "How to archive SAP ECC before S/4HANA", "wp": "answer", "terms": "SAP, Archiving"}},
    ], sid="s-c1")
    evs = {e["path"]: e for e in run(db.events.find({"visitor_id": vid}).to_list(None))}
    assert evs["/kb/what-is-data-archiving/"]["content_type"] == "kb-article" and evs["/kb/what-is-data-archiving/"]["stage"] == "awareness"
    assert evs["/documents/datasheets/data-ask.pdf"]["content_type"] == "datasheet" and evs["/documents/datasheets/data-ask.pdf"]["stage"] == "decision"
    ans = evs["/products/answers/how-to-archive-sap-ecc-before-s4hana/"]
    assert ans["content_type"] == "answer" and "sap-archiving" in ans["topics"] and ans["points"] > 0
    v = run(db.visitors.find_one({"id": vid}))
    assert v["furthest_stage"] == "decision" and v["content_types"]["datasheet"] == 1 and v["content_types"]["answer"] == 1


def test_new_sections_are_typed():
    import site_map
    cases = {"/products/answers/x": "answer", "/application-retirement-answers": "answer", "/resources/upcoming-webinars/x": "upcoming-webinar",
             "/resources/documentation/x": "documentation", "/resources/infographics/x": "infographic", "/articles/x": "article",
             "/services": "services", "/resources/lg/request-a-demo": "contact", "/resources/datasheets/x": "datasheet"}
    for path, kind in cases.items():
        assert site_map.page_type(path)[0] == kind, path
    assert set(site_map.CONTENT_TYPES) >= set(cases.values())


def test_tag_carries_jessica_and_content_context(app):
    js = TestClient(app[0].app).get("/api/markhub.js").text
    for needle in ('"chat_start"', "jessicaEvent", "ev.event_name", "version: TAG_VERSION", "getUserId", "markhubPage", "view.wp", 'TAG_VERSION = "2.1.0"'):
        assert needle in js, needle
