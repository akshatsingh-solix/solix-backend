"""Sales people: add, edit, hand over and remove, with a history of who owned what.

Settings → Sales people is the list accounts and leads are routed to (`settings{key:"team"}.members`). This module
is the only place a person joins or leaves it from the UI, so nothing they hold is ever dropped on the floor:

* **Add** a person (name, email, and optionally their role, region and BDR from the territory roster).
* **Edit** a person: a corrected email or name follows them onto every account, lead, territory entry and BDR link.
* **Hand over** (someone leaves, or a book moves): every account and lead they own, every lead they support as BDR,
  and every place the territory table names them (region lead, states, California split, countries, named accounts,
  open-seat cover, the roster's BDR and reporting lines) moves to an existing rep or to a new person added in the
  same step. They come off the team and are kept in `former` with who took over and what moved.
* **Remove** a person who holds nothing. Someone who still owns work must be handed over first (409 says what).

Every change of owner, by a person, by routing or by a hand-over, is written to `owner_history`
(entity, record, from, to, reason, who, when), so the history of whom a record was assigned to survives any of the
above. `people_log` records the team changes themselves.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Dict, Iterable, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field

import cache
import database
import radar_model as rm
from auth import get_current_admin, require_roles
from database import now_iso

router = APIRouter(prefix="/api/admin/people", tags=["people"], dependencies=[Depends(get_current_admin)])
admin_only = Depends(require_roles("admin"))

ROLE_LABELS = {"gvp": "GVP", "vp": "Region lead", "ae": "Account executive", "named": "Named accounts", "overlay": "Overlay", "bdr": "BDR", "other": "Other"}


def _db():
    return database.db


# --- History -------------------------------------------------------------------------------------------------------

def history_row(entity: str, record: dict, from_email: Optional[str], from_name: Optional[str], to_email: Optional[str], to_name: Optional[str],
                reason: str, by: str, field: str = "owner") -> dict:
    return {"id": str(uuid.uuid4()), "entity": entity, "record_id": record.get("id"), "record_name": record.get("name") or record.get("email"),
            "field": field, "from_email": from_email or None, "from_name": from_name or None, "to_email": to_email or None, "to_name": to_name or None,
            "reason": reason, "by": by, "at": now_iso()}


async def record_history(rows: Iterable[dict]) -> int:
    rows = [r for r in rows if (r.get("from_email") or None) != (r.get("to_email") or None) or (r.get("from_name") or None) != (r.get("to_name") or None)]
    if rows:
        await _db().owner_history.insert_many([dict(r) for r in rows])
    return len(rows)


async def log(event: str, by: str, **detail) -> None:
    await _db().people_log.insert_one({"id": str(uuid.uuid4()), "event": event, "by": by, "at": now_iso(), **detail})


# --- Team and territory helpers --------------------------------------------------------------------------------------

async def _team_doc() -> dict:
    return await _db().settings.find_one({"key": "team"}, {"_id": 0}) or {}


async def _save_team(members: List[dict], former: Optional[List[dict]] = None) -> None:
    sets = {"members": members, "updated_at": now_iso()}
    if former is not None:
        sets["former"] = former[-200:]
    await _db().settings.update_one({"key": "team"}, {"$set": sets}, upsert=True)
    cache.bump("radar_ctx")
    cache.bump("internal")
    cache.bump("crm")  # CRM owners, managers and team scope read the team (crm.people_map)


def _find(members: List[dict], email: str) -> Optional[dict]:
    email = (email or "").strip().lower()
    return next((m for m in members if (m.get("email") or "").lower() == email), None)


def _rename_in_territories(t: dict, old: str, new: str, *, merge: bool) -> Dict[str, int]:
    """Every place the territory table names `old` now names `new`. `merge`: `new` already has a roster entry,
    so `old`'s entry is dropped rather than renamed. Returns what moved, by kind."""
    moved = {"regions": 0, "states": 0, "countries": 0, "named_accounts": 0, "open_seats": 0, "roster_links": 0}
    for k, v in list((t.get("territory_owners") or {}).items()):
        if v == old:
            t["territory_owners"][k] = new
            moved["regions"] += 1
    for k, v in list((t.get("us_states") or {}).items()):
        if v == old:
            t["us_states"][k] = new
            moved["states"] += 1
    ca = t.get("ca_split") or {}
    for side in ("north", "south"):
        if ca.get(side) == old:
            ca[side] = new
            moved["states"] += 1
    for k, v in list((t.get("countries") or {}).items()):
        if v == old:
            t["countries"][k] = new
            moved["countries"] += 1
    for row in t.get("named_accounts") or []:
        if row.get("rep") == old:
            row["rep"] = new
            moved["named_accounts"] += 1
    for seat in t.get("open_seats") or []:
        if seat.get("covered_by") == old:
            seat["covered_by"] = new
            moved["open_seats"] += 1
    rt = t.get("rep_territory") or {}
    if old in rt:
        region = rt.pop(old)
        rt.setdefault(new, region)
    (t.get("rep_emails") or {}).pop(old, None)
    roster = t.get("roster") or []
    mine = next((p for p in roster if p.get("name") == old), None)
    if mine:
        if merge:
            roster.remove(mine)
        else:
            mine["name"] = new
            mine.pop("note", None)
    for p in roster:
        for k in ("bdr", "reports_to"):
            if p.get(k) == old:
                p[k] = new
                moved["roster_links"] += 1
    return moved


async def _save_territories(t: dict) -> None:
    clean = {k: t[k] for k in rm.DEFAULT_TERRITORIES if k in t}
    await _db().settings.update_one({"key": "territories"}, {"$set": {**clean, "updated_at": now_iso()}}, upsert=True)
    cache.bump("radar_ctx")
    cache.bump("crm")  # reporting lines: CRM team scope and approvals


def _territory_refs(t: dict, name: str) -> Dict[str, int]:
    return {
        "regions": sum(1 for v in (t.get("territory_owners") or {}).values() if v == name),
        "states": sum(1 for v in (t.get("us_states") or {}).values() if v == name) + sum(1 for s in ("north", "south") if (t.get("ca_split") or {}).get(s) == name),
        "countries": sum(1 for v in (t.get("countries") or {}).values() if v == name),
        "named_accounts": sum(1 for r in t.get("named_accounts") or [] if r.get("rep") == name),
        "open_seats": sum(1 for s in t.get("open_seats") or [] if s.get("covered_by") == name),
        "supports": sum(1 for p in t.get("roster") or [] if p.get("bdr") == name),
    }


async def holdings(member: dict, terr: Optional[dict] = None) -> dict:
    """What a person holds today: accounts and leads they own, leads they support as BDR, and territory entries."""
    import radar_service as rs
    email, name = (member.get("email") or "").lower(), member.get("name") or ""
    terr = terr or await rs.territories()
    db = _db()
    accounts, leads, bdr_leads = await asyncio.gather(db.companies.count_documents({"owner": email}), db.leads.count_documents({"owner": email}),
                                                      db.leads.count_documents({"bdr_email": email}))
    refs = _territory_refs(terr, name)
    return {"accounts": accounts, "leads": leads, "bdr_leads": bdr_leads, **refs,
            "total": accounts + leads + bdr_leads + sum(refs.values())}


def _roster_entry(terr: dict, name: str) -> dict:
    return next((p for p in terr.get("roster") or [] if p.get("name") == name), {})


# --- Moving records --------------------------------------------------------------------------------------------------

async def _move_records(old: dict, new: dict, reason: str, by: str) -> Dict[str, int]:
    """Accounts and leads `old` owns, and leads `old` supports as BDR, go to `new`; each move is written to history."""
    db = _db()
    old_email, new_email = old["email"].lower(), new["email"].lower()
    moved = {"accounts": 0, "leads": 0, "bdr_leads": 0}
    rows = []
    async for c in db.companies.find({"owner": old_email}, {"_id": 0, "id": 1, "name": 1}):
        rows.append(history_row("company", c, old_email, old.get("name"), new_email, new.get("name"), reason, by))
    if rows:
        entry = {"at": now_iso(), "by": by, "action": "owner", "detail": f"Owner → {new.get('name')} ({reason})"}
        r = await db.companies.update_many({"owner": old_email}, {"$set": {"owner": new_email, "owner_name": new.get("name"), "updated_at": now_iso()},
                                                                   "$push": {"history": {"$each": [entry], "$slice": -100}}})
        moved["accounts"] = r.modified_count
    lead_rows = []
    async for lead in db.leads.find({"owner": old_email}, {"_id": 0, "id": 1, "name": 1, "email": 1}):
        lead_rows.append(history_row("lead", lead, old_email, old.get("name"), new_email, new.get("name"), reason, by))
    if lead_rows:
        entry = {"at": now_iso(), "by": by, "action": "owner", "detail": f"Owner → {new_email} ({reason})"}
        r = await db.leads.update_many({"owner": old_email}, {"$set": {"owner": new_email, "updated_at": now_iso()}, "$push": {"history": {"$each": [entry], "$slice": -50}}})
        moved["leads"] = r.modified_count
    bdr_rows = []
    async for lead in db.leads.find({"bdr_email": old_email}, {"_id": 0, "id": 1, "name": 1, "email": 1}):
        bdr_rows.append(history_row("lead", lead, old_email, old.get("name"), new_email, new.get("name"), reason, by, field="bdr"))
    if bdr_rows:
        r = await db.leads.update_many({"bdr_email": old_email}, {"$set": {"bdr": new.get("name"), "bdr_email": new_email, "updated_at": now_iso()}})
        moved["bdr_leads"] = r.modified_count
    await record_history(rows + lead_rows + bdr_rows)
    cache.bump("radar_companies")
    return moved


async def _recompute_soon() -> None:
    import radar_service as rs
    asyncio.create_task(rs.recompute_all())


# --- Operations ------------------------------------------------------------------------------------------------------

class PersonIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    role: Optional[Literal["gvp", "vp", "ae", "named", "overlay", "bdr", "other"]] = None
    title: Optional[str] = Field(default=None, max_length=120)
    region: Optional[str] = Field(default=None, max_length=60)
    reports_to: Optional[str] = Field(default=None, max_length=120)
    bdr: Optional[str] = Field(default=None, max_length=120)


async def add_person(body: PersonIn, by: str, *, reason: str = "added") -> dict:
    import radar_service as rs
    doc = await _team_doc()
    members = list(doc.get("members") or [])
    email, name = body.email.lower(), body.name.strip()
    if _find(members, email):
        raise HTTPException(status_code=409, detail=f"{email} is already on the sales team")
    if any((m.get("name") or "").strip().lower() == name.lower() for m in members):
        raise HTTPException(status_code=409, detail=f"Someone called {name} is already on the sales team: use a distinct name, since territories route by name")
    person = {"name": name, "email": email, "added_at": now_iso(), "added_by": by}
    members.append(person)
    former = [f for f in doc.get("former") or [] if (f.get("email") or "").lower() != email]  # a returning person is active again
    await _save_team(members, former)
    if body.role:
        terr = await rs.territories()
        roster = list(terr.get("roster") or [])
        if not any(p.get("name") == name for p in roster):
            roster.append({k: v for k, v in {"name": name, "role": body.role, "title": body.title, "region": body.region,
                                             "reports_to": body.reports_to, "bdr": body.bdr}.items() if v})
            terr["roster"] = roster
            if body.region and body.role in rm.OWNER_ROLES:
                terr.setdefault("rep_territory", {})[name] = body.region
            await _save_territories(terr)
    await log("added", by, name=name, email=email, role=body.role, reason=reason)
    return person


class PersonPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    email: Optional[EmailStr] = None


async def edit_person(email: str, body: PersonPatch, by: str) -> dict:
    """A corrected email or name follows the person everywhere; it is not a change of owner, so no history rows."""
    import radar_service as rs
    doc = await _team_doc()
    members = list(doc.get("members") or [])
    m = _find(members, email)
    if not m:
        raise HTTPException(status_code=404, detail="Not on the sales team")
    old_email, old_name = m["email"].lower(), m.get("name") or ""
    new_email = (body.email or old_email).lower()
    new_name = (body.name or old_name).strip()
    if new_email != old_email and _find(members, new_email):
        raise HTTPException(status_code=409, detail=f"{new_email} is already on the sales team")
    if new_name != old_name and any((x.get("name") or "").strip().lower() == new_name.lower() for x in members if x is not m):
        raise HTTPException(status_code=409, detail=f"Someone called {new_name} is already on the sales team")
    db = _db()
    if new_email != old_email:
        await db.companies.update_many({"owner": old_email}, {"$set": {"owner": new_email}})
        await db.leads.update_many({"owner": old_email}, {"$set": {"owner": new_email}})
        await db.leads.update_many({"bdr_email": old_email}, {"$set": {"bdr_email": new_email}})
        await db.owner_history.update_many({"from_email": old_email}, {"$set": {"from_email": new_email}})
        await db.owner_history.update_many({"to_email": old_email}, {"$set": {"to_email": new_email}})
    if new_name != old_name:
        await db.companies.update_many({"owner_name": old_name}, {"$set": {"owner_name": new_name}})
        await db.leads.update_many({"bdr": old_name}, {"$set": {"bdr": new_name}})
        terr = await rs.territories()
        _rename_in_territories(terr, old_name, new_name, merge=False)
        await _save_territories(terr)
    else:
        terr = await rs.territories()
        if (terr.get("rep_emails") or {}).get(old_name):
            terr["rep_emails"][old_name] = new_email
            await _save_territories(terr)
    m.update({"name": new_name, "email": new_email, "updated_at": now_iso(), "updated_by": by})
    await _save_team(members)
    cache.bump("radar_companies")
    await log("edited", by, name=new_name, email=new_email, previous={"name": old_name, "email": old_email})
    return m


class HandoverIn(BaseModel):
    to_email: Optional[EmailStr] = None                  # an existing member takes over
    new_person: Optional[PersonIn] = None                 # or someone new joins in the same step
    reason: Literal["left", "role_change", "rebalance"] = "left"
    note: Optional[str] = Field(default=None, max_length=300)
    remove: bool = True                                   # take the person off the team afterwards (False: move the book only)


async def handover(email: str, body: HandoverIn, by: str) -> dict:
    import radar_service as rs
    if bool(body.to_email) == bool(body.new_person):
        raise HTTPException(status_code=422, detail="Choose who takes over: an existing rep or a new person")
    doc = await _team_doc()
    members = list(doc.get("members") or [])
    old = _find(members, email)
    if not old:
        raise HTTPException(status_code=404, detail="Not on the sales team")
    terr = await rs.territories()
    before = await holdings(old, terr)
    if body.new_person:
        # Added without a roster entry of their own: the leaver's entry is renamed below, so the newcomer inherits
        # role, region, BDR and reporting line (unless a role was given, in which case they keep their own).
        new = await add_person(body.new_person, by, reason=f"takes over from {old['name']}")
        merge = False
    else:
        new = _find(members, body.to_email)
        if not new:
            raise HTTPException(status_code=404, detail=f"{body.to_email} is not on the sales team: add them first, or add them here as a new person")
        if new["email"].lower() == old["email"].lower():
            raise HTTPException(status_code=422, detail="Choose someone else to take over")
        merge = bool(_roster_entry(terr, new["name"]))
    label = {"left": f"{old['name']} left", "role_change": f"{old['name']} changed role", "rebalance": "book rebalanced"}[body.reason]
    moved = await _move_records(old, new, label, by)
    terr = await rs.territories()
    if not merge and _roster_entry(terr, new["name"]):
        merge = True  # the new person already had a roster entry (added with a role): keep theirs
    territory_moved = _rename_in_territories(terr, old["name"], new["name"], merge=merge)
    await _save_territories(terr)
    left = None
    if body.remove:
        members = [m for m in (await _team_doc()).get("members") or [] if (m.get("email") or "").lower() != old["email"].lower()]
        former = list((await _team_doc()).get("former") or [])
        left = {"name": old["name"], "email": old["email"].lower(), "left_at": now_iso(), "by": by, "reason": body.reason, "note": body.note,
                "successor": {"name": new["name"], "email": new["email"].lower()}, "moved": {**moved, **territory_moved}, "held": before}
        former.append(left)
        await _save_team(members, former)
    await log("handover", by, name=old["name"], email=old["email"].lower(), to={"name": new["name"], "email": new["email"].lower()},
              reason=body.reason, note=body.note, removed=body.remove, moved={**moved, **territory_moved})
    await _recompute_soon()  # accounts routed by territory follow the table on the next pass
    return {"from": {"name": old["name"], "email": old["email"].lower()}, "to": {"name": new["name"], "email": new["email"].lower()},
            "moved": {**moved, **territory_moved}, "removed": body.remove, "former": left}


async def remove_person(email: str, by: str) -> dict:
    import radar_service as rs
    doc = await _team_doc()
    members = list(doc.get("members") or [])
    m = _find(members, email)
    if not m:
        raise HTTPException(status_code=404, detail="Not on the sales team")
    held = await holdings(m)
    if held["total"]:
        parts = [f"{n} {k.replace('_', ' ')}" for k, n in held.items() if k != "total" and n]
        raise HTTPException(status_code=409, detail=f"{m['name']} still holds {', '.join(parts)}. Hand them over to someone first, so nothing is left unassigned.")
    members = [x for x in members if x is not m]
    former = list(doc.get("former") or [])
    former.append({"name": m["name"], "email": m["email"].lower(), "left_at": now_iso(), "by": by, "reason": "removed", "successor": None, "held": held})
    await _save_team(members, former)
    terr = await rs.territories()
    entry = _roster_entry(terr, m["name"])
    if entry:
        terr["roster"] = [p for p in terr.get("roster") or [] if p is not entry and p.get("name") != m["name"]]
        (terr.get("rep_territory") or {}).pop(m["name"], None)
        await _save_territories(terr)
    await log("removed", by, name=m["name"], email=m["email"].lower())
    return {"removed": m["email"].lower()}


# --- Confirmed mailboxes (one-time) ----------------------------------------------------------------------------------

async def ensure_roster_emails() -> Optional[dict]:
    """Once per database: the sales team takes the confirmed mailboxes in radar_model.ROSTER_EMAILS. A person whose
    address changes keeps everything they own (the email is corrected, nothing changes hands). Returns the changes,
    or None when it already ran."""
    db = _db()
    flag = f"roster_emails_{rm.ROSTER_EMAILS_AS_OF}"
    if await db.settings.find_one({"key": "migrations", flag: {"$exists": True}}, {"_id": 1}):
        return None
    changed, added = [], []
    doc = await _team_doc()
    members = list(doc.get("members") or [])
    for name, email in rm.ROSTER_EMAILS.items():
        m = next((x for x in members if (x.get("name") or "").strip().lower() == name.lower()), None)
        if m and (m.get("email") or "").lower() != email:
            other = _find(members, email)
            if other and other is not m:
                continue  # the address is someone else's on this database: leave it for a person to sort out
            await edit_person(m["email"], PersonPatch(email=email), "system: confirmed mailboxes")
            members = list((await _team_doc()).get("members") or [])
            changed.append({"name": name, "from": m["email"], "to": email})
        elif not m and not _find(members, email) and any(p.get("name") == name for p in rm.ROSTER):
            members.append({"name": name, "email": email, "added_at": now_iso(), "added_by": "system: confirmed mailboxes"})
            await _save_team(members)
            added.append(name)
    import radar_service as rs
    terr = await rs.territories()
    stale = {k: v for k, v in (terr.get("rep_emails") or {}).items() if k in rm.ROSTER_EMAILS and v.lower() != rm.ROSTER_EMAILS[k]}
    if stale:
        for k in stale:
            terr["rep_emails"][k] = rm.ROSTER_EMAILS[k]
        await _save_territories(terr)
    summary = {"at": now_iso(), "changed": changed, "added": added, "rep_emails_fixed": sorted(stale)}
    await db.settings.update_one({"key": "migrations"}, {"$set": {flag: summary}}, upsert=True)
    if changed or added:
        await log("mailboxes_confirmed", "system", changed=changed, added=added)
    cache.bump("radar_ctx")
    return summary


# --- Read ------------------------------------------------------------------------------------------------------------

def _confirmed(m: dict) -> bool:
    """False only for a roster person still on the first.last guess (no confirmed mailbox on file)."""
    name, email = m.get("name") or "", (m.get("email") or "").lower()
    if name in rm.ROSTER_EMAILS:
        return rm.ROSTER_EMAILS[name] == email
    in_roster = any(p.get("name") == name for p in rm.ROSTER)
    set_by_hand = str(m.get("updated_by") or "") and not str(m.get("updated_by")).startswith("system")
    return not (in_roster and email == rm.rep_email_guess(name) and not set_by_hand)


async def people_view() -> dict:
    import radar_service as rs
    doc, terr = await _team_doc(), await rs.territories()
    rows = []
    for m in doc.get("members") or []:
        entry = _roster_entry(terr, m.get("name") or "")
        rows.append({**m, "role": entry.get("role"), "role_label": ROLE_LABELS.get(entry.get("role") or "", None), "title": entry.get("title"),
                     "region": entry.get("region") or (terr.get("rep_territory") or {}).get(m.get("name")), "bdr": entry.get("bdr"),
                     "reports_to": entry.get("reports_to"), "holds": await holdings(m, terr),
                     "email_confirmed": _confirmed(m)})
    order = {"gvp": 0, "vp": 1, "named": 2, "ae": 3, "overlay": 4, "bdr": 5}
    rows.sort(key=lambda r: (order.get(r.get("role") or "", 9), r.get("region") or "", r.get("name") or ""))
    events = await _db().people_log.find({}, {"_id": 0}).sort("at", -1).to_list(30)
    former = sorted(doc.get("former") or [], key=lambda f: f.get("left_at") or "", reverse=True)
    static = [{"name": k, "successor": {"name": v}, "reason": "left", "left_at": None, "note": "territory atlas, 3 Nov 2026"} for k, v in rm.DEPARTED.items()
              if not any(f.get("name") == k for f in former)]
    return {"members": rows, "former": former + static, "events": events, "roles": ROLE_LABELS,
            "regions": sorted({*(terr.get("territory_owners") or {}).keys()} - {"Unrouted"})}


async def history(entity: Optional[str] = None, record_id: Optional[str] = None, email: Optional[str] = None, limit: int = 100) -> List[dict]:
    q: dict = {}
    if entity:
        q["entity"] = entity
    if record_id:
        q["record_id"] = record_id
    if email:
        e = email.lower()
        q["$or"] = [{"from_email": e}, {"to_email": e}]
    return await _db().owner_history.find(q, {"_id": 0}).sort("at", -1).to_list(limit)


# --- Routes ----------------------------------------------------------------------------------------------------------

@router.get("")
async def get_people():
    return await people_view()


@router.post("", dependencies=[admin_only])
async def post_person(body: PersonIn, user: dict = Depends(get_current_admin)):
    person = await add_person(body, user["email"])
    return {"person": person, **await people_view()}


@router.patch("/{email}", dependencies=[admin_only])
async def patch_person(email: str, body: PersonPatch, user: dict = Depends(get_current_admin)):
    person = await edit_person(email, body, user["email"])
    return {"person": person, **await people_view()}


@router.get("/{email}/holdings")
async def get_holdings(email: str):
    m = _find(list((await _team_doc()).get("members") or []), email)
    if not m:
        raise HTTPException(status_code=404, detail="Not on the sales team")
    return await holdings(m)


@router.post("/{email}/handover", dependencies=[admin_only])
async def post_handover(email: str, body: HandoverIn, user: dict = Depends(get_current_admin)):
    result = await handover(email, body, user["email"])
    return {"result": result, **await people_view()}


@router.delete("/{email}", dependencies=[admin_only])
async def delete_person(email: str, user: dict = Depends(get_current_admin)):
    result = await remove_person(email, user["email"])
    return {"result": result, **await people_view()}


@router.get("/history/owners")
async def get_owner_history(entity: Optional[Literal["company", "lead"]] = None, record_id: Optional[str] = None,
                            email: Optional[str] = None, limit: int = Query(100, ge=1, le=500)):
    return await history(entity, record_id, email, limit)

