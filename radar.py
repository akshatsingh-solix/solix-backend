"""Admin API for the competitive-intent Radar (/api/admin/radar)."""
from __future__ import annotations

import asyncio
import io
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
import perf  # exports are built whole in memory: a few at a time (perf.heavy_slot)
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

import cache
import database
import radar_model as rm
import radar_service as rs
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.radar")
router = APIRouter(prefix="/api/admin/radar", tags=["radar"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))
admin_only = Depends(require_roles("admin"))
_tasks: set = set()


def _db():
    return database.db


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# --- Filters --------------------------------------------------------------------------

class RadarFilters(BaseModel):
    q: Optional[str] = None
    competitor: Optional[str] = None
    strength: Optional[str] = None
    country: Optional[str] = None
    state: Optional[str] = None
    territory: Optional[str] = None
    owner: Optional[str] = None
    status: Optional[str] = None
    line: Optional[str] = None
    segment: Optional[str] = None
    tab: str = "all"
    ready_only: bool = False
    verified_only: bool = False  # every core fact verified (data_quality.py)
    industry: Optional[str] = None  # a Solix industry slug (data_quality.industry_slug)
    stage: Optional[str] = None  # buying stage (account_intel.STAGES)
    crm: Optional[str] = None  # the account in Digiprise: any | customer | open | winback | none (CRM_FILTERS)


# Digiprise filters: "winback" is an account whose last deal closed lost or with no opportunity, with nothing open and
# not a customer: the accounts sales already knows that Radar can re-qualify.
CRM_FILTERS = {"any": "In the CRM", "customer": "Customers", "open": "Open deal", "winback": "Lost or no opportunity: win back", "none": "Not in the CRM"}


def crm_match(c: dict, which: str) -> bool:
    dp = c.get("crm") or {}
    if which == "none":
        return not dp
    if not dp:
        return False
    if which == "customer":
        return bool(dp.get("customer"))
    if which == "open":
        return bool(dp.get("open_deal_count"))
    if which == "winback":
        return dp.get("last_closed_group") in ("lost", "no_opp") and not dp.get("open_deal_count") and not dp.get("customer")
    return True


def filters_dep(q: Optional[str] = None, competitor: Optional[str] = None, strength: Optional[str] = None, country: Optional[str] = None, state: Optional[str] = None,
                territory: Optional[str] = None, owner: Optional[str] = None, status: Optional[str] = None, line: Optional[str] = None, segment: Optional[str] = None,
                tab: str = "all", ready_only: bool = False, verified_only: bool = False, industry: Optional[str] = None,
                stage: Optional[str] = None, crm: Optional[str] = None) -> RadarFilters:
    return RadarFilters(**{k: v for k, v in locals().items()})


TAB_TYPES = {"jobs": {"competitor_job"}, "problems": {"problem_job"}, "linkedin": {"linkedin"}, "dns": {"dns", "cert"}, "news": {"news", "filing"}, "tenders": {"tender", "spend"},
             "website": {"website", "visit"}, "intent": {"intent"}}
LIST_FIELDS = {"_id": 0, "history": 0, "alias_keys": 0}


async def _visible(user: dict) -> dict:
    cfg = (await rs._context())[2]
    if cfg.get("reps_see_own_only") and user.get("role") == "sales":
        return {"owner": user["email"].lower()}
    return {}


async def _own_only(user: dict) -> Optional[str]:
    """The rep's own email when Radar is set to "reps see only their own accounts", else None."""
    return (await _visible(user)).get("owner")


async def _account_or_404(company_id: str, user: dict, projection: Optional[dict] = None) -> dict:
    """One account the caller may see: another rep's account reads as not found when reps see only their own."""
    c = await _db().companies.find_one({"id": company_id, **(await _visible(user))}, projection or {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    return c


def _passes(c: dict, f: RadarFilters, fresh: str, *, with_tab: bool = True) -> bool:
    if f.q:
        q = f.q.strip().lower()
        hay = " ".join([c.get("name") or "", " ".join(c.get("aliases") or []), " ".join(c.get("domains") or []), " ".join(c.get("competitors") or []), c.get("owner_name") or "",
                        c.get("search_text") or ""]).lower()
        if q not in hay:
            return False
    if f.competitor and f.competitor not in (c.get("competitor_keys") or []):
        return False
    if f.strength and c.get("strength") != f.strength:
        return False
    if f.country and f.country not in (c.get("countries") or []) and (c.get("hq") or {}).get("country") != f.country:
        return False
    if f.state and f.state not in (c.get("states") or []):
        return False
    if f.territory and c.get("territory") != f.territory:
        return False
    if f.owner:
        if f.owner == "unassigned" and c.get("owner"):
            return False
        if f.owner != "unassigned" and c.get("owner") != f.owner:
            return False
    if f.status and c.get("status") != f.status:
        return False
    if f.line and c.get("primary_line") != f.line:
        return False
    if f.segment:
        if f.segment == "unknown" and c.get("segment"):
            return False
        if f.segment == "target" and c.get("segment") == "smb":
            return False
        if f.segment not in ("unknown", "target") and c.get("segment") != f.segment:
            return False
    if f.ready_only and (not c.get("research_id") or rm.verdict_class({"score": c.get("research_score"), "verdict": c.get("research_verdict")}) != "ready"):
        return False
    if f.verified_only and not (c.get("data_quality") or {}).get("meets_target"):
        return False
    if f.industry and c.get("industry_slug") != f.industry:
        return False
    if f.stage and (c.get("journey") or {}).get("stage") != f.stage:
        return False
    if f.crm in CRM_FILTERS and not crm_match(c, f.crm):
        return False
    if not with_tab or f.tab in ("all", "territory"):
        return True
    if f.tab == "new":
        return fresh != "seen"
    if f.tab == "todo":
        return bool(c.get("next_action"))
    if f.tab == "dives":
        return bool(c.get("research_id"))
    if f.tab == "ready":
        return c.get("status") == "ready"
    if f.tab == "surge":
        return bool(c.get("surge"))
    if f.tab == "excluded":
        return bool(c.get("excluded_reason"))
    if f.tab == "lookalikes":  # resemble the accounts that said yes (learning.py, weekly)
        return (c.get("lookalike") or {}).get("score", 0) >= LOOKALIKE_MIN and not c.get("excluded_reason")
    want = TAB_TYPES.get(f.tab)
    return bool(want & set(c.get("signal_types") or [])) if want else True


LOOKALIKE_MIN = 60  # keep in step with learning.LOOKALIKE_MIN


def _sort_key(sort: str):
    if sort == "lookalike":
        return lambda c: (-((c.get("lookalike") or {}).get("score") or 0), c.get("name") or "")
    if sort == "score":
        return lambda c: (-(c.get("score") or 0), c.get("name") or "")
    if sort == "recent":
        return lambda c: (str(c.get("latest_signal_at") or ""),)
    if sort == "name":
        return lambda c: ((c.get("name") or "").lower(),)
    if sort == "dives":
        return lambda c: (-(c.get("research_score") if c.get("research_score") is not None else -1), rm.STRENGTH_RANK.get(c.get("strength"), 3))
    return lambda c: (rm.STRENGTH_RANK.get(c.get("strength"), 3), -(c.get("research_score") if c.get("research_score") is not None else -1),
                      -len(c.get("signal_types") or []), -(c.get("signal_count") or 0), "".join(chr(255 - ord(ch)) for ch in str(c.get("latest_signal_at") or ""))[:30], c.get("name") or "")


async def _base(user: dict) -> list:
    """Every visible account. Read by each Radar page load, so cached for 15s and cleared when any account changes.
    Callers must not modify the dicts."""
    q = await _visible(user)

    async def load():
        return await _db().companies.find(q, LIST_FIELDS).to_list(20000)
    return await cache.memo("radar_companies", repr(sorted(q.items())), 15, load)


def _card(c: dict, fresh: str) -> dict:
    c = {k: v for k, v in c.items() if k != "search_text"}
    return {**c, "fresh": fresh, "verdict_class": rm.verdict_class({"score": c.get("research_score"), "verdict": c.get("research_verdict")}) if c.get("research_id") else None,
            "status_label": rm.STATUS_LABELS.get(c.get("status"), c.get("status"))}


# --- Reads ---------------------------------------------------------------------------------

@router.get("/meta")
async def meta():
    return await cache.memo("radar_ctx", "meta", 60, _meta)


def _live_sources() -> dict:
    import llm
    import providers as pv
    import radar_intel
    chains = {cap: sum(1 for s in pv.SPECS if s.capability == cap and pv.configured(s)) for cap in pv.CAPABILITIES}
    return {**radar_intel.sources_available(), "web_provider": radar_intel.web_provider(), "ai_model": _privacy().status()["on"], "ai_mode": _privacy().status(),
            "crustdata": bool(os.environ.get("CRUSTDATA_API_KEY")), "chains": chains}


async def _meta() -> dict:
    terr, settings, team, countries, states = await asyncio.gather(rs.territories(), rs.radar_settings(), rs.sales_team(),
                                                                   _db().companies.distinct("countries"), _db().companies.distinct("states"))
    return {
        "strengths": rm.STRENGTHS, "statuses": [{"key": s, "label": rm.STATUS_LABELS[s]} for s in rm.STATUSES], "territories": rm.TERRITORY_ORDER,
        "competitors": [{"key": c["key"], "product": c["product"], "vendor": c["vendor"]} for c in rm.COMPETITORS], "highlight": rm.highlight_terms(),
        "signal_types": rm.SIGNAL_TYPES, "team": team, "rep_patch": rm.REP_PATCH, "live_sources": _live_sources(),
        "countries": sorted(c for c in countries if c), "states": sorted(x for x in states if x), "reps": sorted({na["rep"] for na in terr.get("named_accounts", [])} | set((terr.get("us_states") or {}).values()) | set((terr.get("territory_owners") or {}).values())),
        "settings": {k: settings[k] for k in ("research_per_run", "refresh_days", "collectors", "target_segments", "segments", "min_employees")}, "ready_score": rm.READY_SCORE,
        "segments": [{"key": k, "label": rm.SEGMENT_LABELS[k]} for k in rm.SEGMENTS], "signal_labels": rm.SIGNAL_LABELS,
        "products": [{"key": k, "label": v["label"]} for k, v in sorted(_pf().PRODUCTS.items(), key=lambda kv: kv[1]["label"])],
        "industries": [{"key": k, "label": v} for k, v in _dq().INDUSTRY_LABELS.items()], "data_fields": _dq().FIELDS,
        "stages": [{"key": k, "label": v} for k, v in _ai().STAGE_LABELS.items()],
        "crm_filters": [{"key": k, "label": v} for k, v in CRM_FILTERS.items()],
    }


def _ai():
    import account_intel
    return account_intel


def _privacy():
    import privacy
    return privacy


def _pf():
    import product_fit
    return product_fit


def _dq():
    import data_quality
    return data_quality


@router.get("/summary")
async def summary(f: RadarFilters = Depends(filters_dep), user: dict = Depends(get_current_admin)):
    companies, seen, last, visit = await asyncio.gather(
        _base(user), rs.seen_map(user["id"]),
        _db().ops_runs.find_one({"job": "radar_daily"}, {"_id": 0, "notes": 0}, sort=[("started_at", -1)]),
        _db().settings.find_one({"key": f"radar_visit:{user['id']}"}, {"_id": 0}))
    visit = visit or {}
    fresh = {c["id"]: rs.freshness(c, seen) for c in companies}
    base = [c for c in companies if _passes(c, f, fresh[c["id"]], with_tab=False)]
    ids = [c["id"] for c in base]
    today = datetime.now(timezone.utc).date().isoformat()
    comp_counts: Dict[str, int] = {}
    new_today = 0
    total_signals = 0
    now = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).date()
    weeks = [(monday - timedelta(weeks=w)).isoformat() for w in range(11, -1, -1)]
    trend: Dict[str, Dict[str, int]] = {}
    async for s in _db().company_signals.find({"company_id": {"$in": ids}}, {"_id": 0, "competitor_product": 1, "competitor_key": 1, "first_seen_at": 1}):
        total_signals += 1
        seen_on = str(s.get("first_seen_at") or "")[:10]
        if s.get("competitor_key") and seen_on >= weeks[0]:
            try:
                d = datetime.fromisoformat(seen_on).date()
                wk = (d - timedelta(days=d.weekday())).isoformat()
            except ValueError:
                wk = None
            if wk in weeks:
                row = trend.setdefault(s["competitor_key"], {})
                row[wk] = row.get(wk, 0) + 1
        if s.get("competitor_key"):
            label = (rm.COMPETITOR_BY_KEY.get(s["competitor_key"]) or {}).get("product") or s.get("competitor_product")
            comp_counts[label] = comp_counts.get(label, 0) + 1
        if str(s.get("first_seen_at") or "")[:10] == today:
            new_today += 1
    by_strength = {s: sum(1 for c in base if c.get("strength") == s) for s in rm.STRENGTHS}
    by_segment = {k: sum(1 for c in base if c.get("segment") == k) for k in rm.SEGMENTS + [None]}
    dives = [c for c in base if c.get("research_id")]
    ready = [c for c in dives if rm.verdict_class({"score": c.get("research_score"), "verdict": c.get("research_verdict")}) == "ready"]
    terr: Dict[str, dict] = {}
    for c in base:
        t = terr.setdefault(c.get("territory") or "Unrouted", {"territory": c.get("territory") or "Unrouted", "accounts": 0, "strong": 0, "reps": {}})
        t["accounts"] += 1
        t["strong"] += c.get("strength") == "Strong"
        rep = c.get("owner_name") or "Unassigned"
        r = t["reps"].setdefault(rep, {"rep": rep, "owner": c.get("owner"), "accounts": 0, "strong": 0})
        r["accounts"] += 1
        r["strong"] += c.get("strength") == "Strong"
    await _db().settings.update_one({"key": f"radar_visit:{user['id']}"}, {"$set": {"last_visit": now_iso(), "prev_visit": visit.get("last_visit")}}, upsert=True)
    return {
        "accounts": len(base), "signals": total_signals, "by_strength": by_strength,
        "by_segment": {("unknown" if k is None else k): v for k, v in by_segment.items()}, "multi_signal": sum(1 for c in base if len(c.get("signal_types") or []) >= 2),
        "new_today": new_today, "deep_dives": len(dives), "ready": len(ready), "surging": sum(1 for c in base if c.get("surge")),
        "unassigned": sum(1 for c in base if not c.get("owner")), "excluded": sum(1 for c in base if c.get("excluded_reason")),
        "fresh": {"new": sum(1 for c in base if fresh[c["id"]] == "new"), "updated": sum(1 for c in base if fresh[c["id"]] == "updated")},
        "first_visit": not seen, "last_visit": visit.get("last_visit"),
        "competitors": [{"product": k, "signals": v} for k, v in sorted(comp_counts.items(), key=lambda kv: -kv[1])[:8]],
        "scope": [{"id": c["id"], "name": c["name"], "strength": c.get("strength"), "signals": c.get("signal_count") or 0, "dive": c.get("research_score"), "surge": c.get("surge"), "fresh": fresh[c["id"]]} for c in base],
        "territories": [{**t, "reps": sorted(t["reps"].values(), key=lambda r: -r["accounts"])} for t in sorted(terr.values(), key=lambda t: rm.TERRITORY_ORDER.index(t["territory"]) if t["territory"] in rm.TERRITORY_ORDER else 99)],
        "tabs": {tab: sum(1 for c in base if _passes(c, RadarFilters(tab=tab), fresh[c["id"]])) for tab in ("new", "todo", "dives", "jobs", "problems", "linkedin", "dns", "news", "tenders", "website", "intent", "ready", "surge", "excluded", "lookalikes")},
        "trend": {"weeks": weeks, "series": [{"key": k, "product": (rm.COMPETITOR_BY_KEY.get(k) or {}).get("product", k), "counts": [v.get(w, 0) for w in weeks]}
                                             for k, v in sorted(trend.items(), key=lambda kv: -sum(kv[1].values()))[:6]]},
        "last_run": last,
        "crm": {k: sum(1 for c in base if crm_match(c, k)) for k in CRM_FILTERS},
    }


@router.get("/reps")
async def reps(days: int = Query(30, ge=7, le=365), user: dict = Depends(get_current_admin)):
    rows = await rs.rep_scorecard(days)
    own = await _own_only(user)
    if own:  # a rep who sees only their own accounts sees only their own row
        rows = [r for r in rows if (r.get("owner") or "").lower() == own]
    return {"days": days, "reps": rows}


@router.get("/accounts")
async def list_accounts(f: RadarFilters = Depends(filters_dep), sort: str = "strength", page: int = Query(1, ge=1), page_size: int = Query(40, ge=1, le=500), user: dict = Depends(get_current_admin)):
    companies, seen = await asyncio.gather(_base(user), rs.seen_map(user["id"]))
    rows = []
    for c in companies:
        fr = rs.freshness(c, seen)
        if _passes(c, f, fr):
            rows.append(_card(c, fr))
    if f.tab == "dives" and sort == "strength":
        sort = "dives"
    if f.tab == "lookalikes" and sort == "strength":
        sort = "lookalike"
    rows.sort(key=_sort_key(sort), reverse=(sort == "recent"))
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": len(rows), "page": page, "page_size": page_size}


@router.get("/accounts/{company_id}")
async def get_account(company_id: str, user: dict = Depends(get_current_admin)):
    c = await _db().companies.find_one({"id": company_id, **(await _visible(user))}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    db = _db()
    signals, research, leads, contacts, enrollments, seen = await asyncio.gather(
        db.company_signals.find({"company_id": company_id}, {"_id": 0, "raw": 0}).sort([("posted_at", -1), ("first_seen_at", -1)]).to_list(1000),
        db.radar_research.find({"company_id": company_id}, {"_id": 0}).sort("created_at", -1).to_list(10),
        db.leads.find({"$or": [{"company_id": company_id}, {"id": {"$in": c.get("lead_ids") or []}}]}, {"_id": 0, "id": 1, "email": 1, "name": 1, "job_title": 1, "stage": 1, "score": 1,
                                                                                                          "primary_line": 1, "last_activity_at": 1, "owner": 1, "channel": 1}).to_list(100),
        db.contacts.find({"company_id": company_id}, {"_id": 0}).sort("created_at", 1).to_list(200),
        db.enrollments.find({"company_id": company_id}, {"_id": 0}).sort("created_at", -1).to_list(100),
        rs.seen_map(user["id"]))
    signals.sort(key=lambda s: (rm.STRENGTH_RANK.get(s.get("role_strength") or "Unrated", 3) if s["type"] == "competitor_job" else 4, str(s.get("posted_at") or s.get("first_seen_at") or "")), reverse=False)
    for e in enrollments:  # the rendered copy stays out of the drawer payload; only its length is shown
        e["steps_total"] = len(e.pop("steps", None) or [])
    import data_quality as dq
    quality = dq.account_quality(c, await dq.stats(), float((await rs._context())[2].get("accuracy_target") or dq.TARGET))
    import product_fit
    lead_products: dict = {}
    for l in await _db().leads.find({"id": {"$in": c.get("lead_ids") or []}}, {"_id": 0, "product_scores": 1}).to_list(100):
        for slug, pts in (l.get("product_scores") or {}).items():
            lead_products[slug] = lead_products.get(slug, 0) + float(pts or 0)
    fit = product_fit.recommend(c, signals, lead_products=lead_products, weights=(await rs._context())[2].get("product_weights") or {})
    return {"account": _card(c, rs.freshness(c, seen)), "signals": signals, "research": research, "leads": leads, "contacts": contacts, "enrollments": enrollments,
            "quality": quality, "fit": fit}


# --- Writes --------------------------------------------------------------------------------

class AccountPatch(BaseModel):
    owner: Optional[str] = Field(default=None, max_length=200)
    status: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=5000)
    reason: Optional[str] = Field(default=None, max_length=300)
    is_customer: Optional[bool] = None
    revenue_band: Optional[str] = Field(default=None, max_length=40)
    employees: Optional[int] = Field(default=None, ge=0)
    industry: Optional[str] = Field(default=None, max_length=80)
    hq: Optional[Dict[str, Optional[str]]] = None
    domains: Optional[List[str]] = Field(default=None, max_length=20)
    manual_exclusion: Optional[str] = Field(default=None, max_length=200)
    vendor_override: Optional[bool] = None  # true: a competitor's account is treated as a prospect (a partner deal, say)
    products_owned: Optional[List[str]] = Field(default=None, max_length=30)  # Solix products a customer already has (up-sell, not re-pitch)


@router.patch("/accounts/{company_id}", dependencies=[can_work])
async def patch_account(company_id: str, body: AccountPatch, user: dict = Depends(get_current_admin)):
    c = await _db().companies.find_one({"id": company_id}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    payload = body.model_dump(exclude_unset=True)
    await _may_edit_account(c, payload, user)
    try:
        updated = await rs.patch_company(c, payload, user)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if payload.get("status") in ("contacted", "meeting_booked", "won", "not_a_fit"):
        import outbound
        await outbound.on_account_status(updated, user)
    await rs.mark_seen(user["id"], [company_id])
    return updated


async def _may_edit_account(c: dict, payload: dict, user: dict) -> None:
    """Company-level fields are edited by the account's owner, an admin, or someone the admin gave full Radar access.
    Anyone who can work the Radar may claim an unassigned account for themselves (and nothing else in that change)."""
    import permissions
    me = (user.get("email") or "").lower()
    if await permissions.can(user, "radar", "full") or (c.get("owner") or "").lower() == me:
        return
    if not c.get("owner") and set(payload) <= {"owner", "reason"} and (payload.get("owner") or "").lower() == me:
        return
    who = c.get("owner_name") or c.get("owner") or "nobody yet"
    raise HTTPException(status_code=403, detail=f"Only the account owner ({who}) or an admin can change this account. "
                                                  "You can claim an unassigned account by making yourself the owner.")


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    domain: Optional[str] = Field(default=None, max_length=200)
    country: Optional[str] = Field(default=None, max_length=80)
    state: Optional[str] = Field(default=None, max_length=80)
    zip: Optional[str] = Field(default=None, max_length=12)


class ConfirmIn(BaseModel):
    fields: List[str] = Field(min_length=1, max_length=5)
    audit: bool = False  # checked as part of the random accuracy audit


@router.post("/accounts/{company_id}/confirm", dependencies=[can_work])
async def confirm_account_fields(company_id: str, body: ConfirmIn, user: dict = Depends(get_current_admin)):
    """'These values are right': they become verified, and every source that reported them is scored."""
    import data_quality as dq
    c = await _account_or_404(company_id, user)  # an audit check is still limited to accounts the caller may see
    bad = [f for f in body.fields if f not in dq.FIELDS]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown field: {', '.join(bad)}")
    if not body.audit:  # an audit check is part of measuring accuracy, open to anyone working the Radar
        await _may_edit_account(c, {"confirm": True}, user)
    updated = await rs.confirm_fields(c, body.fields, user, audit=body.audit)
    return {"account": _card(updated, "seen"), "quality": dq.account_quality(updated, await dq.stats())}


@router.get("/accuracy")
async def accuracy_report(days: int = Query(90, ge=7, le=730)):
    """Measured accuracy of what MarkHub shows, by field and by source, with 95% intervals and the target."""
    import data_quality as dq
    target = float((await rs._context())[2].get("accuracy_target") or dq.TARGET)
    rep = await dq.report(days, target)
    rows = await _db().companies.find({}, {"_id": 0, "data_quality": 1}).to_list(None)
    scored = [r["data_quality"] for r in rows if r.get("data_quality")]
    rep["accounts"] = {"total": len(rows), "meets_target": sum(1 for q in scored if q.get("meets_target")),
                       "conflicting": sum(1 for q in scored if q.get("conflicting")), "avg_score": round(sum(q["score"] for q in scored) / len(scored)) if scored else None}
    return rep


@router.get("/accuracy/audit", dependencies=[can_work])
async def accuracy_audit(n: int = Query(15, ge=1, le=50), user: dict = Depends(get_current_admin)):
    """A random sample of shown values no person has confirmed: check them against the company's own site or filings.
    Random, so the measured accuracy isn't biased towards the accounts people already looked at."""
    import data_quality as dq
    companies = await _db().companies.find({"excluded_reason": None, **(await _visible(user))}, {"_id": 0, "history": 0, "search_text": 0}).to_list(None)
    return {"items": dq.audit_sample(companies, n), "fields": dq.FIELDS}


@router.post("/accounts", status_code=201, dependencies=[can_work])
async def create_account(body: AccountIn, user: dict = Depends(get_current_admin)):
    c = await rs.get_or_create_company(body.name, domain=body.domain, hq={"country": body.country, "state": body.state, "zip": body.zip}, source="manual")
    await rs.add_history(c["id"], user["email"], "created", "Added by hand")
    return await rs.recompute(c["id"])


class SignalIn(BaseModel):
    type: Literal["linkedin", "news", "filing", "tender", "competitor_job", "problem_job", "dns", "spend", "intent"]
    title: str = Field(min_length=1, max_length=300)
    evidence_url: Optional[str] = Field(default=None, max_length=1000)
    evidence_text: Optional[str] = Field(default=None, max_length=2000)
    competitor_key: Optional[str] = None
    person: Optional[str] = Field(default=None, max_length=120)
    person_title: Optional[str] = Field(default=None, max_length=200)
    country: Optional[str] = Field(default=None, max_length=80)
    posted_at: Optional[str] = None


@router.post("/accounts/{company_id}/signals", status_code=201, dependencies=[can_work])
async def add_signal(company_id: str, body: SignalIn, user: dict = Depends(get_current_admin)):
    c = await _account_or_404(company_id, user)
    if body.evidence_url and not body.evidence_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="Evidence must be a web address")
    sig = body.model_dump()
    title = sig.get("person_title") or sig.get("title")
    sig.update({"source": "manual", "role_title": title, "role_strength": rm.role_strength(title or ""), "posted_at": body.posted_at or now_iso()[:10],
                "competitor_product": (rm.COMPETITOR_BY_KEY.get(body.competitor_key) or {}).get("product"), "meta": {"added_by": user["email"]}})
    await rs.upsert_signal(c, sig)
    await rs.add_history(company_id, user["email"], "signal", f"Added {body.type.replace('_', ' ')}: {body.title}")
    return await rs.recompute(company_id)


@router.delete("/signals/{signal_id}", status_code=204, dependencies=[admin_only])
async def delete_signal(signal_id: str, user: dict = Depends(get_current_admin)):
    s = await _db().company_signals.find_one({"id": signal_id}, {"_id": 0})
    if not s:
        raise HTTPException(status_code=404, detail="Signal not found")
    await _db().company_signals.delete_one({"id": signal_id})
    await rs.add_history(s["company_id"], user["email"], "signal", f"Removed signal: {s.get('title') or s.get('type')}")
    await rs.recompute(s["company_id"])


class SeenIn(BaseModel):
    ids: Optional[List[str]] = Field(default=None, max_length=5000)
    all: bool = False


@router.post("/seen")
async def seen(body: SeenIn, user: dict = Depends(get_current_admin)):
    n = await rs.mark_seen(user["id"], None if body.all else (body.ids or []))
    return {"marked": n}


# --- Research ------------------------------------------------------------------------------

@router.post("/accounts/{company_id}/research", dependencies=[can_work])
async def request_research(company_id: str, user: dict = Depends(get_current_admin)):
    import radar_research
    c = await _account_or_404(company_id, user)
    job = await radar_research.queue(c, by=user["email"])
    _spawn(radar_research.run_queue(limit=1, only=job["id"]))
    return job


@router.get("/research")
async def research_queue(status: Optional[str] = "draft", limit: int = Query(50, le=200), user: dict = Depends(get_current_admin)):
    q = {"status": status} if status and status != "all" else {}
    if await _own_only(user):
        q["company_id"] = {"$in": [c["id"] for c in await _base(user)]}
    items = await _db().radar_research.find(q, {"_id": 0}).sort("created_at", -1).to_list(limit)
    names = {c["id"]: c["name"] async for c in _db().companies.find({"id": {"$in": [i["company_id"] for i in items]}}, {"_id": 0, "id": 1, "name": 1})}
    for i in items:
        i["company"] = names.get(i["company_id"], i.get("company"))
    return items


class ResearchPatch(BaseModel):
    action: Literal["approve", "reject", "save"]
    headline: Optional[str] = Field(default=None, max_length=500)
    summary: Optional[str] = Field(default=None, max_length=6000)
    trigger: Optional[str] = Field(default=None, max_length=3000)
    why_solix_wins: Optional[str] = Field(default=None, max_length=4000)
    gaps: Optional[str] = Field(default=None, max_length=3000)
    score: Optional[int] = Field(default=None, ge=0, le=10)
    verdict: Optional[str] = Field(default=None, max_length=40)
    first_touch: Optional[Dict[str, Optional[str]]] = None
    reason: Optional[str] = Field(default=None, max_length=300)


async def _contacts_from_research(r: dict, user: dict) -> int:
    from outbound import attach_lead, new_contact_doc
    company = await _db().companies.find_one({"id": r["company_id"]}, {"_id": 0})
    if not company:
        return 0
    have = {c["name"].lower() async for c in _db().contacts.find({"company_id": company["id"]}, {"_id": 0, "name": 1}) if c.get("name")}
    n = 0
    for c in r.get("contacts") or []:
        if not c.get("name") or c["name"].lower() in have:
            continue
        doc = new_contact_doc({"company_id": company["id"], "name": c["name"], "title": c.get("title"), "linkedin_url": c.get("linkedin_url"),
                               "source": "research", "source_url": c.get("source_url") or ((r.get("evidence") or [{}])[0]).get("url")}, company)
        await _db().contacts.insert_one(dict(doc))
        await attach_lead(doc)
        have.add(c["name"].lower())
        n += 1
    if n:
        await rs.add_history(company["id"], user["email"], "contact", f"{n} contact(s) added from the approved deep dive")
    return n


@router.patch("/research/{research_id}", dependencies=[can_work])
async def review_research(research_id: str, body: ResearchPatch, user: dict = Depends(get_current_admin)):
    import radar_research
    r = await _db().radar_research.find_one({"id": research_id}, {"_id": 0})
    if not r or (await _own_only(user) and not await _db().companies.find_one({"id": r["company_id"], **(await _visible(user))}, {"_id": 1})):
        raise HTTPException(status_code=404, detail="Research not found")
    edits = {k: v for k, v in body.model_dump(exclude={"action", "reason"}, exclude_none=True).items()}
    if edits:
        r.update(edits)
        r["checks"] = radar_research.validate(r, await _db().companies.find_one({"id": r["company_id"]}, {"_id": 0}) or {})
    sets = {**edits, "checks": r.get("checks", []), "updated_at": now_iso()}
    if body.action == "approve":
        blocking = [c for c in r.get("checks", []) if c.get("level") == "block"]
        if blocking:
            raise HTTPException(status_code=422, detail="Fix before approving: " + "; ".join(c["message"] for c in blocking))
        sets.update({"status": "approved", "reviewed_by": user["email"], "reviewed_at": now_iso()})
        added = await _contacts_from_research({**r, **{k: v for k, v in sets.items() if k == "contacts"}}, user)
        if added:
            sets["contacts_added"] = added
        await _db().radar_research.update_many({"company_id": r["company_id"], "status": "approved", "id": {"$ne": research_id}}, {"$set": {"status": "stale"}})
    elif body.action == "reject":
        sets.update({"status": "rejected", "reviewed_by": user["email"], "reviewed_at": now_iso(), "reject_reason": body.reason})
    await _db().radar_research.update_one({"id": research_id}, {"$set": sets})
    await rs.add_history(r["company_id"], user["email"], "research", {"approve": "Deep dive approved", "reject": "Deep dive rejected", "save": "Deep dive edited"}[body.action])
    await rs.recompute(r["company_id"])
    return await _db().radar_research.find_one({"id": research_id}, {"_id": 0})


# --- Promote to the lead funnel ----------------------------------------------------------------

class PromoteIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    name: Optional[str] = Field(default=None, max_length=120)
    job_title: Optional[str] = Field(default=None, max_length=200)
    note: Optional[str] = Field(default=None, max_length=500)


@router.post("/accounts/{company_id}/promote", dependencies=[can_work])
async def promote(company_id: str, body: PromoteIn, user: dict = Depends(get_current_admin)):
    import outbound
    c = await _account_or_404(company_id, user)
    lead = await outbound.promote_to_lead(c, {"email": body.email, "name": body.name, "job_title": body.job_title}, reason=body.note or f"Promoted from the Radar by {user['email']}", by=user["email"])
    return {"lead_id": lead["id"], "stage": lead.get("stage")}


# --- Configuration ---------------------------------------------------------------------------

class TerritoriesIn(BaseModel):
    territory_owners: Dict[str, str] = Field(default_factory=dict)
    us_states: Dict[str, str] = Field(default_factory=dict)
    ca_split: Dict[str, object] = Field(default_factory=dict)
    countries: Dict[str, str] = Field(default_factory=dict)
    named_accounts: List[Dict[str, str]] = Field(default_factory=list, max_length=2000)
    rep_territory: Dict[str, str] = Field(default_factory=dict)
    rep_emails: Dict[str, str] = Field(default_factory=dict)
    # Optional so an older client that doesn't send them leaves them as they are.
    roster: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=500)
    open_seats: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=200)


@router.post("/accounts/{company_id}/people", dependencies=[can_work])
async def find_people(company_id: str, user: dict = Depends(get_current_admin)):
    import httpx
    import radar_intel
    c = await _db().companies.find_one({"id": company_id, **(await _visible(user))}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    known = {p["name"] async for p in _db().contacts.find({"company_id": company_id}, {"_id": 0, "name": 1}) if p.get("name")}
    import messaging
    import providers as pv
    direct = [n for n in await pv.available("people") if n not in ("web_people", "linkedin_xray")]  # those two need a web-search key
    if not any(radar_intel.sources_available().values()) and not direct:
        raise HTTPException(status_code=422, detail="Add FIRECRAWL_API_KEY (web research), HUNTER_API_KEY or PROSPEO_API_KEY on the server to find people.")
    async with httpx.AsyncClient(follow_redirects=True) as client:
        out = await radar_intel.find_people(client, c, known)
    if out.get("email_pattern") and out["email_pattern"] != c.get("email_pattern"):  # lets Find email try the right address first
        await _db().companies.update_one({"id": company_id}, {"$set": {"email_pattern": out["email_pattern"]}})
    # Who each person is on the buying committee; people who fill a missing role come first.
    missing = {r["persona"] for r in (c.get("committee") or {}).get("roles") or [] if not r.get("have")}
    needed = {r["persona"] for r in (c.get("committee") or {}).get("roles") or []}
    for p in out["people"]:
        pk = messaging.persona_key(p.get("title"))
        p["persona"] = pk
        p["persona_label"] = messaging.PERSONAS[pk]["label"].split(" (")[0] if pk else None
        p["fills"] = "missing" if pk in missing else "committee" if pk in needed else None
    out["people"].sort(key=lambda p: (0 if p["fills"] == "missing" else 1 if p["fills"] == "committee" else 2 if p.get("persona") else 3, not p.get("email")))
    await rs.add_history(company_id, user["email"], "people", f"People search: {len(out['people'])} candidate(s)")
    return out


@router.post("/accounts/{company_id}/phones", dependencies=[can_work])
async def account_phones(company_id: str, user: dict = Depends(get_current_admin)):
    """The numbers the company publishes itself (switchboard, media, investor lines, and direct lines printed next to a
    contact's name). Free: read from its own pages. Direct lines are added to the matching contacts."""
    import httpx
    import radar_sources
    c = await _db().companies.find_one({"id": company_id, **(await _visible(user))}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    if not c.get("domains"):
        raise HTTPException(status_code=422, detail="Add the account's web domain first (Account → Details)")
    contacts = await _db().contacts.find({"company_id": company_id}, {"_id": 0, "id": 1, "name": 1, "phone": 1}).to_list(500)
    problems: List[str] = []
    async with httpx.AsyncClient(follow_redirects=True) as client:
        phones = await radar_sources.company_phones(client, c["domains"][0], country=(c.get("hq") or {}).get("country"),
                                                    names=[x["name"] for x in contacts if x.get("name")], problems=problems)
    added = 0
    for ph in phones:
        who = next((x for x in contacts if ph.get("person") and x.get("name") == ph["person"] and not x.get("phone")), None)
        if who:
            await _db().contacts.update_one({"id": who["id"]}, {"$set": {"phone": ph["number"], "phone_type": "direct", "phone_status": "published",
                                                                         "phone_source": "site_phones", "phone_source_url": ph["source_url"], "phone_found_at": rs.now_iso()}})
            added += 1
    await _db().companies.update_one({"id": company_id}, {"$set": {"phones": phones, "phones_at": rs.now_iso(),
                                                                   **({"phone_hq": phones[0]["number"]} if phones and not c.get("phone_hq") else {})}})
    await rs.add_history(company_id, user["email"], "phones", f"Published numbers: {len(phones)} found" + (f", {added} direct line(s) added to contacts" if added else ""))
    return {"phones": phones, "contacts_updated": added, "problems": problems}


@router.post("/accounts/{company_id}/enrich", dependencies=[can_work])
async def enrich_account(company_id: str, user: dict = Depends(get_current_admin)):
    """Size, HQ and domain for one account now, from the firmographics chain (never overwrites what a person set)."""
    import httpx
    import radar_run
    import radar_sources
    c = await _db().companies.find_one({"id": company_id, **(await _visible(user))}, {"_id": 0, "history": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Account not found")
    problems: List[str] = []
    async with httpx.AsyncClient(headers=radar_sources.UA, follow_redirects=True) as client:
        sets = await radar_run.enrich_company(client, c, problems=problems)
    await rs.add_history(company_id, user["email"], "enrich", "Company size and HQ looked up" + (f" ({sets['employees']} employees)" if sets.get("employees") else ""))
    updated = await rs.recompute(company_id)
    return {"account": updated, "firmographics": sets.get("firmographics"), "problems": problems}


# --- Intent data: companies researching a competitor or the problem (radar_intent.py) ------------------

class IntentIn(BaseModel):
    csv: Optional[str] = Field(default=None, max_length=10_000_000)
    rows: Optional[List[Dict[str, Optional[Union[str, int, float]]]]] = Field(default=None, max_length=50000)
    source: str = Field(default="Intent data", min_length=1, max_length=60)


@router.post("/intent/import", dependencies=[can_work])
async def import_intent(body: IntentIn, user: dict = Depends(get_current_admin)):
    """A G2 Buyer Intent, Bombora Company Surge, TrustRadius, 6sense... export (CSV text) or rows from an automation."""
    import ops
    import radar_intent
    rows = radar_intent.parse(body.csv) if body.csv else [{k: str(v) for k, v in r.items() if v not in (None, "")} for r in body.rows or []]
    if not rows:
        raise HTTPException(status_code=422, detail="No rows found. The file needs a header row with a company (or domain) column and a topic column.")
    async with ops.run("radar_intent_import", by=user["email"]) as r:
        r["counts"] = await radar_intent.import_rows(rows, body.source, by=user["email"])
    return r["counts"]


@router.post("/size/recheck", dependencies=[admin_only])
async def recheck_sizes(user: dict = Depends(get_current_admin)):
    """Look up again every account whose size is doubtful or unverified, now, in the background (sizes a person entered are kept)."""
    import radar_run
    import ops
    n = await _db().companies.count_documents({"size_status": {"$in": ["doubtful", "unverified"]}})
    await _db().companies.update_many({"size_status": {"$in": ["doubtful", "unverified"]}}, {"$set": {"firmo_checked_at": None}})

    async def go():
        async with ops.run("radar_size_recheck", by=user["email"]) as r:
            touched = await radar_run.enrich(r, per_run=min(max(n, 1), 300))
            r["counts"]["recomputed"] = await rs.recompute_many(touched)
    _spawn(go())
    return {"queued": n}


# --- Data sources (providers.py): every chain, what's set up, what's left ------------------------

@router.get("/providers")
async def providers_status():
    import providers as pv
    return await pv.status()


class ProvidersIn(BaseModel):
    order: Optional[Dict[str, List[str]]] = None
    disabled: Optional[List[str]] = Field(default=None, max_length=200)
    # pool -> {"monthly": n} | {"daily": n} | {"total": n, "expires": "YYYY-MM-DD"} (one-time credits)
    limits: Optional[Dict[str, Dict[str, Optional[Union[int, str]]]]] = None


@router.put("/providers", dependencies=[admin_only])
async def providers_save(body: ProvidersIn):
    import providers as pv
    try:
        await pv.save_config(body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Allowance not saved: {e}")
    return await pv.status()


@router.post("/providers/{name}/test", dependencies=[admin_only])
async def providers_test(name: str):
    import radar_sources
    return await radar_sources.probe(name)


@router.get("/territories")
async def get_territories():
    return await rs.territories()


@router.get("/atlas")
async def get_atlas():
    return await rs.atlas_view()


@router.put("/territories", dependencies=[admin_only])
async def put_territories(body: TerritoriesIn, user: dict = Depends(get_current_admin)):
    values = {k: v for k, v in body.model_dump().items() if v is not None}
    values["named_accounts"] = [{"match": (n.get("match") or "").strip().lower(), "rep": (n.get("rep") or "").strip()} for n in values["named_accounts"] if (n.get("match") or "").strip() and (n.get("rep") or "").strip()]
    values["rep_emails"] = {k.strip(): v.strip().lower() for k, v in values["rep_emails"].items() if k.strip() and v.strip()}
    saved = await rs.save_territories(values)
    _spawn(rs.recompute_all())
    return saved


@router.get("/routing/preview")
async def routing_preview(company: str, country: Optional[str] = None, location: Optional[str] = None, state: Optional[str] = None, zip: Optional[str] = None):
    terr = await rs.territories()
    r = rm.route(company, country, location, state, zip, terr)
    return {**r, "owner": rs.rep_email(r["rep"], terr, await rs.team_members())}


class ConfigIn(BaseModel):
    targets: Optional[List[Dict[str, Optional[str]]]] = Field(default=None, max_length=3000)
    dns_domains: Optional[List[str]] = Field(default=None, max_length=5000)
    collectors: Optional[Dict[str, bool]] = None
    credit_cap: Optional[int] = Field(default=None, ge=0, le=100000)
    research_per_run: Optional[int] = Field(default=None, ge=0, le=50)
    refresh_days: Optional[int] = Field(default=None, ge=1, le=365)
    min_employees: Optional[int] = Field(default=None, ge=0)
    countries: Optional[List[str]] = None
    tender_countries: Optional[List[str]] = None
    reps_see_own_only: Optional[bool] = None
    segments: Optional[Dict[str, int]] = None
    target_segments: Optional[List[Literal["enterprise", "mid_market", "smb"]]] = None
    job_terms: Optional[List[str]] = Field(default=None, max_length=50)
    jobs_per_term: Optional[int] = Field(default=None, ge=0, le=6)
    xray_terms_per_run: Optional[int] = Field(default=None, ge=0, le=20)
    auto_targets: Optional[bool] = None
    enrich_per_run: Optional[int] = Field(default=None, ge=0, le=500)
    subdomain_batch: Optional[int] = Field(default=None, ge=0, le=500)
    visitor_days: Optional[int] = Field(default=None, ge=1, le=180)


@router.get("/config")
async def get_config():
    s = await rs.radar_settings()
    extra = await _db().settings.find_one({"key": "radar"}, {"_id": 0, "reps_see_own_only": 1}) or {}
    return {**s, "reps_see_own_only": bool(extra.get("reps_see_own_only"))}


@router.put("/config", dependencies=[admin_only])
async def put_config(body: ConfigIn):
    values = body.model_dump(exclude_none=True)
    if "dns_domains" in values:
        values["dns_domains"] = sorted({d for d in (rm.domain_of(x) for x in values["dns_domains"]) if d})
    if "targets" in values:
        values["targets"] = [t for t in values["targets"] if (t.get("company") or t.get("domain"))]
    if "segments" in values:
        values["segments"] = {k: int(v) for k, v in values["segments"].items() if k in rm.DEFAULT_SEGMENTS and v is not None and int(v) >= 0}
    if "job_terms" in values:
        values["job_terms"] = [t.strip()[:80] for t in values["job_terms"] if t and t.strip()]
    if "reps_see_own_only" in values:
        await _db().settings.update_one({"key": "radar"}, {"$set": {"reps_see_own_only": values.pop("reps_see_own_only")}}, upsert=True)
    await rs.save_radar_settings(values)
    return await get_config()


# --- Import, export, runs ---------------------------------------------------------------------

@router.post("/import", dependencies=[admin_only])
async def import_radar(file: UploadFile = File(...), user: dict = Depends(get_current_admin)):
    raw = await file.read()
    if len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File is larger than 25 MB")
    try:
        data = rs.parse_radar_payload(raw)
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=422, detail=f"Couldn't read that file: {e}")
    import ops
    async with ops.run("radar_import", by=user["email"]) as r:
        r["counts"] = await rs.import_radar(data, by=user["email"])
    return r["counts"]


async def _export_owner(owner: Optional[str], user: dict) -> Optional[str]:
    """Whose accounts an export may hold: a rep limited to their own accounts always gets only theirs."""
    own = await _own_only(user)
    if own and owner and owner.lower() != own:
        raise HTTPException(status_code=403, detail="You can export only your own accounts")
    return own or owner


@router.get("/legacy.json", dependencies=[can_work])
async def legacy(owner: Optional[str] = None, user: dict = Depends(get_current_admin)):
    return await rs.legacy_export(await _export_owner(owner, user))


@router.get("/export.xlsx", dependencies=[can_work, Depends(perf.heavy_slot)])
async def export_xlsx(owner: Optional[str] = None, user: dict = Depends(get_current_admin)):
    data = await rs.legacy_export(await _export_owner(owner, user))
    runs = await _db().ops_runs.find({"job": {"$regex": "^radar"}}, {"_id": 0}).sort("started_at", -1).limit(200).to_list(200)
    # CPU-bound: built off the event loop so an export never stalls other requests.
    buf = await asyncio.to_thread(_radar_workbook, data, runs)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="Competitive_Intent_Radar-{stamp}.xlsx"'})


def _radar_workbook(data: dict, run_docs: list) -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    sheets = [("Summary", None), ("Job Postings", "jobs"), ("Problem Signals", "problems"), ("LinkedIn Engagers", "linkedin"), ("DNS Signals", "dns")]
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Company", "Lead Strength"])
    for a in data["accounts"]:
        ws.append([a["Company"], a["Lead Strength"]])
    for title, key in sheets[1:]:
        rows = data[key]
        sh = wb.create_sheet(title)
        headers = list(rows[0].keys()) if rows else ["Company"]
        sh.append(headers)
        for r in rows:
            sh.append([_xl(r.get(h)) for h in headers])
    runs = wb.create_sheet("Run Log")
    runs.append(["Job", "Started", "Finished", "Status", "Counts"])
    for run in run_docs:
        runs.append([run["job"], run.get("started_at"), run.get("finished_at"), run.get("status"), str(run.get("counts") or {})])
    for sh in wb.worksheets:
        for c in sh[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="0D192D")
        sh.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _xl(v):
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


class RunIn(BaseModel):
    steps: List[Literal["collect", "enrich", "score", "research", "digest"]] = Field(default_factory=lambda: ["collect", "enrich", "score", "research"])


@router.post("/run", dependencies=[admin_only])
async def run_now(body: RunIn, user: dict = Depends(get_current_admin)):
    import radar_run
    import ops
    # Alive = heartbeat in the last few minutes (a live run beats every minute). A run cut off by a restart stays
    # "running" in the database; it used to block "Run now" for two hours, now it is resumed by this run.
    alive_since = (datetime.now(timezone.utc) - ops.RADAR_STALE).isoformat()
    if await ops.radar_lease_holder() or await _db().ops_runs.find_one({"job": "radar_daily", "status": "running", "heartbeat_at": {"$gte": alive_since}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A Radar run is already in progress")
    _spawn(radar_run.daily(tuple(body.steps), by=user["email"]))
    return {"started": True, "steps": body.steps}


@router.post("/recompute", dependencies=[admin_only])
async def recompute_all():
    return {"recomputed": await rs.recompute_all()}


@router.get("/digest/preview", response_class=HTMLResponse, dependencies=[can_work])
async def digest_preview(owner: str, user: dict = Depends(get_current_admin)):
    import radar_run
    owner = await _export_owner(owner, user)
    html, n = await radar_run.digest_html(owner)
    return HTMLResponse(html or "<p>Nothing new for this owner since the last digest.</p>")
