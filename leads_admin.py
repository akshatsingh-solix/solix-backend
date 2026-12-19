"""Admin APIs for leads, leadership reports, exports, saved views, scoring
settings and staff users."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import perf  # exports are built whole in memory: a few at a time (perf.heavy_slot)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field

import cache
import internal_traffic
import scoring
import tracking_sites
from auth import ROLES, get_current_admin, hash_password_async, require_roles
from database import db, now_iso
from intent import get_scoring_settings, rescore_all, rollup_lead

router = APIRouter(prefix="/api/admin", tags=["leads-admin"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))
admin_only = Depends(require_roles("admin"))

LINE_LABELS = {k: v["label"] for k, v in scoring.PRODUCT_LINES.items()}
CHANNELS = ("paid", "organic_search", "social", "email", "referral", "chat", "outbound", "direct")
LEAD_LIST_FIELDS = {"_id": 0, "direct_scores": 0, "stage_history": 0, "history": 0, "visitor_ids": 0, "industries": 0}


# --- Filters ------------------------------------------------------------------

class LeadFilters(BaseModel):
    q: Optional[str] = None
    line: Optional[str] = None
    product: Optional[str] = None
    stage: Optional[str] = None
    owner: Optional[str] = None
    channel: Optional[str] = None
    country: Optional[str] = None
    industry: Optional[str] = None
    min_score: Optional[float] = None
    date_field: Literal["created_at", "last_activity_at", "mql_at"] = "created_at"
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    active_days: Optional[int] = None
    linked: Optional[Literal["radar", "outbound", "dnc"]] = None
    # Internal traffic (Solix's own people): exclude (default), include, or only. None = the admin's default.
    internal: Optional[Literal["exclude", "include", "only"]] = None


def filters_dep(
    q: Optional[str] = None, line: Optional[str] = None, product: Optional[str] = None, stage: Optional[str] = None,
    owner: Optional[str] = None, channel: Optional[str] = None, country: Optional[str] = None, industry: Optional[str] = None,
    min_score: Optional[float] = None, date_field: Literal["created_at", "last_activity_at", "mql_at"] = "created_at",
    date_from: Optional[str] = None, date_to: Optional[str] = None, active_days: Optional[int] = Query(None, ge=1, le=365),
    linked: Optional[Literal["radar", "outbound", "dnc"]] = None,
    internal: Optional[Literal["exclude", "include", "only"]] = None,
) -> LeadFilters:
    return LeadFilters(**{k: v for k, v in locals().items()})


def _day_start(s: str) -> str:
    return s if "T" in s else f"{s}T00:00:00+00:00"


def _day_end(s: str) -> str:
    return s if "T" in s else f"{s}T23:59:59.999999+00:00"


def lead_query(f: LeadFilters, mode: Optional[str] = None) -> dict:
    clauses: list = []
    internal = internal_traffic.scope(mode or f.internal or "exclude")
    if internal:
        clauses.append(internal)
    if f.q:
        rx = {"$regex": re.escape(f.q.strip()), "$options": "i"}
        clauses.append({"$or": [{"name": rx}, {"email": rx}, {"company": rx}, {"job_title": rx}, {"notes": rx}, {"tags": rx}]})
    if f.line and f.line != "all":
        clauses.append({"primary_line": None if f.line == "none" else f.line})
    if f.product and f.product != "all":
        clauses.append({f"product_scores.{f.product}": {"$gt": 0}})
    if f.stage and f.stage != "all":
        if f.stage == "mql_plus":
            clauses.append({"stage": {"$in": ["mql", "sal", "sql", "opportunity", "won"]}})
        elif f.stage == "sql_plus":
            clauses.append({"stage": {"$in": ["sql", "opportunity", "won"]}})
        else:
            clauses.append({"stage": f.stage})
    if f.owner and f.owner != "all":
        clauses.append({"owner": {"$in": [None, ""]}} if f.owner == "unassigned" else {"owner": f.owner})
    if f.channel and f.channel != "all":
        clauses.append({"channel": f.channel})
    if f.linked == "radar":  # on a Radar account
        clauses.append({"company_id": {"$nin": [None, ""]}})
    elif f.linked == "outbound":  # sourced or touched by outbound
        clauses.append({"tags": "outbound"})
    elif f.linked == "dnc":
        clauses.append({"do_not_contact": {"$nin": [None, ""]}})
    if f.country and f.country != "all":
        clauses.append({"country": f.country})
    if f.industry and f.industry != "all":
        clauses.append({"industry": f.industry})
    if f.min_score is not None:
        clauses.append({"score": {"$gte": f.min_score}})
    if f.date_from:
        clauses.append({f.date_field: {"$gte": _day_start(f.date_from)}})
    if f.date_to:
        clauses.append({f.date_field: {"$lte": _day_end(f.date_to)}})
    if f.active_days:
        since = (datetime.now(timezone.utc) - timedelta(days=f.active_days)).isoformat()
        clauses.append({"last_activity_at": {"$gte": since}})
    return {"$and": clauses} if clauses else {}


SORTS = {"score": [("score", -1)], "recent": [("last_activity_at", -1)], "created": [("created_at", -1)], "mql": [("mql_at", -1)], "name": [("name", 1)]}


def _decorate(lead: dict) -> dict:
    lead["primary_line_label"] = LINE_LABELS.get(lead.get("primary_line"))
    lead.setdefault("stage", "lead")
    return lead


# --- Leads --------------------------------------------------------------------

@router.get("/leads")
async def list_leads(f: LeadFilters = Depends(filters_dep), sort: str = "score", page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200)):
    mode = await internal_traffic.view_mode(f.internal)
    query = lead_query(f, mode)
    cursor = db.leads.find(query, LEAD_LIST_FIELDS)
    for field, direction in SORTS.get(sort, SORTS["score"]):
        cursor = cursor.sort(field, direction)
    total, items, hidden = await asyncio.gather(db.leads.count_documents(query), cursor.skip((page - 1) * page_size).limit(page_size).to_list(page_size),
                                                db.leads.count_documents(lead_query(f, "only")) if mode == "exclude" else _zero())
    return {"items": [_decorate(i) for i in items], "total": total, "page": page, "page_size": page_size,
            "internal": {"mode": mode, "hidden": hidden}}  # how many of the team's own leads these filters leave out


@router.get("/leads/meta")
async def leads_meta():
    """Everything the filter bar needs: lines, products, stages, owners, countries."""
    team, countries, settings = await asyncio.gather(db.settings.find_one({"key": "team"}, {"_id": 0}), db.leads.distinct("country"), get_scoring_settings())
    team = team or {}
    countries = sorted({c for c in countries if c})
    return {
        "lines": [{"key": k, "label": v["label"], "products": v["products"]} for k, v in scoring.PRODUCT_LINES.items()],
        "stages": scoring.STAGES, "channels": list(CHANNELS), "industries": sorted(scoring.INDUSTRIES),
        "owners": team.get("members", []), "countries": countries, "settings": settings,
    }


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: str):
    lead = await db.leads.find_one({"id": lead_id}, {"_id": 0})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    subs, events, deliveries, linked = await asyncio.gather(
        db.submissions.find({"$or": [{"lead_id": lead["id"]}, {"email": lead["email"]}]}, {"_id": 0}).sort("created_at", -1).to_list(100),
        db.events.find({"visitor_id": {"$in": lead["visitor_ids"]}}, {"_id": 0, "at_dt": 0}).sort("at", -1).to_list(300) if lead.get("visitor_ids") else _empty(),
        db.deliveries.find({"email": lead["email"], "status": {"$in": ["sent", "failed"]}}, {"_id": 0}).sort("created_at", -1).to_list(50),
        _linked(lead))
    timeline = [{"kind": "form", "at": s["created_at"], "type": s["type"], "detail": s.get("interest") or s.get("resource") or s.get("message"), "source_page": s.get("source_page")} for s in subs]
    timeline += [{"kind": "event", "at": e["at"], "type": e["type"], "path": e.get("path"), "topics": e.get("topics"), "points": e.get("points"), "meta": e.get("meta"),
                  "site": tracking_sites.site_of(e), "url": tracking_sites.page_url(e), "session": e.get("session_id"),
                  "content_type": e.get("content_type"), "stage": e.get("stage")} for e in events]
    timeline += [{"kind": "stage", "at": h["at"], "type": h["stage"], "detail": h.get("reason"), "by": h.get("by")} for h in lead.get("stage_history") or []]
    timeline += [{"kind": "email", "at": d["created_at"], "type": f"asset_{d['status']}", "detail": d.get("title"), "meta": {"attached": d.get("attached"), "reason": d.get("detail")}} for d in deliveries]
    timeline += [{"kind": "activity", "at": h["at"], "type": h.get("action"), "detail": h.get("detail"), "by": h.get("by")} for h in lead.get("history") or []]
    timeline += linked.pop("timeline")
    import jessica
    chats = await jessica.for_lead(lead["email"], lead.get("visitor_ids") or [])
    timeline += [{"kind": "chat", "at": c.get("updated_at") or c.get("received_at"), "type": "jessica", "detail": c.get("summary") or c.get("interest"),
                  "url": c.get("page_url"), "site": "solix.com"} for c in chats]
    timeline.sort(key=lambda x: x["at"] or "", reverse=True)
    products = sorted(((p, v) for p, v in (lead.get("product_scores") or {}).items()), key=lambda x: -x[1])
    return {
        "lead": _decorate(lead),
        "breakdown": {
            "fit": lead.get("fit_breakdown") or {},
            "lines": [{"key": k, "label": LINE_LABELS.get(k, k), "score": v} for k, v in sorted((lead.get("line_scores") or {}).items(), key=lambda x: -x[1])],
            "products": [{"slug": p, "line": scoring.PRODUCT_TO_LINE.get(p), "score": v} for p, v in products],
        },
        "submissions": subs,
        "timeline": timeline[:300],
        **linked,
        "jessica": chats,
    }


async def _empty() -> list:
    return []


async def _zero() -> int:
    return 0


async def _null() -> None:
    return None


ACCOUNT_FIELDS = {"_id": 0, "id": 1, "name": 1, "status": 1, "strength": 1, "score": 1, "owner": 1, "owner_name": 1, "territory": 1, "signal_count": 1,
                  "competitors": 1, "research_score": 1, "research_verdict": 1, "excluded_reason": 1, "surge": 1}


async def _linked(lead: dict) -> dict:
    """The same person elsewhere: their Radar account, outbound record, events and do-not-contact status."""
    import compliance
    email = lead["email"]
    account, contacts, regs, sup = await asyncio.gather(
        db.companies.find_one({"id": lead["company_id"]}, ACCOUNT_FIELDS) if lead.get("company_id") else _null(),
        db.contacts.find({"email": email}, {"_id": 0, "id": 1, "company_id": 1, "email_status": 1, "suppressed": 1, "persona": 1, "source": 1, "created_at": 1}).to_list(5),
        db.event_registrations.find({"email": email}, {"_id": 0, "event": 1, "status": 1, "ticket_name": 1, "checked_in": 1, "checked_in_at": 1, "created_at": 1}).to_list(20),
        db.suppression.find_one({"email_hash": compliance.email_hash(email)}, {"_id": 0, "reason": 1, "added_at": 1, "source": 1}))
    cids = [c["id"] for c in contacts]
    enrollments, sends, replies = await asyncio.gather(
        db.enrollments.find({"contact_id": {"$in": cids}}, {"_id": 0, "steps": 0, "history": 0, "gate": 0}).sort("created_at", -1).to_list(20) if cids else _empty(),
        db.sends.find({"$or": [{"contact_id": {"$in": cids}}, {"email": email}]}, {"_id": 0, "body": 0}).sort("sent_at", -1).to_list(50),
        db.reply_log.find({"$or": [{"contact_id": {"$in": cids}}, {"email": email}]}, {"_id": 0, "meta": 0}).sort("received_at", -1).to_list(20))
    timeline = [{"kind": "outbound", "at": e.get("created_at"), "type": "enrolled", "detail": e.get("sequence_name"), "meta": {"status": e.get("status")}} for e in enrollments]
    timeline += [{"kind": "outbound", "at": x.get("sent_at") or x.get("created_at"), "type": "bounced" if x.get("bounced") else "sent", "detail": x.get("subject"),
                  "meta": {"step": x.get("step"), "status": x.get("status")}} for x in sends]
    timeline += [{"kind": "outbound", "at": r.get("received_at"), "type": "reply", "detail": (r.get("text") or "")[:200], "meta": {"label": r.get("label")}} for r in replies]
    timeline += [{"kind": "attended", "at": r["checked_in_at"], "type": "checked_in", "detail": r.get("event")} for r in regs if r.get("checked_in_at")]
    return {
        "account": account,
        "outbound": {"contacts": contacts, "enrollments": enrollments, "sends": len(sends), "replies": [{k: r.get(k) for k in ("label", "received_at", "source")} for r in replies]},
        "events": regs,
        "suppressed": sup,
        "timeline": timeline,
    }


class LeadPatch(BaseModel):
    stage: Optional[Literal[tuple(scoring.STAGES)]] = None  # type: ignore[valid-type]
    owner: Optional[str] = Field(default=None, max_length=200)
    notes: Optional[str] = Field(default=None, max_length=5000)
    tags: Optional[List[str]] = Field(default=None, max_length=20)
    reason: Optional[str] = Field(default=None, max_length=300)


async def _apply_patch(lead: dict, body: LeadPatch, user: dict) -> dict:
    changes: dict = {}
    notes: list = []
    if body.owner is not None and (body.owner.strip().lower() or None) != lead.get("owner"):
        changes["owner"] = body.owner.strip().lower() or None
        notes.append({"at": now_iso(), "by": user["email"], "action": "owner", "detail": f"Owner → {changes['owner'] or 'unassigned'}"})
    if body.notes is not None:
        changes["notes"] = body.notes
    if body.tags is not None:
        changes["tags"] = [t.strip()[:40] for t in body.tags if t.strip()]
    if body.stage and body.stage != lead.get("stage"):
        now = now_iso()
        changes["stage"] = body.stage
        changes["stage_reason"] = body.reason or f"Set by {user['email']}"
        changes["stage_changed_at"] = now
        if body.stage == "mql" and not lead.get("mql_at"):
            changes["mql_at"] = now
            changes["mql_line"] = lead.get("primary_line")
            changes["mql_product"] = lead.get("primary_product")
        # A person demoting to "lead" keeps it there against the next score rollup (scoring.evaluate_stage).
        changes["stage_manual"] = body.stage == "lead"
        if body.stage in ("sql", "opportunity", "won") and not lead.get("sql_at"):
            changes["sql_at"] = now
        changes["stage_history"] = ((lead.get("stage_history") or []) + [{"stage": body.stage, "at": now, "by": user["email"], "reason": body.reason}])[-50:]
    if changes:
        changes["updated_at"] = now_iso()
        if notes:
            changes["history"] = ((lead.get("history") or []) + notes)[-50:]
        await db.leads.update_one({"id": lead["id"]}, {"$set": changes})
        if "owner" in changes:
            import people
            await people.record_history([people.history_row("lead", lead, lead.get("owner"), None, changes["owner"], None, "changed by hand", user["email"])])
        cache.bump("reports")
        if "stage" in changes and lead.get("company_id"):
            import radar_service  # a deal stage moves its Radar account forward and sets exclusions
            await radar_service.on_lead_changed({**lead, **changes})
        if "stage" in changes or "owner" in changes:
            await _announce({**lead, **changes}, changes, user)
    return {**lead, **changes}


async def _announce(lead: dict, changes: dict, user: dict) -> None:
    """Pipeline moves reach Slack #pipeline and Digiprise like the Radar's own events."""
    import ops
    who = f"{lead.get('name') or lead['email']}{' at ' + lead['company'] if lead.get('company') else ''}"
    if changes.get("stage") in ("sql", "opportunity", "won", "lost"):
        await ops.notify("pipeline", f"{who} → {changes['stage'].upper()} by {user['email']}. Owner: {lead.get('owner') or 'unassigned'}.", event="lead_stage")
    await ops.digiprise("lead.updated", {"lead_id": lead["id"], "email": lead["email"], "stage": lead.get("stage"), "owner": lead.get("owner"),
                                         "account_id": lead.get("company_id"), "by": user["email"]}, key=f"dp-lead-upd:{lead['id']}:{lead.get('stage')}:{lead.get('owner')}")
    if changes.get("stage"):
        try:  # an MQL or later stage reaches Digiprise as a contact when the connection is two-way (crm_push.py)
            import crm_push
            await crm_push.lead(lead, by=user["email"])
        except Exception:  # noqa: BLE001
            logging.getLogger("solix.leads").exception("Digiprise contact push for a lead failed")


@router.patch("/leads/{lead_id}", dependencies=[can_work])
async def patch_lead(lead_id: str, body: LeadPatch, user: dict = Depends(get_current_admin)):
    lead = await db.leads.find_one({"id": lead_id}, {"_id": 0})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return _decorate(await _apply_patch(lead, body, user))


class BulkPatch(LeadPatch):
    ids: List[str] = Field(min_length=1, max_length=500)


@router.post("/leads/bulk", dependencies=[can_work])
async def bulk_patch(body: BulkPatch, user: dict = Depends(get_current_admin)):
    n = 0
    async for lead in db.leads.find({"id": {"$in": body.ids}}, {"_id": 0}):
        await _apply_patch(lead, body, user)
        n += 1
    return {"updated": n}


@router.post("/leads/{lead_id}/internal", dependencies=[can_work])
async def set_lead_internal(lead_id: str, body: internal_traffic.FlagIn, user: dict = Depends(get_current_admin)):
    """Mark a lead internal (one of our own people) or not internal; their forms, browsing and chats follow."""
    await internal_traffic.clear("lead", lead_id, internal=body.internal, by=user["email"])
    lead = await db.leads.find_one({"id": lead_id}, LEAD_LIST_FIELDS)
    return _decorate(lead)


@router.post("/leads/{lead_id}/rescore", dependencies=[can_work])
async def rescore_lead(lead_id: str):
    lead = await rollup_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return _decorate({k: v for k, v in lead.items() if k not in ("direct_scores",)})


# --- Export -------------------------------------------------------------------

EXPORT_COLUMNS = [
    ("Name", "name"), ("Email", "email"), ("Company", "company"), ("Job title", "job_title"), ("Country", "country"),
    ("Company size", "company_size"), ("Industry", "industry"), ("Stage", "stage"), ("Stage reason", "stage_reason"),
    ("Primary product line", "primary_line_label"), ("Primary product", "primary_product"), ("Lead score", "score"),
    ("Fit score", "fit_score"), ("Behaviour score", "behaviour_score"),
] + [(f"Score: {v['label']}", f"line:{k}") for k, v in scoring.PRODUCT_LINES.items()] + [
    ("Channel", "channel"), ("UTM source", "ft:utm_source"), ("UTM medium", "ft:utm_medium"), ("UTM campaign", "ft:utm_campaign"),
    ("Landing page", "ft:landing"), ("Owner", "owner"), ("Forms submitted", "submissions_count"), ("Form types", "submission_types"),
    ("Pages viewed", "pages_viewed"), ("Sessions", "sessions"), ("Created", "created_at"), ("MQL at", "mql_at"),
    ("Last activity", "last_activity_at"), ("Tags", "tags"), ("Notes", "notes"), ("Internal traffic", "internal_label"),
]


def _cell(lead: dict, key: str):
    if key.startswith("line:"):
        return (lead.get("line_scores") or {}).get(key[5:], 0)
    if key.startswith("ft:"):
        return (lead.get("first_touch") or {}).get(key[3:]) or ""
    if key == "internal_label":
        return ((lead.get("internal_reason") or {}).get("label") or "Yes") if lead.get("internal") else ""
    v = lead.get(key)
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return "" if v is None else v


def _leads_workbook(headers: list, rows: list, leads: list) -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = "Leads"
    ws.append(headers)
    for r in rows:
        ws.append([_xl_safe(c) for c in r])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0D192D")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[get_column_letter(i)].width = min(40, max(12, len(h) + 2))
    summary = wb.create_sheet("Summary by product line")
    summary.append(["Product line", "Leads", "MQL or later", "SQL or later"])
    for key, label in LINE_LABELS.items():
        in_line = [l for l in leads if l.get("primary_line") == key]
        summary.append([label, len(in_line), sum(1 for l in in_line if l["stage"] not in ("lead", "disqualified")), sum(1 for l in in_line if l["stage"] in ("sql", "opportunity", "won"))])
    for c in summary[1]:
        c.font = Font(bold=True)
    summary.column_dimensions["A"].width = 44
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@router.get("/leads-export", dependencies=[Depends(perf.heavy_slot)])
async def export_leads(f: LeadFilters = Depends(filters_dep), format: Literal["csv", "xlsx"] = "csv", sort: str = "score"):
    cursor = db.leads.find(lead_query(f, await internal_traffic.view_mode(f.internal)), LEAD_LIST_FIELDS)
    for field, direction in SORTS.get(sort, SORTS["score"]):
        cursor = cursor.sort(field, direction)
    leads = [_decorate(l) for l in await cursor.to_list(20000)]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    headers = [h for h, _ in EXPORT_COLUMNS]
    rows = [[_cell(l, k) for _, k in EXPORT_COLUMNS] for l in leads]
    if format == "xlsx":
        # Building a workbook is CPU-bound: off the event loop, so a big export never stalls other requests.
        buf = await asyncio.to_thread(_leads_workbook, headers, rows, leads)
        return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="solix-leads-{stamp}.xlsx"'})
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(headers)
    for r in rows:
        w.writerow([_csv_safe(c) for c in r])
    return StreamingResponse(iter([out.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="solix-leads-{stamp}.csv"'})


def _csv_safe(v):
    # Neutralise spreadsheet formula injection from visitor-typed fields.
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


_xl_safe = _csv_safe


# --- Reports ------------------------------------------------------------------

def _window(date_from: Optional[str], date_to: Optional[str], days: int) -> tuple[str, str, list[str]]:
    end = datetime.fromisoformat(_day_end(date_to)) if date_to else datetime.now(timezone.utc)
    start = datetime.fromisoformat(_day_start(date_from)) if date_from else (end - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    n = min(400, max(1, (end.date() - start.date()).days + 1))
    return start.isoformat(), end.isoformat(), [(start.date() + timedelta(days=i)).isoformat() for i in range(n)]


@router.get("/reports/overview")
async def overview(request: Request, date_from: Optional[str] = None, date_to: Optional[str] = None, days: int = Query(30, ge=1, le=365), line: Optional[str] = None,
                   mode: str = Depends(internal_traffic.view_mode)):
    start, end, day_keys = _window(date_from, date_to, days)
    scoped = lambda q: internal_traffic.scoped(q, mode)  # noqa: E731 - every number below follows the internal-traffic view

    async def produce():
        lead_filter: dict = {"created_at": {"$gte": start, "$lte": end}}
        if line and line != "all":
            lead_filter["primary_line"] = line
        fields = {"_id": 0, "created_at": 1, "mql_at": 1, "sql_at": 1, "stage": 1, "primary_line": 1, "channel": 1, "owner": 1, "country": 1, "industry": 1, "score": 1, "primary_product": 1, "company_id": 1, "tags": 1}
        mql_filter: dict = {"mql_at": {"$gte": start, "$lte": end}}
        if line and line != "all":
            mql_filter["mql_line"] = line
        # Independent queries run together; new visitors are counted per day in
        # the database instead of downloading every visitor record.
        leads, mqls, visitors_by_day, active_visitors, internal_leads, internal_visitors = await asyncio.gather(
            db.leads.find(scoped(lead_filter), fields).to_list(50000),
            db.leads.find(scoped(mql_filter), {"_id": 0, "mql_at": 1, "mql_line": 1, "channel": 1, "owner": 1}).to_list(50000),
            db.visitors.aggregate([
                {"$match": scoped({"created_at": {"$gte": start, "$lte": end}})},
                {"$group": {"_id": {"$substr": ["$created_at", 0, 10]}, "n": {"$sum": 1}}},
            ]).to_list(None),
            db.visitors.count_documents(scoped({"last_seen": {"$gte": start, "$lte": end}})),
            db.leads.count_documents({**lead_filter, "internal": True}),
            db.visitors.count_documents({"last_seen": {"$gte": start, "$lte": end}, "internal": True}),
        )

        new_visitors_total = sum(v["n"] for v in visitors_by_day)
        trend = {d: {"date": d, "visitors": 0, "leads": 0, "mqls": 0} for d in day_keys}
        for v in visitors_by_day:
            if v["_id"] in trend:
                trend[v["_id"]]["visitors"] += v["n"]
        for l in leads:
            if l["created_at"][:10] in trend:
                trend[l["created_at"][:10]]["leads"] += 1
        for m in mqls:
            if m["mql_at"][:10] in trend:
                trend[m["mql_at"][:10]]["mqls"] += 1

        by_line: Dict[str, dict] = {k: {"key": k, "label": v, "leads": 0, "mqls": 0, "sqls": 0} for k, v in LINE_LABELS.items()}
        by_line["none"] = {"key": "none", "label": "No product signal yet", "leads": 0, "mqls": 0, "sqls": 0}
        for l in leads:
            row = by_line[l.get("primary_line") or "none"]
            row["leads"] += 1
            if l.get("stage") in ("sql", "opportunity", "won"):
                row["sqls"] += 1
        for m in mqls:
            by_line[m.get("mql_line") or "none"]["mqls"] += 1

        by_channel = {c: {"key": c, "leads": 0, "mqls": 0} for c in CHANNELS}
        for l in leads:
            by_channel.setdefault(l.get("channel") or "direct", {"key": l.get("channel"), "leads": 0, "mqls": 0})["leads"] += 1
        for m in mqls:
            by_channel.setdefault(m.get("channel") or "direct", {"key": m.get("channel"), "leads": 0, "mqls": 0})["mqls"] += 1

        order = ["lead", "mql", "sal", "sql", "opportunity", "won"]
        reached = {s: 0 for s in order}
        for l in leads:
            st = l.get("stage") or "lead"
            # lost / disqualified leads only count as having been leads.
            for s in order[: order.index(st) + 1] if st in order else ["lead"]:
                reached[s] += 1
        funnel = [{"stage": "visitors", "count": new_visitors_total}] + [{"stage": s, "count": reached[s]} for s in order]

        owners: Dict[str, dict] = {}
        for l in leads:
            o = l.get("owner") or "unassigned"
            row = owners.setdefault(o, {"owner": o, "leads": 0, "mqls": 0, "sqls": 0})
            row["leads"] += 1
            if l.get("stage") not in ("lead", "disqualified", None):
                row["mqls"] += 1
            if l.get("stage") in ("sql", "opportunity", "won"):
                row["sqls"] += 1

        def top(key: str, n: int = 10):
            counts: Dict[str, int] = {}
            for l in leads:
                k = l.get(key)
                if k:
                    counts[k] = counts.get(k, 0) + 1
            return [{"key": k, "count": c} for k, c in sorted(counts.items(), key=lambda x: -x[1])[:n]]

        # Keyed by site and path: /resources/x on the prototype and on www.solix.com are different pages.
        content_rows: Dict[tuple, dict] = {}
        site_fields = {"site": 1, "host": 1, "origin": 1}
        async for e in db.events.find(scoped({"at": {"$gte": start, "$lte": end}, "type": {"$in": ["resource_view", "resource_download"]}, "path": {"$regex": "^/(resources|documents)/"}}), {"_id": 0, "type": 1, "path": 1, "meta": 1, **site_fields}).limit(200000):
            site = tracking_sites.site_of(e)
            row = content_rows.setdefault((site, e["path"]), {"path": e["path"], "site": site, "url": tracking_sites.page_url(e), "title": None, "views": 0, "downloads": 0})
            row["title"] = row["title"] or (e.get("meta") or {}).get("title")
            if e["type"] == "resource_download":
                row["downloads"] += 1
            else:
                row["views"] += 1
        page_rows: Dict[tuple, dict] = {}
        by_site: Dict[str, dict] = {k: {"site": k, "label": tracking_sites.SITE_LABELS[k], "page_views": 0, "visitors": set()} for k in tracking_sites.SITES}
        by_type: Dict[tuple, dict] = {}
        async for e in db.events.find(scoped({"at": {"$gte": start, "$lte": end}, "type": {"$in": ["page_view", "resource_view", "resource_download"]}, "content_type": {"$exists": True}}),
                                      {"_id": 0, "type": 1, "content_type": 1, "stage": 1, **site_fields}).limit(200000):
            row = by_type.setdefault((tracking_sites.site_of(e), e["content_type"]), {"site": tracking_sites.site_of(e), "type": e["content_type"], "stage": e.get("stage"), "views": 0, "downloads": 0})
            row["downloads" if e["type"] == "resource_download" else "views"] += 1
        async for e in db.events.find(scoped({"at": {"$gte": start, "$lte": end}, "type": "page_view"}), {"_id": 0, "path": 1, "visitor_id": 1, **site_fields}).limit(200000):
            site = tracking_sites.site_of(e)
            row = page_rows.setdefault((site, e["path"]), {"path": e["path"], "site": site, "url": tracking_sites.page_url(e), "views": 0})
            row["views"] += 1
            by_site[site]["page_views"] += 1
            by_site[site]["visitors"].add(e.get("visitor_id"))

        # Product-level interest across all tracked visitors active in the window.
        interest: Dict[str, float] = {}
        async for v in db.visitors.find(scoped({"last_seen": {"$gte": start, "$lte": end}}), {"_id": 0, "product_scores": 1}).limit(100000):
            for p, s in (v.get("product_scores") or {}).items():
                interest[p] = round(interest.get(p, 0) + s, 1)

        def share(rows: list) -> dict:
            return {"leads": len(rows), "sqls": sum(1 for r in rows if r.get("stage") in ("sql", "opportunity", "won")), "won": sum(1 for r in rows if r.get("stage") == "won")}

        status_rows, sends_n, positive_n = await asyncio.gather(
            db.companies.aggregate([{"$match": {"signal_count": {"$gt": 0}}}, {"$group": {"_id": "$status", "n": {"$sum": 1}}}]).to_list(None),
            db.sends.count_documents({"sent_at": {"$gte": start, "$lte": end}}),
            db.reply_log.count_documents({"received_at": {"$gte": start, "$lte": end}, "label": {"$in": ["interested", "meeting"]}}))
        status_counts = {r["_id"] or "new": r["n"] for r in status_rows}
        account_funnel = [{"status": st, "count": sum(n for k, n in status_counts.items() if k in later)}
                          for st, later in (("signal", set(status_counts)), ("contacted", {"contacted", "replied", "meeting_booked", "opportunity", "won"}),
                                            ("replied", {"replied", "meeting_booked", "opportunity", "won"}), ("meeting_booked", {"meeting_booked", "opportunity", "won"}),
                                            ("opportunity", {"opportunity", "won"}), ("won", {"won"}))]
        influence = {
            "radar_accounts": share([l for l in leads if l.get("company_id")]),
            "outbound_sourced": share([l for l in leads if l.get("channel") == "outbound"]),
            "outbound_touched": share([l for l in leads if "outbound" in (l.get("tags") or [])]),
            "sends": sends_n,
            "positive_replies": positive_n,
            "account_funnel": account_funnel,
        }

        total_leads = len(leads)
        mql_count = len(mqls)
        sql_count = sum(1 for l in leads if l.get("stage") in ("sql", "opportunity", "won"))
        return {
            "window": {"from": start, "to": end},
            "kpis": {
                "new_visitors": new_visitors_total, "active_visitors": active_visitors, "leads": total_leads, "mqls": mql_count,
                "sqls": sql_count, "won": sum(1 for l in leads if l.get("stage") == "won"),
                "visitor_to_lead": round(100 * total_leads / new_visitors_total, 1) if new_visitors_total else None,
                "lead_to_mql": round(100 * mql_count / total_leads, 1) if total_leads else None,
                "mql_to_sql": round(100 * sql_count / mql_count, 1) if mql_count else None,
                "unassigned_mqls": await db.leads.count_documents(scoped({"stage": "mql", "owner": {"$in": [None, ""]}})),
            },
            # What the internal-traffic switch is doing to these numbers, so it is never a silent filter.
            "internal": {"mode": mode, "leads": internal_leads, "visitors": internal_visitors},
            "trend": list(trend.values()),
            "by_line": [r for r in by_line.values() if r["leads"] or r["mqls"] or r["key"] != "none"],
            "by_channel": [r for r in by_channel.values()],
            "funnel": funnel,
            "owners": sorted(owners.values(), key=lambda r: -r["leads"]),
            "by_country": top("country"), "by_industry": top("industry"),
            "top_content": sorted(content_rows.values(), key=lambda r: -(r["views"] + 3 * r["downloads"]))[:10],
            "top_pages": sorted(page_rows.values(), key=lambda r: -r["views"])[:10],
            # Browsing per site in the window: shows at a glance whether www.solix.com's tracking is arriving.
            # What kind of content is read, per site (white papers, datasheets, answers ...), with its buying stage.
            "by_content_type": sorted(by_type.values(), key=lambda r: -(r["views"] + 3 * r["downloads"]))[:30],
            "by_site": [{**r, "visitors": len(r["visitors"])} for r in by_site.values() if r["page_views"] or r["site"] != tracking_sites.SANDBOX],
            "product_interest": [{"slug": p, "line": scoring.PRODUCT_TO_LINE.get(p), "score": s} for p, s in sorted(interest.items(), key=lambda x: -x[1])[:15]],
            "influence": influence,
        }

    data = await cache.memo("reports", f"{start}|{end}|{line}|{mode}", 60, produce)
    return cache.cached_json(request, data, max_age=30, swr=300, private=True)


# --- Tracking by site ------------------------------------------------------------

SITE_HINTS = {
    tracking_sites.SOLIXCOM: "Load the MarkHub tag on www.solix.com, one of two ways: tick \"Load the MarkHub tracking tag\" in "
                             "WordPress (Settings > MarkHub, plugin 1.4), or publish a Google Tag Manager Custom HTML tag on All Pages "
                             "(GTM-53944LZ): <script src=\"{api}/api/markhub.js\" async></script>. Then open www.solix.com, accept "
                             "Analytics in the CookieYes banner and browse: this turns live within a minute.",
    tracking_sites.PROTOTYPE: "The prototype site sends beacons once a visitor accepts analytics in its cookie banner.",
    tracking_sites.SANDBOX: "Test copies (an IP address, localhost, a staging name) show here; their traffic is always internal.",
}


@router.get("/tracking/sites")
async def tracking_sites_health(request: Request):
    """Per website: is MarkHub receiving its browsing (beacons in the last day and week, visitors, leads with that
    site's journey) and its form copies. A site that never sent anything is listed with what to do."""
    now = datetime.now(timezone.utc)
    day, week = (now - timedelta(days=1)).isoformat(), (now - timedelta(days=7)).isoformat()
    hosts, ev_week, ev_day, vis_week, linked, forms = await asyncio.gather(
        db.tracking_sites.find({}, {"_id": 0}).sort("last_at", -1).to_list(50),
        # at_dt is indexed (it carries the 180-day expiry), so these read one week of events, not all of them.
        db.events.aggregate([{"$match": {"at_dt": {"$gte": now - timedelta(days=7)}}}, {"$group": {"_id": "$site", "n": {"$sum": 1}}}]).to_list(None),
        db.events.aggregate([{"$match": {"at_dt": {"$gte": now - timedelta(days=1)}}}, {"$group": {"_id": "$site", "n": {"$sum": 1}}}]).to_list(None),
        db.events.aggregate([{"$match": {"at_dt": {"$gte": now - timedelta(days=7)}}}, {"$group": {"_id": {"site": "$site", "v": "$visitor_id"}}},
                             {"$group": {"_id": "$_id.site", "n": {"$sum": 1}}}]).to_list(None),
        asyncio.gather(*[db.visitors.count_documents({"sites": k, "lead_id": {"$nin": [None, ""]}}) for k in tracking_sites.SITES]),
        db.submissions.count_documents({"source": "solix.com", "created_at": {"$gte": week}}))

    def per_site(rows: list) -> dict:
        out: dict = {}
        for r in rows:
            k = r["_id"] if r["_id"] in tracking_sites.SITES else tracking_sites.PROTOTYPE
            out[k] = out.get(k, 0) + r["n"]
        return out

    ew, ed, vw = per_site(ev_week), per_site(ev_day), per_site(vis_week)
    api = (os.environ.get("PUBLIC_API_URL") or str(request.base_url)).rstrip("/")
    sites = []
    for i, k in enumerate(tracking_sites.SITES):
        mine = [h for h in hosts if h.get("site") == k]
        last = max((h.get("last_at") or "" for h in mine), default="") or None
        last_ext = max((h.get("last_external_at") or "" for h in mine), default="") or None
        status = "never" if not last else "live" if last >= day else "quiet"
        if k == tracking_sites.SANDBOX and status == "never":
            continue
        sites.append({
            "site": k, "label": tracking_sites.SITE_LABELS[k], "status": status, "last_at": last, "last_external_at": last_ext,
            "events_24h": ed.get(k, 0), "events_7d": ew.get(k, 0), "visitors_7d": vw.get(k, 0), "leads_with_journey": linked[i],
            "hosts": [{f: h.get(f) for f in ("host", "origin", "tag", "first_at", "last_at", "beacons")} for h in mine],
            **({"forms_7d": forms} if k == tracking_sites.SOLIXCOM else {}),
            **({"hint": SITE_HINTS[k].format(api=api)} if status != "live" else {}),
        })
    # Jessica (nextlevel.ai): is its webhook arriving.
    j_last, j_week, j_leads = await asyncio.gather(
        db.jessica_conversations.find_one({}, {"_id": 0, "updated_at": 1}, sort=[("updated_at", -1)]),
        db.jessica_conversations.count_documents({"updated_at": {"$gte": week}}),
        db.jessica_conversations.count_documents({"updated_at": {"$gte": week}, "submission_id": {"$exists": True}}))
    jessica = {"configured": bool((os.environ.get("JESSICA_INTAKE_SECRET") or "").strip()), "last_at": (j_last or {}).get("updated_at"),
               "conversations_7d": j_week, "leads_7d": j_leads}
    if not jessica["last_at"]:
        jessica["hint"] = ("Nothing received from Jessica yet. nextlevel.ai sends each conversation to "
                           f"{api}/api/integrations/jessica/leads with the JESSICA_INTAKE_SECRET key "
                           "(integrations/solixcom/cms-handover/jessica-webhook-spec.md)." if jessica["configured"] else
                           "Set JESSICA_INTAKE_SECRET on the backend, then share it with nextlevel.ai for the webhook.")
    return {"sites": sites, "jessica": jessica, "checked_at": now.isoformat()}


# --- Saved views ----------------------------------------------------------------

class ViewIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    filters: Dict[str, Optional[str]] = Field(default_factory=dict)
    sort: str = Field(default="score", max_length=20)


@router.get("/views")
async def list_views():
    return await db.lead_views.find({}, {"_id": 0}).sort("name", 1).to_list(200)


@router.post("/views", status_code=201)
async def create_view(body: ViewIn, user: dict = Depends(get_current_admin)):
    allowed = set(LeadFilters.model_fields)
    doc = {"id": str(uuid.uuid4()), "name": body.name.strip(), "filters": {k: v for k, v in body.filters.items() if k in allowed and v not in (None, "", "all")}, "sort": body.sort, "created_by": user["email"], "created_at": now_iso()}
    await db.lead_views.insert_one(dict(doc))
    doc.pop("_id", None)
    return doc


@router.delete("/views/{view_id}", status_code=204)
async def delete_view(view_id: str, user: dict = Depends(get_current_admin)):
    view = await db.lead_views.find_one({"id": view_id}, {"_id": 0})
    if not view:
        raise HTTPException(status_code=404, detail="View not found")
    if view["created_by"] != user["email"] and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only the creator or an admin can delete this view")
    await db.lead_views.delete_one({"id": view_id})


# --- Scoring settings -----------------------------------------------------------

class ScoringIn(BaseModel):
    mql_threshold: float = Field(ge=5, le=500)
    half_life_days: float = Field(ge=3, le=365)


@router.get("/scoring")
async def get_scoring():
    return {
        **await get_scoring_settings(), "event_weights": scoring.EVENT_WEIGHTS, "submission_weights": scoring.SUBMISSION_WEIGHTS,
        "hand_raise": sorted(scoring.HAND_RAISE), "lines": [{"key": k, "label": v["label"], "products": v["products"]} for k, v in scoring.PRODUCT_LINES.items()],
        "fit": {"business_email": 10, "seniority": "15 (director/VP/C-level) or 8 (manager/lead)", "company_size": "10 (1,000+), 6 (200+), 3 (50+)", "phone": 5},
    }


@router.put("/scoring", dependencies=[admin_only])
async def put_scoring(body: ScoringIn):
    await db.settings.update_one({"key": "scoring"}, {"$set": {**body.model_dump(), "updated_at": now_iso()}}, upsert=True)
    cache.bump("scoring")
    n = await rescore_all()
    cache.bump("reports")
    cache.bump("radar_ctx")  # Radar scores decay with the same half-life
    return {**await get_scoring(), "rescored": n}


# --- Staff users ----------------------------------------------------------------

class UserIn(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=120)
    role: Literal[ROLES]  # type: ignore[valid-type]


class UserPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    role: Optional[Literal[ROLES]] = None  # type: ignore[valid-type]
    disabled: Optional[bool] = None
    reset_password: bool = False


def _temp_password() -> str:
    return secrets.token_urlsafe(9) + "!7a"


@router.get("/users", dependencies=[admin_only])
async def list_users(me: dict = Depends(get_current_admin)):
    import core
    users = await db.users.find({}, {"_id": 0, "password_hash": 0}).sort("created_at", 1).to_list(200)
    owner = core.is_owner(me)
    # The owner's own account is a core control: other admins don't see it in the list.
    return [{**u, "owner": core.is_owner(u)} for u in users if owner or not core.is_owner(u) or u["id"] == me["id"]]


@router.post("/users", status_code=201, dependencies=[admin_only])
async def create_user(body: UserIn, me: dict = Depends(get_current_admin)):
    import core
    await core.guard_user_change(me, None, body.role)
    email = body.email.lower()
    if await db.users.find_one({"email": email}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A user with this email already exists")
    password = _temp_password()
    doc = {"id": str(uuid.uuid4()), "email": email, "name": body.name.strip(), "role": body.role, "password_hash": await hash_password_async(password), "created_at": now_iso(), "disabled": False}
    await db.users.insert_one(dict(doc))
    cache.bump("radar_ctx")  # sales and admin logins are Radar team members
    cache.bump("users")
    cache.bump("internal")  # staff addresses count as internal traffic
    return {"user": {k: v for k, v in doc.items() if k not in ("password_hash", "_id")}, "temporary_password": password}


@router.patch("/users/{user_id}", dependencies=[admin_only])
async def update_user(user_id: str, body: UserPatch, me: dict = Depends(get_current_admin)):
    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if user_id == me["id"] and (body.disabled or (body.role and body.role != "admin")):
        raise HTTPException(status_code=400, detail="You can't remove your own admin access")
    import core
    await core.guard_user_change(me, target, body.role, disabling=bool(body.disabled))
    changes = {k: v for k, v in body.model_dump(exclude={"reset_password"}).items() if v is not None}
    out: dict = {}
    if body.reset_password:
        password = _temp_password()
        changes["password_hash"] = await hash_password_async(password)
        out["temporary_password"] = password
    if changes:
        # A reset or disabling ends every session the person has (auth.py token version).
        bump = {"$inc": {"token_version": 1}} if (body.reset_password or body.disabled) else {}
        await db.users.update_one({"id": user_id}, {"$set": changes, **bump})
        cache.bump("radar_ctx")
        cache.bump("users")
        cache.bump("internal")  # staff addresses count as internal traffic
    out["user"] = await db.users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
    return out
