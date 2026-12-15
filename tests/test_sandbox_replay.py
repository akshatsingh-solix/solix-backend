"""Replay of the first real sandbox test (15 Dec 2026): the MarkHub Connector on http://100.59.114.135/solix.com/
forwarded two contact-sales forms and one gated download, each logged "sent". They must land in MarkHub as test
traffic: hidden from the default view and the numbers, shown under Internal > Only. Invented people only."""
import time

import pytest
from fastapi.testclient import TestClient

KEY = "test-wp-intake-key"
URL = "/api/integrations/wordpress/submissions"
SANDBOX = "http://100.59.114.135/solix.com"


@pytest.fixture
def client(isolated_app, monkeypatch):
    monkeypatch.setenv("WP_INTAKE_SECRET", KEY)
    return TestClient(isolated_app[0].app)


def _admin(client):
    r = client.post("/api/auth/login", json={"email": "admin@example.com", "password": "AdminPass!1"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _plugin_post(client, body):
    r = client.post(URL, headers={"X-MarkHub-Key": KEY}, json=body)
    assert r.status_code == 201, r.text  # what the plugin logs as "sent"
    return r.json()


def test_sandbox_submissions_are_stored_and_visible_under_internal_only(client):
    _plugin_post(client, {"type": "contact", "form": "contact-sales", "environment": "sandbox", "email": "qa.one@sandbox-replay.example",
                          "name": "QA One", "company": "Replay Org", "interest": "Data Archiving",
                          "source_page": SANDBOX + "/company/contact-us/", "page_path": "/company/contact-us/", "client_ip": "203.0.113.7"})
    _plugin_post(client, {"type": "download", "form": "gated-download", "environment": "sandbox", "email": "qa.two@sandbox-replay.example",
                          "name": "QA Two", "company": "Replay Org", "resource_slug": "data-ask",
                          "source_page": SANDBOX + "/resources/lg/datasheets/data-ask/", "page_path": "/resources/lg/datasheets/data-ask/",
                          "client_ip": "203.0.113.7"})
    h = _admin(client)

    def subs(view):
        r = client.get("/api/admin/submissions", params={"internal": view, "q": "sandbox-replay"}, headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        items = body["items"] if isinstance(body, dict) else body
        return [s for s in items if "sandbox-replay" in s.get("email", "")]

    only = subs("only")
    assert {s["email"] for s in only} == {"qa.one@sandbox-replay.example", "qa.two@sandbox-replay.example"}
    assert all(s["internal"] and s["internal_reason"]["kind"] == "test_site" for s in only)
    assert subs("exclude") == []  # the default view hides them, by design

    # Leads: created (scoring runs in the background), test-flagged, product resolved from the sandbox page path.
    deadline = time.time() + 3
    while time.time() < deadline:
        r = client.get("/api/admin/leads", params={"internal": "only", "q": "sandbox-replay"}, headers=h).json()
        leads = [l for l in r["items"] if "sandbox-replay" in l.get("email", "")]
        if len(leads) == 2:
            break
        time.sleep(0.1)
    assert len(leads) == 2 and all(l.get("internal") for l in leads)
    hidden = client.get("/api/admin/leads", params={"internal": "exclude", "q": "sandbox-replay"}, headers=h).json()
    assert [l for l in hidden["items"] if "sandbox-replay" in l.get("email", "")] == []
