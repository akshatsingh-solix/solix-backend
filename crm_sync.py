"""Digiprise connection: the API handshake MarkHub is ready for.

MarkHub already pushes leads, replies and MQLs to Digiprise (ops.digiprise, one way, through the retrying outbox).
This module is the other direction, so the CRM inside MarkHub stays current without CSV exports:

* Pull: every `interval_minutes` (and on "Sync now") MarkHub asks Digiprise for deals, companies and contacts changed
  since the last successful sync, page by page, and hands each page to crm.ingest, the same path a CSV takes. The
  base URL, auth header, paths, paging style and the "changed since" parameter are settings, because the Digiprise
  API contract isn't final; the defaults follow common REST conventions.
* Push: Digiprise (or any middleware) can POST changes to `/api/integrations/digiprise/webhook`, signed with
  HMAC-SHA256 of the body (`X-Digiprise-Signature: sha256=<hex>`) or carrying the shared key (`X-MarkHub-Key`).
* Field mapping: crm_model.FIELDS already knows the CSV headers and the likely API names; Settings > CRM > Field
  mapping lets the owner point any Digiprise field at any MarkHub field without code.

All of this is a core control (core.py): only the owner sees or changes the connection, unless the owner delegates it.
The token is stored encrypted (Fernet, keyed from JWT_SECRET) and is never sent back to the browser.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

import cache
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm_sync")
router = APIRouter(prefix="/api/admin/crm/connection", tags=["crm"], dependencies=[Depends(get_current_admin)])
public = APIRouter(prefix="/api/integrations/digiprise", tags=["crm"])
admin_only = Depends(require_roles("admin"))

DEFAULTS = {
    "enabled": False,
    "base_url": "",
    "auth": "bearer",              # bearer | header | basic | none
    "auth_header": "Authorization",
    "paths": {"deal": "/deals", "company": "/companies", "contact": "/contacts"},
    "objects": ["deal", "company", "contact"],
    "health_path": "",
    "page_style": "page",         # page | offset | cursor
    "page_param": "page",
    "size_param": "limit",
    "page_size": 200,
    "cursor_param": "cursor",
    "since_param": "updated_since",
    "results_key": "",            # "" = auto (data, results, items, records, or the list itself)
    "interval_minutes": 60,
    "max_pages": 500,
    "webhook_enabled": False,
}


def _db():
    return database.db


def _fernet():
    from cryptography.fernet import Fernet
    key = hashlib.sha256(("markhub-crm:" + os.environ.get("JWT_SECRET", "")).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def _decrypt(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode()).decode()
    except Exception:
        return None


async def connection() -> dict:
    doc = await _db().settings.find_one({"key": "digiprise_connection"}, {"_id": 0}) or {}
    out = {**DEFAULTS, **{k: v for k, v in doc.items() if k in DEFAULTS}}
    out["paths"] = {**DEFAULTS["paths"], **(doc.get("paths") or {})}
    out["token"] = _decrypt(doc.get("token_enc")) or os.environ.get("DIGIPRISE_API_TOKEN") or os.environ.get("DIGIPRISE_TOKEN")
    out["token_source"] = "saved" if doc.get("token_enc") else ("environment" if out["token"] else None)
    out["webhook_secret"] = _decrypt(doc.get("webhook_secret_enc")) or os.environ.get("DIGIPRISE_WEBHOOK_SECRET")
    out["state"] = doc.get("state") or {}
    return out


async def connection_public() -> dict:
    c = await connection()
    tok = c.pop("token")
    secret = c.pop("webhook_secret")
    c["token_set"] = bool(tok)
    c["token_hint"] = ("•••• " + tok[-4:]) if tok and len(tok) > 8 else ("set" if tok else None)
    c["webhook_secret_set"] = bool(secret)
    base = (os.environ.get("PUBLIC_API_URL") or "").rstrip("/")
    c["webhook_url"] = f"{base}/api/integrations/digiprise/webhook" if base else "/api/integrations/digiprise/webhook"
    c["ready"] = bool(c["base_url"] and tok) or c["auth"] == "none" and bool(c["base_url"])
    return c


class ConnectionIn(BaseModel):
    enabled: Optional[bool] = None
    base_url: Optional[str] = Field(default=None, max_length=500)
    auth: Optional[Literal["bearer", "header", "basic", "none"]] = None
    auth_header: Optional[str] = Field(default=None, max_length=80)
    token: Optional[str] = Field(default=None, max_length=4000)  # "" clears it
    paths: Optional[Dict[str, str]] = None
    objects: Optional[List[Literal["deal", "company", "contact"]]] = None
    health_path: Optional[str] = Field(default=None, max_length=200)
    page_style: Optional[Literal["page", "offset", "cursor"]] = None
    page_param: Optional[str] = Field(default=None, max_length=40)
    size_param: Optional[str] = Field(default=None, max_length=40)
    page_size: Optional[int] = Field(default=None, ge=1, le=2000)
    cursor_param: Optional[str] = Field(default=None, max_length=40)
    since_param: Optional[str] = Field(default=None, max_length=40)
    results_key: Optional[str] = Field(default=None, max_length=80)
    interval_minutes: Optional[int] = Field(default=None, ge=5, le=1440)
    max_pages: Optional[int] = Field(default=None, ge=1, le=5000)
    webhook_enabled: Optional[bool] = None
    webhook_secret: Optional[str] = Field(default=None, max_length=500)  # "" clears it
    rotate_webhook_secret: bool = False


@router.get("")
async def get_connection():
    return await connection_public()


@router.put("", dependencies=[admin_only])
async def put_connection(body: ConnectionIn, user: dict = Depends(get_current_admin)):
    vals = body.model_dump(exclude_none=True, exclude={"token", "webhook_secret", "rotate_webhook_secret"})
    if vals.get("base_url"):
        vals["base_url"] = vals["base_url"].rstrip("/")
        if not vals["base_url"].startswith("https://"):
            raise HTTPException(status_code=422, detail="The Digiprise address must start with https://")
    for p in (vals.get("paths") or {}).values():
        if p and not p.startswith("/"):
            raise HTTPException(status_code=422, detail="Paths start with /")
    sets: dict = {**vals, "updated_at": now_iso(), "updated_by": user["email"]}
    unset: dict = {}
    if body.token is not None:
        if body.token:
            sets["token_enc"] = _encrypt(body.token.strip())
        else:
            unset["token_enc"] = ""
    if body.rotate_webhook_secret:
        import secrets
        new = secrets.token_urlsafe(32)
        sets["webhook_secret_enc"] = _encrypt(new)
    elif body.webhook_secret is not None:
        if body.webhook_secret:
            sets["webhook_secret_enc"] = _encrypt(body.webhook_secret.strip())
        else:
            unset["webhook_secret_enc"] = ""
    await _db().settings.update_one({"key": "digiprise_connection"}, {"$set": sets, **({"$unset": unset} if unset else {})}, upsert=True)
    await _audit("connection.updated", user["email"], {k: v for k, v in vals.items()} | {"token_changed": body.token is not None})
    out = await connection_public()
    if body.rotate_webhook_secret:
        out["webhook_secret_once"] = new  # shown once, to paste into Digiprise
    return out


async def _audit(event: str, by: str, detail: dict) -> None:
    await _db().crm_connection_log.insert_one({"at": now_iso(), "event": event, "by": by, "detail": detail})


def _headers(c: dict) -> dict:
    h = {"Accept": "application/json", "User-Agent": "MarkHub/1.0"}
    tok = c.get("token")
    if tok and c["auth"] == "bearer":
        h["Authorization"] = f"Bearer {tok}"
    elif tok and c["auth"] == "header":
        h[c.get("auth_header") or "X-API-Key"] = tok
    elif tok and c["auth"] == "basic":
        h["Authorization"] = "Basic " + base64.b64encode(tok.encode()).decode()
    return h


def _records(payload: Any, results_key: str = "") -> List[dict]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    if results_key:
        cur: Any = payload
        for part in results_key.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        return [r for r in cur or [] if isinstance(r, dict)]
    for k in ("data", "results", "items", "records", "deals", "companies", "contacts", "value"):
        if isinstance(payload.get(k), list):
            return [r for r in payload[k] if isinstance(r, dict)]
    return []


def flatten(rec: dict) -> dict:
    """{'id': 1, 'properties': {'dealname': 'X'}} -> {'id': 1, 'dealname': 'X'}: CRMs nest fields under 'properties'
    or 'fields'; values given as {'value': ...} or {'label': ...} are unwrapped."""
    out: dict = {}
    for k, v in rec.items():
        if k in ("properties", "fields", "attributes") and isinstance(v, dict):
            for k2, v2 in v.items():
                out.setdefault(k2, v2)
        elif isinstance(v, dict) and ("value" in v or "label" in v or "name" in v):
            out[k] = v.get("label") or v.get("name") or v.get("value")
        elif isinstance(v, list) and v and all(isinstance(x, (str, int, float)) for x in v):
            out[k] = "; ".join(map(str, v))
        elif not isinstance(v, (dict, list)):
            out[k] = v
    return out


def _next(payload: Any, c: dict, page: int, got: int) -> Optional[Tuple[str, Any]]:
    if c["page_style"] == "cursor":
        if not isinstance(payload, dict):
            return None
        nxt = payload.get("next_cursor") or payload.get("cursor") or ((payload.get("paging") or {}).get("next") or {}).get("after") \
            or (payload.get("meta") or {}).get("next_cursor")
        link = payload.get("next") or (payload.get("links") or {}).get("next")
        if nxt:
            return ("cursor", nxt)
        if isinstance(link, str) and link:
            return ("url", link)
        return None
    if got < int(c["page_size"]):
        return None
    if isinstance(payload, dict) and payload.get("has_more") is False:
        return None
    return ("page", page + 1)


async def fetch(c: dict, obj: str, since: Optional[str], client: httpx.AsyncClient):
    """Yields pages of flattened records for one object."""
    url = c["base_url"] + c["paths"].get(obj, f"/{obj}s")
    page = 1 if c["page_style"] == "page" else 0
    params: dict = {c["size_param"]: c["page_size"]}
    if since and c.get("since_param"):
        params[c["since_param"]] = since
    next_url = None
    for _ in range(int(c["max_pages"])):
        if c["page_style"] == "page":
            params[c["page_param"]] = page
        elif c["page_style"] == "offset":
            params[c["page_param"] or "offset"] = page * int(c["page_size"])
        r = await client.get(next_url or url, params=None if next_url else params, headers=_headers(c), timeout=60)
        if r.status_code == 429:
            raise RuntimeError("Digiprise is rate limiting MarkHub (429): the next sync will continue")
        r.raise_for_status()
        payload = r.json()
        recs = [flatten(x) for x in _records(payload, c.get("results_key") or "")]
        yield recs
        nxt = _next(payload, c, page, len(recs))
        if not nxt:
            return
        kind, val = nxt
        if kind == "cursor":
            params[c["cursor_param"]] = val
        elif kind == "url":
            next_url = val if val.startswith("http") else c["base_url"] + val
        else:
            page = val


@router.post("/test", dependencies=[admin_only])
async def test_connection():
    c = await connection()
    if not c["base_url"]:
        raise HTTPException(status_code=422, detail="Set the Digiprise address first")
    out: dict = {"checked_at": now_iso(), "objects": {}}
    async with httpx.AsyncClient() as client:
        if c.get("health_path"):
            try:
                r = await client.get(c["base_url"] + c["health_path"], headers=_headers(c), timeout=20)
                out["health"] = {"status": r.status_code, "ok": r.is_success}
            except httpx.HTTPError as exc:
                out["health"] = {"ok": False, "error": str(exc)[:200]}
        for obj in c["objects"]:
            try:
                r = await client.get(c["base_url"] + c["paths"][obj], params={c["size_param"]: 3, **({c["page_param"]: 1} if c["page_style"] == "page" else {})},
                                     headers=_headers(c), timeout=30)
                recs = [flatten(x) for x in _records(r.json(), c.get("results_key") or "")] if r.is_success else []
                mapping = cm.build_mapping(obj, recs[0].keys()) if recs else {}
                out["objects"][obj] = {"status": r.status_code, "ok": r.is_success, "records": len(recs),
                                       "fields_seen": sorted(recs[0].keys())[:80] if recs else [],
                                       "mapped": {k: v for k, v in mapping.items() if v},
                                       "error": None if r.is_success else (r.text or "")[:300]}
            except (httpx.HTTPError, ValueError) as exc:
                out["objects"][obj] = {"ok": False, "error": str(exc)[:300]}
    out["ok"] = bool(out["objects"]) and all(v.get("ok") for v in out["objects"].values())
    await _db().settings.update_one({"key": "digiprise_connection"}, {"$set": {"state.last_test": out}}, upsert=True)
    return out


async def sync(objects: Optional[List[str]] = None, *, full: bool = False, by: str = "system") -> dict:
    import crm
    import ops
    c = await connection()
    if not c["base_url"]:
        return {"skipped": "not configured"}
    state = c.get("state") or {}
    out: dict = {}
    async with ops.run("crm_sync", by=by) as run:
        async with httpx.AsyncClient() as client:
            for obj in objects or c["objects"]:
                since = None if full else (state.get("since") or {}).get(obj)
                started = now_iso()
                total: dict = {}
                pages = 0
                try:
                    async for recs in fetch(c, obj, since, client):
                        pages += 1
                        if recs:
                            counts = await crm.ingest(obj, recs, source="api", by=by, relink_after=False)
                            for k, v in counts.items():
                                total[k] = total.get(k, 0) + v
                    await _db().settings.update_one({"key": "digiprise_connection"}, {"$set": {f"state.since.{obj}": started}}, upsert=True)
                    total["pages"] = pages
                    out[obj] = total
                except Exception as exc:
                    logger.warning("Digiprise %s sync failed: %s", obj, exc)
                    out[obj] = {**total, "error": str(exc)[:300]}
        out["links"] = await crm.relink()
        await crm.snapshot()
        run["counts"] = {f"{o}_{k}": v for o, t in out.items() if isinstance(t, dict) for k, v in t.items() if isinstance(v, (int, float))}
    await _db().settings.update_one({"key": "digiprise_connection"}, {"$set": {"state.last_sync": {"at": now_iso(), "by": by, "result": out,
                                       "ok": not any(isinstance(t, dict) and t.get("error") for t in out.values())}}}, upsert=True)
    return out


class SyncIn(BaseModel):
    objects: Optional[List[Literal["deal", "company", "contact"]]] = None
    full: bool = False


@router.post("/sync", dependencies=[admin_only])
async def sync_now(body: SyncIn, user: dict = Depends(get_current_admin)):
    c = await connection()
    if not c["base_url"]:
        raise HTTPException(status_code=422, detail="Set the Digiprise address first")
    return await sync(body.objects, full=body.full, by=user["email"])


@router.get("/log")
async def connection_log():
    return await _db().crm_connection_log.find({}, {"_id": 0}).sort("at", -1).to_list(100)


async def maybe_sync() -> Optional[dict]:
    """Called from the ops loop: runs a pull when the connection is on and the interval has passed."""
    c = await connection()
    if not (c["enabled"] and c["base_url"]):
        return None
    last = ((c.get("state") or {}).get("last_sync") or {}).get("at")
    if last and datetime.fromisoformat(last) > datetime.now(timezone.utc) - timedelta(minutes=int(c["interval_minutes"])):
        return None
    return await sync()


# --- Webhook (Digiprise -> MarkHub) ----------------------------------------------------------------------------------

_OBJ_ALIASES = {"deal": "deal", "deals": "deal", "opportunity": "deal", "opportunities": "deal", "company": "company", "companies": "company",
                "account": "company", "accounts": "company", "contact": "contact", "contacts": "contact", "person": "contact", "lead": "contact"}


def _verify(body: bytes, c: dict, signature: Optional[str], key: Optional[str]) -> bool:
    secret = c.get("webhook_secret")
    if not secret:
        return False
    if key and hmac.compare_digest(key.encode(), secret.encode()):
        return True
    if signature:
        sig = signature.split("=", 1)[-1].strip()
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    return False


@public.post("/webhook")
async def webhook(request: Request, x_digiprise_signature: Optional[str] = Header(default=None), x_markhub_key: Optional[str] = Header(default=None)):
    """Digiprise pushes changes here. Body: one event or a list, each {object, event, id?, data | record}."""
    c = await connection()
    if not c.get("webhook_enabled"):
        raise HTTPException(status_code=503, detail="The Digiprise webhook is switched off in MarkHub")
    raw = await request.body()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large")
    if not _verify(raw, c, x_digiprise_signature, x_markhub_key):
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        payload = json.loads(raw or b"null")
    except ValueError:
        raise HTTPException(status_code=422, detail="Body must be JSON")
    events = payload if isinstance(payload, list) else (payload.get("events") if isinstance(payload, dict) and isinstance(payload.get("events"), list) else [payload])
    import crm
    db = _db()
    groups: Dict[str, List[dict]] = {}
    deleted: List[Tuple[str, str]] = []
    dup = 0
    for ev in events[:2000]:
        if not isinstance(ev, dict):
            continue
        obj = _OBJ_ALIASES.get(str(ev.get("object") or ev.get("type") or ev.get("objectType") or "").lower().split(".")[0])
        if not obj:
            m = re.match(r"(\w+)\.", str(ev.get("event") or ev.get("subscriptionType") or ""))
            obj = _OBJ_ALIASES.get((m.group(1) if m else "").lower())
        if not obj:
            continue
        # Only a real event id, or the whole event, marks a retry: "id" is often the record's id, and a second change to the
        # same record must not be dropped as a duplicate.
        eid = str(ev.get("event_id") or ev.get("eventId") or "") or hashlib.sha1(json.dumps(ev, sort_keys=True, default=str).encode()).hexdigest()
        try:
            await db.crm_webhook_events.insert_one({"key": eid, "at": now_iso(), "object": obj})
        except Exception:
            dup += 1  # Digiprise retried an event MarkHub already has
            continue
        rec = flatten(ev.get("data") or ev.get("record") or ev.get("properties") and {"properties": ev["properties"], "id": ev.get("objectId") or ev.get("id")} or {})
        if rec and not any(rec.get(k) for k in ("id", "hs_object_id", "Record ID")) and (ev.get("objectId") or ev.get("record_id")):
            rec["id"] = ev.get("objectId") or ev.get("record_id")
        if str(ev.get("event") or ev.get("action") or "").lower().endswith(("deleted", "delete", "removed")):
            rid = rec.get("id") or ev.get("objectId")
            if rid:
                deleted.append((obj, str(rid)))
            continue
        if rec:
            groups.setdefault(obj, []).append(rec)
    out: dict = {"duplicates": dup}
    for obj, recs in groups.items():
        out[obj] = await crm.ingest(obj, recs, source="webhook", relink_after=False)
    import crm_links
    for obj, rid in deleted:  # through the ID map, so a record claimed from a CSV row is found too
        mid = await crm_links.resolve_external(obj, rid)
        res = await db[crm.COLL[obj]].update_one({"id": mid}, {"$set": {"in_source": False, "removed_at": now_iso()}}) if mid else None
        out.setdefault("deleted", 0)
        out["deleted"] += res.modified_count if res else 0
        if res and res.modified_count and obj == "deal":
            await db.crm_deal_events.insert_one({"id": str(uuid.uuid4()), "deal_id": mid, "at": now_iso()[:10], "detected_at": now_iso(), "source": "webhook",
                                                 "kind": "removed", "field": None})
    if groups or deleted:
        await crm.relink()
        cache.bump("crm")
    return {"ok": True, **out}
