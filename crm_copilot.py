"""Sol for CRM, the staff Copilot: a chat agent that answers from the live CRM, exactly, and shows its
working.

How a turn runs
  * The question is routed (tool_registry's semantic router, surface "copilot") to a small set of tools: a core set that
    is always offered (the generic query, search, deal and account get, charts, open a view) plus the best matches.
  * The model plans and calls tools, several at once when they are independent (they run in parallel), for at most
    MAX_ROUNDS rounds. Every tool reads the CRM through the same scoped functions the UI calls, as the person asking:
    their scope (own, team or all) applies inside every tool, so Sol never sees a record they cannot see.
  * Each tool result gets a ref ("r1", "r2"...). Charts are built from a ref's exact data (make_chart), never typed by
    the model. Records the tools returned become chips when the answer names them.
  * Before anything is shown, every figure in the answer is checked against the figures in this turn's tool results
    (and simple sums, differences and percentages of two of them). A figure that is not there sends the answer back
    with the list of unverified figures, up to MAX_RETRIES times; what still fails is flagged, never hidden.
  * Status lines stream while tools run; then the checked answer streams, with charts, record chips, the data-quality
    caveats from the `quality` blocks, and any proposed actions.

Actions (no silent writes)
  Sol can only propose: save a report from a query, create a task, draft a note, set a reminder (propose_* tools in the
  tool registry). Proposing runs the registry's dry run, which checks the person's rights and returns a single-use
  confirmation token tied to them and the exact arguments. Nothing changes until they press Confirm
  (POST /confirm). Opening a filtered view only returns a link. Nothing destructive is ever offered.

Models
  llm.py with tool calling, routed by Sol control (sol_config). CRM data is internal, so only providers marked private
  (keeps prompts out of training) answer unless an admin sets `crm_copilot_privacy` to "any" (Sol > Control, or the not-ready card). With
  none, the endpoints answer 503 with a setup message. Every model call is logged in `llm_calls`; every route, tool
  call and dry run in `tool_audit` with the user.

Storage
  crm_copilot_threads  {id, user_id, user_email, title, created_at, updated_at, messages[{id, role, text, at, ...}]}:
                       private to their user, the last THREAD_MAX_MESSAGES messages, deleted 90 days after the last
                       message (storage.py retention rules).
  crm_copilot_feedback {at, user_id, thread_id, message_id, rating, comment?, tools, prompt_version, verified}: thumbs
                       up/down, used to tune the prompt; kept a year.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from bisect import bisect_left
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Literal, Optional, Tuple
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

import crm_metrics as mx
import crm_model as cm
import database
import llm
import llm_log
import sol_config
import tool_registry as tr
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm.copilot")
router = APIRouter(prefix="/api/admin/crm/copilot", tags=["crm-copilot"], dependencies=[Depends(get_current_admin)])
admin_only = Depends(require_roles("admin"))

SURFACE = "copilot"
MAX_ROUNDS = 8              # rounds of tool calls in one turn
MAX_RETRIES = 2             # answers sent back because a figure was not in the tool results
HISTORY_MESSAGES = 12       # earlier messages of the thread the model sees
THREAD_MAX_MESSAGES = 200
MAX_STREAMS = 8             # answers at once in this process (a small instance)
PER_USER_STREAMS = 2
RATE_WINDOW, RATE_MAX = 300, 30  # messages per person per 5 minutes
RESULT_CHARS = 14000        # a tool result the model sees, at most
THREAD_DAYS = 90

_inflight = 0
_per_user: Counter = Counter()
_recent: Dict[str, List[float]] = {}


def _db():
    return database.db


def _id() -> str:
    return str(uuid.uuid4())


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def ensure_indexes() -> None:
    db = _db()
    await db.crm_copilot_threads.create_index("id", unique=True)
    await db.crm_copilot_threads.create_index([("user_id", 1), ("updated_at", -1)])


# --- Providers --------------------------------------------------------------------------------------------------------------------

NOT_CONFIGURED = ("None of the AI providers set up may read CRM data: only ones marked private (OpenAI's API, a local model or a custom "
                  "endpoint) may. An admin can allow the providers Sol already uses, or mark one private in Sol > Control.")
SWITCHED_OFF = "Sol for CRM is switched off. An admin can switch it on in Sol > Control."
NO_PROVIDERS = ("No AI provider is set up on the server. Add a key for one (for example GROQ_API_KEY or OPENAI_API_KEY) to the backend "
                "service's environment, then come back here.")


def not_ready_message(cfg: sol_config.SolConfig) -> str:
    """Why no provider may answer: none is set up at all, or none of those set up is allowed to read CRM data."""
    return NOT_CONFIGURED if llm.configured_providers() else NO_PROVIDERS


def providers_for(cfg: sol_config.SolConfig) -> List[llm.Provider]:
    """The providers the Copilot may use: Sol control's order and models, private ones only unless an admin allowed any."""
    return sol_config.route(cfg.model_copy(update={"privacy_mode": cfg.crm_copilot_privacy}), llm.configured_providers())


# A test or the offline eval installs a scripted model here: async (messages, tools) -> {"text", "calls", "provider", "model"}.
LLM: Optional[Callable[[list, Optional[list]], Awaitable[dict]]] = None


async def readiness() -> dict:
    cfg = await sol_config.load()
    if not cfg.crm_copilot_enabled:
        return {"ready": False, "code": "copilot_off", "message": SWITCHED_OFF, "privacy": cfg.crm_copilot_privacy}
    if LLM is not None:
        return {"ready": True, "privacy": cfg.crm_copilot_privacy, "providers": ["scripted"]}
    ps = providers_for(cfg)
    if not ps:
        return {"ready": False, "code": "copilot_not_configured", "message": not_ready_message(cfg), "privacy": cfg.crm_copilot_privacy}
    return {"ready": True, "privacy": cfg.crm_copilot_privacy, "providers": [p.name for p in ps]}


async def _complete_live(messages: list, tools: Optional[list], *, providers: List[llm.Provider], cfg: sol_config.SolConfig) -> dict:
    text, calls, meta = "", [], {}
    async for ev in llm.stream_completion(messages, tools, max_tokens=max(cfg.max_output_tokens, 1400), temperature=0.2, providers=providers,
                                          first_token_timeout=max(cfg.first_token_timeout, 20), concurrency=sol_config.concurrency(cfg), lane="copilot"):
        if ev["type"] == "text":
            text += ev["text"]
        elif ev["type"] == "tool_calls":
            calls = ev["calls"]
        elif ev["type"] == "meta":
            meta = ev
    return {"text": text, "calls": calls, "provider": meta.get("provider"), "model": meta.get("model")}


# --- Shaping tool results ---------------------------------------------------------------------------------------------------------

DROP = {"_id", "extra", "history", "raw", "fingerprints", "local_edits", "origin", "weighting", "gaps", "warnings", "links", "details", "embedding",
        "message", "notes", "notes_digiprise", "description", "health_notes", "product_proposal", "product_flags", "source_systems",
        "company_history", "company_link", "evidence", "mandate", "payload", "aliases", "match_key", "key", "version", "in_source",
        "meddic_metrics", "meddic_buyer", "meddic_criteria", "meddic_process", "meddic_pain", "meddic_champion", "meddic_details", "use_case",
        "decision_makers", "stages", "forecast_categories", "contact_external_ids", "company_external_id", "fx_at", "fx_rate", "rule_version"}


def slim(obj: Any, depth: int = 0, cap: int = 20, text: int = 400) -> Any:
    """Keep a tool result small: models pay for every token, and long lists hide the answer."""
    if isinstance(obj, list):
        out = [slim(x, depth + 1, cap, text) for x in obj[:cap]]
        if len(obj) > cap:
            out.append(f"…and {len(obj) - cap} more")
        return out
    if isinstance(obj, dict):
        return {k: slim(v, depth + 1, cap, text) for k, v in obj.items() if k not in DROP and not k.startswith("_") and v not in (None, "", [], {})}
    if isinstance(obj, str) and len(obj) > text:
        return obj[:text] + "…"
    if isinstance(obj, float):
        return round(obj, 4)
    return obj


LINKS = {"deal": "/admin/crm/deals/{}", "company": "/admin/crm/accounts/{}", "organization": "/admin/crm/companies/{}", "contact": "/admin/crm/contacts/{}"}


def rec(obj: str, d: Optional[dict]) -> Optional[dict]:
    """A record chip: what the UI shows for a record Sol talks about ("Acme UK · $120k")."""
    if not d or not d.get("id") or not d.get("name"):
        return None
    out = {"obj": obj, "id": d["id"], "name": d["name"], "link": LINKS[obj].format(d["id"])}
    for k in ("amount", "stage_label", "stage_group", "owner", "company_name", "country", "email", "title", "close_date"):
        if d.get(k) not in (None, "", []):
            out[k] = d[k]
    return out


def _records(obj: str, rows) -> List[dict]:
    return [r for r in (rec(obj, d) for d in rows or []) if r]


def _err(exc: Exception) -> dict:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("detail") or json.dumps(detail)[:300]
        msg = str(detail)
        if exc.status_code == 404:
            msg += ". It may not exist, or it is not in what you can see."
        return {"ok": False, "status": exc.status_code, "error": msg}
    if isinstance(exc, ValidationError):
        e = exc.errors()[0]
        return {"ok": False, "error": f"{'.'.join(str(x) for x in e.get('loc') or ())}: {e.get('msg')}"}
    if isinstance(exc, ValueError):
        return {"ok": False, "error": str(exc)}
    raise exc


def _bar(s: Optional[str]) -> Optional[List[str]]:
    return [x.strip() for x in re.split(r"[|,]", s or "") if x.strip()] or None


def _region(v):
    return cm.REGION_FIX.get(cm.name_key(v), v) if isinstance(v, str) else v


def _regions(args: dict) -> dict:
    """People say EMEA or APAC; the CRM stores its own region names (crm_model.REGIONS)."""
    def fix(filters):
        if not isinstance(filters, dict) or "region" not in filters:
            return filters
        r = filters["region"]
        if isinstance(r, list):
            r = [_region(x) for x in r]
        elif isinstance(r, dict):
            r = {k: ([_region(x) for x in v] if isinstance(v, list) else v) for k, v in r.items()}
        else:
            r = _region(r)
        return {**filters, "region": r}
    out = {**args, "filters": fix(args.get("filters"))} if args.get("filters") else dict(args)
    if isinstance(out.get("compare"), list):
        out["compare"] = [{**p, "filters": fix(p.get("filters"))} if isinstance(p, dict) and p.get("filters") else p for p in out["compare"]]
    return out


async def _visible_totals(user: dict, company_id: str) -> dict:
    import crm
    return crm.measure([(d, 1.0) for d in await crm.deals_for(user, crm.Filters(company_id=company_id))])


ROLLUPS = ("open_amount", "won_amount", "deal_count", "open_deal_count", "won_deal_count", "open_deals", "last_won_on", "last_closed_on",
           "last_closed_group", "last_loss_reason", "lost_amount", "total_revenue", "closedwonamount")


def _hide_rollups(acc: dict) -> dict:
    """An account's stored rollups count every deal on it, including ones this person may not see."""
    return {k: v for k, v in acc.items() if k not in ROLLUPS}


# --- Read tools -------------------------------------------------------------------------------------------------------------------

def _tool(name: str, description: str, props: Dict[str, dict], *, required: Tuple[str, ...] = (), examples: Tuple[str, ...] = (),
          objects: Tuple[str, ...] = (), core: bool = False, access: str = "read", validate=None, roles=None, min_level=None, status: str = ""):
    assert name not in tr.REGISTRY.tools, f"{name} is already a tool on another surface"

    def wrap(fn):
        async def handler(args: dict, ctx: tr.Ctx) -> dict:
            try:
                return await fn(args, ctx.user)
            except (HTTPException, ValidationError, ValueError) as exc:
                return _err(exc)
        tr.REGISTRY.register(tr.Tool(name=name, description=description, access=access, feature="crm", handler=handler, validate=validate,
                                     parameters={"type": "object", "properties": props, "required": list(required), "additionalProperties": False},
                                     surfaces=frozenset({SURFACE}), examples=examples, objects=objects, core=core,
                                     roles=frozenset(roles) if roles else None, min_level=min_level))
        STATUS[name] = status or "Working…"
        return fn
    return wrap


STATUS: Dict[str, str] = {"make_chart": "Drawing the chart…"}
PRESETS = ("this_month", "last_month", "this_quarter", "last_quarter", "next_quarter", "this_half", "last_half", "this_year", "last_year", "ytd",
           "last_12_months", "last_30_days", "last_90_days", "all")
DEAL = (r"\bdeals?\b", r"\bopportunit(y|ies)\b", r"\boppt?y?s?\b")
ACCOUNT = (r"\baccounts?\b", r"\bcustomers?\b", r"\bclients?\b")
COMPANY = (r"\bcompan(y|ies)\b", r"\bgroups?\b", r"\borgani[sz]ations?\b")
CONTACT = (r"\bcontacts?\b", r"\bpeople\b", r"\bperson\b", r"\bchampions?\b", r"\bbuyers?\b")
NUMBERS = (r"\bhow (much|many)\b", r"\btotal\b", r"\bbookings?\b", r"\brevenue\b", r"\bwin rate\b", r"\bcompare\b", r"\bvs\.?\b", r"\bversus\b",
           r"\bby (rep|product|region|country|stage|month|quarter|year|owner|line|family)\b", r"\bbreak ?down\b", r"\btrend\b", r"\baverage\b")

QUERY_PROPS = {
    "measures": {"type": "array", "items": {"type": "string", "enum": list(mx.QUERY_MEASURES)},
                 "description": "What to measure, e.g. [\"won\", \"won_count\"] or [\"open\", \"weighted\"] or [\"win_rate\"]."},
    "group_by": {"type": "string", "enum": list(mx.GROUPS), "description": "Break the figures down by this (\"none\" for one total)."},
    "split_by": {"type": "string", "enum": [g for g in mx.GROUPS if g != "none"], "description": "Optional second breakdown."},
    "filters": {"type": "object", "description": "Field -> list of values, or {\"in\": [...]} / {\"not_in\": [...]}, or for amount and days_in_stage "
                                                 "{\"gte\": n, \"lte\": n}. Fields: " + ", ".join(mx.FILTER_FIELDS) +
                                                 ". stage_group values: open, won, lost, no_opp. family is the product line. Regions: " + ", ".join(cm.REGIONS) + "."},
    "date_basis": {"type": "string", "enum": list(mx.DATE_BASES), "description": "Which date the period applies to: closed_on (won/lost in), "
                                                                                  "created_date, close_date (expected to close), entered_stage_date."},
    "date_range": {"type": "object", "description": "{\"preset\": one of " + ", ".join(PRESETS) + "} or {\"start\": \"YYYY-MM-DD\", \"end\": \"YYYY-MM-DD\"}."},
    "compare": {"type": "array", "description": "Up to 3 comparison panes: {\"shift\": \"prev\"} (previous period), {\"shift\": \"yoy\"} (same period last "
                                                "year), or {\"label\", \"filters\", \"date_range\", \"date_basis\"} overrides (rep vs rep, region vs region)."},
    "conversion": {"type": "object", "description": "For the conversion measure: {\"from\": stage, \"to\": stage}."},
    "options": {"type": "object", "description": "{include_legacy, include_overdue, exclude_partner, confirmed_only} (booleans)."},
    "sort": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "label": {"type": "string", "maxLength": 80},
}


@_tool("query_crm", "The generic CRM query (the Compare workspace): any measure (won, open, weighted, win rate, average deal, cycle days, "
       "pipeline created, slipped, conversion, coverage...) by any grouping, with filters, a date range and comparison panes. Use it for every "
       "total, count, rate, ranking, breakdown or comparison. Returns rows, totals, deltas between panes and the quality block.",
       QUERY_PROPS, required=("measures",), core=True, status="Running the numbers…", objects=NUMBERS,
       examples=("how much did we win this quarter", "won revenue by product line this year vs last year", "compare Q4 vs Q3 bookings by product line",
                 "win rate by region", "open pipeline by stage", "bookings by rep this quarter", "average deal size this year",
                 "pipeline created last month", "who closed the most deals", "top reps by won revenue"))
async def t_query(args: dict, user: dict) -> dict:
    import crm_insights
    args = _regions(args)
    q = mx.QueryIn(**args)
    res = await crm_insights.run_query(user, q)
    out = {"ok": True, "measures": res["measures"], "group_by": res["group_by"], "split_by": res.get("split_by"),
           "panes": [{k: p.get(k) for k in ("label", "period", "totals", "quality")} for p in res["panes"]], "rows": res["rows"][:30],
           "total_rows": res["total_rows"], "totals": res["totals"], "deltas": res["deltas"], "quality": res["quality"],
           "_payload": res["payload"], "_summary": f"Read {res['quality'].get('included', 0)} deals"}
    return out


@_tool("search_crm", "Find deals, accounts, companies and contacts by name, domain or email (only ones this person can see). Use it to get a "
       "record's id before reading it.",
       {"q": {"type": "string", "minLength": 2, "maxLength": 100}, "types": {"type": "string", "description": "Comma list of deal, account, company, contact"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 25}},
       required=("q",), core=True, status="Searching the CRM…", objects=DEAL + ACCOUNT + CONTACT,
       examples=("find the Acme deal", "look up Northwind", "who is Jane Doe", "search for contoso"))
async def t_search(args: dict, user: dict) -> dict:
    import crm_insights
    res = await crm_insights.search(user=user, q=args["q"], types=args.get("types") or "deal,account,company,contact", limit=args.get("limit") or 8)
    recs = _records("deal", res.get("deals")) + _records("company", res.get("accounts")) + _records("organization", res.get("companies")) + \
        _records("contact", res.get("contacts"))
    return {"ok": True, **{k: res.get(k) for k in ("deals", "accounts", "companies", "contacts", "total")}, "_records": recs,
            "_summary": f"Found {res.get('total', 0)} records"}


DEAL_LIST_KEYS = ("id", "name", "company_name", "company_id", "owner", "amount", "weighted_amount", "stage_label", "stage_group", "close_date", "closed_on",
                  "created_date", "forecast_category", "overdue", "stalled", "days_in_stage", "product_families", "pipeline_key", "region", "country")


@_tool("list_deals", "List deals with filters (rep, outcome, pipeline, product line, region, country, minimum amount, a date period) sorted "
       "by any field. Use it to name the deals behind a figure: closing this month, overdue, the biggest open deals, won last quarter.",
       {"q": {"type": "string", "maxLength": 100}, "owner": {"type": "string", "description": "Rep name; several separated by |"},
        "stage_group": {"type": "string", "description": "open, won, lost, no_opp or review; several separated by |"},
        "stage": {"type": "string"}, "pipeline": {"type": "string"}, "family": {"type": "string", "description": "Product line"},
        "region": {"type": "string"}, "country": {"type": "string"}, "company_id": {"type": "string"},
        "min_amount": {"type": "number", "minimum": 0}, "overdue": {"type": "boolean"},
        "basis": {"type": "string", "enum": list(mx.DATE_BASES)}, "preset": {"type": "string", "enum": list(PRESETS)},
        "start": {"type": "string"}, "end": {"type": "string"},
        "sort": {"type": "string", "description": "Field, - for descending, e.g. -amount, close_date, -days_in_stage"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
       core=True, status="Reading deals…", objects=DEAL,
       examples=("which deals close this month", "my biggest open deals", "overdue deals", "deals won last quarter", "list open archiving deals in EMEA",
                 "deals over 100k", "stalled deals"))
async def t_deals_list(args: dict, user: dict) -> dict:
    import crm
    f = crm.Filters(owner=_bar(args.get("owner")), stage_group=_bar(args.get("stage_group")), stage=_bar(args.get("stage")), pipeline=_bar(args.get("pipeline")),
                    family=_bar(args.get("family")), region=[_region(r) for r in _bar(args.get("region")) or []] or None,
                    country=_bar(args.get("country")), q=args.get("q"),
                    company_id=args.get("company_id"), min_amount=args.get("min_amount"))
    deals = await crm.deals_for(user, f)
    preset = args.get("preset")
    s, e = crm._period(preset if preset != "all" else None, args.get("start"), args.get("end"))
    basis = args.get("basis") or ("close_date" if (args.get("stage_group") or "").startswith("open") else "closed_on")
    if s or e:
        deals = [d for d in deals if mx.in_period(d, basis, s, e)]
    if args.get("overdue") is not None:
        deals = [d for d in deals if bool(d.get("overdue")) == args["overdue"] and d.get("stage_group") == "open"]
    sort = args.get("sort") or "-amount"
    key, desc = sort.lstrip("-"), sort.startswith("-")
    present = sorted((d for d in deals if d.get(key) is not None), key=lambda d: (isinstance(d.get(key), str), d.get(key)), reverse=desc)
    deals = present + [d for d in deals if d.get(key) is None]
    limit = args.get("limit") or 20
    rows = [{k: d.get(k) for k in DEAL_LIST_KEYS if d.get(k) not in (None, "", [])} for d in deals[:limit]]
    m = mx.measure([(d, 1.0) for d in deals], mx.Options(include_overdue=True))
    totals = {"count": len(deals), "amount": round(sum(d.get("amount") or 0 for d in deals), 2),
              "weighted": round(sum(d.get("weighted_amount") or 0 for d in deals if d.get("stage_group") == "open"), 2),
              **{k: m.get(k) for k in ("open_amount", "won_amount", "lost_amount", "open_count", "won_count", "lost_count")},
              "overdue_count": sum(1 for d in deals if d.get("stage_group") == "open" and d.get("overdue")),
              "overdue_amount": round(sum(d.get("amount") or 0 for d in deals if d.get("stage_group") == "open" and d.get("overdue")), 2)}
    ph = await crm.placeholders()
    return {"ok": True, "deals": rows, "total": len(deals), "totals": totals, "period": {"basis": basis, "start": s, "end": e} if (s or e) else None,
            "quality": mx.quality(deals, Counter(), ph, mx.Options(include_overdue=True)), "_records": _records("deal", deals[:limit]),
            "_summary": f"Read {len(deals)} deals"}


@_tool("get_deal", "One deal in full: amount, weighted value, stage, close date, product lines, account, contacts with roles, recent changes, "
       "open signals and tasks.",
       {"deal_id": {"type": "string", "maxLength": 80}}, required=("deal_id",), core=True, status="Opening the deal…", objects=DEAL,
       examples=("tell me about this deal", "what is happening on the Acme renewal", "who is on this deal", "deal history"))
async def t_deal_get(args: dict, user: dict) -> dict:
    import crm
    res = await crm.get_deal(args["deal_id"], user)
    d = res["deal"]
    sig = await _db().crm_signals.find({"deal_id": d["id"], "status": "open"}, {"_id": 0, "rule": 1, "title": 1, "reason": 1}).to_list(10)
    tasks = await _db().crm_tasks.find({"deal_id": d["id"], "status": "open"}, {"_id": 0, "title": 1, "due_at": 1, "owner_email": 1}).to_list(10)
    deal = {k: v for k, v in d.items() if k not in ("contact_ids",)}
    deal["lines"] = [{k: x.get(k) for k in ("product", "family", "kind", "qty", "unit_price", "discount_pct", "value_usd", "confirmed")} for x in d.get("lines") or []]
    events = [{k: e.get(k) for k in ("at", "label", "kind", "from", "to", "from_label", "to_label", "delta", "by", "text") if e.get(k) not in (None, "")}
              for e in res["events"][:15]]
    contacts = [{k: c.get(k) for k in ("id", "name", "title", "email", "role", "primary") if c.get(k) not in (None, "")} for c in res["contacts"]]
    acc = res.get("company")
    return {"ok": True, "deal": deal, "account": {k: acc.get(k) for k in ("id", "name", "country", "owner", "domain")} if acc else None,
            "organization": {k: res["organization"].get(k) for k in ("id", "name")} if res.get("organization") else None,
            "contacts": contacts, "recent_changes": events, "signals": sig, "open_tasks": tasks, "needs_lines": res.get("needs_lines"),
            "_records": [r for r in [rec("deal", d), rec("company", acc), rec("organization", res.get("organization"))] if r] + _records("contact", res["contacts"]),
            "_summary": f"Read {d.get('name')}"}


@_tool("get_account", "One account (an operating unit of a company in one country) in full: owner, country, the deals on it you can see with "
       "totals, its people with their roles, the company it belongs to, sibling accounts in other countries, Radar link.",
       {"company_id": {"type": "string", "maxLength": 80}}, required=("company_id",), core=True, status="Opening the account…", objects=ACCOUNT,
       examples=("summarise everything about Northwind", "tell me about this account", "who do we know at Contoso", "account overview"))
async def t_account_get(args: dict, user: dict) -> dict:
    import crm
    res = await crm.get_company(args["company_id"], user)
    sc = await crm.scope_for(user)
    c = res["company"] if sc["scope"] == "all" else _hide_rollups(res["company"])
    contacts = [{k: x.get(k) for k in ("id", "name", "title", "email", "deal_roles", "last_activity") if x.get(k) not in (None, "", [])}
                for x in res["contacts"][:25]]
    sib = [s if sc["scope"] == "all" else _hide_rollups(s) for s in res.get("siblings") or []]
    return {"ok": True, "account": c, "deals": res["deals"][:25], "deal_totals": res["totals"], "contacts": contacts,
            "contact_count": len(res["contacts"]), "organization": {k: res["organization"].get(k) for k in ("id", "name")} if res.get("organization") else None,
            "sibling_accounts": sib, "radar": res.get("radar"), "placeholder": res.get("placeholder"),
            "_records": [r for r in [rec("company", res["company"]), rec("organization", res.get("organization"))] if r] + _records("deal", res["deals"][:25]) +
            _records("contact", res["contacts"][:25]) + _records("company", res.get("siblings")),
            "_summary": f"Read {res['company'].get('name')}"}


@_tool("get_company", "One company (a group of accounts across countries): its accounts by geography, all the deals you can see on them with "
       "totals, and how many people.",
       {"organization_id": {"type": "string", "maxLength": 80}}, required=("organization_id",), status="Opening the company…", objects=COMPANY,
       examples=("summarise the Acme group across countries", "all accounts of this company", "company rollup by geography"))
async def t_company_get(args: dict, user: dict) -> dict:
    import crm
    import crm_links
    o = await crm_links._get("organization", args["organization_id"], user, {"_id": 0})
    res = await crm_links._org_detail(o, user)
    sc = await crm.scope_for(user)
    accs = res["accounts"] if sc["scope"] == "all" else [_hide_rollups(a) for a in res["accounts"]]
    geo = res["by_geography"] if sc["scope"] == "all" else None
    if geo is None:  # rebuilt from the deals this person can see
        by: Dict[str, dict] = {}
        country = {a["id"]: a.get("country") or "Not recorded" for a in res["accounts"]}
        for d in res["deals"]:
            g = by.setdefault(country.get(d.get("company_id"), "Not recorded"), {"country": country.get(d.get("company_id"), "Not recorded"),
                                                                                  "open_amount": 0.0, "won_amount": 0.0, "deal_count": 0})
            g["deal_count"] += 1
            g["open_amount"] += (d.get("amount") or 0) if d.get("stage_group") == "open" else 0
            g["won_amount"] += (d.get("amount") or 0) if d.get("stage_group") == "won" else 0
        geo = sorted(by.values(), key=lambda g: -g["open_amount"])
    return {"ok": True, "company": res["organization"], "accounts": accs, "deals": res["deals"][:25], "by_geography": geo, "totals": res["totals"],
            "_records": [r for r in [rec("organization", res["organization"])] if r] + _records("company", res["accounts"]) + _records("deal", res["deals"][:25]),
            "_summary": f"Read {res['organization'].get('name')}"}


@_tool("get_contact", "One person in the CRM: their account, the deals they are on with their roles, lead and outreach status.",
       {"contact_id": {"type": "string", "maxLength": 80}}, required=("contact_id",), status="Opening the contact…", objects=CONTACT,
       examples=("tell me about this contact", "which deals is she on", "what is his role"))
async def t_contact_get(args: dict, user: dict) -> dict:
    import crm
    res = await crm.get_contact(args["contact_id"], user)
    c = {k: v for k, v in res["contact"].items() if k not in ("phone", "mobile")}
    acc = res.get("company")
    return {"ok": True, "contact": c, "deals": res["deals"][:20], "account": {k: acc.get(k) for k in ("id", "name", "country", "owner")} if acc else None,
            "lead": res.get("lead"), "outreach": res.get("outreach_contact"),
            "_records": [r for r in [rec("contact", res["contact"]), rec("company", acc)] if r] + _records("deal", res["deals"][:20]),
            "_summary": f"Read {res['contact'].get('name')}"}


def _snippet(text: str, q: str, width: int = 160) -> str:
    i = text.lower().find(q.lower())
    if i < 0:
        return text[:width * 2]
    s = max(0, i - width)
    return ("…" if s else "") + text[s:i + len(q) + width].strip() + ("…" if i + len(q) + width < len(text) else "")


@_tool("search_notes", "Search the text of notes, logged calls, emails and meetings, and deal notes and next steps (only records you can see). "
       "Use it for why something happened: loss reasons, objections, what the customer said, competitors.",
       {"q": {"type": "string", "minLength": 2, "maxLength": 100}, "deal_id": {"type": "string"}, "company_id": {"type": "string"},
        "contact_id": {"type": "string"}, "days": {"type": "integer", "minimum": 1, "maximum": 3650}, "limit": {"type": "integer", "minimum": 1, "maximum": 30}},
       required=("q",), status="Searching notes and activities…", objects=(r"\bnotes?\b", r"\bsaid\b", r"\bwhy\b", r"\bcompetit", r"\bobjection"),
       examples=("why did we lose deals to a competitor", "notes mentioning budget", "what did the customer say about pricing", "search activities for security review",
                 "which deals mention migration", "summarise everything about an account: what was said in notes, calls and meetings"))
async def t_notes_search(args: dict, user: dict) -> dict:
    import crm
    import crm_links
    import crm_work
    q = args["q"].strip()
    rx = {"$regex": re.escape(q), "$options": "i"}
    db = _db()
    limit = args.get("limit") or 15
    since = (datetime.now(timezone.utc) - timedelta(days=args.get("days") or 730)).isoformat()
    aq: dict = {"text": rx, "at": {"$gte": since}}
    deal_ids: Optional[List[str]] = None
    if args.get("deal_id"):
        await crm_links._get("deal", args["deal_id"], user, {"_id": 0, "id": 1, "owner": 1, "account_owner": 1})
        aq["deal_id"] = args["deal_id"]
        deal_ids = [args["deal_id"]]
    elif args.get("company_id"):
        await crm_links._get("company", args["company_id"], user, {"_id": 0, "id": 1, "owner": 1})
        aq["company_id"] = args["company_id"]
        deal_ids = [d["id"] for d in await crm.deals_for(user, crm.Filters(company_id=args["company_id"]))]
    elif args.get("contact_id"):
        await crm_links._get("contact", args["contact_id"], user, {"_id": 0, "id": 1, "owner": 1, "company_id": 1})
        aq["contact_id"] = args["contact_id"]
        deal_ids = []
    else:
        visible = [d["id"] for d in await crm.deals_for(user)]
        scope = await crm_work.scope_emails(user)
        if scope is not None:
            aq["$or"] = [{"by": {"$in": sorted(scope)}}, {"deal_id": {"$in": visible}}]
        deal_ids = visible
    hits = []
    async for a in db.crm_activities.find(aq, {"_id": 0, "id": 1, "type": 1, "at": 1, "by": 1, "text": 1, "outcome": 1, "deal_id": 1, "company_id": 1,
                                              "contact_id": 1}).sort("at", -1).limit(limit):
        hits.append({"source": "activity", **{k: a.get(k) for k in ("type", "at", "by", "outcome", "deal_id", "company_id", "contact_id") if a.get(k)},
                     "snippet": _snippet(a.get("text") or "", q)})
    if deal_ids:
        dq = {"id": {"$in": deal_ids}, "$or": [{"notes": rx}, {"notes_digiprise": rx}, {"next_step": rx}, {"no_opp_reason": rx}, {"loss_reason": rx}]}
        async for d in db.crm_deals.find(dq, {"_id": 0, "id": 1, "name": 1, "notes": 1, "notes_digiprise": 1, "next_step": 1, "no_opp_reason": 1,
                                              "loss_reason": 1, "stage_group": 1, "company_id": 1}).limit(limit):
            for f in ("notes", "notes_digiprise", "next_step", "loss_reason", "no_opp_reason"):
                if q.lower() in str(d.get(f) or "").lower():
                    hits.append({"source": "deal_" + f, "deal_id": d["id"], "deal_name": d.get("name"), "stage_group": d.get("stage_group"),
                                 "snippet": _snippet(str(d[f]), q)})
                    break
    await crm_work._attach_names(hits)
    return {"ok": True, "hits": hits[:limit * 2], "total": len(hits),
            "_records": _records("deal", [{"id": h["deal_id"], "name": h.get("deal_name")} for h in hits if h.get("deal_id") and h.get("deal_name")]),
            "_summary": f"Found {len(hits)} notes and activities"}


@_tool("get_forecast", "The sales forecast for a period: won, commit, best case, pipeline, weighted and left to target, by month, by rep (with the "
       "manager's call) and by product line, and how the forecast moved week by week.",
       {"period": {"type": "string", "description": "this_quarter (default), next_quarter, this_month, this_year, ytd, 2026-Q4, 2026-11 or 2026"},
        "owner": {"type": "string"}, "pipeline": {"type": "string"}, "family": {"type": "string"}, "include_overdue": {"type": "boolean"}},
       status="Reading the forecast…", objects=(r"\bforecast\b", r"\bcommit(ted)?\b", r"\bbest case\b", r"\bcall\b", r"\bland\b"),
       examples=("what is the forecast this quarter", "commit and best case for next quarter", "will we hit the number", "forecast by rep",
                 "how did the forecast move"))
async def t_forecast(args: dict, user: dict) -> dict:
    import crm_insights
    res = await crm_insights.get_forecast(user=user, period=args.get("period"), pipeline=args.get("pipeline"), owner=args.get("owner"),
                                          family=args.get("family"), include_overdue=bool(args.get("include_overdue")), exclude_partner=False)
    return {"ok": True, **res, "_summary": f"Read the {res['period']['label']} forecast"}


@_tool("get_quota_pace", "Quota pace for a period: won vs quota, attainment, expected by now, pace, gap, needed per week, commit, best case and "
       "coverage, for the person, one rep or everyone they can see, with each rep's attainment.",
       {"period": {"type": "string"}, "owner": {"type": "string"}, "persona": {"type": "string", "enum": ["rep", "manager", "leader"]}},
       status="Checking quota pace…", objects=(r"\bquota\b", r"\bpace\b", r"\btarget\b", r"\battainment\b", r"\bbehind\b", r"\bahead\b", r"\bcoverage\b"),
       examples=("who is behind quota", "am I on pace", "quota attainment by rep", "how far from target are we", "what do I need per week", "pipeline coverage"))
async def t_pace(args: dict, user: dict) -> dict:
    import crm_insights
    res = await crm_insights.get_pace(user=user, period=args.get("period"), persona=args.get("persona"), owner=args.get("owner"))
    return {"ok": True, **res, "_summary": f"Read pace for {res['pace'].get('label')}"}


@_tool("get_signals", "Deals and accounts that need attention, biggest first: no touch, close date passed, stalled, slipped, single-threaded, "
       "missing or unconfirmed product lines, Radar intent, renewals; each with its suggested action.",
       {"kind": {"type": "string", "enum": ["risk", "opportunity"]}, "rule": {"type": "string"}, "deal_id": {"type": "string"},
        "company_id": {"type": "string"}, "mine": {"type": "boolean"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
       status="Reading signals…", objects=(r"\bsignals?\b", r"\brisks?\b", r"\bfocus\b", r"\bneed(s)? (me|attention)\b", r"\bat risk\b", r"\bstalled\b"),
       examples=("what should I focus on this week", "which deals are at risk", "deals that need me", "what needs attention", "risky deals",
                 "opportunities to expand", "summarise everything about an account: risks and what needs doing"))
async def t_signals(args: dict, user: dict) -> dict:
    import crm_work
    res = await crm_work.list_signals(user=user, status="open", kind=args.get("kind"), rule=args.get("rule"), deal_id=args.get("deal_id"),
                                      company_id=args.get("company_id"), mine=bool(args.get("mine")), limit=args.get("limit") or 20)
    sig = [{k: s.get(k) for k in ("rule", "kind", "title", "reason", "deal_id", "deal_name", "company_id", "company_name", "owner", "value", "stage")
            if s.get(k) not in (None, "")} for s in res["signals"]]
    recs = _records("deal", [{"id": s.get("deal_id"), "name": s.get("deal_name"), "amount": s.get("value")} for s in res["signals"] if s.get("deal_id")]) + \
        _records("company", [{"id": s.get("company_id"), "name": s.get("company_name")} for s in res["signals"] if not s.get("deal_id")])
    return {"ok": True, "signals": sig, "total": res["total"], "by_rule": res["by_rule"], "_records": recs, "_summary": f"Read {res['total']} signals"}


@_tool("get_movement", "What moved in the pipeline in a period: the open-pipeline waterfall (new, won, lost, closed), the weighted waterfall (stage "
       "moves, value up and down, slipped), every change by kind and by rep, and the deals that moved.",
       {"preset": {"type": "string", "enum": list(PRESETS)}, "start": {"type": "string"}, "end": {"type": "string"}, "owner": {"type": "string"},
        "pipeline": {"type": "string"}, "family": {"type": "string"}, "kind": {"type": "string", "description": "Only events of this kind, e.g. pushed_out"}},
       status="Reading what moved…", objects=(r"\bmoved?\b", r"\bslipp(ed|ing)\b", r"\bpushed\b", r"\bchanged?\b", r"\bwaterfall\b"),
       examples=("which deals slipped this month and why", "what moved in the pipeline last week", "deals pushed out", "pipeline waterfall this quarter",
                 "what changed since last month"))
async def t_movement(args: dict, user: dict) -> dict:
    import crm
    s, e = crm._period(args.get("preset") or ("custom" if args.get("start") else "this_month"), args.get("start"), args.get("end"))
    if not (s and e):
        raise ValueError("Pick a period: a preset or a start and end date")
    f = crm.Filters(owner=_bar(args.get("owner")), pipeline=_bar(args.get("pipeline")), family=_bar(args.get("family")))
    res = await crm.movement(user, f=f, start=s, end=e)
    events = res["events"]
    if args.get("kind"):
        events = [ev for ev in events if ev.get("kind") == args["kind"]]
    rows = [{**{k: ev.get(k) for k in ("kind", "label", "at", "from", "to", "from_label", "to_label", "delta") if ev.get(k) not in (None, "")},
             "deal": {k: v for k, v in (ev.get("deal") or {}).items() if k in ("id", "name", "owner", "amount", "stage_label", "close_date") and v not in (None, "")}}
            for ev in events[:25]]
    ww = res.get("weighted_waterfall") or {}
    return {"ok": True, "period": res["period"], "waterfall": res["waterfall"], "weighted_waterfall": {k: ww.get(k) for k in ("steps", "start", "end", "reconciles")},
            "summary": res["summary"], "by_rep": res["by_rep"][:10], "events": rows, "event_count": len(events), "tracked_since": res.get("tracked_since"),
            "_records": _records("deal", [ev.get("deal") for ev in events[:25]]), "_summary": f"Read {len(events)} changes"}


@_tool("get_board", "The pipeline board: each stage of a pipeline with its deal count, amount and weighted value and the biggest deals, plus deals "
       "won and lost in the last 30 days.",
       {"pipeline": {"type": "string", "description": "commercial (default), vvp or partner_pursuits"}, "owner": {"type": "string"},
        "family": {"type": "string"}},
       status="Reading the board…", objects=(r"\bboard\b", r"\bstages?\b", r"\bfunnel\b", r"\bkanban\b"),
       examples=("show the pipeline board", "how much is in each stage", "deals by stage", "what is in negotiation"))
async def t_board(args: dict, user: dict) -> dict:
    import crm_insights
    res = await crm_insights.get_board(user=user, pipeline=args.get("pipeline") or "commercial", owner=args.get("owner"), family=args.get("family"),
                                       q=None, closed_days=30, per_stage=8)
    cols = [{**{k: c.get(k) for k in ("key", "label", "group", "pct", "count", "amount", "weighted")},
             "deals": [{k: d.get(k) for k in ("id", "name", "company_name", "owner", "amount", "close_date", "risks") if d.get(k) not in (None, "", [])}
                       for d in c["deals"]]} for c in res["columns"]]
    return {"ok": True, "pipeline": res["pipeline"], "columns": cols, "totals": res["totals"], "quality": res["quality"],
            "_records": _records("deal", [d for c in res["columns"] for d in c["deals"]]), "_summary": f"Read {len(cols)} stages"}


@_tool("get_data_health", "How complete and well linked the CRM data is: deals with a confirmed account, a contact, confirmed product lines, "
       "amounts with an assumed currency, ambiguous links, likely duplicates, inactive owners; each with the queue that fixes it.",
       {}, status="Checking data health…", objects=(r"\bdata (health|quality)\b", r"\bduplicates?\b", r"\bmissing\b", r"\bclean\b"),
       examples=("how clean is our CRM data", "how many deals have no account", "data quality", "duplicates in the CRM"))
async def t_data_health(args: dict, user: dict) -> dict:
    import crm_insights
    res = await crm_insights.data_health(user=user)
    return {"ok": True, **res, "_summary": f"Checked {res['deals']} deals"}


@_tool("get_radar_intel", "Radar intel for a CRM account linked to a Radar account: Radar status, score and strength, why it is excluded from "
       "outreach, and its latest buying signals.",
       {"company_id": {"type": "string", "maxLength": 80}}, required=("company_id",), status="Reading Radar intel…",
       objects=(r"\bradar\b", r"\bintent\b", r"\bintel\b", r"\bbuying signals?\b"),
       examples=("any radar intent on this account", "radar signals for Northwind", "is this account researching us", "account intel"))
async def t_radar(args: dict, user: dict) -> dict:
    import crm_links
    acc = await crm_links._get("company", args["company_id"], user, {"_id": 0, "id": 1, "name": 1, "owner": 1, "radar_company_id": 1})
    if not acc.get("radar_company_id"):
        return {"ok": True, "linked": False, "account": {"id": acc["id"], "name": acc.get("name")}, "note": "This account is not linked to a Radar account."}
    db = _db()
    r = await db.companies.find_one({"id": acc["radar_company_id"]}, {"_id": 0, "id": 1, "name": 1, "status": 1, "score": 1, "strength": 1,
                                                                      "owner_name": 1, "excluded_reason": 1, "signal_count": 1, "industry": 1, "country": 1})
    if not r:
        return {"ok": True, "linked": False, "account": {"id": acc["id"], "name": acc.get("name")}, "note": "The linked Radar account no longer exists."}
    sig = await db.company_signals.find({"company_id": r["id"]}, {"_id": 0, "type": 1, "title": 1, "posted_at": 1, "first_seen_at": 1, "source": 1}) \
        .sort([("posted_at", -1), ("first_seen_at", -1)]).limit(6).to_list(6)
    return {"ok": True, "linked": True, "account": {"id": acc["id"], "name": acc.get("name")}, "radar": r, "signals": sig,
            "_records": [x for x in [rec("company", acc)] if x], "_summary": f"Read Radar intel for {acc.get('name')}"}


@_tool("get_outreach_status", "EchoLocate outreach to an account's people or one contact: sequences and their status, emails sent, replies by "
       "kind, and whether automated outreach is stopped for the account (open deal, customer, cooling off).",
       {"company_id": {"type": "string", "maxLength": 80}, "contact_id": {"type": "string", "maxLength": 80}},
       status="Checking EchoLocate outreach…", objects=(r"\bechlocate\b", r"\becholocate\b", r"\boutreach\b", r"\bsequences?\b", r"\breplied\b", r"\bemailed\b"),
       examples=("is anyone at Northwind in an EchoLocate sequence", "outreach status for this account", "did they reply to our emails",
                 "can we email this account"))
async def t_echolocate(args: dict, user: dict) -> dict:
    import crm
    import crm_links
    db = _db()
    if args.get("contact_id"):
        c = await crm_links._get("contact", args["contact_id"], user, {"_id": 0, "id": 1, "name": 1, "email": 1, "owner": 1, "company_id": 1})
        people = [c]
        acc = await db.crm_companies.find_one({"id": c.get("company_id")}, {"_id": 0, "id": 1, "name": 1, "radar_company_id": 1}) if c.get("company_id") else None
    elif args.get("company_id"):
        acc = await crm_links._get("company", args["company_id"], user, {"_id": 0, "id": 1, "name": 1, "owner": 1, "radar_company_id": 1})
        people = await db.crm_contacts.find({"company_id": acc["id"], "deleted": {"$ne": True}, "merged_into": {"$exists": False}},
                                            {"_id": 0, "id": 1, "name": 1, "email": 1}).to_list(200)
    else:
        raise ValueError("Say which account (company_id) or contact (contact_id)")
    emails = [p["email"].lower() for p in people if p.get("email")]
    names = {p["email"].lower(): p.get("name") for p in people if p.get("email")}
    enr = await db.enrollments.find({"email": {"$in": emails}}, {"_id": 0, "email": 1, "status": 1, "sequence_name": 1, "step_index": 1, "updated_at": 1}) \
        .sort("updated_at", -1).to_list(200) if emails else []
    sends = await db.sends.count_documents({"email": {"$in": emails}, "status": {"$nin": ["failed", "sending"]}}) if emails else 0
    last_send = await db.sends.find_one({"email": {"$in": emails}, "status": {"$nin": ["failed", "sending"]}}, {"_id": 0, "sent_at": 1},
                                        sort=[("sent_at", -1)]) if emails else None
    replies: Counter = Counter()
    if emails:
        async for r in db.reply_log.find({"email": {"$in": emails}}, {"_id": 0, "label": 1}):
            replies[r.get("label") or "other"] += 1
    # EchoLocate's gate G1 on this account: an open deal, a customer or a recent loss stops automated outreach.
    full = await db.crm_companies.find_one({"id": acc["id"]}, {"_id": 0, "extra": 0}) if acc else None
    blocked, warn = await crm.gate_findings(None, {"crm": crm.radar_summary(full)}) if full else ([], [])
    if (await crm.scope_for(user))["scope"] != "all":  # the deal behind a stop may be someone else's: say why, not which
        blocked = [b.split(":")[0].split(" (")[0] for b in blocked]
    return {"ok": True, "account": {"id": acc["id"], "name": acc.get("name")} if acc else None, "people": len(people), "with_email": len(emails),
            "sequences": dict(Counter(e.get("status") for e in enr)),
            "enrollments": [{"contact": names.get((e.get("email") or "").lower()), **{k: e.get(k) for k in ("sequence_name", "status", "step_index", "updated_at")}}
                            for e in enr[:10]],
            "emails_sent": sends, "last_sent_at": (last_send or {}).get("sent_at"), "replies": dict(replies),
            "outreach_stopped": blocked, "warnings": warn, "_summary": f"Checked outreach to {len(emails)} people"}


@_tool("list_tasks", "Tasks: yours by default (or a rep's in your team), with how many are overdue, due today and this week.",
       {"due": {"type": "string", "enum": ["overdue", "today", "week", "later", "none"]}, "owner": {"type": "string", "description": "me (default), all or an email"},
        "status": {"type": "string", "enum": ["open", "done", "all"]}, "deal_id": {"type": "string"}, "company_id": {"type": "string"}},
       status="Reading tasks…", objects=(r"\btasks?\b", r"\bto ?dos?\b", r"\bfollow[- ]?ups?\b", r"\bdue\b"),
       examples=("what tasks are overdue", "my tasks this week", "what is due today"))
async def t_tasks(args: dict, user: dict) -> dict:
    import crm_work
    res = await crm_work.list_tasks(user=user, status=args.get("status") or "open", owner=args.get("owner"), due=args.get("due"), deal_id=args.get("deal_id"),
                                    company_id=args.get("company_id"), contact_id=None, limit=25)
    tasks = [{k: t.get(k) for k in ("id", "title", "type", "due_at", "priority", "status", "bucket", "owner_email", "deal_id", "deal_name", "company_id",
                                    "company_name") if t.get(k) not in (None, "")} for t in res["tasks"]]
    return {"ok": True, "tasks": tasks, "total": res["total"], "counts": res["counts"], "today": res["today"],
            "_records": _records("deal", [{"id": t.get("deal_id"), "name": t.get("deal_name")} for t in res["tasks"] if t.get("deal_id")]),
            "_summary": f"Read {res['total']} tasks"}


VIEWS = {"pipeline": "/admin/crm/pipeline", "board": "/admin/crm/pipeline", "forecast": "/admin/crm/pipeline", "compare": "/admin/crm/compare",
         "accounts": "/admin/crm/accounts", "contacts": "/admin/crm/contacts", "tasks": "/admin/crm/tasks", "signals": "/admin/crm/home",
         "data": "/admin/crm/data", "reports": "/admin/crm/reports"}


@_tool("open_view", "Give the person a link that opens a CRM screen with filters set: the pipeline list or board, forecast, Compare (from a "
       "query_crm result's ref), accounts, contacts, tasks, data queues. Opening a view changes nothing.",
       {"view": {"type": "string", "enum": list(VIEWS)}, "filters": {"type": "object", "description": "Filter name -> value (several values separated by |)"},
        "ref": {"type": "string", "description": "For compare: the ref of a query_crm result to open in Compare"},
        "label": {"type": "string", "maxLength": 80}},
       required=("view",), core=True, status="Preparing the view…",
       examples=("open these deals in the pipeline", "show me this in compare", "open my tasks", "take me to the board"))
async def t_open_view(args: dict, user: dict) -> dict:
    # The ref is resolved by the agent (Turn._call) into `_query` before this runs.
    view = args["view"]
    params = {k: (v if isinstance(v, str) else "|".join(map(str, v)) if isinstance(v, list) else json.dumps(v) if isinstance(v, dict) else str(v))
              for k, v in (args.get("filters") or {}).items() if v not in (None, "", [])}
    if view in ("board", "forecast"):
        params["view"] = view
    link = VIEWS[view]
    if view == "compare" and args.get("_query"):
        params["query"] = json.dumps(args["_query"], separators=(",", ":"))
    if params:
        link += "?" + urlencode(params, quote_via=quote)
    label = args.get("label") or f"Open {view}"
    return {"ok": True, "link": link, "label": label, "_open": {"type": "open", "label": label, "link": link}, "_summary": "Prepared a link"}


# --- Actions (write tools: dry run here, confirmed by the person in the UI) ------------------------------------------------------------

async def _entity_problems(args: dict, user: dict) -> Tuple[List[str], dict]:
    import crm_links
    names: dict = {}
    problems: List[str] = []
    for obj, key in (("deal", "deal_id"), ("company", "company_id"), ("contact", "contact_id")):
        if args.get(key):
            try:
                d = await crm_links._get(obj, args[key], user, {"_id": 0, "id": 1, "name": 1, "owner": 1, "account_owner": 1, "company_id": 1})
                names[obj] = d.get("name")
            except HTTPException:
                problems.append(f"You can't see that {'account' if obj == 'company' else obj} ({args[key]}), or it doesn't exist")
    return problems, names


def _parse(model, vals: dict) -> Tuple[Optional[Any], List[str]]:
    try:
        return model(**vals), []
    except ValidationError as exc:
        return None, [f"{'.'.join(str(x) for x in e.get('loc') or ()) or 'value'}: {e.get('msg')}" for e in exc.errors()[:3]]


async def v_save_report(args: dict, ctx: tr.Ctx) -> dict:
    q = args.get("query")
    if not isinstance(q, dict):
        return {"problems": ["Give the query to save (or the ref of a query_crm result)"]}
    parsed, problems = _parse(mx.QueryIn, q)
    preview = {"name": args.get("name"), "shared": bool(args.get("shared")), "description": args.get("description")}
    if parsed:
        s, e = mx.resolve_range(parsed.date_range)
        preview.update({"measures": [mx.QUERY_MEASURES[m][1] for m in parsed.measures], "group_by": mx.GROUPS[parsed.group_by],
                        "filters": parsed.filters, "period": {"start": s, "end": e}, "compare": len(parsed.compare)})
    if await _db().crm_reports.find_one({"owner_id": ctx.user["id"], "name": args.get("name")}, {"_id": 1}):
        problems.append("You already have a report with this name")
    return {"problems": problems, "preview": preview}


async def v_task(args: dict, ctx: tr.Ctx) -> dict:
    import crm_work
    body, problems = _parse(crm_work.TaskIn, {k: v for k, v in args.items() if v is not None})
    more, names = await _entity_problems(args, ctx.user)
    problems += more
    me = (ctx.user.get("email") or "").lower()
    owner = (args.get("owner_email") or me).lower()
    emails = await crm_work.scope_emails(ctx.user)
    if emails is not None and owner not in emails:
        problems.append("You can give tasks to yourself and your team only")
    preview = {"title": args.get("title"), "type": args.get("type") or "todo", "due": args.get("due_at"), "priority": args.get("priority") or "medium",
               "owner": owner, **{f"{k}_name": v for k, v in names.items()}}
    return {"problems": problems, "preview": preview}


async def v_note(args: dict, ctx: tr.Ctx) -> dict:
    import crm_work
    if not (args.get("deal_id") or args.get("company_id") or args.get("contact_id")):
        return {"problems": ["Say which deal, account or contact the note is about"]}
    _, problems = _parse(crm_work.ActivityIn, {k: v for k, v in args.items() if v is not None})
    more, names = await _entity_problems(args, ctx.user)
    return {"problems": problems + more, "preview": {"type": args.get("type") or "note", "text": args.get("text"), **{f"{k}_name": v for k, v in names.items()}}}


def _reminder_task(args: dict) -> dict:
    return {"type": "todo", "title": ("Reminder: " + (args.get("text") or "").strip())[:200], "due_at": args.get("at"), "priority": "medium",
            **{k: args[k] for k in ("deal_id", "company_id", "contact_id") if args.get(k)}}


async def v_reminder(args: dict, ctx: tr.Ctx) -> dict:
    res = await v_task(_reminder_task(args), ctx)
    if args.get("at") and args["at"][:10] < _today():
        res["problems"].append("The reminder date is in the past")
    return res


ENTITY_PROPS = {"deal_id": {"type": "string", "maxLength": 80}, "company_id": {"type": "string", "maxLength": 80, "description": "Account id"},
                "contact_id": {"type": "string", "maxLength": 80}}


@_tool("propose_report", "Propose saving a report from a query_crm (pass its ref, or the query) so it opens in Compare and can be shared. "
       "Nothing is saved until the person confirms.",
       {"name": {"type": "string", "minLength": 1, "maxLength": 120}, "description": {"type": "string", "maxLength": 500}, "shared": {"type": "boolean"},
        "ref": {"type": "string", "description": "The ref of a query_crm result (e.g. r1)"}, "query": {"type": "object"}},
       required=("name",), access="write", validate=v_save_report, min_level="view", status="Preparing the report…",
       objects=(r"\breports?\b",), examples=("create a report of open archiving deals in EMEA over 100k", "save this as a report", "make a report of won deals by rep"))
async def a_save_report(args: dict, user: dict) -> dict:
    import crm
    body = crm.ReportIn(name=args["name"], description=args.get("description"), shared=bool(args.get("shared")), query=mx.QueryIn(**args["query"]))
    r = await crm.create_report(body, user)
    return {"ok": True, "report": {"id": r["id"], "name": r["name"]}, "link": f"/admin/crm/compare?report={r['id']}"}


@_tool("propose_task", "Propose a task (call, email, meeting or to-do) for the person or someone in their team, optionally on a deal, account "
       "or contact. Nothing is created until the person confirms.",
       {"title": {"type": "string", "minLength": 1, "maxLength": 200}, "type": {"type": "string", "enum": ["call", "email", "meeting", "todo"]},
        "due_at": {"type": "string", "description": "YYYY-MM-DD"}, "priority": {"type": "string", "enum": ["high", "medium", "low"]},
        "owner_email": {"type": "string", "maxLength": 200}, "notes": {"type": "string", "maxLength": 2000}, **ENTITY_PROPS},
       required=("title",), access="write", validate=v_task, roles=("sales",), status="Preparing the task…", objects=(r"\btasks?\b",),
       examples=("create a task to call the champion tomorrow", "add a follow-up task on this deal", "remind Pat to send the proposal"))
async def a_create_task(args: dict, user: dict) -> dict:
    import crm_work
    t = await crm_work.create_task(crm_work.TaskIn(**{k: v for k, v in args.items() if v is not None}), user)
    return {"ok": True, "task": {k: t.get(k) for k in ("id", "title", "due_at", "owner_email")}, "link": f"/admin/crm/tasks?task={t['id']}"}


@_tool("propose_note", "Propose a follow-up note (or a logged call, email or meeting) on a deal, account or contact, written for the person "
       "to check. Nothing is saved until they confirm.",
       {"text": {"type": "string", "minLength": 1, "maxLength": 5000}, "type": {"type": "string", "enum": ["note", "call", "email", "meeting"]}, **ENTITY_PROPS},
       required=("text",), access="write", validate=v_note, roles=("sales",), status="Drafting the note…", objects=(r"\bnotes?\b", r"\bfollow[- ]?up\b"),
       examples=("draft a follow-up note on this deal", "log a note that the customer asked for pricing", "write up the call"))
async def a_draft_note(args: dict, user: dict) -> dict:
    import crm_work
    a = await crm_work.create_activity(crm_work.ActivityIn(**{k: v for k, v in args.items() if v is not None}), user)
    target = next(((o, args[k]) for o, k in (("deal", "deal_id"), ("contact", "contact_id"), ("company", "company_id")) if args.get(k)), None)
    return {"ok": True, "activity": {k: a.get(k) for k in ("id", "type", "at")}, "link": LINKS[target[0]].format(target[1]) if target else None}


@_tool("propose_reminder", "Propose a reminder for the person on a date (a to-do task due that day, optionally on a deal, account or contact). "
       "Nothing is set until they confirm.",
       {"text": {"type": "string", "minLength": 1, "maxLength": 180}, "at": {"type": "string", "description": "YYYY-MM-DD"}, **ENTITY_PROPS},
       required=("text", "at"), access="write", validate=v_reminder, roles=("sales",), status="Preparing the reminder…", objects=(r"\bremind",),
       examples=("remind me on Friday to chase the contract", "set a reminder for next Monday", "remind me in two weeks about this account"))
async def a_set_reminder(args: dict, user: dict) -> dict:
    import crm_work
    t = await crm_work.create_task(crm_work.TaskIn(**_reminder_task(args)), user)
    return {"ok": True, "task": {k: t.get(k) for k in ("id", "title", "due_at")}, "link": f"/admin/crm/tasks?task={t['id']}"}


ACTION_TOOLS = ("propose_report", "propose_task", "propose_note", "propose_reminder")
ACTION_LABELS = {"propose_report": "Save report", "propose_task": "Create task", "propose_note": "Save note",
                 "propose_reminder": "Set reminder"}
WRITE_INTENT = re.compile(r"\b(create|save|make|add|set( up)?|remind|schedule|draft|write( up)?|log|book|assign|note down)\b", re.I)

CHART_SCHEMA = {"type": "function", "function": {
    "name": "make_chart",
    "description": "Show a chart of a tool result's exact data. Give the ref of a query_crm, get_forecast, get_quota_pace, get_movement, get_board, "
                   "list_deals or get_data_health result. Types: bar, line, stacked, funnel, waterfall, pie.",
    "parameters": {"type": "object", "properties": {"ref": {"type": "string"}, "type": {"type": "string", "enum": ["bar", "line", "stacked", "funnel", "waterfall", "pie"]},
                                                    "title": {"type": "string", "maxLength": 80},
                                                    "measures": {"type": "array", "items": {"type": "string"}, "description": "Which values to plot (default: the first)"}},
                   "required": ["ref"], "additionalProperties": False}}}


# --- Charts --------------------------------------------------------------------------------------------------------------------------

def build_chart(tool: str, out: dict, kind: Optional[str] = None, title: Optional[str] = None, measures: Optional[List[str]] = None) -> Optional[dict]:
    """A chart spec (rendered by the UI with recharts) built from a tool result's own data, so every point is exact."""
    series: List[dict] = []
    data: List[dict] = []
    default = "bar"
    if tool == "query_crm":
        ms = [m for m in (measures or []) if any(x["key"] == m for x in out["measures"])] or [out["measures"][0]["key"]]
        meta = {m["key"]: m for m in out["measures"]}
        panes = [p.get("label") or f"Pane {i + 1}" for i, p in enumerate(out.get("panes") or [{}])]
        for m in ms:
            series.append({"key": m, "label": meta[m]["label"] + (f" ({panes[0]})" if len(panes) > 1 else ""), "money": meta[m]["money"], "rate": meta[m]["rate"]})
            for i, lbl in enumerate(panes[1:]):
                series.append({"key": f"{m}__{i + 1}", "label": f"{meta[m]['label']} ({lbl})", "money": meta[m]["money"], "rate": meta[m]["rate"]})
        for r in out.get("rows") or []:
            pt = {"label": r["label"]}
            for m in ms:
                pt[m] = r["values"].get(m)
                for i, c in enumerate(r.get("compare") or []):
                    pt[f"{m}__{i + 1}"] = c.get(m)
            data.append(pt)
        default = "line" if out.get("group_by") in ("month", "quarter", "year") else "bar"
        title = title or ", ".join(meta[m]["label"] for m in ms) + (f" by {mx.GROUPS.get(out.get('group_by'), '').lower()}" if out.get("group_by") != "none" else "")
    elif tool == "get_forecast":
        keys = measures or ["won", "commit", "best_case", "weighted"]
        series = [{"key": k, "label": k.replace("_", " ").capitalize(), "money": True} for k in keys]
        data = [{"label": m["month"], **{k: m.get(k) for k in keys}} for m in out.get("by_month") or []]
        default, title = "stacked", title or f"Forecast by month, {out['period']['label']}"
    elif tool == "get_quota_pace":
        series = [{"key": "attainment", "label": "Attainment", "rate": True}]
        data = [{"label": r["owner"], "attainment": r.get("attainment")} for r in out.get("reps") or [] if r.get("attainment") is not None]
        title = title or "Quota attainment by rep"
    elif tool == "get_movement":
        steps = (out.get("weighted_waterfall") or {}).get("steps") or []
        if steps:
            series = [{"key": "amount", "label": "Weighted value", "money": True}]
            data = [{"label": s["label"], "amount": s["amount"]} for s in steps]
        else:
            series = [{"key": "amount", "label": "Open pipeline", "money": True}]
            data = [{"label": s["label"], "amount": s["amount"]} for s in out.get("waterfall") or []]
        default, title = "waterfall", title or "What moved"
    elif tool == "get_board":
        keys = measures or ["amount", "weighted"]
        series = [{"key": k, "label": k.capitalize(), "money": True} for k in keys]
        data = [{"label": c["label"], **{k: c.get(k) for k in keys}} for c in out.get("columns") or [] if c.get("group") == "open"]
        default, title = "funnel", title or "Open pipeline by stage"
    elif tool == "list_deals":
        series = [{"key": "amount", "label": "Amount", "money": True}]
        data = [{"label": d["name"], "amount": d.get("amount"), "id": d["id"]} for d in out.get("deals") or []]
        title = title or "Deals"
    elif tool == "get_data_health":
        series = [{"key": "pct", "label": "Share of deals", "rate": True}]
        data = [{"label": i["label"], "pct": i["pct"]} for i in out.get("items") or []]
        title = title or "Data health"
    else:
        return None
    if not data:
        return None
    return {"id": _id()[:8], "type": kind or default, "title": title, "x": "label", "series": series, "data": data[:50]}


# --- Number verification ----------------------------------------------------------------------------------------------------------

_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mm": 1e6, "million": 1e6, "bn": 1e9, "b": 1e9, "billion": 1e9}
_NUM = re.compile(r"(?<![\w.#/\-])(-)?([$€£])?\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:\s?(k|K|mm|MM|m|M|bn|B|million|billion|thousand)\b)?(\s?%| ?percent\b)?")
_STRIP = [
    re.compile(r"\]\([^)]*\)"),                                  # markdown link targets (ids, query strings)
    re.compile(r"`[^`]*`"),                                       # code spans
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+Z?)?\b"),      # ISO dates and times
    re.compile(r"\b\d{4}-(?:Q[1-4]|W\d{2}|\d{2})\b"),            # 2026-Q4, 2026-W51, 2026-11
    re.compile(r"\b(?:Q[1-4]|H[12]|FY\s?\d{2,4})\b", re.I),
    re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?\b", re.I),
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?(?:\s+\d{4})?\b", re.I),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(r"^\s*\d+[.)]\s", re.M),                          # list numbering
]


class Num:
    __slots__ = ("text", "value", "tol", "prec", "pct", "money")

    def __init__(self, text: str, value: float, tol: float, prec: float, pct: bool, money: bool):
        self.text, self.value, self.tol, self.prec, self.pct, self.money = text, value, tol, prec, pct, money

    @property
    def exact(self) -> bool:
        """Written precisely enough ("$55,000", "36%") to be checked as a sum, difference or share of two figures."""
        return self.prec <= max(abs(self.value) * 0.001, 0.5)


def extract_numbers(text: str) -> List[Num]:
    """The figures an answer states, with how precisely each is written ("$1.2M" is anything that rounds to it)."""
    t = text or ""
    for rx in _STRIP:
        t = rx.sub(" ", t)
    out = []
    for m in _NUM.finditer(t):
        neg, cur, whole, dec, suf, pct = m.groups()
        digits = whole.replace(",", "")
        v = float(digits + ("." + dec if dec else ""))
        mult = _MULT.get((suf or "").lower(), 1.0)
        is_pct = bool(pct)
        money = bool(cur) or bool(suf)
        if not money and not is_pct and not dec:
            if v < 10:
                continue  # "top 5", "3 deals": too small to tell a figure from ordinary words
            if 1990 <= v <= 2100 and "," not in whole:
                continue  # a year
        decimals = len(dec or "")
        value = v * mult
        prec = 0.5 * (10 ** -decimals) * mult
        out.append(Num(m.group(0).strip(), value, max(prec, abs(value) * 0.005, 0.005), prec, is_pct, money))
    return out


GROUP_MAX = 80


class Known:
    """Every figure the model was given this turn (tool results, the question, the thread, the context), for checking an
    answer. Figures that sit side by side in one result (a won amount and its quota, commit and best case) form a group:
    a sum, difference or percentage of two figures of one group counts as given."""

    def __init__(self) -> None:
        self.values: List[float] = []
        self._sorted: Optional[List[float]] = None
        self.groups: List[List[float]] = []
        self.free: List[float] = []      # the question, earlier answers and the context: one group

    def _value(self, v: float) -> Optional[float]:
        f = abs(float(v))
        if f != f or f == float("inf"):
            return None
        self.values.append(f)
        self._sorted = None
        return f

    def add_text(self, text: str) -> None:
        for n in extract_numbers(text or ""):
            f = self._value(n.value)
            if f is not None and len(self.free) < GROUP_MAX:
                self.free.append(f)

    def add(self, v: Any) -> None:
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, (int, float)):
            self._value(v)
        elif isinstance(v, str):
            for n in extract_numbers(v):
                self._value(n.value)
            for m in re.finditer(r"\d+(?:\.\d+)?", v):
                self._value(float(m.group(0)))
        elif isinstance(v, dict):
            group = [abs(float(x)) for x in v.values() if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if len(group) >= 2:
                self.groups.append(group[:GROUP_MAX])
            for x in v.values():
                self.add(x)
        elif isinstance(v, (list, tuple)):
            self._value(len(v))
            group = [abs(float(x)) for x in v if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if len(group) >= 2:
                self.groups.append(group[:GROUP_MAX])
            for x in v:
                self.add(x)

    def _near(self, target: float, tol: float) -> bool:
        if self._sorted is None:
            self._sorted = sorted(set(self.values))
        s = self._sorted
        i = bisect_left(s, target - tol)
        return i < len(s) and s[i] <= target + tol

    def supports(self, n: Num) -> bool:
        v = abs(n.value)
        if n.pct:
            tol = max(n.prec, 0.05)
            if self._near(v, max(n.tol, 0.05)) or self._near(v / 100, max(n.tol, 0.05) / 100):
                return True
        elif self._near(v, n.tol):
            return True
        if not n.exact:
            return False
        tol = max(n.prec, v * 0.0005) if not n.pct else max(n.prec, 0.05)
        for g in self.groups + [self.free]:
            for i, a in enumerate(g):
                for b in g[i + 1:]:
                    if n.pct:
                        for x, y in ((a, b), (b, a)):
                            if y and (abs(x / y * 100 - v) <= tol or abs((x - y) / y * 100 - v) <= tol):
                                return True
                    elif abs(abs(a - b) - v) <= tol or abs(a + b - v) <= tol:
                        return True
        return False


def verify(answer: str, known: Known) -> List[str]:
    """The figures in an answer that are not in this turn's tool results (nor a sum, difference or percentage of two)."""
    bad = []
    for n in extract_numbers(answer):
        if not known.supports(n) and n.text not in bad:
            bad.append(n.text)
    return bad


# --- Caveats and record chips --------------------------------------------------------------------------------------------------------

def caveats(blocks: List[dict]) -> Tuple[List[str], Optional[dict]]:
    """The data-quality notes for an answer, from the `quality` blocks of the results it used."""
    blocks = [b for b in blocks if isinstance(b, dict) and "included" in b]
    if not blocks:
        return [], None
    q = mx.merge_quality(*blocks)
    out = []
    line = f"Based on {q['included']:,} deals"
    excl = {k: v for k, v in (q.get("excluded") or {}).items() if k != "overdue" and v}
    if excl:
        line += f"; {sum(excl.values()):,} left out (" + ", ".join(f"{(q['reasons'].get(k) or k).lower()}: {v:,}" for k, v in excl.items()) + ")"
    out.append(line + ".")
    if (q.get("excluded") or {}).get("overdue"):
        out.append(f"{q['excluded']['overdue']:,} open deals have a close date in the past and are left out of open pipeline.")
    if q.get("assumed_usd"):
        out.append(f"{q['assumed_usd']:,} amounts have no currency and are counted as USD.")
    if q.get("unconfirmed_lines"):
        out.append(f"{q['unconfirmed_lines']:,} deals have product lines that are not confirmed yet.")
    if q.get("ambiguous_links"):
        out.append(f"{q['ambiguous_links']:,} deals are not on a confirmed account.")
    return out, q


def _quality_blocks(out: dict) -> List[dict]:
    blocks = []
    if isinstance(out.get("quality"), dict):
        blocks.append(out["quality"])
    return blocks


def referenced(answer: str, records: Dict[Tuple[str, str], dict], cap: int = 12) -> List[dict]:
    """The records an answer names or links, in the order it mentions them."""
    low = (answer or "").lower()
    found = []
    for r in records.values():
        pos = low.find(f"/{r['id'].lower()}")
        if pos < 0 and len(r["name"]) >= 4:
            m = re.search(r"(?<![\w])" + re.escape(r["name"].lower()) + r"(?![\w])", low)
            pos = m.start() if m else -1
        if pos >= 0:
            found.append((pos, r))
    found.sort(key=lambda x: x[0])
    seen, out = set(), []
    for _, r in found:
        if (r["obj"], r["id"]) not in seen:
            seen.add((r["obj"], r["id"]))
            out.append(r)
    return out[:cap]


# --- The prompt -----------------------------------------------------------------------------------------------------------------------

SYSTEM = """You are Sol for CRM, the sales assistant inside MarkHub for Solix Technologies staff. You answer questions about the live CRM: deals, accounts (one company in one country), companies (a group of accounts), contacts, pipeline, forecast, quota, signals, tasks and activity.

How you work:
1. Every fact comes from the tools. Never guess or invent a number, name or date. Every figure in your answer must appear in a tool result of this turn; you may add or subtract two figures you were given, or give one as a percentage of another. If the tools don't have it, say so plainly.
2. Plan, then call tools. Call several at once when they don't depend on each other. Search for a record's id before reading it. At most 8 rounds of tool calls.
3. Use query_crm for any total, count, rate, ranking, breakdown or comparison. For "vs last quarter", "vs last year" or side by side questions, use compare panes and read the deltas.
4. You only see what this person may see. If something is not found, say it is not in their view; never hint that it exists.
5. Amounts are USD. Write them like $1,234,567 or $1.2M and rates like 42%. Write dates like 18 Dec 2026.
6. When a result has a quality block that matters (deals left out, amounts assumed USD, unconfirmed product lines or accounts), say so in one short line.
7. Link the records you mention: [Name](/admin/crm/deals/ID), [Name](/admin/crm/accounts/ID), [Name](/admin/crm/companies/ID), [Name](/admin/crm/contacts/ID).
8. For a chart, call make_chart with the ref of a result (for example "r1"). Never draw charts in text. Use a short markdown table when comparing more than three things.
9. You can only propose changes, with the propose_* tools: save a report, create a task, draft a note, set a reminder. They change nothing until the person presses Confirm, so say "I've prepared it: press Confirm to save it", never that it is done. You cannot edit or delete records. To open a screen, use open_view.
10. Be brief and direct: the answer first, then the detail that supports it. Plain words, no jargon.
11. People open you from any MarkHub screen. Questions about how to use MarkHub (where something is, what a screen does, how to do a task) are answered from the MarkHub guide below, with a link to the screen. Questions about selling, wording an email or a call plan are welcome too; keep those free of invented figures. Anything about the CRM's records or numbers still comes from the tools.

## MarkHub guide
- [Dashboard](/admin): the day at a glance across marketing and sales, with the CRM pipeline and "Where pipeline comes from" (inbound leads, CRM contacts and deals by lead source, open pipeline, won and win rate per source).
- [Journey](/admin/pipeline): signal to sales end to end. [Radar](/admin/radar) finds and qualifies accounts (to do, new for you, ready for outreach, deep-dive review, territories, setup and sources). CRM accounts with deals and customers are in Radar too, with their CRM contacts; the "CRM status" filter shows customers (cross-sell), open deals, accounts to win back (closed lost or no opportunity) and accounts not in the CRM. Open deals and customers never get cold outreach. [Outbound](/admin/outbound) holds contacts, approvals, sequences, deliverability and channels, replies, reply review, compliance and health. [Leads](/admin/leads) is the hand-off: MQL, SAL, SQL and beyond.
- Sales CRM: [Home](/admin/crm) (my day, team, overview), [Pipeline](/admin/crm/pipeline) (board, list, forecast; drag a card to change stage), [Accounts](/admin/crm/accounts) (one company in one country; a company groups its accounts across geographies), [Contacts](/admin/crm/contacts), [Tasks](/admin/crm/tasks), [Activity](/admin/crm/activity), [Reports](/admin/crm/reports) (revenue, report builder, movement, saved reports), [Compare](/admin/crm/compare) (side-by-side panes with any filter and period), [Data & sync](/admin/crm/data) (data health, needs-linking queue, Digiprise import and connection), [CRM settings](/admin/crm/settings) (pipelines and stage percentages, products, weighting, quotas, notifications).
- New deal: the New button on any CRM screen. A deal sits on one account, has a primary contact, and needs a value for each product line from the qualified stage on. Its weighted value is the stage percentage of each line, tuned per product line and rep.
- Inbound: [Form inbox](/admin/inbox), [Sol chats](/admin/conversations) (website visitor chats and Sol control), [Events](/admin/events). Content and web: [Content](/admin/content), [SEO](/admin/seo), [Website](/admin/website), [Migrate](/admin/migrate). Workspace: [AI tools](/admin/tools), [Settings](/admin/settings).
- Shortcuts: Ctrl+K (Cmd+K) jumps to any screen; Ctrl+J (Cmd+J) opens Sol."""
PROMPT_VERSION = llm_log.version("crm_copilot", SYSTEM)
RETRY = ("(Automatic check) These figures in your answer are not in this turn's tool results: {bad}. Use only figures from tool results "
         "(call a tool if you need one), or leave the figure out, and answer again.")


async def context_block(user: dict, focus: Optional[dict], page: Optional[dict] = None) -> Tuple[str, List[float]]:
    import crm
    import crm_insights
    today = _today()
    s, e, label = crm_insights.resolve_period("this_quarter", today)
    sc = await crm.scope_for(user)
    scope = {"all": "all deals", "team": "their team's deals (" + ", ".join(sc["owners"][:12]) + ")", "own": "only their own deals"}.get(sc["scope"], sc["scope"])
    quota = None
    if sc.get("me"):
        _, quota = await crm_insights.quotas(s, e, [sc["me"]])
    lines = [f"Today is {datetime.fromisoformat(today).strftime('%A')} {today}. This quarter is {label} ({s} to {e}).",
             f"You are helping {user.get('name') or user.get('email')} (role {user.get('role')}" + (f", {user['seniority']}" if user.get("seniority") else "") +
             f"). In the CRM they are {sc.get('me') or 'not a named rep'} and see {scope}.",
             f"Their quota this quarter: ${quota:,.0f}." if quota else "They have no quota set for this quarter."]
    if focus:
        lines.append(f"They are looking at {focus['obj'].replace('company', 'account').replace('organization', 'company')} {focus.get('name')!r} "
                     f"(id {focus['id']}).")
    if page and (page.get("title") or page.get("path")):
        where = " ".join(re.sub(r"[^\w /&·.,?=-]", "", page.get(k) or "")[:120] for k in ("title", "path")).strip()
        lines.append(f"They are on the MarkHub screen: {where}.")
    return "\n".join(lines), [x for x in (quota,) if x]


async def _focus(user: dict, ctx_in: Optional["Focus"]) -> Optional[dict]:
    if not ctx_in:
        return None
    import crm_links
    try:
        d = await crm_links._get(ctx_in.obj, ctx_in.id, user, {"_id": 0, "id": 1, "name": 1, "owner": 1, "account_owner": 1, "company_id": 1})
    except HTTPException:
        return None
    return {"obj": ctx_in.obj, "id": d["id"], "name": d.get("name")}


# --- One turn --------------------------------------------------------------------------------------------------------------------------

class Turn:
    """One question answered: routing, the tool loop, verification, and everything the answer carries."""

    def __init__(self, user: dict, question: str, *, history: Optional[List[dict]] = None, focus: Optional[dict] = None,
                 complete: Optional[Callable[[list, Optional[list]], Awaitable[dict]]] = None, thread_id: Optional[str] = None):
        self.user = user
        self.question = question
        self.history = history or []
        self.focus = focus
        self.page: Optional[dict] = None  # the MarkHub screen the question was asked from
        self.complete = complete
        self.thread_id = thread_id
        self.ctx = tr.Ctx(surface=SURFACE, user=user, mode="write", extra={"thread_id": thread_id})
        self.raw: Dict[str, Tuple[str, dict]] = {}       # ref -> (tool, full result)
        self.known = Known()
        self.records: Dict[Tuple[str, str], dict] = {}
        self.charts: List[dict] = []
        self.actions: List[dict] = []
        self.qualities: List[dict] = []
        self.tools_used: List[str] = []
        self.offered: List[str] = []
        self.retries = 0
        self.rounds = 0
        self.unverified: List[str] = []
        self.meta: dict = {}

    async def tools(self) -> List[dict]:
        must = ACTION_TOOLS if WRITE_INTENT.search(self.question) else ()
        picked, _ = await tr.REGISTRY.select(self.question, self.ctx, k=5, must=must)
        self.offered = [t.name for t in picked] + ["make_chart"]
        return [t.openai_schema() for t in picked] + [CHART_SCHEMA]

    async def _call(self, call: dict, ref: str) -> dict:
        name, args = call.get("name") or "", dict(call.get("arguments") or {})
        if name == "make_chart":
            src = self.raw.get(args.get("ref") or "")
            if not src:
                return {"ok": False, "error": f"No result with ref {args.get('ref')!r} in this turn"}
            chart = build_chart(src[0], src[1], args.get("type"), args.get("title"), args.get("measures"))
            if not chart:
                return {"ok": False, "error": "That result has nothing to chart"}
            self.charts.append(chart)
            return {"ok": True, "chart_id": chart["id"], "points": len(chart["data"]), "note": "The chart is shown with your answer."}
        tool = tr.REGISTRY.get(name)
        if not tool or SURFACE not in tool.surfaces:
            return {"ok": False, "error": f"There is no tool called {name}"}
        if args.get("ref") and name in ("propose_report", "open_view"):
            src = self.raw.get(args["ref"])
            if not src or src[0] != "query_crm":
                return {"ok": False, "error": f"No query_crm result with ref {args['ref']!r} in this turn"}
            args.pop("ref")
            if name == "propose_report":
                args["query"] = src[1].get("_payload")
            else:
                args = {**args, "_query": src[1].get("_payload")}
        if tool.access != "read":
            return await self._propose(tool, args)
        try:
            if name == "open_view":  # `_query` is internal: not part of the schema check
                q = args.pop("_query", None)
                why = await tr.REGISTRY.check(tool, self.ctx)
                if why:
                    raise tr.PolicyError(why)
                problems = tr.check_args(tool.parameters, args)
                out = await t_open_view({**args, "_query": q}, self.user) if not problems else {"ok": False, "error": "; ".join(problems)}
                await tr.audit("execute", self.ctx, name, args, ok=out.get("ok", True))
            else:
                out = await tr.REGISTRY.execute(name, args, self.ctx)
        except tr.PolicyError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - one broken tool must not end the turn
            logger.exception("copilot tool %s failed", name)
            return {"ok": False, "error": f"{name} failed: {exc.__class__.__name__}"}
        return out if isinstance(out, dict) else {"ok": True, "result": out}

    async def _propose(self, tool: tr.Tool, args: dict) -> dict:
        try:
            dry = await tr.REGISTRY.dry_run(tool.name, args, self.ctx)
        except tr.PolicyError as exc:
            return {"ok": False, "error": str(exc)}
        action = {"id": _id()[:12], "type": "confirm", "tool": tool.name, "label": ACTION_LABELS.get(tool.name, tool.name), "args": args,
                  "preview": dry.get("preview"), "problems": dry.get("problems") or [], "status": "pending" if dry.get("ok") else "invalid",
                  "confirm_token": dry.get("confirm_token"), "expires_at": dry.get("expires_at")}
        self.actions.append(action)
        if not dry.get("ok"):
            return {"ok": False, "proposed": False, "problems": action["problems"],
                    "note": "This can't be prepared as asked. Tell the person why, in plain words."}
        return {"ok": True, "proposed": True, "action_id": action["id"], "preview": action["preview"],
                "note": "Nothing has changed yet. The person sees a Confirm button for this; tell them what you prepared and to press Confirm."}

    async def _model(self, messages: list, tools: Optional[list]) -> dict:
        t0 = time.monotonic()
        res: dict = {}
        ok, outcome = True, ""
        try:
            res = await self.complete(messages, tools) or {}
            outcome = "tool_calls" if res.get("calls") else "answer"
            return res
        except Exception as exc:
            ok, outcome = False, str(exc)[:200]
            raise
        finally:
            if res.get("provider"):
                self.meta = {"provider": res.get("provider"), "model": res.get("model")}
            await llm_log.record("crm_copilot", prompt_version=PROMPT_VERSION, provider=res.get("provider"), model=res.get("model"),
                                 ms=round((time.monotonic() - t0) * 1000), ok=ok, outcome=outcome,
                                 ref={"thread_id": self.thread_id, "user_id": self.user.get("id"), "round": self.rounds})

    def _take(self, name: str, ref: str, args: dict, out: dict) -> dict:
        """Record a tool's result (refs, records, quality, figures) and return what the model sees."""
        for r in out.pop("_records", None) or []:
            self.records.setdefault((r["obj"], r["id"]), r)
        opened = out.pop("_open", None)
        if opened:
            self.actions.append({"id": _id()[:12], **opened, "status": "ready"})
        summary = out.pop("_summary", None)
        payload = out.pop("_payload", None)
        self.raw[ref] = (name, {**out, **({"_payload": payload} if payload else {})})
        self.qualities += _quality_blocks(out)
        seen = {"ref": ref, **slim(out)}
        text = json.dumps(seen, default=str)
        if len(text) > RESULT_CHARS:
            seen = {"ref": ref, **slim(out, cap=8, text=200)}
            text = json.dumps(seen, default=str)
            if len(text) > RESULT_CHARS:
                seen = {"ref": ref, "ok": out.get("ok", True), "note": "The result was too long to show; narrow the question.",
                        **{k: out[k] for k in ("total", "totals", "quality") if k in out}}
        self.known.add(seen)
        self.known.add(args)
        seen["_summary"] = summary
        return seen

    def stored_actions(self) -> List[dict]:
        """Actions as kept on the thread: with the arguments and the confirmation token, which never leave the server."""
        return [{k: v for k, v in a.items() if k != "_sent" and v not in (None, "", [])} for a in self.actions]

    async def run(self) -> AsyncIterator[dict]:
        if self.complete is None:
            raise RuntimeError("No model")
        intro, ctx_numbers = await context_block(self.user, self.focus, self.page)
        tools = await self.tools()
        self.known.add_text(self.question)
        for x in ctx_numbers:
            self.known.add_text(f"{x}")
        for m in self.history:
            self.known.add_text(m.get("text") or "")
        messages: list = [{"role": "system", "content": f"{SYSTEM}\n\n## Context\n{intro}"}]
        for m in self.history[-HISTORY_MESSAGES:]:
            if m.get("role") in ("user", "assistant") and m.get("text"):
                messages.append({"role": m["role"], "content": m["text"][:2000]})
        messages.append({"role": "user", "content": self.question})
        yield {"event": "status", "text": "Thinking…"}
        answer = ""
        n = 0
        while True:
            allow = self.rounds < MAX_ROUNDS
            res = await self._model(messages, tools if allow else None)
            calls = [c for c in res.get("calls") or [] if c.get("name")] if allow else []
            if calls:
                self.rounds += 1
                messages.append({"role": "assistant", "content": res.get("text") or None, "tool_calls": [
                    {"id": c.get("id") or f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}}
                    for i, c in enumerate(calls)]})
                refs = []
                for c in calls:
                    n += 1
                    refs.append(f"r{n}")
                    self.tools_used.append(c["name"])
                    yield {"event": "status", "text": STATUS.get(c["name"], "Working…"), "tool": c["name"], "ref": refs[-1], "round": self.rounds}
                outs = await asyncio.gather(*[self._call(c, r) for c, r in zip(calls, refs)])
                for i, (c, ref, out) in enumerate(zip(calls, refs, outs)):
                    seen = self._take(c["name"], ref, dict(c.get("arguments") or {}), out)
                    summary = seen.pop("_summary", None)
                    yield {"event": "tool", "tool": c["name"], "ref": ref, "ok": seen.get("ok", True) is not False,
                           "summary": summary or ("Done" if seen.get("ok", True) is not False else (seen.get("error") or "Could not finish"))}
                    messages.append({"role": "tool", "tool_call_id": c.get("id") or f"call_{i}", "name": c["name"], "content": json.dumps(seen, default=str)})
                for a in self.actions:
                    if not a.get("_sent"):
                        a["_sent"] = True
                        yield {"event": "action", "action": public_action(a)}
                continue
            answer = (res.get("text") or "").strip()
            bad = verify(answer, self.known)
            if bad and self.retries < MAX_RETRIES:
                self.retries += 1
                yield {"event": "status", "text": "Checking the figures again…", "unverified": bad}
                messages.append({"role": "assistant", "content": answer})
                messages.append({"role": "user", "content": RETRY.format(bad=", ".join(bad))})
                continue
            self.unverified = bad
            break
        if not answer:
            answer = "I couldn't finish this one. Try asking it in a smaller step."
        if not self.charts:
            for ref, (tool, out) in self.raw.items():
                if tool == "query_crm" and len(out.get("rows") or []) >= 2:
                    chart = build_chart(tool, out)
                    if chart:
                        self.charts.append(chart)
                    break
        notes, quality = caveats(self.qualities)
        if self.unverified:
            notes.append("Some figures could not be checked against the data: " + ", ".join(self.unverified) + ".")
        for i in range(0, len(answer), 48):
            yield {"delta": answer[i:i + 48]}
        yield {"event": "answer", "text": answer, "charts": self.charts, "records": referenced(answer, self.records),
               "caveats": notes, "quality": quality, "actions": [public_action(a) for a in self.actions],
               "verified": not self.unverified, "unverified": self.unverified, "retries": self.retries, "tools": self.tools_used,
               "rounds": self.rounds, **self.meta}


def public_action(a: dict) -> dict:
    return {k: v for k, v in a.items() if k not in ("confirm_token", "args", "_sent")}


# --- Threads ---------------------------------------------------------------------------------------------------------------------------

async def _thread(thread_id: str, user: dict) -> dict:
    t = await _db().crm_copilot_threads.find_one({"id": thread_id, "user_id": user["id"]}, {"_id": 0})
    if not t:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return t


def _public_thread(t: dict) -> dict:
    msgs = []
    for m in t.get("messages") or []:
        m = dict(m)
        if m.get("actions"):
            m["actions"] = [public_action(a) for a in m["actions"]]
        msgs.append(m)
    return {**{k: t.get(k) for k in ("id", "title", "created_at", "updated_at")}, "messages": msgs}


def _compact(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if v not in (None, "", [], {}) and v is not False or k in ("verified",)}


class Focus(BaseModel):
    obj: Literal["deal", "company", "contact", "organization"]
    id: str = Field(min_length=1, max_length=80)


class Page(BaseModel):
    path: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=120)


class MessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: Optional[str] = Field(default=None, max_length=60)
    context: Optional[Focus] = None
    page: Optional[Page] = None


def _admit(user: dict) -> None:
    now = time.monotonic()
    key = user["id"]
    hits = [t for t in _recent.get(key, []) if now - t < RATE_WINDOW]
    if len(hits) >= RATE_MAX:
        raise HTTPException(status_code=429, detail="That's a lot of questions in a few minutes. Wait a moment and ask again.")
    if _inflight >= MAX_STREAMS or _per_user[key] >= PER_USER_STREAMS:
        raise HTTPException(status_code=503, detail="Sol for CRM is busy answering. Try again in a moment.")
    hits.append(now)
    _recent[key] = hits


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, default=str)}\n\n"


@router.get("/threads")
async def list_threads(user: dict = Depends(get_current_admin), limit: int = Query(50, ge=1, le=200)):
    """Your conversations with Sol for CRM, newest first (only yours)."""
    rows = await _db().crm_copilot_threads.aggregate([
        {"$match": {"user_id": user["id"]}}, {"$sort": {"updated_at": -1}}, {"$limit": limit},
        {"$project": {"_id": 0, "id": 1, "title": 1, "created_at": 1, "updated_at": 1, "message_count": {"$size": {"$ifNull": ["$messages", []]}}}}]).to_list(limit)
    return {"threads": rows, "retention_days": THREAD_DAYS}


@router.get("/threads/{thread_id}")
async def get_thread(thread_id: str, user: dict = Depends(get_current_admin)):
    return _public_thread(await _thread(thread_id, user))


@router.delete("/threads/{thread_id}", status_code=204)
async def delete_thread(thread_id: str, user: dict = Depends(get_current_admin)):
    res = await _db().crm_copilot_threads.delete_one({"id": thread_id, "user_id": user["id"]})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="Conversation not found")


@router.post("/messages")
async def post_message(body: MessageIn, user: dict = Depends(get_current_admin)):
    """Ask Sol for CRM. Answers as a server-sent event stream: {event: thread}, status lines while tools run ({event: status},
    {event: tool}, {event: action}), then the checked answer ({delta} pieces and one {event: answer} with charts, records,
    caveats and actions), then {done: true}. 503 with a setup message when no private provider is set up."""
    ready = await readiness()
    if not ready["ready"]:
        raise HTTPException(status_code=503, detail={"code": ready["code"], "message": ready["message"]})
    thread = await _thread(body.thread_id, user) if body.thread_id else \
        {"id": _id(), "title": body.message.strip()[:80], "created_at": now_iso(), "messages": []}
    _admit(user)
    cfg = await sol_config.load()
    if LLM is not None:
        complete = LLM
    else:
        ps = providers_for(cfg)

        async def complete(messages, tools):
            return await _complete_live(messages, tools, providers=ps, cfg=cfg)
    focus = await _focus(user, body.context)
    history = (thread.get("messages") or [])[-HISTORY_MESSAGES:]
    user_msg = _compact({"id": _id(), "role": "user", "text": body.message.strip(), "at": now_iso(), "context": focus})
    reply_id = _id()
    turn = Turn(user, body.message.strip(), history=history, focus=focus, complete=complete, thread_id=thread["id"])
    turn.page = body.page.model_dump() if body.page else None

    async def generate():
        global _inflight
        _inflight += 1
        _per_user[user["id"]] += 1
        final = None
        try:
            yield sse({"event": "thread", "thread_id": thread["id"], "message_id": reply_id, "title": thread.get("title")})
            try:
                async for ev in turn.run():
                    if ev.get("event") == "answer":
                        final = ev
                    yield sse(ev)
            except llm.ProviderError as exc:
                logger.error("Sol for CRM could not answer: %s", exc)
                yield sse({"error": "Sol for CRM couldn't reach its AI provider. Try again in a moment."})
            except Exception:
                logger.exception("Sol for CRM turn failed")
                yield sse({"error": "Sol for CRM hit a problem answering that. Try again."})
            if final:
                reply = _compact({"id": reply_id, "role": "assistant", "text": final["text"], "at": now_iso(), "charts": final["charts"],
                                  "records": final["records"], "caveats": final["caveats"], "actions": turn.stored_actions(),
                                  "verified": final["verified"], "unverified": final["unverified"], "tools": final["tools"],
                                  "provider": final.get("provider"), "model": final.get("model"), "prompt_version": PROMPT_VERSION})
                await save_turn(thread, user, user_msg, reply)
            yield sse({"done": True})
        finally:
            _inflight -= 1
            _per_user[user["id"]] -= 1

    return StreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def save_turn(thread: dict, user: dict, user_msg: dict, reply: dict) -> None:
    """A question and its answer, on the person's own thread (created with its first answer)."""
    await _db().crm_copilot_threads.update_one(
        {"id": thread["id"], "user_id": user["id"]},
        {"$push": {"messages": {"$each": [user_msg, reply], "$slice": -THREAD_MAX_MESSAGES}}, "$set": {"updated_at": now_iso()},
         "$setOnInsert": {"user_email": (user.get("email") or "").lower(), "title": thread.get("title"), "created_at": thread.get("created_at") or now_iso()}},
        upsert=True)


class ConfirmIn(BaseModel):
    thread_id: str = Field(max_length=60)
    action_id: str = Field(max_length=40)
    decision: Literal["confirm", "cancel"] = "confirm"


@router.post("/confirm")
async def confirm(body: ConfirmIn, user: dict = Depends(get_current_admin)):
    """Carry out (or cancel) an action Sol proposed: it runs with the dry run's single-use confirmation token, as you, with
    every check of the endpoint behind it applied again."""
    t = await _thread(body.thread_id, user)
    found = None
    for mi, m in enumerate(t.get("messages") or []):
        for ai, a in enumerate(m.get("actions") or []):
            if a.get("id") == body.action_id:
                found = (mi, ai, a)
    if not found:
        raise HTTPException(status_code=404, detail="Action not found")
    mi, ai, a = found
    if a.get("type") != "confirm":
        raise HTTPException(status_code=422, detail="This action only opens a link")
    if a.get("status") != "pending":
        raise HTTPException(status_code=409, detail={"done": "This was already done.", "cancelled": "This was cancelled.",
                                                     "failed": "This failed earlier: ask Sol to prepare it again.",
                                                     "invalid": "This can't be done as prepared: ask Sol again.",
                                                     "expired": "The confirmation expired: ask Sol to prepare it again."}.get(a.get("status"), "Not pending"))
    path = f"messages.{mi}.actions.{ai}"
    if body.decision == "cancel":
        await _db().crm_copilot_threads.update_one({"id": t["id"], "user_id": user["id"]}, {"$set": {f"{path}.status": "cancelled", f"{path}.decided_at": now_iso()},
                                                                                           "$unset": {f"{path}.confirm_token": ""}})
        return {"action": {**public_action(a), "status": "cancelled"}}
    ctx = tr.Ctx(surface=SURFACE, user=user, mode="write", extra={"thread_id": t["id"]})
    coll = _db().crm_copilot_threads
    try:
        result = await tr.REGISTRY.execute(a["tool"], a.get("args") or {}, ctx, confirm_token=a.get("confirm_token"))
    except tr.PolicyError as exc:
        if exc.code != "token_used":  # used: a first click went through, which set the status itself
            await coll.update_one({"id": t["id"], "user_id": user["id"]}, {"$set": {f"{path}.status": "expired" if exc.code == "expired" else "failed",
                                                                                  f"{path}.error": str(exc)[:300]}, "$unset": {f"{path}.confirm_token": ""}})
        raise HTTPException(status_code=409 if exc.code in ("expired", "token_used") else 403, detail=str(exc))
    ok = isinstance(result, dict) and result.get("ok") is not False
    upd = {f"{path}.status": "done" if ok else "failed", f"{path}.decided_at": now_iso()}
    if ok:
        upd[f"{path}.result"] = {k: v for k, v in result.items() if k in ("report", "task", "activity", "link")}
    else:
        upd[f"{path}.error"] = str((result or {}).get("error"))[:300]
    await coll.update_one({"id": t["id"], "user_id": user["id"]}, {"$set": upd, "$unset": {f"{path}.confirm_token": ""}})
    if not ok:
        raise HTTPException(status_code=422, detail=(result or {}).get("error") or "That didn't work")
    return {"action": {**public_action(a), "status": "done", "result": upd[f"{path}.result"]}, "result": result, "link": result.get("link")}


class FeedbackIn(BaseModel):
    thread_id: str = Field(max_length=60)
    message_id: str = Field(max_length=60)
    rating: Literal["up", "down"]
    comment: Optional[str] = Field(default=None, max_length=500)


@router.post("/feedback")
async def feedback(body: FeedbackIn, user: dict = Depends(get_current_admin)):
    """Thumbs up or down on an answer (one per answer; a new one replaces it). Stored to tune the prompt."""
    t = await _thread(body.thread_id, user)
    idx = next((i for i, m in enumerate(t.get("messages") or []) if m.get("id") == body.message_id and m.get("role") == "assistant"), None)
    if idx is None:
        raise HTTPException(status_code=404, detail="Answer not found")
    m = t["messages"][idx]
    fb = _compact({"rating": body.rating, "comment": (body.comment or "").strip(), "at": now_iso()})
    db = _db()
    await db.crm_copilot_threads.update_one({"id": t["id"], "user_id": user["id"]}, {"$set": {f"messages.{idx}.feedback": fb}})
    doc = _compact({"at": now_iso(), "user_id": user["id"], "thread_id": t["id"], "message_id": body.message_id, "rating": body.rating,
                    "comment": (body.comment or "").strip(), "tools": m.get("tools"), "prompt_version": m.get("prompt_version"),
                    "verified": m.get("verified"), "model": m.get("model")})
    await db.crm_copilot_feedback.replace_one({"user_id": user["id"], "message_id": body.message_id}, doc, upsert=True)
    return {"ok": True, "feedback": fb}


@router.get("/suggestions")
async def suggestions(user: dict = Depends(get_current_admin)):
    """Questions to start with, shaped for the person (their biggest account by name), and whether Sol is ready."""
    import crm
    import permissions
    sc = await crm.scope_for(user)
    dash = (await permissions.profile(user)).get("dashboard")
    out = []
    if sc["scope"] != "own" or dash in ("manager", "executive"):
        out.append("Who is behind quota?")
    else:
        out.append("Am I on pace for my quota this quarter?")
    out += ["What should I focus on this week?", "Which deals slipped this month and why?", "Compare this quarter vs last quarter bookings by product line",
            "Create a report of open Archiving deals in EMEA over $100k"]
    deals = [d for d in await crm.deals_for(user) if d.get("stage_group") == "open" and d.get("company_name")]
    by: Counter = Counter()
    for d in deals:
        by[d["company_name"]] += d.get("amount") or 0
    if by:
        out.append(f"Summarise everything about {by.most_common(1)[0][0]}")
    return {"suggestions": out, **(await readiness())}


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    privacy: Optional[Literal["private_only", "any"]] = None


@router.get("/settings")
async def get_settings(user: dict = Depends(get_current_admin)):
    cfg = await sol_config.load(fresh=True)
    ps = providers_for(cfg)
    return {"enabled": cfg.crm_copilot_enabled, "privacy": cfg.crm_copilot_privacy, "answer_chain": [f"{p.name}/{m}" for p in ps for m in p.models],
            "ready": bool(ps) and cfg.crm_copilot_enabled, "message": None if ps else not_ready_message(cfg)}


@router.put("/settings", dependencies=[admin_only])
async def put_settings(body: SettingsIn, user: dict = Depends(get_current_admin)):
    """Switch Sol for CRM on or off, and whether providers not marked private may answer (an explicit admin choice)."""
    cfg = await sol_config.load(fresh=True)
    upd = {}
    if body.enabled is not None:
        upd["crm_copilot_enabled"] = body.enabled
    if body.privacy is not None:
        upd["crm_copilot_privacy"] = body.privacy
    await sol_config.save(cfg.model_copy(update=upd), user["email"])
    return await get_settings(user)
