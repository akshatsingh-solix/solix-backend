import asyncio
import csv
import io
import re
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Literal

from fastapi import APIRouter, Depends, Query, HTTPException
import perf  # exports are built whole in memory: a few at a time (perf.heavy_slot)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field

import cache
import internal_traffic
from database import db, now_iso
from auth import get_current_admin, require_roles
from emailer import ALERT_TYPES, get_alert_recipient

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(get_current_admin)])

CSV_FIELDS = ["id", "created_at", "type", "status", "owner", "name", "email", "company", "job_title", "phone", "interest", "role", "resource", "message", "source", "source_page", "notes", "updated_at", "internal"]
STATUSES = ("new", "contacted", "qualified")


def _query(type: Optional[str], q: Optional[str], status: Optional[str] = None, owner: Optional[str] = None, mode: str = "exclude") -> dict:
    clauses = [c for c in [internal_traffic.scope(mode)] if c]
    if type and type != "all":
        clauses.append({"type": type})
    if status and status != "all":
        clauses.append({"$or": [{"status": {"$exists": False}}, {"status": "new"}]} if status == "new" else {"status": status})
    if owner and owner != "all":
        clauses.append({"$or": [{"owner": {"$exists": False}}, {"owner": None}, {"owner": ""}]} if owner == "unassigned" else {"owner": owner})
    if q and q.strip():
        rx = {"$regex": re.escape(q.strip()[:200]), "$options": "i"}  # typed text, never a pattern
        clauses.append({"$or": [{"name": rx}, {"email": rx}, {"company": rx}, {"message": rx}, {"interest": rx}, {"role": rx}, {"resource": rx}, {"notes": rx}, {"owner": rx}]})
    return {"$and": clauses} if clauses else {}


def csv_safe(v):
    """A cell a spreadsheet would run as a formula (visitor-typed fields can start with = + - @, or a tab or carriage
    return before one) is prefixed with a quote, so it is shown as text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


@router.get("/stats")
async def stats(mode: str = Depends(internal_traffic.view_mode)):
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    scope = internal_traffic.scope(mode)
    group = lambda field: db.submissions.aggregate([{"$match": scope}, {"$group": {"_id": f"${field}", "count": {"$sum": 1}}}]).to_list(None)  # noqa: E731
    # Independent counts: one round trip's worth of latency instead of eight.
    total, last_7, types, chat_leads, alerts_sent, statuses, owners, internal = await asyncio.gather(
        db.submissions.count_documents(scope),
        db.submissions.count_documents(internal_traffic.scoped({"created_at": {"$gte": week_ago}}, mode)),
        group("type"),
        db.submissions.count_documents(internal_traffic.scoped({"source": "chat"}, mode)),
        db.notifications.count_documents({"status": "sent"}),
        group("status"),
        group("owner"),
        db.submissions.count_documents({"internal": True}),
    )
    by_type = {r["_id"]: r["count"] for r in types}
    by_status, by_owner = {}, {}
    for r in statuses:
        key = r["_id"] or "new"
        by_status[key] = by_status.get(key, 0) + r["count"]
    for r in owners:
        key = r["_id"] or "unassigned"
        by_owner[key] = by_owner.get(key, 0) + r["count"]
    return {"total": total, "last_7_days": last_7, "by_type": by_type, "by_status": by_status, "by_owner": by_owner, "chat_leads": chat_leads, "alerts_sent": alerts_sent,
            "internal": {"mode": mode, "submissions": internal}}


@router.get("/submissions")
async def list_submissions(type: Optional[str] = None, q: Optional[str] = None, status: Optional[str] = None, owner: Optional[str] = None, page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200),
                           mode: str = Depends(internal_traffic.view_mode)):
    query = _query(type, q, status, owner, mode)
    cursor = db.submissions.find(query, {"_id": 0}).sort("created_at", -1).skip((page - 1) * page_size).limit(page_size)
    total, items = await asyncio.gather(db.submissions.count_documents(query), cursor.to_list(page_size))
    for it in items:
        it.setdefault("status", "new")
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/submissions/export", dependencies=[Depends(perf.heavy_slot)])
async def export_submissions(type: Optional[str] = None, q: Optional[str] = None, status: Optional[str] = None, owner: Optional[str] = None,
                             mode: str = Depends(internal_traffic.view_mode)):
    docs = await db.submissions.find(_query(type, q, status, owner, mode), {"_id": 0}).sort("created_at", -1).to_list(10000)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for d in docs:
        d.setdefault("status", "new")
        writer.writerow({k: csv_safe(d.get(k, "")) for k in CSV_FIELDS})
    buf.seek(0)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="solix-leads-{stamp}.csv"'})


@router.delete("/submissions/{submission_id}", status_code=204, dependencies=[Depends(require_roles("admin"))])
async def delete_submission(submission_id: str):
    res = await db.submissions.delete_one({"id": submission_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Submission not found")
    return None


class LeadUpdate(BaseModel):
    status: Optional[Literal["new", "contacted", "qualified"]] = None
    notes: Optional[str] = Field(default=None, max_length=4000)
    owner: Optional[str] = Field(default=None, max_length=200)


@router.patch("/submissions/{submission_id}", dependencies=[Depends(require_roles("admin", "sales"))])
async def update_submission(submission_id: str, body: LeadUpdate):
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    if "owner" in body.model_fields_set:
        changes["owner"] = body.owner.strip() or None
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to update")
    changes["updated_at"] = now_iso()
    res = await db.submissions.find_one_and_update({"id": submission_id}, {"$set": changes}, projection={"_id": 0}, return_document=True)
    if not res:
        raise HTTPException(status_code=404, detail="Submission not found")
    res.setdefault("status", "new")
    return res


@router.post("/submissions/{submission_id}/internal", dependencies=[Depends(require_roles("admin", "sales"))])
async def set_submission_internal(submission_id: str, body: internal_traffic.FlagIn, user: dict = Depends(get_current_admin)):
    """Mark a form submission's person internal or not; with a lead behind it, the whole lead follows."""
    if not await db.submissions.find_one({"id": submission_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Submission not found")
    await internal_traffic.clear("submission", submission_id, internal=body.internal, by=user["email"])
    res = await db.submissions.find_one({"id": submission_id}, {"_id": 0})
    if not res:
        raise HTTPException(status_code=404, detail="Submission not found")
    res.setdefault("status", "new")
    return res


class TeamMember(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr


class Team(BaseModel):
    members: List[TeamMember] = Field(max_length=100)


@router.get("/team")
async def get_team():
    doc = await db.settings.find_one({"key": "team"}, {"_id": 0})
    return {"members": (doc or {}).get("members", [])}


@router.put("/team", dependencies=[Depends(require_roles("admin"))])
async def put_team(body: Team, user: dict = Depends(get_current_admin)):
    """Replaces the whole list (older clients and scripts). Settings uses /api/admin/people, which hands a leaver's
    accounts over first; changes made here are still written to the people log."""
    import people
    before = {m["email"].lower(): m for m in ((await db.settings.find_one({"key": "team"}, {"_id": 0}) or {}).get("members") or [])}
    seen, members = set(), []
    for m in body.members:
        email = m.email.lower()
        if email not in seen:
            seen.add(email)
            members.append({"name": m.name.strip(), "email": email})
    await db.settings.update_one({"key": "team"}, {"$set": {"members": members, "updated_at": now_iso()}}, upsert=True)
    for m in members:
        if m["email"] not in before:
            await people.log("added", user["email"], name=m["name"], email=m["email"], via="bulk save")
    for email, m in before.items():
        if email not in seen:
            await people.log("removed", user["email"], name=m.get("name"), email=email, via="bulk save")
    cache.bump("radar_ctx")  # the Radar routes accounts to these names
    cache.bump("internal")  # team members count as internal traffic
    return {"members": members}


class AlertSettings(BaseModel):
    alert_email: Optional[EmailStr] = None


@router.get("/settings")
async def get_settings():
    return {"alert_email": await get_alert_recipient(), "alert_types": sorted(ALERT_TYPES)}


@router.put("/settings", dependencies=[Depends(require_roles("admin"))])
async def update_settings(body: AlertSettings):
    await db.settings.update_one({"key": "alerts"}, {"$set": {"alert_email": body.alert_email, "updated_at": now_iso()}}, upsert=True)
    return {"alert_email": await get_alert_recipient(), "alert_types": sorted(ALERT_TYPES)}


@router.get("/notifications")
async def list_notifications(limit: int = Query(20, le=100)) -> List[dict]:
    return await db.notifications.find({}, {"_id": 0}).sort("created_at", -1).to_list(limit)


# --- Sol concierge conversations ---
@router.get("/chats", dependencies=[Depends(require_roles("admin", "sales"))])
async def list_chats(page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100), q: Optional[str] = None,
                     mode: str = Depends(internal_traffic.view_mode)):
    """One row per conversation, newest first, with whether it produced a lead."""
    match = {"content": {"$regex": re.escape(q.strip()[:200]), "$options": "i"}} if q and q.strip() else {}
    pipeline = [
        {"$match": internal_traffic.scoped(match, mode)},
        {"$sort": {"created_at": 1}},
        {"$group": {
            "_id": "$session_id",
            "started_at": {"$first": "$created_at"},
            "last_at": {"$last": "$created_at"},
            "messages": {"$sum": 1},
            "internal": {"$max": {"$cond": [{"$eq": ["$internal", True]}, 1, 0]}},
            "first_question": {"$first": {"$cond": [{"$eq": ["$role", "user"]}, "$content", None]}},
            "pages": {"$addToSet": "$page"},
            "models": {"$addToSet": "$model"},
        }},
        {"$sort": {"last_at": -1}},
        {"$facet": {"total": [{"$count": "n"}], "items": [{"$skip": (page - 1) * page_size}, {"$limit": page_size}]}},
    ]
    res = (await db.chat_messages.aggregate(pipeline).to_list(1))[0]
    items = res["items"]
    # A conversation's lead is its strongest outcome: demo > expert question > contact details shared.
    rank = {"demo": 3, "contact": 2, "chat": 1}
    leads, contacts = {}, {}
    async for d in db.submissions.find({"source": "chat", "source_page": {"$in": [f"chat:{i['_id']}" for i in items]}},
                                       {"_id": 0, "source_page": 1, "type": 1, "name": 1, "email": 1, "phone": 1, "company": 1, "job_title": 1}):
        sid = d["source_page"][5:]
        if rank.get(d["type"], 0) > rank.get(leads.get(sid), 0):
            leads[sid] = d["type"]
        c = contacts.setdefault(sid, {})
        for k in ("name", "email", "phone", "company", "job_title"):
            if d.get(k) and not c.get(k):
                c[k] = d[k]
    return {
        "total": res["total"][0]["n"] if res["total"] else 0,
        "items": [{
            "session_id": i["_id"], "started_at": i["started_at"], "last_at": i["last_at"], "messages": i["messages"],
            "first_question": (i["first_question"] or "")[:200], "pages": [p for p in i["pages"] if p][:5],
            "models": [m for m in i["models"] if m], "lead": leads.get(i["_id"]), "contact": contacts.get(i["_id"]) or None,
            "internal": bool(i.get("internal")),
        } for i in items],
        "internal_mode": mode,
    }


@router.post("/chats/{session_id}/internal", dependencies=[Depends(require_roles("admin", "sales", "editor"))])
async def set_chat_internal(session_id: str, body: internal_traffic.FlagIn, user: dict = Depends(get_current_admin)):
    """Mark a Sol conversation internal (a colleague testing Sol) or not; a lead from it follows."""
    return await internal_traffic.clear("chat", session_id, internal=body.internal, by=user["email"])


@router.get("/chats/{session_id}", dependencies=[Depends(require_roles("admin", "sales"))])
async def get_chat(session_id: str):
    return await db.chat_messages.find({"session_id": session_id}, {"_id": 0}).sort("created_at", 1).to_list(500)
