"""MarkHub CRM: the one place every KPI is computed.

Every number the CRM shows (home, forecast, analytics, compare, reports, Sol's tools) comes from these functions, so
the same deal is counted the same way everywhere. The rules:

  * each deal counts once (by Digiprise id when it has one, else its MarkHub id); deals without a stage are held out;
  * won or lost in a period goes by `closed_on` (the actual close date, else the date it entered won/lost, else its
    stage date), never a date in the future;
  * open pipeline leaves out deals whose close date has passed unless the reader includes them (they are counted as
    overdue instead);
  * amounts are the deal's USD line values when it has lines, else its converted amount; an amount whose currency was
    blank is counted as USD and flagged (`assumed_usd`);
  * win rate = won / (won + lost), by count and by value; "closed - no opportunity" is shown on its own;
  * by product or product line a deal counts once in each line, with that line's value; deals without lines are
    "Unassigned", never split evenly;
  * Partner pursuits can be left out with one switch; legacy deals (created before the cut-off) are left out of trend
    KPIs but kept in history.

Every result carries a `quality` block: {included, excluded: {reason: count}, assumed_usd, unconfirmed_lines,
ambiguous_links}, which the UI shows as "based on N deals, M excluded".

The generic query (`run_query`) takes an allow-listed payload (measures, group_by, split_by, filters, date_basis,
date_range, compare panes); nothing from the client reaches Mongo.
"""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Literal, Optional, Tuple, Union

from pydantic import BaseModel, Field, field_validator

import crm_model as cm


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# --- Labels ----------------------------------------------------------------------------------------------------------

MEASURES = {
    "won_amount": "Won revenue", "won_count": "Deals won", "open_amount": "Open pipeline", "open_count": "Open deals", "weighted_amount": "Weighted pipeline",
    "amount": "Total amount", "count": "Deals", "lost_amount": "Lost amount", "lost_count": "Deals lost", "no_opp_count": "Closed – no opportunity",
    "win_rate": "Win rate", "avg_won": "Average won deal", "avg_days_to_close": "Average days to close", "arr": "Annual recurring revenue (won)",
}
MONEY_MEASURES = {"won_amount", "open_amount", "weighted_amount", "amount", "lost_amount", "avg_won", "arr"}
GROUPS = {"owner": "Sales rep", "product": "Product", "family": "Product family", "region": "Region", "country": "Country", "deal_type": "Deal type",
          "stage_label": "Stage", "stage_group": "Outcome", "pipeline": "Pipeline", "source": "Deal source", "team": "Sales team", "license_type": "Licence type",
          "deployment": "Deployment", "forecast_category": "Forecast category", "company_name": "Company", "month": "Month", "quarter": "Quarter",
          "year": "Year", "none": "Total"}
DATE_BASES = {"closed_on": "Closed in", "created_date": "Created in", "close_date": "Expected to close in", "entered_stage_date": "Entered stage in"}

# The query's measures, as the Compare workspace names them, and where each one comes from.
QUERY_MEASURES = {
    "count": ("count", "Deals"), "amount": ("amount", "Amount"), "weighted": ("weighted_amount", "Weighted"), "open": ("open_amount", "Open pipeline"),
    "open_count": ("open_count", "Open deals"), "won": ("won_amount", "Won"), "won_count": ("won_count", "Deals won"), "lost": ("lost_amount", "Lost"),
    "lost_count": ("lost_count", "Deals lost"), "no_opp_count": ("no_opp_count", "Closed – no opportunity"), "win_rate": ("win_rate", "Win rate (count)"),
    "win_rate_value": ("win_rate_value", "Win rate (value)"), "avg_deal": ("avg_won", "Average won deal"),
    "cycle_days": ("avg_days_to_close", "Average days to close"), "arr": ("arr", "Annual recurring revenue (won)"),
    "overdue": ("overdue_amount", "Overdue (close date passed)"), "pipeline_created": ("pipeline_created", "Pipeline created"),
    "slipped": ("slipped_amount", "Slipped (close date pushed out)"), "slipped_count": ("slipped_count", "Deals slipped"),
    "conversion": ("conversion", "Conversion between stages"), "coverage": ("coverage", "Coverage (open ÷ quota left)"),
}
RATE_MEASURES = {"win_rate", "win_rate_value", "conversion", "coverage"}
EXCLUDE_REASONS = {"duplicate": "Counted once (same Digiprise deal)", "no_stage": "No stage recorded", "legacy": "Created before the legacy cut-off",
                   "partner_pursuits": "Partner pursuits left out", "overdue": "Open with a close date in the past (left out of open pipeline)",
                   "unconfirmed": "Not confirmed (account or product lines)"}


# --- Per deal ----------------------------------------------------------------------------------------------------------

def closed_on(d: dict, today: Optional[str] = None) -> Optional[str]:
    """The day a won/lost/no-opp deal closed: the actual close date, else the date it entered that stage, never later
    than today."""
    if d.get("stage_group") not in ("won", "lost", "no_opp"):
        return None
    today = today or _today()
    v = d.get("closed_on") or d.get("entered_stage_date")
    if v and v > today:
        st = d.get("entered_stage_date")
        v = st if st and st <= today else today
    return v


def amount(d: dict) -> float:
    return float(d.get("amount") or 0)


def assumed_usd(d: dict) -> bool:
    return bool(d.get("currency_assumed") and not d.get("lines"))


def unconfirmed(d: dict) -> bool:
    return any(not x.get("confirmed") for x in d.get("lines") or [])


def key_of(d: dict) -> str:
    return f"x:{d['external_id']}" if d.get("external_id") else d["id"]


# --- Which deals count --------------------------------------------------------------------------------------------------

class Options(BaseModel):
    include_legacy: bool = True        # history views keep them; trend KPIs pass False
    include_overdue: bool = False      # open pipeline with past close dates
    exclude_partner: bool = False      # leave the Partner pursuits pipeline out
    confirmed_only: bool = False       # only deals with a confirmed account and confirmed product lines


def clean(deals: Iterable[dict], opts: Optional[Options] = None, placeholders: Optional[set] = None) -> Tuple[List[dict], Counter]:
    """The deals a KPI may count, and why the others were left out."""
    opts = opts or Options()
    placeholders = placeholders or set()
    seen: set = set()
    out: List[dict] = []
    excluded: Counter = Counter()
    for d in deals:
        k = key_of(d)
        if k in seen:
            excluded["duplicate"] += 1
            continue
        seen.add(k)
        if d.get("stage_group") == "review":
            excluded["no_stage"] += 1
            continue
        if not opts.include_legacy and d.get("legacy"):
            excluded["legacy"] += 1
            continue
        if opts.exclude_partner and (d.get("pipeline_key") == "partner_pursuits"):
            excluded["partner_pursuits"] += 1
            continue
        if opts.confirmed_only and (not d.get("company_id") or d.get("company_id") in placeholders or unconfirmed(d)):
            excluded["unconfirmed"] += 1
            continue
        out.append(d)
    return out, excluded


def quality(included: List[dict], excluded: Optional[Counter] = None, placeholders: Optional[set] = None, opts: Optional[Options] = None) -> dict:
    """The "based on N deals, M excluded" note, with the reasons and what in the counted deals is uncertain."""
    excluded = Counter(excluded or {})
    opts = opts or Options()
    placeholders = placeholders or set()
    if not opts.include_overdue:
        n = sum(1 for d in included if d.get("stage_group") == "open" and d.get("overdue"))
        if n:
            excluded["overdue"] += n
    return {"included": len(included), "excluded": {k: v for k, v in excluded.items() if v},
            "excluded_total": sum(v for k, v in excluded.items() if k != "overdue"),
            "assumed_usd": sum(1 for d in included if assumed_usd(d)),
            "unconfirmed_lines": sum(1 for d in included if unconfirmed(d)),
            "ambiguous_links": sum(1 for d in included if not d.get("company_id") or d.get("company_id") in placeholders),
            "reasons": {k: EXCLUDE_REASONS.get(k, k) for k in excluded if excluded[k]}}


def merge_quality(*blocks: dict) -> dict:
    out = {"included": 0, "excluded": Counter(), "excluded_total": 0, "assumed_usd": 0, "unconfirmed_lines": 0, "ambiguous_links": 0, "reasons": {}}
    for b in blocks:
        if not b:
            continue
        for k in ("included", "excluded_total", "assumed_usd", "unconfirmed_lines", "ambiguous_links"):
            out[k] = max(out[k], b.get(k) or 0)
        out["excluded"].update({k: 0 for k in b.get("excluded") or {}})
        for k, v in (b.get("excluded") or {}).items():
            out["excluded"][k] = max(out["excluded"][k], v)
        out["reasons"].update(b.get("reasons") or {})
    out["excluded"] = dict(out["excluded"])
    return out


# --- Measures --------------------------------------------------------------------------------------------------------------

def measure(deals: List[Tuple[dict, float]], opts: Optional[Options] = None) -> dict:
    """All measures for a set of (deal, share) pairs. Open pipeline leaves out deals past their close date unless
    `opts.include_overdue` (they show as overdue_amount)."""
    opts = opts or Options()
    m = Counter()
    days = []
    for d, w in deals:
        amt = (d.get("amount") or 0) * w
        g = d.get("stage_group")
        m["count"] += w
        m["amount"] += amt
        if g == "won":
            m["won_count"] += w
            m["won_amount"] += amt
            m["arr"] += (d.get("arr") or 0) * w
            if d.get("days_to_close") is not None:
                days.append(d["days_to_close"])
        elif g == "lost":
            m["lost_count"] += w
            m["lost_amount"] += amt
        elif g == "no_opp":
            m["no_opp_count"] += w
            m["no_opp_amount"] += amt
        elif g == "open":
            if d.get("overdue") and not opts.include_overdue:
                m["overdue_count"] += w
                m["overdue_amount"] += amt
            else:
                m["open_count"] += w
                m["open_amount"] += amt
                m["weighted_amount"] += (d.get("weighted_amount") or 0) * w
        if d.get("amount") is None:
            m["missing_amount"] += w
        if assumed_usd(d):
            m["assumed_usd"] += w
    out = {k: round(v, 2) for k, v in m.items()}
    decided = m["won_count"] + m["lost_count"]
    decided_value = m["won_amount"] + m["lost_amount"]
    out["win_rate"] = round(m["won_count"] / decided, 4) if decided else None
    out["win_rate_value"] = round(m["won_amount"] / decided_value, 4) if decided_value else None
    out["avg_won"] = round(m["won_amount"] / m["won_count"], 2) if m["won_count"] else None
    out["avg_days_to_close"] = round(sum(days) / len(days), 1) if days else None
    for k in MEASURES:
        out.setdefault(k, 0)
    return out


def _period_key(d: Optional[str], group: str) -> Optional[str]:
    if not d:
        return None
    return d[:7] if group == "month" else cm.quarter_of(d) if group == "quarter" else d[:4]


def basis_value(d: dict, basis: str) -> Optional[str]:
    return closed_on(d) if basis == "closed_on" else d.get(basis)


def _group_values(d: dict, group: str, basis: str) -> List[Tuple[str, float]]:
    if group == "none":
        return [("Total", 1.0)]
    if group in ("month", "quarter", "year"):
        k = _period_key(basis_value(d, basis), group)
        return [(k or "No date", 1.0)]
    if group in ("product", "family"):
        return [(k, 1.0) for k, _ in line_parts(d, group)]
    if group == "pipeline":
        return [(str(d.get("pipeline_key") or d.get("pipeline") or "Not recorded"), 1.0)]
    if group == "source":  # the lead source (a record's own `source` is how it reached MarkHub)
        return [(str(d.get("lead_source") or "Not recorded"), 1.0)]
    return [(str(d.get(group) or "Not recorded"), 1.0)]


def line_parts(d: dict, group: str) -> List[Tuple[str, dict]]:
    """A deal cut into its product lines, each part carrying that line's value and weighted value (never an even split).
    A deal without lines is one part, "Unassigned"."""
    lines = d.get("lines") or []
    if not lines:
        return [("Unassigned", d)]
    amt = d.get("amount") or 0
    weights = {w.get("line_id"): w.get("weighted") for w in (d.get("weighting") or {}).get("lines") or []}
    parts: Dict[str, dict] = {}
    for x in lines:
        k = (x.get("family") or "Other") if group == "family" else (x.get("product") or "Other")
        share = ((x.get("value_usd") or 0) / amt) if amt else 1 / len(lines)
        p = parts.get(k)
        if not p:
            parts[k] = {**d, "amount": x.get("value_usd") or 0, "weighted_amount": weights.get(x.get("id")) or 0, "arr": (d.get("arr") or 0) * share}
        else:
            p["amount"] += x.get("value_usd") or 0
            p["weighted_amount"] += weights.get(x.get("id")) or 0
            p["arr"] += (d.get("arr") or 0) * share
    return list(parts.items())


def in_period(d: dict, basis: str, start: Optional[str], end: Optional[str]) -> bool:
    if not (start or end):
        return True
    v = basis_value(d, basis)
    if not v:
        return False
    return (not start or v >= start) and (not end or v <= end)


def parts(d: dict, group: str, basis: str) -> List[Tuple[str, dict]]:
    if group in ("product", "family"):
        return line_parts(d, group)
    return [(k, d) for k, _ in _group_values(d, group, basis)]


def buckets(deals: List[dict], group: str, basis: str, split: Optional[str] = None) -> Dict[Any, List[Tuple[dict, float]]]:
    out: Dict[Any, List[Tuple[dict, float]]] = defaultdict(list)
    for d in deals:
        for k, part in parts(d, group, basis):
            if split and split != "none":
                for k2, part2 in parts(part, split, basis):
                    out[(k, k2)].append((part2, 1.0))
            else:
                out[k].append((part, 1.0))
    return out


def group_rows(deals: List[dict], group: str, basis: str, split: Optional[str] = None, opts: Optional[Options] = None) -> Dict[Any, dict]:
    """Measures per group (and split). By product or product line a deal counts once in each line it has, with that
    line's value."""
    return {k: measure(v, opts) for k, v in buckets(deals, group, basis, split).items()}


def shift_period(start: str, end: str, how: str) -> Tuple[str, str]:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    if how == "yoy":
        def back(x: date) -> date:
            try:
                return x.replace(year=x.year - 1)
            except ValueError:
                return x.replace(year=x.year - 1, day=28)
        return back(s).isoformat(), back(e).isoformat()
    length = (e - s).days + 1
    return (s - timedelta(days=length)).isoformat(), (s - timedelta(days=1)).isoformat()


def _q_start(t: date) -> date:
    return date(t.year, 3 * ((t.month - 1) // 3) + 1, 1)


def _add_months(t: date, n: int) -> date:
    m = t.month - 1 + n
    return date(t.year + m // 12, m % 12 + 1, 1)


def preset_period(preset: str, today: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    t = date.fromisoformat(today or _today())
    q0 = _q_start(t)
    if preset == "this_quarter":
        return q0.isoformat(), (_add_months(q0, 3) - timedelta(days=1)).isoformat()
    if preset == "last_quarter":
        e = q0 - timedelta(days=1)
        return _q_start(e).isoformat(), e.isoformat()
    if preset == "next_quarter":
        s = _add_months(q0, 3)
        return s.isoformat(), (_add_months(s, 3) - timedelta(days=1)).isoformat()
    if preset == "this_half":
        h0 = date(t.year, 1 if t.month <= 6 else 7, 1)
        return h0.isoformat(), (_add_months(h0, 6) - timedelta(days=1)).isoformat()
    if preset == "last_half":
        h0 = date(t.year, 1 if t.month <= 6 else 7, 1)
        s = _add_months(h0, -6)
        return s.isoformat(), (h0 - timedelta(days=1)).isoformat()
    if preset == "this_year":
        return f"{t.year}-01-01", f"{t.year}-12-31"
    if preset == "last_year":
        return f"{t.year - 1}-01-01", f"{t.year - 1}-12-31"
    if preset == "ytd":
        return f"{t.year}-01-01", t.isoformat()
    if preset == "last_12_months":
        return (t - timedelta(days=365)).isoformat(), t.isoformat()
    if preset == "last_30_days":
        return (t - timedelta(days=30)).isoformat(), t.isoformat()
    if preset == "last_90_days":
        return (t - timedelta(days=90)).isoformat(), t.isoformat()
    if preset == "this_month":
        return t.replace(day=1).isoformat(), t.isoformat()
    if preset == "this_month_full":
        return t.replace(day=1).isoformat(), (_add_months(t, 1) - timedelta(days=1)).isoformat()
    if preset == "last_month":
        e = t.replace(day=1) - timedelta(days=1)
        return e.replace(day=1).isoformat(), e.isoformat()
    return None, None


def quarter_key(day: str) -> str:
    return cm.quarter_of(day)


def quarter_bounds(period: str) -> Tuple[str, str]:
    """'2026-Q4' -> ('2026-10-01', '2026-12-31'); '2026' -> the year; '2026-11' -> the month."""
    if "-Q" in period:
        y, q = int(period[:4]), int(period[-1])
        s = date(y, 3 * (q - 1) + 1, 1)
        return s.isoformat(), (_add_months(s, 3) - timedelta(days=1)).isoformat()
    if len(period) == 7:
        s = date(int(period[:4]), int(period[5:7]), 1)
        return s.isoformat(), (_add_months(s, 1) - timedelta(days=1)).isoformat()
    return f"{period[:4]}-01-01", f"{period[:4]}-12-31"


# --- Ready-made KPIs (home, forecast, Sol) ----------------------------------------------------------------------------------

def won_in(deals: List[dict], start: Optional[str], end: Optional[str]) -> List[dict]:
    return [d for d in deals if d.get("stage_group") == "won" and in_period(d, "closed_on", start, end)]


def open_deals(deals: List[dict], opts: Optional[Options] = None) -> List[dict]:
    opts = opts or Options()
    return [d for d in deals if d.get("stage_group") == "open" and (opts.include_overdue or not d.get("overdue"))]


def total(ds: Iterable[dict], key: str = "amount") -> float:
    return round(sum(d.get(key) or 0 for d in ds), 2)


def forecast_split(open_: List[dict]) -> Dict[str, float]:
    """Open value by forecast category (deals with none count as pipeline)."""
    out = {"commit": 0.0, "best_case": 0.0, "pipeline": 0.0, "omitted": 0.0}
    for d in open_:
        out[d.get("forecast_category") if d.get("forecast_category") in out else "pipeline"] += d.get("amount") or 0
    return {k: round(v, 2) for k, v in out.items()}


def pace(won: float, quota: Optional[float], start: str, end: str, today: Optional[str] = None) -> dict:
    """Where the period stands against its quota: attainment, expected-by-now, pace and what is needed per week."""
    today = today or _today()
    s, e, t = date.fromisoformat(start), date.fromisoformat(end), date.fromisoformat(min(max(today, start), end))
    days = (e - s).days + 1
    elapsed = (t - s).days + 1
    left_days = max(0, (e - t).days)
    weeks_left = max(left_days / 7, 0)
    out = {"won": round(won, 2), "quota": quota, "period": [start, end], "days_total": days, "days_elapsed": elapsed, "days_left": left_days,
           "elapsed_pct": round(elapsed / days, 4)}
    if quota:
        expected = quota * elapsed / days
        out.update({"attainment": round(won / quota, 4), "expected_by_now": round(expected, 2), "pace": round(won / expected, 4) if expected else None,
                    "gap": round(max(quota - won, 0), 2),
                    "needed_per_week": round(max(quota - won, 0) / weeks_left, 2) if weeks_left >= 1 else round(max(quota - won, 0), 2),
                    "status": "ahead" if won >= expected else ("behind" if won < 0.8 * expected else "close")})
    else:
        out.update({"attainment": None, "expected_by_now": None, "pace": None, "gap": None, "needed_per_week": None, "status": "no_quota"})
    return out


def median(xs: List[float]) -> Optional[float]:
    return statistics.median(xs) if xs else None


# --- The generic query -----------------------------------------------------------------------------------------

FILTER_FIELDS = {"pipeline": "pipeline_key", "stage_group": "stage_group", "stage": "stage", "owner": "owner", "team": "team", "region": "region",
                 "country": "country", "family": None, "product": None, "deal_type": "deal_type", "source": "lead_source",
                 "forecast_category": "forecast_category", "company_id": "company_id", "quality": "quality", "license_type": "license_type",
                 "deployment": "deployment", "owner_active": None, "legacy": None, "amount": None, "days_in_stage": None}
RANGE_FIELDS = {"amount", "days_in_stage"}
Scalar = Union[str, float, int, bool]


class Cond(BaseModel):
    """One filter: a list of values (in), or {in|not_in: [..]}, or for numbers {gte, lte}."""
    in_: Optional[List[Scalar]] = Field(default=None, alias="in", max_length=200)
    not_in: Optional[List[Scalar]] = Field(default=None, max_length=200)
    gte: Optional[float] = None
    lte: Optional[float] = None
    model_config = {"populate_by_name": True, "extra": "forbid"}


class DateRange(BaseModel):
    preset: Optional[str] = Field(default=None, max_length=30)
    start: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    model_config = {"extra": "forbid"}


class Conversion(BaseModel):
    from_: str = Field(alias="from", max_length=40)
    to: str = Field(max_length=40)
    model_config = {"populate_by_name": True, "extra": "forbid"}


class Pane(BaseModel):
    label: Optional[str] = Field(default=None, max_length=80)
    shift: Optional[Literal["prev", "yoy"]] = None
    filters: Optional[Dict[str, Union[List[Scalar], Cond, Scalar]]] = None
    date_basis: Optional[str] = None
    date_range: Optional[DateRange] = None
    model_config = {"extra": "forbid"}


class QueryIn(BaseModel):
    measures: List[str] = Field(default_factory=lambda: ["won", "won_count"], min_length=1, max_length=12)
    group_by: str = "none"
    split_by: Optional[str] = None
    filters: Dict[str, Union[List[Scalar], Cond, Scalar]] = Field(default_factory=dict)
    date_basis: str = "closed_on"
    date_range: Optional[DateRange] = None
    compare: List[Pane] = Field(default_factory=list, max_length=3)
    conversion: Optional[Conversion] = None
    options: Options = Field(default_factory=Options)
    sort: Optional[str] = None
    limit: int = Field(default=200, ge=1, le=1000)
    label: Optional[str] = Field(default=None, max_length=80)
    model_config = {"extra": "forbid"}

    @field_validator("measures")
    @classmethod
    def _measures(cls, v):
        bad = [m for m in v if m not in QUERY_MEASURES]
        if bad:
            raise ValueError(f"Unknown measure: {', '.join(bad)}")
        return list(dict.fromkeys(v))

    @field_validator("group_by", "split_by")
    @classmethod
    def _group(cls, v):
        if v is not None and v not in GROUPS:
            raise ValueError(f"Unknown grouping: {v}")
        return v

    @field_validator("date_basis")
    @classmethod
    def _basis(cls, v):
        if v not in DATE_BASES:
            raise ValueError(f"Unknown date basis: {v}")
        return v

    @field_validator("filters")
    @classmethod
    def _filters(cls, v):
        for k, c in (v or {}).items():
            if k not in FILTER_FIELDS:
                raise ValueError(f"Unknown filter: {k}")
            if isinstance(c, Cond) and (c.gte is not None or c.lte is not None) and k not in RANGE_FIELDS:
                raise ValueError(f"{k} takes values, not a range")
            vals = c if isinstance(c, list) else (c.in_ or []) + (c.not_in or []) if isinstance(c, Cond) else [c]
            if any(isinstance(x, str) and len(x) > 200 for x in vals):
                raise ValueError("Filter values are at most 200 characters")
        return v


def _cond(c) -> Cond:
    if isinstance(c, Cond):
        return c
    if isinstance(c, list):
        return Cond(**{"in": c})
    return Cond(**{"in": [c]})


def _deal_values(d: dict, field: str) -> set:
    if field == "family":
        return set(d.get("product_families") or []) | ({"Unassigned"} if not d.get("lines") else set())
    if field == "product":
        return set((d.get("products") or []) + (d.get("line_products") or [])) or {"Not recorded"}
    if field == "pipeline":
        return {d.get("pipeline_key") or "commercial", d.get("pipeline") or "Not recorded"}
    if field == "owner_active":
        return {bool(d.get("owner_active", True))}
    if field == "legacy":
        return {bool(d.get("legacy"))}
    v = d.get(FILTER_FIELDS[field])
    return {v if v not in (None, "") else "Not recorded"}


def apply(deals: List[dict], filters: Dict[str, Any]) -> List[dict]:
    """Allow-listed filters only (QueryIn validated them)."""
    conds = [(k, _cond(c)) for k, c in (filters or {}).items()]
    out = []
    for d in deals:
        ok = True
        for k, c in conds:
            if k in RANGE_FIELDS:
                v = d.get(k)
                if (c.gte is not None and (v is None or v < c.gte)) or (c.lte is not None and (v is None or v > c.lte)):
                    ok = False
                    break
                if c.in_ is None and c.not_in is None:
                    continue
            vals = _deal_values(d, k)
            if k in ("owner_active", "legacy"):
                as_bool = lambda xs: {str(x).lower() in ("true", "1", "yes") if isinstance(x, str) else bool(x) for x in xs}  # noqa: E731
                want, bad = as_bool(c.in_ or []), as_bool(c.not_in or [])
            else:
                want, bad = set(c.in_ or []), set(c.not_in or [])
            if c.in_ is not None and not (vals & want):
                ok = False
                break
            if bad and vals & bad:
                ok = False
                break
        if ok:
            out.append(d)
    return out


def resolve_range(r: Optional[DateRange], today: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    if not r:
        return None, None
    if r.preset and r.preset not in ("custom", "all"):
        s, e = preset_period(r.preset, today)
        if s is None:
            raise ValueError(f"Unknown period: {r.preset}")
        return s, e
    return r.start, r.end


def _reached(d: dict, order: float) -> bool:
    if d.get("stage_group") == "won":
        return True
    return d.get("stage_group") == "open" and (d.get("stage_order") or 0) >= order


def _label(k) -> str:
    return " · ".join(map(str, k)) if isinstance(k, tuple) else str(k)


class Inputs:
    """What one query needs besides the deals: quota per owner name for the period, slipped events loader, placeholders."""

    def __init__(self, *, quota_by_owner: Optional[Dict[str, float]] = None, quota_total: Optional[float] = None,
                 events: Optional[Callable[[List[str], str, str], Awaitable[List[dict]]]] = None, placeholders: Optional[set] = None,
                 today: Optional[str] = None):
        self.quota_by_owner = quota_by_owner or {}
        self.quota_total = quota_total
        self.events = events
        self.placeholders = placeholders or set()
        self.today = today or _today()


async def pane(deals: List[dict], q: QueryIn, inp: Inputs, *, filters: Dict[str, Any], basis: str, start: Optional[str], end: Optional[str],
               opts: Options) -> dict:
    """One pane of the Compare workspace: rows of every measure by group (and split), totals and the quality block."""
    base, excl = clean(deals, opts, inp.placeholders)
    base = apply(base, filters)
    cur = [d for d in base if in_period(d, basis, start, end)]
    group, split = q.group_by, q.split_by
    bk = buckets(cur, group, basis, split)
    rows: Dict[Any, dict] = {k: measure(v, opts) for k, v in bk.items()}
    tot = measure([(d, 1.0) for d in cur], opts)
    wanted = {QUERY_MEASURES[m][0] for m in q.measures}
    if "pipeline_created" in wanted:
        created = [d for d in base if in_period(d, "created_date", start, end)]
        for k, v in buckets(created, group, "created_date", split).items():
            rows.setdefault(k, measure([], opts))["pipeline_created"] = round(sum((p.get("amount") or 0) for p, _ in v), 2)
        tot["pipeline_created"] = total(created)
    if wanted & {"slipped_amount", "slipped_count"} and inp.events and start and end:
        by_id = {d["id"]: d for d in base}
        evs = await inp.events(list(by_id), start, end)
        slipped_ids = {e["deal_id"] for e in evs if e.get("kind") == "pushed_out"}
        sl = [by_id[i] for i in slipped_ids if i in by_id]
        for k, v in buckets(sl, group, basis, split).items():
            r = rows.setdefault(k, measure([], opts))
            r["slipped_count"] = len(v)
            r["slipped_amount"] = round(sum((p.get("amount") or 0) for p, _ in v), 2)
        tot["slipped_count"], tot["slipped_amount"] = len(sl), total(sl)
    if "conversion" in wanted and q.conversion:
        fo = (cm.STAGE_BY_KEY.get(q.conversion.from_) or {}).get("order")
        to = (cm.STAGE_BY_KEY.get(q.conversion.to) or {}).get("order")
        if fo is None or to is None:
            raise ValueError("Conversion needs two known stages")
        for k, v in list(bk.items()) + [("__total__", [(d, 1.0) for d in cur])]:
            reached_from = [p for p, _ in v if _reached(p, fo)]
            reached_to = [p for p in reached_from if _reached(p, to)]
            val = round(len(reached_to) / len(reached_from), 4) if reached_from else None
            (tot if k == "__total__" else rows[k])["conversion"] = val
    if "coverage" in wanted:
        won_amt = tot.get("won_amount") or 0
        left = (inp.quota_total or 0) - won_amt
        tot["coverage"] = round((tot.get("open_amount") or 0) / left, 2) if inp.quota_total and left > 0 else None
        if group == "owner":
            for k, r in rows.items():
                qt = inp.quota_by_owner.get(k if not isinstance(k, tuple) else k[0])
                lft = (qt or 0) - (r.get("won_amount") or 0)
                r["coverage"] = round((r.get("open_amount") or 0) / lft, 2) if qt and lft > 0 else None
    qual = quality(base, excl, inp.placeholders, opts)
    qual["in_period"] = len(cur)
    return {"rows": rows, "totals": tot, "quality": qual, "period": {"start": start, "end": end, "basis": basis, "basis_label": DATE_BASES[basis]}}


def _pick(m: dict, measures: List[str]) -> dict:
    return {name: m.get(QUERY_MEASURES[name][0]) for name in measures}


def _delta(a: Optional[float], b: Optional[float]) -> Tuple[Optional[float], Optional[float]]:
    if a is None and b is None:
        return None, None
    a, b = a or 0, b or 0
    return round(a - b, 4), (round((a - b) / abs(b), 4) if b else None)


async def run_query(deals: List[dict], q: QueryIn, inp: Inputs) -> dict:
    """The generic query: pane 0 from the payload, one more pane per `compare` entry (shifted period or overrides);
    rows carry each pane's values and the change from pane 0."""
    s, e = resolve_range(q.date_range, inp.today)
    specs = [{"label": q.label or "Current", "filters": dict(q.filters), "basis": q.date_basis, "start": s, "end": e}]
    for i, p in enumerate(q.compare):
        f = {**q.filters, **(p.filters or {})}
        basis = p.date_basis or q.date_basis
        if basis not in DATE_BASES:
            raise ValueError(f"Unknown date basis: {basis}")
        for k in (p.filters or {}):
            if k not in FILTER_FIELDS:
                raise ValueError(f"Unknown filter: {k}")
        ps, pe = s, e
        if p.date_range:
            ps, pe = resolve_range(p.date_range, inp.today)
        elif p.shift:
            if not (s and e):
                raise ValueError("A shifted comparison needs a date range")
            ps, pe = shift_period(s, e, p.shift)
        lbl = p.label or ({"prev": "Previous period", "yoy": "Same period last year"}.get(p.shift or "") or f"Pane {i + 2}")
        specs.append({"label": lbl, "filters": f, "basis": basis, "start": ps, "end": pe})
    panes = [await pane(deals, q, inp, filters=sp["filters"], basis=sp["basis"], start=sp["start"], end=sp["end"], opts=q.options) for sp in specs]
    keys: List[Any] = []
    for p in panes:
        for k in p["rows"]:
            if k not in keys:
                keys.append(k)
    rows = []
    for k in keys:
        vals = [_pick(p["rows"].get(k) or measure([], q.options), q.measures) for p in panes]
        row = {"key": list(k) if isinstance(k, tuple) else k, "label": _label(k), "values": vals[0]}
        if len(panes) > 1:
            row["compare"] = vals[1:]
            row["deltas"] = []
            for other in vals[1:]:
                dd = {}
                for m in q.measures:
                    ab, pct = _delta(vals[0][m], other[m])
                    dd[m] = {"abs": ab, "pct": pct, "significant": bool(pct is not None and abs(pct) >= 0.2 and abs(ab or 0) > 0)}
                row["deltas"].append(dd)
        rows.append(row)
    sort = q.sort if q.sort in q.measures else q.measures[0]
    if q.group_by in ("month", "quarter", "year"):
        rows.sort(key=lambda r: str(r["key"]))
    else:
        rows.sort(key=lambda r: -(r["values"].get(sort) or 0))
    totals = [_pick(p["totals"], q.measures) for p in panes]
    deltas = []
    for other in totals[1:]:
        dd = {}
        for m in q.measures:
            ab, pct = _delta(totals[0][m], other[m])
            dd[m] = {"abs": ab, "pct": pct, "significant": bool(pct is not None and abs(pct) >= 0.2 and abs(ab or 0) > 0)}
        deltas.append(dd)
    return {"measures": [{"key": m, "label": QUERY_MEASURES[m][1], "money": QUERY_MEASURES[m][0] in MONEY_MEASURES | {"overdue_amount", "pipeline_created",
                                                                                                                    "slipped_amount"},
                          "rate": m in RATE_MEASURES} for m in q.measures],
            "group_by": q.group_by, "group_label": GROUPS[q.group_by], "split_by": q.split_by,
            "panes": [{"label": sp["label"], "period": p["period"], "filters": sp["filters"], "totals": t, "quality": p["quality"]}
                      for sp, p, t in zip(specs, panes, totals)],
            "rows": rows[:q.limit], "total_rows": len(rows), "totals": totals[0], "deltas": deltas,
            "quality": merge_quality(*[p["quality"] for p in panes]), "payload": q.model_dump(by_alias=True, exclude_none=True)}


def query_csv(res: dict) -> List[List[Any]]:
    """The query result as a table: one row per group, each measure per pane, then the change from the first pane."""
    labels = [p["label"] for p in res["panes"]]
    head = [res["group_label"]]
    for m in res["measures"]:
        head += [f"{m['label']} ({lbl})" if len(labels) > 1 else m["label"] for lbl in labels]
        head += [f"{m['label']} change vs {lbl}" for lbl in labels[1:]]
    out = [head]
    for r in res["rows"]:
        line = [r["label"]]
        for m in res["measures"]:
            k = m["key"]
            line += [r["values"].get(k)] + [c.get(k) for c in r.get("compare") or []]
            line += [(d.get(k) or {}).get("abs") for d in r.get("deltas") or []]
        out.append(line)
    return out
