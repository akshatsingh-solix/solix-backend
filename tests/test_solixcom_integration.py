"""www.solix.com integration: the WordPress form intake (key, observe-only, visitor linking), the GTM tag, solix.com
page paths in scoring, and Sol's solix.com knowledge sync. In-process against an in-memory Mongo; the live site is
never called (its REST API is stubbed). Invented people only."""
import asyncio
import os

import pytest
from fastapi.testclient import TestClient


_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


@pytest.fixture(scope="module")
def site_knowledge(isolated_app):
    import site_knowledge as sk  # reads database.db when it runs, so it uses this module's in-memory database
    return sk


KEY = "test-wp-intake-key"
URL = "/api/integrations/wordpress/submissions"


@pytest.fixture
def wp(app, monkeypatch):
    monkeypatch.setenv("WP_INTAKE_SECRET", KEY)
    monkeypatch.delenv("WP_INTAKE_ALERTS", raising=False)
    return TestClient(app[0].app)


# --- form intake --------------------------------------------------------------------------------------------------

def test_intake_needs_a_configured_key(app, monkeypatch):
    anon = TestClient(app[0].app)
    monkeypatch.delenv("WP_INTAKE_SECRET", raising=False)
    assert anon.post(URL, json={"type": "demo", "email": "a@example.com"}).status_code == 503
    monkeypatch.setenv("WP_INTAKE_SECRET", KEY)
    assert anon.post(URL, json={"type": "demo", "email": "a@example.com"}).status_code == 401
    assert anon.post(URL, json={"type": "demo", "email": "a@example.com"}, headers={"X-MarkHub-Key": "wrong"}).status_code == 401
    # The plugin's "Test connection": a right key with an empty body is a 422, and nothing is created.
    assert anon.post(URL, json={}, headers={"X-MarkHub-Key": KEY}).status_code == 422


def test_solixcom_leads_are_observed_without_a_second_alert_or_email(app, wp, monkeypatch):
    _, db = app
    import server
    calls = []

    async def fake_notify(doc):
        calls.append(("alert", doc["email"]))

    async def fake_deliver(doc, base):
        calls.append(("deliver", doc["email"]))

    monkeypatch.setattr(server, "notify_lead", fake_notify)
    monkeypatch.setattr(server, "deliver_for_submission", fake_deliver)
    r = wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={
        "type": "download", "form": "gated-download", "email": "dana.reyes@example.org", "name": "Dana Reyes", "company": "Example Org",
        "resource": "Enterprise Ai A Fourth Generation Data Platform", "resource_slug": "enterprise-ai-a-fourth-generation-data-platform",
        "source_page": "https://www.solix.com/resources/lg/white-papers/enterprise-ai-a-fourth-generation-data-platform/",
        "client_ip": "198.51.100.20"})
    assert r.status_code == 201, r.text
    stored = run(db.submissions.find_one({"email": "dana.reyes@example.org"}))
    assert stored["source"] == "solix.com" and stored["form"] == "gated-download" and "client_ip" not in stored
    assert calls == []  # solix.com already alerted sales and emailed the white paper
    # A lead is still created and scored from it.
    assert run(db.leads.find_one({"email": "dana.reyes@example.org"})) is not None

    monkeypatch.setenv("WP_INTAKE_ALERTS", "1")
    wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "demo", "form": "request-demo", "email": "sam.ortiz@example.org"})
    assert calls == [("alert", "sam.ortiz@example.org")]  # the alert can be switched on; the download email never is


def test_intake_links_the_lead_to_the_visitors_browsing(app, wp):
    _, db = app
    anon = TestClient(app[0].app)
    vid = "vis-solixcom-0001"
    beacon = {"visitor_id": vid, "session_id": "s1", "context": {"site": "www.solix.com", "landing": "/products/application-retirement-solution/"},
              "events": [{"type": "page_view", "path": "/products/application-retirement-solution/"},
                         {"type": "engaged", "path": "/products/application-retirement-solution/"}]}
    assert anon.post("/api/track", content=__import__("json").dumps(beacon), headers={"Content-Type": "text/plain", "X-Forwarded-For": "192.0.2.80"}).status_code == 204
    visitor = run(db.visitors.find_one({"id": vid}))
    assert visitor["product_scores"].get("application-retirement", 0) > 0
    r = wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "demo", "form": "request-demo", "email": "lee.chen@example.net",
                                                           "visitor_id": vid, "source_page": "https://www.solix.com/products/request-demo/"})
    assert r.status_code == 201
    lead = run(db.leads.find_one({"email": "lee.chen@example.net"}))
    assert vid in (lead.get("visitor_ids") or [])
    assert (lead.get("product_scores") or {}).get("application-retirement", 0) > 0


# --- the tag ------------------------------------------------------------------------------------------------------

def test_tag_is_served_for_gtm(app):
    r = TestClient(app[0].app).get("/api/markhub.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/javascript")
    assert "markhub_visitor_id" in r.text and "markhub_consent" in r.text


# --- solix.com paths in scoring -----------------------------------------------------------------------------------

def test_solixcom_paths_map_to_products_and_industries():
    import scoring
    assert scoring.topics_for_path("/products/application-retirement-solution/") == ["application-retirement"]
    assert scoring.topics_for_path("/products/data-sense/?utm_source=x") == ["data-sense"]
    assert scoring.topics_for_path("/solutions/oracle-ebusiness-suite/") == ["oracle-oebs-archiving"]
    assert scoring.topics_for_path("/products/enterprise-edition") == ["enterprise-edition"]  # the site's own paths still work
    assert scoring.industry_for_path("/solutions/banking/") == "financial-services"
    assert scoring.industry_for_path("/industries/healthcare") == "healthcare"
    for slugs in scoring.SOLIXCOM_PATHS.values():
        assert set(slugs) <= scoring.PRODUCTS
    assert set(scoring.SOLIXCOM_INDUSTRIES.values()) <= scoring.INDUSTRIES


# --- Sol's solix.com knowledge ------------------------------------------------------------------------------------

SITE = "https://www.solix.com"
BODY = "<h2>Why retire</h2><p>" + "Legacy applications cost money to keep running. " * 20 + "</p><h2>How</h2><p>" + "Archive then decommission. " * 40 + "</p>"


def _item(path, title="A page", body=BODY, modified="2026-11-20T00:00:00"):
    return {"link": SITE + path, "title": {"rendered": title}, "content": {"rendered": body}, "excerpt": {"rendered": "<p>Summary.</p>"},
            "modified_gmt": modified}


def test_page_filters_and_chunks(site_knowledge):
    assert site_knowledge.to_doc(_item("/products/application-retirement-solution/answers/what-is-sap/"), SITE, "pages") is None
    assert site_knowledge.to_doc(_item("/privacy-policy/"), SITE, "pages") is None
    assert site_knowledge.to_doc(_item("/x/", body="<p>tiny</p>"), SITE, "pages") is None
    assert site_knowledge.to_doc({**_item("/x/"), "link": "https://www.einpresswire.com/article/1"}, SITE, "posts") is None  # off-site news link
    doc = site_knowledge.to_doc(_item("/products/application-retirement-solution/", "Application Retirement"), SITE, "pages")
    chunks = site_knowledge.chunks_for(doc)
    assert chunks[0]["url"] == SITE + "/products/application-retirement-solution/" and chunks[0]["kind"] == "solixcom"
    assert len(chunks) >= 2 and all(len(c["text"]) <= 2600 for c in chunks)
    twins = [{"url": SITE + "/resources/lg/white-papers/a/"}, {"url": SITE + "/resources/white-papers/a/"}, {"url": SITE + "/resources/lg/ebooks/only-gated/"}]
    assert [d["url"] for d in site_knowledge.dedupe(twins)] == [SITE + "/resources/white-papers/a/", SITE + "/resources/lg/ebooks/only-gated/"]


def test_solixcom_pages_shard_by_path():
    import sol_search
    assert sol_search.shard_of({"url": SITE + "/products/data-ask/", "kind": "solixcom"}) == "products"
    assert sol_search.shard_of({"url": SITE + "/resources/ebooks/x/", "kind": "solixcom"}) == "resources"


def test_sync_stores_pages_and_a_full_pass_drops_removed_ones(app, site_knowledge, monkeypatch):
    _, db = app
    import migrate
    monkeypatch.setenv("SOL_WORDPRESS_SITES", SITE)
    monkeypatch.setenv("SOL_WORDPRESS_TYPES", "pages,kb")
    pages = {"pages": [_item("/products/application-retirement-solution/", "Application Retirement"), _item("/company/about/", "About Solix")],
             "kb": [_item("/kb/hipaa/", "HIPAA")]}
    seen_urls = []

    async def fake_json(client, url):
        seen_urls.append(url)
        wp_type = url.split("/wp/v2/")[1].split("?")[0]
        return pages[wp_type] if "page=1&" in url else []

    monkeypatch.setattr(migrate, "_json", fake_json)
    result = run(site_knowledge.sync(full=True))
    assert result["status"] == "ok" and result["stored"] == 3 and result["complete"], result
    assert run(db.site_pages.count_documents({})) == 3
    titles = {c["title"].split(":")[0] for c in run(site_knowledge.chunks())}
    assert {"Application Retirement", "About Solix", "HIPAA"} <= titles

    # The next daily run only asks for changes.
    seen_urls.clear()
    run(site_knowledge.sync())
    assert all("modified_after=" in u for u in seen_urls)

    # A page unpublished on solix.com is dropped by the next full pass ...
    pages["pages"] = pages["pages"][:1]
    run(site_knowledge.sync(full=True))
    assert run(db.site_pages.find_one({"url": SITE + "/company/about/"})) is None
    # ... but never by a pass that couldn't read everything.
    pages["pages"] = []

    async def broken(client, url):
        return None

    monkeypatch.setattr(migrate, "_json", broken)
    result = run(site_knowledge.sync(full=True))
    assert result["complete"] is False and run(db.site_pages.count_documents({})) == 2


def test_sync_status_is_for_staff(app, monkeypatch):
    admin, _ = app
    monkeypatch.setenv("SOL_WORDPRESS_SITES", SITE)
    r = admin.get("/api/admin/sol/site-knowledge")
    assert r.status_code == 200 and r.json()["sites"] == [SITE]
    assert TestClient(admin.app).get("/api/admin/sol/site-knowledge").status_code == 401


# --- page and asset map -------------------------------------------------------------------------------------------

def test_page_map_covers_pages_gated_twins_and_files():
    import scoring
    import site_map
    assert site_map.lookup("") is None and site_map.lookup("/no/such/page/") is None
    open_page = site_map.lookup("https://www.solix.com/resources/datasheets/data-ask/")
    assert open_page and open_page["products"][0] == "data-ask" and open_page["type"] == "datasheet" and open_page["stage"] == "decision"
    assert site_map.lookup("/resources/lg/datasheets/data-ask/")["products"][0] == "data-ask"  # the form page
    assert scoring.topics_for_path("/documents/datasheets/data-ask.pdf")[0] == "data-ask"  # the file itself
    assert scoring.topics_for_path("/kb/hipaa/") and scoring.industry_for_path("/kb/hipaa/") == "healthcare"
    # Address rules still win over the map.
    assert scoring.topics_for_path("/products/application-retirement-solution/") == ["application-retirement"]


def test_classify_and_free_text():
    import site_map
    c = site_map.classify("https://www.solix.com/resources/white-papers/sap-archiving-guide/", "Archive-first SAP S/4HANA migration")
    assert c["type"] == "white-paper" and c["stage"] == "consideration" and c["products"][0] == "sap-archiving" and "archiving" in c["lines"]
    assert site_map.products_for_text("Solix ECS for Accounts Payable") == ["enterprise-content-services"]
    assert site_map.lead_topics("", "", "data-ask")[0] == "data-ask"


def test_solixcom_lead_gets_its_product_line_from_the_page(app, wp):
    _, db = app
    r = wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={
        "type": "download", "form": "gated-download", "email": "ria.patel@example.org",
        "source_page": "https://www.solix.com/resources/lg/datasheets/data-ask/", "resource_slug": "data-ask"})
    assert r.status_code == 201, r.text
    lead = run(db.leads.find_one({"email": "ria.patel@example.org"}))
    assert (lead.get("product_scores") or {}).get("data-ask", 0) > 0


# --- client address behind AWS CloudFront ----------------------------------------------------------------------------

def test_cloudfront_viewer_address_loses_its_port(monkeypatch):
    import client_ip
    from starlette.requests import Request
    monkeypatch.setenv("CLIENT_IP_HEADER", "CloudFront-Viewer-Address")

    def req(value):
        return Request({"type": "http", "headers": [(b"cloudfront-viewer-address", value.encode())], "client": ("10.0.0.1", 1), "method": "GET", "path": "/"})

    assert client_ip.client_ip(req("198.51.100.7:46532")) == "198.51.100.7"
    assert client_ip.client_ip(req("2001:db8::1:46532")) == "2001:db8::1"
    assert client_ip.client_ip(req("2001:db8::4:443")) == "2001:db8::4"  # looks like an address, but the port is there
    monkeypatch.setenv("CLIENT_IP_HEADER", "X-Real-IP")  # other headers: only an unmistakable port is removed

    def real(value):
        return Request({"type": "http", "headers": [(b"x-real-ip", value.encode())], "client": ("10.0.0.1", 1), "method": "GET", "path": "/"})

    assert client_ip.client_ip(real("2001:db8::3")) == "2001:db8::3" and client_ip.client_ip(real("203.0.113.9:8080")) == "203.0.113.9"


# --- internal traffic from solix.com --------------------------------------------------------------------------------

def _internal_settings(db, **over):
    import cache
    run(db.settings.update_one({"key": "internal_traffic"}, {"$set": {"key": "internal_traffic", "enabled": True,
        "ip_ranges": [{"cidr": "203.0.113.0/24", "label": "Test office"}], **over}}, upsert=True))
    cache.bump("internal")
    cache.clear()


def test_a_solixcom_form_from_the_office_network_is_internal(app, wp):
    _, db = app
    _internal_settings(db)
    r = wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "demo", "form": "request-demo", "email": "tester@gmail.example",
                                                           "client_ip": "203.0.113.44"})
    assert r.status_code == 201
    sub = run(db.submissions.find_one({"email": "tester@gmail.example"}))
    assert sub["internal"] is True and sub["internal_reason"]["kind"] == "ip" and "client_ip" not in sub


def test_a_solixcom_form_from_a_marked_browser_is_internal(app, wp):
    _, db = app
    _internal_settings(db)
    wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "contact", "form": "contact-sales", "email": "qa.home@outlook.example",
                                                       "client_ip": "198.51.100.200", "internal_device": True})
    sub = run(db.submissions.find_one({"email": "qa.home@outlook.example"}))
    assert sub["internal"] is True and sub["internal_reason"]["kind"] == "device"
    # A real prospect from elsewhere stays counted.
    wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "contact", "form": "contact-sales", "email": "buyer@prospect.example",
                                                       "client_ip": "198.51.100.201"})
    assert not run(db.submissions.find_one({"email": "buyer@prospect.example"})).get("internal")


def test_solixcom_browsing_from_a_marked_browser_is_internal(app):
    _, db = app
    _internal_settings(db)
    anon = TestClient(app[0].app)
    beacon = {"visitor_id": "vis-staff-0001", "session_id": "s9", "context": {"site": "www.solix.com", "internal": 1},
              "events": [{"type": "page_view", "path": "/products/data-ask/"}]}
    assert anon.post("/api/track", content=__import__("json").dumps(beacon), headers={"Content-Type": "text/plain", "X-Forwarded-For": "198.51.100.77"}).status_code == 204
    assert run(db.visitors.find_one({"id": "vis-staff-0001"}))["internal"] is True


# --- sandbox / staging copies of solix.com ---------------------------------------------------------------------------

def test_sandbox_hosts_are_recognised_and_the_live_site_is_not(monkeypatch):
    import internal_traffic as it
    monkeypatch.delenv("MARKHUB_TEST_SITES", raising=False)
    for host in ("http://100.59.114.135/solix.com/products/x/", "100.59.114.135", "localhost:8080", "[2001:db8::1]:443",
                 "staging.solix.com", "solix-sandbox.example.net", "uat2.solix.com", "dev.solix.com", "wp.local"):
        assert it.sandbox_reason(host)["kind"] == "test_site", host
    for host in ("www.solix.com", "https://www.solix.com/products/request-demo/", "solix.com", "akshatsingh-solix.github.io",
                 "latest.example.com", "devices.example.com", "", None):
        assert it.sandbox_reason(host) is None, host
    assert it.sandbox_reason("www.solix.com", "sandbox")["kind"] == "test_site"  # the plugin's word wins
    assert it.sandbox_reason("cms.example.com", "production") is None
    monkeypatch.setenv("MARKHUB_TEST_SITES", "cms.example.com")
    assert it.sandbox_reason("https://cms.example.com/x")["kind"] == "test_site"


def test_a_sandbox_form_is_stored_as_test_traffic_with_its_product_line(app, wp):
    _, db = app
    _internal_settings(db, enabled=False)  # applies even with the internal-traffic rules switched off
    r = wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={
        "type": "demo", "form": "request-demo", "email": "sandbox.tester@gmail.example", "environment": "sandbox",
        "source_page": "http://100.59.114.135/solix.com/products/application-retirement-solution/",
        "page_path": "/products/application-retirement-solution/"})
    assert r.status_code == 201, r.text
    sub = run(db.submissions.find_one({"email": "sandbox.tester@gmail.example"}))
    assert sub["internal"] is True and sub["internal_reason"]["kind"] == "test_site" and sub["environment"] == "sandbox"
    lead = run(db.leads.find_one({"email": "sandbox.tester@gmail.example"}))
    assert lead["internal"] is True
    assert any(v > 0 for v in (lead.get("product_scores") or {}).values())  # the sub-folder path still maps
    _internal_settings(db, enabled=True)


def test_an_older_plugin_on_a_sandbox_is_caught_by_its_address(app, wp):
    _, db = app
    wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "contact", "form": "contact-sales", "email": "old.plugin@outlook.example",
                                                       "source_page": "http://100.59.114.135/solix.com/company/contact-sales/"})
    assert run(db.submissions.find_one({"email": "old.plugin@outlook.example"}))["internal_reason"]["kind"] == "test_site"


def test_live_site_forms_still_count(app, wp):
    _, db = app
    wp.post(URL, headers={"X-MarkHub-Key": KEY}, json={"type": "demo", "form": "request-demo", "email": "cio@bigbank.example",
                                                       "environment": "production", "client_ip": "198.51.100.9",
                                                       "source_page": "https://www.solix.com/products/request-demo/", "page_path": "/products/request-demo/"})
    sub = run(db.submissions.find_one({"email": "cio@bigbank.example"}))
    assert not sub.get("internal") and sub["environment"] == "production"


def test_sandbox_browsing_is_test_traffic(app):
    _, db = app
    anon = TestClient(app[0].app)
    dumps = __import__("json").dumps
    for vid, ctx in (("vis-sandbox-001", {"site": "100.59.114.135"}), ("vis-forced-0001", {"site": "cms.example.com", "test": 1})):
        beacon = {"visitor_id": vid, "session_id": "s1", "context": ctx, "events": [{"type": "page_view", "path": "/products/data-ask/"}]}
        assert anon.post("/api/track", content=dumps(beacon), headers={"Content-Type": "text/plain", "X-Forwarded-For": "198.51.100.78"}).status_code == 204
        v = run(db.visitors.find_one({"id": vid}))
        assert v["internal"] is True and v["internal_reason"]["kind"] == "test_site", vid
    live = {"visitor_id": "vis-prospect-01", "session_id": "s2", "context": {"site": "www.solix.com"}, "events": [{"type": "page_view", "path": "/products/data-ask/"}]}
    anon.post("/api/track", content=dumps(live), headers={"Content-Type": "text/plain", "X-Forwarded-For": "198.51.100.79"})
    assert not run(db.visitors.find_one({"id": "vis-prospect-01"})).get("internal")


# --- privacy: data minimisation, Global Privacy Control, retention -------------------------------------------------

def test_referrer_keeps_only_site_and_path_and_gpc_skips_the_network_lookup(app, monkeypatch):
    _, db = app
    import radar_visitors
    calls = []
    monkeypatch.setattr(radar_visitors, "schedule", lambda *a, **k: calls.append(a))
    anon = TestClient(app[0].app)
    dumps = __import__("json").dumps
    beacon = {"visitor_id": "vis-gpc-000001", "session_id": "g1", "events": [{"type": "page_view", "path": "/products/data-ask/"}],
              "context": {"site": "www.solix.com", "gpc": 1, "referrer": "https://mail.example/read?email=jane%40corp.example#x"}}
    anon.post("/api/track", content=dumps(beacon), headers={"Content-Type": "text/plain", "X-Forwarded-For": "198.51.100.90"})
    v = run(db.visitors.find_one({"id": "vis-gpc-000001"}))
    assert v["first_touch"]["referrer"] == "https://mail.example/read" and calls == []
    beacon.update(visitor_id="vis-nogpc-00001", context={"site": "www.solix.com"})
    anon.post("/api/track", content=dumps(beacon), headers={"Content-Type": "text/plain", "X-Forwarded-For": "198.51.100.91"})
    assert len(calls) == 1


def test_anonymous_profiles_are_purged_after_13_months_but_leads_keep_theirs(app):
    _, db = app
    from intent import purge_anonymous_visitors
    old = "2025-01-01T00:00:00+00:00"
    run(db.visitors.insert_many([{"id": "vis-old-anon01", "lead_id": None, "last_seen": old},
                                 {"id": "vis-old-lead01", "lead_id": "lead-x", "last_seen": old},
                                 {"id": "vis-recent-001", "lead_id": None, "last_seen": "2099-01-01T00:00:00+00:00"}]))
    run(db.events.insert_one({"id": "ev-old", "visitor_id": "vis-old-anon01", "type": "page_view"}))
    assert run(purge_anonymous_visitors()) >= 1
    assert run(db.visitors.find_one({"id": "vis-old-anon01"})) is None and run(db.events.find_one({"id": "ev-old"})) is None
    assert run(db.visitors.find_one({"id": "vis-old-lead01"})) and run(db.visitors.find_one({"id": "vis-recent-001"}))
