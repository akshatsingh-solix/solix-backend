"""Visitor journeys on two websites: www.solix.com (the GTM / plugin tag) and the prototype site (its own tracker).

Every event is stamped with the site it came from, journeys link each step to the page on that site, older
prototype events (sent before the site field existed) stay the prototype's, and MarkHub can tell whether a site's
tracking is arriving at all. In-process against an in-memory Mongo. Invented people only."""
import asyncio
import json
import os

import pytest
from fastapi.testclient import TestClient

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


KEY = "test-wp-intake-key"
PUBLIC_IP = {"Content-Type": "text/plain", "X-Forwarded-For": "192.0.2.91"}


def beacon(client, vid, ctx, events, sid="s-1"):
    r = client.post("/api/track", content=json.dumps({"visitor_id": vid, "session_id": sid, "context": ctx, "events": events}), headers=PUBLIC_IP)
    assert r.status_code == 204, r.text


def test_health_says_what_to_do_before_solixcom_sends_anything(app):
    admin, _ = app
    r = admin.get("/api/admin/tracking/sites")
    assert r.status_code == 200, r.text
    sites = {s["site"]: s for s in r.json()["sites"]}
    assert sites["solix.com"]["status"] == "never"
    assert "markhub.js" in sites["solix.com"]["hint"] and "Load the MarkHub tracking tag" in sites["solix.com"]["hint"]
    assert "sandbox" not in sites  # a test copy is listed only once it has sent something


def test_events_carry_their_site_and_origin(app):
    _, db = app
    anon = TestClient(app[0].app)
    beacon(anon, "vis-site-solix-01", {"site": "www.solix.com", "origin": "https://www.solix.com", "v": "2.0.0"},
           [{"type": "page_view", "path": "/products/application-retirement-solution/", "meta": {"title": "Application Retirement"}},
            {"type": "search", "path": "/", "meta": {"q": "archive sap"}},
            {"type": "form_submit", "path": "/products/request-demo/", "meta": {"form": "demo-form"}}])
    beacon(anon, "vis-site-proto-01", {"site": "akshatsingh-solix.github.io", "origin": "https://akshatsingh-solix.github.io/Website"},
           [{"type": "page_view", "path": "/products/data-sense"}])
    beacon(anon, "vis-site-legacy-1", {"landing": "/"}, [{"type": "page_view", "path": "/products/data-sense"}])  # an older prototype beacon

    solix = run(db.events.find({"visitor_id": "vis-site-solix-01"}).to_list(None))
    assert {e["site"] for e in solix} == {"solix.com"} and {e["host"] for e in solix} == {"www.solix.com"}
    assert {e["type"] for e in solix} == {"page_view", "search", "form_submit"}
    sent = next(e for e in solix if e["type"] == "form_submit")
    assert sent["points"] == 0  # a journey step: the accepted submission is what scores
    proto = run(db.events.find_one({"visitor_id": "vis-site-proto-01"}))
    assert proto["site"] == "prototype" and proto["origin"] == "https://akshatsingh-solix.github.io/Website"
    legacy = run(db.events.find_one({"visitor_id": "vis-site-legacy-1"}))
    assert legacy["site"] == "prototype" and legacy["host"] is None

    visitor = run(db.visitors.find_one({"id": "vis-site-solix-01"}))
    assert visitor["sites"] == ["solix.com"] and visitor["first_touch"]["site"] == "solix.com"
    host = run(db.tracking_sites.find_one({"host": "www.solix.com"}))
    assert host["site"] == "solix.com" and host["tag"] == "2.0.0" and host["beacons"] == 1


def test_a_page_cannot_claim_another_sites_origin(app):
    _, db = app
    anon = TestClient(app[0].app)
    beacon(anon, "vis-site-spoof-01", {"site": "www.solix.com", "origin": "https://evil.example.com"}, [{"type": "page_view", "path": "/x/"}])
    e = run(db.events.find_one({"visitor_id": "vis-site-spoof-01"}))
    assert e["origin"] == "https://www.solix.com"


def test_sandbox_beacons_are_their_own_site_and_internal(app):
    _, db = app
    anon = TestClient(app[0].app)
    beacon(anon, "vis-site-sbx-0001", {"site": "100.59.114.135", "origin": "http://100.59.114.135/solix.com", "test": 1},
           [{"type": "page_view", "path": "/products/data-sense/"}])
    e = run(db.events.find_one({"visitor_id": "vis-site-sbx-0001"}))
    assert e["site"] == "sandbox" and e["origin"] == "http://100.59.114.135/solix.com" and e.get("internal") is True


def test_lead_journey_links_each_step_to_its_own_site(app, monkeypatch):
    admin, db = app
    monkeypatch.setenv("WP_INTAKE_SECRET", KEY)
    anon = TestClient(app[0].app)
    vid = "vis-site-journey1"
    beacon(anon, vid, {"site": "www.solix.com", "origin": "https://www.solix.com"},
           [{"type": "page_view", "path": "/products/application-retirement-solution/"},
            {"type": "resource_download", "path": "/documents/datasheets/data-ask.pdf", "meta": {"file": "/documents/datasheets/data-ask.pdf"}}])
    r = anon.post("/api/integrations/wordpress/submissions", headers={"X-MarkHub-Key": KEY}, json={
        "type": "demo", "form": "request-demo", "email": "ria.patel@example.net", "visitor_id": vid,
        "source_page": "https://www.solix.com/products/request-demo/"})
    assert r.status_code == 201, r.text
    lead = run(db.leads.find_one({"email": "ria.patel@example.net"}))
    detail = admin.get(f"/api/admin/leads/{lead['id']}").json()
    steps = [t for t in detail["timeline"] if t["kind"] == "event"]
    assert steps and all(t["site"] == "solix.com" for t in steps)
    urls = {t["url"] for t in steps}
    assert "https://www.solix.com/products/application-retirement-solution/" in urls
    assert "https://www.solix.com/documents/datasheets/data-ask.pdf" in urls


def test_older_prototype_events_link_to_the_prototype(monkeypatch):
    import tracking_sites
    monkeypatch.setenv("SITE_URL", "https://akshatsingh-solix.github.io/Website/")
    assert tracking_sites.page_url({"path": "/products/data-sense"}) == "https://akshatsingh-solix.github.io/Website/products/data-sense"
    assert tracking_sites.page_url({"path": "/x", "site": "solix.com", "host": "solix.com"}) == "https://www.solix.com/x"
    assert tracking_sites.page_url({"path": "not-a-path"}) is None
    assert tracking_sites.site_for("www.solix.com") == "solix.com" and tracking_sites.site_for("staging.solix.com") == "sandbox"
    assert tracking_sites.normalize_host("WWW.SOLIX.COM:443") == "www.solix.com"
    assert tracking_sites.normalize_host("<script>") is None


def test_dashboard_and_health_split_by_site(app):
    admin, _ = app
    data = admin.get("/api/admin/reports/overview?days=7").json()
    by_site = {r["site"]: r for r in data["by_site"]}
    assert by_site["solix.com"]["page_views"] >= 2 and by_site["prototype"]["page_views"] >= 2
    solix_pages = [p for p in data["top_pages"] if p["site"] == "solix.com"]
    assert any(p["url"] == "https://www.solix.com/products/application-retirement-solution/" for p in solix_pages)
    assert any(c["path"].startswith("/documents/") and c["site"] == "solix.com" for c in data["top_content"])  # solix.com PDFs count as content

    sites = {s["site"]: s for s in admin.get("/api/admin/tracking/sites").json()["sites"]}
    solix = sites["solix.com"]
    assert solix["status"] == "live" and "hint" not in solix
    assert solix["events_7d"] >= 5 and solix["visitors_7d"] >= 2 and solix["leads_with_journey"] >= 1 and solix["forms_7d"] >= 1
    assert solix["hosts"][0]["tag"] == "2.0.0"
    assert sites["sandbox"]["status"] == "live"


def test_tag_sends_the_prototype_journey_signals(app):
    r = TestClient(app[0].app).get("/api/markhub.js")
    js = r.text
    for needle in ('TAG_VERSION', 'c.origin', '"form_submit"', '"search"', '"pricing_intent"', 'seconds: String(active)', 'ctaKind(href)'):
        assert needle in js, needle
