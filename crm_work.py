"""MarkHub CRM: work management and notifications (build spec §5): tasks, the activity timeline, the CRM inbox
(notifications inside MarkHub) and signals ("deals that need you").

Collections
  crm_tasks       {id, type: call|email|meeting|todo, title, due_at, priority, status: open|done, done_at, owner_email,
                  deal_id?, company_id?, contact_id?, created_by, notes}
  crm_activities  {id, type: call|email|meeting|note|stage|system, at, by, deal_id?, company_id?, contact_id?, text,
                  outcome?, duration_min?, task_id?}. Deal notes live here (the old note events were copied in once).
                  EchoLocate emails and replies to a deal's or account's people are read through onto the timeline,
                  never copied.
  crm_inbox       {id, user_email, kind, title, body, link, entity:{obj,id}, at, read_at, dedupe_key}: one row per person,
                  kind and record a day at most (unique on user_email + dedupe_key). Kept 90 days.
  crm_signals     {id, key, rule, kind: risk|opportunity, status: open|done|dismissed, entity, deal_id?, company_id?, owner,
                  owner_email, title, reason, value, action{...}, at, updated_at}: recomputed by the ops loop.

Notification preferences are on the user (`inbox_prefs`: only the kinds switched off, and `inbox_digest` when the daily
email is on). Time-based notifications (tasks due, no touch, close date passed, weekly quota pace, Radar intent, import
or sync finished) come from `maintain()`, which the ops background loop calls; changes made in MarkHub notify at once.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

import cache
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm.work")
router = APIRouter(prefix="/api/admin/crm", tags=["crm"], dependencies=[Depends(get_current_admin)])
inbox_router = APIRouter(prefix="/api/admin/inbox", tags=["inbox"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))

INBOX_DAYS = 90
SIGNAL_KEEP_DAYS = 30
MENTION = re.compile(r"@([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")

KINDS = {
    "deal_assigned": "A deal is assigned to you",
    "deal_moved": "Someone else moved your deal",
    "mention": "You are mentioned in a note",
    "task_due": "A task is due today",
    "task_overdue": "A task is overdue",
    "deal_stalled": "Your deal has stalled",
    "no_touch": "Your deal has had no touch",
    "close_date_passed": "Your deal's close date has passed",
    "approval_requested": "An approval is waiting for you",
    "approval_approved": "Your discount was approved",
    "approval_rejected": "Your discount was rejected",
    "quota_pace": "Weekly quota pace",
    "radar_signal": "Radar intent on your account with an open deal",
    "import_finished": "An import or Digiprise sync finished (admins)",
    "import_failed": "An import or Digiprise sync failed (admins)",
}


def _db():
    return database.db


def _id() -> str:
    return str(uuid.uuid4())


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _days_ago(n: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=n)).isoformat()


async def ensure_indexes() -> None:
    db = _db()
    await asyncio.gather(
        db.crm_tasks.create_index("id", unique=True), db.crm_tasks.create_index([("owner_email", 1), ("status", 1), ("due_at", 1)]),
        db.crm_tasks.create_index("deal_id", sparse=True), db.crm_tasks.create_index("company_id", sparse=True),
        db.crm_tasks.create_index("contact_id", sparse=True),
        db.crm_activities.create_index("id", unique=True), db.crm_activities.create_index([("deal_id", 1), ("at", -1)]),
        db.crm_activities.create_index([("company_id", 1), ("at", -1)]), db.crm_activities.create_index([("contact_id", 1), ("at", -1)]),
        db.crm_activities.create_index([("at", -1)]),
        db.crm_inbox.create_index([("user_email", 1), ("dedupe_key", 1)], unique=True), db.crm_inbox.create_index([("user_email", 1), ("at", -1)]),
        db.crm_signals.create_index("key", unique=True), db.crm_signals.create_index("id", unique=True),
        db.crm_signals.create_index([("status", 1), ("owner_email", 1)]),
        db.crm_forecast_snapshots.create_index("key", unique=True),
    )


def _compact(doc: dict) -> dict:
    """Store no blanks (Atlas storage is tight)."""
    return {k: v for k, v in doc.items() if v not in (None, "", [], {})}


# --- Inbox ---------------------------------------------------------------------------------------------------------------

async def _prefs(email: str) -> dict:
    async def load():
        u = await _db().users.find_one({"email": email}, {"_id": 0, "inbox_prefs": 1, "inbox_digest": 1}) or {}
        return {"off": {k for k, v in (u.get("inbox_prefs") or {}).items() if v == "off"}, "digest": bool(u.get("inbox_digest"))}
    return await cache.memo("crm_inbox_prefs", email, 30, load)


async def notify(user_email: Optional[str], kind: str, title: str, body: str = "", *, entity: Optional[dict] = None, link: Optional[str] = None,
                 dedupe: Optional[str] = None, actor: Optional[str] = None) -> bool:
    """One row in a person's CRM inbox. At most one per person, kind and record a day (or per `dedupe` key); nothing
    when the person switched the kind off, or when they did the thing themselves. Returns True when a row was added."""
    if not user_email:
        return False
    email = user_email.strip().lower()
    if actor and actor.strip().lower() == email:
        return False
    if kind in (await _prefs(email))["off"]:
        return False
    entity = entity or {}
    key = dedupe or f"{kind}:{entity.get('obj', '')}:{entity.get('id', '')}:{_today()}"
    if not link and entity.get("id"):
        link = {"deal": "/admin/crm/deals/", "company": "/admin/crm/accounts/", "contact": "/admin/crm/contacts/", "task": "/admin/crm/tasks?task="}.get(
            entity.get("obj"), "") + entity["id"] if entity.get("obj") in ("deal", "company", "contact", "task") else None
    doc = _compact({"id": _id(), "user_email": email, "kind": kind, "title": title[:200], "body": (body or "")[:500], "link": link,
                    "entity": entity or None, "at": now_iso(), "dedupe_key": key})
    try:
        r = await _db().crm_inbox.update_one({"user_email": email, "dedupe_key": key}, {"$setOnInsert": doc}, upsert=True)
    except Exception as exc:  # noqa: BLE001 - two writers at once: the first stands
        if "E11000" in str(exc) or "duplicate" in str(exc).lower():
            return False
        raise
    return bool(getattr(r, "upserted_id", None))


async def notify_admins(kind: str, title: str, body: str, *, dedupe: str, link: Optional[str] = None) -> int:
    n = 0
    async for u in _db().users.find({"role": "admin", "disabled": {"$ne": True}}, {"_id": 0, "email": 1}):
        n += await notify(u["email"], kind, title, body, link=link, dedupe=dedupe)
    return n


async def email_for_owner(owner: Optional[str]) -> Optional[str]:
    import crm
    p = crm.person_for(owner, await crm.people_map()) if owner else None
    return (p or {}).get("email") if p and p.get("active", True) else None


class ReadIn(BaseModel):
    ids: Optional[List[str]] = Field(default=None, max_length=500)
    all: bool = False


class PrefsIn(BaseModel):
    kinds: Dict[str, bool] = Field(default_factory=dict)
    digest: Optional[bool] = None


@inbox_router.get("")
async def list_inbox(user: dict = Depends(get_current_admin), since: Optional[str] = None, unread: bool = False, limit: int = Query(50, ge=1, le=200)):
    """Your own notifications, newest first. Poll with `since` (the `now` of the last answer) for what is new."""
    q: dict = {"user_email": (user.get("email") or "").lower()}
    if since:
        q["at"] = {"$gt": since}
    if unread:
        q["read_at"] = {"$exists": False}
    items = await _db().crm_inbox.find(q, {"_id": 0, "user_email": 0, "dedupe_key": 0}).sort("at", -1).to_list(limit)
    for x in items:
        x["kind_label"] = KINDS.get(x.get("kind"), x.get("kind"))
        x["read"] = bool(x.get("read_at"))
    count = await _db().crm_inbox.count_documents({"user_email": q["user_email"], "read_at": {"$exists": False}})
    return {"items": items, "unread": count, "now": now_iso()}


@inbox_router.get("/count")
async def inbox_count(user: dict = Depends(get_current_admin)):
    return {"unread": await _db().crm_inbox.count_documents({"user_email": (user.get("email") or "").lower(), "read_at": {"$exists": False}})}


@inbox_router.post("/read")
async def inbox_read(body: ReadIn, user: dict = Depends(get_current_admin)):
    q: dict = {"user_email": (user.get("email") or "").lower(), "read_at": {"$exists": False}}
    if not body.all:
        if not body.ids:
            raise HTTPException(status_code=422, detail="Give ids, or all: true")
        q["id"] = {"$in": body.ids}
    r = await _db().crm_inbox.update_many(q, {"$set": {"read_at": now_iso()}})
    return {"marked": r.modified_count, **(await inbox_count(user))}


@inbox_router.get("/prefs")
async def get_prefs(user: dict = Depends(get_current_admin)):
    p = await _prefs((user.get("email") or "").lower())
    return {"kinds": {k: {"label": lbl, "on": k not in p["off"]} for k, lbl in KINDS.items()}, "digest": p["digest"]}


@inbox_router.put("/prefs")
async def put_prefs(body: PrefsIn, user: dict = Depends(get_current_admin)):
    bad = [k for k in body.kinds if k not in KINDS]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown notification kind: {', '.join(bad)}")
    email = (user.get("email") or "").lower()
    current = (await _db().users.find_one({"email": email}, {"_id": 0, "inbox_prefs": 1}) or {}).get("inbox_prefs") or {}
    prefs = {**current, **{k: "off" for k, on in body.kinds.items() if not on}}
    prefs = {k: v for k, v in prefs.items() if not body.kinds.get(k, False) and k in KINDS}
    upd: dict = {"$set": {"inbox_prefs": prefs}} if prefs else {"$unset": {"inbox_prefs": ""}}
    if body.digest is not None:
        if body.digest:
            upd.setdefault("$set", {})["inbox_digest"] = True
        else:
            upd.setdefault("$unset", {})["inbox_digest"] = ""
    await _db().users.update_one({"email": email}, upd)
    cache.bump("crm_inbox_prefs")
    return await get_prefs(user)


# --- Hooks from the deal write path (crm_deals.save_deal / create_deal) ------------------------------------------------------

async def after_deal_change(old: Optional[dict], new: dict, events: Iterable[dict], user: Optional[dict]) -> None:
    """Notify for a change someone made in MarkHub: the new owner, the owner of a deal someone else moved, people
    @mentioned in a note. Never fails the write."""
    try:
        actor = (user or {}).get("email")
        name = new.get("name") or "a deal"
        entity = {"obj": "deal", "id": new["id"]}
        evs = list(events)
        if any(e.get("kind") == "owner_changed" for e in evs) or (old is None and new.get("owner") and
                                                                 cm.name_key(new.get("owner")) != cm.name_key((user or {}).get("name"))):
            await notify(await email_for_owner(new.get("owner")), "deal_assigned", f"Deal assigned to you: {name}",
                         f"{(user or {}).get('name') or actor or 'MarkHub'} made you the owner.", entity=entity, actor=actor)
        moved = [e for e in evs if e.get("field") == "stage"]
        if moved and old is not None:
            owner_email = await email_for_owner(new.get("owner"))
            await notify(owner_email, "deal_moved", f"{name} moved to {new.get('stage_label')}",
                         f"{(user or {}).get('name') or actor} moved it from {old.get('stage_label')}.", entity=entity, actor=actor)
        for e in evs:
            if e.get("kind") == "note" and e.get("text"):
                await mention(e["text"], user, entity, name)
    except Exception:  # noqa: BLE001
        logger.exception("deal notification failed")


async def mention(text: str, user: Optional[dict], entity: dict, title: str) -> int:
    n = 0
    for email in {m.lower() for m in MENTION.findall(text or "")}:
        n += await notify(email, "mention", f"{(user or {}).get('name') or 'Someone'} mentioned you: {title}", text[:300], entity=entity,
                          actor=(user or {}).get("email"), dedupe=f"mention:{entity.get('id')}:{hash(text) & 0xffffffff:x}")
    return n


async def events_to_inbox(since: str) -> int:
    """Imports and the Digiprise sync change deals too: owner changes and stage moves they brought in notify the owner
    (the ops loop calls this with the time it last looked)."""
    n = 0
    rows = await _db().crm_deal_events.find({"detected_at": {"$gt": since}, "source": {"$in": ["csv", "api", "webhook"]},
                                             "kind": {"$in": ["owner_changed"]}}, {"_id": 0, "deal_id": 1, "kind": 1}).to_list(2000)
    if not rows:
        return 0
    deals = {d["id"]: d async for d in _db().crm_deals.find({"id": {"$in": list({r["deal_id"] for r in rows})}},
                                                             {"_id": 0, "id": 1, "name": 1, "owner": 1, "stage_group": 1})}
    for r in rows:
        d = deals.get(r["deal_id"])
        if d and d.get("stage_group") == "open":
            n += await notify(await email_for_owner(d.get("owner")), "deal_assigned", f"Deal assigned to you: {d.get('name')}",
                              "Digiprise made you the owner.", entity={"obj": "deal", "id": d["id"]})
    return n


# --- Tasks ---------------------------------------------------------------------------------------------------------------

TaskType = Literal["call", "email", "meeting", "todo"]
Priority = Literal["high", "medium", "low"]


class TaskIn(BaseModel):
    type: TaskType = "todo"
    title: str = Field(min_length=1, max_length=200)
    due_at: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}([T ][0-9:.]+(Z|[+-]\d{2}:?\d{2})?)?$")
    priority: Priority = "medium"
    owner_email: Optional[str] = Field(default=None, max_length=200)
    deal_id: Optional[str] = Field(default=None, max_length=80)
    company_id: Optional[str] = Field(default=None, max_length=80)
    contact_id: Optional[str] = Field(default=None, max_length=80)
    notes: Optional[str] = Field(default=None, max_length=4000)


class TaskPatch(BaseModel):
    type: Optional[TaskType] = None
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    due_at: Optional[str] = Field(default=None, pattern=r"^(\d{4}-\d{2}-\d{2}([T ][0-9:.]+(Z|[+-]\d{2}:?\d{2})?)?)?$")
    priority: Optional[Priority] = None
    status: Optional[Literal["open", "done"]] = None
    owner_email: Optional[str] = Field(default=None, max_length=200)
    notes: Optional[str] = Field(default=None, max_length=4000)
    outcome: Optional[str] = Field(default=None, max_length=500)


async def scope_emails(user: dict) -> Optional[set]:
    """The people whose work this person sees: None for everyone (scope all), else their own and their team's."""
    import crm
    sc = await crm.scope_for(user)
    if sc["scope"] == "all":
        return None
    people = await crm.people_map()
    out = {(user.get("email") or "").lower()}
    for n in sc["owners"]:
        p = crm.person_for(n, people)
        if p and p.get("email"):
            out.add(p["email"].lower())
    return out


async def _links_ok(body, user: dict) -> dict:
    """The deal, account and contact a task or activity points at must be ones this person can see. Fills the account
    from the deal or the contact."""
    import crm_links
    out = {}
    if body.deal_id:
        d = await crm_links._get("deal", body.deal_id, user, {"_id": 0, "id": 1, "company_id": 1, "owner": 1, "account_owner": 1, "name": 1,
                                                             "merged_into": 1, "in_source": 1})
        out["deal"] = d
        out["company_id"] = body.company_id or d.get("company_id")
    if body.contact_id:
        c = await crm_links._get("contact", body.contact_id, user, {"_id": 0, "id": 1, "company_id": 1, "owner": 1, "name": 1, "merged_into": 1})
        out["contact"] = c
        out["company_id"] = out.get("company_id") or body.company_id or c.get("company_id")
    if body.company_id:
        await crm_links._get("company", body.company_id, user, {"_id": 0, "id": 1, "owner": 1, "merged_into": 1})
        out["company_id"] = body.company_id
    return out


async def _task_for(task_id: str, user: dict) -> dict:
    t = await _db().crm_tasks.find_one({"id": task_id}, {"_id": 0})
    emails = await scope_emails(user)
    me = (user.get("email") or "").lower()
    if not t or (emails is not None and t.get("owner_email") not in emails and t.get("created_by") != me):
        raise HTTPException(status_code=404, detail="Task not found")
    return t


def _due_day(v: Optional[str]) -> Optional[str]:
    return v[:10] if v else None


@router.get("/tasks")
async def list_tasks(user: dict = Depends(get_current_admin), status: Optional[Literal["open", "done", "all"]] = "open",
                     owner: Optional[str] = None, due: Optional[Literal["overdue", "today", "week", "later", "none"]] = None,
                     deal_id: Optional[str] = None, company_id: Optional[str] = None, contact_id: Optional[str] = None,
                     limit: int = Query(200, ge=1, le=500)):
    """Tasks you can see: yours (owner "me", the default for reps), your team's, or everyone's (scope all), with
    counts for overdue, today and this week."""
    me = (user.get("email") or "").lower()
    emails = await scope_emails(user)
    q: dict = {}
    if status != "all":
        q["status"] = status
    record = next(((k, v) for k, v in (("deal_id", deal_id), ("company_id", company_id), ("contact_id", contact_id)) if v), None)
    if record:  # a record you can see shows all its tasks
        import crm_links
        await crm_links._get({"deal_id": "deal", "company_id": "company", "contact_id": "contact"}[record[0]], record[1], user,
                             {"_id": 0, "id": 1, "owner": 1, "company_id": 1, "account_owner": 1})
        q[record[0]] = record[1]
    if owner == "me" or (owner in (None, "") and emails is not None and not record):
        q["owner_email"] = me
    elif owner and owner != "all":
        if emails is not None and owner.lower() not in emails:
            raise HTTPException(status_code=404, detail="Not in your scope")
        q["owner_email"] = owner.lower()
    elif emails is not None and not record:
        q["$or"] = [{"owner_email": {"$in": sorted(emails)}}, {"created_by": me}]
    today = _today()
    week_end = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
    rows = await _db().crm_tasks.find(q, {"_id": 0}).sort([("status", 1), ("due_at", 1)]).to_list(2000)

    def bucket(t: dict) -> str:
        d = _due_day(t.get("due_at"))
        if t.get("status") == "done":
            return "done"
        if not d:
            return "none"
        return "overdue" if d < today else "today" if d == today else "week" if d <= week_end else "later"
    for t in rows:
        t["bucket"] = bucket(t)
    counts = Counter(t["bucket"] for t in rows)
    if due:
        rows = [t for t in rows if t["bucket"] == due]
    await _attach_names(rows)
    return {"tasks": rows[:limit], "total": len(rows), "counts": dict(counts), "today": today}


async def _attach_names(rows: List[dict]) -> None:
    db = _db()
    for obj, key, coll in (("deal", "deal_id", "crm_deals"), ("company", "company_id", "crm_companies"), ("contact", "contact_id", "crm_contacts")):
        ids = list({r[key] for r in rows if r.get(key)})
        if not ids:
            continue
        names = {x["id"]: x.get("name") async for x in db[coll].find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "name": 1})}
        for r in rows:
            if r.get(key):
                r[f"{obj}_name"] = names.get(r[key])


@router.post("/tasks", status_code=201, dependencies=[can_work])
async def create_task(body: TaskIn, user: dict = Depends(get_current_admin)):
    me = (user.get("email") or "").lower()
    owner = (body.owner_email or me).lower()
    emails = await scope_emails(user)
    if emails is not None and owner not in emails:
        raise HTTPException(status_code=403, detail="You can give tasks to yourself and your team only")
    links = await _links_ok(body, user)
    doc = _compact({"id": _id(), "type": body.type, "title": body.title.strip(), "due_at": body.due_at, "priority": body.priority, "status": "open",
                    "owner_email": owner, "deal_id": body.deal_id, "company_id": links.get("company_id"), "contact_id": body.contact_id,
                    "created_by": me, "created_at": now_iso(), "notes": body.notes})
    await _db().crm_tasks.insert_one(dict(doc))
    if owner != me and body.due_at and _due_day(body.due_at) <= _today():
        await notify(owner, "task_due", f"Task due: {doc['title']}", f"From {user.get('name') or me}.", entity={"obj": "task", "id": doc["id"]}, actor=me)
    doc.pop("_id", None)
    return doc


@router.patch("/tasks/{task_id}", dependencies=[can_work])
async def patch_task(task_id: str, body: TaskPatch, user: dict = Depends(get_current_admin)):
    """Edit or tick off a task. Ticking off a call, email or meeting logs it on the timeline; reopening (Undo) takes
    that entry away again."""
    t = await _task_for(task_id, user)
    me = (user.get("email") or "").lower()
    sets: dict = {}
    unsets: dict = {}
    vals = body.model_dump(exclude_none=True)
    if "owner_email" in vals:
        emails = await scope_emails(user)
        if emails is not None and vals["owner_email"].lower() not in emails:
            raise HTTPException(status_code=403, detail="You can give tasks to yourself and your team only")
        sets["owner_email"] = vals["owner_email"].lower()
    for k in ("type", "title", "priority", "notes"):
        if k in vals:
            sets[k] = vals[k]
    if "due_at" in vals:
        if vals["due_at"]:
            sets["due_at"] = vals["due_at"]
        else:
            unsets["due_at"] = ""
    if body.status and body.status != t.get("status"):
        sets["status"] = body.status
        if body.status == "done":
            sets["done_at"] = now_iso()
            if t.get("type") in ("call", "email", "meeting") and (t.get("deal_id") or t.get("company_id") or t.get("contact_id")):
                await _db().crm_activities.insert_one(_compact({
                    "id": _id(), "type": t["type"], "at": now_iso(), "by": me, "deal_id": t.get("deal_id"), "company_id": t.get("company_id"),
                    "contact_id": t.get("contact_id"), "text": t.get("title"), "outcome": body.outcome, "task_id": task_id}))
        else:
            unsets["done_at"] = ""
            await _db().crm_activities.delete_many({"task_id": task_id})
    upd: dict = {}
    if sets:
        upd["$set"] = {**sets, "updated_at": now_iso()}
    if unsets:
        upd["$unset"] = unsets
    if upd:
        await _db().crm_tasks.update_one({"id": task_id}, upd)
    if sets.get("owner_email") and sets["owner_email"] != me:
        await notify(sets["owner_email"], "task_due", f"Task for you: {sets.get('title') or t['title']}", f"From {user.get('name') or me}.",
                     entity={"obj": "task", "id": task_id}, actor=me)
    return await _db().crm_tasks.find_one({"id": task_id}, {"_id": 0})


@router.delete("/tasks/{task_id}", status_code=204, dependencies=[can_work])
async def delete_task(task_id: str, user: dict = Depends(get_current_admin)):
    t = await _task_for(task_id, user)
    me = (user.get("email") or "").lower()
    if user.get("role") != "admin" and me not in (t.get("owner_email"), t.get("created_by")):
        raise HTTPException(status_code=403, detail="Only the task's owner or creator can delete it")
    await _db().crm_tasks.delete_one({"id": task_id})


# --- Activities and the timeline -----------------------------------------------------------------------------------------

class ActivityIn(BaseModel):
    type: Literal["call", "email", "meeting", "note"] = "note"
    at: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}([T ][0-9:.]+(Z|[+-]\d{2}:?\d{2})?)?$")
    text: str = Field(min_length=1, max_length=5000)
    outcome: Optional[str] = Field(default=None, max_length=500)
    duration_min: Optional[int] = Field(default=None, ge=0, le=1440)
    deal_id: Optional[str] = Field(default=None, max_length=80)
    company_id: Optional[str] = Field(default=None, max_length=80)
    contact_id: Optional[str] = Field(default=None, max_length=80)


async def log_activity(kind: str, text: str, user: Optional[dict], *, deal_id: Optional[str] = None, company_id: Optional[str] = None,
                       contact_id: Optional[str] = None, at: Optional[str] = None, outcome: Optional[str] = None,
                       duration_min: Optional[int] = None, aid: Optional[str] = None) -> dict:
    doc = _compact({"id": aid or _id(), "type": kind, "at": at or now_iso(), "by": ((user or {}).get("email") or "").lower() or None,
                    "deal_id": deal_id, "company_id": company_id, "contact_id": contact_id, "text": (text or "")[:5000], "outcome": outcome,
                    "duration_min": duration_min})
    await _db().crm_activities.update_one({"id": doc["id"]}, {"$setOnInsert": doc}, upsert=True)
    return doc


@router.post("/activities", status_code=201, dependencies=[can_work])
async def create_activity(body: ActivityIn, user: dict = Depends(get_current_admin)):
    """Log a call, email, meeting or note on a deal, account or contact. @name@company.com in the text notifies them."""
    if not (body.deal_id or body.company_id or body.contact_id):
        raise HTTPException(status_code=422, detail="Say which deal, account or contact this is about")
    links = await _links_ok(body, user)
    doc = await log_activity(body.type, body.text, user, deal_id=body.deal_id, company_id=links.get("company_id"), contact_id=body.contact_id,
                             at=body.at, outcome=body.outcome, duration_min=body.duration_min)
    if body.deal_id:
        cache.bump("crm")
    title = (links.get("deal") or links.get("contact") or {}).get("name") or "a record"
    entity = {"obj": "deal", "id": body.deal_id} if body.deal_id else {"obj": "contact", "id": body.contact_id} if body.contact_id else \
        {"obj": "company", "id": links.get("company_id")}
    await mention(body.text, user, entity, title)
    doc.pop("_id", None)
    return doc


async def _echolocate(emails: List[str], limit: int) -> List[dict]:
    """EchoLocate emails sent to these people and their replies, read through (never copied)."""
    if not emails:
        return []
    db = _db()
    out = []
    async for s in db.sends.find({"email": {"$in": emails}, "status": {"$nin": ["failed", "sending"]}},
                                 {"_id": 0, "id": 1, "email": 1, "sent_at": 1, "subject": 1, "step": 1, "channel": 1}).sort("sent_at", -1).limit(limit):
        out.append({"id": f"send:{s.get('id')}", "type": "email", "at": s.get("sent_at"), "by": "EchoLocate", "text": s.get("subject") or "Outbound email",
                    "contact_email": s.get("email"), "source": "echolocate", "read_only": True, "direction": "out"})
    async for r in db.reply_log.find({"email": {"$in": emails}}, {"_id": 0, "id": 1, "email": 1, "received_at": 1, "label": 1, "text": 1}) \
            .sort("received_at", -1).limit(limit):
        out.append({"id": f"reply:{r.get('id')}", "type": "email", "at": r.get("received_at"), "by": r.get("email"), "text": (r.get("text") or "")[:300],
                    "outcome": r.get("label"), "contact_email": r.get("email"), "source": "echolocate", "read_only": True, "direction": "in"})
    return out


@router.get("/activities")
async def list_activities(user: dict = Depends(get_current_admin), deal_id: Optional[str] = None, company_id: Optional[str] = None,
                          contact_id: Optional[str] = None, type: Optional[str] = None, by: Optional[str] = None, since: Optional[str] = None,
                          include_outreach: bool = True, limit: int = Query(100, ge=1, le=500)):
    """The timeline of a deal, account or contact (activities, plus EchoLocate emails and replies to its people), or
    the activity feed of what you can see."""
    import crm
    import crm_links
    db = _db()
    q: dict = {}
    emails: List[str] = []
    if deal_id or company_id or contact_id:
        if deal_id:
            d = await crm_links._get("deal", deal_id, user, {"_id": 0, "id": 1, "contact_ids": 1, "owner": 1, "account_owner": 1, "merged_into": 1})
            q["deal_id"] = deal_id
            ids = d.get("contact_ids") or []
        elif company_id:
            await crm_links._get("company", company_id, user, {"_id": 0, "id": 1, "owner": 1, "merged_into": 1})
            q["company_id"] = company_id
            ids = [c["id"] async for c in db.crm_contacts.find({"company_id": company_id, "merged_into": {"$exists": False}}, {"_id": 0, "id": 1}).limit(200)]
        else:
            await crm_links._get("contact", contact_id, user, {"_id": 0, "id": 1, "owner": 1, "company_id": 1, "merged_into": 1})
            q["contact_id"] = contact_id
            ids = [contact_id]
        if include_outreach and ids:
            emails = [c["email"] async for c in db.crm_contacts.find({"id": {"$in": ids}, "email": {"$nin": [None, ""]}}, {"_id": 0, "email": 1})]
    else:
        scope = await scope_emails(user)
        if scope is not None:
            deal_ids = [d["id"] for d in await crm.deals_for(user)]
            q["$or"] = [{"by": {"$in": sorted(scope)}}, {"deal_id": {"$in": deal_ids}}]
    if type:
        q["type"] = type
    if by:
        q["by"] = by.lower()
    if since:
        q["at"] = {"$gte": since}
    rows = await db.crm_activities.find(q, {"_id": 0}).sort("at", -1).to_list(limit)
    for r in rows:
        r["source"] = "markhub"
    if emails and (not type or type == "email") and not by:
        rows += [x for x in await _echolocate(emails, limit) if not since or (x.get("at") or "") >= since]
        rows.sort(key=lambda r: r.get("at") or "", reverse=True)
        rows = rows[:limit]
    await _attach_names(rows)
    return {"activities": rows, "total": len(rows)}


@router.get("/activities/summary")
async def activity_summary(user: dict = Depends(get_current_admin), days: int = Query(30, ge=1, le=365)):
    """Activity insights: how many calls, emails, meetings and notes, by person and by type."""
    import crm
    q: dict = {"at": {"$gte": _days_ago(days)}}
    scope = await scope_emails(user)
    if scope is not None:
        q["$or"] = [{"by": {"$in": sorted(scope)}}, {"deal_id": {"$in": [d["id"] for d in await crm.deals_for(user)]}}]
    by_type, by_person = Counter(), defaultdict(Counter)
    async for a in _db().crm_activities.find(q, {"_id": 0, "type": 1, "by": 1}):
        by_type[a.get("type")] += 1
        by_person[a.get("by") or "system"][a.get("type")] += 1
    return {"days": days, "by_type": dict(by_type), "by_person": [{"person": p, "total": sum(c.values()), **c} for p, c in
                                                                   sorted(by_person.items(), key=lambda x: -sum(x[1].values()))]}


async def migrate_notes() -> int:
    """Once: deal notes written as events before activities existed are copied onto the timeline (the events stay)."""
    db = _db()
    if await db.settings.find_one({"key": "migrations", "crm_notes_to_activities_v1": {"$exists": True}}, {"_id": 1}):
        return 0
    n = 0
    async for ev in db.crm_deal_events.find({"kind": "note", "text": {"$nin": [None, ""]}}, {"_id": 0, "id": 1, "deal_id": 1, "text": 1, "by": 1,
                                                                                             "detected_at": 1, "at": 1}):
        d = await db.crm_deals.find_one({"id": ev["deal_id"]}, {"_id": 0, "company_id": 1})
        await log_activity("note", ev["text"], {"email": ev.get("by")}, deal_id=ev["deal_id"], company_id=(d or {}).get("company_id"),
                           at=ev.get("detected_at") or ev.get("at"), aid=f"note:{ev['id']}")
        n += 1
    await db.settings.update_one({"key": "migrations"}, {"$set": {"crm_notes_to_activities_v1": {"at": now_iso(), "copied": n}}}, upsert=True)
    return n


# --- Signals ("deals that need you") -------------------------------------------------------------------------------------

RULES = {
    "no_touch": ("risk", "No touch"), "close_date_passed": ("risk", "Close date passed"), "slipped_twice": ("risk", "Slipped twice"),
    "single_threaded": ("risk", "Single-threaded"), "missing_values": ("risk", "Add product values"),
    "unconfirmed_lines": ("risk", "Confirm product lines"), "approval_pending": ("risk", "Discount awaiting approval"),
    "stalled": ("risk", "Stalled"), "radar_intent": ("opportunity", "Radar intent"), "cross_sell": ("opportunity", "Cross-sell"),
}
SIGNAL_NOTIFY = {"no_touch": "no_touch", "close_date_passed": "close_date_passed", "stalled": "deal_stalled", "radar_intent": "radar_signal"}
SIGNAL_LOCK = asyncio.Lock()


def _action(kind: str, label: str, **kw) -> dict:
    return {"type": kind, "label": label, **{k: v for k, v in kw.items() if v is not None}}


def deal_actions(rule: str, d: dict, cfg: dict) -> dict:
    """What one click on the signal does. The UI runs `method` on `path` with `body`, or opens `link`."""
    did = d["id"]
    link = f"/admin/crm/deals/{did}"
    if rule == "no_touch":
        return _action("create_task", "Create a follow-up task", method="POST", path="/api/admin/crm/tasks",
                       body={"type": "call", "title": f"Follow up: {d.get('name')}", "deal_id": did, "due_at": _today(), "priority": "high"},
                       alt=_action("log_activity", "Log a touch", method="POST", path="/api/admin/crm/activities", body={"type": "call", "deal_id": did}),
                       link=link)
    if rule in ("close_date_passed", "slipped_twice"):
        nxt = (date.today() + timedelta(days=30)).isoformat()
        return _action("edit_field", "Change the close date", method="PATCH", path=f"/api/admin/crm/deals/{did}", field="close_date",
                       body={"close_date": nxt}, link=link)
    if rule == "single_threaded":
        return _action("open", "Add people to the deal", link=f"{link}?tab=people")
    if rule == "missing_values":
        return _action("add_lines", "Add product values", link=f"{link}?tab=lines")
    if rule == "unconfirmed_lines":
        return _action("review_lines", "Confirm the product lines", method="POST", path=f"/api/admin/crm/review/products/{did}", body={"action": "accept"},
                       link=f"{link}?tab=lines")
    if rule == "approval_pending":
        return _action("approval", "Review the discount", method="POST", path=f"/api/admin/crm/deals/{did}/approval", body={"action": "approve"},
                       link=link)
    if rule == "radar_intent":
        return _action("open", "See the Radar account", link=f"/admin/radar/accounts/{d.get('radar_company_id')}" if d.get("radar_company_id") else link)
    return _action("open", "Open the deal", link=link)


async def _touched_since(deal_ids: List[str], cutoff: str) -> set:
    db = _db()
    out = set()
    async for a in db.crm_activities.aggregate([{"$match": {"at": {"$gte": cutoff}, "deal_id": {"$exists": True}}}, {"$group": {"_id": "$deal_id"}}]):
        out.add(a["_id"])
    async for e in db.crm_deal_events.aggregate([{"$match": {"at": {"$gte": cutoff}, "source": {"$ne": "derived"}}}, {"$group": {"_id": "$deal_id"}}]):
        out.add(e["_id"])
    return out


async def compute_signals(now: Optional[str] = None) -> dict:
    """Recompute every rule over the live deals. New matches open a signal (and notify the owner for the kinds that
    notify); a signal whose condition cleared is removed unless someone marked it done; dismissed ones stay dismissed
    while the condition holds."""
    import crm
    if SIGNAL_LOCK.locked():
        return {"skipped": "running"}
    async with SIGNAL_LOCK:
        db = _db()
        cfg = await crm.settings()
        today = now or _today()
        no_touch_days = int(cfg.get("no_touch_days") or 14)
        cutoff = (date.fromisoformat(today) - timedelta(days=no_touch_days)).isoformat()
        deals = [d for d in await crm._deals_all() if not d.get("merged_into")]
        open_ = [d for d in deals if d.get("stage_group") == "open" and not d.get("legacy")]
        touched = await _touched_since([d["id"] for d in open_], cutoff)
        slips = Counter()
        async for e in db.crm_deal_events.find({"kind": "pushed_out", "at": {"$gte": (date.fromisoformat(today) - timedelta(days=365)).isoformat()}},
                                               {"_id": 0, "deal_id": 1}):
            slips[e["deal_id"]] += 1
        by_stage = defaultdict(list)
        for d in open_:
            if d.get("days_in_stage") is not None:
                by_stage[(d.get("pipeline_key") or "commercial", d.get("stage"))].append(d["days_in_stage"])
        medians = {k: sorted(v)[len(v) // 2] for k, v in by_stage.items() if len(v) >= 5}
        pres = (cm.STAGE_BY_KEY.get("presentation") or {}).get("order", 4)
        acc_ids = list({d["company_id"] for d in open_ if d.get("company_id")})
        accounts = {a["id"]: a async for a in db.crm_companies.find({"id": {"$in": acc_ids}}, {"_id": 0, "id": 1, "radar_company_id": 1, "name": 1})}
        radar_ids = [a["radar_company_id"] for a in accounts.values() if a.get("radar_company_id")]
        hot = set()
        since14 = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
        if radar_ids:
            async for r in db.companies.find({"id": {"$in": radar_ids}, "$or": [{"surge": True}, {"latest_signal_at": {"$gte": since14}}]},
                                             {"_id": 0, "id": 1}):
                hot.add(r["id"])
        found: Dict[str, dict] = {}

        def add(rule: str, d: dict, reason: str, *, entity: Optional[dict] = None, action: Optional[dict] = None, value: Optional[float] = None) -> None:
            kind, title = RULES[rule]
            ent = entity or {"obj": "deal", "id": d["id"]}
            key = f"{rule}:{ent['obj']}:{ent['id']}"
            found[key] = _compact({"key": key, "rule": rule, "kind": kind, "title": title, "reason": reason, "entity": ent,
                                   "deal_id": d["id"] if ent["obj"] == "deal" else None, "deal_name": d.get("name") if ent["obj"] == "deal" else None,
                                   "company_id": d.get("company_id"), "company_name": d.get("company_name"), "owner": d.get("owner"),
                                   "value": value if value is not None else d.get("amount"), "action": action or deal_actions(rule, d, cfg),
                                   "stage": d.get("stage_label"), "pipeline": d.get("pipeline_key")})

        for d in open_:
            if d["id"] not in touched and (d.get("created_date") or "") < cutoff and (d.get("last_activity") or "") < cutoff and \
                    (d.get("entered_stage_date") or "") < cutoff:
                add("no_touch", d, f"Nothing logged for {no_touch_days}+ days")
            if d.get("close_date") and d["close_date"] < today:
                add("close_date_passed", d, f"Close date {d['close_date']} has passed")
            if slips[d["id"]] >= 2:
                add("slipped_twice", d, f"Close date pushed out {slips[d['id']]} times in a year")
            if (d.get("stage_order") or 0) >= pres and len(d.get("contact_ids") or []) <= 1:
                add("single_threaded", d, "Only one person on the deal at this stage" if d.get("contact_ids") else "No people on the deal at this stage")
            if d.get("needs_lines"):
                add("missing_values", d, "This stage needs product lines with values")
            elif any(not x.get("confirmed") for x in d.get("lines") or []):
                add("unconfirmed_lines", d, "Product lines were inferred from the import: confirm them")
            if (d.get("approval") or {}).get("status") == "pending":
                add("approval_pending", d, f"A {float((d.get('approval') or {}).get('max_discount') or 0):g}% discount is waiting for approval")
            med = medians.get((d.get("pipeline_key") or "commercial", d.get("stage")))
            dis = d.get("days_in_stage")
            if dis is not None and ((med is not None and dis > max(2 * med, 30)) or (med is None and d.get("stalled"))):
                add("stalled", d, f"{int(dis)} days at {d.get('stage_label')}" + (f" (typical: {int(med)})" if med is not None else ""))
            acc = accounts.get(d.get("company_id")) or {}
            if acc.get("radar_company_id") in hot:
                add("radar_intent", {**d, "radar_company_id": acc["radar_company_id"]}, "New buying signals on this account in Radar",
                    action=_action("open", "See the Radar account", link=f"/admin/radar/accounts/{acc['radar_company_id']}"))
        # Cross-sell: customers whose Radar account has a cross-sell or up-sell play and no open deal.
        open_acc = {d.get("company_id") for d in open_}
        customers = [a async for a in db.crm_companies.find({"is_customer": True, "radar_company_id": {"$exists": True}, "merged_into": {"$exists": False}},
                                                             {"_id": 0, "id": 1, "name": 1, "owner": 1, "radar_company_id": 1}).limit(5000)
                     if a["id"] not in open_acc]
        fits = {}
        for i in range(0, len(customers), 1000):
            async for r in db.companies.find({"id": {"$in": [a["radar_company_id"] for a in customers[i:i + 1000]]}}, {"_id": 0, "id": 1, "product_fit": 1}):
                fits[r["id"]] = r.get("product_fit") or []
        for a in customers:
            play = next((p for p in fits.get(a["radar_company_id"]) or [] if p.get("kind") in ("cross_sell", "up_sell") and (p.get("fit") or 0) >= 70), None)
            if play:
                pseudo = {"id": a["id"], "name": a["name"], "company_id": a["id"], "company_name": a["name"], "owner": a.get("owner")}
                add("cross_sell", pseudo, f"{play.get('label')} fits: {(play.get('reasons') or ['a customer'])[0]}", entity={"obj": "company", "id": a["id"]},
                    value=None, action=_action("create_deal", "Start a deal", link=f"/admin/crm/accounts/{a['id']}?new=deal",
                                               body={"company_id": a["id"], "name": f"{a['name']} {play.get('label')}"}))
        # Write: new ones in, gone ones out, people's decisions kept.
        existing = {s["key"]: s async for s in db.crm_signals.find({}, {"_id": 0})}
        quiet = not existing and not await db.settings.find_one({"key": "crm_work", "signals_seeded": True}, {"_id": 1})
        people_emails: Dict[str, Optional[str]] = {}
        added = updated = removed = notified = 0
        for key, s in found.items():
            owner = s.get("owner")
            if owner not in people_emails:
                people_emails[owner] = await email_for_owner(owner)
            if people_emails[owner]:
                s["owner_email"] = people_emails[owner]
            old = existing.get(key)
            if not old:
                await db.crm_signals.insert_one({**s, "id": _id(), "status": "open", "at": now_iso(), "updated_at": now_iso()})
                added += 1
                if s["rule"] in SIGNAL_NOTIFY and s.get("owner_email") and not quiet:  # the first run seeds quietly
                    notified += await notify(s["owner_email"], SIGNAL_NOTIFY[s["rule"]], f"{s['title']}: {s.get('deal_name') or s.get('company_name')}",
                                             s["reason"], entity=s["entity"])
            else:
                changes = {k: v for k, v in s.items() if old.get(k) != v}
                if changes:
                    await db.crm_signals.update_one({"key": key}, {"$set": {**changes, "updated_at": now_iso()}})
                    updated += 1
        gone = [k for k, s in existing.items() if k not in found and s.get("status") in ("open", "dismissed")]
        if gone:
            await db.crm_signals.delete_many({"key": {"$in": gone}})
            removed = len(gone)
        if quiet:
            await _save_state(signals_seeded=True)
        old_done = (datetime.now(timezone.utc) - timedelta(days=SIGNAL_KEEP_DAYS)).isoformat()
        await db.crm_signals.delete_many({"status": "done", "resolved_at": {"$lt": old_done}})
        return {"open": len(found), "added": added, "updated": updated, "removed": removed, "notified": notified}


class SignalPatch(BaseModel):
    status: Literal["open", "done", "dismissed"]
    note: Optional[str] = Field(default=None, max_length=300)


async def _visible_signal_filter(user: dict) -> dict:
    import crm
    sc = await crm.scope_for(user)
    if sc["scope"] == "all":
        return {}
    ids = [d["id"] for d in await crm.deals_for(user)]
    owners = sc["owners"] or ["-"]
    return {"$or": [{"deal_id": {"$in": ids}}, {"entity.obj": "company", "owner": {"$in": owners}}]}


@router.get("/signals")
async def list_signals(user: dict = Depends(get_current_admin), status: Optional[Literal["open", "done", "dismissed", "all"]] = "open",
                       kind: Optional[Literal["risk", "opportunity"]] = None, rule: Optional[str] = None, deal_id: Optional[str] = None,
                       company_id: Optional[str] = None, mine: bool = False, limit: int = Query(100, ge=1, le=500)):
    """Signals on the deals and accounts you can see, biggest first, each with its one-click action."""
    q = await _visible_signal_filter(user)
    if status != "all":
        q["status"] = status
    for k, v in (("kind", kind), ("rule", rule), ("deal_id", deal_id), ("company_id", company_id)):
        if v:
            q[k] = v
    if mine:
        q["owner_email"] = (user.get("email") or "").lower()
    rows = await _db().crm_signals.find(q, {"_id": 0}).sort([("value", -1)]).to_list(2000)
    counts = Counter(s["rule"] for s in rows)
    return {"signals": rows[:limit], "total": len(rows), "by_rule": [{"rule": r, "label": RULES.get(r, (None, r))[1], "count": c} for r, c in counts.most_common()],
            "rules": {k: {"kind": v[0], "label": v[1]} for k, v in RULES.items()}}


@router.patch("/signals/{signal_id}", dependencies=[can_work])
async def patch_signal(signal_id: str, body: SignalPatch, user: dict = Depends(get_current_admin)):
    q = {"id": signal_id, **(await _visible_signal_filter(user))}
    s = await _db().crm_signals.find_one(q, {"_id": 0})
    if not s:
        raise HTTPException(status_code=404, detail="Signal not found")
    sets = {"status": body.status, "updated_at": now_iso()}
    upd: dict = {"$set": sets}
    if body.status == "open":
        upd["$unset"] = {"resolved_at": "", "resolved_by": "", "note": ""}
    else:
        sets.update({"resolved_at": now_iso(), "resolved_by": (user.get("email") or "").lower()})
        if body.note:
            sets["note"] = body.note
    await _db().crm_signals.update_one({"id": signal_id}, upd)
    return await _db().crm_signals.find_one({"id": signal_id}, {"_id": 0})


# --- Time-based notifications (ops loop) ----------------------------------------------------------------------------------

async def _state() -> dict:
    return await _db().settings.find_one({"key": "crm_work"}, {"_id": 0}) or {}


async def _save_state(**vals) -> None:
    await _db().settings.update_one({"key": "crm_work"}, {"$set": vals}, upsert=True)


async def tasks_due(today: Optional[str] = None) -> int:
    """Task due today (once a day) and overdue (once per task)."""
    today = today or _today()
    n = 0
    async for t in _db().crm_tasks.find({"status": "open", "due_at": {"$lt": (date.fromisoformat(today) + timedelta(days=1)).isoformat()}},
                                        {"_id": 0, "id": 1, "title": 1, "due_at": 1, "owner_email": 1}).limit(5000):
        ent = {"obj": "task", "id": t["id"]}
        if _due_day(t["due_at"]) == today:
            n += await notify(t["owner_email"], "task_due", f"Due today: {t['title']}", "", entity=ent, dedupe=f"task_due:{t['id']}:{today}")
        else:
            n += await notify(t["owner_email"], "task_overdue", f"Overdue: {t['title']}", f"It was due {_due_day(t['due_at'])}.", entity=ent,
                              dedupe=f"task_overdue:{t['id']}")
    return n


async def imports_finished(since: str) -> int:
    """Admins hear when a CRM import or a Digiprise sync finished or failed."""
    n = 0
    async for j in _db().crm_imports.find({"finished_at": {"$gt": since}, "status": {"$in": ["done", "failed"]}},
                                          {"_id": 0, "id": 1, "status": 1, "object": 1, "filename": 1, "counts": 1, "error": 1, "warning": 1}):
        ok = j["status"] == "done"
        what = f"{(j.get('object') or 'CRM')} import" + (f" ({j['filename']})" if j.get("filename") else "")
        c = j.get("counts") or {}
        body = (f"{c.get('added', 0)} added, {c.get('updated', 0)} updated." if ok else (j.get("error") or "")[:300]) + \
            (f" {j['warning']}" if ok and j.get("warning") else "")
        n += await notify_admins("import_finished" if ok else "import_failed", f"{what} {'finished' if ok else 'failed'}", body,
                                 dedupe=f"import:{j['id']}:{j['status']}", link="/admin/settings/crm")
    conn = await _db().settings.find_one({"key": "digiprise_connection"}, {"_id": 0, "state.last_sync": 1}) or {}
    last = (conn.get("state") or {}).get("last_sync") or {}
    if last.get("at") and last["at"] > since:
        ok = bool(last.get("ok"))
        n += await notify_admins("import_finished" if ok else "import_failed", f"Digiprise sync {'finished' if ok else 'failed'}",
                                 "" if ok else "See Data and sync for the error.", dedupe=f"sync:{last['at']}", link="/admin/crm/data")
    return n


async def quota_pace(today: Optional[str] = None) -> int:
    """Weekly (Mondays, or the first run of the week): each rep with a quarterly quota hears where they stand."""
    import crm
    import crm_metrics as mx
    today = today or _today()
    t = date.fromisoformat(today)
    week = f"{t.isocalendar()[0]}-W{t.isocalendar()[1]:02d}"
    st = await _state()
    if st.get("quota_week") == week:
        return 0
    period = cm.quarter_of(today)
    s, e = mx.quarter_bounds(period)
    quotas = await _db().crm_quotas.find({"period": period, "family": {"$in": [None, ""]}}, {"_id": 0}).to_list(500)
    if not quotas:
        quotas = [q for q in await _db().crm_quotas.find({"period": period}, {"_id": 0}).to_list(500) if not q.get("family")]
    people = await crm.people_map()
    by_email = {(p.get("email") or "").lower(): p for p in people.values() if p.get("email")}
    deals = (await crm._deals_all())
    n = 0
    for q in quotas:
        email = (q.get("owner_email") or "").lower()
        p = by_email.get(email)
        if not p:
            continue
        mine = [d for d in deals if cm.name_key(d.get("owner")) == cm.name_key(p["name"])]
        mine, _ = mx.clean(mine, mx.Options(include_legacy=False))
        won = mx.total(mx.won_in(mine, s, e))
        pc = mx.pace(won, float(q.get("amount_usd") or 0), s, e, today)
        if pc["status"] == "no_quota":
            continue
        title = {"ahead": "You are ahead of pace", "close": "You are close to pace", "behind": "You are behind pace"}[pc["status"]]
        body = f"Won ${won:,.0f} of ${pc['quota']:,.0f} ({pc['attainment'] * 100:.0f}%)."
        if pc["gap"]:
            body += f" ${pc['needed_per_week']:,.0f} a week closes the gap."
        n += await notify(email, "quota_pace", f"{title} for {period}", body, link="/admin/crm", dedupe=f"quota_pace:{period}:{week}")
    await _save_state(quota_week=week)
    return n


async def digest(today: Optional[str] = None) -> int:
    """The optional daily email (off unless a person switches it on): their unread CRM notifications in one email."""
    import emailer
    today = today or _today()
    st = await _state()
    if st.get("digest_day") == today or not emailer.email_provider():
        return 0
    sent = 0
    async for u in _db().users.find({"inbox_digest": True, "disabled": {"$ne": True}}, {"_id": 0, "email": 1, "name": 1}):
        items = await _db().crm_inbox.find({"user_email": u["email"].lower(), "read_at": {"$exists": False}, "at": {"$gte": _days_ago(1)}},
                                           {"_id": 0, "title": 1, "body": 1}).sort("at", -1).to_list(30)
        if not items:
            continue
        from html import escape
        rows = "".join(f"<li><b>{escape(i['title'])}</b>{(' – ' + escape(i.get('body') or '')) if i.get('body') else ''}</li>" for i in items)
        html = f"<p>Hi {escape(u.get('name') or '')},</p><p>Your CRM notifications from the last day:</p><ul>{rows}</ul>" \
               f"<p>Open MarkHub to act on them. You can switch this email off in your notification settings.</p>"
        try:
            if await emailer.send_email(to=u["email"], subject=f"MarkHub: {len(items)} CRM notification{'s' if len(items) != 1 else ''}", html=html):
                sent += 1
        except Exception:  # noqa: BLE001
            logger.exception("CRM digest to a user failed")
    await _save_state(digest_day=today)
    return sent


MAINTAIN_LOCK = asyncio.Lock()


async def maintain(force: bool = False) -> dict:
    """Called by the ops background loop every few minutes: signals, time-based notifications, the weekly forecast
    snapshot, the daily digest, clean-up, and the one-time notes copy. Each part fails on its own."""
    if MAINTAIN_LOCK.locked():
        return {"skipped": "running"}
    out: dict = {}
    async with MAINTAIN_LOCK:
        st = await _state()
        started = now_iso()
        since = st.get("events_since") or (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        steps = [("notes", migrate_notes), ("signals", compute_signals), ("tasks", tasks_due), ("imports", lambda: imports_finished(since)),
                 ("assigned", lambda: events_to_inbox(since)), ("quota", quota_pace), ("digest", digest)]
        import crm_insights
        steps.append(("forecast_snapshot", crm_insights.forecast_snapshot))
        for name, fn in steps:
            try:
                out[name] = await fn()
            except Exception:  # noqa: BLE001
                logger.exception("CRM upkeep step %s failed", name)
                out[name] = "failed"
        await _save_state(events_since=started)
        try:
            await _db().crm_inbox.delete_many({"at": {"$lt": (datetime.now(timezone.utc) - timedelta(days=INBOX_DAYS)).isoformat()}})
        except Exception:  # noqa: BLE001
            logger.exception("inbox clean-up failed")
    return out
