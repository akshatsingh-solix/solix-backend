"""File storage: request signing matches AWS's published Signature Version 4 examples; files move out of the database
and are served from the bucket."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import hashlib
from datetime import datetime, timezone

import pytest

import filestore as fs

AK, SK = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
WHEN = datetime(2013, 5, 24, tzinfo=timezone.utc)
_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


def test_presigned_get_matches_aws_example():
    q = fs.presign("GET", "examplebucket.s3.amazonaws.com", "/test.txt", access_key=AK, secret=SK, region="us-east-1", when=WHEN, expires=86400)
    assert q.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


def test_signed_get_matches_aws_example():
    h = fs.sign_headers("GET", "examplebucket.s3.amazonaws.com", "/test.txt", {"Range": "bytes=0-9"}, fs.EMPTY_SHA, access_key=AK, secret=SK,
                        region="us-east-1", when=WHEN)
    assert h["authorization"].endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


def test_signed_put_matches_aws_example():
    body = b"Welcome to Amazon S3."
    h = fs.sign_headers("PUT", "examplebucket.s3.amazonaws.com", "/test%24file.text",
                        {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"}, hashlib.sha256(body).hexdigest(),
                        access_key=AK, secret=SK, region="us-east-1", when=WHEN)
    assert h["authorization"].endswith("Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd")


# --- With a stand-in bucket -----------------------------------------------------------------------------------------

class FakeBucket:
    def __init__(self):
        self.objects, self.fail_put = {}, False

    async def request(self, cfg, method, key, data=b"", content_type=None, timeout=120):
        import httpx
        if method == "PUT":
            if self.fail_put:
                return httpx.Response(500, text="down")
            self.objects[key] = bytes(data)
            return httpx.Response(200)
        if method in ("GET", "HEAD"):
            if key not in self.objects:
                return httpx.Response(404)
            body = self.objects[key]
            return httpx.Response(200, content=body if method == "GET" else b"", headers={"content-length": str(len(body))})
        self.objects.pop(key, None)
        return httpx.Response(204)


@pytest.fixture()
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr(fs, "_request", b.request)
    return b


@pytest.fixture(scope="module")
def app(isolated_app):
    return isolated_app


def connect(client):
    r = client.put("/api/admin/storage/files", json={"endpoint": "https://acct.r2.example.com/", "bucket": "markhub", "access_key": "AK-test",
                                                     "secret": "made-up-secret"})
    assert r.status_code == 200, r.text
    cfg = r.json()["config"]
    assert cfg["ready"] and cfg["has_secret"] and "secret" not in cfg and "secret_enc" not in cfg
    return cfg


def pdf(n):
    return b"%PDF-1.4\n" + (b"x" * n) + f"{n}".encode()


def test_files_move_out_and_are_still_served(app, bucket):
    client, db = app
    import content
    # Two files already in the database (the state before file storage is connected)
    before = [run(content.store_file(pdf(i * 1000), f"guide-{i}.pdf", "admin@example.com")) for i in (1, 2)]
    img = run(content.store_file(b"\x89PNG\r\n\x1a\n" + b"p" * 500, "logo.png", "admin@example.com"))
    assert run(db.files.count_documents({"data": {"$exists": True}})) == 3 and not bucket.objects
    run(db.content.insert_one({"id": "c1", "slug": "fs-c1", "file_id": before[0]["id"], "status": "published", "publish_at": "2000-01-01T00:00:00Z"}))

    connect(client)
    st = client.get("/api/admin/storage/files").json()["status"]
    assert st["in_database"] == 3 and st["in_storage"] == 0
    # one file arrives damaged: it stays where it is
    run(db.files.update_one({"id": before[1]["id"]}, {"$set": {"sha256": "0" * 64}}))
    out = client.post("/api/admin/storage/files/move").json()
    assert out["moved"] == 2 and out["failed"] == 1
    moved = run(db.files.find_one({"id": before[0]["id"]}))
    assert "data" not in moved and moved["store"] == "s3" and bucket.objects[moved["key"]] == pdf(1000)
    assert run(db.files.find_one({"id": before[1]["id"]}))["data"]  # the damaged one is still in the database

    # Served: a redirect to a signed link, after the usual access checks
    r = client.get(f"/api/files/{before[0]['id']}/guide-1.pdf", follow_redirects=False)
    assert r.status_code == 302 and "X-Amz-Signature=" in r.headers["location"] and "acct.r2.example.com/markhub/markhub/files/" in r.headers["location"]
    assert "response-content-disposition=inline" in r.headers["location"]
    r = client.get(f"/api/files/{img['id']}/logo.png", follow_redirects=False)
    assert r.status_code == 302
    # read() fetches the bytes back (email attachments)
    assert run(fs.read(moved)) == pdf(1000)


def test_gated_documents_stay_gated_after_the_move(app, bucket):
    client, db = app
    import content
    connect(client)
    f = run(content.store_file(pdf(4321), "gated.pdf", "admin@example.com"))
    assert f["store"] == "s3" and "data" not in run(db.files.find_one({"id": f["id"]}))  # new uploads go straight to storage
    run(db.content.insert_one({"id": "g1", "slug": "fs-g1", "file_id": f["id"], "gated": True, "status": "published", "publish_at": "2000-01-01T00:00:00Z"}))
    import server
    from fastapi.testclient import TestClient
    anon = TestClient(server.app)
    assert anon.get(f"/api/files/{f['id']}/gated.pdf", follow_redirects=False).status_code == 403
    signed = content._signed(f["id"], 600)
    assert anon.get(f"/api/files/{f['id']}/gated.pdf", params={"t": signed}, follow_redirects=False).status_code == 302


def test_upload_falls_back_to_the_database_when_storage_fails(app, bucket):
    client, db = app
    import content
    connect(client)
    bucket.fail_put = True
    f = run(content.store_file(pdf(777), "fallback.pdf", "admin@example.com"))
    assert "store" not in f and run(db.files.find_one({"id": f["id"]}))["data"]
    r = client.get(f"/api/files/{f['id']}/fallback.pdf", params={"t": content._signed(f["id"], 600)})
    assert r.status_code == 200 and r.content == pdf(777)


def test_connection_test_and_owner_only(app, bucket):
    client, db = app
    connect(client)
    assert client.post("/api/admin/storage/files/test").json() == {"ok": True, "error": None}
    assert client.put("/api/admin/storage/files", json={"endpoint": "http://insecure.example.com"}).status_code == 422
    import server
    from fastapi.testclient import TestClient
    assert TestClient(server.app).get("/api/admin/storage/files").status_code == 401
    a = client.post("/api/admin/users", json={"email": "files.admin@example.com", "name": "Files Admin", "role": "admin"})
    assert a.status_code == 201, a.text
    other = TestClient(server.app)
    tok = other.post("/api/auth/login", json={"email": "files.admin@example.com", "password": a.json()["temporary_password"]}).json()["access_token"]
    other.headers.update({"Authorization": f"Bearer {tok}"})
    assert other.get("/api/admin/storage/files").status_code == 404
    assert other.put("/api/admin/storage/files", json={"bucket": "x"}).status_code == 404


def test_region_comes_from_the_address_for_backblaze_and_s3():
    assert fs.region_for("https://s3.us-west-004.backblazeb2.com", "") == "us-west-004"
    assert fs.region_for("https://s3.eu-central-003.backblazeb2.com", "auto") == "eu-central-003"
    assert fs.region_for("https://s3.ap-south-1.amazonaws.com", "") == "ap-south-1"
    assert fs.region_for("https://acct.r2.cloudflarestorage.com", "") == "auto"
    assert fs.region_for("https://s3.us-west-004.backblazeb2.com", "us-east-1") == "us-east-1"  # typed in: kept


def test_endpoint_with_a_path_is_kept_for_supabase():
    cfg = {"endpoint": "https://proj.supabase.co/storage/v1/s3", "bucket": "markhub", "access_key": "AK", "secret": "S", "region": "ap-south-1"}
    url, host, uri = fs._addr(cfg, "markhub/files/ab/abc")
    assert host == "proj.supabase.co" and uri == "/storage/v1/s3/markhub/markhub/files/ab/abc" and url == "https://" + host + uri
    link = fs.signed_url(cfg, "markhub/files/ab/abc", filename="a.pdf", content_type="application/pdf")
    assert link.startswith("https://proj.supabase.co/storage/v1/s3/markhub/") and "X-Amz-Credential=AK%2F" in link and "%2Fap-south-1%2Fs3%2F" in link


def test_connection_errors_in_plain_words():
    assert "secret" in fs._plain("storage refused the upload (403): <Code>SignatureDoesNotMatch</Code>")
    assert "bucket" in fs._plain("<Code>NoSuchBucket</Code>").lower()


def test_backblaze_endpoint_pasted_without_https(app, bucket):
    client, db = app
    r = client.put("/api/admin/storage/files", json={"endpoint": "s3.us-west-004.backblazeb2.com", "bucket": "solix-files", "access_key": "004keyid",
                                                     "secret": "made-up-application-key", "region": ""})
    cfg = r.json()["config"]
    assert cfg["endpoint"] == "https://s3.us-west-004.backblazeb2.com" and cfg["region"] == "us-west-004" and cfg["ready"]
    assert client.post("/api/admin/storage/files/test").json()["ok"]


class Blocked(Exception):
    code = 8000


def test_rescue_when_atlas_blocks_writes(app, bucket, monkeypatch):
    """Writes refused: every file is copied and checked, the list is saved in the bucket, the collection is dropped,
    files keep being served, and the records come back once writes are allowed."""
    client, db = app
    import content
    run(db.files.drop())
    fs._manifest.clear(); fs._state.update(checked=True, phase=None, error=None)
    run(db.settings.delete_one({"key": "filestore"}))  # not connected yet: uploads land in the database
    stored = [run(content.store_file(pdf(5000 + i), f"r{i}.pdf", "admin@example.com")) for i in range(3)]  # before connecting: in the DB
    img = run(content.store_file(b"\x89PNG\r\n\x1a\n" + b"q" * 300, "r.png", "admin@example.com"))
    connect(client)
    cls = type(db.files)
    real_update, real_insert = cls.update_one, cls.insert_many
    blocked = {"on": True}

    async def update_one(self, *a, **k):
        if blocked["on"] and self.name == "files":
            raise Blocked("you are over your space quota")
        return await real_update(self, *a, **k)

    async def insert_many(self, *a, **k):
        if blocked["on"] and self.name == "files":
            raise Blocked("you are over your space quota")
        return await real_insert(self, *a, **k)
    monkeypatch.setattr(cls, "update_one", update_one)
    monkeypatch.setattr(cls, "insert_many", insert_many)

    out = run(fs.offload(limit=25))
    assert out["rescue"]["ok"] and out["rescue"]["files"] == 4 and out["rescue"]["restored"] is False
    assert run(db.files.count_documents({})) == 0  # space freed
    assert fs.MANIFEST_KEY in bucket.objects and len(fs._manifest) == 4
    for f in stored:
        assert bucket.objects[fs.key_for(f)] == pdf(5000 + stored.index(f))
    # still served while waiting
    r = client.get(f"/api/files/{img['id']}/r.png", follow_redirects=False)
    assert r.status_code == 302
    assert fs.rescue_state()["phase"] == "restoring" and fs.rescue_state()["waiting"] == 4

    # after a restart: the manifest is read back from the bucket
    fs._manifest.clear(); fs._state.update(checked=False, phase=None)
    assert run(fs.restore()) is False and len(fs._manifest) == 4
    blocked["on"] = False
    assert run(fs.restore()) is True
    assert run(db.files.count_documents({"store": "s3", "data": {"$exists": False}})) == 4
    assert fs.MANIFEST_KEY not in bucket.objects and not fs._manifest
    assert client.get(f"/api/files/{img['id']}/r.png", follow_redirects=False).status_code == 302


def test_rescue_removes_nothing_when_a_file_cannot_be_checked(app, bucket):
    client, db = app
    import content
    run(db.files.drop())
    fs._manifest.clear(); fs._state.update(checked=True, phase=None, error=None)
    run(db.settings.delete_one({"key": "filestore"}))
    f = run(content.store_file(pdf(9100), "bad.pdf", "admin@example.com"))
    run(db.files.update_one({"id": f["id"]}, {"$set": {"sha256": "1" * 64}}))
    connect(client)
    out = run(fs.rescue())
    assert not out["ok"] and run(db.files.count_documents({})) == 1 and fs.MANIFEST_KEY not in bucket.objects


def test_storage_counts_every_database_and_reports_blocked_writes(app, monkeypatch):
    client, db = app
    import storage

    async def dbs():
        return [{"name": db.name, "used_bytes": 30 * storage.MB, "mb": 30.0, "current": True},
                {"name": "old_copy", "used_bytes": 200 * storage.MB, "mb": 200.0, "current": False}]
    monkeypatch.setattr(storage, "databases", dbs)
    storage._cache["value"] = None
    body = client.get("/api/admin/storage").json()
    assert body["usage"]["other_databases_mb"] == 200.0 and body["usage"]["used_mb"] >= 200 and body["writes_blocked"] is False
    assert client.post("/api/admin/storage/databases/delete", json={"name": db.name, "confirm": db.name}).status_code == 422
    assert client.post("/api/admin/storage/databases/delete", json={"name": "old_copy", "confirm": "nope"}).status_code == 422
    assert client.post("/api/admin/storage/databases/delete", json={"name": "admin", "confirm": "admin"}).status_code == 422
