"""Files outside the database: S3-compatible storage (Cloudflare R2, Amazon S3, Backblaze B2, Google Cloud Storage
with HMAC keys).

Uploaded and migrated files (PDFs, images, Office documents) used to be kept inside MongoDB, and 401 of them filled
the 512 MB plan. With a bucket connected:

* new uploads go to the bucket; the database keeps only the file's record (name, type, size, checksum, key);
* files already in the database are moved across in small batches by the ops loop, each one checked (size and
  checksum) before its copy in the database is removed;
* `/api/files/...` links stay the same: the API checks access exactly as before, then redirects to a short-lived
  signed address on the bucket. Email attachments are read from the bucket.

If the bucket can't be reached, uploads fall back to the database, so nothing is lost.

Requests are signed with AWS Signature Version 4 (path-style addresses), written here to avoid a large dependency;
`tests/test_filestore.py` checks it against AWS's published examples.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import hmac
import logging
import os
import re
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

import database

logger = logging.getLogger("solix.filestore")
EMPTY_SHA = hashlib.sha256(b"").hexdigest()


# --- Signature Version 4 -------------------------------------------------------------------------------------------

def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _signing_key(secret: str, day: str, region: str, service: str = "s3") -> bytes:
    k = _hmac(("AWS4" + secret).encode(), day)
    k = _hmac(k, region)
    k = _hmac(k, service)
    return _hmac(k, "aws4_request")


def _q(s: str, safe: str = "-_.~") -> str:
    return quote(s, safe=safe)


def _canonical_query(params: Dict[str, str]) -> str:
    return "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(params.items()))


def sign_headers(method: str, host: str, uri: str, headers: Dict[str, str], payload_hash: str, *, access_key: str, secret: str,
                 region: str, when: datetime, query: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return the request's headers with x-amz-date, x-amz-content-sha256 and Authorization added."""
    amz = when.strftime("%Y%m%dT%H%M%SZ")
    day = amz[:8]
    hdrs = {k.lower(): v.strip() for k, v in headers.items()}
    hdrs.update({"host": host, "x-amz-date": amz, "x-amz-content-sha256": payload_hash})
    names = sorted(hdrs)
    canonical = "\n".join([method, uri, _canonical_query(query or {}), "".join(f"{n}:{hdrs[n]}\n" for n in names), ";".join(names), payload_hash])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = hmac.new(_signing_key(secret, day, region), to_sign.encode(), hashlib.sha256).hexdigest()
    hdrs["authorization"] = f"AWS4-HMAC-SHA256 Credential={access_key}/{scope},SignedHeaders={';'.join(names)},Signature={sig}"
    return hdrs


def presign(method: str, host: str, uri: str, *, access_key: str, secret: str, region: str, when: datetime, expires: int,
            extra: Optional[Dict[str, str]] = None) -> str:
    """The query string of a pre-signed address (signs only the host header; the payload is unsigned)."""
    amz = when.strftime("%Y%m%dT%H%M%SZ")
    day = amz[:8]
    scope = f"{day}/{region}/s3/aws4_request"
    params = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{access_key}/{scope}", "X-Amz-Date": amz,
              "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host", **(extra or {})}
    canonical = "\n".join([method, uri, _canonical_query(params), f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = hmac.new(_signing_key(secret, day, region), to_sign.encode(), hashlib.sha256).hexdigest()
    return _canonical_query(params) + "&X-Amz-Signature=" + sig


# --- Configuration ---------------------------------------------------------------------------------------------------

async def config(with_secret: bool = False) -> dict:
    """Settings → Database storage → File storage, or FILES_S3_* on the server. The secret is stored encrypted."""
    import crm_sync
    doc = await database.db.settings.find_one({"key": "filestore"}, {"_id": 0}) or {}
    out = {
        "endpoint": (doc.get("endpoint") or os.environ.get("FILES_S3_ENDPOINT") or "").rstrip("/"),
        "bucket": doc.get("bucket") or os.environ.get("FILES_S3_BUCKET") or "",
        "region": (doc.get("region") or os.environ.get("FILES_S3_REGION") or "").strip(),
        "access_key": doc.get("access_key") or os.environ.get("FILES_S3_ACCESS_KEY") or "",
        "enabled": doc.get("enabled", True),
    }
    out["region"] = region_for(out["endpoint"], out["region"])
    secret = crm_sync._decrypt(doc.get("secret_enc")) or os.environ.get("FILES_S3_SECRET") or ""
    out["has_secret"] = bool(secret)
    out["ready"] = bool(out["enabled"] and out["endpoint"] and out["bucket"] and out["access_key"] and secret)
    if with_secret:
        out["secret"] = secret
    return out


_REGION_IN_HOST = re.compile(r"^s3[.-]([a-z0-9-]+)\.(?:backblazeb2\.com|amazonaws\.com|wasabisys\.com)$")


def region_for(endpoint: str, region: str) -> str:
    """The signing region. Backblaze B2, Amazon S3 and Wasabi put it in the address (s3.us-west-004.backblazeb2.com),
    so a blank or "auto" region is read from there. Cloudflare R2 uses "auto"."""
    if region and region.lower() != "auto":
        return region
    m = _REGION_IN_HOST.match(urlparse(endpoint).netloc.lower()) if endpoint else None
    return m.group(1) if m else (region or "auto")


def _addr(cfg: dict, key: str) -> Tuple[str, str, str]:
    """(url, host, canonical uri) for a key, path-style: {endpoint}/{bucket}/{key}. The endpoint may carry a path
    (Supabase: https://<project>.supabase.co/storage/v1/s3)."""
    u = urlparse(cfg["endpoint"])
    base = u.path.rstrip("/")
    uri = base + "/" + _q(cfg["bucket"]) + "/" + _q(key, safe="-_.~/")
    return f"{u.scheme}://{u.netloc}{uri}", u.netloc, uri


async def _request(cfg: dict, method: str, key: str, data: bytes = b"", content_type: Optional[str] = None, timeout: float = 120) -> httpx.Response:
    url, host, uri = _addr(cfg, key)
    payload = hashlib.sha256(data).hexdigest() if data else EMPTY_SHA
    headers = {"content-type": content_type} if content_type else {}
    signed = sign_headers(method, host, uri, headers, payload, access_key=cfg["access_key"], secret=cfg["secret"], region=cfg["region"],
                          when=datetime.now(timezone.utc))
    signed.pop("host", None)
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.request(method, url, content=data or None, headers=signed)


def key_for(f: dict) -> str:
    return f"markhub/files/{f['sha256'][:2]}/{f['sha256']}"


async def put(cfg: dict, key: str, data: bytes, content_type: str) -> None:
    r = await _request(cfg, "PUT", key, data, content_type)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"storage refused the upload ({r.status_code}): {r.text[:200]}")


async def get(cfg: dict, key: str) -> bytes:
    r = await _request(cfg, "GET", key)
    if r.status_code != 200:
        raise RuntimeError(f"storage refused the download ({r.status_code})")
    return r.content


async def head(cfg: dict, key: str) -> Optional[int]:
    r = await _request(cfg, "HEAD", key, timeout=30)
    return int(r.headers.get("content-length", "0")) if r.status_code == 200 else None


async def delete(cfg: dict, key: str) -> None:
    await _request(cfg, "DELETE", key, timeout=30)


def signed_url(cfg: dict, key: str, expires: int = 3600, filename: Optional[str] = None, inline: bool = True,
               content_type: Optional[str] = None) -> str:
    url, host, uri = _addr(cfg, key)
    extra = {}
    if filename:
        extra["response-content-disposition"] = ("inline" if inline else "attachment") + f'; filename="{filename}"'
    if content_type:
        extra["response-content-type"] = content_type
    return url + "?" + presign("GET", host, uri, access_key=cfg["access_key"], secret=cfg["secret"], region=cfg["region"],
                               when=datetime.now(timezone.utc), expires=expires, extra=extra)


# --- Use from the rest of MarkHub ------------------------------------------------------------------------------------

async def save_new(doc: dict, data: bytes) -> bool:
    """Store a new upload in the bucket when one is connected. False: keep it in the database (no bucket, or it failed)."""
    cfg = await config(with_secret=True)
    if not cfg["ready"]:
        return False
    key = key_for(doc)
    try:
        await put(cfg, key, data, doc["content_type"])
    except Exception:  # noqa: BLE001
        logger.exception("file storage upload failed; keeping %s in the database", doc.get("name"))
        return False
    doc.update({"store": "s3", "key": key})
    return True


async def read(f: dict) -> Optional[bytes]:
    """A file's bytes, wherever it is."""
    if f.get("store") == "s3":
        cfg = await config(with_secret=True)
        return await get(cfg, f["key"]) if cfg["ready"] else None
    full = await database.db.files.find_one({"id": f["id"]}, {"_id": 0, "data": 1})
    return bytes(full["data"]) if full and full.get("data") is not None else None


async def offload(limit: int = 10) -> dict:
    """Move files still in the database to the bucket, a few at a time. Each copy is checked before the database copy
    goes. Safe to stop at any point and run again."""
    cfg = await config(with_secret=True)
    if not cfg["ready"]:
        return {"moved": 0, "ready": False}
    db = database.db
    moved = failed = 0
    freed = 0
    ids = [d["id"] async for d in db.files.find({"store": {"$ne": "s3"}, "data": {"$exists": True}}, {"_id": 0, "id": 1}).limit(limit)]
    for fid in ids:  # one file in memory at a time (the server has 512 MB)
        f = await db.files.find_one({"id": fid, "data": {"$exists": True}}, {"_id": 0})
        if not f:
            continue
        data = bytes(f["data"])
        if hashlib.sha256(data).hexdigest() != f.get("sha256"):
            logger.warning("file %s: checksum differs from its record; left in the database", f["id"])
            failed += 1
            continue
        key = key_for(f)
        try:
            await put(cfg, key, data, f["content_type"])
            size = await head(cfg, key)
            if size != len(data):
                raise RuntimeError(f"size check failed ({size} != {len(data)})")
        except Exception as exc:  # noqa: BLE001
            logger.warning("moving file %s failed: %s", f["id"], exc)
            failed += 1
            continue
        try:
            await db.files.update_one({"id": f["id"]}, {"$set": {"store": "s3", "key": key, "moved_at": datetime.now(timezone.utc).isoformat()},
                                                       "$unset": {"data": ""}})
        except Exception as exc:  # noqa: BLE001
            if not _db_full(exc):
                raise
            # Atlas is blocking writes, so a database copy can't be removed one at a time. Move them all at once.
            logger.warning("the database is blocking writes; moving all files out in one step")
            out = await rescue()
            return {"moved": moved, "failed": failed, "freed_mb": round(freed / 1024 / 1024, 1), "ready": True, "rescue": out}
        moved += 1
        freed += len(data)
    if moved:
        logger.info("moved %d files to file storage (%.1f MB)", moved, freed / 1024 / 1024)
    return {"moved": moved, "failed": failed, "freed_mb": round(freed / 1024 / 1024, 1), "ready": True}


async def status() -> dict:
    db = database.db
    in_db = await db.files.aggregate([{"$match": {"store": {"$ne": "s3"}}}, {"$group": {"_id": None, "n": {"$sum": 1}, "size": {"$sum": "$size"}}}]).to_list(1)
    out = await db.files.aggregate([{"$match": {"store": "s3"}}, {"$group": {"_id": None, "n": {"$sum": 1}, "size": {"$sum": "$size"}}}]).to_list(1)
    a, b = (in_db or [{}])[0], (out or [{}])[0]
    return {"in_database": a.get("n", 0), "in_database_mb": round((a.get("size") or 0) / 1024 / 1024, 1),
            "in_storage": b.get("n", 0), "in_storage_mb": round((b.get("size") or 0) / 1024 / 1024, 1)}


_HINTS = {
    "InvalidAccessKeyId": "The access key ID is not recognised. Copy the key ID again (Backblaze: keyID).",
    "SignatureDoesNotMatch": "The secret doesn't match the access key. Paste the secret again (Backblaze: applicationKey).",
    "NoSuchBucket": "No bucket with that name at this endpoint. Check the bucket name and the endpoint's region.",
    "AccessDenied": "The key can't write to this bucket. Give it read and write access to the bucket.",
    "AuthorizationHeaderMalformed": "The region doesn't match the endpoint. Leave Region blank for Backblaze, or use the region in the endpoint.",
}


def _plain(err: str) -> str:
    for code, hint in _HINTS.items():
        if code in err:
            return hint
    if "ConnectError" in err or "Name or service not known" in err or "nodename" in err:
        return "Couldn't reach the endpoint. Check the address (it starts with https://)."
    return err[:300]


async def test_connection(cfg: dict) -> dict:
    """Write, read back and delete a small file."""
    key = "markhub/files/_connection-test.txt"
    body = f"MarkHub connection test {datetime.now(timezone.utc).isoformat()}".encode()
    try:
        await put(cfg, key, body, "text/plain")
        back = await get(cfg, key)
        await delete(cfg, key)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _plain(str(exc))}
    return {"ok": back == body, "error": None if back == body else "The file read back differs"}


# --- When Atlas blocks writes --------------------------------------------------------------------------------------------
#
# A full Atlas plan refuses inserts and updates, so the usual move (copy, then remove the database copy with an update)
# can't free anything. Dropping a collection is still allowed. So, in this order, each step checked before the next:
#   1. every file is copied to the bucket and its size checked there;
#   2. the list of all file records (no bytes) is saved in the bucket as a manifest and read back;
#   3. the files collection is dropped (this frees the space);
#   4. the records are put back from the manifest once Atlas allows writes again (every minute until it does), and the
#      manifest is removed only when every record is back.
# Until step 4 finishes, files are served from the manifest, and a restart reloads it from the bucket.

MANIFEST_KEY = "markhub/records/files-manifest.json"
_manifest: Dict[str, dict] = {}
_state: Dict[str, object] = {"checked": False, "phase": None, "error": None}
_lock = asyncio.Lock()


def _db_full(exc: BaseException) -> bool:
    return getattr(exc, "code", None) == 8000 or "space quota" in str(exc)


def pending_record(file_id: str) -> Optional[dict]:
    """A file record waiting to be put back after a rescue (served meanwhile)."""
    return _manifest.get(file_id)


async def rescue() -> dict:
    async with _lock:
        cfg = await config(with_secret=True)
        if not cfg["ready"]:
            return {"ok": False, "error": "File storage is not connected"}
        db = database.db
        records = []
        _state.update(phase="copying", error=None)
        async for meta in db.files.find({}, {"_id": 0, "data": 0}):
            rec = dict(meta)
            key = rec.get("key") or key_for(rec)
            size = await head(cfg, key)
            if size != rec.get("size"):
                full = await db.files.find_one({"id": rec["id"]}, {"_id": 0, "data": 1})
                data = bytes(full["data"]) if full and full.get("data") is not None else None
                if data is None or hashlib.sha256(data).hexdigest() != rec.get("sha256"):
                    _state.update(phase=None, error=f"file {rec.get('name')} could not be checked; nothing was removed")
                    logger.error("rescue stopped: %s", _state["error"])
                    return {"ok": False, "error": _state["error"]}
                await put(cfg, key, data, rec["content_type"])
                if await head(cfg, key) != len(data):
                    _state.update(phase=None, error=f"file {rec.get('name')} didn't arrive whole; nothing was removed")
                    return {"ok": False, "error": _state["error"]}
                del data
            rec.update(store="s3", key=key)
            rec.setdefault("moved_at", datetime.now(timezone.utc).isoformat())
            records.append(rec)
        body = json.dumps({"version": 1, "created_at": datetime.now(timezone.utc).isoformat(), "records": records}, default=str).encode()
        await put(cfg, MANIFEST_KEY, body, "application/json")
        back = json.loads(await get(cfg, MANIFEST_KEY))
        if len(back.get("records", [])) != len(records):
            _state.update(phase=None, error="the saved file list didn't read back whole; nothing was removed")
            return {"ok": False, "error": _state["error"]}
        _manifest.clear()
        _manifest.update({r["id"]: r for r in records})
        await db.files.drop()
        _state.update(phase="restoring", checked=True)
        logger.warning("files collection dropped after moving %d files to file storage; records are put back when writes are allowed",
                       len(records))
    restored = await restore()
    return {"ok": True, "files": len(records), "restored": restored}


async def restore() -> bool:
    """Put file records back from the manifest. True once all are back (or there was nothing to do)."""
    if not _state["checked"]:  # after a restart: is a rescue half-done?
        cfg = await config(with_secret=True)
        if not cfg["ready"]:
            return True
        try:
            r = await _request(cfg, "GET", MANIFEST_KEY, timeout=60)
            if r.status_code == 200:
                _manifest.update({x["id"]: x for x in json.loads(r.content).get("records", [])})
                _state["phase"] = "restoring"
        except Exception:  # noqa: BLE001  try again next minute
            return False
        _state["checked"] = True
    if not _manifest:
        return True
    db = database.db
    try:
        have = {d["id"] async for d in db.files.find({"id": {"$in": list(_manifest)}}, {"_id": 0, "id": 1})}
        todo = [dict(r) for i, r in _manifest.items() if i not in have]
        if todo:
            await db.files.insert_many(todo, ordered=False)
        await db.files.create_index("id", unique=True)
        await db.files.create_index("sha256")
        have = {d["id"] async for d in db.files.find({"id": {"$in": list(_manifest)}}, {"_id": 0, "id": 1})}
    except Exception as exc:  # noqa: BLE001
        if not _db_full(exc):
            logger.warning("putting file records back failed: %s", exc)
        return False
    if len(have) < len(_manifest):
        return False
    cfg = await config(with_secret=True)
    try:
        await delete(cfg, MANIFEST_KEY)
    except Exception:  # noqa: BLE001  harmless: the next start finds every record present
        pass
    logger.info("all %d file records are back in the database", len(_manifest))
    _manifest.clear()
    _state.update(phase=None)
    return True


def rescue_state() -> dict:
    return {"phase": _state["phase"], "waiting": len(_manifest), "error": _state["error"]}
