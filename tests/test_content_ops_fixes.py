"""Content, SEO, migration, events and outbox fixes (spec §9): gated text stays behind the form, /unlock only for the
item the form was for, the public content list pages past 200, read-only staff never spend Semrush units, editors
can preview and cancel migrations, promo use counts survive a settings save, and the outbox never resends or
double-queues. In-process against an in-memory Mongo; invented data only."""
import asyncio
import os
import uuid

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")

import pytest
from fastapi.testclient import TestClient

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


def _user(admin, email, role):
    r = admin.post("/api/admin/users", json={"email": email, "name": "Test Person", "role": role})
    assert r.status_code == 201, r.text
    c = TestClient(admin.app)
    tok = c.post("/api/auth/login", json={"email": email, "password": r.json()["temporary_password"]}, headers={"X-Forwarded-For": "192.0.2.90"})
    c.headers.update({"Authorization": f"Bearer {tok.json()['access_token']}"})
    return c


def _publish(admin, **doc):
    item = admin.post("/api/admin/content", json=doc)
    assert item.status_code in (200, 201), item.text
    assert admin.post(f"/api/admin/content/{item.json()['id']}/publish", json={}).status_code == 200
    import cache
    cache.bump("content")
    return item.json()


# --- gated content -------------------------------------------------------------------------------------------------

BODY = "## Why\n\nFirst block.\n\nSecond block.\n\nThird block.\n\nThe part behind the form."


def test_gated_text_is_not_public(app):
    admin, _ = app
    _publish(admin, title="Gated archive guide", type="whitepaper", slug="gated-archive-guide", summary="S.", body=BODY, gated=True)
    anon = TestClient(admin.app)
    one = anon.get("/api/content/gated-archive-guide").json()
    assert one["body_gated"] is True and "behind the form" not in one["body"] and one["body"].startswith("## Why")
    listed = next(i for i in anon.get("/api/content", params={"full": "true"}).json()["items"] if i["slug"] == "gated-archive-guide")
    assert "behind the form" not in listed["body"]


def test_unlock_needs_a_form_for_this_item(app):
    admin, _ = app
    anon = TestClient(admin.app)
    other = anon.post("/api/submissions", json={"type": "download", "email": "reader1@corp.example", "resource_slug": "something-else"},
                      headers={"X-Forwarded-For": "198.51.100.60"}).json()
    assert anon.post("/api/content/gated-archive-guide/unlock", json={"submission_id": other["id"]}).status_code == 403
    mine = anon.post("/api/submissions", json={"type": "download", "email": "reader2@corp.example", "resource_slug": "gated-archive-guide"},
                     headers={"X-Forwarded-For": "198.51.100.61"}).json()
    r = anon.post("/api/content/gated-archive-guide/unlock", json={"submission_id": mine["id"]})
    assert r.status_code == 200 and "behind the form" in r.json()["body"] and "url" not in r.json()


def test_public_list_pages_past_one_page(app):
    _, db = app
    import cache
    now = "2026-01-01T00:00:00+00:00"
    run(db.content.insert_many([{"id": str(uuid.uuid4()), "slug": f"bulk-item-{i:04d}", "type": "blog", "title": f"Bulk item {i}", "status": "published",
                                 "publish_at": now, "published_at": now, "updated_at": now, "body": "x"} for i in range(1205)]))
    cache.bump("content")
    anon = TestClient(app[0].app)
    first = anon.get("/api/content").json()
    assert len(first["items"]) == 1000 and first["total"] >= 1205
    second = anon.get("/api/content", params={"offset": 1000}).json()
    slugs = {i["slug"] for i in first["items"]} | {i["slug"] for i in second["items"]}
    assert all(f"bulk-item-{i:04d}" in slugs for i in range(1205))
    run(db.content.delete_many({"slug": {"$regex": "^bulk-item-"}}))
    cache.bump("content")


# --- SEO -----------------------------------------------------------------------------------------------------------

def test_read_only_staff_never_spend_semrush_units(app, monkeypatch):
    admin, db = app
    import seo
    calls = []

    class Fake:
        def __init__(self, *_a, **_k):
            pass

        async def report(self, *a, **k):
            calls.append(a[0])
            return []
    monkeypatch.setattr(seo, "semrush_client", lambda client: Fake())
    viewer = _user(admin, "seo.viewer@example.com", "viewer")
    assert viewer.get("/api/admin/seo/url", params={"url": "https://www.solix.com/x"}).status_code == 403
    assert viewer.get("/api/admin/seo/keyword", params={"phrase": "data archiving"}).status_code == 403
    assert viewer.get("/api/admin/seo/topics", params={"refresh": "true"}).status_code == 403
    assert calls == []
    # An editor looks it up once; the viewer then reads the cached copy without a new call.
    editor = _user(admin, "seo.editor@example.com", "editor")
    assert editor.get("/api/admin/seo/url", params={"url": "https://www.solix.com/x"}).status_code == 200
    n = len(calls)
    assert viewer.get("/api/admin/seo/url", params={"url": "https://www.solix.com/x"}).status_code == 200
    assert len(calls) == n


# --- migrations ----------------------------------------------------------------------------------------------------

def test_editors_can_preview_and_cancel_migrations(app):
    admin, _ = app
    editor = _user(admin, "mig.editor@example.com", "editor")
    r = editor.post("/api/admin/migrations/preview", json={"source": "file", "records": [{"title": "Imported post", "body": "Hello there."}]})
    assert r.status_code == 200, r.text
    assert editor.post("/api/admin/migrations/no-such-job/cancel").status_code == 409  # reached the handler, not hidden
    # Starting one is still the owner's core control.
    assert editor.post("/api/admin/migrations", json={"source": "file", "records": [{"title": "X", "body": "Y"}]}).status_code == 404


# --- events --------------------------------------------------------------------------------------------------------

def test_saving_event_settings_keeps_promo_use_counts(app):
    admin, db = app
    slug = "empower-2026"
    ev = admin.get(f"/api/admin/events/{slug}").json()
    ev["promo_codes"] = [{"code": "keepcount", "percent_off": 10, "active": True, "max_uses": 5}]
    assert admin.put(f"/api/admin/events/{slug}", json=ev).status_code == 200
    run(db.event_configs.update_one({"slug": slug, "promo_codes.code": "KEEPCOUNT"}, {"$inc": {"promo_codes.$.uses": 3}}))
    stale = admin.get(f"/api/admin/events/{slug}").json()
    stale["promo_codes"] = [{"code": "keepcount", "percent_off": 15, "active": True, "uses": 0}]  # an older form, no max_uses
    assert admin.put(f"/api/admin/events/{slug}", json=stale).status_code == 200
    promo = run(db.event_configs.find_one({"slug": slug}))["promo_codes"][0]
    assert promo["uses"] == 3 and promo["max_uses"] == 5 and promo["percent_off"] == 15


# --- outbox --------------------------------------------------------------------------------------------------------

def test_outbox_retry_never_resends_and_keys_queue_once(app):
    admin, db = app
    import ops
    run(ops.ensure_outbox_index())
    assert "key_unique" in run(db.ops_outbox.index_information())

    async def both():
        return await asyncio.gather(*(ops.enqueue("slack", "message", {"channel": "pipeline", "text": "hi"}, key="dup-key-1") for _ in range(4)))
    made = run(both())
    assert sum(1 for m in made if m) == 1 and run(db.ops_outbox.count_documents({"key": "dup-key-1"})) == 1
    for status in ("sent", "skipped", "pending"):
        iid = str(uuid.uuid4())
        run(db.ops_outbox.insert_one({"id": iid, "target": "slack", "event": "m", "payload": {}, "key": None, "status": status, "attempts": 1,
                                      "next_attempt_at": "2026-01-01T00:00:00+00:00", "created_at": "2026-01-01T00:00:00+00:00"}))
        assert admin.post(f"/api/admin/ops/outbox/{iid}/retry").status_code == 409
        assert run(db.ops_outbox.find_one({"id": iid}))["status"] == status
    failed = str(uuid.uuid4())
    run(db.ops_outbox.insert_one({"id": failed, "target": "slack", "event": "m", "payload": {"channel": "nowhere"}, "key": None, "status": "failed",
                                  "attempts": 5, "next_attempt_at": "2026-01-01T00:00:00+00:00", "created_at": "2026-01-01T00:00:00+00:00"}))
    assert admin.post(f"/api/admin/ops/outbox/{failed}/retry").status_code == 200
    assert run(db.ops_outbox.find_one({"id": failed}))["status"] in ("skipped", "sent", "pending")
    assert admin.post("/api/admin/ops/outbox/missing-id/retry").status_code == 404
