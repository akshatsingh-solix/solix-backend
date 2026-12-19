"""Radar data layer: companies, signals, research and per-viewer 'seen' state.

Rules that keep the data honest (carried over from the original Leads Radar):
* signals are upserted on a stable `dedupe_key`; a signal is never duplicated
  and its `first_seen_at` never moves;
* collectors never write the fields people own on a company (owner, status,
  notes) - only `patch_company` does, and every change goes into `history`;
* every number on a company is recomputed from its signals by `recompute`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional

from pymongo import UpdateMany, UpdateOne

import cache
import database
import ops
import radar_model as rm
import scoring
from database import now_iso

LEAD_STAGE_TO_STATUS = {"sql": "meeting_booked", "opportunity": "opportunity", "won": "won", "lost": "lost"}
VENDOR_REASON = "Competitor (vendor), not a prospect"
STATUS_ORDER = ["new", "researching", "ready", "contacted", "replied", "meeting_booked", "opportunity", "won"]


def _db():
    return database.db


# --- Settings -----------------------------------------------------------------------

DEFAULT_RADAR = {
    "targets": [],            # [{company, domain, ats: greenhouse|lever|ashby|workday, board, workday_url}]
    "dns_domains": [],        # domains to fingerprint (the original Radar scanned 543)
    "collectors": {"ats": True, "crustdata": False, "dns": True, "news": True, "filings": True, "tenders": True,
                   # Free-source collectors (providers.py chains; each provider paced to its free allowance).
                   "jobs_api": True, "ats_xray": True, "subdomains": True, "public_sector": True, "visitors": True},
    "credit_cap": 200,        # Crustdata credits per run
    "research_per_run": 5,
    "refresh_days": 30,
    "min_employees": 200,     # mid-market and up (was 500: enterprise only)
    "segments": dict(rm.DEFAULT_SEGMENTS),
    "target_segments": ["enterprise", "mid_market"],   # deep dives go to these first; unknown size still counts
    "job_terms": [],          # extra phrases for the job-market search; competitor names are always searched
    "jobs_per_term": 2,       # job sources asked per phrase each day
    "xray_terms_per_run": 5,  # competitor phrases searched on public ATS hosts each day (rotates)
    "auto_targets": True,     # boards found by the ATS X-ray join `targets` and are read free every day
    "enrich_per_run": 40,     # accounts sized and located (firmographics) per run
    "subdomain_batch": 40,    # domains checked for competitor-named hosts per run
    "visitor_days": 30,       # website-visit window for the visit signal
    "reps_see_own_only": False,  # sales reps see (and export) only accounts they own
    "countries": ["United States", "Canada", "United Kingdom"],
    "tender_countries": [],   # ISO3 codes for TED, empty = all EU
    "weights": {},            # learned multipliers per signal type (outbound.learn)
    "product_weights": {},    # learned multipliers for product-fit evidence (learning.py), bounded 0.5-1.5
    "research_backlog_per_run": 5,  # extra deep dives a day for accounts never researched (target segments, best score first)
    "vendor_names": [],       # extra companies that are never prospects (competitors and Solix are built in: radar_model.is_vendor)
    "accuracy_target": 0.98,  # a fact counts as verified when a person confirmed it or its sources push it past this (data_quality.py)
}


async def radar_settings() -> dict:
    doc = await _db().settings.find_one({"key": "radar"}, {"_id": 0}) or {}
    out = {**DEFAULT_RADAR, **{k: v for k, v in doc.items() if k in DEFAULT_RADAR}}
    out["collectors"] = {**DEFAULT_RADAR["collectors"], **(doc.get("collectors") or {})}
    return out


async def save_radar_settings(values: dict) -> dict:
    clean = {k: v for k, v in values.items() if k in DEFAULT_RADAR}
    await _db().settings.update_one({"key": "radar"}, {"$set": {**clean, "updated_at": now_iso()}}, upsert=True)
    cache.bump("radar_ctx")
    return await radar_settings()


async def territories() -> dict:
    doc = await _db().settings.find_one({"key": "territories"}, {"_id": 0}) or {}
    out = {k: doc.get(k, v) for k, v in rm.DEFAULT_TERRITORIES.items()}
    return out


async def save_territories(values: dict) -> dict:
    clean = {k: values[k] for k in rm.DEFAULT_TERRITORIES if k in values}
    await _db().settings.update_one({"key": "territories"}, {"$set": {**clean, "updated_at": now_iso()}}, upsert=True)
    cache.bump("radar_ctx")
    cache.bump("crm")  # reporting lines: CRM team scope and approvals
    return await territories()


async def ensure_territory_atlas() -> Optional[dict]:
    """Once per database: the saved territory table and Sales team are brought up to the territory atlas
    (radar_model.ATLAS_AS_OF). Renamed people keep their email; people who left hand their manual accounts and leads
    to whoever covers for them. Everything replaced is kept in the migration record, so it can be put back by hand.
    Returns what changed, or None when it already ran."""
    db = _db()
    flag = f"territory_atlas_{rm.ATLAS_AS_OF}"
    if await db.settings.find_one({"key": "migrations", flag: {"$exists": True}}, {"_id": 1}):
        return None
    before_doc = await db.settings.find_one({"key": "territories"}, {"_id": 0}) or {}
    current = await territories()
    after = rm.apply_atlas(current)
    await db.settings.update_one({"key": "territories"}, {"$set": {**after, "updated_at": now_iso()}}, upsert=True)

    previous_team = await sales_team()
    members, seen = [], set()
    by_name = {}
    for m in previous_team:
        name = (m.get("name") or "").strip()
        if name in rm.DEPARTED:
            continue
        name = rm.RENAMED.get(name, name)
        email = (m.get("email") or "").lower()
        if not email or email in seen:
            continue
        seen.add(email)
        members.append({**m, "name": name, "email": email})
        by_name[name.lower()] = email
    added = []
    for p in rm.ROSTER:
        if p["role"] in (*rm.OWNER_ROLES, "overlay", "bdr") and p["name"].lower() not in by_name:
            email = (after.get("rep_emails") or {}).get(p["name"]) or rm.rep_email_guess(p["name"])
            if email in seen:
                continue
            members.append({"name": p["name"], "email": email})
            seen.add(email)
            by_name[p["name"].lower()] = email
            added.append(p["name"])
    await db.settings.update_one({"key": "team"}, {"$set": {"members": members, "updated_at": now_iso()}}, upsert=True)

    # Work held by people who left moves to whoever covers for them; a renamed person's accounts show the new name.
    handed = {}
    for old, new in rm.DEPARTED.items():
        old_email = next((m["email"].lower() for m in previous_team if (m.get("name") or "").strip() == old and m.get("email")), None)
        new_email = by_name.get(new.lower())
        n = 0
        if old_email and new_email:
            import people
            rows = [people.history_row("company", c, old_email, old, new_email, new, f"{old} left (territory atlas)", "system")
                    async for c in db.companies.find({"owner": old_email}, {"_id": 0, "id": 1, "name": 1})]
            rows += [people.history_row("lead", l, old_email, old, new_email, new, f"{old} left (territory atlas)", "system")
                     async for l in db.leads.find({"owner": old_email}, {"_id": 0, "id": 1, "email": 1})]
            await people.record_history(rows)
            n += (await db.companies.update_many({"owner": old_email}, {"$set": {"owner": new_email, "owner_name": new, "updated_at": now_iso()}})).modified_count
            n += (await db.leads.update_many({"owner": old_email}, {"$set": {"owner": new_email, "updated_at": now_iso()}})).modified_count
        n += (await db.companies.update_many({"owner_name": old}, {"$set": {"owner_name": new, **({"owner": new_email} if new_email else {})}})).modified_count
        if n:
            handed[old] = {"to": new, "records": n}
    for old, new in rm.RENAMED.items():
        await db.companies.update_many({"owner_name": old}, {"$set": {"owner_name": new}})

    summary = {"at": now_iso(), "previous_territories": before_doc, "previous_members": previous_team, "added_people": added, "handed_over": handed}
    await db.settings.update_one({"key": "migrations"}, {"$set": {flag: summary}}, upsert=True)
    cache.bump("radar_ctx")
    return summary


async def bdr_for(owner_name: Optional[str], owner_email: Optional[str] = None) -> Optional[dict]:
    """The BDR who supports an account owner, from the territory roster (spec step 16, BDR auto-assign)."""
    terr, members = await territories(), await team_members()
    name = (owner_name or "").strip()
    if not name and owner_email:
        name = next((m.get("name") for m in members if (m.get("email") or "").lower() == owner_email.lower()), "") or ""
    person = next((p for p in terr.get("roster") or [] if p.get("name") == name), None)
    bdr = (person or {}).get("bdr")
    if not bdr:
        return None
    return {"name": bdr, "email": rep_email(bdr, terr, members)}


REGION_LABELS = {"USA": "United States", "Canada": "Canada", "Europe & UK": "Europe and UK", "MEA": "Middle East and Africa", "APAC": "Asia Pacific",
                 "LATAM": "Latin America"}


async def atlas_view() -> dict:
    """Who covers where, from the live territory table: each region's lead and people, the states and countries each
    person holds, named accounts, open seats, the accounts each person owns today, and what would stop routing or
    sending from working (a routed rep with no email, a rep missing from the roster)."""
    terr, members = await territories(), await team_members()
    former = (await _db().settings.find_one({"key": "team"}, {"_id": 0, "former": 1}) or {}).get("former") or []
    roster = terr.get("roster") or []
    by_name = {p["name"]: p for p in roster}
    owned: dict = {}
    async for row in _db().companies.aggregate([
        {"$match": {"owner_name": {"$ne": None}}},
        {"$group": {"_id": "$owner_name", "accounts": {"$sum": 1}, "strong": {"$sum": {"$cond": [{"$eq": ["$strength", "Strong"]}, 1, 0]}},
                    "interim": {"$sum": {"$cond": [{"$eq": ["$route_basis", "interim"]}, 1, 0]}}}},
    ]):
        owned[row["_id"]] = {k: row[k] for k in ("accounts", "strong", "interim")}
    needs_routing = await _db().companies.count_documents({"route_basis": "needs_routing"})

    states: dict = {}
    for st, rep in (terr.get("us_states") or {}).items():
        states.setdefault(rep, []).append(st)
    split = terr.get("ca_split") or {}
    for side, label in (("north", "N. CA"), ("south", "S. CA")):
        if split.get(side):
            states.setdefault(split[side], []).append(label)
    countries: dict = {}
    for c, rep in (terr.get("countries") or {}).items():
        countries.setdefault(rep, []).append(c)
    named: dict = {}
    for n in terr.get("named_accounts") or []:
        named.setdefault(n.get("rep"), []).append(n.get("match"))

    def person(name: str) -> dict:
        p = by_name.get(name) or {"name": name, "role": "ae"}
        return {**p, "states": sorted(states.get(name, [])), "countries": sorted(countries.get(name, [])), "named": named.get(name, []),
                "email": rep_email(name, terr, members), **owned.get(name, {"accounts": 0, "strong": 0, "interim": 0})}

    routed = set(states) | set(countries) | set(named) | set((terr.get("territory_owners") or {}).values())
    regions = []
    for key in rm.TERRITORY_ORDER:
        if key == "Unrouted":
            continue
        lead = (terr.get("territory_owners") or {}).get(key)
        names = [p["name"] for p in roster if p.get("role") != "gvp" and (p.get("region") == key or key in (p.get("also") or []))]
        names += [n for n in routed if n not in names and (terr.get("rep_territory") or {}).get(n) == key]
        if lead and lead not in names:
            names.insert(0, lead)
        names.sort(key=lambda n: (n != lead, {"vp": 0, "named": 1, "ae": 2, "overlay": 3, "bdr": 4}.get((by_name.get(n) or {}).get("role"), 2), n))
        regions.append({"key": key, "label": REGION_LABELS.get(key, key), "lead": lead, "people": [person(n) for n in names],
                        "open_seats": [s for s in terr.get("open_seats") or [] if s.get("region") == key]})

    warnings = []
    for name in sorted(n for n in routed if n):
        if not rep_email(name, terr, members):
            warnings.append({"level": "fail", "text": f"{name} gets accounts but has no email in Settings → Sales people, so their accounts show as unassigned."})
        if roster and name not in by_name:
            warnings.append({"level": "warn", "text": f"{name} is in the routing rules but not on the roster."})
    for s in terr.get("open_seats") or []:
        warnings.append({"level": "warn" if s.get("pending") else "info", "text": f"Open seat: {s['seat']}. {s.get('note') or ''}".strip()})
    if needs_routing:
        warnings.append({"level": "warn", "text": f"{needs_routing} account(s) need routing: no rule places them."})
    gvp = next((p for p in roster if p.get("role") == "gvp"), None)
    return {"as_of": terr.get("atlas_as_of"), "gvp": gvp, "regions": regions, "warnings": warnings, "needs_routing": needs_routing,
            "ca_split": split, "bdrs": [p for p in roster if p.get("role") == "bdr"],
            "departed": [{"name": k, "covered_by": v} for k, v in rm.DEPARTED.items()]
                        + [{"name": f["name"], "covered_by": (f.get("successor") or {}).get("name")} for f in former if f.get("successor") and f["name"] not in rm.DEPARTED]}


async def team_members() -> list:
    doc = await _db().settings.find_one({"key": "team"}, {"_id": 0}) or {}
    members = list(doc.get("members") or [])
    known = {m["email"] for m in members}
    async for u in _db().users.find({"role": {"$in": ["admin", "sales"]}, "disabled": {"$ne": True}}, {"_id": 0, "email": 1, "name": 1}):
        if u["email"] not in known:
            members.append({"name": u.get("name") or u["email"], "email": u["email"]})
    return members


async def sales_team() -> list:
    """Settings → Sales people: the people accounts and leads are assigned to (staff logins aren't listed)."""
    return list((await _db().settings.find_one({"key": "team"}, {"_id": 0}) or {}).get("members") or [])


async def ensure_sales_team() -> bool:
    """Once per database: Settings → Sales people becomes the Leads Radar's reps, replacing earlier names. The old
    list is kept in the migration record; edits made afterwards in Settings are never overwritten."""
    db = _db()
    if await db.settings.find_one({"key": "migrations", "sales_team_radar_v1": {"$exists": True}}, {"_id": 1}):
        return False
    previous = await sales_team()
    members = [{"name": name, "email": rm.rep_email_guess(name)} for name, _ in rm.SALES_REPS]
    await db.settings.update_one({"key": "team"}, {"$set": {"members": members, "updated_at": now_iso()}}, upsert=True)
    await db.settings.update_one({"key": "migrations"}, {"$set": {"sales_team_radar_v1": {"at": now_iso(), "previous_members": previous}}}, upsert=True)
    cache.bump("radar_ctx")
    return True


def rep_email(rep: Optional[str], terr: dict, members: list) -> Optional[str]:
    if not rep:
        return None
    if (terr.get("rep_emails") or {}).get(rep):
        return terr["rep_emails"][rep].lower()
    for m in members:
        if (m.get("name") or "").strip().lower() == rep.strip().lower():
            return m["email"].lower()
    return None


# --- Companies ------------------------------------------------------------------------

async def get_or_create_company(name: str, *, domain: Optional[str] = None, hq: Optional[dict] = None, source: str = "radar") -> dict:
    name = (name or "").strip()
    key = rm.company_key(name)
    dom = rm.domain_of(domain) if domain else None
    company = None
    if dom:
        company = await _db().companies.find_one({"domains": dom}, {"_id": 0})
    if not company and key:
        company = await _db().companies.find_one({"$or": [{"key": key}, {"alias_keys": key}]}, {"_id": 0})
    if company:
        changes = {}
        if dom and dom not in (company.get("domains") or []):
            changes.setdefault("$addToSet", {})["domains"] = dom
        if name and name != company["name"] and key != company["key"]:
            changes.setdefault("$addToSet", {}).update({"aliases": name, "alias_keys": key})
        if hq and not (company.get("hq") or {}).get("country"):
            changes["$set"] = {"hq": {**(company.get("hq") or {}), **{k: v for k, v in hq.items() if v}}}
        if changes:
            await _db().companies.update_one({"id": company["id"]}, changes)
            companies_changed()
            company = await _db().companies.find_one({"id": company["id"]}, {"_id": 0})
            if "domains" in changes.get("$addToSet", {}):
                await link_by_domain(company, [dom])
        return company
    company = new_company_doc(name, key, dom, hq, source)
    await _db().companies.insert_one(dict(company))
    companies_changed()
    if dom:
        await link_by_domain(company)
    return company


async def add_size_candidates(company_id: str, candidates: List[dict]) -> None:
    """Record reported headcounts on an account; recompute decides which one it shows (see rm.size_view)."""
    cands = [c for c in candidates if c]
    if not cands:
        return
    doc = await _db().companies.find_one({"id": company_id}, {"_id": 0, "size_candidates": 1}) or {}
    await _db().companies.update_one({"id": company_id}, {"$set": {"size_candidates": rm.merge_candidates(doc.get("size_candidates"), cands)}})


SIZE_MIGRATION = "size_v2"


async def ensure_size_migration() -> Optional[dict]:
    """Once per database: re-key accounts so short names stop merging ('RS Group plc' was 'rs', the same key as any
    'RS Ltd'), keep every stored headcount as a candidate with its source (a person's edit stays verified), and send
    every automatic one back to be checked again. Returns counts the first time, None after that."""
    flags = await _db().settings.find_one({"key": "radar_migrations"}, {"_id": 0}) or {}
    if SIZE_MIGRATION in (flags.get("done") or []):
        return None
    counts = {"rekeyed": 0, "manual_sizes": 0, "sizes_to_recheck": 0}
    ops_ = []
    async for c in _db().companies.find({}, {"_id": 0, "id": 1, "name": 1, "key": 1, "aliases": 1, "alias_keys": 1, "employees": 1, "employees_source": 1,
                                             "size_candidates": 1, "history": 1}):
        sets: dict = {}
        key = rm.company_key(c.get("name") or "") or c.get("key")
        alias_keys = sorted({rm.company_key(a) for a in c.get("aliases") or [] if rm.company_key(a)} - {key})
        if key != c.get("key") or alias_keys != sorted(c.get("alias_keys") or []):
            sets.update({"key": key, "alias_keys": alias_keys})
            counts["rekeyed"] += 1
        if c.get("employees") and not c.get("employees_source"):
            by_hand = next((h for h in reversed(c.get("history") or []) if h.get("action") == "employees" and h.get("by") not in (None, "system")), None)
            if by_hand:
                sets["employees_source"] = {"via": "manual", "match": "manual", "confidence": "high", "by": by_hand["by"], "at": by_hand.get("at")}
                counts["manual_sizes"] += 1
            else:
                sets["size_candidates"] = rm.merge_candidates(c.get("size_candidates"), [
                    {"value": int(c["employees"]), "via": "unknown", "match": "unknown", "confidence": "low", "at": "2000-01-01T00:00:00+00:00"}])
                sets["firmo_checked_at"] = None
                counts["sizes_to_recheck"] += 1
        if sets:
            ops_.append(UpdateOne({"id": c["id"]}, {"$set": sets}))
    if ops_:
        await _db().companies.bulk_write(ops_, ordered=False)
        companies_changed()
    await _db().settings.update_one({"key": "radar_migrations"}, {"$addToSet": {"done": SIZE_MIGRATION}, "$set": {f"{SIZE_MIGRATION}_counts": counts, "updated_at": now_iso()}},
                                    upsert=True)
    await recompute_all()
    return counts


def new_company_doc(name: str, key: str, dom: Optional[str], hq: Optional[dict], source: str) -> dict:
    now = now_iso()
    return {
        "id": str(uuid.uuid4()), "name": name or dom or "Unknown", "key": key or (dom or str(uuid.uuid4())), "domains": [dom] if dom else [], "aliases": [], "alias_keys": [],
        "hq": {k: v for k, v in (hq or {}).items() if v}, "revenue_band": None, "employees": None, "industry": None, "is_customer": False, "excluded_reason": None,
        "owner": None, "owner_name": None, "owner_basis": None, "territory": None, "route_basis": None, "status": "new", "notes": "", "history": [],
        "strength": "Unrated", "score": 0, "surge": False, "signal_types": [], "signal_count": 0, "signals_30d": 0, "competitors": [], "competitor_keys": [],
        "countries": [], "states": [], "lead_ids": [], "research_id": None, "research_score": None, "research_verdict": None, "research_status": None,
        "source": source, "created_at": now, "updated_at": now,
    }


class Resolver:
    """Accounts loaded once and matched in memory exactly as get_or_create_company does (domain, then name
    or alias); new accounts and changes are written in bulk by `flush`. For imports and collector runs."""

    def __init__(self, known: list):
        self.existing = {c["id"] for c in known}
        self.by_domain: dict = {}
        self.by_key: dict = {}
        for c in known:
            for d in c.get("domains") or []:
                self.by_domain.setdefault(d, c)
            self.by_key.setdefault(c["key"], c)
            for a in c.get("alias_keys") or []:
                self.by_key.setdefault(a, c)
        self.created: list = []
        self.adds: dict = defaultdict(lambda: defaultdict(list))
        self.sets: dict = defaultdict(dict)
        self.linking: list = []

    @classmethod
    async def load(cls) -> "Resolver":
        # Only what resolving needs: history (up to 100 entries) and search_text (6 KB) per account are never read here.
        return cls(await _db().companies.find({}, {"_id": 0, "history": 0, "search_text": 0, "product_fit": 0, "data_quality": 0}).to_list(None))

    def resolve(self, name: str, domain: Optional[str] = None, source: str = "radar") -> dict:
        name = (name or "").strip()
        key = rm.company_key(name)
        dom = rm.domain_of(domain) if domain else None
        c = self.by_domain.get(dom) if dom else None
        if not c and key:
            c = self.by_key.get(key)
        if not c:
            c = new_company_doc(name, key, dom, None, source)
            self.created.append(c)
            self.by_key.setdefault(c["key"], c)
            if dom:
                self.by_domain[dom] = c
                self.linking.append((c, [dom]))
            return c
        if dom and dom not in (c.get("domains") or []):
            c.setdefault("domains", []).append(dom)
            self.by_domain[dom] = c
            self.linking.append((c, [dom]))
            if c["id"] in self.existing:
                self.adds[c["id"]]["domains"].append(dom)
        if name and name != c["name"] and key != c["key"]:
            for field, value in (("aliases", name), ("alias_keys", key)):
                if value not in (c.get(field) or []):
                    c.setdefault(field, []).append(value)
                    if c["id"] in self.existing:
                        self.adds[c["id"]][field].append(value)
            self.by_key.setdefault(key, c)
        return c

    def set(self, company: dict, change: dict) -> None:
        """Like an update_one $set: later changes win, and later lookups see them."""
        company.update(change)
        if change and company["id"] in self.existing:
            self.sets[company["id"]].update(change)

    async def flush(self) -> None:
        db = _db()
        if self.created:
            await db.companies.insert_many([dict(c) for c in self.created])
        changes = []
        for cid in set(self.adds) | set(self.sets):
            update = {}
            if self.sets.get(cid):
                update["$set"] = self.sets[cid]
            if self.adds.get(cid):
                update["$addToSet"] = {f: {"$each": v} for f, v in self.adds[cid].items()}
            changes.append(UpdateOne({"id": cid}, update))
        if changes:
            await db.companies.bulk_write(changes, ordered=False)
        if self.created or changes:
            companies_changed()
        if self.linking:
            await link_by_domain_many(self.linking)
        # Written: later resolves update these accounts instead of inserting them again, so flush can run after
        # every source of a collect run (a restart then loses one source's work, not the whole day's).
        self.existing.update(c["id"] for c in self.created)
        self.created, self.linking = [], []
        self.adds, self.sets = defaultdict(lambda: defaultdict(list)), defaultdict(dict)


async def save_signals(ops: list) -> int:
    """Bulk upsert of `_signal_op`s, in order; returns how many were new."""
    if not ops:
        return 0
    return (await _db().company_signals.bulk_write(ops, ordered=True)).upserted_count


def _history_op(company_id: str, by: str, action: str, detail: str = "") -> UpdateOne:
    return UpdateOne({"id": company_id}, {"$push": {"history": {"$each": [{"at": now_iso(), "by": by, "action": action, "detail": detail[:500]}], "$slice": -100}}})


def companies_changed() -> None:
    """Clear the Radar's cached account list after a write that changes what it shows."""
    cache.bump("radar_companies")


async def add_history(company_id: str, by: str, action: str, detail: str = "") -> None:
    await _db().companies.update_one({"id": company_id}, {"$push": {"history": {"$each": [{"at": now_iso(), "by": by, "action": action, "detail": detail[:500]}], "$slice": -100}}})


# --- Signals --------------------------------------------------------------------------

SIGNAL_FIELDS = ("type", "source", "source_ref", "evidence_url", "evidence_text", "title", "competitor_key", "competitor_product", "problem_term", "role_title",
                 "role_strength", "location", "state", "country", "zip", "posted_at", "person", "person_title", "action", "domain", "record_type", "record_value",
                 "buyer", "value", "public_sector", "meta")


def _signal_upsert(company: dict, sig: dict, run_id: Optional[str] = None) -> tuple:
    """(filter, update) that inserts a signal once and only refreshes `last_seen_at` on later sightings."""
    key = sig.get("dedupe_key") or rm.dedupe_key(sig.get("type"), sig.get("source"), sig.get("source_ref") or sig.get("evidence_url") or f"{company['key']}|{sig.get('title')}|{sig.get('posted_at')}")
    now = now_iso()
    fields = {k: sig.get(k) for k in SIGNAL_FIELDS if sig.get(k) is not None}
    if fields.get("country"):
        fields["country"] = rm.country_norm(fields["country"])
    return ({"dedupe_key": key},
            {"$set": {**fields, "company_id": company["id"], "last_seen_at": now},
             "$setOnInsert": {"id": str(uuid.uuid4()), "dedupe_key": key, "first_seen_at": sig.get("first_seen_at") or now, "created_at": now, "run_id": run_id}})


def _signal_op(company: dict, sig: dict, run_id: Optional[str] = None) -> UpdateOne:
    return UpdateOne(*_signal_upsert(company, sig, run_id), upsert=True)


async def upsert_signal(company: dict, sig: dict, run_id: Optional[str] = None) -> bool:
    """Insert a signal once; later sightings only refresh `last_seen_at`. Returns True when new."""
    res = await _db().company_signals.update_one(*_signal_upsert(company, sig, run_id), upsert=True)
    return res.upserted_id is not None


# --- Recompute --------------------------------------------------------------------------
# Production pays a round trip to Atlas (~0.3s) per database call, so a recompute loads what
# all its accounts need in a handful of queries and writes them back in one bulk call. One
# account or all of them go through the same path.

SEARCH_FIELDS = ("title", "role_title", "person", "person_title", "location", "state", "country", "competitor_product", "problem_term", "buyer", "domain")
RESEARCH_FIELDS = {"_id": 0, "id": 1, "company_id": 1, "status": 1, "score": 1, "verdict": 1, "created_at": 1}
LEAD_FIELDS = {"_id": 0, "id": 1, "score": 1, "product_scores": 1, "stage": 1, "email": 1, "owner": 1, "company_id": 1}
BATCH = 200


async def _context(terr: Optional[dict] = None, members: Optional[list] = None, settings: Optional[dict] = None, half_life: Optional[float] = None) -> tuple:
    """Territories, team, Radar settings and the score half-life, shared by every recompute and cached briefly."""
    async def produce():
        half = (await _db().settings.find_one({"key": "scoring"}, {"_id": 0}) or {}).get("half_life_days", scoring.DEFAULT_SETTINGS["half_life_days"])
        import data_quality as dq
        import crm
        return {"terr": await territories(), "members": await team_members(), "settings": await radar_settings(), "half": half, "acc": await dq.stats(),
                "crm": await crm.settings()}
    ctx = await cache.memo("radar_ctx", "ctx", 30, produce)
    return (terr or ctx["terr"], ctx["members"] if members is None else members, {**(settings or ctx["settings"]), "_acc": ctx.get("acc"), "_crm": ctx.get("crm") or {}},
            ctx["half"] if half_life is None else half_life)


def _website_intent(leads: list) -> Optional[dict]:
    if not leads:
        return None
    scores: dict = {}
    for l in leads:
        for k, v in (l.get("product_scores") or {}).items():
            scores[k] = scores.get(k, 0) + v
    return {"score": max((l.get("score") or 0) for l in leads), "product_scores": scores}


def _compute(company: dict, signals: list, research: Optional[dict], pending: bool, leads: list, terr: dict, members: list, settings: dict, half_life: float) -> dict:
    roll = rm.rollup(signals, half_life_days=half_life, weights=settings.get("weights") or None, website=_website_intent(leads), research=research)
    # When the account reached its current tier: the Priority service level (24 h to outreach) counts from here.
    since = company.get("strength_since") if roll.get("strength") == company.get("strength") and company.get("strength_since") else now_iso()
    update = {**roll, "strength_since": since, "countries": sorted({s["country"] for s in signals if s.get("country")}), "states": sorted({s["state"] for s in signals if s.get("state")}),
              **rm.size_view(company, settings.get("segments")),
              "lead_ids": sorted({l["id"] for l in leads} | set(company.get("lead_ids") or [])), "recomputed_at": now_iso(), "updated_at": now_iso()}
    if research:
        update.update({"research_id": research["id"], "research_score": research.get("score"), "research_verdict": research.get("verdict"), "research_status": research.get("status"), "research_at": research.get("created_at")})
    # Routing: HQ when known, else the majority of the signals' locations. A person's choice wins.
    r = rm.route_company(company["name"], signals, company.get("hq"), terr)
    update.update({"territory": r["territory"], "route_basis": r["basis"], "route_rep": r["rep"], "route_seat": r.get("seat")})
    crm_cfg = settings.get("_crm") or {}
    dp = company.get("crm") or {}  # the Digiprise record (crm.py), when the account is in Digiprise
    if company.get("owner_basis") != "manual":
        if dp.get("owner_email") and crm_cfg.get("owner_routing", True):
            # Digiprise is the system of record for who owns an account: an active owner there routes it here too.
            update.update({"owner": dp["owner_email"], "owner_name": dp.get("owner"), "owner_basis": "digiprise"})
        else:
            email = rep_email(r["rep"], terr, members)
            update.update({"owner": email, "owner_name": r["rep"], "owner_basis": r["basis"]})
    # Exclusions: existing customers and accounts already in a live deal never get automated outreach (EchoLocate G1).
    active = [l for l in leads if l.get("stage") in ("sal", "sql", "opportunity", "won")]
    reason = None
    cooling = None
    if dp.get("last_closed_on") and dp.get("last_closed_group") in ("lost", "no_opp") and crm_cfg.get("cooling_off_days"):
        try:
            age = (datetime.now(timezone.utc).date() - date.fromisoformat(dp["last_closed_on"])).days
        except ValueError:
            age = None
        if age is not None and 0 <= age < int(crm_cfg["cooling_off_days"]):
            cooling = f"Closed in Digiprise {age} days ago ({'lost' if dp['last_closed_group'] == 'lost' else 'no opportunity'}): cooling off"
    if dp.get("open_deal_count") and crm_cfg.get("exclude_open_deals", True):
        reason = (f"Open Digiprise deal: {dp.get('open_deal') or 'a deal'} ({dp.get('open_stage') or 'open'}"
                  f"{', ' + dp['open_owner'] if dp.get('open_owner') else ''})")
    elif company.get("is_customer") or (dp.get("customer") and crm_cfg.get("exclude_customers", True)):
        reason = "Existing customer" + (" in Digiprise" if dp.get("customer") else "")
    elif active:
        reason = f"Active deal in the lead pipeline ({active[0].get('stage', '').upper()})"
    elif cooling:
        reason = cooling
    elif not company.get("vendor_override") and rm.is_vendor(company.get("name"), company.get("domains") or (), settings.get("vendor_names") or ()):
        reason = VENDOR_REASON  # a competitor (or Solix itself): kept for competitive intel, never researched or contacted
    if company.get("manual_exclusion"):
        reason = company["manual_exclusion"]
    update["excluded_reason"] = reason
    status = company.get("status") or "new"
    derived = company.get("status_from_crm")
    if derived and derived == status:
        # The status came from Digiprise last time, not from a person: work it out again, so a loss that has aged
        # out (or a deal that reopened) no longer holds the account back.
        status = "new"
    if status in rm.SYSTEM_STATUSES:
        if reason:
            status = "excluded"
        elif research and research.get("status") == "approved" and rm.verdict_class(research) == "ready":
            status = "ready"
        elif pending:
            status = "researching"
        else:
            status = "new"
    rank = {s: i for i, s in enumerate(STATUS_ORDER)}
    for l in leads:  # downstream outcomes from the lead funnel move the account forward, never back
        target = LEAD_STAGE_TO_STATUS.get(l.get("stage"))
        if target in rank and rank[target] > rank.get(status, -1):
            status = target
    # Digiprise outcomes do the same, so the weekly learning (outbound.learn) counts real pipeline and wins.
    dp_target = "won" if dp.get("won_deal_count") else "opportunity" if dp.get("open_deal_count") else None
    from_crm = None
    if dp_target and rank[dp_target] > rank.get(status, -1):
        status = from_crm = dp_target
    elif (not dp_target and dp.get("last_closed_group") == "lost" and status in rm.SYSTEM_STATUSES and status != "excluded"
          and (dp.get("last_closed_on") or "") >= (datetime.now(timezone.utc) - timedelta(days=730)).date().isoformat()):
        status = from_crm = "lost"  # a loss in the last two years; older ones don't hold an account back
    update["status"] = status
    if from_crm or company.get("status_from_crm"):
        update["status_from_crm"] = from_crm
    # Data quality (data_quality.py): how likely each core fact is right, from its sources and their measured accuracy.
    import data_quality as dq
    q = dq.account_quality({**company, **update}, settings.get("_acc"), float(settings.get("accuracy_target") or dq.TARGET))
    update["data_quality"] = {k: q[k] for k in ("score", "verified", "core", "meets_target", "conflicting", "missing")}
    update["industry_slug"] = q["industry_slug"]
    if not (company.get("confirmed") or {}).get("industry") and q["fields"]["industry"]["value"]:
        update["industry"] = q["fields"]["industry"]["value"]
    # What to pitch, cross-sell and up-sell (product_fit.py), from the same evidence.
    import product_fit
    lead_products: dict = {}
    for l in leads:
        for slug, pts in (l.get("product_scores") or {}).items():
            lead_products[slug] = lead_products.get(slug, 0) + float(pts or 0)
    fit = product_fit.recommend({**company, **update}, signals, lead_products=lead_products, weights=settings.get("product_weights") or {})
    update["product_fit"] = fit["plays"][:4]
    update["pitch_product"] = fit["plays"][0]["product"] if fit["plays"] else None
    update["pitch_summary"] = fit["summary"]
    update["stamp"] = rm.freshness_stamp({**company, **update})
    words = {str(sig.get(k)).strip().lower() for sig in signals for k in SEARCH_FIELDS if sig.get(k)}
    update["search_text"] = " | ".join(sorted(words))[:6000]
    return update


async def _recompute_batch(ids: List[str], ctx: tuple) -> List[dict]:
    db = _db()
    terr, members, settings, half_life = ctx
    companies = await db.companies.find({"id": {"$in": ids}}, {"_id": 0}).to_list(None)
    if not companies:
        return []
    ids = [c["id"] for c in companies]
    with_leads = {c["id"]: c for c in companies if c.get("lead_ids") or c.get("domains")}
    listed: dict = defaultdict(set)
    for cid, c in with_leads.items():
        for lid in c.get("lead_ids") or []:
            listed[lid].add(cid)
    q = {"$or": [{"company_id": {"$in": list(with_leads)}}] + ([{"id": {"$in": list(listed)}}] if listed else [])}
    sig_rows, research_rows, lead_rows, people, enrollment_rows, reply_rows = await asyncio.gather(
        db.company_signals.find({"company_id": {"$in": ids}}, {"_id": 0, "raw": 0}).to_list(None),
        db.radar_research.find({"company_id": {"$in": ids}, "status": {"$in": ["approved", "draft", "queued", "running"]}}, RESEARCH_FIELDS).to_list(None),
        db.leads.find(q, LEAD_FIELDS).to_list(None) if with_leads else _nothing(),
        db.contacts.find({"company_id": {"$in": ids}}, {"_id": 0, "id": 1, "company_id": 1, "email": 1, "email_status": 1, "suppressed": 1, "title": 1}).to_list(None),
        db.enrollments.find({"company_id": {"$in": ids}}, {"_id": 0, "company_id": 1}).to_list(None),
        db.reply_log.find({"company_id": {"$in": ids}}, {"_id": 0, "company_id": 1, "contact_id": 1, "label": 1, "received_at": 1}).to_list(None))
    signals: dict = defaultdict(list)
    for sig in sig_rows:
        signals[sig["company_id"]].append(sig)
    latest: dict = {}
    pending: set = set()
    for r in research_rows:
        if r["status"] in ("queued", "running", "draft"):
            pending.add(r["company_id"])
        cur = latest.get(r["company_id"])
        if r["status"] in ("approved", "draft") and (cur is None or str(r.get("created_at") or "") > str(cur.get("created_at") or "")):
            latest[r["company_id"]] = r
    # Website leads: those pointing at the account or listed on it (only for accounts that can have any).
    leads: dict = defaultdict(list)
    for lead in lead_rows:
        for cid in ({lead.get("company_id")} & set(with_leads)) | listed.get(lead["id"], set()):
            if len(leads[cid]) < 200:
                leads[cid].append(lead)
    reachable: dict = defaultdict(int)
    for p in people:
        if p.get("email") and not p.get("suppressed") and p.get("email_status") != "invalid":
            reachable[p["company_id"]] += 1
    enrolled = {e["company_id"] for e in enrollment_rows}
    contacts_by: dict = defaultdict(list)
    for p in people:
        contacts_by[p["company_id"]].append(p)
    replies_by: dict = defaultdict(list)
    for rr in reply_rows:
        replies_by[rr["company_id"]].append(rr)
    import account_intel
    refresh = int(settings.get("refresh_days") or 30)
    out, writes, owner_moves = [], [], []
    import ops
    import people
    for c in companies:
        await ops.breathe()
        update = _compute(c, signals[c["id"]], latest.get(c["id"]), c["id"] in pending, leads[c["id"]], terr, members, settings, half_life)
        update["next_action"] = rm.next_action({**c, **update}, reachable=reachable[c["id"]], enrolled=c["id"] in enrolled, research=latest.get(c["id"]),
                                               signals=signals[c["id"]], refresh_days=refresh)
        # Buying stage and committee (account_intel.py); a stage change is dated and kept in history.
        merged = {**c, **update}
        j = account_intel.stage_of(merged, signals[c["id"]], leads[c["id"]], replies_by[c["id"]])
        prev = (c.get("journey") or {}).get("stage")
        j["since"] = (c.get("journey") or {}).get("since") if prev == j["stage"] else now_iso()
        update["journey"] = j
        update["committee"] = account_intel.committee(merged, contacts_by[c["id"]], replies_by[c["id"]])
        push = {}
        if prev and prev != j["stage"]:
            push = {"$push": {"history": {"$each": [{"at": now_iso(), "by": "system", "action": "stage",
                                                      "detail": f"Buying stage: {account_intel.STAGE_LABELS.get(prev, prev)} → {j['label']}"}], "$slice": -100}},
                    }
            update["journey_moves"] = ((c.get("journey_moves") or []) + [{"from": prev, "to": j["stage"], "at": now_iso()}])[-20:]
        writes.append(UpdateOne({"id": c["id"]}, {"$set": update, **push}))
        if "owner" in update and (update["owner"] or None) != (c.get("owner") or None):
            owner_moves.append(people.history_row("company", c, c.get("owner"), c.get("owner_name"), update["owner"], update.get("owner_name"),
                                                  f"routing ({update.get('owner_basis') or 'unrouted'})", "radar"))
        out.append({**c, **update})
    await db.companies.bulk_write(writes, ordered=False)
    await people.record_history(owner_moves)
    cache.bump("radar_companies")
    await _sync_lead_owners(out, leads)
    return out


async def _nothing() -> list:
    return []


async def _sync_lead_owners(companies: List[dict], leads: dict) -> None:
    """The account owner works its unowned website leads; a lead someone else owns is flagged, never moved."""
    import people
    writes, conflicts, lead_moves = [], {}, {}
    for company in companies:
        owner, mine = company.get("owner"), leads.get(company["id"]) or []
        if not owner or not mine:
            continue
        unowned = [l["id"] for l in mine if not l.get("owner")]
        if unowned:
            for l in mine:
                if not l.get("owner"):
                    lead_moves.setdefault(l["id"], people.history_row("lead", l, None, None, owner, company.get("owner_name"),
                                                                      f"owner of {company['name']} in the Radar", "radar"))
            entry = {"at": now_iso(), "by": "radar", "action": "owner", "detail": f"Owner → {owner} (owner of {company['name']} in the Radar)"}
            writes.append(UpdateMany({"id": {"$in": unowned}, "owner": {"$in": [None, ""]}}, {"$set": {"owner": owner}, "$push": {"history": {"$each": [entry], "$slice": -50}}}))
        for l in mine:
            if l.get("owner") and l["owner"] != owner and l.get("stage") not in ("lost", "disqualified"):
                conflicts[f"conflict:{l['id']}:{l['owner']}:{owner}"] = f"{l.get('email')} is owned by {l['owner']}, but its account {company['name']} belongs to {owner}. Agree who works it."
    if writes:
        await _db().leads.bulk_write(writes, ordered=False)
        await people.record_history(lead_moves.values())
    if conflicts:  # each conflict is posted once
        known = {d["key"] async for d in _db().ops_outbox.find({"key": {"$in": list(conflicts)}}, {"_id": 0, "key": 1})}
        for key, text in conflicts.items():
            if key not in known:
                await ops.notify("conflicts", text, event="owner_conflict", key=key)


async def recompute(company_id: str, *, terr: Optional[dict] = None, members: Optional[list] = None, settings: Optional[dict] = None, half_life: Optional[float] = None) -> Optional[dict]:
    out = await _recompute_batch([company_id], await _context(terr, members, settings, half_life))
    return out[0] if out else None


async def recompute_many(ids: Iterable[str]) -> int:
    ctx = await _context()
    ids = sorted(set(ids))
    n = 0
    for i in range(0, len(ids), BATCH):
        n += len(await _recompute_batch(ids[i:i + BATCH], ctx))
    return n


async def recompute_all() -> int:
    ids = [c["id"] async for c in _db().companies.find({}, {"_id": 0, "id": 1})]
    return await recompute_many(ids)


# --- Rep scorecard ------------------------------------------------------------------------

FUNNEL = {"contacted": {"contacted", "replied", "meeting_booked", "opportunity", "won"}, "replied": {"replied", "meeting_booked", "opportunity", "won"},
          "meetings": {"meeting_booked", "opportunity", "won"}, "won": {"won"}}


async def rep_scorecard(days: int = 30) -> list:
    """Per rep: their accounts, what's hot, what's waiting on them, how far accounts got, and outbound activity."""
    db = _db()
    now = datetime.now(timezone.utc)
    since, week = (now - timedelta(days=days)).isoformat(), (now - timedelta(days=7)).isoformat()

    def blank(name: str, email: Optional[str]) -> dict:
        return {"rep": name, "owner": email, "patch": rm.REP_PATCH.get(name), "accounts": 0, "strong": 0, "surging": 0, "ready": 0, "new_7d": 0, "to_do": 0,
                "website_leads": 0, **{k: 0 for k in FUNNEL}, "sends": 0, "positive_replies": 0}
    team, companies, sends, replies = await asyncio.gather(
        sales_team(),
        db.companies.find({"signal_count": {"$gt": 0}}, {"_id": 0, "id": 1, "owner": 1, "owner_name": 1, "strength": 1, "surge": 1, "status": 1,
                                                        "next_action": 1, "first_seen_at": 1, "lead_ids": 1}).to_list(None),
        db.sends.find({"sent_at": {"$gte": since}}, {"_id": 0, "company_id": 1}).to_list(None),
        db.reply_log.find({"received_at": {"$gte": since}, "label": {"$in": ["interested", "meeting"]}}, {"_id": 0, "company_id": 1}).to_list(None))
    rows = {m["email"]: blank(m["name"], m["email"]) for m in team}
    owner_of = {}
    for c in companies:
        key = c.get("owner") or "unassigned"
        owner_of[c["id"]] = key
        r = rows.setdefault(key, blank("Unassigned" if key == "unassigned" else c.get("owner_name") or key, c.get("owner")))
        r["accounts"] += 1
        r["strong"] += c.get("strength") == "Strong"
        r["surging"] += bool(c.get("surge"))
        r["ready"] += c.get("status") == "ready"
        r["new_7d"] += str(c.get("first_seen_at") or "") >= week
        r["to_do"] += bool(c.get("next_action"))
        r["website_leads"] += len(c.get("lead_ids") or [])
        for k, statuses in FUNNEL.items():
            r[k] += c.get("status") in statuses
    for x in sends:
        if owner_of.get(x.get("company_id")) in rows:
            rows[owner_of[x["company_id"]]]["sends"] += 1
    for x in replies:
        if owner_of.get(x.get("company_id")) in rows:
            rows[owner_of[x["company_id"]]]["positive_replies"] += 1
    return sorted(rows.values(), key=lambda r: (r["owner"] is None, -r["accounts"]))


# --- People edits --------------------------------------------------------------------------

async def patch_company(company: dict, body: dict, user: dict) -> dict:
    sets, notes = {}, []
    if "owner" in body and body["owner"] is not None:
        owner = (body["owner"] or "").strip().lower() or None
        if owner != company.get("owner"):
            members = (await _context())[1]
            sets.update({"owner": owner, "owner_name": next((m["name"] for m in members if m["email"] == owner), owner), "owner_basis": "manual" if owner else None})
            notes.append(("owner", f"Owner → {owner or 'unassigned'}"))
    if body.get("status") and body["status"] != company.get("status"):
        if body["status"] not in rm.STATUSES:
            raise ValueError("Unknown status")
        sets.update({"status": body["status"], "status_from_crm": None})  # a person's status is theirs, never re-derived
        notes.append(("status", f"Status → {rm.STATUS_LABELS[body['status']]}" + (f" ({body['reason']})" if body.get("reason") else "")))
    if body.get("notes") is not None and body["notes"] != company.get("notes"):
        sets["notes"] = body["notes"][:5000]
        notes.append(("notes", "Notes updated"))
    if body.get("products_owned") is not None:
        import product_fit
        owned = sorted({p for p in body["products_owned"] if p in product_fit.PRODUCTS})
        if owned != sorted(company.get("products_owned") or []):
            sets["products_owned"] = owned
            notes.append(("products", "Products owned → " + (", ".join(product_fit.label(p) for p in owned) or "none")))
    for k in ("is_customer", "revenue_band", "industry"):
        if k in body and body[k] is not None and body[k] != company.get(k):
            sets[k] = body[k]
            notes.append((k, f"{k.replace('_', ' ').capitalize()} → {body[k]}"))
    if "employees" in body and body["employees"] is not None:
        # A person's headcount is the verified one and no lookup ever replaces it; 0 hands it back to the lookups.
        if body["employees"] > 0:
            sets.update({"employees": body["employees"], "employees_source": {"via": "manual", "match": "manual", "confidence": "high", "by": user.get("email"), "at": now_iso()}})
            notes.append(("employees", f"Employees → {body['employees']:,} (entered by hand)"))
        elif (company.get("employees_source") or {}).get("match") == "manual":
            sets.update({"employees": None, "employees_source": None, "firmo_checked_at": None})
            notes.append(("employees", "Employees cleared: will be looked up again"))
    if body.get("hq") is not None:
        sets["hq"] = {k: v for k, v in body["hq"].items() if k in ("country", "state", "zip", "location") and v}
        notes.append(("hq", "Headquarters updated"))
    if body.get("domains") is not None:
        sets["domains"] = sorted({d for d in (rm.domain_of(x) for x in body["domains"]) if d})
        notes.append(("domains", "Domains → " + ", ".join(sets["domains"])))
    if "manual_exclusion" in body:
        sets["manual_exclusion"] = (body["manual_exclusion"] or "").strip() or None
        notes.append(("exclusion", f"Excluded: {sets['manual_exclusion']}" if sets["manual_exclusion"] else "Exclusion removed"))
    if body.get("vendor_override") is not None:
        sets["vendor_override"] = bool(body["vendor_override"])
        notes.append(("vendor", "Treated as a prospect although it's a competitor" if sets["vendor_override"] else "Competitor: not a prospect"))
    if not sets:
        return company
    sets.update(await _confirm_edits(company, sets, user))
    sets["updated_at"] = now_iso()
    await _db().companies.update_one({"id": company["id"]}, {"$set": sets})
    if "owner" in sets:
        import people
        await people.record_history([people.history_row("company", company, company.get("owner"), company.get("owner_name"), sets["owner"], sets.get("owner_name"),
                                                         "changed by hand", user.get("email", "system"))])
        if sets["owner"]:
            try:  # the linked CRM account's owner follows, and Digiprise hears of it (two_way mode; crm_push.py)
                import crm_push
                await crm_push.account_owner(company, sets["owner"], user.get("email", "system"))
            except Exception:  # noqa: BLE001 - the Radar edit stands either way
                logging.getLogger("solix.radar").exception("Digiprise owner push failed")
    if notes:
        entries = [{"at": now_iso(), "by": user.get("email", "system"), "action": action, "detail": detail[:500]} for action, detail in notes]
        await _db().companies.update_one({"id": company["id"]}, {"$push": {"history": {"$each": entries, "$slice": -100}}})
    if sets.get("domains"):
        await link_by_domain({**company, **sets})
    return await recompute(company["id"])


async def _confirm_edits(company: dict, sets: dict, user: dict) -> dict:
    """A person typing a fact is the truth for it: score the sources that reported it and keep it as confirmed."""
    import data_quality as dq
    by = user.get("email", "system")
    edits = {}
    hq_before = rm.country_norm((company.get("hq") or {}).get("country")) if (company.get("hq") or {}).get("country") else None
    # Only values a person actually changed are checks; re-saving the prefilled form confirms nothing.
    if sets.get("industry") and sets["industry"] != company.get("industry"):
        edits["industry"] = sets["industry"]
    if sets.get("revenue_band") and sets["revenue_band"] != company.get("revenue_band"):
        edits["revenue"] = sets["revenue_band"]
    if (sets.get("hq") or {}).get("country") and rm.country_norm(sets["hq"]["country"]) != hq_before:
        edits["country"] = rm.country_norm(sets["hq"]["country"])
    if sets.get("domains") and sets["domains"][0] != (company.get("domains") or [None])[0]:
        edits["domain"] = sets["domains"][0]
    if sets.get("employees") and sets["employees"] != company.get("employees"):
        edits["employees"] = sets["employees"]
    out = {}
    for field, value in edits.items():
        await dq.record_check(company, field, value, by=by, how="person_correct")
        if field != "employees":  # headcount keeps its own manual source (employees_source)
            out[f"confirmed.{field}"] = {"value": value, "by": by, "at": now_iso()}
    return out


async def confirm_fields(company: dict, fields: List[str], user: dict, *, audit: bool = False) -> dict:
    """A person checked the shown values and they're right: they become verified and every source is scored."""
    import data_quality as dq
    q = dq.account_quality(company, await dq.stats())
    sets, done = {}, []
    by = user.get("email", "system")
    for f in fields:
        v = q["fields"].get(f)
        if not v or v["value"] in (None, ""):
            continue
        await dq.record_check(company, f, v["value"], by=by, how="audit" if audit else "person_confirm")
        if f == "employees":
            sets.update({"employees": int(v["value"]), "employees_source": {"via": "manual", "match": "manual", "confidence": "high", "by": by, "at": now_iso(),
                                                                           "confirmed_from": v["sources"]}})
        else:
            sets[f"confirmed.{f}"] = {"value": v["value"], "by": by, "at": now_iso()}
        done.append(f)
    if sets:
        await _db().companies.update_one({"id": company["id"]}, {"$set": sets})
        await add_history(company["id"], by, "confirmed", "Confirmed " + ", ".join(dq.FIELDS[f] for f in done))
    return await recompute(company["id"]) or company


# --- Leads <-> companies ---------------------------------------------------------------------

async def link_lead(lead: dict) -> Optional[str]:
    """Attach an inbound lead to its company by business email domain (or exact company name)."""
    if not lead or not lead.get("email"):
        return None
    dom = rm.domain_of(lead["email"])
    company = None
    if dom and dom not in scoring.FREE_EMAIL_DOMAINS:
        company = await _db().companies.find_one({"domains": dom}, {"_id": 0, "id": 1})
    if not company and lead.get("company"):
        key = rm.company_key(lead["company"])
        company = await _db().companies.find_one({"$or": [{"key": key}, {"alias_keys": key}]}, {"_id": 0, "id": 1}) if key else None
    if not company:  # the same person may already be an outbound contact on an account
        contact = await _db().contacts.find_one({"email": lead["email"].lower(), "company_id": {"$ne": None}}, {"_id": 0, "company_id": 1})
        company = {"id": contact["company_id"]} if contact else None
    if not company:
        return None
    if lead.get("company_id") != company["id"]:
        await _db().leads.update_one({"id": lead["id"]}, {"$set": {"company_id": company["id"]}})
        await _db().companies.update_one({"id": company["id"]}, {"$addToSet": {"lead_ids": lead["id"]}})
        await add_history(company["id"], "system", "lead", f"Website lead linked: {lead['email']}")
    await recompute(company["id"])
    return company["id"]


async def link_by_domain(company: dict, domains: Optional[List[str]] = None) -> int:
    """Attach website leads and outbound contacts that arrived before this account (or this domain) was known."""
    return await link_by_domain_many([(company, domains or company.get("domains") or [])])


async def link_by_domain_many(pairs: List[tuple]) -> int:
    """The same for many accounts at once: one query for the leads, one for the contacts, bulk writes."""
    owner_of: dict = {}
    for company, domains in pairs:
        for dom in domains:
            if dom and dom not in scoring.FREE_EMAIL_DOMAINS:
                owner_of.setdefault(dom.lower(), company)
    if not owner_of:
        return 0
    by_company: dict = defaultdict(list)
    contact_ops = []
    doms = sorted(owner_of)
    for i in range(0, len(doms), 300):  # MongoDB caps a pattern's length
        rx = {"$regex": "@(" + "|".join(re.escape(d) for d in doms[i:i + 300]) + ")$", "$options": "i"}
        async for lead in _db().leads.find({"email": rx, "company_id": None}, {"_id": 0, "id": 1, "email": 1}):
            company = owner_of.get(rm.domain_of(lead["email"]) or "")
            if company:
                by_company[company["id"]].append(lead["id"])
        async for c in _db().contacts.find({"email": rx, "company_id": None}, {"_id": 0, "id": 1, "email": 1}):
            company = owner_of.get(rm.domain_of(c["email"]) or "")
            if company:
                contact_ops.append(UpdateOne({"id": c["id"]}, {"$set": {"company_id": company["id"], "company": company.get("name")}}))
    lead_ops, company_ops = [], []
    for cid, ids in by_company.items():
        lead_ops.append(UpdateMany({"id": {"$in": ids}}, {"$set": {"company_id": cid}}))
        company_ops.append(UpdateOne({"id": cid}, {"$addToSet": {"lead_ids": {"$each": ids}}}))
        company_ops.append(_history_op(cid, "system", "lead", f"{len(ids)} earlier website lead(s) linked by email domain"))
    if lead_ops:
        await _db().leads.bulk_write(lead_ops, ordered=False)
        await _db().companies.bulk_write(company_ops, ordered=True)
        companies_changed()
    if contact_ops:
        await _db().contacts.bulk_write(contact_ops, ordered=False)
    return sum(len(v) for v in by_company.values())


async def on_lead_changed(lead: dict) -> None:
    if lead.get("company_id"):
        await recompute(lead["company_id"])


# --- Seen state -------------------------------------------------------------------------------

async def seen_map(user_id: str) -> dict:
    return {d["company_id"]: d.get("stamp") async for d in _db().radar_seen.find({"user_id": user_id}, {"_id": 0, "company_id": 1, "stamp": 1})}


def freshness(company: dict, seen: dict) -> str:
    if company["id"] not in seen:
        return "new"
    return "seen" if seen[company["id"]] == company.get("stamp") else "updated"


async def mark_seen(user_id: str, company_ids: Optional[List[str]] = None) -> int:
    q = {"id": {"$in": company_ids}} if company_ids else {}
    rows = await _db().companies.find(q, {"_id": 0, "id": 1, "stamp": 1}).to_list(None)
    if rows:
        now = now_iso()
        await _db().radar_seen.bulk_write([UpdateOne({"user_id": user_id, "company_id": c["id"]}, {"$set": {"stamp": c.get("stamp"), "seen_at": now}}, upsert=True)
                                           for c in rows], ordered=False)
    return len(rows)


# --- Import from the original Leads Radar ------------------------------------------------------

def parse_radar_payload(raw: bytes) -> dict:
    """Accepts radar.html (the page with its embedded JSON) or the bare JSON contract."""
    text = raw.decode("utf-8", "replace")
    m = re.search(r'<script[^>]*id="radar-data"[^>]*>(.*?)</script>', text, re.S)
    data = json.loads(m.group(1) if m else text)
    if not isinstance(data, dict) or not any(k in data for k in ("jobs", "research", "accounts")):
        raise ValueError("This doesn't look like Leads Radar data (expected jobs, research or accounts).")
    return data


def _competitor_key_for(product: str) -> Optional[str]:
    hits = rm.find_competitors(product or "")
    if hits:
        return hits[0]["key"]
    p = (product or "").lower()
    for c in rm.COMPETITORS:
        if c["product"].lower() in p or p in c["product"].lower():
            return c["key"]
    return None


async def import_radar(data: dict, by: str) -> dict:
    """Load a Leads Radar export: postings, problems, LinkedIn, DNS, deep dives and the human columns.
    Rows are resolved in memory and written in bulk, so an import costs a few dozen round trips, not thousands."""
    db = _db()
    terr, members, _, _ = await _context()
    counts = {"companies": 0, "signals_new": 0, "signals_seen": 0, "research": 0, "contacts": 0, "owners": 0, "statuses": 0}
    touched: set = set()

    resolver = await Resolver.load()

    def resolve(name: str, domain: Optional[str] = None) -> dict:
        return resolver.resolve(name, domain, "leads_radar")

    def human(company: dict, row: dict) -> None:
        owner = (row.get("Owner") or "").strip()
        status = rm.legacy_status(row.get("Status"))
        change = {}
        if owner and not company.get("owner_basis") == "manual":
            email = owner.lower() if "@" in owner else rep_email(owner, terr, members)
            change.update({"owner": email or None, "owner_name": owner, "owner_basis": "manual"})
            counts["owners"] += 1
        if status != "new" and company.get("status") in rm.SYSTEM_STATUSES:
            change["status"] = status
            counts["statuses"] += 1
        if row.get("Notes"):
            change["notes"] = str(row["Notes"])[:5000]
        resolver.set(company, change)

    signal_ops: list = []
    for kind in ("jobs", "problems"):
        for row in data.get(kind) or []:
            if not row.get("Company"):
                continue
            company = resolve(row["Company"])
            product = str(row.get("Competitor Product") or "")
            is_problem = kind == "problems" or product.startswith("Problem:")
            signal_ops.append(_signal_op(company, {
                "type": "problem_job" if is_problem else "competitor_job", "source": "leads_radar", "source_ref": row.get("Posting URL") or None,
                "evidence_url": row.get("Posting URL"), "evidence_text": row.get("Matching Sentence"), "title": row.get("Job Title"), "role_title": row.get("Job Title"),
                "role_strength": row.get("Lead Strength") if row.get("Lead Strength") in rm.STRENGTHS else rm.role_strength(row.get("Job Title") or ""),
                "competitor_key": None if is_problem else _competitor_key_for(product), "competitor_product": None if is_problem else product,
                "problem_term": product.replace("Problem: ", "") if is_problem else None, "location": row.get("Location"), "state": row.get("State"),
                "country": row.get("Country"), "posted_at": row.get("Date"), "first_seen_at": row.get("First Seen") or row.get("Date Found") or row.get("Date"),
            }))
            human(company, row)
            touched.add(company["id"])
    for row in data.get("linkedin") or []:
        if not row.get("Company"):
            continue
        company = resolve(row["Company"])
        signal_ops.append(_signal_op(company, {"type": "linkedin", "source": "leads_radar", "source_ref": row.get("Evidence URL") or row.get("Post URL") or f"{row.get('Person')}|{row.get('Date')}",
                                               "evidence_url": row.get("Evidence URL") or row.get("Post URL"), "person": row.get("Person"), "person_title": row.get("Title"), "role_title": row.get("Title"),
                                               "role_strength": rm.role_strength(row.get("Title") or ""), "action": row.get("Action"), "competitor_key": _competitor_key_for(row.get("Competitor") or ""),
                                               "competitor_product": row.get("Competitor"), "country": row.get("Country"), "posted_at": row.get("Date")}))
        human(company, row)
        touched.add(company["id"])
    for row in data.get("dns") or []:
        if not row.get("Company"):
            continue
        company = resolve(row["Company"], row.get("Domain"))
        signal_ops.append(_signal_op(company, {"type": "dns", "source": "leads_radar", "source_ref": f"{row.get('Domain')}|{row.get('Record Type')}|{row.get('Record Value')}",
                                               "evidence_url": row.get("Evidence URL"), "domain": row.get("Domain"), "record_type": row.get("Record Type"), "record_value": row.get("Record Value"),
                                               "competitor_key": _competitor_key_for(row.get("Competitor Fingerprint") or ""), "competitor_product": row.get("Competitor Fingerprint"), "posted_at": row.get("Date")}))
        human(company, row)
        touched.add(company["id"])
    for row in data.get("accounts") or []:
        if row.get("Company"):
            touched.add(resolve(row["Company"])["id"])

    seen_research = {(r["company_id"], r.get("created_at")) async for r in db.radar_research.find({"source": "leads_radar"}, {"_id": 0, "company_id": 1, "created_at": 1})}
    seen_people = {(c.get("company_id"), c.get("name")) async for c in db.contacts.find({}, {"_id": 0, "company_id": 1, "name": 1})}
    research_docs, contact_docs = [], []
    for r in data.get("research") or []:
        if not r.get("Company"):
            continue
        company = resolve(r["Company"])
        if (company["id"], r.get("Date")) not in seen_research:
            ft = r.get("First Touch") or {}
            doc = {
                "id": str(uuid.uuid4()), "company_id": company["id"], "company": company["name"], "version": 1, "source": "leads_radar", "status": "approved",
                "score": r.get("Score"), "verdict": r.get("Verdict"), "headline": r.get("Headline"), "summary": r.get("Summary"), "trigger": r.get("Trigger"),
                "evidence": [{"n": i + 1, "title": e.get("Title"), "url": e.get("URL"), "date": e.get("Date")} for i, e in enumerate(r.get("Evidence") or [])],
                "why_solix_wins": r.get("Why Solix Wins"), "contacts": [{"name": c.get("Name"), "title": c.get("Title"), "linkedin_url": c.get("LinkedIn URL") or None} for c in r.get("Contacts") or []],
                "first_touch": {"subject": ft.get("Subject"), "body": ft.get("Body")}, "gaps": r.get("Gaps"), "provider": "leads_radar", "model": "leads_radar",
                "reviewed_by": f"imported by {by}", "reviewed_at": now_iso(), "created_at": r.get("Date") or now_iso(), "checks": [],
            }
            research_docs.append(doc)
            seen_research.add((company["id"], r.get("Date")))
            for c in doc["contacts"]:
                if c.get("name") and (company["id"], c["name"]) not in seen_people:
                    from outbound import new_contact_doc
                    contact_docs.append(new_contact_doc({"company_id": company["id"], "name": c["name"], "title": c.get("title"), "linkedin_url": c.get("linkedin_url"),
                                                         "source": "research", "source_url": (doc["evidence"][0]["url"] if doc["evidence"] else None)}, company))
                    seen_people.add((company["id"], c["name"]))
        touched.add(company["id"])

    # Writes: accounts (new, changed, linked), signals, deep dives and their people, then the recompute.
    await resolver.flush()
    if signal_ops:
        counts["signals_new"] = await save_signals(signal_ops)
        counts["signals_seen"] = len(signal_ops) - counts["signals_new"]
    if research_docs:
        await db.radar_research.insert_many([dict(d) for d in research_docs])
        counts["research"] = len(research_docs)
    if contact_docs:
        await db.contacts.insert_many([dict(d) for d in contact_docs])
        counts["contacts"] = len(contact_docs)
    await recompute_many(touched)
    if touched:
        await db.companies.bulk_write([_history_op(cid, by, "import", "Imported from Leads Radar") for cid in touched], ordered=False)
    counts["companies"] = len(resolver.created)
    counts["touched"] = len(touched)
    return counts


# --- Legacy export (the radar.html JSON contract) -------------------------------------------

def _legacy_strength(s: Optional[str]) -> str:
    return s if s in rm.STRENGTHS else "Unrated"


async def legacy_export(owner: Optional[str] = None) -> dict:
    q = {"owner": owner} if owner else {}
    companies = {c["id"]: c async for c in _db().companies.find(q, {"_id": 0, "history": 0})}
    out = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "accounts": [], "jobs": [], "problems": [], "linkedin": [], "dns": [], "research": []}
    for c in companies.values():
        out["accounts"].append({"Company": c["name"], "Lead Strength": _legacy_strength(c.get("strength"))})
    status_label = lambda c: rm.STATUS_LABELS.get(c.get("status"), "New")  # noqa: E731
    async for s in _db().company_signals.find({"company_id": {"$in": list(companies)}}, {"_id": 0}):
        c = companies[s["company_id"]]
        base = {"Company": c["name"], "Owner": c.get("owner_name") or "", "Status": status_label(c), "Date": str(s.get("posted_at") or s.get("first_seen_at") or "")[:10],
                "First Seen": str(s.get("first_seen_at") or "")[:10]}
        if s["type"] in ("competitor_job", "problem_job"):
            row = {**base, "Account Strength": _legacy_strength(c.get("strength")), "Lead Strength": _legacy_strength(s.get("role_strength")),
                   "Competitor Product": s.get("competitor_product") or (f"Problem: {s.get('problem_term')}" if s["type"] == "problem_job" else ""), "Job Title": s.get("role_title") or s.get("title") or "",
                   "Location": s.get("location") or "", "State": s.get("state") or "", "Country": s.get("country") or "", "Posting URL": s.get("evidence_url") or "", "Matching Sentence": s.get("evidence_text") or ""}
            out["jobs" if s["type"] == "competitor_job" else "problems"].append(row)
        elif s["type"] == "linkedin":
            out["linkedin"].append({**base, "Person": s.get("person") or "", "Title": s.get("person_title") or "", "Action": s.get("action") or "", "Competitor": s.get("competitor_product") or "",
                                    "Country": s.get("country") or "", "Evidence URL": s.get("evidence_url") or ""})
        elif s["type"] in ("dns", "cert"):
            out["dns"].append({**base, "Domain": s.get("domain") or "", "Record Type": s.get("record_type") or "", "Record Value": s.get("record_value") or "",
                               "Competitor Fingerprint": s.get("competitor_product") or "", "Evidence URL": s.get("evidence_url") or ""})
    async for r in _db().radar_research.find({"company_id": {"$in": list(companies)}, "status": "approved"}, {"_id": 0}).sort("created_at", -1):
        if any(x["Company"] == companies[r["company_id"]]["name"] for x in out["research"]):
            continue
        out["research"].append({
            "Company": companies[r["company_id"]]["name"], "Score": r.get("score"), "Verdict": r.get("verdict"), "Date": str(r.get("created_at") or "")[:10], "Headline": r.get("headline"),
            "Summary": r.get("summary"), "Trigger": r.get("trigger"), "Evidence": [{"Title": e.get("title"), "URL": e.get("url"), "Date": e.get("date")} for e in r.get("evidence") or []],
            "Why Solix Wins": r.get("why_solix_wins"), "Contacts": [{"Name": c.get("name"), "Title": c.get("title"), "LinkedIn URL": c.get("linkedin_url") or ""} for c in r.get("contacts") or []],
            "First Touch": {"Subject": (r.get("first_touch") or {}).get("subject"), "Body": (r.get("first_touch") or {}).get("body")}, "Gaps": r.get("gaps"), "Brief Path": "",
        })
    return out
