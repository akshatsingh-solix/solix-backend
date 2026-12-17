"""Database storage: keep MarkHub well inside its database plan.

MongoDB Atlas refuses every write once a plan's storage is used up (the free plan: 512 MB), and then nothing works:
not the website's forms, not imports, not even a server start. This module keeps usage under a target share of the
plan (55% by default) so there is always room:

* Logs, caches and raw browsing events have retention periods. Normal periods apply every hour.
* When usage is above the target, the periods are shortened step by step, least valuable data first, down to a floor,
  until usage is back under the target. Business records (leads, accounts, CRM, content, sends) are never pruned here.
* Large writes (CRM imports) are checked first: an import that would take usage over the ceiling (60%) is refused
  with the numbers, and a running import pauses when the ceiling is reached.
* The owner sees usage, the largest collections and the clean-up history in Settings → Storage.

Usage is data size plus index size, the measure Atlas applies to shared plans.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import database
from auth import get_current_admin, require_roles

logger = logging.getLogger("solix.storage")
router = APIRouter(prefix="/api/admin/storage", tags=["storage"], dependencies=[Depends(get_current_admin)])
admin_only = Depends(require_roles("admin"))

DEFAULTS = {"limit_mb": int(os.environ.get("STORAGE_LIMIT_MB", "512")), "target_pct": 55, "ceiling_pct": 60}
MB = 1024 * 1024

# (collection, time field, "iso" text or "date", normal days, floor days, extra filter, what it is)
# In order: the first rules lose the least when shortened.
RULES: List[dict] = [
    {"coll": "web_cache", "field": "at", "kind": "date", "days": 30, "floor": 1, "label": "Web lookups cache"},
    {"coll": "seo_cache", "field": "at", "kind": "iso", "days": 30, "floor": 1, "label": "SEO data cache"},
    {"coll": "ip_cache", "field": "at", "kind": "date", "days": 90, "floor": 7, "label": "Visitor network cache"},
    {"coll": "crm_webhook_events", "field": "at", "kind": "iso", "days": 30, "floor": 3, "label": "Digiprise webhook receipts"},
    {"coll": "crm_connection_log", "field": "at", "kind": "iso", "days": 90, "floor": 14, "label": "Digiprise connection log"},
    {"coll": "login_attempts", "field": "last_attempt", "kind": "iso", "days": 30, "floor": 1, "label": "Sign-in attempts"},
    {"coll": "ops_runs", "field": "started_at", "kind": "iso", "days": 45, "floor": 7, "label": "Background job history",
     "filter": {"status": {"$ne": "running"}}},
    {"coll": "webhook_events", "field": "received_at", "kind": "iso", "days": 60, "floor": 7, "label": "Email and LinkedIn webhook receipts"},
    {"coll": "notifications", "field": "created_at", "kind": "iso", "days": 120, "floor": 30, "label": "Alert history"},
    {"coll": "vendor_usage", "field": "at", "kind": "iso", "days": 400, "floor": 60, "label": "Vendor usage records"},
    {"coll": "events", "field": "at_dt", "kind": "date", "days": 180, "floor": 45, "label": "Website page events (raw)"},
    {"coll": "visitors", "field": "last_seen", "kind": "iso", "days": 395, "floor": 90, "label": "Anonymous visitor profiles",
     "filter": {"lead_id": None}, "visitors": True},
    {"coll": "tool_audit", "field": "at_dt", "kind": "date", "days": 365, "floor": 90, "label": "AI tool audit log"},
    {"coll": "llm_calls", "field": "at_dt", "kind": "date", "days": 400, "floor": 120, "label": "AI model call log"},
]
STEPS = 4  # how many times a period is shortened on the way to its floor


def _db():
    return database.db


def _cutoff(rule: dict, days: float):
    at = datetime.now(timezone.utc) - timedelta(days=days)
    return at if rule["kind"] == "date" else at.isoformat()


async def settings() -> dict:
    doc = await _db().settings.find_one({"key": "storage"}, {"_id": 0}) or {}
    return {**DEFAULTS, **{k: doc[k] for k in DEFAULTS if doc.get(k)}}


_cache: Dict[str, object] = {"at": 0.0, "value": None}


async def usage(fresh: bool = False) -> dict:
    """Used bytes against the plan. Cached for a minute: the import guard asks often."""
    import time
    if not fresh and _cache["value"] and time.monotonic() - float(_cache["at"]) < 60:  # type: ignore[arg-type]
        return _cache["value"]  # type: ignore[return-value]
    cfg = await settings()
    try:
        st = await _db().command("dbStats")
    except Exception:  # noqa: BLE001  not available (a test database): unknown, so nothing is blocked
        st = {"dataSize": 0, "indexSize": 0, "unknown": True}
    used = int(st.get("dataSize", 0)) + int(st.get("indexSize", 0))
    # Atlas counts every database on the cluster against the plan, not only MarkHub's.
    dbs = await databases()
    others = sum(d["used_bytes"] for d in dbs if not d["current"])
    used += others
    limit = int(cfg["limit_mb"]) * MB
    out = {"used_bytes": used, "used_mb": round(used / MB, 1), "limit_mb": cfg["limit_mb"], "pct": round(used * 100 / limit, 1) if limit else 0,
           "target_pct": cfg["target_pct"], "ceiling_pct": cfg["ceiling_pct"], "data_mb": round(st.get("dataSize", 0) / MB, 1),
           "index_mb": round(st.get("indexSize", 0) / MB, 1), "objects": st.get("objects"),
           "other_databases_mb": round(others / MB, 1), "databases": dbs}
    out["room_mb"] = round(limit * cfg["ceiling_pct"] / 100 / MB - out["used_mb"], 1)
    _cache.update(at=time.monotonic(), value=out)
    return out


SYSTEM_DBS = {"admin", "local", "config"}


async def databases() -> List[dict]:
    """Every database on the cluster with its size (data plus indexes). Empty when the account can't list them."""
    db = _db()
    client = getattr(db, "client", None)
    rows = []
    try:
        names = await asyncio.wait_for(client.list_database_names(), 10) if client is not None else []
    except Exception:  # noqa: BLE001
        return []
    for name in names:
        if name in SYSTEM_DBS:
            continue
        try:
            st = await asyncio.wait_for(client[name].command("dbStats"), 10)
        except Exception:  # noqa: BLE001
            continue
        b = int(st.get("dataSize", 0)) + int(st.get("indexSize", 0))
        rows.append({"name": name, "used_bytes": b, "mb": round(b / MB, 1), "current": name == db.name})
    return sorted(rows, key=lambda r: -r["used_bytes"])


async def writes_blocked() -> bool:
    """True when Atlas refuses writes (plan storage used up). Checked with a tiny write."""
    try:
        await _db().settings.update_one({"key": "storage_probe"}, {"$set": {"key": "storage_probe", "at": datetime.now(timezone.utc).isoformat()}},
                                        upsert=True)
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", None) == 8000 or "space quota" in str(exc)
    return False


async def collections() -> List[dict]:
    """Every collection's size, largest first."""
    db = _db()
    rows = []
    for name in await db.list_collection_names():
        try:
            st = await db.command("collStats", name)
        except Exception:  # noqa: BLE001  a view or a restricted collection
            continue
        size = int(st.get("size", 0)) + int(st.get("totalIndexSize", 0))
        rows.append({"name": name, "mb": round(size / MB, 2), "data_mb": round(st.get("size", 0) / MB, 2),
                     "index_mb": round(st.get("totalIndexSize", 0) / MB, 2), "count": st.get("count", 0)})
    return sorted(rows, key=lambda r: -r["mb"])


async def _apply(rule: dict, days: float) -> int:
    """Delete what is older than `days` under one rule. Returns how many records went."""
    db = _db()
    if rule.get("visitors"):
        import intent
        return await intent.purge_anonymous_visitors(days=int(days))
    q = {rule["field"]: {"$lt": _cutoff(rule, days)}, **(rule.get("filter") or {})}
    res = await db[rule["coll"]].delete_many(q)
    return res.deleted_count


async def housekeep(reason: str = "hourly") -> dict:
    """Normal retention, then shorter periods (least valuable first) until usage is under the target."""
    cfg = await settings()
    before = await usage(fresh=True)
    removed: Dict[str, int] = {}
    shortened: Dict[str, float] = {}
    for rule in RULES:
        try:
            n = await _apply(rule, rule["days"])
        except Exception:  # noqa: BLE001
            logger.exception("retention for %s failed", rule["coll"])
            continue
        if n:
            removed[rule["coll"]] = removed.get(rule["coll"], 0) + n
    now = await usage(fresh=True)
    if now["pct"] > cfg["target_pct"]:
        for step in range(1, STEPS + 1):
            for rule in RULES:
                days = rule["days"] - (rule["days"] - rule["floor"]) * step / STEPS
                try:
                    n = await _apply(rule, days)
                except Exception:  # noqa: BLE001
                    logger.exception("shortened retention for %s failed", rule["coll"])
                    continue
                if n:
                    removed[rule["coll"]] = removed.get(rule["coll"], 0) + n
                    shortened[rule["coll"]] = round(days, 1)
                    now = await usage(fresh=True)
                    if now["pct"] <= cfg["target_pct"]:
                        break
            if now["pct"] <= cfg["target_pct"]:
                break
    state = {"at": datetime.now(timezone.utc).isoformat(), "reason": reason, "before_mb": before["used_mb"], "after_mb": now["used_mb"],
             "pct": now["pct"], "removed": removed, "shortened": shortened, "over_target": now["pct"] > cfg["target_pct"],
             "over_ceiling": now["pct"] > cfg["ceiling_pct"]}
    try:
        await _db().storage_log.insert_one(dict(state))
        await _db().storage_log.delete_many({"at": {"$lt": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()}})
    except Exception:  # noqa: BLE001  a full database refuses this too; the clean-up itself still happened
        logger.warning("could not record the storage clean-up")
    if state["over_ceiling"]:
        try:
            import ops
            await ops.alert("storage_ceiling", f"Database storage is at {now['pct']}% of the {cfg['limit_mb']} MB plan, above the "
                            f"{cfg['ceiling_pct']}% ceiling, after clean-up. Business records were left alone: raise the plan or remove data "
                            "in Settings → Storage.", severity="error")
        except Exception:  # noqa: BLE001
            logger.exception("storage alert failed")
    logger.info("storage: %s MB → %s MB (%s%%), removed %s", before["used_mb"], now["used_mb"], now["pct"], removed)
    return state


# --- Guard for large writes -------------------------------------------------------------------------------------------

# Bytes one imported record takes, index entries included (measured on the Digiprise exports, December 2026).
RECORD_BYTES = {"company": 800, "contact": 1000, "deal": 3500}


class StorageFull(Exception):
    pass


async def room_for(obj: str, rows: int) -> dict:
    """Would importing `rows` records stay under the ceiling? Returns the numbers either way."""
    cfg = await settings()
    u = await usage(fresh=True)
    need_mb = round(rows * RECORD_BYTES.get(obj, 2000) / MB, 1)
    after = round((u["used_bytes"] + rows * RECORD_BYTES.get(obj, 2000)) * 100 / (cfg["limit_mb"] * MB), 1)
    return {"ok": after <= cfg["ceiling_pct"], "need_mb": need_mb, "used_mb": u["used_mb"], "pct_after": after, "ceiling_pct": cfg["ceiling_pct"],
            "limit_mb": cfg["limit_mb"], "room_mb": u["room_mb"]}


async def check_ceiling() -> None:
    """Raise StorageFull once usage passes the ceiling (cached reading, so cheap enough to call every batch)."""
    cfg = await settings()
    u = await usage()
    if u["pct"] > cfg["ceiling_pct"]:
        raise StorageFull(f"Storage is at {u['pct']}% of the {cfg['limit_mb']} MB plan (ceiling {cfg['ceiling_pct']}%).")


# --- Deleting the CRM data ----------------------------------------------------------------------------------------------

CRM_DATA = ["crm_deals", "crm_companies", "crm_contacts", "crm_deal_events", "crm_imports", "crm_uploads", "crm_upload_parts", "crm_snapshots",
            "crm_webhook_events"]


async def _drop_crm() -> float:
    """Drop the imported CRM collections. Allowed, and frees space, even while Atlas blocks writes."""
    db = _db()
    try:
        sizes = {r["name"]: r["mb"] for r in await collections()}
    except Exception:  # noqa: BLE001
        sizes = {}
    for c in CRM_DATA:
        await db.drop_collection(c)
    _cache["value"] = None
    return round(sum(sizes.get(c, 0) for c in CRM_DATA), 1)


async def _finish_crm_purge(by: str, freed: float) -> None:
    """The writes after the drop. Atlas can keep blocking writes for a few minutes after space is freed."""
    db = _db()
    await db.companies.update_many({"crm": {"$exists": True}}, {"$unset": {"crm": ""}})
    await db.leads.update_many({"crm": {"$exists": True}}, {"$unset": {"crm": ""}})
    import cache
    import crm
    await crm.ensure_indexes()
    cache.bump("crm")
    await db.storage_log.insert_one({"at": datetime.now(timezone.utc).isoformat(), "reason": "CRM data deleted", "by": by, "freed_mb": freed})
    logger.warning("CRM data deleted by %s (%s MB)", by, freed)


async def purge_crm(by: str) -> dict:
    """Remove every imported CRM record and its links. Kept: CRM rules and field matching, saved reports, the Digiprise
    connection."""
    freed = await _drop_crm()
    await _finish_crm_purge(by, freed)
    return {"freed_mb": freed}


ONE_TIME = "crm_purge_2026_12_17"  # the owner asked for the partial import of 17 Dec 2026 to be removed


async def one_time_done() -> bool:
    doc = await _db().settings.find_one({"key": "storage_migrations"}, {"_id": 0}) or {}
    return ONE_TIME in (doc.get("done") or [])


async def startup_tasks(retry_seconds: int = 60, attempts: int = 180) -> None:
    """Run after a start, once the previous server has stopped: the one-time CRM clean-up, then clean-up.
    The drop happens once; the writes that follow (and the marker that stops it running again) are retried until
    Atlas accepts writes again. Until the marker is written, CRM imports are refused, so a new import can never be
    dropped by a later start."""
    await asyncio.sleep(90)  # the server this one replaces may still be writing for a moment
    try:
        if not await one_time_done():
            by = "one-time clean-up (owner request, 17 Dec 2026)"
            freed = await _drop_crm()
            logger.warning("one-time CRM clean-up: dropped %s MB; finishing", freed)
            for i in range(attempts):
                try:
                    await _finish_crm_purge(by, freed)
                    await _db().settings.update_one({"key": "storage_migrations"}, {"$addToSet": {"done": ONE_TIME}}, upsert=True)
                    break
                except Exception as exc:  # noqa: BLE001  usually Atlas still blocking writes
                    if i == 0 or i % 10 == 0:
                        logger.warning("one-time CRM clean-up waiting for writes to reopen: %s", str(exc)[:200])
                    await asyncio.sleep(retry_seconds)
    except Exception:  # noqa: BLE001
        logger.exception("one-time CRM clean-up failed; it runs again at the next start")
    try:
        await housekeep("start-up")
    except Exception:  # noqa: BLE001
        logger.exception("storage clean-up at start-up failed")


# --- API (owner only: core control "storage") ---------------------------------------------------------------------------

@router.get("")
async def get_storage():
    u = await usage(fresh=True)
    log = await _db().storage_log.find({}, {"_id": 0}).sort("at", -1).to_list(10)
    import filestore
    return {"writes_blocked": await writes_blocked(), "files_rescue": filestore.rescue_state(), "usage": u, "collections": (await collections())[:15], "rules": [{k: r[k] for k in ("coll", "label", "days", "floor")} for r in RULES],
            "log": log}


class StorageIn(BaseModel):
    limit_mb: Optional[int] = Field(default=None, ge=100, le=1024 * 1024)
    target_pct: Optional[int] = Field(default=None, ge=20, le=80)
    ceiling_pct: Optional[int] = Field(default=None, ge=25, le=90)


@router.put("", dependencies=[admin_only])
async def put_storage(body: StorageIn):
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    cfg = {**await settings(), **changes}
    if cfg["target_pct"] >= cfg["ceiling_pct"]:
        raise HTTPException(status_code=422, detail="The target must be below the ceiling")
    await _db().settings.update_one({"key": "storage"}, {"$set": changes}, upsert=True)
    _cache["value"] = None
    return await settings()


@router.post("/cleanup", dependencies=[admin_only])
async def post_cleanup(user: dict = Depends(get_current_admin)):
    return await housekeep(f"by {user['email']}")


class PurgeIn(BaseModel):
    confirm: str


@router.post("/crm/delete", dependencies=[admin_only])
async def post_purge_crm(body: PurgeIn, user: dict = Depends(get_current_admin)):
    if body.confirm.strip().upper() != "DELETE CRM DATA":
        raise HTTPException(status_code=422, detail='Type "DELETE CRM DATA" to confirm')
    return await purge_crm(user["email"])


# --- File storage (filestore.py): uploaded files kept outside the database ----------------------------------------------

class FileStoreIn(BaseModel):
    endpoint: Optional[str] = Field(default=None, max_length=300)
    bucket: Optional[str] = Field(default=None, max_length=100)
    region: Optional[str] = Field(default=None, max_length=50)
    access_key: Optional[str] = Field(default=None, max_length=200)
    secret: Optional[str] = Field(default=None, max_length=300)
    enabled: Optional[bool] = None


def _public_cfg(cfg: dict) -> dict:
    return {k: cfg[k] for k in ("endpoint", "bucket", "region", "access_key", "enabled", "has_secret", "ready")}


@router.get("/files")
async def get_files():
    import filestore
    return {"config": _public_cfg(await filestore.config()), "status": await filestore.status()}


@router.put("/files", dependencies=[admin_only])
async def put_files(body: FileStoreIn, user: dict = Depends(get_current_admin)):
    import crm_sync
    import filestore
    changes = {k: (v.strip() if isinstance(v, str) else v) for k, v in body.model_dump().items() if v is not None and k != "secret"}
    if changes.get("endpoint"):
        changes["endpoint"] = changes["endpoint"].rstrip("/")
        if "://" not in changes["endpoint"]:  # Backblaze shows the endpoint without https://
            changes["endpoint"] = "https://" + changes["endpoint"]
        if not changes["endpoint"].startswith("https://"):
            raise HTTPException(status_code=422, detail="The endpoint must start with https://")
    if body.secret:
        changes["secret_enc"] = crm_sync._encrypt(body.secret.strip())
    changes["updated_by"] = user["email"]
    await _db().settings.update_one({"key": "filestore"}, {"$set": changes}, upsert=True)
    return {"config": _public_cfg(await filestore.config()), "status": await filestore.status()}


@router.post("/files/test", dependencies=[admin_only])
async def post_files_test():
    import filestore
    cfg = await filestore.config(with_secret=True)
    if not (cfg["endpoint"] and cfg["bucket"] and cfg["access_key"] and cfg["has_secret"]):
        raise HTTPException(status_code=422, detail="Enter the endpoint, bucket, access key and secret first")
    return await filestore.test_connection(cfg)


@router.post("/files/move", dependencies=[admin_only])
async def post_files_move():
    """Move the next batch now (the server also does this every minute)."""
    import filestore
    out = await filestore.offload(limit=25)
    _cache["value"] = None
    return {**out, "status": await filestore.status()}


class DropDbIn(BaseModel):
    name: str
    confirm: str


@router.post("/databases/delete", dependencies=[admin_only])
async def post_drop_database(body: DropDbIn, user: dict = Depends(get_current_admin)):
    """Delete another database on the cluster (an old copy or a test database). Never MarkHub's own database."""
    name = body.name.strip()
    if name in SYSTEM_DBS or name == _db().name:
        raise HTTPException(status_code=422, detail="This database can't be deleted here")
    if body.confirm.strip() != name:
        raise HTTPException(status_code=422, detail="Type the database name to confirm")
    sizes = {d["name"]: d["mb"] for d in await databases()}
    if name not in sizes:
        raise HTTPException(status_code=404, detail="No database with that name")
    await _db().client.drop_database(name)
    _cache["value"] = None
    logger.warning("database %s deleted by %s", name, user["email"])
    try:
        await _db().storage_log.insert_one({"at": datetime.now(timezone.utc).isoformat(), "reason": f"database {name} deleted", "by": user["email"],
                                         "freed_mb": sizes[name]})
    except Exception:  # noqa: BLE001  writes may still be blocked
        pass
    return {"ok": True, "usage": await usage(fresh=True)}
