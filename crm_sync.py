"""Digiprise connection: one config, one switch (build spec §6). Connecting Digiprise is configuration, not code.

One config (`settings.digiprise_connection`) holds the address, the token, the webhook secret, the pull settings and the
push settings. The old Settings > Integrations `digiprise_url` and the `DIGIPRISE_TOKEN` / `DIGIPRISE_URL` variables are
still read as fallbacks (deprecated: the connection card says so).

Mode (`mode`): off | shadow | pull | two_way.
* shadow: pull and compare without writing. The reconciliation report says, per object: matched by Digiprise ID,
  matched by fingerprint (to claim), Digiprise only, MarkHub only, and field conflicts.
* pull: Digiprise changes come in (scheduled pull + webhook) through crm.ingest, the path a CSV takes.
* two_way: pull, plus MarkHub changes go out through the ops outbox (crm_push.py).
First connect runbook: connect -> test -> shadow -> review the report -> claim (writes Digiprise IDs onto the records
the CSV exports made) -> pull -> two_way.

Pull: per object, the watermark is the newest Digiprise `modifiedDate` seen, never MarkHub's clock. A run reads at
most `max_pages` pages; when it stops early (page cap or an error) the watermark does not move, the run says
`partial: true` and the next run resumes from the saved cursor. 429 and 5xx answers are retried with backoff, honouring
Retry-After. The pull runs as its own background task under a lock (never inside the ops loop or a request): "Sync
now" queues it.

Webhook: verify, ingest, then mark the receipt processed. A receipt is a duplicate only once it was processed, so a
retry after a failed ingest (answered 503) is ingested. Deletes resolve through crm_external_ids. Only the touched
records are relinked.

Reference maps: pipelines and stages live on crm_pipelines (digiprise_id, stages[].digiprise_stage_id); owners in
`crm_owner_map` (Digiprise USERID or name -> MarkHub email); lead sources and contact statuses in
`settings.digiprise_maps`. They are seeded from the CSV values, editable, and filled in by Test and shadow runs.

The connection is a core control (core.py): only the owner sees or changes it, unless the owner delegates it.
The token is stored encrypted (Fernet, keyed from MARKHUB_SECRET_KEY, falling back to JWT_SECRET) and is never sent back
to the browser.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pymongo import UpdateOne

import cache
import crm_model as cm
import crm_lines as cl
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm_sync")
router = APIRouter(prefix="/api/admin/crm/connection", tags=["crm"], dependencies=[Depends(get_current_admin)])
public = APIRouter(prefix="/api/integrations/digiprise", tags=["crm"])
admin_only = Depends(require_roles("admin"))

MODES = ("off", "shadow", "pull", "two_way")
OBJECTS = ("company", "contact", "deal")  # pull order: accounts before the people and deals that point at them
KEY = "digiprise_connection"
MAPS_KEY = "digiprise_maps"
NOTES_START, NOTES_END = "[MarkHub line items]", "[/MarkHub]"

DEFAULTS = {
    "mode": "off",
    "enabled": False,              # kept in step with mode for older readers: true in pull and two_way
    "base_url": "",
    "auth": "bearer",              # bearer | header | basic | none
    "auth_header": "Authorization",
    "paths": {"deal": "/deals", "company": "/companies", "contact": "/contacts"},
    "objects": ["company", "contact", "deal"],
    "health_path": "",
    "page_style": "page",         # page | offset | cursor
    "page_param": "page",
    "size_param": "limit",
    "page_size": 200,
    "cursor_param": "cursor",
    "since_param": "updated_since",
    "modified_field": "",         # "" = auto: modifiedDate, updated_at, lastModifiedDate...
    "results_key": "",            # "" = auto (data, results, items, records, or the list itself)
    "interval_minutes": 60,
    "max_pages": 500,             # per run; a longer pull resumes from its cursor on the next run
    "retries": 4,                 # per request, on 429, 5xx and network errors
    "max_backoff_seconds": 60,
    "webhook_enabled": False,
    # Push (two_way): which objects go out, and how. Paths are "METHOD /path", {id} is the Digiprise ID.
    "push": {"company": True, "contact": True, "deal": True},
    "push_paths": {"company.create": "POST /companies", "company.update": "PUT /companies/{id}",
                   "contact.create": "POST /contacts", "contact.update": "PUT /contacts/{id}", "contact.anonymise": "POST /contacts/{id}/anonymise",
                   "deal.create": "POST /deals", "deal.update": "PUT /deals/{id}"},
    "lines_to_notes": True,       # a deal's product lines go into Digiprise notes, in a block MarkHub manages
    "lines_field": "",            # or into this Digiprise field instead
    # Reference lists Test reads to fill the maps (Digiprise's list_owners, list_pipelines, list_stages, ...).
    "ref_paths": {"owners": "/owners", "pipelines": "/pipelines", "stages": "/stages", "deal_sources": "/deal-sources",
                  "contact_sources": "/contact-sources", "contact_statuses": "/contact-statuses"},
    # Lead, reply and suppression events (no Digiprise object for them): posted to this address when switched on.
    "events_url": "",
    "push_events": None,          # None = follow the old Integrations switch
}
_DICTS = ("paths", "push", "push_paths", "ref_paths")


def _db():
    return database.db


def _bg() -> bool:
    return os.environ.get("OPS_LOOP", "1") != "0"


def _fernet_keys() -> list:
    """Keys for stored secrets, newest first. MARKHUB_SECRET_KEY encrypts; MARKHUB_SECRET_KEY_OLD (comma separated)
    and the key derived from JWT_SECRET (how secrets were stored before) still decrypt, so setting the new key or
    rotating JWT_SECRET never silently breaks a saved token. Without MARKHUB_SECRET_KEY the JWT_SECRET key encrypts."""
    def derive(prefix: str, raw: str) -> bytes:
        return base64.urlsafe_b64encode(hashlib.sha256((prefix + raw).encode()).digest())
    keys = []
    for raw in [os.environ.get("MARKHUB_SECRET_KEY") or ""] + (os.environ.get("MARKHUB_SECRET_KEY_OLD") or "").split(","):
        if raw.strip():
            keys.append(derive("markhub-secrets:", raw.strip()))
    keys.append(derive("markhub-crm:", os.environ.get("JWT_SECRET", "")))  # the legacy key
    return list(dict.fromkeys(keys))


def _fernet():
    from cryptography.fernet import Fernet, MultiFernet
    return MultiFernet([Fernet(k) for k in _fernet_keys()])


# Where secrets are stored encrypted: (settings key, field).
SECRET_FIELDS = ((KEY, "token_enc"), (KEY, "webhook_secret_enc"), ("filestore", "secret_enc"))


async def reencrypt_secrets() -> int:
    """Re-encrypt stored secrets that only an older key can read with the current key (ops loop). Never drops a value:
    one no key can read is left as it is. Returns how many were re-encrypted."""
    from cryptography.fernet import Fernet, InvalidToken
    primary, multi, done = Fernet(_fernet_keys()[0]), _fernet(), 0
    for key, field in SECRET_FIELDS:
        doc = await _db().settings.find_one({"key": key}, {"_id": 0, field: 1}) or {}
        value = doc.get(field)
        if not value:
            continue
        try:
            primary.decrypt(value.encode())
            continue  # already on the current key
        except InvalidToken:
            pass
        try:
            fresh = multi.rotate(value.encode()).decode()
        except InvalidToken:
            logger.warning("stored secret %s.%s can't be read with any configured key; set MARKHUB_SECRET_KEY_OLD", key, field)
            continue
        await _db().settings.update_one({"key": key, field: value}, {"$set": {field: fresh}})
        done += 1
    return done


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def _decrypt(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode()).decode()
    except Exception:
        return None


def mode_of(doc: dict) -> str:
    """A saved mode, else what an older config meant: the pull or webhook switched on is "pull"."""
    m = doc.get("mode")
    if m in MODES:
        return m
    return "pull" if doc.get("enabled") or doc.get("webhook_enabled") else "off"


async def connection() -> dict:
    db = _db()
    doc = await db.settings.find_one({"key": KEY}, {"_id": 0}) or {}
    legacy = await db.settings.find_one({"key": "integrations"}, {"_id": 0, "digiprise_url": 1, "digiprise_enabled": 1}) or {}
    out = {**DEFAULTS, **{k: v for k, v in doc.items() if k in DEFAULTS}}
    for k in _DICTS:
        out[k] = {**DEFAULTS[k], **(doc.get(k) or {})}
    out["mode"] = mode_of(doc)
    out["enabled"] = out["mode"] in ("pull", "two_way")
    deprecated: List[str] = []
    if not out["base_url"] and os.environ.get("DIGIPRISE_BASE_URL"):
        out["base_url"] = os.environ["DIGIPRISE_BASE_URL"].rstrip("/")
    tok = _decrypt(doc.get("token_enc"))
    out["token_source"] = "saved" if tok else None
    if not tok and os.environ.get("DIGIPRISE_API_TOKEN"):
        tok, out["token_source"] = os.environ["DIGIPRISE_API_TOKEN"], "environment"
    if not tok and os.environ.get("DIGIPRISE_TOKEN"):
        tok, out["token_source"] = os.environ["DIGIPRISE_TOKEN"], "environment"
        deprecated.append("DIGIPRISE_TOKEN is read as the token: save the token here (or set DIGIPRISE_API_TOKEN) and remove it")
    out["token"] = tok
    out["webhook_secret"] = _decrypt(doc.get("webhook_secret_enc")) or os.environ.get("DIGIPRISE_WEBHOOK_SECRET")
    if not out["events_url"]:
        if legacy.get("digiprise_url"):
            out["events_url"] = legacy["digiprise_url"]
            deprecated.append("The events address comes from the old Settings > Integrations field: save it here instead")
        elif os.environ.get("DIGIPRISE_URL"):
            out["events_url"] = os.environ["DIGIPRISE_URL"]
            deprecated.append("DIGIPRISE_URL is read as the events address: save it here and remove the variable")
    if out["push_events"] is None:
        out["push_events"] = bool(legacy.get("digiprise_enabled", bool(os.environ.get("DIGIPRISE_URL")))) if (legacy.get("digiprise_url") or os.environ.get("DIGIPRISE_URL")) \
            else bool(doc.get("events_url"))
    out["deprecated"] = deprecated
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
    c["ready"] = bool(c["base_url"] and (tok or c["auth"] == "none"))
    st = c.get("state") or {}
    c["state"] = {k: v for k, v in st.items() if k not in ("lease",)}
    return c


class ConnectionIn(BaseModel):
    mode: Optional[Literal["off", "shadow", "pull", "two_way"]] = None
    enabled: Optional[bool] = None  # older clients: true = pull, false = off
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
    modified_field: Optional[str] = Field(default=None, max_length=80)
    results_key: Optional[str] = Field(default=None, max_length=80)
    interval_minutes: Optional[int] = Field(default=None, ge=5, le=1440)
    max_pages: Optional[int] = Field(default=None, ge=1, le=5000)
    retries: Optional[int] = Field(default=None, ge=0, le=10)
    max_backoff_seconds: Optional[int] = Field(default=None, ge=1, le=600)
    webhook_enabled: Optional[bool] = None
    webhook_secret: Optional[str] = Field(default=None, max_length=500)  # "" clears it
    rotate_webhook_secret: bool = False
    push: Optional[Dict[Literal["deal", "company", "contact"], bool]] = None
    push_paths: Optional[Dict[str, str]] = None
    lines_to_notes: Optional[bool] = None
    lines_field: Optional[str] = Field(default=None, max_length=80)
    ref_paths: Optional[Dict[str, str]] = None
    events_url: Optional[str] = Field(default=None, max_length=500)
    push_events: Optional[bool] = None


@router.get("")
async def get_connection():
    return await connection_public()


@router.put("", dependencies=[admin_only])
async def put_connection(body: ConnectionIn, user: dict = Depends(get_current_admin)):
    before = await connection()
    vals = body.model_dump(exclude_none=True, exclude={"token", "webhook_secret", "rotate_webhook_secret", "enabled"})
    if body.enabled is not None and body.mode is None:
        vals["mode"] = "pull" if body.enabled else "off"
    if "mode" in vals:
        vals["enabled"] = vals["mode"] in ("pull", "two_way")
    for k in ("base_url", "events_url"):
        if vals.get(k):
            vals[k] = vals[k].rstrip("/")
            if not vals[k].startswith("https://"):
                raise HTTPException(status_code=422, detail="Digiprise addresses must start with https://")
    for p in list((vals.get("paths") or {}).values()) + list((vals.get("ref_paths") or {}).values()):
        if p and not p.startswith("/"):
            raise HTTPException(status_code=422, detail="Paths start with /")
    for k, p in (vals.get("push_paths") or {}).items():
        if p and not re.fullmatch(r"(POST|PUT|PATCH|DELETE) /\S*", p):
            raise HTTPException(status_code=422, detail=f"{k}: write the method and the path, e.g. PUT /deals/{{id}}")
    for k in _DICTS:
        if k in vals:
            vals[k] = {**before[k], **vals[k]}
    sets: dict = {**vals, "updated_at": now_iso(), "updated_by": user["email"]}
    unset: dict = {}
    if body.token is not None:
        if body.token:
            sets["token_enc"] = _encrypt(body.token.strip())
        else:
            unset["token_enc"] = ""
    new = None
    if body.rotate_webhook_secret:
        import secrets
        new = secrets.token_urlsafe(32)
        sets["webhook_secret_enc"] = _encrypt(new)
    elif body.webhook_secret is not None:
        if body.webhook_secret:
            sets["webhook_secret_enc"] = _encrypt(body.webhook_secret.strip())
        else:
            unset["webhook_secret_enc"] = ""
    await _db().settings.update_one({"key": KEY}, {"$set": sets, **({"$unset": unset} if unset else {})}, upsert=True)
    await _audit("connection.updated", user["email"], {k: v for k, v in vals.items()} | {"token_changed": body.token is not None})
    if vals.get("mode") and vals["mode"] != before["mode"]:
        await _audit("mode.changed", user["email"], {"from": before["mode"], "to": vals["mode"]})
        if vals["mode"] == "two_way":
            import crm_push
            await crm_push.release_held()
    out = await connection_public()
    if new:
        out["webhook_secret_once"] = new  # shown once, to paste into Digiprise
    return out


async def _audit(event: str, by: str, detail: dict) -> None:
    await _db().crm_connection_log.insert_one({"at": now_iso(), "event": event, "by": by, "detail": detail})


async def _state(sets: Optional[dict] = None, unset: Optional[List[str]] = None) -> None:
    upd: dict = {}
    if sets:
        upd["$set"] = {f"state.{k}": v for k, v in sets.items()}
    if unset:
        upd["$unset"] = {f"state.{k}": "" for k in unset}
    if upd:
        await _db().settings.update_one({"key": KEY}, upd, upsert=True)


# --- Transport ----------------------------------------------------------------------------------------------------------

_sleep = asyncio.sleep  # tests replace it to see the waits


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=60)


def headers(c: dict) -> dict:
    h = {"Accept": "application/json", "User-Agent": "MarkHub/1.0"}
    tok = c.get("token")
    if tok and c["auth"] == "bearer":
        h["Authorization"] = f"Bearer {tok}"
    elif tok and c["auth"] == "header":
        h[c.get("auth_header") or "X-API-Key"] = tok
    elif tok and c["auth"] == "basic":
        h["Authorization"] = "Basic " + base64.b64encode(tok.encode()).decode()
    return h


_headers = headers


def retry_after(r: httpx.Response) -> Optional[float]:
    """Seconds Digiprise asks MarkHub to wait (Retry-After: seconds or an HTTP date)."""
    v = (r.headers.get("Retry-After") or "").strip()
    if not v:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", v):
        return float(v)
    try:
        return max(0.0, (parsedate_to_datetime(v) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


async def request(c: dict, http: httpx.AsyncClient, method: str, url: str, **kw) -> httpx.Response:
    """One call, retried on 429, 5xx and network errors with exponential backoff (or Retry-After), up to `retries`."""
    tries = int(c.get("retries") if c.get("retries") is not None else 4)
    cap = float(c.get("max_backoff_seconds") or 60)
    for attempt in range(tries + 1):
        try:
            r = await http.request(method, url, timeout=60, **kw)
        except httpx.TransportError:
            if attempt >= tries:
                raise
            wait = min(cap, 2 ** attempt) + random.random() / 2
        else:
            if not _retryable(r.status_code) or attempt >= tries:
                return r
            ra = retry_after(r)
            wait = min(cap, ra if ra is not None else 2 ** attempt + random.random() / 2)
        await _sleep(wait)
    raise RuntimeError("unreachable")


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


_MODIFIED = ("modifiedDate", "modified_date", "updated_at", "updatedAt", "lastModifiedDate", "LastModifiedDate", "hs_lastmodifieddate",
             "lastmodifieddate", "last_modified", "modified_at")


def modified_of(rec: dict, field: str = "") -> Optional[str]:
    """The record's Digiprise change time (to the second when Digiprise gives one)."""
    for k in ((field,) if field else _MODIFIED):
        if rec.get(k) not in (None, ""):
            return cm.parse_datetime(rec[k])
    return None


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


async def fetch(c: dict, obj: str, http: httpx.AsyncClient, start: Optional[dict] = None):
    """Pages of one object from a position ({since, page | cursor | url}). Yields (records, next position): next is None
    on the last page. Raises when Digiprise keeps failing after the retries (the caller keeps its saved position)."""
    start = start or {}
    url = c["base_url"] + c["paths"].get(obj, f"/{obj}s")
    page = int(start.get("page") or (1 if c["page_style"] == "page" else 0))
    params: dict = {c["size_param"]: c["page_size"]}
    if start.get("since") and c.get("since_param"):
        params[c["since_param"]] = start["since"]
    if start.get("cursor"):
        params[c["cursor_param"]] = start["cursor"]
    next_url = start.get("url")
    while True:
        if c["page_style"] == "page":
            params[c["page_param"]] = page
        elif c["page_style"] == "offset":
            params[c["page_param"] or "offset"] = page * int(c["page_size"])
        r = await request(c, http, "GET", next_url or url, params=None if next_url else params, headers=headers(c))
        if r.status_code == 429:
            raise RuntimeError("Digiprise is rate limiting MarkHub (429): the next run continues from here")
        r.raise_for_status()
        payload = r.json()
        recs = [flatten(x) for x in _records(payload, c.get("results_key") or "")]
        nxt = _next(payload, c, page, len(recs))
        pos = None
        if nxt:
            kind, val = nxt
            pos = {"since": start.get("since")}
            if kind == "cursor":
                pos["cursor"] = val
            elif kind == "url":
                pos["url"] = val if str(val).startswith("http") else c["base_url"] + val
            else:
                pos["page"] = val
        yield recs, pos
        if not pos:
            return
        if pos.get("cursor"):
            params[c["cursor_param"]] = pos["cursor"]
        elif pos.get("url"):
            next_url = pos["url"]
        else:
            page = pos["page"]


# --- Reference maps -----------------------------------------------------------------------------------------------------

_ID_LIKE = re.compile(r"[A-Za-z0-9_.@-]{1,40}")


def _looks_like_id(s: Optional[str]) -> bool:
    """'PREP', '1042', 'u_77': a Digiprise USERID. 'Pat Rep' is a name."""
    s = (s or "").strip()
    return bool(s) and " " not in s and bool(_ID_LIKE.fullmatch(s)) and (s.isupper() or any(ch.isdigit() for ch in s))


class Maps:
    """Digiprise IDs -> MarkHub values, applied to every incoming row before it is normalised (crm.ingest)."""

    def __init__(self, owners: List[dict], pipelines: List[dict], refs: dict, people: dict):
        self.people = people
        self.by_email = {(p.get("email") or "").lower(): p for p in people.values() if p.get("email")}
        self.owner_by_id = {str(o["user_id"]).strip().lower(): o for o in owners if o.get("user_id")}
        self.owner_by_name = {cm.name_key(o["name"]): o for o in owners if o.get("name") and o.get("email")}
        self.pipelines = pipelines
        self.pipeline_ids = {str(p["digiprise_id"]) for p in pipelines if p.get("digiprise_id")}
        self.stage_by_id: Dict[Tuple[str, str], str] = {}
        self.stage_any: Dict[str, str] = {}
        for p in pipelines:
            for s in p.get("stages") or []:
                if s.get("digiprise_stage_id"):
                    sid = str(s["digiprise_stage_id"])
                    self.stage_by_id[(str(p.get("digiprise_id") or ""), sid)] = s["key"]
                    self.stage_any.setdefault(sid, s["key"])
        self.refs = refs or {}
        self.unmapped: Dict[str, Counter] = {"owners": Counter(), "stages": Counter(), "pipelines": Counter(), "sources": Counter()}

    def person_name(self, entry: dict) -> Optional[str]:
        p = self.by_email.get((entry.get("email") or "").lower())
        return (p or {}).get("name") or entry.get("name")

    def _owner(self, base: dict, id_key: str, raw_key: str) -> None:
        uid = cm.text(base.get(id_key), 60)
        raw = cm.text(base.get(raw_key), 120)
        if not uid and raw and (raw.lower() in self.owner_by_id or _looks_like_id(raw)):
            uid, base[raw_key] = raw, None  # the API's owner field holds the USERID
            base[id_key] = uid
        if uid and raw and not cm.is_user_id(uid):
            uid = None  # a person's name in the ID column is not the owner when the owner column has one (exports differ on 99%)
        if uid:
            e = self.owner_by_id.get(uid.lower())
            if e and (e.get("email") or e.get("name")):
                base[raw_key] = self.person_name(e)
                return
            if not base.get(raw_key):
                self.unmapped["owners"][uid] += 1
                base["_keep_owner"] = True
                return
        if raw:
            e = self.owner_by_name.get(cm.name_key(raw))
            if e:
                base[raw_key] = self.person_name(e)

    def apply(self, obj: str, base: dict) -> dict:
        self._owner(base, "owner_user_id", "owner_raw")
        if obj == "deal":
            pid = cm.text(base.get("pipeline_id"), 40)
            if pid and pid not in self.pipeline_ids and pid not in cl.RETIRED_DIGIPRISE_IDS:  # a retired one (Japan) is Commercial
                self.unmapped["pipelines"][pid] += 1
            sid = cm.text(base.get("stage_id"), 40)
            if sid:
                key = self.stage_by_id.get((pid or "", sid)) or self.stage_any.get(sid)
                if key:
                    st = cm.STAGE_BY_KEY.get(key)
                    base["stage_raw"] = (st["raw"][0] if st and st["raw"] else (st or {}).get("label")) or key.replace("_", " ")
                elif not base.get("stage_raw"):
                    self.unmapped["stages"][f"{pid or '?'}:{sid}"] += 1
                    base["_keep_stage"] = True
            src = cm.text(base.get("lead_source_id"), 40)
            if src and not base.get("source_raw"):
                name = (self.refs.get("deal_sources") or {}).get(src)
                if name:
                    base["source_raw"] = name
                else:
                    self.unmapped["sources"][src] += 1
            if base.get("notes"):
                base["notes"] = strip_block(base["notes"])
        elif obj == "contact":
            for id_key, raw_key, ref in (("source_id", "lead_source", "contact_sources"), ("status_id", "lead_status", "contact_statuses")):
                v = cm.text(base.get(id_key), 40)
                if v and not base.get(raw_key) and (self.refs.get(ref) or {}).get(v):
                    base[raw_key] = self.refs[ref][v]
        return base

    # The other way, for pushes.
    def user_id_for(self, owner: Optional[str]) -> Optional[str]:
        if not owner:
            return None
        k = cm.name_key(owner)
        p = self.people.get(k)
        email = ((p or {}).get("email") or (owner if "@" in owner else "")).lower()
        for e in self.owner_by_id.values():
            if (email and (e.get("email") or "").lower() == email) or cm.name_key(e.get("name")) == k:
                return str(e["user_id"])
        return None

    def stage_ids_for(self, pipeline_key: Optional[str], stage: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        for p in self.pipelines:
            if p["key"] == (pipeline_key or "commercial"):
                s = next((s for s in p.get("stages") or [] if s["key"] == stage), None)
                return (str(p["digiprise_id"]) if p.get("digiprise_id") else None), (str(s["digiprise_stage_id"]) if s and s.get("digiprise_stage_id") else None)
        return None, None


def strip_block(notes: Optional[str]) -> Optional[str]:
    """Digiprise notes without the block MarkHub writes there (so a pull never echoes it back)."""
    if not notes or NOTES_START not in notes:
        return notes
    out = re.sub(re.escape(NOTES_START) + r".*?(" + re.escape(NOTES_END) + r"|$)", "", notes, flags=re.S).strip()
    return out or None


async def maps_doc() -> dict:
    return await _db().settings.find_one({"key": MAPS_KEY}, {"_id": 0}) or {}


async def load_maps() -> Maps:
    import crm

    async def load():
        db = _db()
        owners = await db.crm_owner_map.find({}, {"_id": 0}).to_list(None)
        pipelines = await db.crm_pipelines.find({}, {"_id": 0, "key": 1, "name": 1, "digiprise_id": 1, "stages": 1}).to_list(None)
        return owners, pipelines, await maps_doc()
    owners, pipelines, refs = await cache.memo("crm", "dp_maps", 60, load)
    if not pipelines:
        import crm_deals
        pipelines = (await crm_deals.context()).pipelines.values()
    return Maps(owners, list(pipelines), refs, await crm.people_map())


SEED_SHARE = 0.8  # an ID is paired with an owner's name only when that name is on at least this share of its records


async def seed_owner_map() -> int:
    """Owner map from what the exports already say. Two kinds of value arrive in an owner-ID column:
    - a real ID (no spaces: '1042', 'u-77'): paired with the owner name most often next to it, but only when that name is on
      at least SEED_SHARE of its records. The company export of 16 Dec 2026 shows why: its 'Owner User Id' disagrees with
      'Company owner' on 99% of rows, so a majority vote would map people to the wrong person;
    - a person's name or email ('Pat Rep', 'Pat Rep (Deactivated User)'): that person, never the record's other owner field.
    A name that is a MarkHub person gets their email. Entries someone edited are never changed."""
    import crm
    db = _db()
    people = await crm.people_map()
    pairs: Counter = Counter()
    named: Counter = Counter()
    for coll in ("crm_companies", "crm_contacts", "crm_deals"):
        async for r in db[coll].aggregate([{"$match": {"owner_user_id": {"$nin": [None, ""]}}},
                                           {"$group": {"_id": {"u": "$owner_user_id", "n": "$owner"}, "c": {"$sum": 1}}}]):
            u = str(r["_id"]["u"]).strip()
            if not cm.is_user_id(u):
                named[u] += r["c"]
            elif r["_id"].get("n"):
                pairs[(u, r["_id"]["n"])] += r["c"]
    totals: Counter = Counter()
    best: Dict[str, Tuple[str, int]] = {}
    for (u, n), c in pairs.items():
        totals[u] += c
        if u not in best or c > best[u][1]:
            best[u] = (n, c)
    added = 0
    for u, (n, c) in best.items():
        if c < SEED_SHARE * totals[u]:
            continue  # the records disagree about who this ID is: left for a person to map
        p = crm.person_for(n, people)
        added += await _upsert_owner(u, n, (p or {}).get("email"), "csv")
    for u in named:
        e = cm.email(u)
        n = None if e else cm.owner_name(u)[0]
        p = (await crm.person_by_email(e)) if e else crm.person_for(n, people)
        added += await _upsert_owner(u, (p or {}).get("name") or n, e or (p or {}).get("email"), "csv")
    return added


async def _upsert_owner(user_id: str, name: Optional[str], email: Optional[str], source: str) -> int:
    """Add or fill an owner map entry; a manual entry wins over anything seeded."""
    db = _db()
    key = str(user_id).strip()
    cur = await db.crm_owner_map.find_one({"key": key.lower()}, {"_id": 0})
    if cur and (cur.get("source") == "manual" or (cur.get("email") and not email) or (cur.get("email") == email and cur.get("name") == name)):
        return 0
    sets = {k: v for k, v in {"user_id": key, "name": name, "email": (email or "").lower() or None, "source": source, "at": now_iso()}.items() if v}
    await db.crm_owner_map.update_one({"key": key.lower()}, {"$set": sets}, upsert=True)
    cache.bump("crm")
    return 1


def _ref_id(r: dict, *keys) -> Optional[str]:
    for k in keys + ("id",):
        if r.get(k) not in (None, ""):
            return str(r[k])
    return None


def _ref_name(r: dict) -> Optional[str]:
    for k in ("name", "stageName", "pipelineName", "userName", "fullName", "displayName", "sourceName", "statusName", "label", "title"):
        if r.get(k):
            return cm.text(r[k], 120)
    first, last = r.get("firstName") or r.get("first_name"), r.get("lastName") or r.get("last_name")
    return cm.text(" ".join(x for x in (first, last) if x), 120) if first or last else None


async def fill_maps(kind: str, recs: List[dict]) -> int:
    """Fill the maps from a Digiprise reference list (owners, pipelines, stages, sources). Only gaps are filled."""
    import crm
    db = _db()
    n = 0
    if kind == "owners":
        people = await crm.people_map()
        for r in recs:
            uid = _ref_id(r, "USERID", "userId", "ownerId", "ownerUserId")
            name = _ref_name(r)
            email = cm.email(r.get("email") or r.get("emailId") or r.get("userEmail"))
            if uid:
                email = email or (crm.person_for(name, people) or {}).get("email")
                n += await _upsert_owner(uid, name, email, "digiprise")
    elif kind == "pipelines":
        for r in recs:
            pid, name = _ref_id(r, "pipelineId"), _ref_name(r)
            if not pid or not name:
                continue

            pls = await db.crm_pipelines.find({}, {"_id": 0}).to_list(None)
            if any(str(p.get("digiprise_id") or "") == pid for p in pls):
                continue
            key = cl.pipeline_key_of({"pipeline": name}, pls)
            if key and not next((p for p in pls if p["key"] == key and p.get("digiprise_id")), None):
                await db.crm_pipelines.update_one({"key": key}, {"$set": {"digiprise_id": pid}})
                n += 1
    elif kind == "stages":
        pls = await db.crm_pipelines.find({}, {"_id": 0}).to_list(None)
        by_dp = {str(p.get("digiprise_id")): p for p in pls if p.get("digiprise_id")}
        for r in recs:
            sid, name = _ref_id(r, "stageId", "dealStageId"), _ref_name(r)
            if str(r.get("pipelineId") or "") in cl.RETIRED_DIGIPRISE_IDS:
                continue  # a retired pipeline's stage ids never go onto another pipeline's stages
            pl = by_dp.get(str(r.get("pipelineId") or "")) or by_dp.get("7")
            if not sid or not name or not pl:
                continue
            key = cm.stage_of(name)["key"]
            stages = pl.get("stages") or []
            if any(str(s.get("digiprise_stage_id") or "") == sid for s in stages):
                continue
            for s in stages:
                if s["key"] == key and not s.get("digiprise_stage_id"):
                    s["digiprise_stage_id"] = sid
                    n += 1
                    break
            await db.crm_pipelines.update_one({"key": pl["key"]}, {"$set": {"stages": stages}})
    else:  # deal_sources, contact_sources, contact_statuses: id -> name
        doc = await maps_doc()
        cur = dict(doc.get(kind) or {})
        for r in recs:
            rid, name = _ref_id(r, "sourceId", "leadSourceId", "statusId", "contactSourceId", "contactStatusId"), _ref_name(r)
            if rid and name and rid not in cur:
                cur[rid] = name
                n += 1
        if n:
            await db.settings.update_one({"key": MAPS_KEY}, {"$set": {kind: cur}}, upsert=True)
    if n:
        cache.bump("crm")
    return n


async def maps_view() -> dict:
    db = _db()
    owners = await db.crm_owner_map.find({}, {"_id": 0}).sort("user_id", 1).to_list(None)
    pls = await db.crm_pipelines.find({}, {"_id": 0, "key": 1, "name": 1, "digiprise_id": 1, "active": 1, "stages": 1}).to_list(None)
    doc = await maps_doc()
    import crm
    cfg = await crm.settings()
    st = (await connection()).get("state") or {}
    return {
        "pipelines": [{"key": p["key"], "name": p.get("name"), "digiprise_id": p.get("digiprise_id"), "active": p.get("active", True)} for p in pls],
        "stages": [{"pipeline": p["key"], "stage": s["key"], "label": s.get("label"), "digiprise_stage_id": s.get("digiprise_stage_id")}
                   for p in pls for s in p.get("stages") or []],
        "owners": owners,
        "deal_sources": doc.get("deal_sources") or {}, "contact_sources": doc.get("contact_sources") or {},
        "contact_statuses": doc.get("contact_statuses") or {},
        "fields": {obj: {"mapping": (cfg.get("mapping") or {}).get(obj) or {},
                         "markhub_fields": [{"key": f["key"], "label": f["label"]} for f in cm.FIELDS[obj]]} for obj in cm.OBJECTS},
        "unmapped": st.get("unmapped") or {},
        "owners_without_email": sum(1 for o in owners if not o.get("email")),
    }


class OwnerMapIn(BaseModel):
    user_id: str = Field(max_length=60)
    email: Optional[str] = Field(default=None, max_length=200)
    name: Optional[str] = Field(default=None, max_length=120)


class StageMapIn(BaseModel):
    pipeline: str = Field(max_length=60)
    stage: str = Field(max_length=60)
    digiprise_stage_id: Optional[str] = Field(default=None, max_length=40)


class MapsIn(BaseModel):
    owners: Optional[List[OwnerMapIn]] = Field(default=None, max_length=2000)
    remove_owners: Optional[List[str]] = Field(default=None, max_length=2000)
    pipelines: Optional[Dict[str, Optional[str]]] = None   # pipeline key -> Digiprise pipeline ID
    stages: Optional[List[StageMapIn]] = Field(default=None, max_length=500)
    deal_sources: Optional[Dict[str, str]] = None
    contact_sources: Optional[Dict[str, str]] = None
    contact_statuses: Optional[Dict[str, str]] = None
    fields: Optional[Dict[Literal["deal", "company", "contact"], Dict[str, str]]] = None  # source field -> MarkHub field ("" = ignore)


@router.get("/maps")
async def get_maps():
    return await maps_view()


@router.put("/maps", dependencies=[admin_only])
async def put_maps(body: MapsIn, user: dict = Depends(get_current_admin)):
    db = _db()
    import crm
    for o in body.owners or []:
        email = cm.email(o.email) if o.email else None
        if o.email and not email:
            raise HTTPException(status_code=422, detail=f"{o.user_id}: that email address doesn't look right")
        await db.crm_owner_map.update_one({"key": o.user_id.strip().lower()}, {"$set": _drop_none({
            "user_id": o.user_id.strip(), "email": email, "name": o.name, "source": "manual", "at": now_iso(), "by": user["email"]})}, upsert=True)
    if body.remove_owners:
        await db.crm_owner_map.delete_many({"key": {"$in": [k.strip().lower() for k in body.remove_owners]}})
    pls = {p["key"]: p for p in await db.crm_pipelines.find({}, {"_id": 0}).to_list(None)}
    for key, pid in (body.pipelines or {}).items():
        if key not in pls:
            raise HTTPException(status_code=422, detail=f"Unknown pipeline {key}")
        await db.crm_pipelines.update_one({"key": key}, {"$set": {"digiprise_id": pid}} if pid else {"$unset": {"digiprise_id": ""}})
    for s in body.stages or []:
        pl = pls.get(s.pipeline)
        if not pl or not any(x["key"] == s.stage for x in pl.get("stages") or []):
            raise HTTPException(status_code=422, detail=f"Unknown stage {s.pipeline}/{s.stage}")
        for x in pl["stages"]:
            if s.digiprise_stage_id and str(x.get("digiprise_stage_id") or "") == s.digiprise_stage_id and x["key"] != s.stage:
                x.pop("digiprise_stage_id", None)  # one Digiprise stage maps to one MarkHub stage
            if x["key"] == s.stage:
                if s.digiprise_stage_id:
                    x["digiprise_stage_id"] = s.digiprise_stage_id
                else:
                    x.pop("digiprise_stage_id", None)
        await db.crm_pipelines.update_one({"key": s.pipeline}, {"$set": {"stages": pl["stages"]}})
    for kind in ("deal_sources", "contact_sources", "contact_statuses"):
        v = getattr(body, kind)
        if v is not None:
            await db.settings.update_one({"key": MAPS_KEY}, {"$set": {kind: {str(k): str(n)[:120] for k, n in v.items() if k and n}}}, upsert=True)
    if body.fields:
        cfg = await crm.settings()
        mapping = dict(cfg.get("mapping") or {})
        for obj, m in body.fields.items():
            for src, f in m.items():
                if f and f not in cm.FIELD_INDEX[obj]:
                    raise HTTPException(status_code=422, detail=f"Unknown MarkHub field {f}")
            mapping[obj] = {**(mapping.get(obj) or {}), **m}
        await crm.save_settings({"mapping": mapping})
    cache.bump("crm")
    await _audit("maps.updated", user["email"], {"owners": len(body.owners or []), "stages": len(body.stages or []), "fields": bool(body.fields)})
    return await maps_view()


@router.post("/maps/seed", dependencies=[admin_only])
async def post_seed_maps():
    return {"owners_added": await seed_owner_map(), **(await maps_view())}


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "")}


# --- Test -----------------------------------------------------------------------------------------------------------------

@router.post("/test", dependencies=[admin_only])
async def test_connection():
    c = await connection()
    if not c["base_url"]:
        raise HTTPException(status_code=422, detail="Set the Digiprise address first")
    out: dict = {"checked_at": now_iso(), "objects": {}, "maps": {}}
    async with client() as http:
        if c.get("health_path"):
            try:
                r = await http.get(c["base_url"] + c["health_path"], headers=headers(c), timeout=20)
                out["health"] = {"status": r.status_code, "ok": r.is_success}
            except httpx.HTTPError as exc:
                out["health"] = {"ok": False, "error": str(exc)[:200]}
        import crm
        cfg = await crm.settings()
        for obj in c["objects"]:
            try:
                r = await http.get(c["base_url"] + c["paths"][obj], params={c["size_param"]: 3, **({c["page_param"]: 1} if c["page_style"] == "page" else {})},
                                   headers=headers(c), timeout=30)
                recs = [flatten(x) for x in _records(r.json(), c.get("results_key") or "")] if r.is_success else []
                seen = sorted({k for x in recs for k in x})
                mapping = cm.build_mapping(obj, seen, (cfg.get("mapping") or {}).get(obj)) if recs else {}
                out["objects"][obj] = {"status": r.status_code, "ok": r.is_success, "records": len(recs), "fields_seen": seen[:80],
                                       "mapped": {k: v for k, v in mapping.items() if v}, "not_mapped": [k for k in seen if not mapping.get(k)][:80],
                                       "modified_field": next((k for k in _MODIFIED if k in seen), None),
                                       "error": None if r.is_success else (r.text or "")[:300]}
            except (httpx.HTTPError, ValueError) as exc:
                out["objects"][obj] = {"ok": False, "error": str(exc)[:300]}
        # Reference lists fill the maps (only gaps; a missing list is not an error).
        for kind, path in (c.get("ref_paths") or {}).items():
            if not path:
                continue
            try:
                r = await http.get(c["base_url"] + path, headers=headers(c), timeout=30)
                if r.is_success:
                    recs = [flatten(x) for x in _records(r.json(), "")]
                    out["maps"][kind] = {"records": len(recs), "filled": await fill_maps(kind, recs)}
                else:
                    out["maps"][kind] = {"status": r.status_code}
            except (httpx.HTTPError, ValueError) as exc:
                out["maps"][kind] = {"error": str(exc)[:200]}
    out["maps"]["owners_from_exports"] = await seed_owner_map()
    out["ok"] = bool(out["objects"]) and all(v.get("ok") for v in out["objects"].values())
    await _state({"last_test": out})
    return out


# --- Pull -----------------------------------------------------------------------------------------------------------------

async def _pull_object(c: dict, obj: str, http: httpx.AsyncClient, *, full: bool, by: str, touched: Dict[str, set], maps_seen: Dict[str, Counter]) -> dict:
    import crm
    state = c.get("state") or {}
    cur = (state.get("cursor") or {}).get(obj)
    if full or not cur:
        start = {"since": None if full else (state.get("watermark") or {}).get(obj)}
        cur = None
    else:
        start = dict(cur)
    max_seen = start.get("max_seen")
    total: Counter = Counter()
    pages, complete, error = 0, False, None
    cap = int(c["max_pages"])
    try:
        async for recs, nxt in fetch(c, obj, http, start):
            pages += 1
            for r in recs:
                ts = modified_of(r, c.get("modified_field") or "")
                if ts and (not max_seen or ts > max_seen):
                    max_seen = ts
            if recs:
                counts = await crm.ingest(obj, recs, source="api", by=by, relink_after=False, touched=touched[obj], unmapped=maps_seen)
                total.update({k: v for k, v in counts.items() if isinstance(v, (int, float))})
            if nxt is None:
                complete = True
                break
            pos = {**nxt, "max_seen": max_seen, "pages": int(start.get("pages") or 0) + pages, "started_at": start.get("started_at") or now_iso()}
            await _state({f"cursor.{obj}": pos})
            if pages >= cap:
                break
    except Exception as exc:  # noqa: BLE001 - the saved cursor is where the next run continues
        logger.warning("Digiprise %s pull stopped: %s", obj, exc)
        error = str(exc)[:300]
    res: dict = {**total, "pages": pages, "complete": complete, "partial": not complete}
    if complete:
        wm = (state.get("watermark") or {}).get(obj)
        if max_seen and (not wm or max_seen > wm):
            wm = max_seen
        sets = {f"last_complete.{obj}": now_iso()}
        if wm:
            sets[f"watermark.{obj}"] = wm
        await _state(sets, unset=[f"cursor.{obj}"])
        res["watermark"] = wm
    elif not error:
        res["note"] = f"Stopped after {cap} pages: the next run continues from here"
    if error:
        res["error"] = error
    return res


async def sync(objects: Optional[List[str]] = None, *, full: bool = False, by: str = "system") -> dict:
    """One pull pass (or a shadow pass in shadow mode). Call it from the background task, never from a request."""
    import crm
    import ops
    c = await connection()
    if not c["base_url"]:
        return {"skipped": "not configured"}
    if c["mode"] == "off":
        return {"skipped": "off"}
    if c["mode"] == "shadow":
        return await shadow(objects, by=by)
    out: dict = {}
    touched: Dict[str, set] = {o: set() for o in OBJECTS}
    seen: Dict[str, Counter] = {}
    async with ops.run("crm_sync", by=by) as run:
        async with client() as http:
            for obj in [o for o in OBJECTS if o in (objects or c["objects"])]:
                out[obj] = await _pull_object(c, obj, http, full=full, by=by, touched=touched, maps_seen=seen)
                if out[obj].get("partial"):
                    run["status_override"] = "partial"
        n = sum(len(v) for v in touched.values())
        if n > 2000:  # a first pull: everything at once
            out["links"] = await crm.relink()
        elif n:
            import crm_links
            await crm_links._after_change(deal_ids=touched["deal"], contact_ids=touched["contact"], account_ids=touched["company"], heavy=True)
            out["links"] = {"relinked": n}
        if touched["deal"]:
            await crm.snapshot()
        run["counts"] = {f"{o}_{k}": v for o, t in out.items() if isinstance(t, dict) for k, v in t.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    partial = any(isinstance(t, dict) and t.get("partial") for t in out.values())
    failed = any(isinstance(t, dict) and t.get("error") for t in out.values())
    out["partial"] = partial
    await _state({"last_sync": {"at": now_iso(), "by": by, "result": out, "ok": not partial and not failed, "partial": partial},
                  "unmapped": {k: dict(v.most_common(50)) for k, v in seen.items() if v}})
    return out


# --- The background task ------------------------------------------------------------------------------------------------

_task: Optional[asyncio.Task] = None
_lock = asyncio.Lock()
LEASE_MINUTES = 15


async def _take_lease() -> bool:
    """One runner across processes: a lease on the connection settings, renewed while the run is alive."""
    now = now_iso()
    until = (datetime.now(timezone.utc) + timedelta(minutes=LEASE_MINUTES)).isoformat()
    res = await _db().settings.update_one({"key": KEY, "$or": [{"state.lease": None}, {"state.lease.until": {"$lt": now}}]},
                                          {"$set": {"state.lease": {"until": until, "at": now}}})
    if res.matched_count:
        return True
    if not await _db().settings.find_one({"key": KEY}, {"_id": 1}):
        await _db().settings.update_one({"key": KEY}, {"$set": {"state.lease": {"until": until, "at": now}}}, upsert=True)
        return True
    return False


async def run_queued() -> Optional[dict]:
    """Run the queued (or due) pull once, under the lock. The ops loop and "Sync now" start this as a task."""
    if _lock.locked():
        return None
    async with _lock:
        if not await _take_lease():
            return None
        try:
            c = await connection()
            q = (c.get("state") or {}).get("queued") or {}
            await _state(unset=["queued"])
            await _state({"running": {"at": now_iso(), "by": q.get("by") or "schedule"}})
            return await sync(q.get("objects"), full=bool(q.get("full")), by=q.get("by") or "system")
        except Exception:  # noqa: BLE001
            logger.exception("Digiprise pull failed")
            return None
        finally:
            await _state(unset=["lease", "running"])


def start_task() -> bool:
    """Start the pull in the background (not when this process does no scheduled work: the ops loop's process does)."""
    global _task
    if not _bg() or (_task and not _task.done()):
        return False
    _task = asyncio.create_task(run_queued())
    return True


async def queue(objects: Optional[List[str]] = None, *, full: bool = False, by: str = "system") -> dict:
    await _state({"queued": {"at": now_iso(), "by": by, "objects": objects, "full": full}})
    started = start_task()
    return {"queued": True, "started": started}


class SyncIn(BaseModel):
    objects: Optional[List[Literal["deal", "company", "contact"]]] = None
    full: bool = False


@router.post("/sync", status_code=202, dependencies=[admin_only])
async def sync_now(body: SyncIn, user: dict = Depends(get_current_admin)):
    """Queue a pull (in shadow mode, a shadow pass). The result shows on the connection card and in health."""
    c = await connection()
    if not c["base_url"]:
        raise HTTPException(status_code=422, detail="Set the Digiprise address first")
    if c["mode"] == "off":
        raise HTTPException(status_code=409, detail="Choose a mode first: shadow to compare without writing, or pull")
    return await queue(body.objects, full=body.full, by=user["email"])


@router.get("/log")
async def connection_log():
    return await _db().crm_connection_log.find({}, {"_id": 0}).sort("at", -1).to_list(100)


async def maybe_sync() -> bool:
    """Called from the ops loop: starts the background pull when one is queued, a partial run has more to read, or the
    interval has passed. It never runs the pull itself."""
    c = await connection()
    if c["mode"] == "off" or not c["base_url"]:
        return False
    st = c.get("state") or {}
    due = bool(st.get("queued") or st.get("cursor") or (st.get("shadow") or {}).get("cursor"))
    if not due and c["mode"] in ("pull", "two_way"):
        last = (st.get("last_sync") or {}).get("at")
        due = not last or datetime.fromisoformat(last) <= datetime.now(timezone.utc) - timedelta(minutes=int(c["interval_minutes"]))
    return start_task() if due else False


# --- Shadow mode and the reconciliation report ---------------------------------------------------------------------------

COMPARE = {"deal": ("name", "stage", "amount", "close_date", "owner"), "company": ("name", "domain", "country", "owner"),
           "contact": ("name", "email", "title", "company_name", "owner")}


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 0.005
    if isinstance(a, str) and isinstance(b, str):
        return cm.name_key(a) == cm.name_key(b)
    return a == b


async def classify(obj: str, recs: List[dict], run_id: str, maps: Maps, cfg: dict) -> Counter:
    """Shadow: what ingesting these Digiprise records would do, written to crm_sync_shadow. Nothing else is written."""
    import crm_links
    today = cm.parse_date(now_iso())
    headers_ = sorted({k for r in recs for k in r})
    mapping = cm.build_mapping(obj, headers_, (cfg.get("mapping") or {}).get(obj))
    ns: List[dict] = []
    for r in recs:
        try:
            base, _ = cm.read_row(obj, r, mapping, keep_extra=0)
            maps.apply(obj, base)
            n = cm.NORMALISERS[obj](base, today=today, aliases=cfg.get("owner_aliases") or {}, legacy_before=cfg.get("legacy_before"),
                                    stalled_days=cfg.get("stalled_days"))
        except Exception:  # noqa: BLE001
            continue
        if n.get("name") or n.get("email") or n.get("domain"):
            ns.append(n)
    counts: Counter = Counter()
    if not ns:
        return counts
    res = crm_links.Resolver(obj, "api")
    targets = await res.resolve(ns)
    rows = []
    for n, t in zip(ns, targets):
        status = "new" if t.get("new") else ("ambiguous" if t.get("ambiguous") else ("id" if t.get("basis") == "id" else "claim"))
        row = {"run_id": run_id, "obj": obj, "external_id": n.get("external_id"), "status": status, "at": now_iso()}
        if status != "new":
            row["markhub_id"] = t["id"]
            old = t.get("old") or {}
            if old.get("amount_source") == "lines" and old.get("source_amount") is not None:
                old = {**old, "amount": old["source_amount"]}  # the amount Digiprise sent, not the sum of the split product lines
            diffs = [{"field": f, "markhub": old.get(f), "digiprise": n.get(f)} for f in COMPARE[obj]
                     if n.get(f) not in (None, "") and old.get(f) not in (None, "") and not _same(old.get(f), n.get(f))
                     and not (obj == "company" and f == "name"  # 'Acme Inc' is 'Acme', and a row merged in on its domain keeps its name
                              and cm.company_key(n[f]) in {cm.company_key(a) for a in [old[f], *(old.get("aliases") or [])]})
                     and not (f in ("stage", "owner") and n.get("_keep_" + f))]
            if diffs:
                row["conflicts"] = diffs
                counts["conflicts"] += 1
        if status != "id" or row.get("conflicts"):
            row["name"] = cm.text(n.get("name") or n.get("email") or n.get("domain"), 120)
        counts[status] += 1
        rows.append(row)
    if rows:
        await _db().crm_sync_shadow.insert_many(rows)
    return counts


async def shadow(objects: Optional[List[str]] = None, *, by: str = "system", restart: bool = False) -> dict:
    """A shadow pass: read everything from Digiprise and compare it with MarkHub, writing only the report.
    Resumes a partial pass; a finished pass is started again from the top."""
    import crm
    import ops
    c = await connection()
    st = c.get("state") or {}
    sh = dict(st.get("shadow") or {})
    if restart or not sh.get("run_id") or sh.get("complete"):
        sh = {"run_id": uuid.uuid4().hex, "started_at": now_iso(), "by": by, "complete": False, "counts": {}, "cursor": {}, "done": []}
        await _db().crm_sync_shadow.delete_many({})
    await seed_owner_map()
    maps = await load_maps()
    cfg = await crm.settings()
    cap = int(c["max_pages"])
    objs = [o for o in OBJECTS if o in (objects or c["objects"])]
    async with ops.run("crm_shadow", by=by) as run:
        async with client() as http:
            for obj in objs:
                if obj in sh["done"]:
                    continue
                start = (sh.get("cursor") or {}).get(obj) or {"since": None}
                counts = Counter(sh["counts"].get(obj) or {})
                pages = 0
                try:
                    async for recs, nxt in fetch(c, obj, http, start):
                        pages += 1
                        counts.update(await classify(obj, recs, sh["run_id"], maps, cfg))
                        sh["counts"][obj] = dict(counts)
                        if nxt is None:
                            sh["done"].append(obj)
                            sh["cursor"].pop(obj, None)
                            break
                        sh["cursor"][obj] = nxt
                        await _state({"shadow": sh})
                        if pages >= cap:
                            break
                except Exception as exc:  # noqa: BLE001
                    sh.setdefault("errors", {})[obj] = str(exc)[:300]
                    logger.warning("Digiprise shadow %s stopped: %s", obj, exc)
        if all(o in sh["done"] for o in objs):
            for obj in objs:
                sh["counts"].setdefault(obj, {})["markhub_only"] = await _markhub_only(obj, sh["run_id"])
            sh.update({"complete": True, "finished_at": now_iso()})
            sh.pop("errors", None)
        sh["unmapped"] = {k: dict(v.most_common(50)) for k, v in maps.unmapped.items() if v}
        run["counts"] = {f"{o}_{k}": v for o, t in sh["counts"].items() for k, v in t.items() if isinstance(v, int)}
        if not sh["complete"]:
            run["status_override"] = "partial"
    await _state({"shadow": sh, "unmapped": sh.get("unmapped") or {}})
    return {"shadow": True, "run_id": sh["run_id"], "complete": sh["complete"], "counts": sh["counts"], "partial": not sh["complete"]}


async def _markhub_only(obj: str, run_id: str) -> int:
    """MarkHub records no Digiprise record matched in this pass (created in MarkHub, or gone from Digiprise)."""
    db = _db()
    seen = set(await db.crm_sync_shadow.distinct("markhub_id", {"run_id": run_id, "obj": obj}))
    n = 0
    sample = []
    async for d in db[cm_coll(obj)].find({"merged_into": {"$exists": False}, "in_source": {"$ne": False}}, {"_id": 0, "id": 1, "name": 1, "origin": 1}):
        if d["id"] not in seen:
            n += 1
            if len(sample) < 200:
                sample.append({"run_id": run_id, "obj": obj, "status": "markhub_only", "markhub_id": d["id"], "name": cm.text(d.get("name"), 120),
                               "origin": d.get("origin"), "at": now_iso()})
    if sample:
        await db.crm_sync_shadow.insert_many(sample)
    return n


def cm_coll(obj: str) -> str:
    return {"deal": "crm_deals", "company": "crm_companies", "contact": "crm_contacts"}[obj]


@router.get("/reconcile")
async def reconcile_report(obj: Optional[Literal["deal", "company", "contact"]] = None,
                           status: Optional[Literal["id", "claim", "new", "ambiguous", "markhub_only", "claimed", "conflicts"]] = None,
                           limit: int = Query(100, ge=1, le=500), skip: int = Query(0, ge=0)):
    """The shadow report: counts per object, and the rows for one status (conflicts = rows with field differences)."""
    c = await connection()
    sh = (c.get("state") or {}).get("shadow") or {}
    q: dict = {"run_id": sh.get("run_id")}
    if obj:
        q["obj"] = obj
    if status == "conflicts":
        q["conflicts"] = {"$exists": True}
    elif status:
        q["status"] = status
    else:
        q["status"] = {"$ne": "id"}
    rows = await _db().crm_sync_shadow.find(q, {"_id": 0}).sort([("obj", 1), ("status", 1)]).skip(skip).to_list(limit)
    return {"run": {k: v for k, v in sh.items() if k != "cursor"}, "rows": rows, "total": await _db().crm_sync_shadow.count_documents(q)}


class ClaimIn(BaseModel):
    obj: Optional[Literal["deal", "company", "contact"]] = None
    external_ids: Optional[List[str]] = Field(default=None, max_length=5000)


async def claim(obj: Optional[str] = None, external_ids: Optional[List[str]] = None, by: str = "system") -> dict:
    """Write the Digiprise IDs from the shadow report onto the MarkHub records they matched by fingerprint, so the first
    live pull updates those records instead of adding copies. An ID already mapped elsewhere is left alone."""
    import crm_push
    db = _db()
    c = await connection()
    sh = (c.get("state") or {}).get("shadow") or {}
    q: dict = {"run_id": sh.get("run_id"), "status": "claim", "external_id": {"$nin": [None, ""]}}
    if obj:
        q["obj"] = obj
    if external_ids:
        q["external_id"] = {"$in": [str(x) for x in external_ids]}
    counts: Counter = Counter()
    claimed_by = "manual" if external_ids else "sync"
    async for row in db.crm_sync_shadow.find(q, {"_id": 0}):
        o, ext, mid = row["obj"], str(row["external_id"]), row["markhub_id"]
        cur = await db.crm_external_ids.find_one({"obj": o, "system": "digiprise", "external_id": ext}, {"_id": 0, "markhub_id": 1})
        if cur and cur["markhub_id"] != mid and await db[cm_coll(o)].find_one({"id": cur["markhub_id"]}, {"_id": 1}):
            counts["skipped_taken"] += 1
            continue
        rec = await db[cm_coll(o)].find_one({"id": mid}, {"_id": 0, "id": 1, "external_id": 1})
        if rec is None or (rec.get("external_id") and str(rec["external_id"]) != ext):
            counts["skipped_has_other_id"] += 1
            continue
        await db.crm_external_ids.update_one({"obj": o, "system": "digiprise", "external_id": ext},
                                             {"$set": {"markhub_id": mid, "claimed_at": now_iso(), "claimed_by": claimed_by}}, upsert=True)
        await db[cm_coll(o)].update_one({"id": mid}, {"$set": {"external_id": ext, "match_key": f"dp:{ext}"}})
        await db.crm_sync_shadow.update_one({"run_id": row["run_id"], "obj": o, "external_id": row["external_id"]}, {"$set": {"status": "claimed"}})
        counts[f"{o}_claimed"] += 1
    if counts:
        cache.bump("crm")
    counts["released_pushes"] = await crm_push.release_held()
    await _state({"last_claim": {"at": now_iso(), "by": by, "counts": dict(counts)}})
    await _audit("claim", by, dict(counts))
    return dict(counts)


@router.post("/claim", status_code=202, dependencies=[admin_only])
async def post_claim(body: ClaimIn, user: dict = Depends(get_current_admin)):
    sh = ((await connection()).get("state") or {}).get("shadow") or {}
    if not sh.get("run_id"):
        raise HTTPException(status_code=409, detail="Run shadow mode first: the claim uses its report")
    if not _bg():
        return {"done": True, "counts": await claim(body.obj, body.external_ids, user["email"])}

    async def go():
        try:
            await claim(body.obj, body.external_ids, user["email"])
        except Exception:  # noqa: BLE001
            logger.exception("Digiprise claim failed")
    asyncio.create_task(go())
    return {"queued": True}


# --- Conflicts, dead letters, health -------------------------------------------------------------------------------------

@router.get("/conflicts")
async def list_conflicts(obj: Optional[Literal["deal", "company", "contact"]] = None, limit: int = Query(100, ge=1, le=500)):
    q = {"obj": obj} if obj else {}
    return {"conflicts": await _db().crm_sync_conflicts.find(q, {"_id": 0}).sort("at", -1).to_list(limit),
            "total": await _db().crm_sync_conflicts.count_documents(q)}


@router.get("/dead-letters")
async def dead_letters(limit: int = Query(100, ge=1, le=500)):
    items = await _db().ops_outbox.find({"target": "digiprise", "status": {"$in": ["dead_letter", "held"]}}, {"_id": 0}).sort("created_at", -1).to_list(limit)
    return {"items": items, "dead_letter": sum(1 for i in items if i["status"] == "dead_letter"), "held": sum(1 for i in items if i["status"] == "held")}


class ReplayIn(BaseModel):
    ids: Optional[List[str]] = Field(default=None, max_length=1000)
    all: bool = False


@router.post("/dead-letters/replay", dependencies=[admin_only])
async def replay_dead_letters(body: ReplayIn, user: dict = Depends(get_current_admin)):
    import crm_push
    n = await crm_push.replay(body.ids if not body.all else None)
    await _audit("dead_letters.replayed", user["email"], {"count": n})
    return {"replayed": n}


@router.post("/dead-letters/{item_id}/replay", dependencies=[admin_only])
async def replay_one(item_id: str, user: dict = Depends(get_current_admin)):
    import crm_push
    n = await crm_push.replay([item_id])
    if not n:
        raise HTTPException(status_code=404, detail="Nothing to replay with that id")
    await _audit("dead_letters.replayed", user["email"], {"count": n, "id": item_id})
    return {"replayed": n}


def _lag_hours(wm: Optional[str]) -> Optional[float]:
    if not wm:
        return None
    try:
        dt = datetime.fromisoformat(wm if "T" in wm else wm + "T00:00:00")
        dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 1)
    except ValueError:
        return None


async def health() -> dict:
    """The sync health card: mode, pulls, lag per object, partial runs, the outbox, dead letters, webhooks, conflicts."""
    db = _db()
    c = await connection()
    st = c.get("state") or {}
    day = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    pending, held, dead, oldest, wh_ok, wh_failed, wh_last, conflicts = await asyncio.gather(
        db.ops_outbox.count_documents({"target": "digiprise", "status": "pending"}),
        db.ops_outbox.count_documents({"target": "digiprise", "status": "held"}),
        db.ops_outbox.count_documents({"target": "digiprise", "status": "dead_letter"}),
        db.ops_outbox.find_one({"target": "digiprise", "status": "pending"}, {"_id": 0, "created_at": 1}, sort=[("created_at", 1)]),
        db.crm_webhook_events.count_documents({"at": {"$gte": day}, "status": {"$in": ["processed", None]}}),
        db.crm_webhook_events.count_documents({"at": {"$gte": day}, "status": "failed"}),
        db.crm_webhook_events.find_one({}, {"_id": 0, "at": 1, "status": 1}, sort=[("at", -1)]),
        db.crm_sync_conflicts.count_documents({"at": {"$gte": week}}))
    last = st.get("last_sync") or {}
    objs = {}
    for o in c["objects"]:
        wm, done = (st.get("watermark") or {}).get(o), (st.get("last_complete") or {}).get(o)
        # Lag: hours since MarkHub last caught up with Digiprise. The watermark is Digiprise's newest change, which can be old
        # simply because nobody edited anything there.
        objs[o] = {"watermark": wm, "lag_hours": _lag_hours(done), "last_complete": done,
                   "resuming": bool((st.get("cursor") or {}).get(o)), "last": ((last.get("result") or {}).get(o) or {})}
    unmapped = st.get("unmapped") or {}
    lags = [v["lag_hours"] for v in objs.values() if v["lag_hours"] is not None]
    owners_no_email = await db.crm_owner_map.count_documents({"email": {"$in": [None, ""]}})
    out = {"mode": c["mode"], "configured": bool(c["base_url"]), "token_set": bool(c.get("token")), "webhook_enabled": bool(c.get("webhook_enabled")),
           "last_pull": {k: last.get(k) for k in ("at", "by", "ok", "partial")}, "partial": bool(last.get("partial") or st.get("cursor")),
           "running": st.get("running"), "queued": st.get("queued"), "objects": objs, "lag_hours": max(lags) if lags else None,
           "interval_minutes": c["interval_minutes"],
           "outbox": {"pending": pending, "held": held, "dead_letter": dead, "oldest_pending": (oldest or {}).get("created_at")},
           "webhook": {"last_at": (wh_last or {}).get("at"), "processed_24h": wh_ok, "failed_24h": wh_failed},
           "conflicts_7d": conflicts, "unmapped": {k: len(v) for k, v in unmapped.items()}, "owners_without_email": owners_no_email,
           "shadow": {k: v for k, v in (st.get("shadow") or {}).items() if k not in ("cursor",)}, "deprecated": c.get("deprecated") or []}
    problems = []
    if c["mode"] in ("pull", "two_way"):
        if not last.get("at"):
            problems.append("no pull has finished yet")
        elif out["partial"]:
            problems.append("the last pull stopped early: it continues on the next run")
        elif last.get("ok") is False:
            problems.append("the last pull failed")
        if out["lag_hours"] is not None and out["lag_hours"] * 60 > 2 * int(c["interval_minutes"]) + 24 * 60:
            problems.append(f"Digiprise changes are {out['lag_hours']} hours behind")
    if any(out["unmapped"].values()):
        problems.append("some Digiprise owners, stages or sources are not mapped: " + ", ".join(f"{v} {k}" for k, v in out["unmapped"].items() if v))
    if dead:
        problems.append(f"{dead} push(es) failed for good: replay them from the dead letters")
    if held and c["mode"] == "two_way":
        problems.append(f"{held} push(es) wait for a Digiprise ID: claim the records from the shadow report")
    out["problems"] = problems
    out["ok"] = not problems and c["mode"] != "off"
    return out


@router.get("/health")
async def get_health():
    return await health()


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


def _event_obj(ev: dict) -> Optional[str]:
    obj = _OBJ_ALIASES.get(str(ev.get("object") or ev.get("type") or ev.get("objectType") or "").lower().split(".")[0])
    if not obj:
        m = re.match(r"(\w+)\.", str(ev.get("event") or ev.get("subscriptionType") or ""))
        obj = _OBJ_ALIASES.get((m.group(1) if m else "").lower())
    return obj


def _event_record(ev: dict) -> dict:
    rec = flatten(ev.get("data") or ev.get("record") or ev.get("properties") and {"properties": ev["properties"], "id": ev.get("objectId") or ev.get("id")} or {})
    if rec and not any(rec.get(k) for k in ("id", "hs_object_id", "Record ID", "dealId", "companyId", "contactId")) and (ev.get("objectId") or ev.get("record_id")):
        rec["id"] = ev.get("objectId") or ev.get("record_id")
    return rec


@public.post("/webhook")
async def webhook(request: Request, x_digiprise_signature: Optional[str] = Header(default=None), x_markhub_key: Optional[str] = Header(default=None)):
    """Digiprise pushes changes here. Body: one event or a list, each {object, event, event_id?, data | record}.
    Answers 503 when the change could not be saved, so Digiprise retries it; only a saved event is a duplicate."""
    c = await connection()
    if not c.get("webhook_enabled") or c["mode"] == "off":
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
    import crm_links
    db = _db()
    groups: Dict[str, List[dict]] = {}
    deleted: List[Tuple[str, str]] = []
    keys: List[str] = []
    dup = 0
    for ev in events[:2000]:
        if not isinstance(ev, dict):
            continue
        obj = _event_obj(ev)
        if not obj:
            continue
        rec = _event_record(ev)
        # A real event id, else the record's id and change time, else the whole event: a second change to the same record
        # is never taken for a retry.
        rid = next((rec.get(k) for k in ("id", "dealId", "companyId", "contactId") if rec.get(k)), None)
        mod = modified_of(rec)
        eid = str(ev.get("event_id") or ev.get("eventId") or "") or (f"{obj}:{rid}:{mod}" if rid and mod else "") \
            or hashlib.sha1(json.dumps(ev, sort_keys=True, default=str).encode()).hexdigest()
        if eid in keys:
            dup += 1
            continue
        seen = await db.crm_webhook_events.find_one({"key": eid}, {"_id": 0, "key": 1, "status": 1})
        if seen is not None and seen.get("status", "processed") == "processed":
            dup += 1  # Digiprise retried an event MarkHub already saved
            continue
        await db.crm_webhook_events.update_one({"key": eid}, {"$set": {"status": "received", "at": now_iso(), "object": obj}}, upsert=True)
        keys.append(eid)
        if str(ev.get("event") or ev.get("action") or "").lower().endswith(("deleted", "delete", "removed")):
            if rid or ev.get("objectId"):
                deleted.append((obj, str(rid or ev.get("objectId"))))
            continue
        if rec:
            groups.setdefault(obj, []).append(rec)
    out: dict = {"duplicates": dup}
    try:
        if c["mode"] == "shadow":
            cfg = await crm.settings()
            maps = await load_maps()
            run_id = ((c.get("state") or {}).get("shadow") or {}).get("run_id") or "webhook"
            for obj, recs in groups.items():
                out[obj] = dict(await classify(obj, recs, run_id, maps, cfg))
            out["shadow"] = True
        else:
            touched: Dict[str, set] = {o: set() for o in OBJECTS}
            for obj in [o for o in OBJECTS if o in groups]:
                out[obj] = await crm.ingest(obj, groups[obj], source="webhook", relink_after=False, touched=touched[obj])
            for obj, rid in deleted:  # through the ID map, so a record claimed from a CSV row is found too
                n = await remove(obj, rid, "webhook")
                out["deleted"] = out.get("deleted", 0) + n
                mid = await crm_links.resolve_external(obj, rid)
                if mid:
                    touched[obj].add(mid)
            if any(touched.values()):
                await crm_links._after_change(deal_ids=touched["deal"], contact_ids=touched["contact"], account_ids=touched["company"], heavy=True)
                cache.bump("crm")
    except Exception as exc:  # noqa: BLE001 - Digiprise retries on 5xx; the receipt is not a duplicate until it is processed
        logger.exception("Digiprise webhook ingest failed")
        if keys:
            await db.crm_webhook_events.update_many({"key": {"$in": keys}}, {"$set": {"status": "failed", "error": str(exc)[:300]}})
        return JSONResponse(status_code=503, content={"ok": False, "detail": "MarkHub could not save this change: please retry"})
    if keys:
        await db.crm_webhook_events.update_many({"key": {"$in": keys}}, {"$set": {"status": "processed", "processed_at": now_iso()}, "$unset": {"error": ""}})
    await _state({"last_webhook": {"at": now_iso(), "events": len(keys), "duplicates": dup}})
    return {"ok": True, **out}


async def remove(obj: str, external_id: str, source: str) -> int:
    """Digiprise deleted (or merged away) a record: it leaves MarkHub's views, kept with in_source false, and a deal gets a
    'removed' event. Found through the ID map, so records claimed from CSV rows are found too."""
    import crm_links
    db = _db()
    mid = await crm_links.resolve_external(obj, external_id)
    if not mid:
        return 0
    res = await db[cm_coll(obj)].update_one({"id": mid, "in_source": {"$ne": False}}, {"$set": {"in_source": False, "removed_at": now_iso()}})
    if res.modified_count and obj == "deal":
        await db.crm_deal_events.insert_one({"id": str(uuid.uuid4()), "deal_id": mid, "at": now_iso()[:10], "detected_at": now_iso(), "source": source,
                                             "kind": "removed", "field": None})
    return res.modified_count


async def ensure_indexes() -> None:
    db = _db()
    await asyncio.gather(
        db.crm_owner_map.create_index("key", unique=True),
        db.crm_sync_shadow.create_index([("run_id", 1), ("obj", 1), ("status", 1)]),
        db.crm_sync_conflicts.create_index([("at", -1)]),
    )
