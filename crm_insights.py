"""MarkHub CRM insights: home per persona, quota pace, forecast with weekly snapshots, the
board, global search, the generic query (Compare and the report builder) and Data health.

Every number comes from crm_metrics.py over the deals the person may see (crm.deals_for), and every KPI response
carries the `quality` block. Nothing heavy happens here beyond reading the cached deal list; snapshots are taken by
the ops loop (crm_work.maintain).
"""
from __future__ import annotations

import csv
import io
import logging
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
import perf  # exports are built whole in memory: a few at a time (perf.heavy_slot)
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

import crm_metrics as mx
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm.insights")
router = APIRouter(prefix="/api/admin/crm", tags=["crm"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))

TREND = mx.Options(include_legacy=False)


def _db():
    return database.db


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def ensure_indexes() -> None:
    await _db().crm_forecast_calls.create_index([("period", 1), ("owner", 1)], unique=True)


# --- Shared pieces -----------------------------------------------------------------------------------------------------------

PERIODS = ("this_month_full", "this_quarter", "last_quarter", "next_quarter", "this_half", "this_year", "last_year", "ytd")


def resolve_period(period: Optional[str], today: Optional[str] = None) -> Tuple[str, str, str]:
    """A period name ("this_quarter", "2026-Q4", "2026-11", "2026") -> (start, end, label)."""
    today = today or _today()
    p = period or "this_quarter"
    if re.fullmatch(r"\d{4}(-Q[1-4]|-\d{2})?", p):
        s, e = mx.quarter_bounds(p)
        return s, e, p
    if p == "this_month":
        p = "this_month_full"
    s, e = mx.preset_period(p, today)
    if not s:
        raise HTTPException(status_code=422, detail="Unknown period")
    return s, e, cm.quarter_of(s) if "quarter" in p else p.replace("_", " ").replace(" full", "").capitalize()


async def scoped(user: dict, persona: Optional[str] = None, *, pipeline: Optional[str] = None, owner: Optional[str] = None,
                 exclude_partner: bool = False) -> Tuple[List[dict], dict]:
    """The deals this person may see (rep persona: only their own), optionally one pipeline or one rep."""
    import crm
    sc = await crm.scope_for(user)
    deals = await crm.deals_for(user)
    if persona == "rep" and sc.get("me"):
        deals = [d for d in deals if cm.name_key(d.get("owner")) == cm.name_key(sc["me"])]
    if pipeline and pipeline != "all":
        deals = [d for d in deals if (d.get("pipeline_key") or "commercial") == pipeline]
    if owner:
        deals = [d for d in deals if cm.name_key(d.get("owner")) == cm.name_key(owner)]
    if exclude_partner:
        deals = [d for d in deals if d.get("pipeline_key") != "partner_pursuits"]
    return deals, sc


def _overlap(a: Tuple[str, str], b: Tuple[str, str]) -> float:
    s, e = max(a[0], b[0]), min(a[1], b[1])
    if s > e:
        return 0.0
    return ((date.fromisoformat(e) - date.fromisoformat(s)).days + 1) / ((date.fromisoformat(a[1]) - date.fromisoformat(a[0])).days + 1)


async def quotas(start: str, end: str, owner_names: Optional[List[str]] = None) -> Tuple[Dict[str, float], float]:
    """Quota per rep name for a date range, prorated from whatever periods the quotas were set for (quarter, month or
    year). Only whole-business quotas (no product line). owner_names None = everyone."""
    import crm
    people = await crm.people_map()
    by_email = {(p.get("email") or "").lower(): p["name"] for p in people.values() if p.get("email")}
    keep = {cm.name_key(n) for n in owner_names} if owner_names is not None else None
    out: Dict[str, float] = defaultdict(float)
    async for q in _db().crm_quotas.find({}, {"_id": 0}):
        if q.get("family"):
            continue
        name = by_email.get((q.get("owner_email") or "").lower()) or q.get("owner_email")
        if keep is not None and cm.name_key(name) not in keep:
            continue
        share = _overlap(mx.quarter_bounds(q["period"]), (start, end))
        if share:
            out[name] += float(q.get("amount_usd") or 0) * share
    out = {k: round(v, 2) for k, v in out.items()}
    return out, round(sum(out.values()), 2)


def _owners(sc: dict, persona: Optional[str]) -> Optional[List[str]]:
    if persona == "rep":
        return [sc["me"]] if sc.get("me") else []
    return None if sc["scope"] == "all" else sc["owners"]


def _named_owners(sc: dict, owner: Optional[str], persona: Optional[str]) -> Optional[List[str]]:
    """Quota names for one named rep, but only when that rep is inside the person's scope."""
    if not owner:
        return _owners(sc, persona)
    allowed = _owners(sc, persona)
    if allowed is not None and cm.name_key(owner) not in {cm.name_key(n) for n in allowed}:
        return []
    return [owner]


def _months(start: str, end: str) -> List[str]:
    out, t = [], date.fromisoformat(start).replace(day=1)
    while t.isoformat() <= end:
        out.append(t.isoformat()[:7])
        t = date(t.year + (t.month == 12), t.month % 12 + 1, 1)
    return out


def _kpi(value, previous=None, spark: Optional[list] = None, **extra) -> dict:
    out = {"value": value, "previous": previous, **extra}
    if isinstance(value, (int, float)) and isinstance(previous, (int, float)):
        out["delta"] = round(value - previous, 4)
        out["delta_pct"] = round((value - previous) / abs(previous), 4) if previous else None
    if spark is not None:
        out["spark"] = spark
    return out


def _won_by_month(deals: List[dict], months: List[str]) -> Dict[str, float]:
    out = {m: 0.0 for m in months}
    for d in deals:
        if d.get("stage_group") == "won":
            k = (mx.closed_on(d) or "")[:7]
            if k in out:
                out[k] += d.get("amount") or 0
    return {k: round(v, 2) for k, v in out.items()}


def _last_months(n: int, today: str) -> List[str]:
    t = date.fromisoformat(today).replace(day=1)
    out = []
    for _ in range(n):
        out.append(t.isoformat()[:7])
        t = (t - timedelta(days=1)).replace(day=1)
    return list(reversed(out))


def deal_card(d: dict, signals: Optional[Dict[str, List[str]]] = None) -> dict:
    keys = ("id", "name", "company_id", "company_name", "owner", "owner_active", "amount", "weighted_amount", "stage", "stage_label", "stage_group",
            "close_date", "closed_on", "overdue", "stalled", "days_in_stage", "forecast_category", "pipeline_key", "needs_lines", "currency_assumed",
            "loss_reason", "no_opp_reason", "product_families")
    out = {k: d.get(k) for k in keys if d.get(k) not in (None, "", [])}
    out["line_count"] = len(d.get("lines") or [])
    if (d.get("approval") or {}).get("status"):
        out["approval"] = d["approval"]["status"]
    if signals is not None:
        out["risks"] = signals.get(d["id"], [])
    return out


async def _signals_by_deal(ids: List[str]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = defaultdict(list)
    async for s in _db().crm_signals.find({"deal_id": {"$in": ids}, "status": "open", "kind": "risk"}, {"_id": 0, "deal_id": 1, "title": 1}):
        out[s["deal_id"]].append(s["title"])
    return out


def win_stats(deals: List[dict], start: str, end: str) -> dict:
    closed = [d for d in deals if d.get("stage_group") in ("won", "lost", "no_opp") and mx.in_period(d, "closed_on", start, end)]
    m = mx.measure([(d, 1.0) for d in closed])
    return {"win_rate": m["win_rate"], "win_rate_value": m["win_rate_value"], "won_count": m["won_count"], "lost_count": m["lost_count"],
            "no_opp_count": m["no_opp_count"], "avg_deal": m["avg_won"], "cycle_days": m["avg_days_to_close"]}


def stage_conversion(deals: List[dict], pipeline: Optional[dict], start: str, end: str) -> List[dict]:
    """Where deals sit: of the deals active in the window that reached a stage, the share that reached the next one.
    Lost deals count up to the stage they were lost from when it is known."""
    active = [d for d in deals if (d.get("created_date") or "") <= end and (d.get("stage_group") == "open" or (mx.closed_on(d) or "") >= start)]
    stages = [s for s in (pipeline or {}).get("stages") or [s for s in cm.STAGES] if s.get("group") == "open" and s["key"] not in ("stalled", "unknown")]
    stages.sort(key=lambda s: s["order"])

    def reached(d: dict, order: float) -> bool:
        if d.get("stage_group") == "won":
            return True
        if d.get("stage_group") == "open":
            return (d.get("stage_order") or 0) >= order
        return (d.get("max_stage_order") or 0) >= order
    out = []
    for a, b in zip(stages, stages[1:]):
        ra = [d for d in active if reached(d, a["order"])]
        rb = [d for d in ra if reached(d, b["order"])]
        out.append({"from": a["key"], "from_label": a["label"], "to": b["key"], "to_label": b["label"], "reached": len(ra), "moved_on": len(rb),
                    "rate": round(len(rb) / len(ra), 4) if ra else None})
    return out


async def _pipeline(key: str) -> Optional[dict]:
    import crm_deals
    return (await crm_deals.context()).pipelines.get(key)


# --- Pace ----------------------------------------------------------------------------------------------------------------------

async def pace_for(user: dict, persona: Optional[str] = None, period: Optional[str] = None, owner: Optional[str] = None) -> dict:
    deals, sc = await scoped(user, persona, owner=owner)
    deals, excl = mx.clean(deals, TREND)
    s, e, label = resolve_period(period)
    names = _named_owners(sc, owner, persona)
    q_by, q_total = await quotas(s, e, names)
    won = mx.total(mx.won_in(deals, s, e))
    open_in = [d for d in mx.open_deals(deals) if mx.in_period(d, "close_date", s, e)]
    fc = mx.forecast_split(open_in)
    pc = mx.pace(won, q_total or None, s, e)
    pc.update({"commit": fc["commit"], "best_case": fc["best_case"], "pipeline": fc["pipeline"], "weighted": mx.total(open_in, "weighted_amount"),
               "open": mx.total(open_in), "label": label,
               "coverage": round(mx.total(open_in) / (q_total - won), 2) if q_total and q_total > won else None})
    return {"pace": pc, "quota_by_owner": q_by, "quality": mx.quality(deals, excl, await _placeholders(), TREND), "scope": sc["scope"]}


async def _placeholders() -> set:
    import crm
    return await crm.placeholders()


@router.get("/pace")
async def get_pace(user: dict = Depends(get_current_admin), period: Optional[str] = None, persona: Optional[Literal["rep", "manager", "leader"]] = None,
                   owner: Optional[str] = None):
    """Quota pace: won vs quota, expected by now, needed per week, commit, best case and coverage, for you, a rep or
    everyone you can see."""
    out = await pace_for(user, persona, period, owner)
    if persona != "rep" and not owner:
        deals, sc = await scoped(user, persona)
        deals, _ = mx.clean(deals, TREND)
        s, e, _ = resolve_period(period)
        q_by = out["quota_by_owner"]
        reps = []
        for name in sorted({d.get("owner") for d in deals if d.get("owner")} | set(q_by)):
            mine = [d for d in deals if cm.name_key(d.get("owner")) == cm.name_key(name)]
            won = mx.total(mx.won_in(mine, s, e))
            p = mx.pace(won, q_by.get(name), s, e)
            reps.append({"owner": name, **{k: p[k] for k in ("won", "quota", "attainment", "pace", "gap", "needed_per_week", "status")}})
        reps.sort(key=lambda r: (r["attainment"] is None, r["attainment"] or 0))
        out["reps"] = reps
    return out


# --- Home -------------------------------------------------------------------------------------------------------------------------

async def _persona(user: dict, persona: Optional[str]) -> str:
    if persona in ("rep", "manager", "leader"):
        return persona
    import permissions
    dash = (await permissions.profile(user)).get("dashboard")
    return {"rep": "rep", "manager": "manager"}.get(dash, "leader")


async def home(user: dict, persona: Optional[str] = None, period: Optional[str] = None, pipeline: Optional[str] = None,
               exclude_partner: bool = False) -> dict:
    persona = await _persona(user, persona)
    today = _today()
    s, e, label = resolve_period(period, today)
    raw, sc = await scoped(user, persona, pipeline=pipeline, exclude_partner=exclude_partner)
    ph = await _placeholders()
    deals, excl = mx.clean(raw, TREND, ph)
    names = _owners(sc, persona)
    q_by, q_total = await quotas(s, e, names)
    prev_s, prev_e = mx.shift_period(s, e, "prev")
    ly_s, ly_e = mx.shift_period(s, e, "yoy")
    won_p = mx.won_in(deals, s, e)
    won = mx.total(won_p)
    open_all = mx.open_deals(deals)
    open_in = [d for d in open_all if mx.in_period(d, "close_date", s, e)]
    fc = mx.forecast_split(open_in)
    pc = mx.pace(won, q_total or None, s, e, today)
    t12s = (date.fromisoformat(today) - timedelta(days=365)).isoformat()
    p12s, p12e = mx.shift_period(t12s, today, "prev")
    ws, wp = win_stats(deals, t12s, today), win_stats(deals, p12s, p12e)
    months6 = _last_months(6, today)
    won_m = _won_by_month(deals, months6)
    snaps = await _db().crm_snapshots.find({}, {"_id": 0, "date": 1, "open_amount": 1, "weighted_amount": 1}).sort("date", -1).to_list(60)
    snaps = list(reversed(snaps))[-8:]
    coverage = round(mx.total(open_in) / (q_total - won), 2) if q_total and q_total > won else None
    kpis = {
        "won": _kpi(won, mx.total(mx.won_in(deals, prev_s, prev_e)), list(won_m.values()), count=len(won_p), quota=q_total or None,
                    attainment=pc.get("attainment"), last_year=mx.total(mx.won_in(deals, ly_s, ly_e))),
        "open": _kpi(mx.total(open_all), None, [x.get("open_amount") for x in snaps] if sc["scope"] == "all" and persona != "rep" else None,
                     count=len(open_all), weighted=mx.total(open_all, "weighted_amount")),
        "weighted": _kpi(mx.total(open_in, "weighted_amount"), None, [x.get("weighted_amount") for x in snaps] if sc["scope"] == "all" and persona != "rep" else None),
        "commit": _kpi(fc["commit"]), "best_case": _kpi(fc["best_case"]), "pipeline": _kpi(fc["pipeline"]),
        "coverage": _kpi(coverage),
        "win_rate": _kpi(ws["win_rate"], wp["win_rate"], value_based=ws["win_rate_value"], value_based_previous=wp["win_rate_value"],
                         won=ws["won_count"], lost=ws["lost_count"], no_opp=ws["no_opp_count"]),
        "cycle_days": _kpi(ws["cycle_days"], wp["cycle_days"]), "avg_deal": _kpi(ws["avg_deal"], wp["avg_deal"]),
        "needed_per_week": _kpi(pc.get("needed_per_week")), "overdue": _kpi(mx.total([d for d in deals if d.get("stage_group") == "open" and d.get("overdue")]),
                                                                           count=sum(1 for d in deals if d.get("stage_group") == "open" and d.get("overdue"))),
    }
    month_s, month_e = mx.preset_period("this_month_full", today)
    closing = sorted((d for d in open_all if mx.in_period(d, "close_date", month_s, month_e)), key=lambda d: d.get("close_date") or "")
    sig_q: dict = {"status": "open", "deal_id": {"$in": [d["id"] for d in raw]}}
    need = await _db().crm_signals.find(sig_q, {"_id": 0}).sort("value", -1).to_list(400)
    reps = sorted({d.get("owner") for d in deals if d.get("owner")} | set(q_by))
    board = Counter()
    board_amt = Counter()
    for d in open_all:
        board[d.get("stage_label")] += 1
        board_amt[d.get("stage_label")] += d.get("amount") or 0

    def leaderboard(n: int = 10) -> List[dict]:
        rows = []
        for name in reps:
            mine = [d for d in won_p if cm.name_key(d.get("owner")) == cm.name_key(name)]
            if mine or q_by.get(name):
                rows.append({"owner": name, "won": mx.total(mine), "count": len(mine), "quota": q_by.get(name),
                             "attainment": round(mx.total(mine) / q_by[name], 4) if q_by.get(name) else None,
                             "owner_active": next((d.get("owner_active", True) for d in deals if d.get("owner") == name), True)})
        return sorted(rows, key=lambda r: -r["won"])[:n]
    out = {"persona": persona, "scope": sc["scope"], "me": sc.get("me"), "as_of": today, "period": {"key": period or "this_quarter", "label": label,
                                                                                                    "start": s, "end": e},
           "pace": {**pc, "commit": fc["commit"], "best_case": fc["best_case"], "weighted": mx.total(open_in, "weighted_amount")},
           "kpis": kpis, "closing_this_month": [deal_card(d) for d in closing[:15]], "closing_this_month_total": mx.total(closing),
           "deals_that_need_you": need[:12], "signal_count": len(need), "leaderboard": leaderboard(),
           "stage_conversion": stage_conversion(deals, await _pipeline(pipeline or "commercial"), (date.fromisoformat(today) - timedelta(days=90)).isoformat(),
                                                today),
           "quality": mx.quality(deals, excl, ph, TREND)}
    if persona == "rep":
        me = (user.get("email") or "").lower()
        tasks = await _db().crm_tasks.find({"owner_email": me, "status": "open"}, {"_id": 0}).sort("due_at", 1).to_list(200)
        week_end = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
        out["tasks"] = {"overdue": [t for t in tasks if t.get("due_at") and t["due_at"][:10] < today][:20],
                        "today": [t for t in tasks if t.get("due_at") and t["due_at"][:10] == today][:20],
                        "week": [t for t in tasks if t.get("due_at") and today < t["due_at"][:10] <= week_end][:20]}
        since7 = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
        new_ids = {d["id"] for d in raw if (d.get("first_seen_at") or "")[:10] >= since7}
        async for ev in _db().crm_deal_events.find({"kind": "owner_changed", "at": {"$gte": since7}, "deal_id": {"$in": [d["id"] for d in raw]}},
                                                   {"_id": 0, "deal_id": 1}):
            new_ids.add(ev["deal_id"])
        out["new_for_you"] = [deal_card(d) for d in raw if d["id"] in new_ids][:10]
        out["mini_board"] = [{"stage": k, "count": v, "amount": round(board_amt[k], 2)} for k, v in board.items()]
        out["hottest_contacts"] = await _hot_contacts(raw)
    if persona in ("manager", "leader"):
        sig_count = Counter(s.get("owner") for s in need)
        rep_rows = []
        for name in reps:
            mine = [d for d in deals if cm.name_key(d.get("owner")) == cm.name_key(name)]
            if not mine and not q_by.get(name):
                continue
            mo = [d for d in mx.open_deals(mine) if mx.in_period(d, "close_date", s, e)]
            f2 = mx.forecast_split(mo)
            w = mx.total(mx.won_in(mine, s, e))
            ws2 = win_stats(mine, t12s, today)
            qt = q_by.get(name)
            rep_rows.append({"owner": name, "owner_active": next((d.get("owner_active", True) for d in mine), True), "quota": qt, "won": w,
                             "attainment": round(w / qt, 4) if qt else None, "commit": f2["commit"], "best_case": f2["best_case"],
                             "weighted": mx.total(mo, "weighted_amount"), "open": mx.total(mx.open_deals(mine)),
                             "coverage": round(mx.total(mo) / (qt - w), 2) if qt and qt > w else None, "win_rate": ws2["win_rate"],
                             "cycle_days": ws2["cycle_days"], "signals": sig_count.get(name, 0)})
        out["reps"] = sorted(rep_rows, key=lambda r: -(r["won"] + r["weighted"]))
        recent = sorted((d for d in deals if d.get("stage_group") in ("won", "lost") and mx.in_period(d, "closed_on", (date.fromisoformat(today) - timedelta(days=30)).isoformat(), today)),
                        key=lambda d: mx.closed_on(d) or "", reverse=True)
        out["recent_results"] = [deal_card(d) for d in recent[:15]]
    if persona == "leader":
        ys, ye = f"{today[:4]}-01-01", f"{today[:4]}-12-31"
        _, yq = await quotas(ys, ye, names)
        won_y = mx.total(mx.won_in(deals, ys, today))
        lys, lye = mx.shift_period(ys, today, "yoy")
        out["bookings"] = {"period": {"won": won, "quota": q_total or None, "pace": pc.get("pace"), "last_year": kpis["won"]["last_year"]},
                           "year": {"won": won_y, "quota": yq or None, **{k: v for k, v in mx.pace(won_y, yq or None, ys, ye, today).items()
                                                                         if k in ("attainment", "pace", "expected_by_now", "status")},
                                    "last_year": mx.total(mx.won_in(deals, lys, lye))}}
        months12 = _last_months(12, today)
        won12 = _won_by_month(deals, months12)
        target = {}
        for m in months12:
            ms, me_ = mx.quarter_bounds(m)
            target[m] = (await quotas(ms, me_, names))[1] or None
        out["revenue_12m"] = [{"month": m, "won": won12[m], "target": target[m]} for m in months12]
        by_pipe: Dict[str, Dict[str, dict]] = defaultdict(dict)
        for d in open_all:
            p = by_pipe[d.get("pipeline_key") or "commercial"].setdefault(d.get("stage_label") or "?", {"stage": d.get("stage_label"), "order": d.get("stage_order") or 0,
                                                                                                     "count": 0, "amount": 0.0, "weighted": 0.0})
            p["count"] += 1
            p["amount"] += d.get("amount") or 0
            p["weighted"] += d.get("weighted_amount") or 0
        out["pipeline_by_stage"] = [{"pipeline": k, "stages": sorted(({**v, "amount": round(v["amount"], 2), "weighted": round(v["weighted"], 2)} for v in st.values()),
                                                                     key=lambda r: r["order"])} for k, st in sorted(by_pipe.items())]
        won_ytd = mx.won_in(deals, ys, today)
        fam = mx.group_rows(won_ytd, "family", "closed_on")
        reg = mx.group_rows(won_ytd, "region", "closed_on")
        out["bookings_by_family"] = sorted(({"family": k, "won": v["won_amount"], "count": v["won_count"]} for k, v in fam.items()), key=lambda r: -r["won"])
        out["bookings_by_region"] = sorted(({"region": k, "won": v["won_amount"], "count": v["won_count"]} for k, v in reg.items()), key=lambda r: -r["won"])
        import crm_deals
        out["movement"] = await crm_deals.weighted_movement(deals, s, min(e, today))
        top = sorted(open_all, key=lambda d: -(d.get("amount") or 0))[:10]
        sig = await _signals_by_deal([d["id"] for d in top])
        out["top_deals"] = [deal_card(d, sig) for d in top]
        out["customer_health"] = await _customer_health(deals, today)
    return out


async def _hot_contacts(deals: List[dict]) -> List[dict]:
    ids = list({c for d in deals for c in d.get("contact_ids") or []})[:2000]
    if not ids:
        return []
    emails = {c["email"]: c async for c in _db().crm_contacts.find({"id": {"$in": ids}, "email": {"$nin": [None, ""]}},
                                                                    {"_id": 0, "id": 1, "name": 1, "email": 1, "company_name": 1})}
    since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    out = []
    async for r in _db().reply_log.find({"email": {"$in": list(emails)}, "received_at": {"$gte": since}}, {"_id": 0, "email": 1, "label": 1, "received_at": 1}) \
            .sort("received_at", -1).limit(10):
        c = emails.get(r["email"]) or {}
        out.append({"contact_id": c.get("id"), "name": c.get("name"), "company_name": c.get("company_name"), "reply": r.get("label"), "at": r.get("received_at")})
    return out


async def _customer_health(deals: List[dict], today: str) -> dict:
    ids = list({d.get("company_id") for d in deals if d.get("company_id")})
    health = Counter()
    renewals = []
    in90 = (date.fromisoformat(today) + timedelta(days=90)).isoformat()
    async for a in _db().crm_companies.find({"id": {"$in": ids}, "is_customer": True}, {"_id": 0, "id": 1, "name": 1, "health_status": 1, "next_renewal": 1,
                                                                                        "owner": 1, "won_amount": 1}):
        h = (a.get("health_status") or "").lower()
        health["at_risk" if "risk" in h or "red" in h or "poor" in h else "watch" if "watch" in h or "amber" in h or "yellow" in h else
               "healthy" if h else "not_recorded"] += 1
        if a.get("next_renewal") and today <= a["next_renewal"] <= in90:
            renewals.append({k: a.get(k) for k in ("id", "name", "next_renewal", "owner", "won_amount", "health_status")})
    return {"counts": dict(health), "renewals_90d": sorted(renewals, key=lambda r: r["next_renewal"])[:20]}


@router.get("/home")
async def get_home(user: dict = Depends(get_current_admin), persona: Optional[Literal["rep", "manager", "leader"]] = None, period: Optional[str] = None,
                   pipeline: Optional[str] = None, exclude_partner: bool = False):
    """The CRM home for a persona: rep "My day", manager "Team", leadership "Overview"."""
    import crm_view
    return await crm_view.cached(user, 'home', {'persona': persona, 'period': period, 'pipeline': pipeline, 'exclude_partner': exclude_partner}, lambda: home(user, persona, period, pipeline, exclude_partner))


# --- Forecast ---------------------------------------------------------------------------------------------------------------------

class CallIn(BaseModel):
    owner: str = Field(min_length=1, max_length=120)
    period: str = Field(pattern=r"^\d{4}-Q[1-4]$")
    amount: Optional[float] = Field(default=None, ge=0, le=1e11)
    note: Optional[str] = Field(default=None, max_length=300)


@router.get("/forecast")
async def get_forecast(user: dict = Depends(get_current_admin), period: Optional[str] = None, pipeline: Optional[str] = None, owner: Optional[str] = None,
                       family: Optional[str] = None, include_overdue: bool = False, exclude_partner: bool = False):
    import crm_view
    return await crm_view.cached(user, 'forecast', {'period': period, 'pipeline': pipeline, 'owner': owner, 'family': family, 'include_overdue': include_overdue, 'exclude_partner': exclude_partner}, lambda: _get_forecast_compute(user=user, period=period, pipeline=pipeline, owner=owner, family=family, include_overdue=include_overdue, exclude_partner=exclude_partner))


async def _get_forecast_compute(user: dict = Depends(get_current_admin), period: Optional[str] = None, pipeline: Optional[str] = None, owner: Optional[str] = None,
                       family: Optional[str] = None, include_overdue: bool = False, exclude_partner: bool = False):
    """Commit, best case, weighted and left to target for a period: by month, by rep (with the manager's call) and by
    product line (line values), plus how the forecast moved week by week."""
    raw, sc = await scoped(user, None, pipeline=pipeline, owner=owner, exclude_partner=exclude_partner)
    opts = mx.Options(include_legacy=False, include_overdue=include_overdue)
    ph = await _placeholders()
    deals, excl = mx.clean(raw, opts, ph)
    if family:
        deals = mx.apply(deals, {"family": [family]})
    s, e, label = resolve_period(period)
    names = _named_owners(sc, owner, None)
    q_by, q_total = await quotas(s, e, names)
    open_in = [d for d in mx.open_deals(deals, opts) if mx.in_period(d, "close_date", s, e)]
    won_p = mx.won_in(deals, s, e)
    won = mx.total(won_p)
    fc = mx.forecast_split(open_in)
    cards = {"won": won, **fc, "weighted": mx.total(open_in, "weighted_amount"), "quota": q_total or None,
             "left_to_target": round(max(q_total - won, 0), 2) if q_total else None,
             "gap_after_commit": round(max(q_total - won - fc["commit"], 0), 2) if q_total else None}
    by_month = []
    for m in _months(s, e):
        ms, me_ = mx.quarter_bounds(m)
        mo = [d for d in open_in if mx.in_period(d, "close_date", ms, me_)]
        f = mx.forecast_split(mo)
        by_month.append({"month": m, "won": mx.total(mx.won_in(deals, ms, me_)), **{k: f[k] for k in ("commit", "best_case", "pipeline")},
                         "weighted": mx.total(mo, "weighted_amount"), "target": (await quotas(ms, me_, names))[1] or None})
    period_key = label if re.fullmatch(r"\d{4}-Q[1-4]", label) else cm.quarter_of(s)
    calls = {c["owner"]: c async for c in _db().crm_forecast_calls.find({"period": period_key}, {"_id": 0})}
    by_rep = []
    for name in sorted({d.get("owner") for d in deals if d.get("owner")} | set(q_by)):
        mine = [d for d in open_in if cm.name_key(d.get("owner")) == cm.name_key(name)]
        w = mx.total([d for d in won_p if cm.name_key(d.get("owner")) == cm.name_key(name)])
        if not mine and not w and not q_by.get(name):
            continue
        f = mx.forecast_split(mine)
        call = calls.get(name)
        by_rep.append({"owner": name, "quota": q_by.get(name), "won": w, **{k: f[k] for k in ("commit", "best_case", "pipeline")},
                       "weighted": mx.total(mine, "weighted_amount"), "attainment": round(w / q_by[name], 4) if q_by.get(name) else None,
                       "call": (call or {}).get("amount"), "call_note": (call or {}).get("note"), "call_by": (call or {}).get("by")})
    by_rep.sort(key=lambda r: -(r["won"] + r["weighted"]))
    fam: Dict[str, dict] = defaultdict(lambda: {"won": 0.0, "commit": 0.0, "best_case": 0.0, "pipeline": 0.0, "weighted": 0.0})
    for d in open_in:
        cat = d.get("forecast_category") if d.get("forecast_category") in ("commit", "best_case", "pipeline") else "pipeline" \
            if d.get("forecast_category") != "omitted" else None
        for k, part in mx.line_parts(d, "family"):
            if cat:
                fam[k][cat] += part.get("amount") or 0
            fam[k]["weighted"] += part.get("weighted_amount") or 0
    for d in won_p:
        for k, part in mx.line_parts(d, "family"):
            fam[k]["won"] += part.get("amount") or 0
    by_family = sorted(({"family": k, **{kk: round(vv, 2) for kk, vv in v.items()}} for k, v in fam.items()), key=lambda r: -r["weighted"])
    snaps = await _db().crm_forecast_snapshots.find({"period": period_key}, {"_id": 0}).sort("week", 1).to_list(60)
    keep = {cm.name_key(n) for n in names} if names is not None else None
    series = []
    for sn in snaps[-13:]:
        rows = sn.get("by_owner") or []
        if keep is not None:
            rows = [r for r in rows if cm.name_key(r.get("owner")) in keep]
            point = {k: round(sum(r.get(k) or 0 for r in rows), 2) for k in ("won", "commit", "best_case", "weighted")}
        else:
            point = {k: sn.get(k) for k in ("won", "commit", "best_case", "weighted")}
        series.append({"week": sn["week"], **point})
    return {"period": {"key": period_key, "label": label, "start": s, "end": e}, "scope": sc["scope"], "cards": cards, "by_month": by_month,
            "by_rep": by_rep, "by_family": by_family, "snapshots": series, "quality": mx.quality(deals, excl, ph, opts)}


@router.put("/forecast/call", dependencies=[can_work])
async def put_forecast_call(body: CallIn, user: dict = Depends(get_current_admin)):
    """A manager's forecast call for a rep and quarter (the override is recorded with who made it; amount null clears)."""
    import crm
    sc = await crm.scope_for(user)
    if user.get("role") != "admin" and (sc["scope"] == "own" or (sc["scope"] == "team" and cm.name_key(body.owner) not in {cm.name_key(n) for n in sc["owners"]})):
        raise HTTPException(status_code=403, detail="Only the rep's manager or an admin can set the forecast call")
    db = _db()
    old = await db.crm_forecast_calls.find_one({"period": body.period, "owner": body.owner}, {"_id": 0})
    if body.amount is None:
        await db.crm_forecast_calls.delete_one({"period": body.period, "owner": body.owner})
        return {"owner": body.owner, "period": body.period, "amount": None}
    hist = ((old or {}).get("history") or [])[-19:] + ([{k: old.get(k) for k in ("amount", "by", "at", "note") if old.get(k) is not None}] if old else [])
    doc = {"period": body.period, "owner": body.owner, "amount": body.amount, "by": user.get("email"), "at": now_iso(), **({"note": body.note} if body.note else {}),
           **({"history": hist} if hist else {})}
    await db.crm_forecast_calls.replace_one({"period": body.period, "owner": body.owner}, doc, upsert=True)
    return doc


async def forecast_snapshot(today: Optional[str] = None) -> Optional[dict]:
    """Once a week: the quarter's forecast (won, commit, best case, weighted) in total and per rep, so the forecast
    page can show how the call moved."""
    import crm
    today = today or _today()
    t = date.fromisoformat(today)
    week = f"{t.isocalendar()[0]}-W{t.isocalendar()[1]:02d}"
    period = cm.quarter_of(today)
    key = f"{period}:{week}"
    if await _db().crm_forecast_snapshots.find_one({"key": key}, {"_id": 1}):
        return None
    deals, _ = mx.clean(await crm._deals_all(), TREND)
    s, e = mx.quarter_bounds(period)
    open_in = [d for d in mx.open_deals(deals) if mx.in_period(d, "close_date", s, e)]
    won_p = mx.won_in(deals, s, e)
    by: Dict[str, dict] = defaultdict(lambda: {"won": 0.0, "commit": 0.0, "best_case": 0.0, "weighted": 0.0})
    for d in open_in:
        r = by[d.get("owner") or "Not recorded"]
        if d.get("forecast_category") in ("commit", "best_case"):
            r[d["forecast_category"]] += d.get("amount") or 0
        r["weighted"] += d.get("weighted_amount") or 0
    for d in won_p:
        by[d.get("owner") or "Not recorded"]["won"] += d.get("amount") or 0
    fc = mx.forecast_split(open_in)
    doc = {"key": key, "week": week, "period": period, "at": now_iso(), "won": mx.total(won_p), "commit": fc["commit"], "best_case": fc["best_case"],
           "pipeline": fc["pipeline"], "weighted": mx.total(open_in, "weighted_amount"),
           "by_owner": [{"owner": k, **{kk: round(vv, 2) for kk, vv in v.items() if vv}} for k, v in sorted(by.items())]}
    await _db().crm_forecast_snapshots.update_one({"key": key}, {"$setOnInsert": doc}, upsert=True)
    return {"week": week, "period": period}


# --- Board --------------------------------------------------------------------------------------------------------------------------

@router.get("/board")
async def get_board(user: dict = Depends(get_current_admin), pipeline: str = "commercial", owner: Optional[str] = None, family: Optional[str] = None,
                    q: Optional[str] = None, closed_days: int = Query(30, ge=0, le=365), per_stage: int = Query(50, ge=1, le=300)):
    import crm_view
    return await crm_view.cached(user, 'board', {'pipeline': pipeline, 'owner': owner, 'family': family, 'q': q, 'closed_days': closed_days, 'per_stage': per_stage}, lambda: _get_board_compute(user=user, pipeline=pipeline, owner=owner, family=family, q=q, closed_days=closed_days, per_stage=per_stage))


async def _get_board_compute(user: dict = Depends(get_current_admin), pipeline: str = "commercial", owner: Optional[str] = None, family: Optional[str] = None,
                    q: Optional[str] = None, closed_days: int = Query(30, ge=0, le=365), per_stage: int = Query(50, ge=1, le=300)):
    """The pipeline board: one column per open stage of the pipeline (amount, weighted, count and the deal cards), plus
    deals won and lost in the last `closed_days` days."""
    import crm
    pl = await _pipeline(pipeline)
    if not pl:
        raise HTTPException(status_code=404, detail="Pipeline not found")
    raw, sc = await scoped(user, None, pipeline=pipeline, owner=owner)
    ph = await _placeholders()
    deals, excl = mx.clean(raw, mx.Options(), ph)
    if family:
        deals = mx.apply(deals, {"family": [family]})
    if q:
        deals = crm.apply_filters(deals, crm.Filters(q=q))
    since = (date.fromisoformat(_today()) - timedelta(days=closed_days)).isoformat()
    sig = await _signals_by_deal([d["id"] for d in deals if d.get("stage_group") == "open"])
    cols = []
    stages = sorted(pl.get("stages") or [], key=lambda s: (s.get("group") != "open", s.get("order") or 0))
    for st in stages:
        if st.get("group") == "open":
            ds = [d for d in deals if d.get("stage_group") == "open" and d.get("stage") == st["key"]]
        elif st.get("group") in ("won", "lost"):
            ds = [d for d in deals if d.get("stage_group") == st["group"] and (mx.closed_on(d) or "") >= since]
        else:
            continue
        ds.sort(key=lambda d: -(d.get("amount") or 0))
        cols.append({"key": st["key"], "label": st.get("label"), "group": st.get("group"), "pct": st.get("pct"), "count": len(ds), "amount": mx.total(ds),
                     "weighted": mx.total(ds, "weighted_amount"), "deals": [deal_card(d, sig) for d in ds[:per_stage]]})
    stalled = [d for d in deals if d.get("stage_group") == "open" and d.get("stage") == "stalled"]
    if stalled:  # old imports: "stalled" was a stage; shown so nothing is hidden
        cols.insert(0, {"key": "stalled", "label": "Stalled (old stage)", "group": "open", "count": len(stalled), "amount": mx.total(stalled),
                        "weighted": mx.total(stalled, "weighted_amount"), "deals": [deal_card(d, sig) for d in stalled[:per_stage]]})
    owners = sorted({d.get("owner") for d in deals if d.get("owner")})
    return {"pipeline": {k: pl.get(k) for k in ("key", "name", "require_lines_from", "open_cap")}, "columns": cols, "owners": owners, "scope": sc["scope"],
            "totals": {"open": mx.total(mx.open_deals(deals, mx.Options(include_overdue=True))),
                       "weighted": mx.total(mx.open_deals(deals, mx.Options(include_overdue=True)), "weighted_amount")},
            "quality": mx.quality(deals, excl, ph, mx.Options(include_overdue=True))}


# --- Search ---------------------------------------------------------------------------------------------------------------------------

@router.get("/search")
async def search(user: dict = Depends(get_current_admin), q: str = Query(min_length=2, max_length=100),
                 types: str = "deal,account,company,contact", limit: int = Query(8, ge=1, le=50)):
    """One box for deals, accounts, companies and contacts, only the ones you can see. Used for duplicate warnings."""
    import crm
    import crm_links
    sc = await crm.scope_for(user)
    want = {t.strip() for t in types.split(",") if t.strip()}
    rx = {"$regex": re.escape(q.strip()), "$options": "i"}
    db = _db()
    out: dict = {"q": q}
    deals = await crm.deals_for(user)
    if "deal" in want:
        ql = q.strip().lower()
        hits = [d for d in deals if ql in (d.get("name") or "").lower() or ql in (d.get("company_name") or "").lower()]
        hits.sort(key=lambda d: (not (d.get("name") or "").lower().startswith(ql), d.get("stage_group") != "open", -(d.get("amount") or 0)))
        out["deals"] = [{k: d.get(k) for k in ("id", "name", "company_name", "company_id", "owner", "amount", "stage_label", "stage_group", "close_date")}
                        for d in hits[:limit]]
    live = {"merged_into": {"$exists": False}, "in_source": {"$ne": False}}
    visible_acc = None if sc["scope"] == "all" else {d.get("company_id") for d in deals if d.get("company_id")}
    owners = sc["owners"] or ["-"]
    acc_scope = {} if visible_acc is None else {"$or": [{"owner": {"$in": owners}}, {"id": {"$in": sorted(visible_acc)}}]}
    if "account" in want:
        accq = {**live, "$and": [{"$or": [{"name": rx}, {"domain": rx}, {"aliases": rx}]}] + ([acc_scope] if acc_scope else [])}
        out["accounts"] = await db.crm_companies.find(accq, {"_id": 0, "id": 1, "name": 1, "domain": 1, "country": 1, "owner": 1, "organization_id": 1,
                                                             "placeholder": 1, "open_amount": 1, "is_customer": 1}) \
            .sort([("open_amount", -1), ("deal_count", -1)]).to_list(limit)
    if "company" in want:
        orgs = await db.crm_organizations.find({"merged_into": {"$exists": False}, "suggested": {"$ne": True}, "name": rx},
                                               {"_id": 0, "id": 1, "name": 1, "domain": 1}).to_list(limit * 4)
        if sc["scope"] != "all":
            orgs = [o for o in orgs if await crm_links.org_visible(o, user, sc)]
        out["companies"] = orgs[:limit]
    if "contact" in want:
        cq: dict = {"merged_into": {"$exists": False}, "deleted": {"$ne": True}, "$or": [{"name": rx}, {"email": rx}]}
        if sc["scope"] != "all":
            deal_contacts = sorted({c for d in deals for c in d.get("contact_ids") or []})
            cq = {"$and": [cq, {"$or": [{"owner": {"$in": owners}}, {"company_id": {"$in": sorted(visible_acc or [])}}, {"id": {"$in": deal_contacts}}]}]}
        out["contacts"] = await db.crm_contacts.find(cq, {"_id": 0, "id": 1, "name": 1, "email": 1, "title": 1, "company_id": 1, "company_name": 1,
                                                          "owner": 1}).sort("last_activity", -1).to_list(limit)
    out["total"] = sum(len(v) for k, v in out.items() if isinstance(v, list))
    return out


# --- The generic query (Compare, report builder) -------------------------------------------------------------------------------------

async def run_query(user: dict, q: mx.QueryIn) -> dict:
    import crm
    deals = await crm.deals_for(user)
    inp = await crm.metric_inputs(user)
    wanted = set(q.measures)
    if "coverage" in wanted:
        sc = await crm.scope_for(user)
        s, e = mx.resolve_range(q.date_range) if q.date_range else resolve_period("this_quarter")[:2]
        inp.quota_by_owner, inp.quota_total = await quotas(s, e, _owners(sc, None))
    try:
        return await mx.run_query(deals, q, inp)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/query")
async def post_query(body: mx.QueryIn, user: dict = Depends(get_current_admin)):
    """The one generic query: measures by a grouping (and split), filters, a date basis and range, and up to three
    comparison panes. Allow-listed fields only; scoped to what you can see; every pane carries its quality block."""
    return await run_query(user, body)


def _csv(table: List[list]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    for row in table:
        w.writerow(["'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v for v in row])  # no formula injection
    return buf.getvalue()


@router.post("/query/csv", dependencies=[Depends(perf.heavy_slot)])
async def post_query_csv(body: mx.QueryIn, user: dict = Depends(get_current_admin)):
    res = await run_query(user, body)
    return Response(_csv(mx.query_csv(res)), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=markhub-report.csv"})


@router.get("/reports/{report_id}/run", dependencies=[Depends(perf.heavy_slot)])
async def run_report(report_id: str, user: dict = Depends(get_current_admin), format: Literal["json", "csv"] = "json"):
    """Run a saved report (its stored query payload) for the person asking: their scope applies, not the author's."""
    r = await _db().crm_reports.find_one({"id": report_id, "$or": [{"owner_id": user["id"]}, {"shared": True}]}, {"_id": 0})
    if not r or not (r.get("query") or (r.get("config") or {}).get("query")):
        raise HTTPException(status_code=404, detail="Report not found or it has no query")
    try:
        q = mx.QueryIn(**(r.get("query") or r["config"]["query"]))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"The saved query is no longer valid: {exc.errors()[0].get('msg')}")
    res = await run_query(user, q)
    if format == "csv":
        return Response(_csv(mx.query_csv(res)), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=markhub-report.csv"})
    return {"report": {k: r.get(k) for k in ("id", "name", "description", "shared", "owner_name")}, **res}


# --- Data health ------------------------------------------------------------------------------------------------------------------------

@router.get("/data-health")
async def data_health(user: dict = Depends(get_current_admin)):
    import crm_view
    return await crm_view.cached(user, 'data_health', {}, lambda: _data_health_compute(user=user))


async def _data_health_compute(user: dict = Depends(get_current_admin)):
    """Completeness and link quality of the deals you can see, each figure with the queue that fixes it."""
    import crm
    raw = await crm.deals_for(user)
    ph = await crm.placeholders()
    deals, excl = mx.clean(raw, mx.Options(), ph)
    n = len(deals) or 1
    ids = [d["id"] for d in deals]
    db = _db()
    suggested = 0
    for i in range(0, len(ids), 5000):
        suggested += await db.crm_links.count_documents({"status": "suggested", "from.id": {"$in": ids[i:i + 5000]}})
    names = Counter((cm.name_key(d.get("name")), d.get("created_date")) for d in deals if d.get("name"))
    possible_dupes = sum(c for c in names.values() if c > 1)

    def item(key: str, label: str, value: int, good: bool, fix: Optional[Tuple[str, str]] = None) -> dict:
        return {"key": key, "label": label, "value": value, "total": len(deals), "pct": round(value / n, 4), "good": good,
                **({"fix": {"label": fix[0], "link": fix[1]}} if fix else {})}
    on_account = sum(1 for d in deals if d.get("company_id") and d["company_id"] not in ph)
    with_contact = sum(1 for d in deals if d.get("contact_ids"))
    confirmed_lines = sum(1 for d in deals if d.get("lines") and not mx.unconfirmed(d))
    items = [
        item("confirmed_account", "Deals with a confirmed account", on_account, True, ("Needs linking", "/admin/crm/data?queue=links")),
        item("with_contact", "Deals with a contact", with_contact, True, ("Link people to deals", "/admin/crm/data?queue=links&kind=deal_contact")),
        item("confirmed_lines", "Deals with confirmed product lines", confirmed_lines, True, ("Needs product lines", "/admin/crm/data?queue=products")),
        item("currency_assumed", "Amounts with no currency (counted as USD)", sum(1 for d in deals if mx.assumed_usd(d)), False,
             ("Deals with an assumed currency", "/admin/crm/pipeline?quality=currency_assumed")),
        item("ambiguous_links", "Deals on an unconfirmed account", sum(1 for d in deals if d.get("company_id") in ph), False,
             ("Needs linking", "/admin/crm/data?queue=links")),
        item("suggested_links", "Link suggestions waiting", suggested, False, ("Needs linking", "/admin/crm/data?queue=links")),
        item("duplicates", "Deals sharing a name and created date", possible_dupes, False, ("Possible duplicates", "/admin/crm/pipeline?dupes=1")),
        item("inactive_owner", "Deals whose owner is no longer active", sum(1 for d in deals if not d.get("owner_active", True)), False,
             ("Reassign owners", "/admin/crm/pipeline?owner_active=false")),
        item("no_stage", "Deals with no stage", excl.get("no_stage", 0), False, ("Set a stage", "/admin/crm/pipeline?stage_group=review")),
        item("deal_type_check", "Deals with a hand-typed deal type", sum(1 for d in deals if d.get("deal_type_check")), False,
             ("Check deal types", "/admin/crm/pipeline?deal_type=Other")),
    ]
    return {"items": items, "deals": len(deals), "quality": mx.quality(deals, excl, ph), "as_of": now_iso()}


# --- Executive Home card --------------------------------------------------------------------------------------------------------------

async def home_card(user: dict) -> Optional[dict]:
    """A small CRM card for MarkHub Home: quota pace and the numbers that matter for this person."""
    try:
        p = await pace_for(user, None, "this_quarter")
    except Exception:  # noqa: BLE001
        logger.exception("CRM home card failed")
        return None
    return {"pace": p["pace"], "quality": {k: p["quality"][k] for k in ("included", "excluded_total")}}
