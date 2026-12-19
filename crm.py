"""MarkHub CRM: Digiprise deals, companies and contacts inside MarkHub, connected to each other and to the rest of it.

Data in
  * `ingest(obj, rows, ...)` is the one way records arrive: CSV import (Settings > CRM > Import, chunked upload for
    files of any size), the Digiprise API pull and its webhook (crm_sync.py) all call it, so they behave the same.
  * Each source row is read through crm_model (field map, clean-up, gaps, warnings) and upserted on a stable key:
    the Digiprise ID when the source has one, else the deal's name + company + created date, a company's domain or
    name, a contact's email.
  * A deal that changes between two syncs gets a timeline event per change (stage, amount, close date, owner...), so
    "what moved" is answered from history, not guessed. The first import derives the events its dates allow
    (created, entered current stage, won / lost / closed).
  * A change made in MarkHub is kept until Digiprise reports a newer edit, and is pushed to Digiprise (ops outbox).

Connections (`relink`)
  deal -> company (Digiprise ID, then name), contact -> company (domain, email domain, name), deal -> contacts (email,
  then name at that company), CRM company -> Radar account (domain, then name), CRM contact -> MarkHub lead (email).
  The Radar account then carries a `crm` summary: open deals exclude it from automated outreach (EchoLocate G1),
  won deals mark a customer, closed outcomes feed the weekly learning, and an active Digiprise owner routes it.

Reading
  Overview, pipeline, movement (waterfall and every change in a period), analytics with comparisons (period over
  period, year over year, any two periods), saved reports, data quality, exports. Every reader sees only the deals in
  their scope (all, their team, or their own), set per role and per person in Settings > Access.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import AsyncIterator, Dict, Iterable, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import perf  # exports are built whole in memory: a few at a time (perf.heavy_slot)
from fastapi.responses import Response
from pydantic import BaseModel, Field
from pymongo import UpdateOne

import cache
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm")
router = APIRouter(prefix="/api/admin/crm", tags=["crm"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))
admin_only = Depends(require_roles("admin"))

COLL = {"deal": "crm_deals", "company": "crm_companies", "contact": "crm_contacts"}
BATCH = 500
csv.field_size_limit(10 * 1024 * 1024)


def _db():
    return database.db


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _id() -> str:
    return str(uuid.uuid4())


async def _relax_unique(coll, name: str) -> None:
    """Several accounts may share a domain fingerprint now (one per country or legal entity): the old unique index on
    match_key goes (an index, not data) and a plain one takes its place."""
    try:
        info = await coll.index_information()
        if (info.get(name) or {}).get("unique"):
            await coll.drop_index(name)
    except Exception:  # noqa: BLE001
        logger.exception("could not relax %s", name)


async def ensure_indexes() -> None:
    db = _db()
    import crm_links
    await asyncio.gather(_relax_unique(db.crm_companies, "match_key_1"), _relax_unique(db.crm_contacts, "match_key_1"))
    await crm_links.ensure_indexes()
    import crm_deals
    await crm_deals.ensure_indexes()
    import crm_insights
    import crm_work
    await crm_work.ensure_indexes()
    await crm_insights.ensure_indexes()
    import crm_copilot
    await crm_copilot.ensure_indexes()
    import crm_sync
    await crm_sync.ensure_indexes()
    await asyncio.gather(
        db.crm_deals.create_index("id", unique=True), db.crm_deals.create_index("match_key"), db.crm_deals.create_index("external_id", sparse=True),
        db.crm_deals.create_index("company_id"), db.crm_deals.create_index([("stage_group", 1), ("close_date", 1)]), db.crm_deals.create_index("owner"),
        db.crm_companies.create_index("id", unique=True), db.crm_companies.create_index("match_key"),
        db.crm_companies.create_index("domain"), db.crm_companies.create_index("key"), db.crm_companies.create_index("radar_company_id", sparse=True),
        db.crm_companies.create_index([("open_amount", -1)]),
        db.crm_contacts.create_index("id", unique=True), db.crm_contacts.create_index("match_key"),
        db.crm_contacts.create_index("email"), db.crm_contacts.create_index("company_id"), db.crm_contacts.create_index("email_domain"),
        db.crm_contacts.create_index([("last_activity", -1), ("created_date", -1)]), db.crm_companies.create_index([("open_amount", -1), ("deal_count", -1)]),
        db.crm_companies.create_index([("won_amount", -1), ("deal_count", -1)]),
        db.crm_deal_events.create_index([("deal_id", 1), ("at", -1)]), db.crm_deal_events.create_index([("at", -1), ("kind", 1)]),
        db.crm_imports.create_index([("created_at", -1)]), db.crm_imports.create_index("status"),
        db.crm_upload_parts.create_index([("upload_id", 1), ("offset", 1)], unique=True), db.crm_snapshots.create_index("date", unique=True),
        db.crm_reports.create_index("id", unique=True),
    )


# --- Settings ------------------------------------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "owner_aliases": {},          # Digiprise owner name -> MarkHub sales person name
    "mapping": {"deal": {}, "company": {}, "contact": {}},  # source column -> MarkHub field ("" = ignore)
    "legacy_before": cm.LEGACY_BEFORE,
    "exclude_open_deals": True,   # EchoLocate G1: accounts with an open Digiprise deal get no automated outreach
    "exclude_customers": True,    # existing customers get no cold outreach
    "cooling_off_days": 90,       # an account closed lost / no-opp this recently is left alone
    "owner_routing": True,        # an active Digiprise owner routes the Radar account
    "stalled_days": 120,
    "scopes": {"admin": "all", "viewer": "all", "sales": "own", "editor": "all", "compliance": "all"},
    "manager_scope": "team",      # a sales user marked Manager sees their team's deals
    "free_mail_extra": [],        # more free-mail domains (beyond crm_model.FREE_MAIL) that never link a person to an account
    "fx_rates": {},               # currency -> USD per unit, over crm_lines.DEFAULT_FX (lines convert at the time they change)
    "approval_discount_pct": 15,  # a line discount above this needs the rep's manager's approval
    "no_touch_days": 14,          # signal: an open deal with nothing logged for this many days
    # Which Digiprise accounts also get a Radar account, so prospecting, signals and the deep dive cover them:
    # "deals" (an account with any deal, or a customer), "all", or "off" (only link accounts Radar already has).
    "radar_accounts": "deals",
    "radar_contacts": True,       # Digiprise contacts of an account in Radar join its contacts (Radar people, Outbound)
}


async def settings() -> dict:
    async def load():
        doc = await _db().settings.find_one({"key": "crm"}, {"_id": 0}) or {}
        out = {**DEFAULT_SETTINGS, **{k: v for k, v in doc.items() if k in DEFAULT_SETTINGS}}
        out["mapping"] = {**DEFAULT_SETTINGS["mapping"], **(doc.get("mapping") or {})}
        out["scopes"] = {**DEFAULT_SETTINGS["scopes"], **(doc.get("scopes") or {})}
        import crm_lines
        out["fx_rates"] = {**crm_lines.DEFAULT_FX, **(doc.get("fx_rates") or {})}
        return out
    return await cache.memo("crm_settings", "s", 30, load)


async def save_settings(values: dict) -> dict:
    sets = {k: v for k, v in values.items() if k in DEFAULT_SETTINGS and v is not None}
    await _db().settings.update_one({"key": "crm"}, {"$set": {**sets, "updated_at": now_iso()}}, upsert=True)
    cache.bump("crm_settings")
    cache.bump("crm")
    return await settings()


# --- Sales people: Digiprise owner names -> MarkHub people ------------------------------------------------------------

async def people_map() -> dict:
    """name key -> {name, email, active, reports_to, role}. The editable territory roster (Settings > Sales people, which
    also holds reporting lines) and the sales team, then the people who left or were handed over: they are never active,
    even when the atlas still lists them, unless they are back on the team."""
    async def load():
        import radar_model as rm
        import radar_service as rs
        out: dict = {}
        terr = await rs.territories()
        for p in terr.get("roster") or rm.ROSTER:
            if not p.get("name"):
                continue
            out[cm.name_key(p["name"])] = {"name": p["name"], "email": rm.rep_email_guess(p["name"]), "active": True, "reports_to": p.get("reports_to"),
                                           "role": p.get("role")}
        team = await _db().settings.find_one({"key": "team"}, {"_id": 0, "members": 1, "former": 1}) or {}
        on_team = set()
        for m in await rs.team_members():
            k = cm.name_key(m.get("name"))
            if k:
                on_team.add(k)
                out[k] = {**out.get(k, {}), "name": m["name"], "email": (m.get("email") or "").lower() or out.get(k, {}).get("email"), "active": True,
                          "reports_to": m.get("reports_to") or out.get(k, {}).get("reports_to"), "role": m.get("role") or out.get(k, {}).get("role")}
        current_emails = {(m.get("email") or "").lower() for m in team.get("members") or []}
        for f in team.get("former") or []:
            k = cm.name_key(f.get("name"))
            if not k or k in on_team or (f.get("email") or "").lower() in current_emails:
                continue
            out[k] = {**out.get(k, {}), "name": f["name"], "email": (f.get("email") or out.get(k, {}).get("email")), "active": False,
                      "successor": (f.get("successor") or {}).get("name")}
        for name in rm.DEPARTED:
            k = cm.name_key(name)
            if k not in on_team:
                out[k] = {**out.get(k, {"name": name, "email": None}), "active": False}
        return out
    return await cache.memo("crm", "people", CORE_TTL, load)


async def person_by_email(email: Optional[str]) -> Optional[dict]:
    if not email:
        return None
    e = email.lower()
    return next((p for p in (await people_map()).values() if (p.get("email") or "").lower() == e), None)


async def manager_of(owner: Optional[str]) -> Optional[dict]:
    """The owner's manager from the roster's reporting lines (Settings > Sales people)."""
    people = await people_map()
    p = person_for(owner, people) or {}
    return person_for(p.get("reports_to"), people) if p.get("reports_to") else None


def person_for(owner: Optional[str], people: dict) -> Optional[dict]:
    return people.get(cm.name_key(owner)) if owner else None


# --- Ingest --------------------------------------------------------------------------------------------------------

ORIGIN = {"csv": "digiprise_csv", "api": "digiprise_api", "webhook": "digiprise_api", "markhub": "markhub"}


_SKIP_EXTRA = {"deal": 80, "company": 10, "contact": 8}
_LOCAL_FIELDS = ("stage", "amount", "close_date", "owner", "next_step", "forecast_category")
# Field ownership: when both sides changed a field and the change times tie (or Digiprise sent none), the
# owner's value stays. Digiprise owns what its users maintain; MarkHub owns what only MarkHub has.
DIGIPRISE_OWNED = {"deal": {"name", "stage", "pipeline", "owner", "close_date", "amount"},
                   "company": {"name", "domain", "owner", "country", "industry"},
                   "contact": {"name", "email", "title", "owner", "country"}}


def _later(a: Optional[str], b: Optional[str]) -> Optional[bool]:
    """Is change time `a` later than `b`, to the second? None when it can't be told (missing, or the same second; a
    date without a time compares by day)."""
    if not a or not b:
        return None
    a, b = a.replace("Z", "")[:19], b.replace("Z", "")[:19]
    if len(a) < 19 or len(b) < 19:
        a, b = a[:10], b[:10]
    if a == b:
        return None
    return a > b


def _restage(new: dict, existing: dict, at: str) -> None:
    """Stage-derived fields for a stage kept from a MarkHub edit (probability and weighted value follow in crm_deals.derive)."""
    st = cm.STAGE_BY_KEY.get(new.get("stage")) or cm.stage_of(new.get("stage"))
    new.update({"stage_label": st["label"], "stage_group": st["group"], "stage_order": st["order"], "phase": st["phase"]})
    if st["group"] in ("won", "lost", "no_opp"):
        new["closed_on"] = existing.get("closed_on") if existing.get("stage") == st["key"] and existing.get("closed_on") else (at or "")[:10] or new.get("closed_on")
    else:
        new["closed_on"] = None
    new["overdue"] = bool(st["group"] == "open" and new.get("close_date") and new["close_date"] < (at or "")[:10])
    new["stalled"] = False if st["group"] != "open" else new.get("stalled")


def resolve_local(obj: str, existing: dict, new: dict, src_at: Optional[str] = None, *, pending_push: bool = False,
                  conflicts: Optional[list] = None, source: str = "csv") -> dict:
    """Per field, which value stays when a MarkHub edit meets an incoming Digiprise row. Returns the edits still kept.

    * Digiprise now has MarkHub's value: in step, the edit is done.
    * Digiprise still has the value from before the edit: it did not change the field, MarkHub's value stays.
    * Both changed it: the later change wins, to the second (Digiprise `modifiedDate` vs the edit time). A tie, or no
      Digiprise time, goes to the field's owner, or to MarkHub while its push of the edit is still waiting. Logged.
    """
    local = dict(existing.get("local_edits") or {})
    if not local:
        return {}
    src_at = src_at or new.get("_ts") or new.get("last_modified")
    kept = {}
    for f, edit in list(local.items()):
        mine, theirs = edit.get("value"), new.get(f)
        if (mine in _BLANK and theirs in _BLANK) or mine == theirs:
            continue
        if "from" in edit and (theirs == edit.get("from") or (theirs in _BLANK and edit.get("from") in _BLANK)):
            keep, why = True, None
        else:
            later = _later(src_at, edit.get("at"))
            if later is True:
                keep, why = False, "digiprise_newer"
            elif later is False:
                keep, why = True, "markhub_newer"
            elif pending_push:
                keep, why = True, "push_pending"
            else:
                keep = f not in DIGIPRISE_OWNED.get(obj, set())
                why = "owner_markhub" if keep else "owner_digiprise"
            if conflicts is not None:
                conflicts.append({"id": _id(), "obj": obj, "record_id": existing.get("id"), "name": cm.text(existing.get("name") or existing.get("email"), 120),
                                  "field": f, "markhub_value": mine, "digiprise_value": theirs, "markhub_at": edit.get("at"), "digiprise_at": src_at,
                                  "winner": "markhub" if keep else "digiprise", "reason": why, "source": source, "at": now_iso()})
        if keep:
            new[f] = mine
            kept[f] = edit
            if obj == "deal" and f == "stage":
                _restage(new, existing, edit.get("at") or "")
    return kept


def _keep_local(existing: dict, new: dict) -> dict:
    """A change made in MarkHub stays until Digiprise reports a later change to that field (resolve_local)."""
    return resolve_local("deal", existing, new)


_BLANK = (None, "", [], {})
_NOT_STORED_WHEN_BLANK_EXEMPT = ("id", "match_key", "in_source")


# Fields of the export MarkHub doesn't use. They stay in Digiprise; storing them would fill the database (storage.py).
# Accounts and contacts don't keep their fingerprints either: they are worked out from the record when needed
# (cm.fingerprints), and on the export of 16 Dec 2026 they were 15 MB of 190,000 records. Deals keep theirs.
NOT_STORED = {
    "company": {"extra", "description", "first_seen_at", "synced_at", "import_id", "source", "record_source", "last_modified", "time_zone",
                "buying_role_contacts", "website", "city", "zip", "phone", "contact_count_source", "open_deals_source", "health_notes", "fingerprints"},
    "contact": {"extra", "first_seen_at", "synced_at", "import_id", "source", "record_source", "first_name", "middle_name", "company_open_opportunities",
                "company_owner", "company_linkedin", "company_revenue", "company_hq", "mobile", "phone", "message", "city", "zip", "bounce_reason",
                "last_modified", "fingerprints"},
    "deal": {"extra"},
}


MAX_ALIASES = 20


def _other_name(acc: dict, name: Optional[str]) -> bool:
    """A second company row merged into this account (same domain) under another name: kept as an alias, so deals
    that name that company still find the account. Real exports list one firm under several names on one domain."""
    k = cm.company_key(name)
    return bool(k) and k != cm.company_key(acc.get("name")) and len(acc.get("aliases") or []) < MAX_ALIASES \
        and k not in {cm.company_key(a) for a in acc.get("aliases") or []}


def _compact(doc: dict, obj: Optional[str] = None) -> dict:
    """Leave blank fields, and fields MarkHub doesn't use, out: the database's storage is limited."""
    drop = NOT_STORED.get(obj or "", set())
    return {k: v for k, v in doc.items() if k not in drop and (k in _NOT_STORED_WHEN_BLANK_EXEMPT or not (v is None or (isinstance(v, (str, list, dict)) and not v)))}


def db_full(exc: BaseException) -> bool:
    """Atlas refuses writes when the plan's storage is used up (code 8000, 'over your space quota')."""
    return getattr(exc, "code", None) == 8000 or "space quota" in str(exc)


DB_FULL_MESSAGE = ("The database is full: its plan's storage is used up, so nothing more can be saved. Free space or raise the "
                   "MongoDB Atlas plan, then press Resume. Rows already imported are kept.")


async def ingest(obj: str, rows: AsyncIterator[dict] | Iterable[dict], *, source: str, import_id: Optional[str] = None,
                 mapping: Optional[Dict[str, str]] = None, full_list: bool = False, by: str = "system", progress=None,
                 relink_after: bool = True, skip_rows: int = 0, start_counts: Optional[dict] = None, touched: Optional[set] = None,
                 unmapped: Optional[dict] = None) -> dict:
    """Upsert source rows (raw column -> value) of one object. Returns counts. Idempotent: the same file twice
    changes nothing the second time. `touched` collects the ids of the records written or seen; Digiprise IDs that no
    map knows are counted into `unmapped` (crm_sync.Maps)."""
    if obj not in cm.OBJECTS:
        raise ValueError(f"unknown object {obj}")
    import ops
    cfg = await settings()
    aliases = cfg.get("owner_aliases") or {}
    coll = _db()[COLL[obj]]
    today = _today()
    counts = Counter(start_counts or {})
    read = 0  # raw rows read from the start of the file, empty and failed ones included: the checkpoint
    seen_ids: set = set()
    batch: List[Tuple[dict, dict]] = []
    sync_at = now_iso()
    import crm_links
    resolver = crm_links.Resolver(obj, source)
    import crm_deals
    ctx = await crm_deals.context() if obj == "deal" else None
    import crm_sync
    maps = await crm_sync.load_maps()
    conflicts: list = []

    async def flush():
        if not batch:
            return
        targets = await resolver.resolve([n for n, _ in batch])
        ops_: list = []
        events: list = []
        pending: Dict[str, dict] = {}  # records new in this batch
        olds = [t["id"] for t in targets if t.get("old") and t["old"].get("local_edits")]
        pushing = set(await _db().ops_outbox.distinct("payload.markhub_id", {"target": "digiprise", "status": {"$in": ["pending", "held"]},
                                                                             "payload.markhub_id": {"$in": olds}})) if olds else set()
        for (n, extra), t in zip(batch, targets):
            seen_ids.add(t["id"])
            src_at = n.pop("_ts", None)
            keep_stage, keep_owner = n.pop("_keep_stage", None), n.pop("_keep_owner", None)
            if t.get("old"):  # a Digiprise ID no map knows yet: the stored value stays (counted in the maps' "unmapped")
                if keep_stage:
                    for k in ("stage_raw", "stage", "stage_label", "stage_group", "stage_order", "phase", "closed_on", "probability", "weighted_amount"):
                        if t["old"].get(k) is not None:
                            n[k] = t["old"][k]
                if keep_owner and t["old"].get("owner"):
                    n["owner"], n["owner_active"] = t["old"]["owner"], t["old"].get("owner_active", True)
            doc = {**n, "extra": extra, "source": source, "in_source": True, "synced_at": sync_at, "import_id": import_id,
                   "fingerprints": cm.fingerprints(obj, n)}
            doc["match_key"] = f"dp:{n['external_id']}" if n.get("external_id") else (doc["fingerprints"] or [f"markhub:{t['id']}"])[0]
            if t["id"] in pending:  # the same record twice in this batch: the later row only fills blanks
                first = pending[t["id"]]
                for k, v in doc.items():
                    if first.get(k) in _BLANK and v not in _BLANK and k != "extra":
                        first[k] = v
                if obj == "company" and _other_name(first, doc.get("name")):
                    first["aliases"] = [*(first.get("aliases") or []), doc["name"]]
                counts["merged_duplicates"] += 1
                continue
            old = t["old"]
            if old and old.get("erased"):  # GDPR erasure: the person never comes back with a later export or pull
                counts["erased_skipped"] += 1
                continue
            if old and t["dup"]:  # the same record earlier in this file: the later row only fills blanks
                sets = {k: v for k, v in _compact(doc, obj).items() if old.get(k) in _BLANK and k not in ("id", "match_key", "extra")}
                more = {"$addToSet": {"aliases": doc["name"]}} if obj == "company" and _other_name(old, doc.get("name")) else {}
                if more:
                    old["aliases"] = [*(old.get("aliases") or []), doc["name"]]
                if sets or more:
                    ops_.append(UpdateOne({"id": old["id"]}, {**({"$set": sets} if sets else {}), **more}))
                counts["merged_duplicates"] += 1
                continue
            if old:
                if old.get("external_id") and not doc.get("external_id"):
                    doc["external_id"] = old["external_id"]  # an export without the ID column never drops it
                    doc["match_key"] = old.get("match_key") or doc["match_key"]
                if old.get("origin"):
                    doc["origin"] = old["origin"]
                else:
                    doc["origin"] = "markhub" if old.get("source") == "markhub" else ORIGIN.get(source, "digiprise_csv")
                if obj == "deal":
                    kept = resolve_local(obj, old, doc, src_at, pending_push=old["id"] in pushing, conflicts=conflicts, source=source)
                    doc["local_edits"] = kept
                    crm_deals.derive(doc, ctx, prev=old)
                    for ev in cm.diff_deal(old, doc):
                        crm_deals.with_amounts(ev, old, doc)
                        at = doc.get("entered_stage_date") if ev["field"] == "stage" and (doc.get("entered_stage_date") or "") >= (old.get("synced_at") or "")[:10] else today
                        if ev["kind"] in ("won", "lost", "no_opp") and doc.get("closed_on"):
                            at = max(doc["closed_on"], (old.get("synced_at") or "")[:10]) if doc["closed_on"] >= (old.get("synced_at") or "")[:10] else today
                        events.append({"id": _id(), "deal_id": old["id"], "at": at, "detected_at": sync_at, "source": source, "import_id": import_id, **ev})
                    if not old.get("in_source", True):
                        events.append({"id": _id(), "deal_id": old["id"], "at": today, "detected_at": sync_at, "source": source, "kind": "restored", "field": None})
                else:
                    for k, v in old.items():  # never lose a value the newer row left blank
                        if doc.get(k) in (None, "", []) and v not in (None, "", []) and k not in ("extra", "local_edits"):
                            doc[k] = v
                    doc["local_edits"] = resolve_local(obj, old, doc, src_at, pending_push=old["id"] in pushing, conflicts=conflicts, source=source)
                    if old.get("placeholder") or old.get("created_from") == "deal":  # the export now has the real account
                        doc["placeholder"] = None
                        doc["created_from"] = None
                        doc["source"] = source
                if t["claimed"]:
                    counts["claimed"] += 1
                doc["id"] = old["id"]
                doc["first_seen_at"] = old.get("first_seen_at") or sync_at
                skip = {"synced_at", "import_id", "extra", "first_seen_at"} | NOT_STORED.get(obj, set())
                changed = any(old.get(k) != doc.get(k) and (old.get(k) or doc.get(k)) for k in doc if k not in skip)
                counts["updated" if changed else "unchanged"] += 1
                if changed or not old.get("in_source", True):
                    sets = _compact(doc, obj)
                    gone = {k: "" for k in doc if k not in sets and k in old}  # only fields this import owns, now blank or not kept
                    ops_.append(UpdateOne({"id": old["id"]}, {"$set": sets, **({"$unset": gone} if gone else {})}))
                elif obj == "deal":  # nothing changed: mark it seen (deal removal and change dates rely on it)
                    ops_.append(UpdateOne({"id": old["id"]}, {"$set": {"synced_at": sync_at, "import_id": import_id, "in_source": True}}))
            else:
                doc["id"] = t["id"]
                doc["origin"] = ORIGIN.get(source, "digiprise_csv")
                doc["first_seen_at"] = sync_at
                if obj == "deal":
                    crm_deals.derive(doc, ctx)
                counts["added"] += 1
                pending[t["id"]] = doc
        for rid, doc in pending.items():
            ops_.append(UpdateOne({"id": rid}, {"$set": {k: v for k, v in _compact(doc, obj).items() if k != "id"}}, upsert=True))
            if obj == "deal":
                events.extend(derived_events(doc, source, import_id, sync_at))
        if ops_:
            await coll.bulk_write(ops_, ordered=False)
        if ctx:
            await ctx.save_new_pipelines()
        await resolver.commit()
        if events:
            await _db().crm_deal_events.insert_many(events)
            counts["events"] += len(events)
        if conflicts:
            await _db().crm_sync_conflicts.insert_many([dict(x) for x in conflicts])
            counts["conflicts"] += len(conflicts)
            conflicts.clear()
        batch.clear()

    fixed_mapping = mapping is not None
    headers: set = set()

    async def consume(row: dict):
        nonlocal mapping, read
        read += 1
        if read <= skip_rows:  # done before a restart
            if read % 2000 == 0:
                await ops.breathe()
            return
        counts["read"] = read
        if not fixed_mapping and not headers.issuperset(k for k in row.keys() if k):
            # API records leave empty fields out, so a later record can bring a field the first one lacked.
            headers.update(k for k in row.keys() if k)  # a row with more cells than headers has a None key
            mapping = cm.build_mapping(obj, sorted(headers), cfg["mapping"].get(obj))
        try:
            base, extra = cm.read_row(obj, row, mapping, keep_extra=_SKIP_EXTRA[obj])
            maps.apply(obj, base)
            ts_header = next((h for h, f in mapping.items() if f == "last_modified"), None)
            n = cm.NORMALISERS[obj](base, today=today, aliases=aliases, legacy_before=cfg.get("legacy_before"), stalled_days=cfg.get("stalled_days"))
            n["_ts"] = cm.parse_datetime(row.get(ts_header)) if ts_header else None
        except Exception as exc:  # one bad row never stops an import
            counts["failed"] += 1
            if counts["failed"] <= 5:
                logger.warning("crm row failed: %s", exc)
            return
        if not (n.get("name") or n.get("email") or n.get("domain")):
            counts["skipped_empty"] += 1
            return
        batch.append((n, extra))
        counts["rows"] += 1
        if len(batch) >= BATCH:
            await flush()
            if progress:
                await progress(dict(counts), read)
        await ops.breathe()

    if hasattr(rows, "__aiter__"):
        async for row in rows:  # type: ignore[union-attr]
            await consume(row)
    else:
        for row in rows:  # type: ignore[union-attr]
            await consume(row)
    await flush()
    if full_list and obj == "deal" and counts["rows"]:
        # Deals in MarkHub that the complete export no longer has were deleted or merged in Digiprise.
        gone = await coll.find({"in_source": {"$ne": False}, "source": {"$in": ["csv", "api", "webhook"]}, "merged_into": {"$exists": False},
                                "id": {"$nin": list(seen_ids)}}, {"_id": 0, "id": 1}).to_list(None)
        if gone:
            ids = [g["id"] for g in gone]
            await coll.update_many({"id": {"$in": ids}}, {"$set": {"in_source": False, "removed_at": sync_at}})
            await _db().crm_deal_events.insert_many([{"id": _id(), "deal_id": i, "at": today, "detected_at": sync_at, "source": source, "kind": "removed",
                                                      "field": None} for i in ids])
            counts["removed"] = len(ids)
    if resolver.ambiguous:
        counts["ambiguous_matches"] += resolver.ambiguous
    if touched is not None:
        touched.update(seen_ids)
    for kind, c in maps.unmapped.items():
        if c:
            counts[f"unmapped_{kind}"] += sum(c.values())
            if unmapped is not None:
                unmapped.setdefault(kind, Counter()).update(c)
    cache.bump("crm")
    if relink_after:
        counts.update({f"linked_{k}": v for k, v in (await relink()).items()})
        if obj == "deal":
            await snapshot()
    return dict(counts)


def derived_events(d: dict, source: str, import_id: Optional[str], sync_at: str) -> List[dict]:
    """What a deal's own dates say happened, for a deal MarkHub sees for the first time."""
    base = {"deal_id": d["id"], "detected_at": sync_at, "source": "derived", "import_id": import_id}
    out = []
    if d.get("created_date"):
        out.append({"id": _id(), **base, "at": d["created_date"], "kind": "created", "field": None, "to": d.get("amount"), "amount_after": d.get("amount")})
    g = d.get("stage_group")
    if g in ("won", "lost", "no_opp") and d.get("closed_on"):
        out.append({"id": _id(), **base, "at": d["closed_on"], "kind": g, "field": "stage", "to": d.get("stage"), "to_label": d.get("stage_label")})
    elif g == "open" and d.get("entered_stage_date") and d.get("entered_stage_date") != d.get("created_date"):
        out.append({"id": _id(), **base, "at": d["entered_stage_date"], "kind": "stage_entered", "field": "stage", "to": d.get("stage"),
                    "to_label": d.get("stage_label")})
    return out


# --- Connections ---------------------------------------------------------------------------------------------------

async def relink() -> dict:
    """Connect deals, accounts, contacts, Radar accounts and leads (crm_links.py holds the rules). Cheap to run again:
    only changes are written, and links people made or rejected are never touched."""
    import crm_links
    counts = Counter(await crm_links.link_all())
    await rollup_companies()
    counts["radar_accounts_created"] = await promote_to_radar()
    counts["radar_accounts_linked"] = await sync_radar(promote=False)
    counts["radar_contacts_synced"] = await sync_radar_contacts()
    counts["leads_linked"] = await sync_leads()
    cache.bump("crm")
    return dict(counts)


async def rollup_companies() -> int:
    """Each company's deal totals: open pipeline, won revenue, last outcome. Written only where they changed."""
    db = _db()
    import ops
    cfg = await settings()
    agg: Dict[str, dict] = {}
    async for d in db.crm_deals.find({"company_id": {"$ne": None}, "in_source": {"$ne": False}},
                                     {"_id": 0, "id": 1, "company_id": 1, "stage_group": 1, "amount": 1, "stage_label": 1, "closed_on": 1, "owner": 1,
                                      "close_date": 1, "name": 1, "loss_reason": 1, "no_opp_reason": 1, "created_date": 1, "stage_order": 1,
                                      "line_products": 1, "products": 1, "lead_source": 1}):
        a = agg.setdefault(d["company_id"], {"lead_sources": {}, "deal_count": 0, "open_deal_count": 0, "open_amount": 0.0, "won_deal_count": 0, "won_amount": 0.0,
                                             "lost_deal_count": 0, "last_won_on": None, "last_closed_on": None, "last_closed_group": None,
                                             "open_deals": [], "last_deal_on": None, "last_loss_reason": None, "won_products": []})
        await ops.breathe()
        a["deal_count"] += 1
        if d.get("lead_source") and d["lead_source"] != "Not recorded":  # where this account's deals came from (Radar, lead flow)
            a["lead_sources"][d["lead_source"]] = a["lead_sources"].get(d["lead_source"], 0) + 1
        amt = d.get("amount") or 0
        a["last_deal_on"] = max(filter(None, [a["last_deal_on"], d.get("created_date")]), default=None)
        g = d.get("stage_group")
        if g == "open":
            a["open_deal_count"] += 1
            a["open_amount"] += amt
            a["open_deals"].append({"id": d["id"], "name": d.get("name"), "stage": d.get("stage_label"), "amount": d.get("amount"), "owner": d.get("owner"),
                                    "close_date": d.get("close_date"), "order": d.get("stage_order") or 0})
        elif g == "won":
            a["won_deal_count"] += 1
            a["won_amount"] += amt
            # What the customer bought (the deal's product lines, else the imported product field): Radar's product fit
            # turns these into up-sell and cross-sell plays instead of re-pitching them.
            for p in d.get("line_products") or d.get("products") or []:
                if p and p not in a["won_products"] and len(a["won_products"]) < 20:
                    a["won_products"].append(p)
            a["last_won_on"] = max(filter(None, [a["last_won_on"], d.get("closed_on")]), default=None)
        elif g == "lost":
            a["lost_deal_count"] += 1
        if g in ("won", "lost", "no_opp") and d.get("closed_on") and (not a["last_closed_on"] or d["closed_on"] > a["last_closed_on"]):
            a["last_closed_on"], a["last_closed_group"] = d["closed_on"], g
            a["last_loss_reason"] = d.get("loss_reason") or d.get("no_opp_reason")
    ops_ = []
    async for c in db.crm_companies.find({"merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "deal_count": 1, "open_amount": 1, "won_amount": 1, "open_deal_count": 1, "won_deal_count": 1,
                                              "last_closed_on": 1, "is_customer_source": 1, "is_customer": 1, "lost_deal_count": 1, "won_products": 1,
                                              "lead_sources": 1}):
        a = agg.get(c["id"]) or {"lead_sources": {}, "deal_count": 0, "open_deal_count": 0, "open_amount": 0.0, "won_deal_count": 0, "won_amount": 0.0, "lost_deal_count": 0,
                                 "last_won_on": None, "last_closed_on": None, "last_closed_group": None, "open_deals": [], "last_deal_on": None,
                                 "last_loss_reason": None, "won_products": []}
        a["open_deals"] = sorted(a["open_deals"], key=lambda x: -(x["order"]))[:5]
        a["open_amount"], a["won_amount"] = round(a["open_amount"], 2), round(a["won_amount"], 2)
        a["is_customer"] = bool(a["won_deal_count"] or c.get("is_customer_source"))
        if any((c.get(k) or None) != (a.get(k) or None) for k in ("deal_count", "open_amount", "won_amount", "open_deal_count", "won_deal_count",
                                                                  "last_closed_on", "is_customer", "lost_deal_count", "won_products", "lead_sources")) or a["open_deal_count"]:
            sets = {k: v for k, v in a.items() if v not in (None, 0, 0.0, [], {}, False)}  # a company without deals stores none of these
            gone = {k: "" for k in a if k not in sets}
            ops_.append(UpdateOne({"id": c["id"]}, {"$set": sets, "$unset": gone} if sets and gone else ({"$set": sets} if sets else {"$unset": gone})))
        if len(ops_) >= 1000:
            await db.crm_companies.bulk_write(ops_, ordered=False)
            ops_ = []
        await ops.breathe()
    if ops_:
        await db.crm_companies.bulk_write(ops_, ordered=False)
    _ = cfg
    return len(agg)


def radar_summary(c: dict) -> dict:
    """What a Radar account needs to know about its Digiprise record."""
    import product_fit
    od = (c.get("open_deals") or [None])[0]
    won = product_fit.crm_product_slugs(c.get("won_products"))
    return {**({"won_products": won} if won else {}), "company_id": c["id"], "name": c.get("name"), "owner": c.get("owner"), "owner_active": c.get("owner_active", True),
            "open_deal_count": c.get("open_deal_count") or 0, "open_amount": c.get("open_amount") or 0,
            "open_stage": (od or {}).get("stage"), "open_deal": (od or {}).get("name"), "open_owner": (od or {}).get("owner"),
            "won_deal_count": c.get("won_deal_count") or 0, "won_amount": c.get("won_amount") or 0, "last_won_on": c.get("last_won_on"),
            "last_closed_on": c.get("last_closed_on"), "last_closed_group": c.get("last_closed_group"), "last_loss_reason": c.get("last_loss_reason"),
            "customer": bool(c.get("is_customer")), "lifecycle_stage": c.get("lifecycle_stage"), "deal_count": c.get("deal_count") or 0,
            "lost_deal_count": c.get("lost_deal_count") or 0, "lead_sources": c.get("lead_sources") or {}, "synced_at": now_iso()}


CRM_ACCOUNT_SOURCE = "digiprise"  # `source` of a Radar account made from a Digiprise account


async def promote_to_radar() -> int:
    """Digiprise accounts that Radar doesn't have yet get a Radar account (Settings > CRM > Radar accounts), so Radar's
    signals, deep dives, people search and product fit cover the accounts sales already knows: customers for cross-sell,
    closed-lost and no-opportunity accounts to win back. Matching is Radar's own (domain, then name or alias), so an
    account Radar found by itself is linked, never doubled. Open deals and customers stay excluded from automated
    outreach by the usual rules (radar_service._compute). Returns how many Radar accounts were made."""
    cfg = await settings()
    mode = cfg.get("radar_accounts") or "deals"
    if mode == "off":
        return 0
    import radar_model as rm
    import radar_service as rs
    db = _db()
    q: dict = {"merged_into": {"$exists": False}, "deleted": {"$ne": True}, "radar_company_id": None, "placeholder": {"$ne": True},
               "created_from": {"$ne": "deal"}}
    if mode == "deals":
        q["$or"] = [{"deal_count": {"$gt": 0}}, {"is_customer": True}, {"is_customer_source": True}]
    cands = await db.crm_companies.find(q, {"_id": 0, "id": 1, "name": 1, "domain": 1, "country": 1, "industry": 1, "employees": 1}).to_list(None)
    cands = [c for c in cands if (c.get("name") or "").strip() and cm.company_key(c["name"])]
    if not cands:
        return 0
    resolver = await rs.Resolver.load()
    made = []
    for c in cands:
        before = len(resolver.created)
        acc = resolver.resolve(c["name"], c.get("domain"), source=CRM_ACCOUNT_SOURCE)
        if len(resolver.created) > before:  # new: what Digiprise knows about it, until Radar's own lookups confirm or correct it
            if c.get("country"):
                acc["hq"] = {"country": c["country"]}
            if c.get("industry"):
                acc["industry"] = c["industry"]
            cand = rm.size_candidate(c.get("employees"), "digiprise", "domain" if c.get("domain") else "name", name=c["name"])
            if cand:
                acc["size_candidates"] = [cand]
            acc["crm_company_id"] = c["id"]
            made.append(acc["id"])
        await ops_breathe()
    await resolver.flush()
    if made:
        await db.companies.bulk_write([rs._history_op(i, "system", "created", "Added from Digiprise") for i in made], ordered=False)
    return len(made)


async def ops_breathe() -> None:
    import ops
    await ops.breathe()


async def sync_radar(promote: bool = True) -> int:
    """Link Radar accounts to Digiprise companies (domain first, then name or alias) and give them the `crm` summary.
    With `promote`, Digiprise accounts Radar doesn't have are added first (promote_to_radar)."""
    import radar_model as rm
    db = _db()
    if promote:
        await promote_to_radar()
    radar = await db.companies.find({}, {"_id": 0, "id": 1, "name": 1, "key": 1, "alias_keys": 1, "domains": 1, "crm": 1, "crm_company_id": 1}).to_list(None)
    if not radar:
        return 0
    doms = {d for r in radar for d in r.get("domains") or []}
    keys = {cm.company_key(r.get("name")) for r in radar} | {k for r in radar for k in r.get("alias_keys") or []}
    made_from = [r["crm_company_id"] for r in radar if r.get("crm_company_id")]
    fields = {"_id": 0, "id": 1, "name": 1, "domain": 1, "key": 1, "owner": 1, "owner_active": 1, "open_deal_count": 1, "open_amount": 1, "open_deals": 1,
              "won_deal_count": 1, "won_amount": 1, "last_won_on": 1, "last_closed_on": 1, "last_closed_group": 1, "last_loss_reason": 1, "is_customer": 1,
              "lifecycle_stage": 1, "radar_company_id": 1, "deal_count": 1, "won_products": 1, "lost_deal_count": 1, "lead_sources": 1}
    by_dom, by_key, by_id = {}, {}, {}
    async for c in db.crm_companies.find({"$or": [{"domain": {"$in": list(doms)}}, {"key": {"$in": list(keys)}}, {"id": {"$in": made_from}}],
                                          "merged_into": {"$exists": False}}, fields):
        by_id[c["id"]] = c
        if c.get("domain"):
            prev = by_dom.get(c["domain"])
            if not prev or (c.get("deal_count") or 0) > (prev.get("deal_count") or 0):
                by_dom[c["domain"]] = c
        prev = by_key.get(c.get("key"))
        if c.get("key") and (not prev or (c.get("deal_count") or 0) > (prev.get("deal_count") or 0)):
            by_key[c["key"]] = c
    people = await people_map()
    linked, changed = 0, []
    radar_ops, crm_ops = [], []
    for r in radar:
        match = (next((by_dom[d] for d in r.get("domains") or [] if d in by_dom), None) or by_key.get(cm.company_key(r.get("name")))
                 or next((by_key[k] for k in r.get("alias_keys") or [] if k in by_key), None) or by_id.get(r.get("crm_company_id") or ""))
        if not match:
            if r.get("crm"):
                radar_ops.append(UpdateOne({"id": r["id"]}, {"$unset": {"crm": ""}}))
                changed.append(r["id"])
            continue
        linked += 1
        s = radar_summary(match)
        p = person_for(match.get("owner"), people)
        s["owner_email"] = (p or {}).get("email") if (p or {}).get("active") and match.get("owner_active", True) else None
        old = {k: v for k, v in (r.get("crm") or {}).items() if k != "synced_at"}
        if old != {k: v for k, v in s.items() if k != "synced_at"}:
            radar_ops.append(UpdateOne({"id": r["id"]}, {"$set": {"crm": s}}))
            changed.append(r["id"])
        if match.get("radar_company_id") != r["id"]:
            crm_ops.append(UpdateOne({"id": match["id"]}, {"$set": {"radar_company_id": r["id"]}}))
    if radar_ops:
        await db.companies.bulk_write(radar_ops, ordered=False)
    if crm_ops:
        await db.crm_companies.bulk_write(crm_ops, ordered=False)
    if changed:
        import radar_service as rs
        rs.companies_changed()
        asyncio.create_task(_recompute(changed))
    _ = rm
    return linked


CONTACT_FIELDS = {"_id": 0, "id": 1, "name": 1, "last_name": 1, "email": 1, "title": 1, "linkedin": 1, "country": 1, "company_id": 1, "owner": 1,
                  "lifecycle_stage": 1, "lead_status": 1, "lead_source": 1, "mql_source": 1, "last_activity": 1, "inactive": 1}


def contact_crm_summary(ct: dict) -> dict:
    """What a Radar / Outbound contact carries about its Digiprise record."""
    return {k: v for k, v in {"contact_id": ct["id"], "owner": ct.get("owner"), "lifecycle_stage": ct.get("lifecycle_stage"),
                              "lead_status": ct.get("lead_status"), "lead_source": ct.get("lead_source") or ct.get("mql_source"),
                              "last_activity": ct.get("last_activity"), "inactive": bool(ct.get("inactive")) or None}.items() if v}


async def sync_radar_contacts() -> int:
    """Digiprise contacts of every account that is in Radar become that Radar account's contacts (Settings > CRM >
    Radar contacts): the people sales already knows show in Radar's people, the buying committee and Outbound, and
    Radar's people search skips them. A person already in Radar (same email) is linked, not doubled, and what someone
    typed on that contact is never overwritten. Sending still passes every gate (compliance.gate): suppression,
    open deals, customers, and Digiprise's own warnings. Returns how many contacts were added or updated."""
    cfg = await settings()
    if not cfg.get("radar_contacts", True):
        return 0
    from outbound import new_contact_doc
    db = _db()
    radar = {r["id"]: r for r in await db.companies.find({}, {"_id": 0, "id": 1, "name": 1, "domains": 1, "hq": 1}).to_list(None)}
    if not radar:
        return 0
    by_dom = {d: rid for rid, r in radar.items() for d in r.get("domains") or []}
    to_radar: Dict[str, str] = {}
    async for c in db.crm_companies.find({"merged_into": {"$exists": False}, "$or": [{"radar_company_id": {"$nin": [None, ""]}}, {"domain": {"$in": list(by_dom)}}]},
                                         {"_id": 0, "id": 1, "radar_company_id": 1, "domain": 1}):
        rid = c.get("radar_company_id") if c.get("radar_company_id") in radar else by_dom.get(c.get("domain") or "")
        if rid:
            to_radar[c["id"]] = rid
    if not to_radar:
        return 0
    crm_contacts = await db.crm_contacts.find({"company_id": {"$in": list(to_radar)}, "deleted": {"$ne": True}, "merged_into": {"$exists": False}},
                                              CONTACT_FIELDS).to_list(None)
    crm_contacts = [ct for ct in crm_contacts if (ct.get("name") or "").strip() and (ct.get("email") or ct.get("linkedin") or ct.get("title"))]
    if not crm_contacts:
        return 0
    emails = [ct["email"] for ct in crm_contacts if ct.get("email")]
    have = await db.contacts.find({"$or": [{"crm.contact_id": {"$in": [ct["id"] for ct in crm_contacts]}}, {"email": {"$in": emails}}]},
                                  {"_id": 0, "id": 1, "email": 1, "crm": 1, "title": 1, "linkedin_url": 1, "company_id": 1}).to_list(None)
    by_crm = {h["crm"]["contact_id"]: h for h in have if (h.get("crm") or {}).get("contact_id")}
    by_email = {h["email"]: h for h in have if h.get("email")}
    new_docs, ops_, touched = [], [], set()
    for ct in crm_contacts:
        rid = to_radar[ct["company_id"]]
        summary = contact_crm_summary(ct)
        h = by_crm.get(ct["id"]) or (by_email.get(ct["email"]) if ct.get("email") else None)
        if h:
            sets = {}
            if (h.get("crm") or {}) != summary:
                sets["crm"] = summary
            if ct.get("title") and not h.get("title"):
                sets["title"] = ct["title"]
            if ct.get("linkedin") and not h.get("linkedin_url"):
                sets["linkedin_url"] = ct["linkedin"]
            if not h.get("company_id"):
                sets.update({"company_id": rid, "company": radar[rid].get("name")})
            if sets:
                ops_.append(UpdateOne({"id": h["id"]}, {"$set": {**sets, "updated_at": now_iso()}}))
                touched.add(h.get("company_id") or rid)
            continue
        doc = new_contact_doc({"company_id": rid, "name": ct["name"], "title": ct.get("title"), "email": ct.get("email"), "linkedin_url": ct.get("linkedin"),
                               "country": ct.get("country") if ct.get("country") not in (None, "Not recorded") else None, "source": "digiprise"}, radar[rid])
        doc["crm"] = summary
        new_docs.append(doc)
        if ct.get("email"):
            by_email[ct["email"]] = doc  # the same person listed under two accounts is one contact
        by_crm[ct["id"]] = doc
        touched.add(rid)
    for i in range(0, len(ops_), 1000):
        await db.contacts.bulk_write(ops_[i:i + 1000], ordered=False)
    for i in range(0, len(new_docs), 1000):
        await db.contacts.insert_many([dict(d) for d in new_docs[i:i + 1000]])
    if touched:
        import radar_service as rs
        rs.companies_changed()
        asyncio.create_task(_recompute(sorted(touched)))
    return len(new_docs) + len(ops_)


async def _recompute(ids: List[str]) -> None:
    try:
        import radar_service as rs
        await rs.recompute_many(ids)
    except Exception:
        logger.exception("radar recompute after CRM sync failed")


async def sync_leads() -> int:
    """MarkHub leads that are Digiprise contacts, or work at a Digiprise company, carry a short `crm` summary."""
    import scoring
    db = _db()
    leads = await db.leads.find({}, {"_id": 0, "id": 1, "email": 1, "crm": 1}).to_list(None)
    if not leads:
        return 0
    emails = [l["email"] for l in leads if l.get("email")]
    contacts = {c["email"]: c async for c in db.crm_contacts.find({"email": {"$in": emails}}, {"_id": 0, "id": 1, "email": 1, "owner": 1, "lifecycle_stage": 1,
                                                                                                  "lead_status": 1, "company_id": 1})}
    doms = {cm.domain_of(e) for e in emails} - set(scoring.FREE_EMAIL_DOMAINS) - cm.FREE_MAIL - {None}
    companies = {}
    async for c in db.crm_companies.find({"domain": {"$in": list(doms)}, "merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "name": 1, "domain": 1, "owner": 1, "is_customer": 1,
                                                                          "open_deal_count": 1, "open_amount": 1, "won_amount": 1, "deal_count": 1}):
        prev = companies.get(c["domain"])
        if not prev or (c.get("deal_count") or 0) > (prev.get("deal_count") or 0):
            companies[c["domain"]] = c
    ops_, n = [], 0
    for l in leads:
        ct = contacts.get(l.get("email"))
        co = companies.get(cm.domain_of(l.get("email")) or "")
        if not (ct or co):
            if l.get("crm"):
                ops_.append(UpdateOne({"id": l["id"]}, {"$unset": {"crm": ""}}))
            continue
        n += 1
        s = {"contact_id": (ct or {}).get("id"), "contact_owner": (ct or {}).get("owner"), "lifecycle_stage": (ct or {}).get("lifecycle_stage"),
             "lead_status": (ct or {}).get("lead_status"), "company_id": (co or {}).get("id") or (ct or {}).get("company_id"),
             "company": (co or {}).get("name"), "company_owner": (co or {}).get("owner"), "customer": bool((co or {}).get("is_customer")),
             "open_deal_count": (co or {}).get("open_deal_count") or 0, "open_amount": (co or {}).get("open_amount") or 0, "won_amount": (co or {}).get("won_amount") or 0}
        if s != l.get("crm"):
            ops_.append(UpdateOne({"id": l["id"]}, {"$set": {"crm": s}}))
    if ops_:
        await db.leads.bulk_write(ops_, ordered=False)
    return n


async def gate_findings(email: Optional[str], radar_company: Optional[dict]) -> Tuple[List[str], List[str]]:
    """EchoLocate's view of Digiprise for one person: (blocking reasons, warnings). Used by compliance.gate."""
    import scoring
    cfg = await settings()
    reasons, warnings = [], []
    db = _db()
    s = (radar_company or {}).get("crm")
    dom = cm.domain_of(email) if email else None
    if not s and dom and dom not in scoring.FREE_EMAIL_DOMAINS and not cm.is_free_mail(dom, cfg.get("free_mail_extra") or ()):
        # Several accounts can share a domain (one per country): the one with an open deal decides.
        c = await db.crm_companies.find_one({"domain": dom, "merged_into": {"$exists": False}}, {"_id": 0},
                                            sort=[("open_deal_count", -1), ("won_deal_count", -1), ("deal_count", -1)])
        s = radar_summary(c) if c else None
    if s:
        if cfg["exclude_open_deals"] and s.get("open_deal_count"):
            reasons.append(f"Open Digiprise deal: {s.get('open_deal') or 'a deal'} ({s.get('open_stage') or 'open'}"
                           f"{', ' + s['open_owner'] if s.get('open_owner') else ''})")
        elif cfg["exclude_customers"] and s.get("customer"):
            reasons.append(f"Existing customer in Digiprise{' (owner ' + s['owner'] + ')' if s.get('owner') else ''}")
        elif s.get("last_closed_on") and s.get("last_closed_group") in ("lost", "no_opp"):
            days = (date.fromisoformat(_today()) - date.fromisoformat(s["last_closed_on"])).days
            if 0 <= days < int(cfg.get("cooling_off_days") or 0):
                reasons.append(f"Closed in Digiprise {days} days ago ({'lost' if s['last_closed_group'] == 'lost' else 'no opportunity'}): cooling off")
    if email:
        ct = await db.crm_contacts.find_one({"email": email.lower()}, {"_id": 0, "owner": 1, "lead_status": 1, "lifecycle_stage": 1, "last_activity": 1})
        if ct:
            if cm.name_key(ct.get("lead_status")) in ("disqualified", "unqualified"):
                warnings.append(f"Marked {ct['lead_status']} in Digiprise")
            if ct.get("owner") and ct.get("last_activity") and ct["last_activity"] >= (date.fromisoformat(_today()) - timedelta(days=60)).isoformat():
                warnings.append(f"{ct['owner']} worked this person in Digiprise on {ct['last_activity']}: check before sequencing")
    return reasons, warnings


# --- Snapshots -----------------------------------------------------------------------------------------------------

async def snapshot() -> dict:
    """Today's pipeline totals, one row per day, so the trend chart shows how the open pipeline moved over time."""
    deals = await _deals_all()
    open_ = [d for d in deals if d.get("stage_group") == "open"]
    year = _today()[:4]
    won_ytd = [d for d in deals if d.get("stage_group") == "won" and (d.get("closed_on") or "")[:4] == year]
    by = lambda key: {k: round(v, 2) for k, v in _sum_by(open_, key).items()}
    doc = {"date": _today(), "at": now_iso(), "open_count": len(open_), "open_amount": round(sum(d.get("amount") or 0 for d in open_), 2),
           "weighted_amount": round(sum(d.get("weighted_amount") or 0 for d in open_), 2), "won_ytd_amount": round(sum(d.get("amount") or 0 for d in won_ytd), 2),
           "won_ytd_count": len(won_ytd), "by_stage": by("stage_label"), "by_owner": by("owner"), "by_region": by("region")}
    await _db().crm_snapshots.update_one({"date": doc["date"]}, {"$set": doc}, upsert=True)
    return doc


def _sum_by(deals: List[dict], key: str) -> Dict[str, float]:
    out: Dict[str, float] = defaultdict(float)
    for d in deals:
        out[d.get(key) or "Not recorded"] += d.get("amount") or 0
    return out


# --- Reading: deals in memory --------------------------------------------------------------------------------------

DEAL_FIELDS = {"_id": 0, "extra": 0, "notes": 0, "notes_digiprise": 0, "meddic_metrics": 0, "meddic_buyer": 0, "meddic_criteria": 0, "meddic_process": 0,
               "meddic_pain": 0, "meddic_champion": 0, "meddic_details": 0, "use_case": 0, "source_systems": 0, "decision_makers": 0}


# The deals, people and placeholder accounts every CRM page reads. Every CRM change bumps the "crm" cache, which
# drops them at once, so a long life never shows stale data; it only stops a full reload of every deal each minute,
# which on a tenth of a CPU held every other request up.
CORE_TTL = float(os.environ.get("CRM_CORE_TTL_SECONDS", "900"))


async def warm() -> None:
    """Load the shared CRM data if it isn't cached (called by the keep-awake loop)."""
    await asyncio.gather(_deals_all(), people_map(), placeholders())


async def _deals_all() -> List[dict]:
    return await cache.memo("crm", "deals", CORE_TTL, lambda: _db().crm_deals.find({"in_source": {"$ne": False}}, DEAL_FIELDS).to_list(None))


async def scope_for(user: dict) -> dict:
    """Which deals this person sees: all, their team's, or their own (Settings > Access)."""
    cfg = await settings()
    scope = user.get("crm_scope") or None
    if not scope:
        scope = cfg["scopes"].get(user.get("role"), "own")
        if user.get("role") == "sales" and user.get("seniority") in ("manager", "executive"):
            scope = "all" if user["seniority"] == "executive" else cfg.get("manager_scope") or "team"
    if user.get("role") == "admin":
        scope = "all"
    people = await people_map()
    me = people.get(cm.name_key(user.get("name"))) or next((p for p in people.values() if (p.get("email") or "") == (user.get("email") or "").lower()), None)
    if not me and user.get("name"):  # not in the sales roster yet: their own name is still theirs
        me = {"name": cm.owner_name(user["name"])[0] or user["name"]}
    names = set()
    if scope in ("own", "team") and me:
        names.add(me["name"])
        if scope == "team":
            frontier = {me["name"]}
            while frontier:
                nxt = {p["name"] for p in people.values() if p.get("reports_to") in frontier and p["name"] not in names}
                names |= nxt
                frontier = nxt
    return {"scope": scope, "me": (me or {}).get("name"), "owners": sorted(names)}


def _in_scope(d: dict, sc: dict) -> bool:
    if sc["scope"] == "all":
        return True
    owners = {cm.name_key(n) for n in sc["owners"]}
    return cm.name_key(d.get("owner")) in owners or cm.name_key(d.get("account_owner")) in owners


class Filters(BaseModel):
    owner: Optional[List[str]] = None
    product: Optional[List[str]] = None
    family: Optional[List[str]] = None
    region: Optional[List[str]] = None
    country: Optional[List[str]] = None
    deal_type: Optional[List[str]] = None
    stage: Optional[List[str]] = None
    stage_group: Optional[List[str]] = None
    pipeline: Optional[List[str]] = None
    source: Optional[List[str]] = None
    team: Optional[List[str]] = None
    quality: Optional[List[str]] = None
    legacy: Optional[bool] = None
    q: Optional[str] = None
    company_id: Optional[str] = None
    min_amount: Optional[float] = None
    owner_active: Optional[bool] = None


def _filter_params(owner: Optional[str] = None, product: Optional[str] = None, family: Optional[str] = None, region: Optional[str] = None,
                   country: Optional[str] = None, deal_type: Optional[str] = None, stage: Optional[str] = None, stage_group: Optional[str] = None,
                   pipeline: Optional[str] = None, source: Optional[str] = None, team: Optional[str] = None, quality: Optional[str] = None,
                   legacy: Optional[bool] = None, q: Optional[str] = None, company_id: Optional[str] = None, min_amount: Optional[float] = None,
                   owner_active: Optional[bool] = None) -> Filters:
    split = lambda v: [x for x in (v or "").split("|") if x] or None
    return Filters(owner=split(owner), product=split(product), family=split(family), region=split(region), country=split(country), deal_type=split(deal_type),
                   stage=split(stage), stage_group=split(stage_group), pipeline=split(pipeline), source=split(source), team=split(team), quality=split(quality),
                   legacy=legacy, q=q, company_id=company_id, min_amount=min_amount, owner_active=owner_active)


def apply_filters(deals: List[dict], f: Filters) -> List[dict]:
    def ok(d: dict) -> bool:
        if f.owner and (d.get("owner") or "Not recorded") not in f.owner:
            return False
        if f.product and not (set((d.get("products") or []) + (d.get("line_products") or [])) or {"Not recorded"}) & set(f.product):
            return False
        if f.family and not (set(d.get("product_families") or ["Not recorded"]) | ({"Unassigned"} if not d.get("lines") else set())) & set(f.family):
            return False
        if f.pipeline and not {d.get("pipeline") or "Not recorded", d.get("pipeline_key") or "commercial"} & set(f.pipeline):
            return False
        for key, vals in (("region", f.region), ("country", f.country), ("deal_type", f.deal_type), ("stage", f.stage), ("stage_group", f.stage_group),
                          ("lead_source", f.source), ("team", f.team), ("quality", f.quality)):
            if vals and (d.get(key) or "Not recorded") not in vals:
                return False
        if f.legacy is not None and bool(d.get("legacy")) != f.legacy:
            return False
        if f.owner_active is not None and bool(d.get("owner_active", True)) != f.owner_active:
            return False
        if f.company_id and d.get("company_id") != f.company_id:
            return False
        if f.min_amount is not None and (d.get("amount") or 0) < f.min_amount:
            return False
        if f.q:
            hay = " ".join(str(d.get(k) or "") for k in ("name", "company_name", "owner", "stage_label", "country")).lower() + " " + " ".join(d.get("products") or []).lower()
            if f.q.lower() not in hay:
                return False
        return True
    return [d for d in deals if ok(d)]


async def deals_for(user: dict, f: Optional[Filters] = None) -> List[dict]:
    sc = await scope_for(user)
    deals = [d for d in await _deals_all() if _in_scope(d, sc)]
    return apply_filters(deals, f) if f else deals


# --- Lead flow: where pipeline comes from ---------------------------------------------------------------------------
# One set of source families for both sides of the funnel: MarkHub's inbound leads (their channel) and Digiprise's
# contacts and deals (their lead source). The first family whose word appears in the source wins, so a specific
# source ("Marketing - website form") lands with the website, and a bare "Marketing" with marketing.
LEAD_FAMILIES = [
    ("Events", ("event", "conference", "webinar", "trade show", "tradeshow", "booth", "scan")),
    ("Partners", ("partner", "reseller", "alliance")),
    ("Social", ("social", "linkedin", "twitter", "facebook")),
    ("Email", ("email", "newsletter", "mailing")),
    ("Paid", ("paid", "ppc", "cpc", "adwords", "ads ", "advert", "sponsored")),
    ("Referral", ("referral", "refer", "analyst", "word of mouth")),
    ("Website & inbound", ("web", "form", "jessica", "chat", "inbound", "organic", "search", "seo", "direct", "site", "content", "download")),
    ("Renewals & existing customers", ("renewal", "existing", "customer", "services", "upsell", "cross sell")),
    ("Sales & outbound", ("sales", "bdr", "sdr", "outbound", "cold", "prospect", "call", "radar")),
    ("Marketing", ("marketing", "campaign")),
]
CHANNEL_FAMILY = {"paid": "Paid", "organic_search": "Website & inbound", "social": "Social", "email": "Email", "referral": "Referral",
                  "chat": "Website & inbound", "outbound": "Sales & outbound", "direct": "Website & inbound"}
NOT_RECORDED = "Not recorded"


def lead_family(raw: Optional[str]) -> str:
    k = f"{cm.name_key(raw)} " if raw else ""
    if not k.strip() or k.strip() in ("not recorded", "none", "unknown", "n a"):
        return NOT_RECORDED
    for fam, words in LEAD_FAMILIES:
        if any(w in k for w in words):
            return fam
    return "Other"


def deal_lead_label(d: dict) -> Optional[str]:
    """The most specific source a deal has: marketing's detail when the primary source is just "Marketing" or missing."""
    primary = d.get("lead_source")
    primary = None if primary in (None, "", NOT_RECORDED, "Other") else primary
    secondary = d.get("secondary_source")
    if secondary and (not primary or primary == "Marketing"):
        return secondary
    return primary or d.get("source_raw") or secondary


async def lead_flow(user: dict, days: int = 365, *, leads: bool = True) -> dict:
    """Where the pipeline comes from, by source family: inbound leads (MarkHub), contacts and deals created (Digiprise)
    in the last `days`, then where those sources stand today: open pipeline, won and lost. Deals are this person's CRM
    scope; leads only when `leads` (their Leads access)."""
    today = date.fromisoformat(_today())
    since = (today - timedelta(days=days)).isoformat()
    rows: Dict[str, dict] = {}

    def row(fam: str) -> dict:
        return rows.setdefault(fam, {"family": fam, "leads": 0, "mqls": 0, "contacts": 0, "deals": 0, "deal_amount": 0.0, "open_count": 0,
                                     "open_amount": 0.0, "weighted_amount": 0.0, "won_count": 0, "won_amount": 0.0, "lost_count": 0, "labels": Counter()})

    deals = await deals_for(user)
    for d in deals:
        label = deal_lead_label(d)
        r = row(lead_family(label))
        if label:
            r["labels"][label] += 1
        amt = float(d.get("amount") or 0)
        g = d.get("stage_group")
        if (d.get("created_date") or "") >= since:
            r["deals"] += 1
            r["deal_amount"] += amt
        if g == "open":
            r["open_count"] += 1
            r["open_amount"] += amt
            r["weighted_amount"] += float(d.get("weighted_amount") or 0)
        elif (d.get("closed_on") or "") >= since:
            if g == "won":
                r["won_count"] += 1
                r["won_amount"] += amt
            elif g == "lost":  # as everywhere in MarkHub, "closed - no opportunity" is not a loss (crm_metrics win rate)
                r["lost_count"] += 1
    db = _db()
    import crm_sync
    names = (await crm_sync.maps_doc()).get("contact_sources") or {}
    async for g in db.crm_contacts.aggregate([
            {"$match": {"created_date": {"$gte": since}, "deleted": {"$ne": True}, "merged_into": {"$exists": False}}},
            {"$group": {"_id": {"s": "$lead_source", "m": "$mql_source"}, "n": {"$sum": 1}}}]):
        src, mql = (g["_id"] or {}).get("s"), (g["_id"] or {}).get("m")
        src = names.get(str(src), src) if src is not None else None
        label = mql or (src if src and not str(src).isdigit() else None)  # an unmapped Digiprise id says nothing yet
        r = row(lead_family(label))
        r["contacts"] += g["n"]
        if label:
            r["labels"][label] += g["n"]
    if leads:
        import internal_traffic
        async for g in db.leads.aggregate([{"$match": {"created_at": {"$gte": since}, **internal_traffic.scope("exclude")}},
                                           {"$group": {"_id": {"c": "$channel", "s": "$stage"}, "n": {"$sum": 1}}}]):
            ch, stage = (g["_id"] or {}).get("c") or "direct", (g["_id"] or {}).get("s") or "lead"
            r = row(CHANNEL_FAMILY.get(ch) or lead_family(ch))
            r["leads"] += g["n"]
            r["mqls"] += g["n"] if stage not in ("lead", "disqualified") else 0
    out = []
    for r in rows.values():
        closed = r["won_count"] + r["lost_count"]
        out.append({**{k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items() if k != "labels"},
                    "win_rate": round(100 * r["won_count"] / closed, 1) if closed else None,
                    "labels": [{"label": k, "n": v} for k, v in r["labels"].most_common(6)]})
    out.sort(key=lambda r: (r["family"] == NOT_RECORDED, -(r["open_amount"] + r["won_amount"]), -(r["leads"] + r["contacts"] + r["deals"])))
    tot = {k: round(sum(r[k] for r in out), 2) for k in ("leads", "mqls", "contacts", "deals", "deal_amount", "open_count", "open_amount", "weighted_amount",
                                                         "won_count", "won_amount", "lost_count")}
    closed = tot["won_count"] + tot["lost_count"]
    tot["win_rate"] = round(100 * tot["won_count"] / closed, 1) if closed else None
    unrec = next((r for r in out if r["family"] == NOT_RECORDED), None)
    return {"days": days, "since": since, "sources": out, "totals": tot, "with_leads": leads,
            "recorded_pct": round(100 * (1 - (unrec["deals"] / tot["deals"])), 1) if unrec and tot["deals"] else 100.0 if tot["deals"] else None,
            "funnel": [{"key": "leads", "label": "Inbound leads", "n": tot["leads"]}, {"key": "mqls", "label": "Marketing qualified", "n": tot["mqls"]},
                       {"key": "contacts", "label": "New CRM contacts", "n": tot["contacts"]}, {"key": "deals", "label": "Deals created", "n": tot["deals"]},
                       {"key": "won", "label": "Deals won", "n": tot["won_count"]}] if leads else
                      [{"key": "contacts", "label": "New CRM contacts", "n": tot["contacts"]}, {"key": "deals", "label": "Deals created", "n": tot["deals"]},
                       {"key": "won", "label": "Deals won", "n": tot["won_count"]}]}


@router.get("/lead-flow")
async def get_lead_flow(days: int = Query(365, ge=7, le=3650), user: dict = Depends(get_current_admin)):
    import permissions
    lvl = (await permissions.effective(user)).get("leads", "none")
    return await cache.memo("crm", f"lead_flow:{user.get('id')}:{days}:{lvl}", 120,
                            lambda: lead_flow(user, days, leads=permissions.RANK[lvl] >= 1))


async def home_summary(user: dict) -> Optional[dict]:
    """The CRM card on Home: this person's (or team's) pipeline in a few numbers, and what needs them."""
    if not await _db().crm_deals.find_one({}, {"_id": 1}):
        return None
    deals = await deals_for(user)
    today = _today()
    qs, qe = preset_period("this_quarter", today)
    open_ = [d for d in deals if d.get("stage_group") == "open"]
    amt = lambda ds: round(sum(d.get("amount") or 0 for d in ds), 2)
    won_q = [d for d in deals if d.get("stage_group") == "won" and in_period(d, "closed_on", qs, qe)]
    closing = sorted((d for d in open_ if in_period(d, "close_date", qs, qe)), key=lambda d: d.get("close_date") or "")
    overdue = sorted((d for d in open_ if d.get("overdue")), key=lambda d: -(d.get("amount") or 0))
    since = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    ids = {d["id"] for d in deals}
    moves = await _db().crm_deal_events.find({"at": {"$gte": since}, "source": {"$ne": "derived"}, "kind": {"$ne": "note"}}, {"_id": 0}) \
        .sort("at", -1).to_list(400)
    names = {d["id"]: d.get("name") for d in deals}
    moves = [{**m, "deal_name": names.get(m["deal_id"]), "label": cm.MOVEMENT_LABELS.get(m["kind"], m["kind"])} for m in moves if m["deal_id"] in ids][:8]
    return {"scope": (await scope_for(user))["scope"], "open_amount": amt(open_), "open_count": len(open_),
            "won_quarter": amt(won_q), "won_quarter_count": len(won_q), "closing_quarter": amt(closing), "closing_quarter_count": len(closing),
            "overdue_count": len(overdue), "overdue": [_deal_row(d) for d in overdue[:5]], "closing": [_deal_row(d) for d in closing[:5]], "moves": moves}


# --- Measures (crm_metrics.py: every KPI is computed there, so a deal is counted the same way everywhere) -----------------

from crm_metrics import DATE_BASES, GROUPS, MEASURES, MONEY_MEASURES, group_rows, in_period, measure, preset_period, shift_period  # noqa: E402
import crm_metrics as mx  # noqa: E402


async def placeholders() -> set:
    """Accounts made from a deal's company name and not yet confirmed: deals on them count as ambiguous links."""
    async def load():
        return {c["id"] async for c in _db().crm_companies.find({"$or": [{"placeholder": True}, {"created_from": "deal"}], "merged_into": {"$exists": False}},
                                                                 {"_id": 0, "id": 1})}
    return await cache.memo("crm", "placeholders", CORE_TTL, load)


async def _events_between(ids: List[str], start: str, end: str) -> List[dict]:
    return await _db().crm_deal_events.find({"deal_id": {"$in": ids}, "at": {"$gte": start, "$lte": end}, "kind": {"$in": ["pushed_out", "pulled_in"]}},
                                            {"_id": 0, "deal_id": 1, "kind": 1, "at": 1}).to_list(20000)


async def metric_inputs(user: dict, quota_by_owner: Optional[dict] = None, quota_total: Optional[float] = None) -> "mx.Inputs":
    return mx.Inputs(placeholders=await placeholders(), events=_events_between, quota_by_owner=quota_by_owner, quota_total=quota_total, today=_today())


async def analytics(user: dict, *, f: Filters, group: str = "owner", split: Optional[str] = None, basis: str = "closed_on",
                    start: Optional[str] = None, end: Optional[str] = None, compare: str = "none",
                    compare_start: Optional[str] = None, compare_end: Optional[str] = None, sort: str = "won_amount", limit: int = 50,
                    include_overdue: bool = False) -> dict:
    """The Analytics tab (a thin wrapper over the shared metrics module): every measure by one grouping, with an
    optional comparison period, and the quality block."""
    if group not in GROUPS or (split and split not in GROUPS) or basis not in DATE_BASES:
        raise HTTPException(status_code=422, detail="Unknown grouping or date basis")
    deals = await deals_for(user, f)
    opts = mx.Options(include_overdue=include_overdue)
    q = mx.QueryIn(measures=["count"], group_by=group, split_by=split, date_basis=basis, options=opts)
    inp = await metric_inputs(user)
    cur = await mx.pane(deals, q, inp, filters={}, basis=basis, start=start, end=end, opts=opts)
    rows = cur["rows"]
    cmp_rows, cmp_period, prev = {}, None, None
    if compare in ("prev", "yoy") and start and end:
        cmp_period = shift_period(start, end, compare)
    elif compare == "custom" and compare_start and compare_end:
        cmp_period = (compare_start, compare_end)
    if cmp_period:
        prev = await mx.pane(deals, q, inp, filters={}, basis=basis, start=cmp_period[0], end=cmp_period[1], opts=opts)
        cmp_rows = prev["rows"]
    keys = set(rows) | set(cmp_rows)
    names = {}
    if group == "pipeline" or split == "pipeline":  # rows are keyed by pipeline_key: show the pipeline's name
        names = {p["key"]: p.get("name") or p["key"] async for p in _db().crm_pipelines.find({}, {"_id": 0, "key": 1, "name": 1})}
    out = []
    for k in keys:
        a, b = rows.get(k) or measure([]), (cmp_rows.get(k) or measure([])) if cmp_period else None
        parts = k if isinstance(k, tuple) else (k,)
        row = {"key": list(k) if isinstance(k, tuple) else k, "label": " · ".join(str(names.get(x, x)) for x in parts), **a}
        if b is not None:
            row["compare"] = b
            row["delta"] = {m: (None if a.get(m) is None or b.get(m) is None else round((a.get(m) or 0) - (b.get(m) or 0), 4)) for m in MEASURES}
            row["delta_pct"] = {m: (round(((a.get(m) or 0) - (b.get(m) or 0)) / abs(b[m]), 4) if b.get(m) else None) for m in MEASURES}
        out.append(row)
    if group in ("month", "quarter", "year"):
        out.sort(key=lambda r: str(r["key"]))
    else:
        out.sort(key=lambda r: -(r.get(sort) or 0) if not isinstance(r.get(sort), str) else 0)
    total = cur["totals"]
    res = {"rows": out[:limit] if group not in ("month", "quarter", "year") else out, "total_rows": len(out), "total": total,
           "period": cur["period"], "group": group, "group_label": GROUPS[group], "split": split, "notes": [], "quality": cur["quality"]}
    if cmp_period:
        res["compare_total"] = prev["totals"]
        res["compare_period"] = {"start": cmp_period[0], "end": cmp_period[1]}
        res["compare_quality"] = prev["quality"]
    if group in ("product", "family") or split in ("product", "family"):
        res["notes"].append("By product line, a deal counts once in each line it has, with that line's value. Deals without product lines "
                            "show as Unassigned.")
    undated = sum(1 for d in deals if not mx.basis_value(d, basis))
    if (start or end) and undated:
        res["notes"].append(f"{undated} deals have no {DATE_BASES[basis].lower().replace(' in', '')} date and are left out of this period.")
    missing = int(total.get("missing_amount") or 0)
    if missing:
        res["notes"].append(f"{missing} deals in this view have no amount recorded; they count as deals but add nothing to revenue.")
    if total.get("overdue_count"):
        res["notes"].append(f"{int(total['overdue_count'])} open deals have a close date in the past: they are left out of open pipeline and shown as overdue.")
    return res


async def movement(user: dict, *, f: Filters, start: str, end: str) -> dict:
    """What moved in a period: the open-pipeline waterfall, and every change grouped by kind, rep and product."""
    deals = await deals_for(user, f)
    by_id = {d["id"]: d for d in deals}

    def open_at(d: dict, t: str) -> bool:
        cr = d.get("created_date")
        if not cr or cr > t:
            return False
        if d.get("stage_group") == "open":
            return True
        return bool(d.get("closed_on") and d["closed_on"] > t)

    day_before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    amt = lambda ds: round(sum(d.get("amount") or 0 for d in ds), 2)
    start_open = [d for d in deals if open_at(d, day_before)]
    end_open = [d for d in deals if open_at(d, end)]
    created = [d for d in deals if start <= (d.get("created_date") or "") <= end]
    closed = {g: [d for d in deals if d.get("stage_group") == g and start <= (d.get("closed_on") or "") <= end and (d.get("created_date") or "") <= end]
              for g in ("won", "lost", "no_opp")}
    waterfall = [
        {"key": "start", "label": f"Open on {day_before}", "amount": amt(start_open), "count": len(start_open)},
        {"key": "created", "label": "New deals", "amount": amt(created), "count": len(created)},
        {"key": "won", "label": "Won", "amount": -amt(closed["won"]), "count": len(closed["won"])},
        {"key": "lost", "label": "Lost", "amount": -amt(closed["lost"]), "count": len(closed["lost"])},
        {"key": "no_opp", "label": "Closed – no opportunity", "amount": -amt(closed["no_opp"]), "count": len(closed["no_opp"])},
    ]
    explained = sum(w["amount"] for w in waterfall)
    waterfall.append({"key": "other", "label": "Amount changes and late updates", "amount": round(amt(end_open) - explained, 2), "count": None})
    waterfall.append({"key": "end", "label": f"Open on {end}", "amount": amt(end_open), "count": len(end_open)})
    events = await _db().crm_deal_events.find({"at": {"$gte": start, "$lte": end}, "deal_id": {"$in": list(by_id)}}, {"_id": 0}).sort("at", -1).to_list(5000)
    kinds = Counter()
    kind_amount = Counter()
    by_rep: Dict[str, Counter] = defaultdict(Counter)
    by_product: Dict[str, Counter] = defaultdict(Counter)
    rows = []
    for ev in events:
        d = by_id.get(ev["deal_id"])
        if not d:
            continue
        k = ev["kind"]
        kinds[k] += 1
        val = ev.get("delta") if k in ("amount_up", "amount_down") else (d.get("amount") or 0)
        kind_amount[k] += val or 0
        rep = d.get("owner") or "Not recorded"
        by_rep[rep][k] += 1
        by_rep[rep][k + "_amount"] += val or 0
        import crm_deals
        for p, share, _line in crm_deals.line_shares(d):
            by_product[p][k] += 1
            by_product[p][k + "_amount"] += (val or 0) * share
        rows.append({**ev, "deal": {k2: d.get(k2) for k2 in ("id", "name", "company_name", "owner", "amount", "stage_label", "stage_group", "close_date",
                                                              "products", "region")}, "label": cm.MOVEMENT_LABELS.get(k, k.replace("_", " ").capitalize())})
    summary = [{"kind": k, "label": cm.MOVEMENT_LABELS.get(k, k), "count": c, "amount": round(kind_amount[k], 2)} for k, c in kinds.most_common()]
    history_from = await _db().crm_deal_events.find_one({"source": {"$ne": "derived"}}, {"_id": 0, "at": 1}, sort=[("at", 1)])
    import crm_deals
    weighted = await crm_deals.weighted_movement(deals, start, end)
    return {"period": {"start": start, "end": end}, "waterfall": waterfall, "weighted_waterfall": weighted, "summary": summary,
            "by_rep": [{"rep": r, **{k: round(v, 2) for k, v in c.items()}} for r, c in sorted(by_rep.items(), key=lambda x: -sum(v for k, v in x[1].items() if not k.endswith("_amount")))],
            "by_product": [{"family": p, **{k: round(v, 2) for k, v in c.items()}} for p, c in sorted(by_product.items())],
            "events": rows[:500], "event_count": len(rows),
            "tracked_since": (history_from or {}).get("at"),
            "note": ("Stage, amount and close-date changes are recorded from the first import on. Before that, only what each deal's own dates show "
                     "(created, entered its stage, closed) is known.")}


async def overview(user: dict, f: Filters) -> dict:
    deals = await deals_for(user, f)
    today = _today()
    qs, qe = preset_period("this_quarter", today)
    lqs, lqe = preset_period("last_quarter", today)
    ys, _ye = preset_period("ytd", today)
    lys, lye = f"{int(today[:4]) - 1}-01-01", f"{int(today[:4]) - 1}{today[4:]}"
    won = lambda s, e: [d for d in deals if d.get("stage_group") == "won" and in_period(d, "closed_on", s, e)]
    open_ = [d for d in deals if d.get("stage_group") == "open"]
    s12 = (date.fromisoformat(today) - timedelta(days=365)).isoformat()
    last12 = [d for d in deals if in_period(d, "closed_on", s12, today)]
    m12 = measure([(d, 1.0) for d in last12])
    amt = lambda ds: round(sum(d.get("amount") or 0 for d in ds), 2)
    closing_q = [d for d in open_ if in_period(d, "close_date", qs, qe)]
    kpis = {
        "open_amount": amt(open_), "open_count": len(open_), "weighted_amount": round(sum(d.get("weighted_amount") or 0 for d in open_), 2),
        "won_quarter": amt(won(qs, qe)), "won_quarter_count": len(won(qs, qe)), "won_last_quarter": amt(won(lqs, lqe)),
        "won_ytd": amt(won(ys, today)), "won_ytd_count": len(won(ys, today)), "won_last_ytd": amt(won(lys, lye)),
        "win_rate_12m": m12["win_rate"], "avg_won_12m": m12["avg_won"], "avg_days_to_close_12m": m12["avg_days_to_close"],
        "closing_this_quarter": amt(closing_q), "closing_this_quarter_count": len(closing_q),
        "overdue_count": sum(1 for d in open_ if d.get("overdue")), "overdue_amount": amt([d for d in open_ if d.get("overdue")]),
        "stalled_count": sum(1 for d in open_ if d.get("stalled")),  # set from Settings > CRM > stalled_days at import and on change
        "no_amount_open": sum(1 for d in open_ if d.get("amount") is None),
        "needs_review_count": sum(1 for d in deals if d.get("stage_group") == "review"),
        "needs_review_amount": amt([d for d in deals if d.get("stage_group") == "review"]),
    }
    funnel_order = sorted({(d.get("stage_order") or 0, d.get("stage_label")) for d in open_})
    funnel = [{"stage": lbl, "count": sum(1 for d in open_ if d.get("stage_label") == lbl), "amount": amt([d for d in open_ if d.get("stage_label") == lbl]),
               "weighted": round(sum(d.get("weighted_amount") or 0 for d in open_ if d.get("stage_label") == lbl), 2)} for _, lbl in funnel_order]
    months = []
    t = date.fromisoformat(today).replace(day=1)
    for i in range(23, -1, -1):
        y, mth = t.year, t.month - i
        while mth <= 0:
            y, mth = y - 1, mth + 12
        key = f"{y}-{mth:02d}"
        won_m = [d for d in deals if d.get("stage_group") == "won" and (d.get("closed_on") or "")[:7] == key]
        created_m = [d for d in deals if (d.get("created_date") or "")[:7] == key and d.get("stage_group") != "review"]
        lost_m = [d for d in deals if d.get("stage_group") == "lost" and (d.get("closed_on") or "")[:7] == key]
        months.append({"month": key, "won": amt(won_m), "won_count": len(won_m), "created": amt(created_m), "created_count": len(created_m),
                       "lost": amt(lost_m)})
    top_open = sorted(open_, key=lambda d: -(d.get("amount") or 0))[:8]
    reps = group_rows([d for d in deals if in_period(d, "closed_on", ys, today) or d.get("stage_group") == "open"], "owner", "closed_on")
    rep_rows = sorted(({"owner": k, **v} for k, v in reps.items()), key=lambda r: -(r["won_amount"] + r["open_amount"]))[:12]
    fam = group_rows(won(ys, today), "family", "closed_on")
    fam_last = group_rows(won(lys, lye), "family", "closed_on")
    families = sorted(({"family": k, "won_ytd": v["won_amount"], "won_last_ytd": (fam_last.get(k) or {}).get("won_amount", 0)} for k, v in
                       {**{k: measure([]) for k in fam_last}, **fam}.items()), key=lambda r: -r["won_ytd"])
    snaps = await _db().crm_snapshots.find({}, {"_id": 0, "date": 1, "open_amount": 1, "weighted_amount": 1, "open_count": 1}).sort("date", -1).to_list(90)
    since = (date.fromisoformat(today) - timedelta(days=30)).isoformat()
    moved = Counter()
    ids = [d["id"] for d in deals]
    async for ev in _db().crm_deal_events.find({"at": {"$gte": since}, "deal_id": {"$in": ids}}, {"_id": 0, "kind": 1}):
        moved[ev["kind"]] += 1
    return {"kpis": kpis, "funnel": funnel, "months": months, "top_open": [_deal_row(d) for d in top_open], "reps": rep_rows, "families": families,
            "snapshots": list(reversed(snaps)), "moved_30d": dict(moved), "scope": await scope_for(user), "as_of": today,
            "periods": {"quarter": [qs, qe], "last_quarter": [lqs, lqe], "ytd": [ys, today], "last_ytd": [lys, lye]}}


def _deal_row(d: dict) -> dict:
    keys = ("id", "name", "company_name", "company_id", "owner", "owner_active", "amount", "weighted_amount", "probability", "stage", "stage_label",
            "stage_group", "phase", "close_date", "created_date", "closed_on", "products", "product_families", "region", "country", "deal_type", "pipeline",
            "source", "lead_source", "quality", "gaps", "warnings", "legacy", "overdue", "stalled", "days_in_stage", "forecast_category", "next_step", "currency",
            "currency_assumed", "local_edits", "health", "team", "license_type", "arr", "pipeline_key", "amount_source", "product_review",
            "needs_lines", "line_products", "version", "primary_contact_id")
    row = {k: d.get(k) for k in keys}
    row["line_count"] = len(d.get("lines") or [])
    row["unconfirmed_lines"] = sum(1 for x in d.get("lines") or [] if not x.get("confirmed"))
    row["approval"] = (d.get("approval") or {}).get("status")
    return row


# --- Data quality --------------------------------------------------------------------------------------------------

async def quality_report(user: dict) -> dict:
    deals = await deals_for(user)
    gaps = Counter(g for d in deals for g in d.get("gaps") or [])
    warn = Counter(re.sub(r"\d+", "N", w.split(":")[0]) for d in deals for w in d.get("warnings") or [])
    db = _db()
    comp_q = Counter()
    async for r in db.crm_companies.aggregate([{"$group": {"_id": "$quality", "n": {"$sum": 1}}}]):
        comp_q[r["_id"] or "unknown"] = r["n"]
    cont_q = Counter()
    async for r in db.crm_contacts.aggregate([{"$group": {"_id": "$quality", "n": {"$sum": 1}}}]):
        cont_q[r["_id"] or "unknown"] = r["n"]
    by_year: Dict[str, Counter] = defaultdict(Counter)
    for d in deals:
        by_year[(d.get("created_date") or "No date")[:4]][d.get("quality") or "unknown"] += 1
    return {"deals": len(deals), "deal_quality": dict(Counter(d.get("quality") for d in deals)), "legacy": sum(1 for d in deals if d.get("legacy")),
            "gaps": [{"field": k, "count": v} for k, v in gaps.most_common()], "warnings": [{"warning": k, "count": v} for k, v in warn.most_common(20)],
            "company_quality": dict(comp_q), "contact_quality": dict(cont_q),
            "by_year": [{"year": y, **c} for y, c in sorted(by_year.items())],
            "currency_assumed": sum(1 for d in deals if d.get("currency_assumed")), "owners_inactive": sum(1 for d in deals if not d.get("owner_active", True)),
            "legacy_before": (await settings())["legacy_before"]}


# --- Imports -------------------------------------------------------------------------------------------------------

UPLOAD_DIR = os.environ.get("CRM_UPLOAD_DIR") or os.path.join(tempfile.gettempdir(), "markhub-crm")
MAX_UPLOAD = int(os.environ.get("CRM_MAX_UPLOAD_MB", "300")) * 1024 * 1024


def _upload_path(upload_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9-]{36}", upload_id):
        raise HTTPException(status_code=404, detail="Upload not found")
    return os.path.join(UPLOAD_DIR, upload_id + ".csv")


def _open_csv(path: str):
    fh = open(path, "r", encoding="utf-8-sig", errors="replace", newline="")
    sample = fh.read(65536)
    fh.seek(0)
    # Only the delimiter is guessed, from the header line. The rest stays the standard CSV dialect: on a header line the
    # sniffer guesses doublequote=False, and then every value holding "" (an escaped quote) ends the field early and
    # splits the row (the company export of 16 Dec 2026 read 1,173 rows too many, the contact export 4,497).
    try:
        delimiter = csv.Sniffer().sniff(sample.split("\n", 1)[0], delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = ","
    return fh, csv.DictReader(fh, dialect=csv.excel, delimiter=delimiter)


def preview_file(path: str, obj: Optional[str] = None, overrides: Optional[dict] = None) -> dict:
    fh, reader = _open_csv(path)
    try:
        headers = [h for h in (reader.fieldnames or []) if h is not None]
        detected, scores = cm.detect_object(headers)
        obj = obj or detected
        if not obj:
            return {"object": None, "detected": None, "scores": scores, "headers": headers, "rows": 0,
                    "message": "This doesn't look like a Digiprise deals, companies or contacts export. Pick the type by hand."}
        mapping = cm.build_mapping(obj, headers, overrides)
        sample, n = [], 0
        for row in reader:
            n += 1
            if len(sample) < 5:
                base, _ = cm.read_row(obj, row, mapping)
                rec = cm.NORMALISERS[obj](base, today=_today())
                sample.append({k: rec.get(k) for k in ("name", "company_name", "email", "domain", "stage_label", "amount", "owner", "close_date", "quality", "gaps")
                               if k in rec})
        mapped = [{"column": h, "field": mapping.get(h), "label": cm.FIELD_INDEX[obj][mapping[h]]["label"] if mapping.get(h) else None} for h in headers]
        missing = [f["label"] for f in cm.FIELDS[obj] if f["critical"] and f["key"] not in set(mapping.values())]
        return {"object": obj, "detected": detected, "scores": scores, "headers": headers, "rows": n, "mapping": mapped, "sample": sample,
                "mapped_count": sum(1 for v in mapping.values() if v), "unmapped_count": sum(1 for h in headers if not mapping.get(h)),
                "missing_critical": missing, "fields": [{"key": f["key"], "label": f["label"]} for f in cm.FIELDS[obj]]}
    finally:
        fh.close()


# Imports run one at a time, companies first, then contacts, then deals, so every link resolves. A job writes a
# heartbeat while it runs and a checkpoint (rows done) after every batch. The uploaded file is also kept in the
# database (compressed), because the server's disk is wiped on a restart or deploy. A job whose heartbeat stops is
# picked up again by the ops loop and continues from its checkpoint; linking runs once, after the last file.

EXPORT_LIMITS = (100_000,)  # the contact export of 16 Dec 2026 stopped at exactly this many rows
RUNNER = uuid.uuid4().hex  # this process
STALE_SECONDS = 180  # no heartbeat for this long: the process that ran the job is gone
OBJECT_ORDER = {"company": 0, "contact": 1, "deal": 2}
ACTIVE = ("queued", "running", "linking")
_worker: Optional[asyncio.Task] = None


class _Cancelled(Exception):
    pass


def _stale_iso() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS)).isoformat()


async def _save_part(upload_id: str, offset: int, body: bytes) -> None:
    import zlib
    from bson.binary import Binary
    packed = await asyncio.to_thread(zlib.compress, body, 6)
    await _db().crm_upload_parts.update_one({"upload_id": upload_id, "offset": offset},
                                            {"$set": {"data": Binary(packed), "length": len(body), "created_at": now_iso()}}, upsert=True)


async def _ensure_file(upload_id: str) -> Optional[str]:
    """The upload on disk, rebuilt from the database copy when a restart wiped the disk. None when neither exists."""
    import zlib
    path = _upload_path(upload_id)
    up = await _db().crm_uploads.find_one({"id": upload_id}, {"_id": 0}) or {}
    want = up.get("received") or 0
    if os.path.exists(path) and (not want or os.path.getsize(path) >= want):
        return path
    parts = await _db().crm_upload_parts.find({"upload_id": upload_id}, {"_id": 0, "offset": 1, "length": 1}).sort("offset", 1).to_list(None)
    at = 0
    for p in parts:
        if p["offset"] != at:
            return None
        at += p["length"]
    if not parts or (want and at < want):
        return None
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        for p in parts:
            doc = await _db().crm_upload_parts.find_one({"upload_id": upload_id, "offset": p["offset"]}, {"_id": 0, "data": 1})
            fh.write(await asyncio.to_thread(zlib.decompress, bytes(doc["data"])))
    os.replace(tmp, path)
    return path


async def _drop_upload(upload_id: str) -> None:
    if not upload_id:
        return
    await _db().crm_upload_parts.delete_many({"upload_id": upload_id})
    try:
        os.remove(_upload_path(upload_id))
    except OSError:
        pass


async def _claim(job: dict) -> Optional[dict]:
    """Take a job for this process. Atomic (a conditional update): two processes never run the same job."""
    q = {"id": job["id"], "status": job["status"]}
    if job["status"] != "queued":
        q["$or"] = [{"runner": RUNNER}, {"heartbeat_at": {"$lt": _stale_iso()}}, {"heartbeat_at": None}]
    status = "linking" if job["status"] == "linking" else "running"
    res = await _db().crm_imports.update_one(q, {"$set": {"status": status, "runner": RUNNER, "heartbeat_at": now_iso(), "error": None}})
    if not res.modified_count:
        return None
    return await _db().crm_imports.find_one({"id": job["id"]}, {"_id": 0})


async def _waiting() -> List[dict]:
    """Jobs nobody is running: queued, or cut short (no heartbeat for STALE_SECONDS)."""
    q = {"$or": [{"status": "queued"},
                 {"status": {"$in": ["running", "linking"]}, "$or": [{"heartbeat_at": {"$lt": _stale_iso()}}, {"heartbeat_at": None}]}]}
    jobs = await _db().crm_imports.find(q, {"_id": 0, "mapping": 0}).to_list(200)
    return sorted(jobs, key=lambda j: (OBJECT_ORDER.get(j.get("object"), 9), j.get("created_at") or ""))


async def _beat() -> None:
    while True:
        await asyncio.sleep(20)
        try:
            await _db().crm_imports.update_many({"runner": RUNNER, "status": {"$in": ["running", "linking"]}}, {"$set": {"heartbeat_at": now_iso()}})
        except Exception:  # noqa: BLE001
            logger.exception("CRM import heartbeat failed")


async def _run_rows(job: dict) -> None:
    db = _db()
    import_id = job["id"]
    path = await _ensure_file(job["upload_id"])
    if not path:
        await db.crm_imports.update_one({"id": import_id}, {"$set": {
            "status": "failed", "finished_at": now_iso(),
            "error": "The file is no longer on the server. Upload it again: rows already imported are kept and only changes are written."}})
        return
    # Deals start over (a few thousand rows, and removal needs the whole list); companies and contacts continue.
    skip = 0 if job["object"] == "deal" else int(job.get("rows_done") or 0)
    start = {k: v for k, v in (job.get("counts") or {}).items() if isinstance(v, int)} if skip else {}

    async def progress(counts: dict, read: int):
        import storage
        await storage.check_ceiling()  # pause before the database gets near full
        cur = await db.crm_imports.find_one_and_update(
            {"id": import_id}, {"$set": {"counts": counts, "rows_done": read, "heartbeat_at": now_iso()}}, projection={"_id": 0, "status": 1})
        if (cur or {}).get("status") == "cancelled":
            raise _Cancelled()

    cfg = await settings()
    fh, reader = _open_csv(path)
    try:
        mapping = cm.build_mapping(job["object"], [h for h in reader.fieldnames or [] if h],
                                   {**(cfg["mapping"].get(job["object"]) or {}), **(job.get("mapping") or {})})
        await db.crm_imports.update_one({"id": import_id}, {"$set": {"started_at": job.get("started_at") or now_iso(), "phase": "rows"},
                                                           "$inc": {"attempts": 1}})
        if skip:
            await db.crm_imports.update_one({"id": import_id}, {"$set": {"resumed_at": now_iso(), "resumed_from": skip}})
        counts = await ingest(job["object"], reader, source="csv", import_id=import_id, mapping=mapping, full_list=bool(job.get("full_list")),
                              by=job.get("by") or "system", progress=progress, relink_after=False, skip_rows=skip, start_counts=start)
    finally:
        fh.close()
    sets = {"status": "linking", "phase": "linking", "counts": counts, "rows_done": counts.get("read", 0), "rows_finished_at": now_iso(),
            "heartbeat_at": now_iso()}
    if counts.get("read") in EXPORT_LIMITS:  # Digiprise cuts exports at a round limit: the file is probably not complete
        sets["warning"] = (f"This file has exactly {counts['read']:,} rows, which looks like an export limit. Some records may be missing: "
                           "export in parts (for example by created date) and import each part.")
    await db.crm_imports.update_one({"id": import_id, "status": "running"}, {"$set": sets})


async def _run_linking(jobs: List[dict]) -> None:
    db = _db()
    ids = [j["id"] for j in jobs]
    linked = await relink()
    if any(j.get("object") in ("deal", "links") for j in jobs):
        await snapshot()
    for j in jobs:
        counts = {**(j.get("counts") or {}), **{f"linked_{k}": v for k, v in linked.items()}}
        await db.crm_imports.update_one({"id": j["id"], "status": "linking"},
                                        {"$set": {"status": "done", "phase": None, "finished_at": now_iso(), "counts": counts}})
        await _drop_upload(j["upload_id"])
    logger.info("CRM imports %s linked", ids)


async def work() -> None:
    """Run every waiting import, then link once."""
    import ops
    beat = asyncio.create_task(_beat())
    try:
        while True:
            waiting = await _waiting()
            rows = [j for j in waiting if j["status"] != "linking"]
            for j in [j for j in waiting if j["status"] == "linking"]:
                await _claim(j)
            if rows:
                job = await _claim(rows[0])
                if not job:
                    continue
                try:
                    async with ops.run("crm_import", by=job.get("by") or "system") as r:
                        await _run_rows(job)
                        r["object"] = job.get("object")
                except _Cancelled:
                    await _drop_upload(job["upload_id"])
                except Exception as exc:  # noqa: BLE001
                    import storage
                    if isinstance(exc, storage.StorageFull):
                        logger.warning("CRM import %s paused: %s", job["id"], exc)
                        await _db().crm_imports.update_one({"id": job["id"]}, {"$set": {"status": "failed", "finished_at": now_iso(), "db_full": True,
                            "error": f"Paused to keep the database safe. {exc} Free space in Settings → Storage, or raise the plan, then press Resume."}})
                        return
                    full = db_full(exc)
                    logger.error("CRM import %s stopped: the database is full", job["id"]) if full else logger.exception("CRM import %s failed", job["id"])
                    try:
                        await _db().crm_imports.update_one({"id": job["id"]}, {"$set": {"status": "failed", "finished_at": now_iso(), "db_full": full,
                                                                                         "error": DB_FULL_MESSAGE if full else str(exc)[:500]}})
                    except Exception:  # noqa: BLE001  a full database can refuse even this; the job shows as stopped instead
                        logger.exception("could not record the import failure")
                    if full:
                        return  # nothing else can be written either
                continue
            mine = await _db().crm_imports.find({"runner": RUNNER, "status": "linking"}, {"_id": 0, "mapping": 0}).to_list(None)
            if not mine:
                return
            try:
                await _run_linking(mine)
            except Exception as exc:  # noqa: BLE001  the rows are in; Rebuild links runs linking again
                logger.exception("CRM linking failed")
                for j in mine:
                    await _db().crm_imports.update_one({"id": j["id"]}, {"$set": {
                        "status": "done", "phase": None, "finished_at": now_iso(),
                        "warning": "Rows are in, but linking stopped with an error. Use Rebuild links. (" + str(exc)[:200] + ")"}})
                return
    finally:
        beat.cancel()


def kick() -> None:
    """Start the import worker in this process if it isn't running."""
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(work())


async def run_import(import_id: Optional[str] = None) -> None:
    """Run waiting imports now (the job given included) and wait for them."""
    await work()


RADAR_SYNC_VERSION = "radar_sync_v1"  # bump to run the CRM -> Radar sync again once after a deploy


async def queue_radar_sync_once() -> Optional[str]:
    """The CRM -> Radar sync runs after imports, syncs, link repairs and the daily Radar run. A database that already
    holds CRM data gets it once on the first start-up of a version that changes it, as a "links" job in the import list
    (shown in Data & sync, resumed after a restart). Returns the job id when one was queued."""
    db = _db()
    flags = await db.settings.find_one({"key": "crm_migrations"}, {"_id": 0}) or {}
    if RADAR_SYNC_VERSION in (flags.get("done") or []) or not await db.crm_deals.find_one({}, {"_id": 1}):
        return None
    await db.settings.update_one({"key": "crm_migrations"}, {"$addToSet": {"done": RADAR_SYNC_VERSION}, "$set": {"updated_at": now_iso()}}, upsert=True)
    if await db.crm_imports.find_one({"object": "links", "status": "linking"}):
        return None  # a rebuild already waiting does the same work
    job = {"id": _id(), "upload_id": None, "object": "links", "filename": "Sync CRM into Radar", "status": "linking", "by": "system",
           "created_at": now_iso(), "rows_finished_at": now_iso(), "counts": {}, "heartbeat_at": None}
    await db.crm_imports.insert_one(dict(job))
    return job["id"]


async def resume_imports() -> None:
    """Called at start-up and by the ops loop: continue imports nobody is running; clear old leftover uploads."""
    if await _waiting():
        kick()
    import crm_links
    await crm_links.resume_repairs()
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    active = {j["upload_id"] async for j in _db().crm_imports.find({"status": {"$in": list(ACTIVE)}}, {"_id": 0, "upload_id": 1})}
    for uid in await _db().crm_upload_parts.distinct("upload_id", {"created_at": {"$lt": old}}):
        if uid not in active:
            await _drop_upload(uid)


# --- API -----------------------------------------------------------------------------------------------------------

def _period(preset: Optional[str], start: Optional[str], end: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if preset and preset != "custom" and preset != "all":
        return preset_period(preset)
    for v in (start, end):
        if v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise HTTPException(status_code=422, detail="Dates must be YYYY-MM-DD")
    return start, end


@router.get("/meta")
async def get_meta(user: dict = Depends(get_current_admin)):
    deals = await deals_for(user)
    vals = lambda key: sorted({str(d.get(key)) for d in deals if d.get(key)})
    db = _db()
    last = await db.crm_imports.find({}, {"_id": 0}).sort("created_at", -1).to_list(10)
    counts = {o: await db[COLL[o]].estimated_document_count() for o in cm.OBJECTS}
    import permissions
    lvl = (await permissions.effective(user)).get("crm", "none")
    import crm_deals
    ctx = await crm_deals.context()
    return {"owners": vals("owner"), "products": sorted({p for d in deals for p in d.get("products") or []}),
            "families": sorted({p for d in deals for p in d.get("product_families") or []}), "regions": vals("region"), "countries": vals("country"),
            "deal_types": vals("deal_type"), "stages": [s for _, s in sorted({(d.get("stage_order") or 0, d.get("stage_label")) for d in deals})],
            "stage_groups": cm.STAGE_GROUP_LABELS, "pipelines": vals("pipeline"), "sources": vals("lead_source"), "teams": vals("team"),
            "measures": MEASURES, "money_measures": sorted(MONEY_MEASURES), "groups": GROUPS, "date_bases": DATE_BASES, "counts": counts,
            "imports": last, "scope": await scope_for(user), "level": lvl, "today": _today(),
            "years": sorted({(d.get("created_date") or "")[:4] for d in deals if d.get("created_date")}),
            "movement_labels": cm.MOVEMENT_LABELS, "product_lines": [f["name"] for f in ctx.families if f["active"]] + ["Unassigned"],
            "pipeline_list": [{"key": p["key"], "name": p["name"], "active": p.get("active", True)} for p in ctx.pipelines.values()],
            "forecast_categories": cm.FORECAST_CATEGORIES}


@router.get("/overview")
async def get_overview(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params)):
    import crm_view
    return await crm_view.cached(user, 'overview', {'f': f}, lambda: overview(user, f))


@router.get("/deals")
async def list_deals(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), sort: str = "-amount",
                     basis: str = "closed_on", preset: Optional[str] = None, start: Optional[str] = None, end: Optional[str] = None,
                     page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=500)):
    deals = await deals_for(user, f)
    s, e = _period(preset, start, end)
    if (s or e) and basis in DATE_BASES:
        deals = [d for d in deals if in_period(d, basis, s, e)]
    desc = sort.startswith("-")
    key = sort.lstrip("-")
    val = lambda d: len(d[key]) if isinstance(d.get(key), list) else d.get(key)
    present = sorted((d for d in deals if d.get(key) is not None), key=lambda d: (isinstance(val(d), str), val(d) if not isinstance(val(d), str) else val(d).lower()),
                     reverse=desc)
    deals = present + [d for d in deals if d.get(key) is None]
    total = measure([(d, 1.0) for d in deals])
    return {"total": len(deals), "page": page, "per_page": per_page, "summary": total,
            "deals": [_deal_row(d) for d in deals[(page - 1) * per_page: page * per_page]]}


@router.get("/deals/{deal_id}")
async def get_deal(deal_id: str, user: dict = Depends(get_current_admin)):
    db = _db()
    d = await db.crm_deals.find_one({"id": deal_id}, {"_id": 0})
    if not d or not _in_scope(d, await scope_for(user)):
        raise HTTPException(status_code=404, detail="Deal not found")
    events = await db.crm_deal_events.find({"deal_id": deal_id}, {"_id": 0}).sort([("at", -1), ("detected_at", -1)]).to_list(200)
    for ev in events:
        ev["label"] = cm.MOVEMENT_LABELS.get(ev["kind"], ev["kind"].replace("_", " ").capitalize()) if ev["kind"] != "stage_entered" else f"Entered {ev.get('to_label')}"
    company = await db.crm_companies.find_one({"id": d.get("company_id")}, {"_id": 0, "extra": 0}) if d.get("company_id") else None
    contacts = await db.crm_contacts.find({"id": {"$in": d.get("contact_ids") or []}, "deleted": {"$ne": True}}, {"_id": 0, "extra": 0, "message": 0}).to_list(50)
    import crm_links
    links = await crm_links.links_for("deal", deal_id)
    roles = {r["to"]["id"]: r for r in links if r["kind"] == "deal_contact" and r.get("status") == "active"}
    for x in contacts:
        r = roles.get(x["id"]) or {}
        x.update({"role": r.get("role"), "primary": x["id"] == d.get("primary_contact_id"), "link_id": r.get("id"), "linked_by": r.get("linked_by")})
    contacts.sort(key=lambda x: (not x["primary"], (d.get("contact_ids") or []).index(x["id"]) if x["id"] in (d.get("contact_ids") or []) else 99))
    organization = await db.crm_organizations.find_one({"id": company["organization_id"]}, {"_id": 0}) if (company or {}).get("organization_id") else None
    import crm_deals
    ctx = await crm_deals.context()
    pl = ctx.pipelines.get(d.get("pipeline_key") or "commercial") or {}
    pipeline = {k: pl.get(k) for k in ("key", "name", "require_lines_from", "open_cap", "rep_factor_mode")}
    stages = [{**s, "probability": s.get("pct")} for s in pl.get("stages") or []] or [s for s in cm.STAGES if s["key"] != "unknown"]
    labels = {f["key"]: f["label"] for f in cm.FIELDS["deal"]}
    details = [{"key": k, "label": labels[k], "value": d.get(k)} for k in labels
               if d.get(k) not in (None, "", []) and k not in ("name", "external_id") and not k.endswith("_raw")]
    return {"deal": d, "events": events, "company": company, "contacts": contacts, "details": details, "links": links, "organization": organization,
            "radar_company_id": (company or {}).get("radar_company_id"), "stages": stages, "pipeline": pipeline,
            "needs_lines": crm_deals.needs_lines(d, ctx), "forecast_categories": cm.FORECAST_CATEGORIES}


# Writes to deals (create, edit, lines, move, approval) are in crm_deals.py: they recompute lines, weighting and the
# approval, enforce the product-line mandate and record every change.


@router.get("/analytics")
async def get_analytics(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), group: str = "owner", split: Optional[str] = None,
                        basis: str = "closed_on", preset: Optional[str] = "ytd", start: Optional[str] = None, end: Optional[str] = None,
                        compare: Literal["none", "prev", "yoy", "custom"] = "none", compare_start: Optional[str] = None, compare_end: Optional[str] = None,
                        sort: str = "won_amount", limit: int = Query(50, ge=1, le=500), include_overdue: bool = False):
    s, e = _period(preset, start, end)
    return await analytics(user, f=f, group=group, split=split, basis=basis, start=s, end=e, compare=compare, compare_start=compare_start,
                           compare_end=compare_end, sort=sort, limit=limit, include_overdue=include_overdue)


@router.get("/movement")
async def get_movement(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), preset: Optional[str] = "last_30_days",
                       start: Optional[str] = None, end: Optional[str] = None):
    import crm_view
    return await crm_view.cached(user, 'movement', {'f': f, 'preset': preset, 'start': start, 'end': end}, lambda: _get_movement_compute(user=user, f=f, preset=preset, start=start, end=end))


async def _get_movement_compute(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), preset: Optional[str] = "last_30_days",
                       start: Optional[str] = None, end: Optional[str] = None):
    s, e = _period(preset, start, end)
    if not (s and e):
        raise HTTPException(status_code=422, detail="Pick a period")
    return await movement(user, f=f, start=s, end=e)


@router.get("/quality")
async def get_quality(user: dict = Depends(get_current_admin)):
    import crm_view
    return await crm_view.cached(user, 'quality', {}, lambda: quality_report(user))


@router.get("/companies")
async def list_companies(user: dict = Depends(get_current_admin), q: Optional[str] = None, owner: Optional[str] = None, country: Optional[str] = None,
                         status: Optional[str] = None, sort: str = "-open_amount", page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    import crm_view
    return await crm_view.cached(user, 'companies', {'q': q, 'owner': owner, 'country': country, 'status': status, 'sort': sort, 'page': page, 'per_page': per_page}, lambda: _list_companies_compute(user=user, q=q, owner=owner, country=country, status=status, sort=sort, page=page, per_page=per_page))


async def _list_companies_compute(user: dict = Depends(get_current_admin), q: Optional[str] = None, owner: Optional[str] = None, country: Optional[str] = None,
                         status: Optional[str] = None, sort: str = "-open_amount", page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    sc = await scope_for(user)
    query: dict = {"in_source": {"$ne": False}}
    if q:
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        query["$or"] = [{"name": rx}, {"domain": rx}]
    if owner:
        query["owner"] = owner
    if country:
        query["country"] = country
    if status == "customer":
        query["is_customer"] = True
    elif status == "open":
        query["open_deal_count"] = {"$gt": 0}
    elif status == "has_deals":
        query["deal_count"] = {"$gt": 0}
    elif status == "no_deals":
        query["deal_count"] = {"$in": [0, None]}
    if sc["scope"] != "all":
        query["owner"] = {"$in": sc["owners"] or ["-"]} if not owner else owner
    key = sort.lstrip("-")
    if key not in ("open_amount", "won_amount", "deal_count", "name", "employees", "revenue_musd", "last_activity", "created_date"):
        key = "open_amount"
    fields = {"_id": 0, "extra": 0, "description": 0, "health_notes": 0}
    db = _db()
    total = await db.crm_companies.count_documents(query)
    rows = await db.crm_companies.find(query, fields).sort([(key, -1 if sort.startswith("-") else 1), ("deal_count", -1)]).skip((page - 1) * per_page).to_list(per_page)
    return {"total": total, "page": page, "per_page": per_page, "companies": rows}


@router.get("/companies/{company_id}")
async def get_company(company_id: str, user: dict = Depends(get_current_admin)):
    """An account: its deals, contacts (with their roles on deals), its company and sibling accounts, links and Radar."""
    import crm_links
    db = _db()
    c = await db.crm_companies.find_one({"id": company_id}, {"_id": 0})
    if c and c.get("merged_into"):  # merged: show the account it became
        return await get_company(c["merged_into"], user)
    if not c:
        raise HTTPException(status_code=404, detail="Company not found")
    sc = await scope_for(user)
    in_scope = await deals_for(user, Filters(company_id=company_id))
    deals = [_deal_row(d) for d in in_scope]
    if not await crm_links.company_visible(c, user, sc):
        raise HTTPException(status_code=404, detail="Company not found")
    deals.sort(key=lambda d: (d.get("stage_group") != "open", -(d.get("amount") or 0)))
    contacts = await db.crm_contacts.find({"company_id": company_id, "deleted": {"$ne": True}, "merged_into": {"$exists": False}},
                                          {"_id": 0, "extra": 0, "message": 0}).sort("last_activity", -1).to_list(200)
    roles = defaultdict(list)
    ids = [x["id"] for x in contacts]
    if ids:
        async for r in db.crm_links.find({"kind": "deal_contact", "to.id": {"$in": ids}, "status": "active"}, {"_id": 0, "from": 1, "to": 1, "role": 1, "primary": 1}):
            roles[r["to"]["id"]].append({"deal_id": r["from"]["id"], "role": r.get("role"), "primary": bool(r.get("primary"))})
    for x in contacts:
        x["deal_roles"] = roles.get(x["id"], [])
    radar = await db.companies.find_one({"id": c.get("radar_company_id")}, {"_id": 0, "id": 1, "name": 1, "status": 1, "score": 1, "strength": 1, "owner_name": 1,
                                                                         "excluded_reason": 1, "signal_count": 1}) if c.get("radar_company_id") else None
    leads = []
    if c.get("domain"):
        leads = await db.leads.find({"email": {"$regex": f"@{re.escape(c['domain'])}$"}}, {"_id": 0, "id": 1, "email": 1, "name": 1, "stage": 1, "score": 1,
                                                                                        "last_activity_at": 1}).limit(50).to_list(50)
    org, siblings = None, []
    if c.get("organization_id"):
        org = await db.crm_organizations.find_one({"id": c["organization_id"]}, {"_id": 0})
        siblings = await db.crm_companies.find({"organization_id": c["organization_id"], "id": {"$ne": company_id}, "merged_into": {"$exists": False}},
                                               {"_id": 0, "id": 1, "name": 1, "country": 1, "region": 1, "domain": 1, "owner": 1, "open_amount": 1,
                                                "won_amount": 1, "deal_count": 1}).to_list(100)
    labels = {f["key"]: f["label"] for f in cm.FIELDS["company"]}
    details = [{"key": k, "label": labels[k], "value": c.get(k)} for k in labels if c.get(k) not in (None, "", []) and not k.endswith("_raw")]
    return {"company": c, "deals": deals, "contacts": contacts, "radar": radar, "leads": leads, "details": details,
            "organization": org, "siblings": siblings, "links": await crm_links.links_for("company", company_id),
            "placeholder": bool(c.get("placeholder") or c.get("created_from") == "deal"),
            "totals": measure([(d, 1.0) for d in in_scope])}


@router.get("/contacts")
async def list_contacts(user: dict = Depends(get_current_admin), q: Optional[str] = None, owner: Optional[str] = None, company_id: Optional[str] = None,
                        lifecycle: Optional[str] = None, country: Optional[str] = None, page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    import crm_view
    return await crm_view.cached(user, 'contacts', {'q': q, 'owner': owner, 'company_id': company_id, 'lifecycle': lifecycle, 'country': country, 'page': page, 'per_page': per_page}, lambda: _list_contacts_compute(user=user, q=q, owner=owner, company_id=company_id, lifecycle=lifecycle, country=country, page=page, per_page=per_page))


async def _list_contacts_compute(user: dict = Depends(get_current_admin), q: Optional[str] = None, owner: Optional[str] = None, company_id: Optional[str] = None,
                        lifecycle: Optional[str] = None, country: Optional[str] = None, page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    sc = await scope_for(user)
    query: dict = {"deleted": {"$ne": True}}
    if q:
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        query["$or"] = [{"name": rx}, {"email": rx}, {"company_name": rx}, {"title": rx}]
    query["merged_into"] = {"$exists": False}
    for k, v in (("owner", owner), ("company_id", company_id), ("lifecycle_stage", lifecycle), ("country", country)):
        if v:
            query[k] = v
    if sc["scope"] != "all":
        import crm_links
        acc = await _db().crm_companies.find_one({"id": company_id}, {"_id": 0, "id": 1, "owner": 1}) if company_id else None
        if company_id and not await crm_links.company_visible(acc, user, sc):
            return {"total": 0, "page": page, "per_page": per_page, "contacts": []}
        if not company_id:  # an account you can see shows all its people; otherwise only your own contacts
            query["owner"] = {"$in": sc["owners"] or ["-"]} if not owner else owner
    db = _db()
    total = await db.crm_contacts.count_documents(query)
    rows = await db.crm_contacts.find(query, {"_id": 0, "extra": 0, "message": 0}).sort([("last_activity", -1), ("created_date", -1)]).skip((page - 1) * per_page).to_list(per_page)
    return {"total": total, "page": page, "per_page": per_page, "contacts": rows}


@router.get("/contacts/{contact_id}")
async def get_contact(contact_id: str, user: dict = Depends(get_current_admin)):
    import crm_links
    db = _db()
    c = await db.crm_contacts.find_one({"id": contact_id}, {"_id": 0})
    if c and c.get("merged_into"):
        return await get_contact(c["merged_into"], user)
    sc = await scope_for(user)
    if not c or not await crm_links.contact_visible(c, user, sc):
        raise HTTPException(status_code=404, detail="Contact not found")
    deals = [d for d in await deals_for(user) if contact_id in (d.get("contact_ids") or [])]
    roles = {r["from"]["id"]: r async for r in db.crm_links.find({"kind": "deal_contact", "to.id": contact_id, "status": "active"},
                                                                  {"_id": 0, "from": 1, "role": 1, "primary": 1})}
    company = await db.crm_companies.find_one({"id": c.get("company_id")}, {"_id": 0, "extra": 0}) if c.get("company_id") else None
    if company and not await crm_links.company_visible(company, user, sc):
        company = {k: company.get(k) for k in ("id", "name", "country")}
    lead = await db.leads.find_one({"email": c.get("email")}, {"_id": 0, "id": 1, "stage": 1, "score": 1, "owner": 1}) if c.get("email") else None
    outreach = await db.contacts.find_one({"email": c.get("email")}, {"_id": 0, "id": 1, "email_status": 1, "suppressed": 1}) if c.get("email") else None
    labels = {f["key"]: f["label"] for f in cm.FIELDS["contact"]}
    details = [{"key": k, "label": labels[k], "value": c.get(k)} for k in labels if c.get(k) not in (None, "", []) and not k.endswith("_raw")]
    rows = []
    for d in deals:
        r = _deal_row(d)
        r["role"] = (roles.get(d["id"]) or {}).get("role")
        r["primary"] = d.get("primary_contact_id") == contact_id
        rows.append(r)
    return {"contact": c, "deals": rows, "company": company, "lead": lead, "outreach_contact": outreach, "details": details,
            "links": await crm_links.links_for("contact", contact_id)}


@router.get("/lookup")
async def lookup(email: Optional[str] = None, domain: Optional[str] = None, radar_company_id: Optional[str] = None, user: dict = Depends(get_current_admin)):
    """Digiprise context for any MarkHub record: a lead's email, an account's domain or Radar id."""
    import crm_links
    db = _db()
    sc = await scope_for(user)
    contact = await db.crm_contacts.find_one({"email": email.lower(), "merged_into": {"$exists": False}}, {"_id": 0, "extra": 0, "message": 0}) if email else None
    if contact and not await crm_links.contact_visible(contact, user, sc):
        contact = None
    q = None
    if radar_company_id:
        q = {"radar_company_id": radar_company_id}
    elif domain or email or contact:
        dom = cm.domain_of(domain or email) if (domain or email) else None
        q = {"domain": dom} if dom else ({"id": contact.get("company_id")} if contact and contact.get("company_id") else None)
    if q:
        q["merged_into"] = {"$exists": False}
    company = await db.crm_companies.find_one(q, {"_id": 0, "extra": 0, "description": 0}, sort=[("open_deal_count", -1), ("deal_count", -1)]) if q else None
    if not company and contact and contact.get("company_id"):
        company = await db.crm_companies.find_one({"id": contact["company_id"]}, {"_id": 0, "extra": 0, "description": 0})
    if company and not await crm_links.company_visible(company, user, sc):
        company = None
    deals = [_deal_row(d) for d in await deals_for(user, Filters(company_id=company["id"]))] if company else []
    deals.sort(key=lambda d: (d.get("stage_group") != "open", -(d.get("amount") or 0)))
    return {"contact": contact, "company": company, "deals": deals[:20], "found": bool(contact or company)}


class ReportIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    config: dict = Field(default_factory=dict)
    shared: bool = False
    query: Optional[mx.QueryIn] = None  # the generic query payload (POST /crm/query); GET /reports/{id}/run runs it


REPORT_TEMPLATES = [
    {"id": "tpl-rep-revenue", "name": "Won revenue by sales rep, this year vs last", "config": {"view": "analytics", "group": "owner", "measure": "won_amount",
                                                                                               "basis": "closed_on", "preset": "ytd", "compare": "yoy"}},
    {"id": "tpl-product-revenue", "name": "Won revenue by product, this year vs last", "config": {"view": "analytics", "group": "product", "measure": "won_amount",
                                                                                                 "basis": "closed_on", "preset": "ytd", "compare": "yoy"}},
    {"id": "tpl-quarterly-bookings", "name": "Bookings by quarter", "config": {"view": "analytics", "group": "quarter", "measure": "won_amount",
                                                                               "basis": "closed_on", "preset": "all", "compare": "none"}},
    {"id": "tpl-pipeline-stage", "name": "Open pipeline by stage and rep", "config": {"view": "analytics", "group": "stage_label", "split": "owner",
                                                                                      "measure": "open_amount", "basis": "close_date", "preset": "all", "stage_group": "open"}},
    {"id": "tpl-forecast", "name": "Expected to close next quarter by rep", "config": {"view": "analytics", "group": "owner", "measure": "weighted_amount",
                                                                                       "basis": "close_date", "preset": "next_quarter", "stage_group": "open"}},
    {"id": "tpl-win-rate", "name": "Win rate by region, last 12 months vs the 12 before", "config": {"view": "analytics", "group": "region",
                                                                                                     "measure": "win_rate", "basis": "closed_on", "preset": "last_12_months", "compare": "prev"}},
    {"id": "tpl-movement", "name": "What moved in the last 30 days", "config": {"view": "movement", "preset": "last_30_days"}},
    {"id": "tpl-quarter-qoq", "name": "This quarter vs last quarter by product family", "config": {"view": "analytics", "group": "family",
                                                                                                   "measure": "won_amount", "basis": "closed_on", "preset": "this_quarter", "compare": "prev"}},
    {"id": "tpl-type", "name": "New business vs upsell vs renewal by year", "config": {"view": "analytics", "group": "year", "split": "deal_type",
                                                                                       "measure": "won_amount", "basis": "closed_on", "preset": "all"}},
]


@router.get("/reports")
async def list_reports(user: dict = Depends(get_current_admin)):
    rows = await _db().crm_reports.find({"$or": [{"owner_id": user["id"]}, {"shared": True}]}, {"_id": 0}).sort("updated_at", -1).to_list(200)
    return {"reports": rows, "templates": REPORT_TEMPLATES}


@router.post("/reports", status_code=201)
async def create_report(body: ReportIn, user: dict = Depends(get_current_admin)):
    doc = {"id": _id(), **body.model_dump(by_alias=True, exclude_none=True), "owner_id": user["id"], "owner_name": user.get("name"), "created_at": now_iso(),
           "updated_at": now_iso()}
    await _db().crm_reports.insert_one(dict(doc))
    doc.pop("_id", None)
    return doc


@router.put("/reports/{report_id}")
async def update_report(report_id: str, body: ReportIn, user: dict = Depends(get_current_admin)):
    r = await _db().crm_reports.find_one({"id": report_id}, {"_id": 0})
    if not r or (r["owner_id"] != user["id"] and user.get("role") != "admin"):
        raise HTTPException(status_code=404, detail="Report not found")
    vals = body.model_dump(by_alias=True, exclude_none=True)
    upd: dict = {"$set": {**vals, "updated_at": now_iso()}}
    if body.query is None and r.get("query"):
        upd["$unset"] = {"query": ""}
    await _db().crm_reports.update_one({"id": report_id}, upd)
    return await _db().crm_reports.find_one({"id": report_id}, {"_id": 0})


@router.delete("/reports/{report_id}", status_code=204)
async def delete_report(report_id: str, user: dict = Depends(get_current_admin)):
    r = await _db().crm_reports.find_one({"id": report_id}, {"_id": 0})
    if not r or (r["owner_id"] != user["id"] and user.get("role") != "admin"):
        raise HTTPException(status_code=404, detail="Report not found")
    await _db().crm_reports.delete_one({"id": report_id})


def _csv(rows: List[dict], cols: List[Tuple[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in cols])
    for r in rows:
        out = []
        for k, _ in cols:
            v = r
            for part in k.split("."):
                v = (v or {}).get(part) if isinstance(v, dict) else None
            out.append("; ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else v))
        w.writerow(out)
    return buf.getvalue()


@router.get("/export/deals.csv", dependencies=[Depends(perf.heavy_slot)])
async def export_deals(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), basis: str = "closed_on", preset: Optional[str] = None,
                       start: Optional[str] = None, end: Optional[str] = None):
    deals = await deals_for(user, f)
    s, e = _period(preset, start, end)
    if s or e:
        deals = [d for d in deals if in_period(d, basis, s, e)]
    cols = [("name", "Deal"), ("company_name", "Company"), ("owner", "Owner"), ("stage_label", "Stage"), ("amount", "Amount (USD)"),
            ("weighted_amount", "Weighted"), ("probability", "Probability"), ("close_date", "Close date"), ("created_date", "Created"), ("closed_on", "Closed on"),
            ("products", "Products"), ("product_families", "Product families"), ("deal_type", "Deal type"), ("region", "Region"), ("country", "Country"),
            ("pipeline", "Pipeline"), ("lead_source", "Lead source"), ("days_to_close", "Days to close"), ("quality", "Data quality"), ("gaps", "Missing"),
            ("warnings", "Warnings")]
    return Response(_csv(deals, cols), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=markhub-deals.csv"})


@router.get("/export/analytics.csv", dependencies=[Depends(perf.heavy_slot)])
async def export_analytics(user: dict = Depends(get_current_admin), f: Filters = Depends(_filter_params), group: str = "owner", split: Optional[str] = None,
                           basis: str = "closed_on", preset: Optional[str] = "ytd", start: Optional[str] = None, end: Optional[str] = None,
                           compare: Literal["none", "prev", "yoy", "custom"] = "none", compare_start: Optional[str] = None, compare_end: Optional[str] = None):
    s, e = _period(preset, start, end)
    res = await analytics(user, f=f, group=group, split=split, basis=basis, start=s, end=e, compare=compare, compare_start=compare_start,
                          compare_end=compare_end, limit=500)
    cols = [("label", GROUPS.get(group, group))] + [(m, MEASURES[m]) for m in MEASURES]
    if res.get("compare_period"):
        cols += [(f"compare.{m}", f"{MEASURES[m]} (comparison)") for m in ("won_amount", "won_count", "open_amount", "win_rate", "amount", "count")]
    return Response(_csv(res["rows"], cols), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=markhub-{group}.csv"})


# Imports and settings below are core controls (core.py): the owner's, unless the owner delegated them to admins.

class UploadInit(BaseModel):
    filename: str = Field(max_length=300)
    size: int = Field(ge=1)


@router.post("/uploads", status_code=201, dependencies=[admin_only])
async def start_upload(body: UploadInit):
    if body.size > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail=f"Files up to {MAX_UPLOAD // (1024 * 1024)} MB")
    if not body.filename.lower().endswith((".csv", ".txt")):
        raise HTTPException(status_code=422, detail="Upload a CSV export from Digiprise")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    total, _used, free = shutil.disk_usage(UPLOAD_DIR)
    if free < body.size * 1.2:
        raise HTTPException(status_code=507, detail="Not enough disk space on the server for this file")
    upload_id = _id()
    open(_upload_path(upload_id), "wb").close()
    await _db().crm_uploads.insert_one({"id": upload_id, "filename": body.filename, "size": body.size, "received": 0, "created_at": now_iso()})
    return {"id": upload_id, "chunk_size": 4 * 1024 * 1024}


@router.put("/uploads/{upload_id}", dependencies=[admin_only])
async def upload_chunk(upload_id: str, request: Request, offset: int = Query(ge=0)):
    path = _upload_path(upload_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Upload not found: start again")
    have = os.path.getsize(path)
    body = await request.body()
    if offset < have:  # a retried chunk that already arrived
        return {"received": have}
    if offset > have:
        raise HTTPException(status_code=409, detail=f"Expected the chunk at {have}")
    if have + len(body) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="File too large")
    with open(path, "ab") as fh:
        fh.write(body)
    await _save_part(upload_id, offset, body)  # survives a restart, which wipes the disk
    await _db().crm_uploads.update_one({"id": upload_id}, {"$set": {"received": have + len(body)}})
    return {"received": have + len(body)}


class PreviewIn(BaseModel):
    object: Optional[Literal["deal", "company", "contact"]] = None
    mapping: Optional[Dict[str, str]] = None


@router.post("/uploads/{upload_id}/preview", dependencies=[admin_only])
async def preview_upload(upload_id: str, body: PreviewIn):
    path = _upload_path(upload_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Upload not found: start again")
    cfg = await settings()
    obj = body.object
    overrides = {**(cfg["mapping"].get(obj or "") or {}), **(body.mapping or {})} if obj else body.mapping
    res = await asyncio.to_thread(preview_file, path, obj, overrides)
    if res.get("object") and not obj:
        overrides = {**(cfg["mapping"].get(res["object"]) or {}), **(body.mapping or {})}
        if overrides:
            res = await asyncio.to_thread(preview_file, path, res["object"], overrides)
    if res.get("rows"):
        await _db().crm_uploads.update_one({"id": upload_id}, {"$set": {"rows": res["rows"]}})
    return res


class ImportIn(BaseModel):
    object: Literal["deal", "company", "contact"]
    full_list: bool = False
    mapping: Optional[Dict[str, str]] = None
    save_mapping: bool = True


@router.post("/uploads/{upload_id}/import", dependencies=[admin_only])
async def start_import(upload_id: str, body: ImportIn, user: dict = Depends(get_current_admin)):
    path = _upload_path(upload_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Upload not found: start again")
    up = await _db().crm_uploads.find_one({"id": upload_id}, {"_id": 0}) or {}
    import storage
    room = await storage.room_for(body.object, int(up.get("rows") or 0))
    if not room["ok"]:
        raise HTTPException(status_code=507, detail=(
            f"Not enough room: this file needs about {room['need_mb']} MB and the database would reach {room['pct_after']}% of its "
            f"{room['limit_mb']} MB plan (the ceiling is {room['ceiling_pct']}%). Free space in Settings → Storage, or raise the plan."))
    if body.mapping and body.save_mapping:
        cfg = await settings()
        mapping = dict(cfg["mapping"])
        mapping[body.object] = {**(mapping.get(body.object) or {}), **body.mapping}
        await save_settings({"mapping": mapping})
    job = {"id": _id(), "upload_id": upload_id, "filename": up.get("filename"), "size": up.get("size"), "total_rows": up.get("rows"),
           "object": body.object, "full_list": body.full_list,
           "mapping": body.mapping or {}, "status": "queued", "by": user["email"], "created_at": now_iso(), "counts": {}}
    await _db().crm_imports.insert_one(dict(job))
    if os.environ.get("OPS_LOOP", "1") != "0":
        kick()  # otherwise the process running the ops loop picks it up within a minute
    job.pop("_id", None)
    return job


@router.get("/imports")
async def list_imports():
    jobs = await _db().crm_imports.find({}, {"_id": 0, "mapping": 0}).sort("created_at", -1).to_list(50)
    stale = _stale_iso()
    for j in jobs:
        j["stalled"] = j.get("status") in ("running", "linking") and (j.get("heartbeat_at") or "") < stale
        j["can_resume"] = j["stalled"] or j.get("status") in ("failed", "cancelled")
    return jobs


@router.post("/imports/{import_id}/resume", dependencies=[admin_only])
async def resume_import(import_id: str):
    """Continue an import from where it stopped. Rows already imported are kept."""
    db = _db()
    job = await db.crm_imports.find_one({"id": import_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Import not found")
    if job["status"] == "done":
        raise HTTPException(status_code=409, detail="This import has finished")
    if job["status"] in ("running", "linking") and (job.get("heartbeat_at") or "") >= _stale_iso():
        return {"status": job["status"], "message": "It is running"}
    if job.get("upload_id") and not await _ensure_file(job["upload_id"]):
        raise HTTPException(status_code=410, detail="The file is no longer on the server. Upload it again: rows already imported are kept.")
    status = "linking" if job.get("rows_finished_at") and job["status"] != "cancelled" else "queued"
    await db.crm_imports.update_one({"id": import_id}, {"$set": {"status": status, "heartbeat_at": None, "finished_at": None, "error": None}})
    if os.environ.get("OPS_LOOP", "1") != "0":
        kick()
    return {"status": status}


@router.post("/imports/{import_id}/cancel", dependencies=[admin_only])
async def cancel_import(import_id: str):
    res = await _db().crm_imports.update_one({"id": import_id, "status": {"$in": ["queued", "running"]}},
                                             {"$set": {"status": "cancelled", "finished_at": now_iso()}})
    if not res.matched_count:
        raise HTTPException(status_code=409, detail="Only a waiting or running import can be stopped")
    return {"status": "cancelled"}


@router.post("/relink", dependencies=[admin_only])
async def post_relink(user: dict = Depends(get_current_admin)):
    """Rebuild links in the background, as an entry in the import list (it continues after a restart)."""
    db = _db()
    if await db.crm_imports.find_one({"object": "links", "status": "linking"}):
        return {"status": "linking", "message": "Already rebuilding"}
    job = {"id": _id(), "upload_id": None, "object": "links", "filename": "Rebuild links", "status": "linking", "by": user["email"],
           "created_at": now_iso(), "rows_finished_at": now_iso(), "counts": {}, "heartbeat_at": None}
    await db.crm_imports.insert_one(dict(job))
    if os.environ.get("OPS_LOOP", "1") != "0":
        kick()
    return {"status": "linking", "id": job["id"]}


class SettingsIn(BaseModel):
    owner_aliases: Optional[Dict[str, str]] = None
    exclude_open_deals: Optional[bool] = None
    exclude_customers: Optional[bool] = None
    cooling_off_days: Optional[int] = Field(default=None, ge=0, le=730)
    owner_routing: Optional[bool] = None
    stalled_days: Optional[int] = Field(default=None, ge=7, le=1000)
    legacy_before: Optional[str] = Field(default=None, max_length=10)
    scopes: Optional[Dict[str, Literal["all", "team", "own"]]] = None
    manager_scope: Optional[Literal["all", "team", "own"]] = None
    mapping: Optional[Dict[str, Dict[str, str]]] = None
    free_mail_extra: Optional[List[str]] = Field(default=None, max_length=500)
    fx_rates: Optional[Dict[str, float]] = Field(default=None, max_length=200)
    approval_discount_pct: Optional[float] = Field(default=None, ge=0, le=100)
    no_touch_days: Optional[int] = Field(default=None, ge=1, le=365)
    radar_accounts: Optional[Literal["deals", "all", "off"]] = None
    radar_contacts: Optional[bool] = None


@router.get("/settings")
async def get_settings():
    cfg = await settings()
    return {**cfg, "fields": {o: [{"key": f["key"], "label": f["label"], "aliases": f["aliases"]} for f in cm.FIELDS[o]] for o in cm.OBJECTS},
            "owners_seen": sorted({d.get("owner") for d in await _deals_all() if d.get("owner")}), "people": sorted({p["name"] for p in (await people_map()).values()})}


@router.put("/settings", dependencies=[admin_only])
async def put_settings(body: SettingsIn):
    vals = body.model_dump(exclude_none=True)
    if "legacy_before" in vals and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", vals["legacy_before"]):
        raise HTTPException(status_code=422, detail="Use YYYY-MM-DD")
    if "mapping" in vals:
        for obj, m in vals["mapping"].items():
            if obj not in cm.OBJECTS or any(v and v not in cm.FIELD_INDEX[obj] for v in m.values()):
                raise HTTPException(status_code=422, detail="Unknown object or field in the mapping")
    if "free_mail_extra" in vals:
        vals["free_mail_extra"] = sorted({d for d in (cm.domain_of(x) for x in vals["free_mail_extra"]) if d})
    if "fx_rates" in vals:
        fx = {}
        for k, v in vals["fx_rates"].items():
            if not re.fullmatch(r"[A-Za-z]{3}", k or "") or not v or v <= 0:
                raise HTTPException(status_code=422, detail="Exchange rates are a 3-letter currency code and a positive USD rate")
            fx[k.upper()] = float(v)
        fx["USD"] = 1.0
        vals["fx_rates"] = fx
    out = await save_settings(vals)
    if {"owner_aliases", "legacy_before", "stalled_days"} & set(vals):
        asyncio.create_task(renormalise())
    if {"radar_accounts", "radar_contacts"} & set(vals):
        asyncio.create_task(_sync_radar_now())
    if {"exclude_open_deals", "exclude_customers", "cooling_off_days", "owner_routing"} & set(vals):
        cache.bump("radar_ctx")
        asyncio.create_task(_recompute_all())
    return out


async def _sync_radar_now() -> None:
    try:
        await sync_radar()
        await sync_radar_contacts()
        await sync_leads()
        cache.bump("crm")
    except Exception:
        logger.exception("CRM to Radar sync failed")


async def _recompute_all() -> None:
    try:
        import radar_service as rs
        await rs.recompute_all()
    except Exception:
        logger.exception("radar recompute failed")


async def renormalise() -> int:
    """Owner names and the legacy cut-off apply to records already in MarkHub, not only the next import."""
    cfg = await settings()
    aliases = cfg.get("owner_aliases") or {}
    n = 0
    ops_ = []
    stalled_days = int(cfg.get("stalled_days") or cm.STALLED_DAYS)
    async for d in _db().crm_deals.find({}, {"_id": 0, "id": 1, "owner_raw": 1, "account_owner_raw": 1, "created_date": 1, "owner": 1, "legacy": 1,
                                             "stage": 1, "stage_group": 1, "days_in_stage": 1, "stalled": 1, "origin": 1}):
        if d.get("owner_raw") is not None or d.get("origin") != "markhub":
            own, active = cm.owner_name(d.get("owner_raw"), aliases)
            acc, _ = cm.owner_name(d.get("account_owner_raw"), aliases)
        else:  # made in MarkHub: the owner was picked, not typed in Digiprise
            own, active, acc = d.get("owner"), d.get("owner_active", True), d.get("account_owner")
        legacy = bool(d.get("created_date") and d["created_date"] < cfg["legacy_before"])
        stalled = d.get("stage") == "stalled" or bool(d.get("stage_group") == "open" and (d.get("days_in_stage") or 0) > stalled_days)
        if own != d.get("owner") or legacy != bool(d.get("legacy")) or stalled != bool(d.get("stalled")):
            ops_.append(UpdateOne({"id": d["id"]}, {"$set": {"owner": own, "owner_active": active, "account_owner": acc, "legacy": legacy,
                                                             "stalled": stalled}}))
            n += 1
    if ops_:
        await _db().crm_deals.bulk_write(ops_, ordered=False)
    cache.bump("crm")
    return n


@router.get("/status")
async def status():
    """Small summary for other screens (Journey, Settings, the Radar)."""
    db = _db()
    last = await db.crm_imports.find_one({"status": "done"}, {"_id": 0, "finished_at": 1, "object": 1, "counts": 1}, sort=[("finished_at", -1)])
    import crm_sync
    conn = await crm_sync.connection_public()
    return {"deals": await db.crm_deals.estimated_document_count(), "companies": await db.crm_companies.estimated_document_count(),
            "contacts": await db.crm_contacts.estimated_document_count(), "last_import": last, "connection": conn}
