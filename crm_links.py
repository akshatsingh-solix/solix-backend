"""MarkHub CRM: identity and links between deals, accounts, contacts and companies (build spec §1-§2).

Identity
  * Every record keeps its MarkHub `id` forever. A Digiprise ID lives in `crm_external_ids` {obj, system, external_id,
    markhub_id, claimed_at, claimed_by}, unique per (obj, system, external_id).
  * `Resolver` is the one way CSV import, API pull and webhook (crm.ingest) find the record a source row belongs to:
    1. its external ID; 2. else exactly one confident fingerprint candidate, which is claimed (the ID is written onto
    it and logged); 3. else a new record. Fuzzy keys (`fingerprints`) only find candidates; they are never identity.

Hierarchy
  Company (`crm_organizations`, optional) -> Account (`crm_companies`, one Digiprise company: a legal entity or
  geography) -> Contacts and Deals.

Links (`crm_links`)
  {id, kind: deal_account|deal_contact|contact_account|account_org, from:{obj,id}, to:{obj,id}, role, primary, origin:
  digiprise|manual|auto, confidence, evidence, pinned, status: active|suggested|rejected, created_by, at}.
  Precedence: pinned manual > Digiprise association > unpinned manual > auto (>= 0.9). Anything less certain is
  `suggested` and waits in the Needs linking queue. `link_all` (run by crm.relink) only adds, updates or removes
  `auto` links and the Digiprise links the source states; it never touches manual links and never proposes again a
  link someone rejected.
  Storage: a contact's confident auto or Digiprise account link is kept on the contact itself (`company_id` +
  `company_link`), not as a row: there are ~100k contacts. Manual, suggested and rejected contact links are rows.
  Denormalised caches for readers, rebuilt from links: deal.company_id, deal.contact_ids, deal.primary_contact_id,
  contact.company_id, company.organization_id.

Repair (`POST /repair/links`) brings records imported before all this in line, as a background job: dry run (report
only), apply (every change logged in `crm_link_migrations`), undo.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import DeleteOne, InsertOne, UpdateOne

import cache
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm.links")
router = APIRouter(prefix="/api/admin/crm", tags=["crm"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))
admin_only = Depends(require_roles("admin"))

SYSTEM = "digiprise"
AUTO_OK = 0.9  # an auto link at or above this is active; below it is a suggestion
COLL = {"deal": "crm_deals", "company": "crm_companies", "contact": "crm_contacts", "organization": "crm_organizations"}
ORIGIN = {"csv": "digiprise_csv", "api": "digiprise_api", "webhook": "digiprise_api", "markhub": "markhub"}
KINDS = {"deal_account": ("deal", "company"), "deal_contact": ("deal", "contact"), "contact_account": ("contact", "company"),
         "account_org": ("company", "organization")}
SINGLE = {"deal_account", "contact_account", "account_org"}  # one active target at a time
CACHE = {"deal_account": ("crm_deals", "company_id"), "contact_account": ("crm_contacts", "company_id"), "account_org": ("crm_companies", "organization_id")}
ROLES = ("primary", "champion", "economic_buyer", "decision_maker", "technical_buyer", "influencer", "user", "blocker", "other")


def _db():
    return database.db


def _id() -> str:
    return str(uuid.uuid4())


async def ensure_indexes() -> None:
    db = _db()
    await asyncio.gather(
        db.crm_external_ids.create_index([("obj", 1), ("system", 1), ("external_id", 1)], unique=True),
        db.crm_links.create_index("id", unique=True), db.crm_links.create_index([("from.id", 1), ("kind", 1)]),
        db.crm_links.create_index([("to.id", 1), ("kind", 1)]),
        db.crm_organizations.create_index("id", unique=True),
        db.crm_link_migrations.create_index([("run_id", 1), ("seq", 1)]), db.crm_repair_runs.create_index("id", unique=True),
    )


def _placeholder(a: dict) -> bool:
    return bool(a.get("placeholder") or a.get("created_from") == "deal")


def _alive(c: dict) -> bool:
    """A contact a deal may be linked to: not deleted in Digiprise and still in the source."""
    return not c.get("deleted") and c.get("in_source", True) is not False and not c.get("merged_into")


def rank(link: dict) -> int:
    o = link.get("origin")
    if o == "manual":
        return 4 if link.get("pinned") else 2
    if o == "digiprise":
        return 3
    return 1


def _compact(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


# --- Identity: the resolver ingest uses --------------------------------------------------------------------------------

class Resolver:
    """Finds the MarkHub record for each source row of one ingest run (CSV, API page, webhook batch)."""

    def __init__(self, obj: str, source: str):
        self.obj, self.source = obj, source
        self.coll = _db()[COLL[obj]]
        self.touched: set = set()        # records written by this run (a later row for one of them is a duplicate row)
        self.used: set = set()           # deals matched by this run: two rows never become one deal
        self.batch_new: List[Tuple[str, dict]] = []
        self.ext_writes: List[Tuple[str, str, str]] = []  # (external_id, markhub_id, claimed_by)
        self.repoint: List[Tuple[str, str, str]] = []     # map entries whose record is gone, pointed at the record found now
        self.deal_index: Optional[Dict[tuple, List[dict]]] = None
        self.ambiguous = 0

    @property
    def claimed_by(self) -> str:
        return "import" if self.source == "csv" else ("manual" if self.source == "markhub" else "sync")

    async def _deals(self) -> Dict[tuple, List[dict]]:
        if self.deal_index is None:
            idx: Dict[tuple, List[dict]] = defaultdict(list)
            async for d in _db().crm_deals.find({"merged_into": {"$exists": False}}, {
                    "_id": 0, "id": 1, "name": 1, "created_date": 1, "amount": 1, "company_key": 1, "company_name": 1, "owner": 1,
                    "close_date": 1, "external_id": 1, "stage": 1}):
                idx[(cm.name_key(d.get("name")), d.get("created_date"))].append(d)
            self.deal_index = idx
        return self.deal_index

    async def resolve(self, rows: List[dict]) -> List[dict]:
        """One result per row: {id, old (stored doc or None), dup (same record earlier in this run), claimed}."""
        db = _db()
        obj = self.obj
        self.batch_new = []
        self._new_ids: set = set()
        self._pool: Dict[str, List[Tuple[int, dict]]] = defaultdict(list)  # match key -> (pool position, candidate)
        exts = {r["external_id"] for r in rows if r.get("external_id")}
        ext_map: Dict[str, str] = {}
        if exts:
            async for e in db.crm_external_ids.find({"obj": obj, "system": SYSTEM, "external_id": {"$in": list(exts)}},
                                                    {"_id": 0, "external_id": 1, "markhub_id": 1}):
                ext_map[e["external_id"]] = e["markhub_id"]
        missing = list(exts - set(ext_map))
        q: List[dict] = []
        if ext_map:
            q.append({"id": {"$in": list(set(ext_map.values()))}})
        if missing:
            q.append({"external_id": {"$in": missing}} if obj == "deal" else {"match_key": {"$in": ["dp:" + x for x in missing]}})
        if obj == "company":
            doms = sorted({r["domain"] for r in rows if r.get("domain")})
            keys = sorted({k for r in rows if not r.get("domain") for k in (r.get("key"), cm.legacy_company_key(r.get("name"))) if k})
            if doms:
                q.append({"domain": {"$in": doms}})
            if keys:
                q += [{"key": {"$in": keys}}, {"match_key": {"$in": ["name:" + k for k in keys]}}]
        elif obj == "contact":
            emails = sorted({r["email"] for r in rows if r.get("email")})
            nps = sorted({fp for r in rows if not r.get("email") for fp in _np_keys(r)})
            if emails:
                q.append({"email": {"$in": emails}})
            if nps:
                q.append({"match_key": {"$in": nps}})
        docs: Dict[str, dict] = {}
        if q:
            async for d in self.coll.find({"$or": q}, {"_id": 0, "extra": 0}):
                docs[d["id"]] = d
        stale = {e for e, m in ext_map.items() if m not in docs}
        for e in stale:  # the map points at a record that is gone (a purge): find the record again and re-point the ID
            ext_map.pop(e)
        follow = {d["merged_into"] for d in docs.values() if d.get("merged_into") and d["merged_into"] not in docs}
        if follow:
            async for d in self.coll.find({"id": {"$in": list(follow)}}, {"_id": 0, "extra": 0}):
                docs[d["id"]] = d
        legacy_ext = {}
        for d in docs.values():
            if d.get("external_id") and not d.get("merged_into"):
                legacy_ext.setdefault(d["external_id"], d["id"])
        out = []
        deal_idx = await self._deals() if obj == "deal" else None
        if obj != "deal":
            for d in docs.values():
                self._add_pool(d)
        for r in rows:
            ext = r.get("external_id")
            target, claimed, basis = None, False, "id"
            amb0 = self.ambiguous
            if ext and ext in ext_map:
                target = ext_map[ext]
            elif ext and ext in legacy_ext:
                target = legacy_ext[ext]
                self.ext_writes.append((ext, target, self.claimed_by))  # the ID was on the record, not yet in the map
            if target:
                while target in docs and docs[target].get("merged_into"):
                    target = docs[target]["merged_into"]
            if not target:
                basis = "fingerprint"
                cand = await self._fuzzy(r, docs, deal_idx)
                if cand:
                    target = cand
                    if ext:
                        claimed = not (docs.get(cand) or {}).get("external_id")
                        (self.repoint if ext in stale else self.ext_writes).append((ext, cand, self.claimed_by))
            if target and obj == "deal" and target in self.used and not (ext and ext in ext_map):
                target = None  # never two rows of one file into one deal
            if not target:
                target = _id()
                self.batch_new.append((target, r))
                self._new_ids.add(target)
                if obj != "deal":
                    self._add_pool({**r, "id": target})
                if ext:
                    (self.repoint if ext in stale else self.ext_writes).append((ext, target, self.claimed_by))
                if obj == "deal":
                    deal_idx[(cm.name_key(r.get("name")), r.get("created_date"))].append({**{k: r.get(k) for k in (
                        "name", "created_date", "amount", "company_key", "company_name", "owner", "close_date", "external_id", "stage")}, "id": target})
                out.append({"id": target, "old": None, "dup": False, "claimed": False, "new": True, "basis": "new"})
            else:
                out.append({"id": target, "old": docs.get(target), "dup": target in self.touched and obj != "deal", "claimed": claimed,
                            "new": target in self._new_ids, "basis": basis, "ambiguous": self.ambiguous > amb0})
            if obj == "deal":
                self.used.add(target)
            self.touched.add(target)
        missing_old = [o["id"] for o in out if not o["old"] and not o["new"]]
        if missing_old:  # deals chosen from the in-memory index, or a map entry for a record not fetched yet
            async for d in self.coll.find({"id": {"$in": missing_old}}, {"_id": 0, "extra": 0}):
                for o in out:
                    if o["id"] == d["id"] and not o["old"]:
                        o["old"] = d
            for o in out:
                if not o["old"] and not o["new"]:  # the map pointed at a record that is gone: a new record under that id
                    o["new"] = True
        return out

    async def _fuzzy(self, r: dict, docs: Dict[str, dict], deal_idx) -> Optional[str]:
        obj = self.obj
        ext = r.get("external_id")
        if obj == "deal":
            cands = [c for c in deal_idx.get((cm.name_key(r.get("name")), r.get("created_date")), [])
                     if c["id"] not in self.used and not (ext and c.get("external_id") and c["external_id"] != ext)]
            if not cands:
                return None
            if len(cands) == 1:
                return cands[0]["id"]

            def score(c):
                s = 0
                if c.get("amount") == r.get("amount"):
                    s += 4
                elif _bucket(c.get("amount")) == _bucket(r.get("amount")):
                    s += 1
                s += sum(1 for k in ("company_key", "owner", "close_date", "stage") if c.get(k) and c.get(k) == r.get(k))
                if c.get("name") == r.get("name"):
                    s += 2  # twins spelled differently ('ACME - Archive', 'Acme Archive'): each row keeps its own deal
                return s
            ranked = sorted(cands, key=lambda c: (-score(c), c["id"]))
            if score(ranked[0]) == score(ranked[1]):
                self.ambiguous += 1  # identical twins: any stable choice gives the same result
            return ranked[0]["id"]
        if obj == "company":
            def same(c):
                if c.get("merged_into") or (ext and c.get("external_id") and c["external_id"] != ext):
                    return False
                if r.get("country") and c.get("country") and r["country"] != c["country"]:
                    return False
                if r.get("domain"):
                    return c.get("domain") == r["domain"]
                return c["_key"] == r.get("key")
            cands = [c for c in self._candidates(["d:" + r["domain"]] if r.get("domain") else ["k:" + (r.get("key") or "")]) if same(c)]
            cands.sort(key=lambda c: (cm.name_key(c.get("name")) != cm.name_key(r.get("name")), c.get("country") != r.get("country"),
                                      _placeholder(c), c.get("first_seen_at") or ""))
        else:
            fps = set(_np_keys(r)) if not r.get("email") else set()

            def same(c):
                if c.get("merged_into") or (ext and c.get("external_id") and c["external_id"] != ext):
                    return False
                if r.get("email"):
                    return c.get("email") == r["email"]
                return not c.get("email") and bool(c["_fps"] & fps)
            cands = [c for c in self._candidates(["e:" + r["email"]] if r.get("email") else ["f:" + f for f in fps]) if same(c)]
        return cands[0]["id"] if cands else None

    def _add_pool(self, c: dict) -> None:
        """Index one candidate (a stored record of this batch, or a row new in this run) by the keys _fuzzy matches on."""
        pos = len(self._pool["#"])
        self._pool["#"].append((pos, c))
        if self.obj == "company":
            c = {**c, "_key": cm.company_key(c.get("name"))}
            keys = ["k:" + c["_key"]] + (["d:" + c["domain"]] if c.get("domain") else [])
        else:
            fps = set() if c.get("email") else ({c.get("match_key")} | set(c.get("fingerprints") or []) | set(_np_keys(c))) - {None}
            c = {**c, "_fps": fps}
            keys = (["e:" + c["email"]] if c.get("email") else []) + ["f:" + f for f in fps]
        for k in keys:
            self._pool[k].append((pos, c))

    def _candidates(self, keys: List[str]) -> List[dict]:
        """Candidates under any of these keys, once each, in pool order (stored records first, then this run's new rows)."""
        seen: Dict[int, dict] = {}
        for k in keys:
            for pos, c in self._pool.get(k, ()):
                seen.setdefault(pos, c)
        return [seen[p] for p in sorted(seen)]

    async def commit(self) -> None:
        """Write the external IDs this batch found, claimed or created."""
        now = now_iso()
        if self.repoint:
            await _db().crm_external_ids.bulk_write([UpdateOne({"obj": self.obj, "system": SYSTEM, "external_id": e},
                                                               {"$set": {"markhub_id": m, "claimed_at": now, "claimed_by": by}}, upsert=True)
                                                     for e, m, by in self.repoint], ordered=False)
            self.repoint = []
        if not self.ext_writes:
            return
        ops_ = [UpdateOne({"obj": self.obj, "system": SYSTEM, "external_id": e},
                          {"$setOnInsert": {"markhub_id": m, "claimed_at": now, "claimed_by": by}},
                          upsert=True) for e, m, by in dict(((e, m), (e, m, by)) for e, m, by in self.ext_writes).values()]
        self.ext_writes = []
        try:
            await _db().crm_external_ids.bulk_write(ops_, ordered=False)
        except Exception as exc:  # noqa: BLE001  two writers raced on one ID: the first one stands
            if "E11000" not in str(exc) and "duplicate" not in str(exc).lower():
                raise


def _bucket(v) -> Optional[int]:
    if not v:
        return None
    import math
    return int(math.log10(abs(v))) if v else None


def _np_keys(n: dict) -> List[str]:
    """Fingerprints of a contact without an email: today's and the one older imports stored."""
    out = [f for f in cm.fingerprints("contact", {**n, "email": None}) if f.startswith("np:")]
    legacy = cm.legacy_contact_key(n.get("name"), n.get("company_name"))
    if legacy:
        out.append(legacy)
    return out


async def resolve_external(obj: str, external_id: str) -> Optional[str]:
    """The MarkHub id of a Digiprise record (webhook deletes, pushes, the API)."""
    if not external_id:
        return None
    e = await _db().crm_external_ids.find_one({"obj": obj, "system": SYSTEM, "external_id": str(external_id)}, {"_id": 0, "markhub_id": 1})
    if e:
        return e["markhub_id"]
    q = {"external_id": str(external_id)} if obj == "deal" else {"match_key": "dp:" + str(external_id)}
    d = await _db()[COLL[obj]].find_one(q, {"_id": 0, "id": 1})
    return (d or {}).get("id")


# --- The account index ---------------------------------------------------------------------------------------------------

ACCOUNT_FIELDS = {"_id": 0, "id": 1, "name": 1, "key": 1, "domain": 1, "country": 1, "region": 1, "owner": 1, "external_id": 1, "deal_count_source": 1,
                  "open_deals_source": 1, "closed_won_amount": 1, "placeholder": 1, "created_from": 1, "aliases": 1, "organization_id": 1,
                  "merged_into": 1, "in_source": 1}


class Accounts:
    def __init__(self):
        self.by_id: Dict[str, dict] = {}
        self.by_ext: Dict[str, str] = {}
        self.by_domain: Dict[str, List[dict]] = defaultdict(list)
        self.by_key: Dict[str, List[dict]] = defaultdict(list)
        self.by_word: Dict[str, List[dict]] = defaultdict(list)  # each word of an account's name: finds 'Acme Pharma' from 'Acme Pharmaceuticals'
        self.placeholders: Dict[str, dict] = {}

    def add(self, a: dict) -> None:
        self.by_id[a["id"]] = a
        if a.get("merged_into"):
            if a.get("external_id"):
                self.by_ext.setdefault(a["external_id"], a["merged_into"])
            return
        if a.get("external_id"):
            self.by_ext[a["external_id"]] = a["id"]
        k = cm.company_key(a.get("name")) or a.get("key")
        a["_key"] = k
        if _placeholder(a):
            if k:
                self.placeholders.setdefault(k, a)
            return
        if a.get("domain"):
            self.by_domain[a["domain"]].append(a)
        for kk in {k, *(cm.company_key(x) for x in a.get("aliases") or [])}:
            if kk:
                self.by_key[kk].append(a)
        for w in set((k or "").split()):
            if len(w) >= 3:
                self.by_word[w].append(a)

    def similar(self, key: str, limit: int = 3) -> List[Tuple[dict, float]]:
        """Accounts whose name is close to `key` but not the same (token-set ratio >= SIMILAR_NAME), best first. Rare words
        first: a word on more than 2,000 accounts ('university', 'group') finds nothing on its own."""
        words = sorted((w for w in set(key.split()) if len(w) >= 3 and w in self.by_word), key=lambda w: len(self.by_word[w]))
        seen: Dict[str, dict] = {}
        for w in words:
            if len(self.by_word[w]) > 2000:
                break
            for a in self.by_word[w]:
                seen.setdefault(a["id"], a)
        import crm_lines
        out = [(a, crm_lines.token_set_ratio(key, a.get("_key") or "")) for a in seen.values() if a.get("_key") != key and not a.get("merged_into")]
        out = [x for x in out if x[1] >= SIMILAR_NAME]
        out.sort(key=lambda x: (-x[1], -(_deals_in_digiprise(x[0])), x[0].get("name") or ""))
        return out[:limit]

    def live(self, aid: Optional[str]) -> Optional[str]:
        seen = 0
        while aid and self.by_id.get(aid, {}).get("merged_into") and seen < 10:
            aid, seen = self.by_id[aid]["merged_into"], seen + 1
        return aid


async def load_accounts(query: Optional[dict] = None) -> Accounts:
    import ops
    idx = Accounts()
    n = 0
    async for a in _db().crm_companies.find(query or {}, ACCOUNT_FIELDS):
        idx.add(a)
        n += 1
        if n % 2000 == 0:
            await ops.breathe()
    return idx


# --- Deciding links ------------------------------------------------------------------------------------------------------

def decide_contact(c: dict, idx: Accounts, free_extra: Iterable[str] = ()) -> Tuple[Optional[str], float, List[str], List[Tuple[str, float, List[str]]]]:
    """(account, confidence, evidence, suggestions) for a contact from its own fields. Digiprise and manual links are
    handled by the caller."""
    doms = []
    for f, ev in (("company_domain", "company_domain"), ("email_domain", "email_domain")):
        d = c.get(f)
        if d and not cm.is_free_mail(d, free_extra) and d not in [x for x, _ in doms]:
            doms.append((d, ev))
    ckey = cm.company_key(c.get("company_name")) if c.get("company_name") else ""
    name_cands = idx.by_key.get(ckey, []) if ckey else []
    dom_cands, dom_ev = [], []
    for d, ev in doms:
        for a in idx.by_domain.get(d, []):
            if a not in dom_cands:
                dom_cands.append(a)
                dom_ev.append(ev)
    if dom_cands:
        pool = dom_cands
        ev = [dom_ev[0]]
        if len(pool) > 1 and c.get("country"):
            same = [a for a in pool if a.get("country") == c["country"]]
            if same:
                pool, ev = same, ev + ["country"]
            else:  # a German contact of a company with a UK and a US account: the account in the contact's region
                reg = cm.region(None, c["country"])
                same = [a for a in pool if a.get("country") and cm.region(None, a["country"]) == reg] if reg != "Not recorded" else []
                if len(same) == 1:
                    pool, ev = same, ev + ["region"]
        if len(pool) > 1 and ckey:
            same = [a for a in pool if a.get("_key") == ckey]
            if same:
                pool, ev = same, ev + ["name"]
        if len(pool) == 1:
            a = pool[0]
            if ckey and name_cands and a.get("_key") != ckey and a not in name_cands:
                if similar_names(ckey, a.get("_key") or ""):
                    # 'Acme' at acme.com, whose account is 'Acme Pharma': one company written two ways. The other 'Acme'
                    # accounts are on other domains (sister accounts, grouped under one company by the repair).
                    return a["id"], 0.92, ev + ["similar_name"], []
                # The email says one account, the company name another: a person decides.
                sug = [(a["id"], 0.7, ev)] + [(b["id"], 0.6, ["name"]) for b in name_cands[:2]]
                return None, 0.0, [], sug
            conf = 0.98 if ckey and a.get("_key") == ckey else 0.92
            if "region" in ev:
                conf = 0.9
            return a["id"], conf, ev + (["name"] if ckey and a.get("_key") == ckey and "name" not in ev else []), []
        return None, 0.0, [], [(a["id"], 0.6, ev + ["several_accounts"]) for a in pool[:3]]
    if name_cands:
        pool = name_cands
        ev = ["name"]
        if len(pool) > 1 and c.get("country"):
            same = [a for a in pool if a.get("country") == c["country"]]
            if same:
                pool, ev = same, ev + ["country"]
        if len(pool) == 1:
            a = pool[0]
            if c.get("country") and a.get("country") and a["country"] != c["country"]:
                return None, 0.0, [], [(a["id"], 0.6, ev + ["country_differs"])]
            return a["id"], 0.93 if "country" in ev else 0.9, ev, []
        return None, 0.0, [], [(a["id"], 0.5, ev + ["several_accounts"]) for a in pool[:3]]
    return None, 0.0, [], []


def _name_score(d: dict, a: dict) -> float:
    s = 0.0
    if cm.name_key(d.get("company_name")) == cm.name_key(a.get("name")):
        s += 0.3
    if d.get("country") and a.get("country"):
        s += 0.2 if d["country"] == a["country"] else -0.2
    elif d.get("region") not in (None, "", "Not recorded") and a.get("country"):
        s += 0.1 if cm.region(None, a["country"]) == d["region"] else -0.05
    own = cm.name_key(d.get("account_owner") or d.get("owner"))
    if own and own == cm.name_key(a.get("owner")):
        s += 0.1
    if (a.get("deal_count_source") or 0) > 0:
        s += 0.05
    if a.get("domain"):
        s += 0.02
    return s


def decide_deal(d: dict, idx: Accounts, contact_accounts: List[str], free_extra: Iterable[str] = ()) -> Tuple[Optional[str], float, List[str], List[Tuple[str, float, List[str]]]]:
    """(account, confidence, evidence, suggestions) for a deal: its contacts' account, then its contacts' email domain,
    then candidates by name scored with country, region, owner and Digiprise deal counts."""
    contact_accounts = [idx.live(a) for a in contact_accounts if a and not _placeholder(idx.by_id.get(idx.live(a)) or {})]
    if contact_accounts:
        top, n = Counter(contact_accounts).most_common(1)[0]
        if n == len(contact_accounts):
            return top, 0.95, ["contacts"], []
        if n * 2 > len(contact_accounts):
            return top, 0.9, ["contacts_majority"], []
    for e in d.get("contact_emails") or []:
        dom = cm.domain_of(e)
        if dom and not cm.is_free_mail(dom, free_extra) and idx.by_domain.get(dom):
            pool = idx.by_domain[dom]
            if len(pool) > 1 and d.get("country"):
                pool = [a for a in pool if a.get("country") == d["country"]] or pool
            if len(pool) > 1:
                key = cm.company_key(d.get("company_name"))
                pool = [a for a in pool if a.get("_key") == key] or pool
            if len(pool) == 1:
                return pool[0]["id"], 0.9, ["contact_domain"], []
    key = cm.company_key(d.get("company_name")) if d.get("company_name") else ""
    cands = idx.by_key.get(key, []) if key else []
    if not cands:
        # No account of that name: the closest names are suggested (never linked on their own: 'Acme' is also in
        # 'Acme Pharma' and 'Acme Foods').
        return None, 0.0, [], [(a["id"], round(0.6 + (0.2 if _deals_in_digiprise(a) else 0.0), 2), ["similar_name"] + (
            ["digiprise_deals"] if _deals_in_digiprise(a) else [])) for a, _r in (idx.similar(key) if key else [])]
    ev0 = ["name"]
    # 'Associated Company' names the company Digiprise associates the deal with, and that company's record counts its
    # deals (associateddeals, open_deals, closedwonamount). Of several accounts with the name, one with no deals is not it.
    # The exact name, legal form included ('Kitachi LLC' rather than 'Kitachi GmbH'), still outranks a deal count: when
    # the filter would drop every exact match, the scores below decide.
    dealt = [a for a in cands if _deals_in_digiprise(a)]
    nk = cm.name_key(d.get("company_name"))
    exact = [a for a in cands if cm.name_key(a.get("name")) == nk]
    if dealt and len(dealt) < len(cands) and (not exact or any(a in dealt for a in exact)):
        cands, ev0 = dealt, ev0 + ["digiprise_deals"]
    if len(cands) == 1:
        a = cands[0]
        if d.get("country") and a.get("country") and d["country"] != a["country"]:
            if _deals_in_digiprise(a):
                return a["id"], 0.9, ev0 + ["country_differs"] + (["digiprise_deals"] if "digiprise_deals" not in ev0 else []), []
            return None, 0.0, [], [(a["id"], 0.7, ev0 + ["country_differs"])]
        return a["id"], 0.95, ev0, []
    ranked = sorted(cands, key=lambda a: -_name_score(d, a))
    s0, s1 = _name_score(d, ranked[0]), _name_score(d, ranked[1])
    if s0 - s1 >= 0.15:
        return ranked[0]["id"], 0.9, ev0 + ["best_of_%d" % len(cands)], []
    return None, 0.0, [], [(a["id"], round(min(0.85, 0.5 + max(0.0, _name_score(d, a))), 2), ev0 + ["several_accounts"]) for a in ranked[:3]]


SIMILAR_NAME = 0.9  # token-set ratio of two company keys for 'similar' (suggestions, and a contact's domain account)


def similar_names(a: str, b: str) -> bool:
    """'acme' and 'acme pharma' (one name starts the other, whole words), or two spellings of one name ('acme
    pharmaceuticals' and 'acme pharmaceutical', a whole-string ratio >= SIMILAR_NAME). 'abb' and 'abbvie' are not similar."""
    if not a or not b:
        return False
    if a == b or b.startswith(a + " ") or a.startswith(b + " "):
        return True
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio() >= SIMILAR_NAME


def _deals_in_digiprise(a: dict) -> bool:
    return bool((a.get("deal_count_source") or 0) > 0 or (a.get("open_deals_source") or 0) > 0 or (a.get("closed_won_amount") or 0) > 0)


# --- The plan: what links and caches should be ---------------------------------------------------------------------------

class Plan:
    """Changes to make, each with what it replaces, so they can be logged and undone."""

    def __init__(self):
        self.link_new: List[dict] = []
        self.link_set: List[Tuple[dict, dict]] = []    # (before, after)
        self.link_del: List[dict] = []
        self.sets: Dict[str, Dict[str, Dict[str, tuple]]] = defaultdict(lambda: defaultdict(dict))  # coll -> id -> field -> (before, after)
        self.inserts: Dict[str, List[dict]] = defaultdict(list)   # coll -> docs
        self.deletes: Dict[str, List[dict]] = defaultdict(list)   # coll -> docs (as they were)
        self.counts: Counter = Counter()

    def set(self, coll: str, doc: dict, field: str, value) -> None:
        before = doc.get(field)
        if (before in (None, "", [], {}) and value in (None, "", [], {})) or before == value:
            return
        self.sets[coll][doc["id"]][field] = (before, value)

    def size(self) -> int:
        return len(self.link_new) + len(self.link_set) + len(self.link_del) + sum(len(v) for v in self.sets.values()) + \
            sum(len(v) for v in self.inserts.values()) + sum(len(v) for v in self.deletes.values())


class Links:
    """The link rows of the records a plan covers, and the bookkeeping to keep, add or drop them."""

    def __init__(self, rows: Iterable[dict], plan: Plan):
        self.plan = plan
        self.by_from: Dict[tuple, List[dict]] = defaultdict(list)
        for r in rows:
            self.by_from[(r["kind"], r["from"]["id"])].append(r)
        self.kept: set = set()

    def rows(self, kind: str, fid: str) -> List[dict]:
        return self.by_from.get((kind, fid), [])

    def rejected(self, kind: str, fid: str, origin_group: str) -> set:
        return {r["to"]["id"] for r in self.rows(kind, fid) if r.get("status") == "rejected" and (r.get("origin") == "digiprise") == (origin_group == "digiprise")}

    def best(self, kind: str, fid: str, alive=None) -> Optional[dict]:
        act = [r for r in self.rows(kind, fid) if r.get("status") == "active" and (alive is None or alive(r["to"]["id"]))]
        return max(act, key=lambda r: (rank(r), r.get("confidence") or 0)) if act else None

    def ensure(self, kind: str, fid: str, tid: str, origin: str, status: str, confidence: float, evidence: List[str], **extra) -> dict:
        fo, to = KINDS[kind]
        for r in self.rows(kind, fid):
            if r["to"]["id"] == tid and r.get("origin") == origin and r.get("status") != "rejected":
                self.kept.add(r["id"])
                new = {**r, "status": status, "confidence": round(confidence, 2), "evidence": evidence}
                if (r.get("status"), r.get("confidence"), r.get("evidence")) != (new["status"], new["confidence"], new["evidence"]):
                    self.plan.link_set.append((dict(r), new))
                    r.update(new)
                return r
        doc = _compact({"id": _id(), "kind": kind, "from": {"obj": fo, "id": fid}, "to": {"obj": to, "id": tid}, "origin": origin, "status": status,
                        "confidence": round(confidence, 2), "evidence": evidence, "created_by": "system", "at": now_iso(), **extra})
        self.by_from[(kind, fid)].append(doc)
        self.kept.add(doc["id"])
        self.plan.link_new.append(doc)
        return doc

    def drop_unkept(self, kind: str, fid: str, origins: Tuple[str, ...]) -> None:
        """Rows this run derives (auto, or Digiprise associations) that it no longer derives go; rejected rows stay."""
        keep = []
        for r in self.rows(kind, fid):
            if r.get("origin") in origins and r.get("status") != "rejected" and r["id"] not in self.kept:
                if r["id"] not in {x["id"] for x in self.plan.link_new}:
                    self.plan.link_del.append(dict(r))
                else:
                    self.plan.link_new = [x for x in self.plan.link_new if x["id"] != r["id"]]
                continue
            keep.append(r)
        self.by_from[(kind, fid)] = keep


async def _settings_free_extra() -> List[str]:
    import crm
    return list((await crm.settings()).get("free_mail_extra") or [])


CONTACT_FIELDS = {"_id": 0, "id": 1, "name": 1, "email": 1, "email_domain": 1, "company_domain": 1, "company_name": 1, "company_key": 1, "country": 1,
                  "company_external_id": 1, "company_id": 1, "company_link": 1, "deleted": 1, "in_source": 1, "inactive": 1, "external_id": 1,
                  "merged_into": 1, "match_key": 1}
DEAL_LINK_FIELDS = {"_id": 0, "id": 1, "name": 1, "company_name": 1, "company_key": 1, "company_external_id": 1, "company_id": 1, "contact_ids": 1,
                    "primary_contact_id": 1, "contact_names": 1, "contact_emails": 1, "contact_external_ids": 1, "country": 1, "region": 1, "owner": 1,
                    "account_owner": 1, "in_source": 1, "merged_into": 1}


async def plan_links(deal_ids: Optional[List[str]] = None, contact_ids: Optional[List[str]] = None, plan: Optional[Plan] = None) -> Plan:
    """What every link and cache should be. With ids, only those records (and what they need) are looked at."""
    import ops
    db = _db()
    plan = plan or Plan()
    free_extra = await _settings_free_extra()
    full = deal_ids is None and contact_ids is None
    deals = await db.crm_deals.find({"merged_into": {"$exists": False}, **({} if full else {"id": {"$in": deal_ids or []}})}, DEAL_LINK_FIELDS).to_list(None)
    # Accounts: all of them, or the ones these records could point at.
    if full:
        idx = await load_accounts()
    else:
        scoped_contacts = await db.crm_contacts.find({"id": {"$in": contact_ids or []}}, CONTACT_FIELDS).to_list(None)
        doms = {d for c in scoped_contacts for d in (c.get("company_domain"), c.get("email_domain")) if d} | \
               {cm.domain_of(e) for d in deals for e in d.get("contact_emails") or []} - {None}
        keys = {cm.company_key(x.get("company_name")) for x in deals + scoped_contacts if x.get("company_name")} - {""}
        exts = {x.get("company_external_id") for x in deals + scoped_contacts if x.get("company_external_id")}
        ids = {x.get("company_id") for x in deals + scoped_contacts if x.get("company_id")}
        q = [{"domain": {"$in": list(doms)}}, {"key": {"$in": list(keys)}}, {"external_id": {"$in": list(exts)}}, {"id": {"$in": list(ids)}}]
        idx = await load_accounts({"$or": q})
    # Link rows for these records.
    if full:
        rows = await db.crm_links.find({}, {"_id": 0}).to_list(None)
    else:
        fids = list({*(deal_ids or []), *(contact_ids or [])})
        rows = await db.crm_links.find({"from.id": {"$in": fids}}, {"_id": 0}).to_list(None)
    links = Links(rows, plan)
    # 1. Contacts -> accounts.
    contact_after: Dict[str, Optional[str]] = {}

    def contact_decide(c: dict) -> None:
        cid, link = None, None
        man = links.best("contact_account", c["id"])
        rej_auto = links.rejected("contact_account", c["id"], "auto")
        rej_dp = links.rejected("contact_account", c["id"], "digiprise")
        dp = idx.live(idx.by_ext.get(c.get("company_external_id") or ""))
        sugg: List[Tuple[str, float, List[str]]] = []
        if man and man.get("origin") == "manual" and (man.get("pinned") or not (dp and dp not in rej_dp)):
            cid, link = man["to"]["id"], {"origin": "manual", "confidence": 1.0}
        elif dp and dp not in rej_dp:
            cid, link = dp, {"origin": "digiprise", "confidence": 1.0}
        else:
            aid, conf, ev, sugg = decide_contact(c, idx, free_extra)
            if aid and aid not in rej_auto:
                cid, link = aid, {"origin": "auto", "confidence": conf, "evidence": ev}
        for sid, conf, ev in sugg:
            if sid not in rej_auto and sid != cid:
                links.ensure("contact_account", c["id"], sid, "auto", "suggested", conf, ev)
        links.drop_unkept("contact_account", c["id"], ("auto",))
        contact_after[c["id"]] = cid
        plan.set("crm_contacts", c, "company_id", cid)
        plan.set("crm_contacts", c, "company_link", link)
        if cid:
            plan.counts["contacts_linked"] += 1
        if sugg and not cid:
            plan.counts["contacts_to_review"] += 1

    if full:
        n = 0
        async for c in db.crm_contacts.find({"merged_into": {"$exists": False}}, CONTACT_FIELDS):
            contact_decide(c)
            n += 1
            if n % 1000 == 0:
                await ops.breathe()
    else:
        for c in scoped_contacts:
            if not c.get("merged_into"):
                contact_decide(c)
    # 2. The contacts deals reference: by Digiprise ID, email, existing link rows.
    ext_refs = {x for d in deals for x in d.get("contact_external_ids") or []}
    email_refs = {x for d in deals for x in d.get("contact_emails") or []}
    row_refs = {r["to"]["id"] for d in deals for r in links.rows("deal_contact", d["id"])}
    q = []
    if ext_refs:
        q.append({"match_key": {"$in": ["dp:" + x for x in ext_refs]}})
        q.append({"external_id": {"$in": list(ext_refs)}})
    if email_refs:
        q.append({"email": {"$in": list(email_refs)}})
    if row_refs:
        q.append({"id": {"$in": list(row_refs)}})
    ref: Dict[str, dict] = {}
    if q:
        async for c in db.crm_contacts.find({"$or": q}, CONTACT_FIELDS):
            ref[c["id"]] = c
    by_ext = {c["external_id"]: c for c in ref.values() if c.get("external_id") and not c.get("merged_into")}
    by_email: Dict[str, List[dict]] = defaultdict(list)
    for c in ref.values():
        if c.get("email") and not c.get("merged_into"):
            by_email[c["email"]].append(c)
    acc_of = lambda c: contact_after.get(c["id"], c.get("company_id"))
    # 3. Deals -> accounts.
    deal_after: Dict[str, Optional[str]] = {}
    for d in deals:
        did = d["id"]
        dp = idx.live(idx.by_ext.get(d.get("company_external_id") or ""))
        rej_dp = links.rejected("deal_account", did, "digiprise")
        rej_auto = links.rejected("deal_account", did, "auto")
        if dp and dp not in rej_dp:
            links.ensure("deal_account", did, dp, "digiprise", "active", 1.0, ["company_id"])
        links.drop_unkept("deal_account", did, ("digiprise",))
        man = links.best("deal_account", did)
        if man and rank(man) >= 2 and man.get("origin") in ("manual", "digiprise"):
            links.drop_unkept("deal_account", did, ("auto",))
            deal_after[did] = man["to"]["id"]
            continue
        cids = [c["id"] for x in d.get("contact_external_ids") or [] for c in [by_ext.get(x)] if c] + \
               [c["id"] for e in d.get("contact_emails") or [] for c in by_email.get(e, [])[:1]]
        cids += [r["to"]["id"] for r in links.rows("deal_contact", did) if r.get("status") == "active" and r.get("origin") in ("manual", "digiprise")]
        caccs = [acc_of(ref[c]) for c in dict.fromkeys(cids) if c in ref and _alive(ref[c]) and acc_of(ref[c])]
        aid, conf, ev, sugg = decide_deal(d, idx, caccs, free_extra)
        if aid in rej_auto:
            aid = None
        if aid:
            links.ensure("deal_account", did, aid, "auto", "active", conf, ev)
        else:
            sugg = [s for s in sugg if s[0] not in rej_auto]
            key = cm.company_key(d.get("company_name")) if d.get("company_name") else ""
            if key:  # nothing certain: the deal sits on a placeholder account until someone picks
                ph = idx.placeholders.get(key)
                if not ph:
                    ph = {"id": _id(), "name": d["company_name"], "key": key, "placeholder": True, "created_from": "deal", "source": "deal",
                          "origin": "markhub", "in_source": True, "gaps": ["Domain", "Owner", "Industry"], "quality": "sparse", "first_seen_at": now_iso(),
                          "synced_at": now_iso(), "match_key": f"name:{key}", "fingerprints": [f"name:{key}"]}
                    idx.add(ph)
                    plan.inserts["crm_companies"].append(ph)
                    plan.counts["placeholders_created"] += 1
                links.ensure("deal_account", did, ph["id"], "auto", "active", 0.5, ["placeholder"])
                aid = ph["id"]
            for sid, c2, ev2 in sugg:
                links.ensure("deal_account", did, sid, "auto", "suggested", c2, ev2)
            if sugg or key:
                plan.counts["deals_to_review"] += 1
        links.drop_unkept("deal_account", did, ("auto",))
        deal_after[did] = aid
    for d in deals:
        best = links.best("deal_account", d["id"])
        cid = best["to"]["id"] if best else None
        deal_after[d["id"]] = cid
        if cid and d.get("company_id") and d["company_id"] != cid and _placeholder(idx.by_id.get(d["company_id"]) or {}) and \
                not _placeholder(idx.by_id.get(cid) or {}):
            ph = idx.by_id[d["company_id"]]
            if ph.get("name") and cm.company_key(ph["name"]) != (idx.by_id.get(cid) or {}).get("_key"):
                plan.sets["crm_companies"][cid].setdefault("$aliases", ([], []))[1].append(ph["name"])
        plan.set("crm_deals", d, "company_id", cid)
        if cid and not _placeholder(idx.by_id.get(cid) or {}):
            plan.counts["deals_linked"] += 1
    # 4. Deals -> contacts.
    accs = {a for a in deal_after.values() if a}
    if accs:
        same_acc: Dict[str, List[dict]] = defaultdict(list)
        extra_ids = [i for i, a in contact_after.items() if a in accs]
        q = [{"company_id": {"$in": list(accs)}}] + ([{"id": {"$in": extra_ids}}] if extra_ids else [])
        async for c in db.crm_contacts.find({"$or": q}, CONTACT_FIELDS):
            ref.setdefault(c["id"], c)
            if acc_of(c) in accs and _alive(c) and not c.get("inactive"):
                same_acc[acc_of(c)].append(c)
    else:
        same_acc = {}
    for d in deals:
        did, acc = d["id"], deal_after.get(d["id"])
        rej_auto = links.rejected("deal_contact", did, "auto")
        rej_dp = links.rejected("deal_contact", did, "digiprise")
        for x in d.get("contact_external_ids") or []:
            c = by_ext.get(x)
            if c and c["id"] not in rej_dp:
                links.ensure("deal_contact", did, c["id"], "digiprise", "active", 1.0, ["contact_id"])
        links.drop_unkept("deal_contact", did, ("digiprise",))
        fixed = {r["to"]["id"] for r in links.rows("deal_contact", did) if r.get("status") != "rejected" and r.get("origin") in ("manual", "digiprise")}
        for e in d.get("contact_emails") or []:
            cs = [c for c in by_email.get(e, []) if _alive(c)]
            if len(cs) > 1 and acc:
                cs = [c for c in cs if acc_of(c) == acc] or cs[:1]
            for c in cs[:1]:
                if c["id"] not in fixed and c["id"] not in rej_auto:
                    links.ensure("deal_contact", did, c["id"], "auto", "active", 0.95, ["contact_email"])
                    fixed.add(c["id"])
        if acc:
            people = same_acc.get(acc, [])
            for nm in d.get("contact_names") or []:
                k = cm.name_key(nm)
                hits = [c for c in people if cm.name_key(c.get("name")) == k]
                if any(h["id"] in fixed for h in hits):
                    continue
                hits = [h for h in hits if h["id"] not in rej_auto]
                if len(hits) == 1:
                    links.ensure("deal_contact", did, hits[0]["id"], "auto", "active", 0.9, ["contact_name", "same_account"])
                    fixed.add(hits[0]["id"])
                elif len(hits) > 1:
                    for h in hits[:3]:
                        links.ensure("deal_contact", did, h["id"], "auto", "suggested", 0.6, ["contact_name", "several_people"])
        links.drop_unkept("deal_contact", did, ("auto",))
        act = [r for r in links.rows("deal_contact", did) if r.get("status") == "active" and (r["to"]["id"] not in ref or _alive(ref[r["to"]["id"]]))]
        act.sort(key=lambda r: (not r.get("primary"), -rank(r), -(r.get("confidence") or 0), r.get("at") or ""))
        ids = list(dict.fromkeys(r["to"]["id"] for r in act))
        plan.set("crm_deals", d, "contact_ids", ids)
        plan.set("crm_deals", d, "primary_contact_id", ids[0] if ids else None)
        if ids:
            plan.counts["deals_with_contacts"] += 1
    # 5. Placeholders nothing points at any more are merged away (their name is kept as an alias).
    if full:
        used = {a for a in deal_after.values() if a}
        manual_to = {r["to"]["id"] for rs in links.by_from.values() for r in rs if r.get("status") != "rejected"}
        new_ph = {p["id"] for p in plan.inserts["crm_companies"]}
        for a in list(idx.by_id.values()):
            if _placeholder(a) and a["id"] not in used and a["id"] not in manual_to and not a.get("merged_into"):
                if a["id"] in new_ph:
                    plan.inserts["crm_companies"] = [p for p in plan.inserts["crm_companies"] if p["id"] != a["id"]]
                    plan.counts["placeholders_created"] -= 1
                else:
                    full_doc = await db.crm_companies.find_one({"id": a["id"]}, {"_id": 0})
                    if full_doc and not await db.crm_contacts.find_one({"company_id": a["id"]}, {"_id": 1}):
                        plan.deletes["crm_companies"].append(full_doc)
                        plan.counts["placeholders_merged"] += 1
    # 6. Accounts -> companies (organisations).
    if full:
        for a in idx.by_id.values():
            if a.get("merged_into"):
                continue
            best = links.best("account_org", a["id"])
            plan.set("crm_companies", a, "organization_id", best["to"]["id"] if best else None)
    plan.counts["deals"] = len(deals)
    return plan


async def apply_plan(plan: Plan, log: Optional["_Log"] = None) -> dict:
    """Write a plan. With a log every change is recorded (crm_link_migrations) so the run can be undone."""
    import ops
    db = _db()
    for coll, docs in plan.inserts.items():
        for i in range(0, len(docs), 500):
            chunk = docs[i:i + 500]
            await db[coll].bulk_write([UpdateOne({"id": d["id"]}, {"$setOnInsert": {k: v for k, v in d.items() if k != "id"}}, upsert=True)
                                       for d in chunk], ordered=False)
            if log:
                await log.add(coll, "inserted", [d["id"] for d in chunk])
    if plan.link_new:
        for i in range(0, len(plan.link_new), 500):
            chunk = plan.link_new[i:i + 500]
            await db.crm_links.bulk_write([InsertOne(dict(d)) for d in chunk], ordered=False)
            if log:
                await log.add("crm_links", "inserted", [d["id"] for d in chunk])
    if plan.link_set:
        for i in range(0, len(plan.link_set), 500):
            chunk = plan.link_set[i:i + 500]
            if log:
                await log.add("crm_links", "replaced", [b for b, _ in chunk])
            await db.crm_links.bulk_write([UpdateOne({"id": a["id"]}, {"$set": {k: v for k, v in a.items() if k != "id"}}) for _, a in chunk], ordered=False)
    if plan.link_del:
        for i in range(0, len(plan.link_del), 500):
            chunk = plan.link_del[i:i + 500]
            if log:
                await log.add("crm_links", "deleted", chunk)
            await db.crm_links.delete_many({"id": {"$in": [d["id"] for d in chunk]}})
    for coll, by_id in plan.sets.items():
        items = list(by_id.items())
        for i in range(0, len(items), 500):
            chunk = items[i:i + 500]
            ops_, logged = [], []
            for rid, fields in chunk:
                sets, unsets, before = {}, {}, {}
                for f, (b, a) in fields.items():
                    if f == "$aliases":
                        continue
                    before[f] = b
                    if a in (None, "", [], {}):
                        unsets[f] = ""
                    else:
                        sets[f] = a
                upd = {}
                if sets:
                    upd["$set"] = sets
                if unsets:
                    upd["$unset"] = unsets
                if "$aliases" in fields:
                    upd["$addToSet"] = {"aliases": {"$each": fields["$aliases"][1]}}
                    before["$aliases"] = fields["$aliases"][1]
                if upd:
                    ops_.append(UpdateOne({"id": rid}, upd))
                    logged.append({"id": rid, "before": before})
            if log and logged:
                await log.add(coll, "set", logged)
            if ops_:
                await db[coll].bulk_write(ops_, ordered=False)
            await ops.breathe()
    for coll, docs in plan.deletes.items():
        for i in range(0, len(docs), 200):
            chunk = docs[i:i + 200]
            if log:
                await log.add(coll, "deleted", chunk)
            await db[coll].delete_many({"id": {"$in": [d["id"] for d in chunk]}})
    cache.bump("crm")
    return dict(plan.counts)


async def link_all() -> dict:
    """Rebuild every auto link and cache (crm.relink calls this)."""
    plan = await plan_links()
    return await apply_plan(plan)


async def link_some(deal_ids: Iterable[str] = (), contact_ids: Iterable[str] = ()) -> dict:
    """Re-derive the links of a few records only (after an edit in MarkHub)."""
    plan = await plan_links(deal_ids=list(deal_ids), contact_ids=list(contact_ids))
    return await apply_plan(plan)


async def refresh_org_cache(account_ids: Iterable[str]) -> None:
    db = _db()
    for aid in set(account_ids):
        rows = await db.crm_links.find({"kind": "account_org", "from.id": aid, "status": "active"}, {"_id": 0}).to_list(None)
        best = max(rows, key=lambda r: (rank(r), r.get("confidence") or 0)) if rows else None
        if best:
            await db.crm_companies.update_one({"id": aid}, {"$set": {"organization_id": best["to"]["id"]}})
        else:
            await db.crm_companies.update_one({"id": aid}, {"$unset": {"organization_id": ""}})


# --- The repair log --------------------------------------------------------------------------------------------------------

class _Log:
    """crm_link_migrations: one document per chunk of changes, in order, with what each change replaced."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.seq = 0

    async def add(self, coll: str, op: str, items: list) -> None:
        if not items:
            return
        self.seq += 1
        await _db().crm_link_migrations.insert_one({"run_id": self.run_id, "seq": self.seq, "coll": coll, "op": op, "items": items, "at": now_iso()})


async def undo_run(run_id: str) -> dict:
    """Put back everything a repair run changed, newest change first."""
    import ops
    db = _db()
    n = Counter()
    entries = await db.crm_link_migrations.find({"run_id": run_id}, {"_id": 0}).sort("seq", -1).to_list(None)
    for e in entries:
        coll, items = db[e["coll"]], e["items"]
        if e["op"] == "inserted":
            await coll.delete_many({"id": {"$in": items}})
        elif e["op"] == "deleted":
            await coll.bulk_write([UpdateOne({"id": d["id"]}, {"$setOnInsert": {k: v for k, v in d.items() if k != "id"}}, upsert=True) for d in items],
                                  ordered=False)
        elif e["op"] == "replaced":
            await coll.bulk_write([UpdateOne({"id": d["id"]}, {"$set": {k: v for k, v in d.items() if k != "id"}}) for d in items], ordered=False)
        elif e["op"] == "set":
            ops_ = []
            for it in items:
                sets = {f: v for f, v in it["before"].items() if f != "$aliases" and v not in (None, "", [], {})}
                unsets = {f: "" for f, v in it["before"].items() if f != "$aliases" and v in (None, "", [], {})}
                upd = {}
                if sets:
                    upd["$set"] = sets
                if unsets:
                    upd["$unset"] = unsets
                if it["before"].get("$aliases"):
                    upd["$pullAll"] = {"aliases": it["before"]["$aliases"]}
                if upd:
                    ops_.append(UpdateOne({"id": it["id"]}, upd))
            if ops_:
                await coll.bulk_write(ops_, ordered=False)
        elif e["op"] == "ext_inserted":
            for it in items:
                await coll.delete_one({"obj": it["obj"], "system": SYSTEM, "external_id": it["external_id"]})
        n[e["op"]] += len(items)
        await ops.breathe()
    cache.bump("crm")
    return dict(n)


# --- Diagnostics (the repair report) -----------------------------------------------------------------------------------------

async def diagnostics() -> dict:
    """Link health in numbers. Counts only: no names leave this function."""
    db = _db()
    live = {"in_source": {"$ne": False}, "merged_into": {"$exists": False}}
    ph_ids = [c["id"] async for c in db.crm_companies.find({"$or": [{"placeholder": True}, {"created_from": "deal"}], "merged_into": {"$exists": False}},
                                                           {"_id": 0, "id": 1})]
    out = {
        "deals": await db.crm_deals.count_documents(live),
        "deals_with_account": await db.crm_deals.count_documents({**live, "company_id": {"$nin": [None] + ph_ids}}),
        "deals_on_placeholder": await db.crm_deals.count_documents({**live, "company_id": {"$in": ph_ids}}) if ph_ids else 0,
        "deals_without_account": await db.crm_deals.count_documents({**live, "company_id": None}),
        "deals_with_contact": await db.crm_deals.count_documents({**live, "contact_ids.0": {"$exists": True}}),
        "deals_row_order_keys": await db.crm_deals.count_documents({"match_key": {"$regex": "#"}}),
        "accounts": await db.crm_companies.count_documents({"merged_into": {"$exists": False}}),
        "placeholders": len(ph_ids),
        "accounts_without_key": await db.crm_companies.count_documents({"merged_into": {"$exists": False}, "key": {"$in": [None, ""]}}),
        "accounts_on_public_suffix": await db.crm_companies.count_documents({"domain": {"$in": sorted(cm._SUFFIXES)}}),
        "accounts_in_company": await db.crm_companies.count_documents({"organization_id": {"$exists": True}}),
        "companies": await db.crm_organizations.count_documents({"merged_into": {"$exists": False}, "suggested": {"$ne": True}}),
        "contacts": await db.crm_contacts.count_documents({"merged_into": {"$exists": False}}),
        "contacts_with_account": await db.crm_contacts.count_documents({"merged_into": {"$exists": False}, "company_id": {"$ne": None}}),
        "links_suggested": await db.crm_links.count_documents({"status": "suggested"}),
        "links_manual": await db.crm_links.count_documents({"origin": "manual"}),
        "external_ids": await db.crm_external_ids.count_documents({}),
    }
    for obj in ("deal", "company", "contact"):
        out[{"deal": "deals", "company": "accounts", "contact": "contacts"}[obj] + "_without_external_id"] = await db[COLL[obj]].count_documents({"external_id": {"$in": [None, ""]}, "merged_into": {"$exists": False}})
    bad = await db.crm_contacts.find({"deleted": True}, {"_id": 0, "id": 1}).to_list(None)
    out["deals_linked_to_deleted_contacts"] = await db.crm_deals.count_documents({"contact_ids": {"$in": [c["id"] for c in bad]}}) if bad else 0
    open_ph = await db.crm_deals.find({**live, "stage_group": "open", "company_id": {"$in": ph_ids}}, {"_id": 0, "amount": 1}).to_list(None) if ph_ids else []
    out["open_amount_on_placeholders"] = round(sum(d.get("amount") or 0 for d in open_ph), 2)
    return out


# --- Repair: back-fill, re-key, links, companies ------------------------------------------------------------------------------

def _origin_of(doc: dict) -> str:
    if doc.get("placeholder") or doc.get("created_from") == "deal" or doc.get("source") == "markhub":
        return "markhub"
    return ORIGIN.get(doc.get("source") or "", "digiprise_csv")


BACKFILL_FIELDS = {"deal": {"_id": 0, "id": 1, "name": 1, "created_date": 1, "external_id": 1, "origin": 1, "fingerprints": 1, "source": 1,
                            "company_name": 1, "company_key": 1, "match_key": 1},
                   "company": {"_id": 0, "id": 1, "name": 1, "domain": 1, "key": 1, "external_id": 1, "origin": 1, "fingerprints": 1, "source": 1,
                               "created_from": 1, "placeholder": 1, "match_key": 1},
                   "contact": {"_id": 0, "id": 1, "name": 1, "email": 1, "company_name": 1, "company_key": 1, "external_id": 1, "origin": 1,
                               "fingerprints": 1, "source": 1, "match_key": 1}}


async def backfill(log: Optional["_Log"], dry: bool) -> Counter:
    """Steps 1 and 3: origin, fingerprints, Digiprise IDs in the ID map, keys recomputed (non-Latin names keep theirs)."""
    import ops
    db = _db()
    counts: Counter = Counter()
    for obj in ("company", "contact", "deal"):
        coll = db[COLL[obj]]
        pending: List[Tuple[str, dict, dict]] = []
        ext_new: List[dict] = []

        async def flush():
            if not pending:
                return
            if log:
                await log.add(COLL[obj], "set", [{"id": i, "before": b} for i, b, _ in pending])
            if not dry:
                ups = []
                for i, _b, a in pending:
                    s = {k: v for k, v in a.items() if v not in (None, "", [])}
                    u = {k: "" for k, v in a.items() if v in (None, "", [])}
                    ups.append(UpdateOne({"id": i}, {**({"$set": s} if s else {}), **({"$unset": u} if u else {})}))
                await coll.bulk_write(ups, ordered=False)
            pending.clear()

        async def flush_ext():
            if not ext_new:
                return
            have = {e["external_id"] async for e in db.crm_external_ids.find({"obj": obj, "system": SYSTEM, "external_id": {"$in": [x["external_id"] for x in ext_new]}},
                                                                            {"_id": 0, "external_id": 1})}
            fresh = [x for x in ext_new if x["external_id"] not in have]
            fresh = list({x["external_id"]: x for x in fresh}.values())
            counts[f"{obj}_external_ids_mapped"] += len(fresh)
            if fresh and not dry:
                await db.crm_external_ids.bulk_write([UpdateOne({"obj": obj, "system": SYSTEM, "external_id": x["external_id"]},
                                                                {"$setOnInsert": {"markhub_id": x["markhub_id"], "claimed_at": x["claimed_at"],
                                                                                  "claimed_by": x["claimed_by"]}}, upsert=True)
                                                      for x in fresh], ordered=False)
                if log:
                    await log.add("crm_external_ids", "ext_inserted", [{"obj": obj, "external_id": x["external_id"]} for x in fresh])
            ext_new.clear()

        n = 0
        async for d in coll.find({"merged_into": {"$exists": False}}, BACKFILL_FIELDS[obj]):
            new: dict = {}
            if not d.get("origin"):
                new["origin"] = _origin_of(d)
            if obj == "company":
                k = cm.company_key(d.get("name"))
                if k and k != d.get("key"):
                    new["key"] = k
                    counts["accounts_rekeyed"] += 1
                if d.get("created_from") == "deal" and not d.get("placeholder"):
                    new["placeholder"] = True
                fp = cm.fingerprints("company", {"domain": d.get("domain"), "key": k or d.get("key")})
            elif obj == "contact":
                k = cm.company_key(d.get("company_name")) if d.get("company_name") else None
                if (k or None) != (d.get("company_key") or None):
                    new["company_key"] = k
                fp = cm.fingerprints("contact", {**d, "company_key": k})
            else:
                k = cm.company_key(d.get("company_name")) if d.get("company_name") else None
                if (k or None) != (d.get("company_key") or None):
                    new["company_key"] = k
                fp = cm.fingerprints("deal", d)
            if obj == "deal" and fp != (d.get("fingerprints") or []):
                new["fingerprints"] = fp  # accounts and contacts work theirs out when needed (crm.NOT_STORED)
            if new:
                pending.append((d["id"], {f: d.get(f) for f in new}, new))
                counts[f"{obj}_backfilled"] += 1
            if d.get("external_id"):
                ext_new.append({"obj": obj, "system": SYSTEM, "external_id": d["external_id"], "markhub_id": d["id"], "claimed_at": now_iso(),
                                "claimed_by": "import"})
            if len(pending) >= 500:
                await flush()
            if len(ext_new) >= 500:
                await flush_ext()
            n += 1
            if n % 1000 == 0:
                await ops.breathe()
        await flush()
        await flush_ext()
    return counts


async def plan_orgs(plan: Plan) -> None:
    """Step 7: accounts that clearly belong together (one name across countries, or one domain with several countries or
    Digiprise IDs) get a company above them. >= 0.9 is applied; the rest are suggested."""
    db = _db()
    idx = await load_accounts({"merged_into": {"$exists": False}})
    rows = await db.crm_links.find({"kind": "account_org"}, {"_id": 0}).to_list(None)
    have = {r["from"]["id"] for r in rows if r.get("status") != "rejected"}
    rejected = {(r["from"]["id"], r["to"]["id"]) for r in rows if r.get("status") == "rejected"}
    orgs_by_key = {o.get("key"): o async for o in db.crm_organizations.find({"merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "key": 1, "name": 1})}
    groups: List[Tuple[List[dict], float, List[str]]] = []
    done: set = set()
    for dom, accs in idx.by_domain.items():
        accs = [a for a in accs if a["id"] not in have]
        if len(accs) < 2 or cm.is_free_mail(dom) or len(accs) > 50:
            continue
        countries = {a.get("country") for a in accs if a.get("country")}
        exts = {a.get("external_id") for a in accs if a.get("external_id")}
        if len(countries) < 2 and len(exts) < 2:
            continue
        first = {(a.get("_key") or "").split(" ")[0] for a in accs}
        conf = 0.95 if len(first) == 1 else 0.7
        groups.append((accs, conf, ["same_domain", "several_countries" if len(countries) > 1 else "several_ids"]))
        done |= {a["id"] for a in accs}
    for key, accs in idx.by_key.items():
        accs = [a for a in accs if a["id"] not in have and a["id"] not in done and a.get("_key") == key]
        if len(accs) < 2 or len(accs) > 50:
            continue
        countries = {a.get("country") for a in accs if a.get("country")}
        if len(countries) < 2:
            continue
        doms = {a.get("domain") for a in accs if a.get("domain")}
        labels = {cm.registrable(d).split(".")[0] for d in doms}  # acme.com, acme.de and acme.co.uk: one company's country sites
        conf = 0.9 if len(doms) <= 1 or len(labels) == 1 else 0.75
        groups.append((accs, conf, ["same_name", "several_countries"]))
    links = Links(rows, plan)
    for accs, conf, ev in groups:
        names = Counter(cm.company_key(a.get("name")) for a in accs)
        key = names.most_common(1)[0][0]
        org = orgs_by_key.get(key)
        if not org:
            label = min((a.get("name") or "" for a in accs if cm.company_key(a.get("name")) == key), key=len) or key
            org = {"id": _id(), "name": label, "key": key, "origin": "markhub", "created_by": "repair", "created_at": now_iso()}
            if conf < AUTO_OK:
                org["suggested"] = True
            plan.inserts["crm_organizations"].append(org)
            orgs_by_key[key] = org
            plan.counts["companies_created" if conf >= AUTO_OK else "companies_suggested"] += 1
        elif conf >= AUTO_OK and org.get("suggested"):
            plan.sets["crm_organizations"][org["id"]]["suggested"] = (True, None)
        for a in accs:
            if (a["id"], org["id"]) in rejected:
                continue
            links.ensure("account_org", a["id"], org["id"], "auto", "active" if conf >= AUTO_OK else "suggested", conf, ev)
            if conf >= AUTO_OK:
                plan.set("crm_companies", a, "organization_id", org["id"])
                plan.counts["accounts_grouped"] += 1


REPAIR_LOCK = asyncio.Lock()
_repair_task: Optional[asyncio.Task] = None


async def run_repair(run: dict) -> None:
    db = _db()
    rid = run["id"]
    dry = bool(run.get("dry_run"))
    await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "running", "started_at": now_iso()}})
    try:
        before = await diagnostics()
        counts: Counter = Counter()
        log = None if dry else _Log(rid)
        counts.update(await backfill(log, dry))
        if dry:
            plan = await plan_links()
            await plan_orgs(plan)
            counts.update({f"would_{k}": v for k, v in plan.counts.items()})
            counts.update({"would_add_links": len(plan.link_new), "would_change_links": len(plan.link_set), "would_remove_links": len(plan.link_del),
                           "would_update_records": sum(len(v) for v in plan.sets.values())})
            after = None
        else:
            plan = await plan_links()
            await plan_orgs(plan)
            await apply_plan(plan, log)
            counts.update(plan.counts)
            counts.update({"links_added": len(plan.link_new), "links_changed": len(plan.link_set), "links_removed": len(plan.link_del)})
            import crm
            await crm.rollup_companies()
            after = await diagnostics()
        report = {"before": before, "after": after, "counts": dict(counts)}
        await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "done", "finished_at": now_iso(), "report": report}})
    except Exception as exc:  # noqa: BLE001
        logger.exception("CRM link repair %s failed", rid)
        await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "failed", "finished_at": now_iso(), "error": str(exc)[:500]}})


async def run_undo(run: dict) -> None:
    db = _db()
    try:
        n = await undo_run(run["id"])
        import crm
        await crm.rollup_companies()
        await db.crm_repair_runs.update_one({"id": run["id"]}, {"$set": {"status": "undone", "undone_at": now_iso(), "undo_counts": n}})
    except Exception as exc:  # noqa: BLE001
        logger.exception("CRM link repair undo %s failed", run["id"])
        await db.crm_repair_runs.update_one({"id": run["id"]}, {"$set": {"status": "undo_failed", "error": str(exc)[:500]}})


async def work_repairs() -> None:
    """Run queued repair runs and undos, one at a time (a lock in this process, a status in the database)."""
    db = _db()
    async with REPAIR_LOCK:
        while True:
            run = await db.crm_repair_runs.find_one_and_update({"status": {"$in": ["queued", "undo_queued"]}},
                                                               {"$set": {"claimed_at": now_iso()}}, sort=[("created_at", 1)], projection={"_id": 0})
            if not run:
                return
            products = run.get("kind") == "products"
            if products:
                import crm_deals
            if run["status"] == "queued":
                await (crm_deals.run_product_repair(run) if products else run_repair(run))
            else:
                await db.crm_repair_runs.update_one({"id": run["id"]}, {"$set": {"status": "undoing"}})
                await (crm_deals.run_product_undo(run) if products else run_undo(run))


def kick_repairs() -> None:
    global _repair_task
    if _repair_task is None or _repair_task.done():
        _repair_task = asyncio.create_task(work_repairs())


async def resume_repairs() -> None:
    """From the ops loop: queued runs start; runs cut short by a restart are marked failed (they can be undone)."""
    db = _db()
    if REPAIR_LOCK.locked():
        return
    stale = await db.crm_repair_runs.find({"status": {"$in": ["running", "undoing"]}}, {"_id": 0, "id": 1, "status": 1}).to_list(20)
    for r in stale:
        await db.crm_repair_runs.update_one({"id": r["id"]}, {"$set": {"status": "failed" if r["status"] == "running" else "undo_failed",
                                                                          "error": "Stopped by a restart. Undo puts back what it changed."}})
    if await db.crm_repair_runs.find_one({"status": {"$in": ["queued", "undo_queued"]}}, {"_id": 1}):
        kick_repairs()


# --- Scope helpers ----------------------------------------------------------------------------------------------------------

async def _scope(user: dict) -> dict:
    import crm
    return await crm.scope_for(user)


async def company_visible(c: Optional[dict], user: dict, sc: Optional[dict] = None) -> bool:
    import crm
    if not c:
        return False
    sc = sc or await crm.scope_for(user)
    if sc["scope"] == "all":
        return True
    owners = {cm.name_key(n) for n in sc["owners"]}
    if cm.name_key(c.get("owner")) in owners:
        return True
    return bool(await crm.deals_for(user, crm.Filters(company_id=c["id"])))


async def contact_visible(c: Optional[dict], user: dict, sc: Optional[dict] = None) -> bool:
    import crm
    if not c:
        return False
    sc = sc or await crm.scope_for(user)
    if sc["scope"] == "all":
        return True
    owners = {cm.name_key(n) for n in sc["owners"]}
    if cm.name_key(c.get("owner")) in owners:
        return True
    if any(c["id"] in (d.get("contact_ids") or []) for d in await crm.deals_for(user)):
        return True
    if c.get("company_id"):
        acc = await _db().crm_companies.find_one({"id": c["company_id"]}, {"_id": 0, "id": 1, "owner": 1})
        return await company_visible(acc, user, sc)
    return False


async def deal_visible(d: Optional[dict], user: dict, sc: Optional[dict] = None) -> bool:
    import crm
    return bool(d) and crm._in_scope(d, sc or await crm.scope_for(user))


async def org_visible(o: Optional[dict], user: dict, sc: Optional[dict] = None) -> bool:
    if not o:
        return False
    sc = sc or await _scope(user)
    if sc["scope"] == "all":
        return True
    # A rep's own company, even before it has an account they own (they need it to add the first one).
    if cm.name_key(o.get("owner")) in {cm.name_key(n) for n in sc["owners"]} or \
            (o.get("created_by") and o["created_by"].lower() == (user.get("email") or "").lower()):
        return True
    for a in await _db().crm_companies.find({"organization_id": o["id"]}, {"_id": 0, "id": 1, "owner": 1}).to_list(200):
        if await company_visible(a, user, sc):
            return True
    return False


VISIBLE = {"deal": deal_visible, "company": company_visible, "contact": contact_visible, "organization": org_visible}


async def _get(obj: str, oid: str, user: dict, fields: Optional[dict] = None) -> dict:
    doc = await _db()[COLL[obj]].find_one({"id": oid}, fields or {"_id": 0, "extra": 0})
    if not doc or doc.get("merged_into") or not await VISIBLE[obj](doc, user):
        raise HTTPException(status_code=404, detail={"deal": "Deal", "company": "Account", "contact": "Contact", "organization": "Company"}[obj] + " not found")
    return doc


# --- Writes after a change -----------------------------------------------------------------------------------------------------

async def _after_change(deal_ids: Iterable[str] = (), contact_ids: Iterable[str] = (), account_ids: Iterable[str] = (), heavy: bool = True) -> None:
    """Re-derive the touched records' links and caches now; account rollups and the Radar in the background."""
    deal_ids, contact_ids = list(set(deal_ids)), list(set(contact_ids))
    if deal_ids or contact_ids:
        await link_some(deal_ids, contact_ids)
    if account_ids:
        await refresh_org_cache(account_ids)
    cache.bump("crm")
    if heavy and os.environ.get("OPS_LOOP", "1") != "0":
        asyncio.create_task(_rollup())
    elif heavy:
        await _rollup()


async def _rollup() -> None:
    import crm
    try:
        await crm.rollup_companies()
        await crm.sync_radar()
    except Exception:  # noqa: BLE001
        logger.exception("CRM rollup after a link change failed")


def _link_out(r: dict) -> dict:
    r = dict(r)
    r["linked_by"] = {"manual": "you" if r.get("created_by") not in (None, "system") else "manual", "digiprise": "Digiprise"}.get(r.get("origin"), "auto")
    return r


async def _names(refs: Iterable[Tuple[str, str]]) -> Dict[str, dict]:
    db = _db()
    by: Dict[str, set] = defaultdict(set)
    for obj, i in refs:
        by[obj].add(i)
    out = {}
    fields = {"deal": {"_id": 0, "id": 1, "name": 1, "amount": 1, "stage_label": 1, "owner": 1, "company_name": 1},
              "company": {"_id": 0, "id": 1, "name": 1, "domain": 1, "country": 1, "placeholder": 1, "created_from": 1, "owner": 1},
              "contact": {"_id": 0, "id": 1, "name": 1, "email": 1, "title": 1, "company_name": 1, "deleted": 1},
              "organization": {"_id": 0, "id": 1, "name": 1}}
    for obj, ids in by.items():
        async for d in db[COLL[obj]].find({"id": {"$in": list(ids)}}, fields[obj]):
            out[d["id"]] = d
    return out


async def links_for(obj: str, oid: str) -> List[dict]:
    """Every link touching a record, with the other side's name; a contact's implicit account link included."""
    db = _db()
    rows = await db.crm_links.find({"$or": [{"from.id": oid}, {"to.id": oid}], "status": {"$ne": "rejected"}}, {"_id": 0}).to_list(500)
    if obj == "contact":
        c = await db.crm_contacts.find_one({"id": oid}, {"_id": 0, "id": 1, "company_id": 1, "company_link": 1})
        if c and c.get("company_id") and (c.get("company_link") or {}).get("origin") in ("auto", "digiprise", None):
            if not any(r["kind"] == "contact_account" and r["to"]["id"] == c["company_id"] and r.get("status") == "active" for r in rows):
                lk = c.get("company_link") or {"origin": "auto", "confidence": 0.9}
                rows.append({"id": f"implicit:{oid}", "kind": "contact_account", "from": {"obj": "contact", "id": oid}, "to": {"obj": "company", "id": c["company_id"]},
                             "origin": lk.get("origin") or "auto", "confidence": lk.get("confidence"), "evidence": lk.get("evidence") or [],
                             "status": "active", "implicit": True})
    names = await _names([(r["from"]["obj"], r["from"]["id"]) for r in rows] + [(r["to"]["obj"], r["to"]["id"]) for r in rows])
    out = []
    for r in rows:
        r = _link_out(r)
        r["from"] = {**r["from"], **{k: v for k, v in (names.get(r["from"]["id"]) or {}).items() if k != "id"}}
        r["to"] = {**r["to"], **{k: v for k, v in (names.get(r["to"]["id"]) or {}).items() if k != "id"}}
        out.append(r)
    out.sort(key=lambda r: (r["kind"], r.get("status") != "active", -rank(r)))
    return out


async def set_link(kind: str, fid: str, tid: str, user: dict, role: Optional[str] = None, primary: Optional[bool] = None) -> dict:
    """A manual, pinned link. For one-target kinds it replaces the current choice (auto links to others go; Digiprise
    links stay, outranked)."""
    db = _db()
    now = now_iso()
    existing = await db.crm_links.find_one({"kind": kind, "from.id": fid, "to.id": tid, "origin": "manual"}, {"_id": 0})
    if kind in SINGLE:
        await db.crm_links.update_many({"kind": kind, "from.id": fid, "origin": "manual", "to.id": {"$ne": tid}, "status": "active"},
                                       {"$set": {"status": "rejected", "at": now}})
        await db.crm_links.delete_many({"kind": kind, "from.id": fid, "origin": "auto", "status": {"$ne": "rejected"}})
    if primary:
        await db.crm_links.update_many({"kind": kind, "from.id": fid, "primary": True}, {"$unset": {"primary": ""}})
    if existing:
        sets = {"status": "active", "pinned": True, "at": now}
        if role is not None:
            sets["role"] = role
        if primary is not None:
            sets["primary"] = primary
        await db.crm_links.update_one({"id": existing["id"]}, {"$set": {k: v for k, v in sets.items() if v not in (None, "", False)},
                                                                **({"$unset": {k: "" for k, v in sets.items() if v in ("", False)}}
                                                                   if any(v in ("", False) for v in sets.values()) else {})})
        return await db.crm_links.find_one({"id": existing["id"]}, {"_id": 0})
    fo, to = KINDS[kind]
    doc = _compact({"id": _id(), "kind": kind, "from": {"obj": fo, "id": fid}, "to": {"obj": to, "id": tid}, "origin": "manual", "pinned": True,
                    "status": "active", "confidence": 1.0, "evidence": ["manual"], "role": role, "primary": primary or None,
                    "created_by": user.get("email"), "at": now})
    # a rejection of this very link is lifted by choosing it
    await db.crm_links.delete_many({"kind": kind, "from.id": fid, "to.id": tid, "status": "rejected", "origin": {"$ne": "digiprise"}})
    await db.crm_links.insert_one(dict(doc))
    return doc


async def _touch(kind: str, fid: str, tid: Optional[str] = None) -> None:
    if kind in ("deal_account", "deal_contact"):
        await _after_change(deal_ids=[fid])
    elif kind == "contact_account":
        deals = [d["id"] async for d in _db().crm_deals.find({"contact_ids": fid}, {"_id": 0, "id": 1})]
        await _after_change(deal_ids=deals, contact_ids=[fid])
    elif kind == "account_org":
        await _after_change(account_ids=[fid], heavy=False)


# --- Merges ----------------------------------------------------------------------------------------------------------------

async def merge_records(obj: str, keep_id: str, merge_ids: List[str], user: dict) -> dict:
    """Fold records into one. The merged records stay, marked `merged_into` and out of every list, so nothing is lost:
    their links move, their Digiprise IDs now point at the kept record, their blank-filling values are copied."""
    db = _db()
    coll = db[COLL[obj]]
    merge_ids = [m for m in dict.fromkeys(merge_ids) if m != keep_id]
    if not merge_ids:
        raise HTTPException(status_code=422, detail="Pick at least one other record to merge")
    keep = await coll.find_one({"id": keep_id}, {"_id": 0})
    others = await coll.find({"id": {"$in": merge_ids}}, {"_id": 0}).to_list(None)
    if not keep or keep.get("merged_into") or len(others) != len(merge_ids) or any(o.get("merged_into") for o in others):
        raise HTTPException(status_code=404, detail="Record not found")
    for o in [keep, *others]:
        if not await VISIBLE[obj](o, user):
            raise HTTPException(status_code=404, detail="Record not found")
    now = now_iso()
    fill = {}
    skip = {"id", "_id", "match_key", "fingerprints", "external_id", "merged_into", "aliases", "placeholder", "created_from", "company_link"}
    for o in others:
        for k, v in o.items():
            if k not in skip and keep.get(k) in (None, "", []) and k not in fill and v not in (None, "", []):
                fill[k] = v
    aliases = sorted({o.get("name") for o in others if o.get("name") and o.get("name") != keep.get("name")} | set(keep.get("aliases") or [])) \
        if obj in ("company", "organization") else None
    sets = {**fill, "updated_at": now}
    if aliases:
        sets["aliases"] = aliases[:50]
    if keep.get("placeholder") and not all(o.get("placeholder") for o in others):
        sets["placeholder"] = False
    await coll.update_one({"id": keep_id}, {"$set": sets})
    await coll.update_many({"id": {"$in": merge_ids}}, {"$set": {"merged_into": keep_id, "merged_at": now, "merged_by": user.get("email"), "in_source": False}})
    if obj in ("deal", "company", "contact"):
        await db.crm_external_ids.update_many({"obj": obj, "markhub_id": {"$in": merge_ids}}, {"$set": {"markhub_id": keep_id, "claimed_by": "manual",
                                                                                                        "claimed_at": now}})
    # Links: those pointing at or from merged records now use the kept one (duplicates collapse).
    moved = 0
    for side in ("from", "to"):
        async for r in db.crm_links.find({f"{side}.id": {"$in": merge_ids}}, {"_id": 0}):
            other_side = "to" if side == "from" else "from"
            dup = await db.crm_links.find_one({"kind": r["kind"], f"{side}.id": keep_id, f"{other_side}.id": r[other_side]["id"], "origin": r.get("origin")})
            if dup or r[other_side]["id"] == keep_id:
                await db.crm_links.delete_one({"id": r["id"]})
            else:
                await db.crm_links.update_one({"id": r["id"]}, {"$set": {f"{side}.id": keep_id}})
                moved += 1
    deal_ids: List[str] = []
    contact_ids: List[str] = []
    account_ids: List[str] = []
    if obj == "company":
        await db.crm_deals.update_many({"company_id": {"$in": merge_ids}}, {"$set": {"company_id": keep_id}})
        contact_ids = [c["id"] async for c in db.crm_contacts.find({"company_id": {"$in": merge_ids}}, {"_id": 0, "id": 1})]
        for cid in contact_ids:  # implicit links: the person now works at the kept account, as a manual choice
            await set_link("contact_account", cid, keep_id, user)
        deal_ids = [d["id"] async for d in db.crm_deals.find({"company_id": keep_id}, {"_id": 0, "id": 1})]
        account_ids = [keep_id]
    elif obj == "contact":
        deal_ids = [d["id"] async for d in db.crm_deals.find({"contact_ids": {"$in": merge_ids + [keep_id]}}, {"_id": 0, "id": 1})]
        contact_ids = [keep_id]
    elif obj == "organization":
        account_ids = [r["from"]["id"] async for r in db.crm_links.find({"kind": "account_org", "to.id": keep_id}, {"_id": 0, "from": 1})]
    await _after_change(deal_ids=deal_ids, contact_ids=contact_ids, account_ids=account_ids)
    return {"kept": keep_id, "merged": merge_ids, "links_moved": moved}


# --- API: models -------------------------------------------------------------------------------------------------------------

class OrgIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    domain: Optional[str] = Field(default=None, max_length=200)
    owner: Optional[str] = Field(default=None, max_length=120)
    industry: Optional[str] = Field(default=None, max_length=120)
    notes: Optional[str] = Field(default=None, max_length=2000)
    account_ids: Optional[List[str]] = None


class AccountIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=300)
    domain: Optional[str] = Field(default=None, max_length=200)
    country: Optional[str] = Field(default=None, max_length=80)
    region: Optional[str] = Field(default=None, max_length=80)
    owner: Optional[str] = Field(default=None, max_length=120)
    industry: Optional[str] = Field(default=None, max_length=120)
    segment: Optional[str] = Field(default=None, max_length=80)
    organization_id: Optional[str] = Field(default=None, max_length=60)
    force: bool = False


class MergeIn(BaseModel):
    keep_id: str = Field(max_length=60)
    merge_ids: List[str] = Field(min_length=1, max_length=50)


class ContactIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    email: Optional[str] = Field(default=None, max_length=200)
    title: Optional[str] = Field(default=None, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=60)
    country: Optional[str] = Field(default=None, max_length=80)
    owner: Optional[str] = Field(default=None, max_length=120)
    company_id: Optional[str] = Field(default=None, max_length=60)
    force: bool = False


class Ref(BaseModel):
    obj: Literal["deal", "company", "contact", "organization"]
    id: str = Field(max_length=60)


class LinkIn(BaseModel):
    kind: Literal["deal_account", "deal_contact", "contact_account", "account_org"]
    from_: Ref = Field(alias="from")
    to: Ref
    role: Optional[str] = Field(default=None, max_length=40)
    primary: Optional[bool] = None

    model_config = {"populate_by_name": True}


class LinkPatch(BaseModel):
    pinned: Optional[bool] = None
    role: Optional[str] = Field(default=None, max_length=40)
    primary: Optional[bool] = None


class ReviewIn(BaseModel):
    action: Literal["accept", "reject", "pick"]
    to_id: Optional[str] = Field(default=None, max_length=60)


class RepairIn(BaseModel):
    dry_run: bool = True


def _country(v: Optional[str]) -> Optional[str]:
    return cm.country(v) if v else None


async def _dup_accounts(name: Optional[str], domain: Optional[str], country: Optional[str]) -> List[dict]:
    q = []
    if domain:
        q.append({"domain": domain})
    if name:
        q.append({"key": cm.company_key(name)})
    if not q:
        return []
    out = []
    async for a in _db().crm_companies.find({"$or": q, "merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "name": 1, "domain": 1, "country": 1}).limit(20):
        if not country or not a.get("country") or a["country"] == country:
            out.append(a)
    return out


async def _new_account(body: AccountIn, user: dict, organization_id: Optional[str] = None) -> dict:
    if not body.name:
        raise HTTPException(status_code=422, detail="An account needs a name")
    dom = cm.domain_of(body.domain) if body.domain else None
    country = _country(body.country)
    if not body.force:
        dups = await _dup_accounts(body.name, dom, country)
        if dups:
            raise HTTPException(status_code=409, detail={"message": "An account like this already exists. Open it, or create anyway.", "duplicates": dups})
    key = cm.company_key(body.name)
    doc = _compact({"id": _id(), "name": body.name.strip(), "key": key, "domain": dom, "country": country,
                    "region": body.region or (cm.region(None, country) if country else None), "owner": body.owner, "owner_active": True,
                    "industry": body.industry, "segment": body.segment, "origin": "markhub", "source": "markhub", "in_source": True,
                    "fingerprints": cm.fingerprints("company", {"domain": dom, "key": key}), "match_key": f"markhub:{_id()}",
                    "created_by_markhub": user.get("email"), "first_seen_at": now_iso(), "synced_at": now_iso(), "quality": "partial", "version": 1})
    await _db().crm_companies.insert_one(dict(doc))
    import crm_push
    await crm_push.record("company", doc, "create", by=user.get("email"))
    org = organization_id or body.organization_id
    if org:
        if not await _db().crm_organizations.find_one({"id": org, "merged_into": {"$exists": False}}):
            raise HTTPException(status_code=404, detail="Company not found")
        await set_link("account_org", doc["id"], org, user)
        await refresh_org_cache([doc["id"]])
    cache.bump("crm")
    return await _db().crm_companies.find_one({"id": doc["id"]}, {"_id": 0})


async def _org_detail(o: dict, user: dict) -> dict:
    import crm
    db = _db()
    sc = await crm.scope_for(user)
    accs = await db.crm_companies.find({"organization_id": o["id"], "merged_into": {"$exists": False}}, {"_id": 0, "extra": 0, "description": 0}).to_list(500)
    accs = [a for a in accs if await company_visible(a, user, sc)]
    ids = {a["id"] for a in accs}
    deals = [crm._deal_row(d) for d in await crm.deals_for(user) if d.get("company_id") in ids]
    by_geo: Dict[str, dict] = {}
    for a in accs:
        g = by_geo.setdefault(a.get("country") or "Not recorded", {"country": a.get("country") or "Not recorded", "accounts": 0, "open_amount": 0.0,
                                                                   "won_amount": 0.0, "deal_count": 0})
        g["accounts"] += 1
        g["open_amount"] += a.get("open_amount") or 0
        g["won_amount"] += a.get("won_amount") or 0
        g["deal_count"] += a.get("deal_count") or 0
    contacts = await db.crm_contacts.count_documents({"company_id": {"$in": list(ids)}, "deleted": {"$ne": True}}) if ids else 0
    return {"organization": o, "accounts": accs, "deals": deals, "by_geography": sorted(by_geo.values(), key=lambda g: -g["open_amount"]),
            "totals": {**crm.measure([(d, 1.0) for d in await crm.deals_for(user) if d.get("company_id") in ids]), "accounts": len(accs), "contacts": contacts},
            "links": await links_for("organization", o["id"])}


# --- API: companies (organisations) --------------------------------------------------------------------------------------------

@router.get("/organizations")
async def list_organizations(user: dict = Depends(get_current_admin), q: Optional[str] = None, include_suggested: bool = False,
                             page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    import crm
    db = _db()
    query: dict = {"merged_into": {"$exists": False}}
    if not include_suggested:
        query["suggested"] = {"$ne": True}
    if q:
        query["name"] = {"$regex": re.escape(q.strip()), "$options": "i"}
    sc = await crm.scope_for(user)
    rows = await db.crm_organizations.find(query, {"_id": 0}).sort("name", 1).to_list(5000)
    agg: Dict[str, dict] = defaultdict(lambda: {"accounts": 0, "open_amount": 0.0, "won_amount": 0.0, "countries": set()})
    async for a in db.crm_companies.find({"organization_id": {"$in": [r["id"] for r in rows]}}, {"_id": 0, "organization_id": 1, "open_amount": 1,
                                                                                                   "won_amount": 1, "country": 1, "owner": 1, "id": 1}):
        g = agg[a["organization_id"]]
        g["accounts"] += 1
        g["open_amount"] += a.get("open_amount") or 0
        g["won_amount"] += a.get("won_amount") or 0
        if a.get("country"):
            g["countries"].add(a["country"])
    if sc["scope"] != "all":
        rows = [r for r in rows if await org_visible(r, user, sc)]
    out = []
    for r in rows:
        g = agg.get(r["id"]) or {"accounts": 0, "open_amount": 0.0, "won_amount": 0.0, "countries": set()}
        out.append({**r, "accounts": g["accounts"], "open_amount": round(g["open_amount"], 2), "won_amount": round(g["won_amount"], 2),
                    "countries": sorted(g["countries"])})
    return {"total": len(out), "page": page, "per_page": per_page, "organizations": out[(page - 1) * per_page: page * per_page]}


@router.post("/organizations", status_code=201, dependencies=[can_work])
async def create_organization(body: OrgIn, user: dict = Depends(get_current_admin)):
    if not body.name:
        raise HTTPException(status_code=422, detail="A company needs a name")
    doc = _compact({"id": _id(), "name": body.name.strip(), "key": cm.company_key(body.name), "domain": cm.domain_of(body.domain) if body.domain else None,
                    "owner": body.owner, "industry": body.industry, "notes": body.notes, "origin": "markhub", "created_by": user.get("email"),
                    "created_at": now_iso()})
    await _db().crm_organizations.insert_one(dict(doc))
    for aid in body.account_ids or []:
        await _get("company", aid, user)
        await set_link("account_org", aid, doc["id"], user)
    if body.account_ids:
        await refresh_org_cache(body.account_ids)
    cache.bump("crm")
    return await _org_detail(doc, user)


@router.get("/organizations/{org_id}")
async def get_organization(org_id: str, user: dict = Depends(get_current_admin)):
    o = await _get("organization", org_id, user, {"_id": 0})
    return await _org_detail(o, user)


@router.patch("/organizations/{org_id}", dependencies=[can_work])
async def patch_organization(org_id: str, body: OrgIn, user: dict = Depends(get_current_admin)):
    o = await _get("organization", org_id, user, {"_id": 0})
    sets = {k: v for k, v in body.model_dump(exclude={"account_ids"}, exclude_none=True).items()}
    if "domain" in sets:
        sets["domain"] = cm.domain_of(sets["domain"]) if sets["domain"] else ""
    if sets.get("name"):
        sets["key"] = cm.company_key(sets["name"])
    unset = {k: "" for k, v in sets.items() if v == ""}
    sets = {k: v for k, v in sets.items() if v != ""}
    if o.get("suggested"):
        unset["suggested"] = ""
    await _db().crm_organizations.update_one({"id": org_id}, {**({"$set": {**sets, "updated_at": now_iso()}}), **({"$unset": unset} if unset else {})})
    for aid in body.account_ids or []:
        await _get("company", aid, user)
        await set_link("account_org", aid, org_id, user)
    if body.account_ids:
        await refresh_org_cache(body.account_ids)
    cache.bump("crm")
    return await _org_detail(await _db().crm_organizations.find_one({"id": org_id}, {"_id": 0}), user)


@router.post("/organizations/{org_id}/accounts", status_code=201, dependencies=[can_work])
async def create_org_account(org_id: str, body: AccountIn, user: dict = Depends(get_current_admin)):
    """A new account of this company in another geography."""
    o = await _get("organization", org_id, user, {"_id": 0})
    if not body.country:
        raise HTTPException(status_code=422, detail="Pick the account's country")
    if not body.name:
        body.name = o["name"]
    if not body.domain and o.get("domain"):
        body.domain = o["domain"]
    return await _new_account(body, user, organization_id=org_id)


@router.post("/organizations/merge", dependencies=[can_work])
async def merge_organizations(body: MergeIn, user: dict = Depends(get_current_admin)):
    return await merge_records("organization", body.keep_id, body.merge_ids, user)


# --- API: accounts ------------------------------------------------------------------------------------------------------------

@router.post("/companies", status_code=201, dependencies=[can_work])
async def create_account(body: AccountIn, user: dict = Depends(get_current_admin)):
    return await _new_account(body, user)


@router.post("/companies/merge", dependencies=[can_work])
async def merge_accounts(body: MergeIn, user: dict = Depends(get_current_admin)):
    return await merge_records("company", body.keep_id, body.merge_ids, user)


@router.patch("/companies/{company_id}", dependencies=[can_work])
async def patch_account(company_id: str, body: AccountIn, user: dict = Depends(get_current_admin)):
    a = await _get("company", company_id, user, {"_id": 0})
    vals = body.model_dump(exclude={"force", "organization_id"}, exclude_none=True)
    sets: dict = {}
    for k, v in vals.items():
        if k == "domain":
            v = cm.domain_of(v) if v else ""
        elif k == "country":
            v = _country(v) or ""
        sets[k] = v
    if sets.get("name"):
        sets["key"] = cm.company_key(sets["name"])
    if "country" in sets and "region" not in sets and sets["country"]:
        sets["region"] = cm.region(None, sets["country"])
    if {"domain", "key"} & set(sets):
        sets["fingerprints"] = cm.fingerprints("company", {"domain": sets.get("domain", a.get("domain")), "key": sets.get("key", a.get("key"))})
    if a.get("placeholder") and (sets.get("domain") or sets.get("country")):
        sets["placeholder"] = ""  # someone filled it in: it is a real account now
    unset = {k: "" for k, v in sets.items() if v in ("", None)}
    sets = {k: v for k, v in sets.items() if v not in ("", None)}
    local = dict(a.get("local_edits") or {})
    changed = [k for k in list(sets) + list(unset) if k in ("name", "owner", "domain", "country", "industry") and (sets.get(k) or None) != (a.get(k) or None)]
    for k in changed:
        prev = local.get(k)
        local[k] = {"value": sets.get(k), "from": prev["from"] if prev and "from" in prev else a.get(k), "at": now_iso(), "by": user.get("email")}
    sets["local_edits"] = local
    if changed:
        sets["version"] = int(a.get("version") or 0) + 1
    await _db().crm_companies.update_one({"id": company_id}, {"$set": {**sets, "updated_at": now_iso()}, **({"$unset": unset} if unset else {})})
    if changed:
        import crm_push
        await crm_push.record("company", {**a, **sets, **{k: None for k in unset}}, "update", changed, user.get("email"))
    if body.organization_id is not None:
        if body.organization_id:
            await _get("organization", body.organization_id, user, {"_id": 0})
            await set_link("account_org", company_id, body.organization_id, user)
        else:
            await _db().crm_links.update_many({"kind": "account_org", "from.id": company_id, "status": "active"}, {"$set": {"status": "rejected", "at": now_iso()}})
        await refresh_org_cache([company_id])
    cache.bump("crm")
    if {"owner", "domain", "country"} & set(vals):
        await _after_change(heavy=True)
    return await _db().crm_companies.find_one({"id": company_id}, {"_id": 0})


# --- API: contacts ------------------------------------------------------------------------------------------------------------

@router.post("/contacts", status_code=201, dependencies=[can_work])
async def create_contact(body: ContactIn, user: dict = Depends(get_current_admin)):
    if not body.name:
        raise HTTPException(status_code=422, detail="A contact needs a name")
    if not body.company_id:
        raise HTTPException(status_code=422, detail="Pick the contact's account")
    acc = await _get("company", body.company_id, user, {"_id": 0})
    email = cm.email(body.email) if body.email else None
    if body.email and not email:
        raise HTTPException(status_code=422, detail="That email address doesn't look right")
    if email and not body.force:
        dup = await _db().crm_contacts.find_one({"email": email, "merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "name": 1, "email": 1, "company_id": 1})
        if dup:
            raise HTTPException(status_code=409, detail={"message": "A contact with this email already exists.", "duplicates": [dup]})
    country = _country(body.country) or acc.get("country")
    doc = _compact({"id": _id(), "name": body.name.strip(), "email": email, "email_domain": cm.domain_of(email) if email else None, "title": body.title,
                    "country": country, "region": cm.region(None, country) if country else None, "owner": body.owner or acc.get("owner") or user.get("name"),
                    "owner_active": True, "company_name": acc.get("name"), "company_key": acc.get("key") or cm.company_key(acc.get("name")),
                    "company_id": acc["id"], "company_link": {"origin": "manual", "confidence": 1.0}, "origin": "markhub", "source": "markhub",
                    "in_source": True, "created_by_markhub": user.get("email"), "created_date": now_iso()[:10], "first_seen_at": now_iso(),
                    "synced_at": now_iso(), "quality": "partial", "version": 1})
    doc["fingerprints"] = cm.fingerprints("contact", {**doc, "phone": body.phone})
    doc["match_key"] = doc["fingerprints"][0] if doc["fingerprints"] else f"markhub:{doc['id']}"
    await _db().crm_contacts.insert_one(dict(doc))
    await set_link("contact_account", doc["id"], acc["id"], user)
    import crm_push
    await crm_push.record("contact", doc, "create", by=user.get("email"))
    cache.bump("crm")
    return await _db().crm_contacts.find_one({"id": doc["id"]}, {"_id": 0})


@router.post("/contacts/merge", dependencies=[can_work])
async def merge_contacts(body: MergeIn, user: dict = Depends(get_current_admin)):
    return await merge_records("contact", body.keep_id, body.merge_ids, user)


@router.patch("/contacts/{contact_id}", dependencies=[can_work])
async def patch_contact(contact_id: str, body: ContactIn, user: dict = Depends(get_current_admin)):
    c = await _get("contact", contact_id, user, {"_id": 0})
    sets: dict = {}
    for k in ("name", "title", "owner"):
        v = getattr(body, k)
        if v is not None:
            sets[k] = v.strip()
    if body.country is not None:
        sets["country"] = _country(body.country) or ""
    if body.email is not None:
        e = cm.email(body.email) if body.email else ""
        if body.email and not e:
            raise HTTPException(status_code=422, detail="That email address doesn't look right")
        sets["email"], sets["email_domain"] = e, (cm.domain_of(e) if e else "")
    moved = body.company_id is not None and body.company_id != c.get("company_id")
    if moved and body.company_id:
        acc = await _get("company", body.company_id, user, {"_id": 0})
        hist = [*(c.get("company_history") or []), {"company_id": c.get("company_id"), "until": now_iso()[:10], "by": user.get("email")}][-20:]
        sets.update({"company_history": hist, "company_name": acc.get("name")})
    local = dict(c.get("local_edits") or {})
    changed = [k for k in ("name", "title", "owner", "email", "country") if k in sets and (sets[k] or None) != (c.get(k) or None)]
    for k in changed:
        prev = local.get(k)
        local[k] = {"value": sets[k] or None, "from": prev["from"] if prev and "from" in prev else c.get(k), "at": now_iso(), "by": user.get("email")}
    sets["local_edits"] = local
    if moved:
        changed.append("company_id")
    if changed:
        sets["version"] = int(c.get("version") or 0) + 1
    unset = {k: "" for k, v in sets.items() if v in ("", None)}
    sets = {k: v for k, v in sets.items() if v not in ("", None)}
    await _db().crm_contacts.update_one({"id": contact_id}, {"$set": {**sets, "updated_at": now_iso()}, **({"$unset": unset} if unset else {})})
    if changed:
        import crm_push
        await crm_push.record("contact", {**c, **sets, **{k: None for k in unset}, **({"company_id": body.company_id or None} if moved else {})},
                              "update", changed, user.get("email"))
    if moved:
        if body.company_id:
            await set_link("contact_account", contact_id, body.company_id, user)
        else:  # "no account": the current choice is rejected so it is not proposed again
            if c.get("company_id"):
                await _reject_current("contact_account", contact_id, c["company_id"], user)
            await _db().crm_links.update_many({"kind": "contact_account", "from.id": contact_id, "origin": "manual", "status": "active"},
                                              {"$set": {"status": "rejected", "at": now_iso()}})
        await _touch("contact_account", contact_id)
    cache.bump("crm")
    return await _db().crm_contacts.find_one({"id": contact_id}, {"_id": 0})


async def _reject_current(kind: str, fid: str, tid: str, user: dict) -> None:
    """Remember that this auto or Digiprise link is wrong, so it is not made again."""
    db = _db()
    row = await db.crm_links.find_one({"kind": kind, "from.id": fid, "to.id": tid, "origin": {"$ne": "manual"}}, {"_id": 0})
    if row:
        await db.crm_links.update_one({"id": row["id"]}, {"$set": {"status": "rejected", "at": now_iso(), "rejected_by": user.get("email")}})
        return
    origin = "auto"
    if kind == "contact_account":
        c = await db.crm_contacts.find_one({"id": fid}, {"_id": 0, "company_link": 1})
        origin = ((c or {}).get("company_link") or {}).get("origin") or "auto"
        origin = origin if origin in ("auto", "digiprise") else "auto"
    fo, to = KINDS[kind]
    await db.crm_links.insert_one({"id": _id(), "kind": kind, "from": {"obj": fo, "id": fid}, "to": {"obj": to, "id": tid}, "origin": origin,
                                   "status": "rejected", "rejected_by": user.get("email"), "at": now_iso()})


# --- API: links and the Needs linking queue ---------------------------------------------------------------------------------------

def _parse_entity(entity: Optional[str], obj: Optional[str], oid: Optional[str]) -> Tuple[str, str]:
    if entity and ":" in entity:
        obj, oid = entity.split(":", 1)
    if obj not in COLL or not oid:
        raise HTTPException(status_code=422, detail="Say which record: entity=deal:<id>, company:<id>, contact:<id> or organization:<id>")
    return obj, oid


@router.get("/links")
async def get_links(entity: Optional[str] = None, obj: Optional[str] = None, id: Optional[str] = None, user: dict = Depends(get_current_admin)):
    o, i = _parse_entity(entity, obj, id)
    await _get(o, i, user, {"_id": 0, "id": 1, "owner": 1, "account_owner": 1, "company_id": 1, "contact_ids": 1, "merged_into": 1})
    return {"links": await links_for(o, i)}


@router.post("/links", status_code=201, dependencies=[can_work])
async def create_link(body: LinkIn, user: dict = Depends(get_current_admin)):
    fo, to = KINDS[body.kind]
    if body.from_.obj != fo or body.to.obj != to:
        raise HTTPException(status_code=422, detail=f"A {body.kind} link goes from a {fo} to a {to}")
    if body.role and body.role not in ROLES:
        raise HTTPException(status_code=422, detail="Unknown role")
    await _get(fo, body.from_.id, user)
    await _get(to, body.to.id, user)
    if body.kind == "deal_contact":
        c = await _db().crm_contacts.find_one({"id": body.to.id}, {"_id": 0, "deleted": 1})
        if (c or {}).get("deleted"):
            raise HTTPException(status_code=422, detail="This contact was deleted in Digiprise")
    doc = await set_link(body.kind, body.from_.id, body.to.id, user, role=body.role, primary=body.primary)
    await _touch(body.kind, body.from_.id)
    return _link_out(doc)


async def _link_or_404(link_id: str, user: dict) -> dict:
    if link_id.startswith("implicit:"):
        cid = link_id.split(":", 1)[1]
        c = await _get("contact", cid, user, {"_id": 0})
        if not c.get("company_id"):
            raise HTTPException(status_code=404, detail="Link not found")
        lk = c.get("company_link") or {}
        return {"id": link_id, "kind": "contact_account", "from": {"obj": "contact", "id": cid}, "to": {"obj": "company", "id": c["company_id"]},
                "origin": lk.get("origin") or "auto", "status": "active", "implicit": True}
    r = await _db().crm_links.find_one({"id": link_id}, {"_id": 0})
    if not r:
        raise HTTPException(status_code=404, detail="Link not found")
    await _get(r["from"]["obj"], r["from"]["id"], user, {"_id": 0, "id": 1, "owner": 1, "account_owner": 1, "company_id": 1, "merged_into": 1})
    return r


@router.patch("/links/{link_id}", dependencies=[can_work])
async def patch_link(link_id: str, body: LinkPatch, user: dict = Depends(get_current_admin)):
    r = await _link_or_404(link_id, user)
    if body.role and body.role not in ROLES:
        raise HTTPException(status_code=422, detail="Unknown role")
    if r.get("implicit") or r.get("origin") != "manual":
        # Pinning, a role or primary on an auto or Digiprise link makes it the person's own choice.
        doc = await set_link(r["kind"], r["from"]["id"], r["to"]["id"], user, role=body.role, primary=body.primary)
        if body.pinned is False:
            await _db().crm_links.update_one({"id": doc["id"]}, {"$unset": {"pinned": ""}})
    else:
        sets, unset = {"at": now_iso()}, {}
        if body.pinned is not None:
            (sets if body.pinned else unset).update({"pinned": True} if body.pinned else {"pinned": ""})
        if body.role is not None:
            (sets if body.role else unset).update({"role": body.role} if body.role else {"role": ""})
        if body.primary is not None:
            if body.primary:
                await _db().crm_links.update_many({"kind": r["kind"], "from.id": r["from"]["id"], "primary": True}, {"$unset": {"primary": ""}})
                sets["primary"] = True
            else:
                unset["primary"] = ""
        await _db().crm_links.update_one({"id": link_id}, {"$set": sets, **({"$unset": unset} if unset else {})})
        doc = await _db().crm_links.find_one({"id": link_id}, {"_id": 0})
    await _touch(r["kind"], r["from"]["id"])
    return _link_out(await _db().crm_links.find_one({"id": doc["id"]}, {"_id": 0}))


@router.delete("/links/{link_id}", dependencies=[can_work])
async def delete_link(link_id: str, user: dict = Depends(get_current_admin)):
    """Unlink. A manual link is removed; an auto or Digiprise link is marked rejected so it is not made again."""
    r = await _link_or_404(link_id, user)
    if r.get("origin") == "manual" and not r.get("implicit"):
        await _db().crm_links.delete_one({"id": link_id})
    else:
        await _reject_current(r["kind"], r["from"]["id"], r["to"]["id"], user)
    await _touch(r["kind"], r["from"]["id"])
    return {"ok": True}


@router.get("/review/links")
async def review_links(user: dict = Depends(get_current_admin), kind: Optional[str] = None, page: int = Query(1, ge=1),
                       per_page: int = Query(50, ge=1, le=200)):
    """Needs linking: suggestions waiting for a person, and deals parked on a placeholder account, grouped per record."""
    import crm
    db = _db()
    sc = await crm.scope_for(user)
    rows: List[dict] = []
    for k, cap in (("deal_account", 5000), ("deal_contact", 5000), ("account_org", 2000), ("contact_account", 20000)):  # deals first
        if not kind or kind == k:
            rows += await db.crm_links.find({"status": "suggested", "kind": k}, {"_id": 0}).sort("at", -1).to_list(cap)
    ph = [c["id"] async for c in db.crm_companies.find({"$or": [{"placeholder": True}, {"created_from": "deal"}], "merged_into": {"$exists": False}},
                                                       {"_id": 0, "id": 1})]
    if (not kind or kind == "deal_account") and ph:
        rows += await db.crm_links.find({"kind": "deal_account", "status": "active", "to.id": {"$in": ph}}, {"_id": 0}).to_list(5000)
    groups: Dict[Tuple[str, str], dict] = {}
    for r in rows:
        g = groups.setdefault((r["kind"], r["from"]["id"]), {"kind": r["kind"], "from": r["from"], "suggestions": [], "current": None})
        if r.get("status") == "active":
            g["current"] = r
        else:
            g["suggestions"].append(r)
    order = {"deal_account": 0, "deal_contact": 1, "account_org": 2, "contact_account": 3}
    # People first who matter now: with deals in Digiprise, then the most recently active (most of a large contact queue
    # has neither: on the export of 16 Dec 2026, 23 of about 6,000).
    cids = [g["from"]["id"] for g in groups.values() if g["kind"] == "contact_account"]
    people: Dict[str, dict] = {}
    for i in range(0, len(cids), 5000):
        async for c in db.crm_contacts.find({"id": {"$in": cids[i:i + 5000]}}, {"_id": 0, "id": 1, "deal_count_source": 1, "last_activity": 1}):
            people[c["id"]] = c
    items = sorted(groups.values(), key=lambda g: (people.get(g["from"]["id"]) or {}).get("last_activity") or "", reverse=True)
    items.sort(key=lambda g: (order.get(g["kind"], 9), not ((people.get(g["from"]["id"]) or {}).get("deal_count_source") or 0) > 0))
    if sc["scope"] != "all":
        keep = []
        for g in items:
            doc = await db[COLL[g["from"]["obj"]]].find_one({"id": g["from"]["id"]}, {"_id": 0, "id": 1, "owner": 1, "account_owner": 1, "company_id": 1})
            if await VISIBLE[g["from"]["obj"]](doc, user, sc):
                keep.append(g)
        items = keep
    total = len(items)
    items = items[(page - 1) * per_page: page * per_page]
    names = await _names([(g["from"]["obj"], g["from"]["id"]) for g in items] +
                         [(s["to"]["obj"], s["to"]["id"]) for g in items for s in g["suggestions"] + ([g["current"]] if g["current"] else [])])
    for g in items:
        g["from"] = {**g["from"], **{k: v for k, v in (names.get(g["from"]["id"]) or {}).items() if k != "id"}}
        g["suggestions"] = sorted(({**_link_out(s), "to": {**s["to"], **{k: v for k, v in (names.get(s["to"]["id"]) or {}).items() if k != "id"}}}
                                   for s in g["suggestions"]), key=lambda s: -(s.get("confidence") or 0))
        if g["current"]:
            g["current"] = {**_link_out(g["current"]), "to": {**g["current"]["to"], **{k: v for k, v in (names.get(g["current"]["to"]["id"]) or {}).items()
                                                                                       if k != "id"}}}
        g["id"] = (g["suggestions"][0]["id"] if g["suggestions"] else g["current"]["id"])
    return {"total": total, "page": page, "per_page": per_page, "items": items}


@router.post("/review/links/{link_id}", dependencies=[can_work])
async def review_link(link_id: str, body: ReviewIn, user: dict = Depends(get_current_admin)):
    """accept a suggestion (it becomes your link), reject it (never proposed again), or pick another record."""
    r = await _link_or_404(link_id, user)
    db = _db()
    if body.action == "accept":
        if r.get("status") == "active" and not r.get("implicit"):
            raise HTTPException(status_code=409, detail="Pick the account for this deal")
        if r["kind"] in SINGLE:  # the other suggestions for this record are answered too
            await db.crm_links.update_many({"kind": r["kind"], "from.id": r["from"]["id"], "status": "suggested", "origin": "auto", "id": {"$ne": r["id"]}},
                                           {"$set": {"status": "rejected", "at": now_iso(), "rejected_by": user.get("email")}})
        doc = await set_link(r["kind"], r["from"]["id"], r["to"]["id"], user)
        if r["kind"] == "account_org":
            await db.crm_organizations.update_one({"id": r["to"]["id"]}, {"$unset": {"suggested": ""}})
    elif body.action == "reject":
        await db.crm_links.update_one({"id": link_id}, {"$set": {"status": "rejected", "at": now_iso(), "rejected_by": user.get("email")}})
        doc = None
    else:
        if not body.to_id:
            raise HTTPException(status_code=422, detail="Pick a record")
        await _get(KINDS[r["kind"]][1], body.to_id, user, {"_id": 0})
        await db.crm_links.update_many({"kind": r["kind"], "from.id": r["from"]["id"], "status": "suggested", "origin": "auto", "to.id": {"$ne": body.to_id}},
                                       {"$set": {"status": "rejected", "at": now_iso(), "rejected_by": user.get("email")}})
        doc = await set_link(r["kind"], r["from"]["id"], body.to_id, user)
    await _touch(r["kind"], r["from"]["id"])
    return {"ok": True, "link": _link_out(doc) if doc else None}


# --- API: repair -------------------------------------------------------------------------------------------------------------

@router.post("/repair/links", status_code=202, dependencies=[admin_only])
async def start_repair(body: RepairIn, user: dict = Depends(get_current_admin)):
    db = _db()
    if await db.crm_repair_runs.find_one({"status": {"$in": ["queued", "running", "undo_queued", "undoing"]}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A repair is already running. Wait for it to finish.")
    run = {"id": _id(), "kind": "links", "dry_run": body.dry_run, "status": "queued", "by": user.get("email"), "created_at": now_iso()}
    await db.crm_repair_runs.insert_one(dict(run))
    if os.environ.get("OPS_LOOP", "1") != "0":
        kick_repairs()
    return run


@router.get("/repair/runs")
async def repair_runs(user: dict = Depends(get_current_admin)):
    runs = await _db().crm_repair_runs.find({}, {"_id": 0}).sort("created_at", -1).to_list(50)
    latest = {}  # per kind (links, products): only the newest applied run can be undone
    for r in runs:
        r.setdefault("kind", "links")
        if not r.get("dry_run") and r.get("status") in ("done", "failed"):
            latest.setdefault(r["kind"], r["id"])
    for r in runs:
        r["can_undo"] = latest.get(r["kind"]) == r["id"]
    return {"runs": runs}


@router.get("/repair/runs/{run_id}")
async def repair_run(run_id: str, user: dict = Depends(get_current_admin)):
    r = await _db().crm_repair_runs.find_one({"id": run_id}, {"_id": 0})
    if not r:
        raise HTTPException(status_code=404, detail="Run not found")
    return r


@router.post("/repair/runs/{run_id}/undo", status_code=202, dependencies=[admin_only])
@router.post("/repair/links/{run_id}/undo", status_code=202, dependencies=[admin_only], include_in_schema=False)
async def undo_repair(run_id: str, user: dict = Depends(get_current_admin)):
    db = _db()
    r = await db.crm_repair_runs.find_one({"id": run_id}, {"_id": 0})
    if not r or r.get("dry_run"):
        raise HTTPException(status_code=404, detail="Run not found")
    if r.get("status") not in ("done", "failed"):
        raise HTTPException(status_code=409, detail="Only a finished run can be undone")
    same_kind = {"kind": "products"} if r.get("kind") == "products" else {"kind": {"$ne": "products"}}
    later = await db.crm_repair_runs.find_one({"dry_run": False, "status": {"$in": ["done", "failed", "running", "queued"]}, "created_at": {"$gt": r["created_at"]},
                                               **same_kind}, {"_id": 1})
    if later:
        raise HTTPException(status_code=409, detail="Undo the newer run first")
    await db.crm_repair_runs.update_one({"id": run_id}, {"$set": {"status": "undo_queued", "undo_by": user.get("email")}})
    if os.environ.get("OPS_LOOP", "1") != "0":
        kick_repairs()
    return {"id": run_id, "status": "undo_queued"}
