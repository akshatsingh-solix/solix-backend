"""MarkHub CRM: deals with product lines, the product catalogue, pipelines, weighted value, quotas and approvals. The rules themselves live in crm_lines.py.

Collections
  crm_products            the catalogue {id, name, family, aliases, list_price?, unit, kind, active}
  crm_pipelines           {key, name, digiprise_id, aliases, stages[{key, label, order, group, pct, ...}], require_lines_from,
                          open_cap, rep_factor_mode, active}
  crm_quotas              {id, owner_email, period, amount_usd, family?}
  crm_product_migrations  what a product repair run changed, so it can be undone
  settings                key crm_weighting (product-line overrides, rep factors, learned factors), crm_product_lines

Every write to a deal goes through `save_deal`: it recomputes the amount (sum of lines), the weighting, the forecast
category and the approval, enforces the line mandate, bumps `version`, writes one event per change carrying
amount_before/after and weighted_before/after, invalidates the CRM cache and pushes the change to Digiprise.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import UpdateOne

import cache
import crm_lines as cl
import crm_model as cm
import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.crm.deals")
router = APIRouter(prefix="/api/admin/crm", tags=["crm"], dependencies=[Depends(get_current_admin)])
can_work = Depends(require_roles("admin", "sales"))
admin_only = Depends(require_roles("admin"))

WEIGHTING_KEY = "crm_weighting"
LINES_KEY = "crm_product_lines"
MIGRATION_KEY = "crm_weighting_v1"
LOCAL_FIELDS = ("stage", "amount", "close_date", "owner", "next_step", "forecast_category")
REVIEW_FIELDS = ("lines", "amount", "source_amount", "amount_source", "product_families", "line_products", "product_review", "product_proposal",
                 "product_flags", "weighted_amount", "probability", "weighting", "pipeline_key", "forecast_category", "needs_lines")


def _db():
    return database.db


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _id() -> str:
    return str(uuid.uuid4())


def _bg() -> bool:
    return os.environ.get("OPS_LOOP", "1") != "0"


async def ensure_indexes() -> None:
    db = _db()
    await asyncio.gather(
        db.crm_products.create_index("id", unique=True), db.crm_pipelines.create_index("key", unique=True),
        db.crm_quotas.create_index("id", unique=True), db.crm_quotas.create_index([("period", 1), ("owner_email", 1)]),
        db.crm_product_migrations.create_index([("run_id", 1), ("seq", 1)]),
    )
    await ensure_seed()


async def _retire_pipelines() -> None:
    """Once per database: a pipeline Solix doesn't run separately (Japan) is removed, and any deal filed under it is
    re-filed under the pipeline it belongs to and reweighed there (in the background: start-up doesn't wait)."""
    db = _db()
    gone = [p["key"] async for p in db.crm_pipelines.find({"key": {"$in": list(cl.RETIRED_PIPELINES)}}, {"_id": 0, "key": 1})]
    if not gone:
        return
    await db.crm_pipelines.delete_many({"key": {"$in": gone}})
    cache.bump("crm")
    moved = await db.crm_deals.count_documents({"pipeline_key": {"$in": gone}})
    logger.info("Retired pipelines %s; %d deal(s) move to the pipelines they belong to", gone, moved)
    if moved:
        asyncio.create_task(reweigh_all(f"Pipeline {', '.join(gone)} folded into Commercial"))


async def ensure_seed() -> None:
    """Pipelines and the default catalogue, added when missing (never replaced: admins edit them)."""
    db = _db()
    await _retire_pipelines()
    await _backfill_lead_source()
    have = {p["key"] async for p in db.crm_pipelines.find({}, {"_id": 0, "key": 1})}
    new = [{**p, "id": _id(), "stages": cl.default_stages(), "created_at": now_iso()} for p in cl.default_pipelines() if p["key"] not in have]
    if new:
        try:
            await db.crm_pipelines.insert_many(new, ordered=False)
        except Exception as exc:  # noqa: BLE001 - two processes seeding at once: the first one stands
            if "E11000" not in str(exc) and "duplicate" not in str(exc).lower():
                raise
    names = {cl.norm(p["name"]) async for p in db.crm_products.find({}, {"_id": 0, "name": 1})}
    add = [{**p, "id": _id(), "created_at": now_iso()} for p in cl.default_catalogue() if cl.norm(p["name"]) not in names]
    if add:
        await db.crm_products.insert_many(add)
    if new or add:
        cache.bump("crm")


async def _backfill_lead_source() -> int:
    """Deals stored before the lead source had its own field get it from the Digiprise value they came with. Once:
    afterwards no deal is missing the field."""
    db = _db()
    ops_ = [UpdateOne({"id": d["id"]}, {"$set": {"lead_source": cm.deal_source(d.get("source_raw"))}})
            async for d in db.crm_deals.find({"lead_source": {"$exists": False}}, {"_id": 0, "id": 1, "source_raw": 1})]
    if ops_:
        await db.crm_deals.bulk_write(ops_, ordered=False)
        cache.bump("crm")
    return len(ops_)


# --- Context: what the rules need, loaded once per request or import ------------------------------------------------

class Ctx:
    def __init__(self, products: List[dict], pipelines: List[dict], wcfg: dict, cfg: dict, families: List[dict]):
        self.products = products
        self.cat = cl.Catalogue(products)
        self.pipelines = {p["key"]: p for p in pipelines}
        self.wcfg = wcfg
        self.fx = {k.upper(): float(v) for k, v in (cfg.get("fx_rates") or cl.DEFAULT_FX).items()}
        self.approval_pct = float(cfg.get("approval_discount_pct") or 15)
        self.families = families
        self.new_pipelines: List[dict] = []

    def pipeline_for(self, d: dict) -> dict:
        """The deal's pipeline (sets `pipeline_key`). A pipeline name nobody knows gets an inactive pipeline to map."""
        key = cl.pipeline_key_of(d, list(self.pipelines.values()))
        if key is None:
            p = cl.new_pipeline_for(d.get("pipeline") or "", self.pipelines.get("commercial") or {})
            if p["key"] not in self.pipelines:
                p["id"] = _id()
                self.pipelines[p["key"]] = p
                self.new_pipelines.append(p)
            key = p["key"]
        d["pipeline_key"] = key
        return self.pipelines[key]

    async def save_new_pipelines(self) -> None:
        if not self.new_pipelines:
            return
        for p in self.new_pipelines:
            await _db().crm_pipelines.update_one({"key": p["key"]}, {"$setOnInsert": {**p, "created_at": now_iso()}}, upsert=True)
        self.new_pipelines = []


async def weighting_cfg() -> dict:
    doc = await _db().settings.find_one({"key": WEIGHTING_KEY}, {"_id": 0}) or {}
    return {**cl.default_weighting(), **{k: v for k, v in doc.items() if k in ("family_overrides", "rep_factors", "learned")}}


async def families() -> List[dict]:
    doc = await _db().settings.find_one({"key": LINES_KEY}, {"_id": 0}) or {}
    stored = {x["name"]: x for x in doc.get("lines") or []}
    out = [{"name": f, "active": stored.get(f, {}).get("active", True), "default": True} for f in cl.FAMILIES]
    out += [{"name": n, "active": x.get("active", True), "default": False} for n, x in stored.items() if n not in cl.FAMILIES]
    return out


async def context() -> Ctx:
    import crm

    async def load():
        db = _db()
        products = await db.crm_products.find({}, {"_id": 0}).to_list(None)
        if not products:
            await ensure_seed()
            products = await db.crm_products.find({}, {"_id": 0}).to_list(None)
        pipelines = await db.crm_pipelines.find({}, {"_id": 0}).to_list(None)
        if not pipelines:
            await ensure_seed()
            pipelines = await db.crm_pipelines.find({}, {"_id": 0}).to_list(None)
        return products, pipelines, await weighting_cfg(), await families()
    products, pipelines, wcfg, fams = await cache.memo("crm", "deal_ctx", 900, load)
    return Ctx(products, [dict(p) for p in pipelines], wcfg, await crm.settings(), fams)


# --- Deriving a deal's lines, amount and weighting ---------------------------------------------------------------------

def _stable_ids(lines: List[dict]) -> List[dict]:
    """Inferred lines get an id from their product, so the same import twice gives the same lines."""
    out = []
    for x in lines:
        h = hashlib.sha1(f"{x.get('product_id')}|{x.get('kind')}|{x.get('family')}".encode()).hexdigest()[:11]
        out.append({**x, "id": "i" + h})
    return out


def _kept(src: dict) -> bool:
    lines = src.get("lines") or []
    return bool(lines) and (src.get("product_review") == "done" or any(x.get("confirmed") or x.get("source") != "inferred" for x in lines))


def source_amount(d: dict) -> Optional[float]:
    """The amount Digiprise (or a person, before lines) gave the deal; lines inferred from it do not replace it."""
    return d.get("source_amount") if d.get("amount_source") == "lines" else d.get("amount")


def apply_inference(d: dict, ctx: Ctx, pipeline: Optional[dict]) -> dict:
    """Propose lines for a deal that has none a person chose, and apply them when the rules allow (crm_lines.infer)."""
    src = source_amount(d)
    d["amount"] = src
    r = cl.infer(d, ctx.cat, pipeline)
    lines = _stable_ids(r["lines"])
    applicable = bool(lines) and all((x.get("value_usd") or 0) > 0 and (x.get("confidence") or 0) >= 0.9 for x in lines) \
        and not r["unknown"] and not any(f.startswith("Lines add up") for f in r["flags"])
    if applicable:
        d["lines"] = lines
        d["source_amount"] = src
        d["product_review"] = "auto" if r["auto"] else "pending"
        d["product_proposal"] = None
    else:
        d["lines"] = []
        d["source_amount"] = None
        # A lost or no-opportunity deal with no amount has no value to split and no number a review would change: its
        # proposal stays on the deal, out of the Needs product lines queue (on the export of 16 Dec 2026, about a third
        # of the queue). It comes back if the deal is reopened or gets an amount.
        closed_empty = d.get("stage_group") in ("lost", "no_opp") and not (src or 0) > 0
        d["product_review"] = None if closed_empty else "pending"
        d["product_proposal"] = lines or None
    d["product_flags"] = (r["flags"] + (["Value split between several products: check the values"] if applicable and not r["auto"] else []))[:6] \
        if d["product_review"] == "pending" else []
    return r


def derive(d: dict, ctx: Ctx, prev: Optional[dict] = None, *, infer_lines: bool = True) -> dict:
    """Pipeline, forecast category, lines (kept, or inferred), amount and weighting. `prev` is the stored deal when `d` is
    a newer copy of it (an import): lines a person chose or confirmed are kept from it."""
    pl = ctx.pipeline_for(d)
    src = prev if prev is not None else d
    if not d.get("forecast_category"):
        d["forecast_category"] = cl.forecast_default(pl, d.get("stage"))
    if _kept(src):
        if prev is not None:  # an import: its amount is Digiprise's, the lines decide MarkHub's
            d["source_amount"] = d.get("amount")
        d["lines"] = src["lines"]
        for k in ("product_review", "product_proposal", "product_flags"):
            d[k] = src.get(k)
    elif src.get("product_review") == "rejected":
        d["lines"], d["product_review"], d["product_proposal"], d["product_flags"], d["source_amount"] = [], "rejected", None, [], None
    elif infer_lines:
        apply_inference(d, ctx, pl)
    cl.apply_lines(d)
    if not d.get("lines"):
        d["lines"] = []
    cl.weigh(d, pl, ctx.wcfg)
    d["needs_lines"] = needs_lines(d, ctx) or None
    return d


def with_amounts(ev: dict, old: dict, new: dict) -> dict:
    ev.update({"amount_before": old.get("amount"), "amount_after": new.get("amount"), "weighted_before": old.get("weighted_amount"),
               "weighted_after": new.get("weighted_amount")})
    return ev


# --- Reading helpers -------------------------------------------------------------------------------------------------

def needs_lines(d: dict, ctx: Ctx) -> bool:
    """The "Add product values" signal: a deal someone edited, at a stage that needs lines, without valid lines."""
    pl = ctx.pipelines.get(d.get("pipeline_key") or "commercial")
    return bool(d.get("mandate")) and cl.needs_lines_at(pl, d.get("stage")) and not cl.lines_ok(d.get("lines"))


async def load_deal(deal_id: str, user: dict) -> dict:
    import crm
    d = await _db().crm_deals.find_one({"id": deal_id}, {"_id": 0, "extra": 0})
    if not d or d.get("merged_into") or not crm._in_scope(d, await crm.scope_for(user)):
        raise HTTPException(status_code=404, detail="Deal not found")
    return d


def _owner_active(owner: Optional[str], people: dict, fallback: bool = True) -> bool:
    import crm
    p = crm.person_for(owner, people)
    return bool(p.get("active", True)) if p else fallback


async def _manager_email(owner: Optional[str]) -> Optional[str]:
    """The owner's manager, from the editable roster's reporting lines (crm.people_map)."""
    import crm
    return ((await crm.manager_of(owner)) or {}).get("email")


async def notify(user_email: Optional[str], kind: str, title: str, body: str, deal: dict) -> None:
    """One row in the CRM inbox: at most one per person, kind and deal a day."""
    import crm_work
    await crm_work.notify(user_email, kind, title, body, entity={"obj": "deal", "id": deal["id"]})


# --- The one way a person changes a deal --------------------------------------------------------------------------------

def _err(status: int, code: str, message: str, **extra):
    raise HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def set_stage(d: dict, key: str, pipeline: Optional[dict], today: str) -> None:
    """Move a deal to a stage: label, group, the day it entered it, and its close day when the stage closes it."""
    st = cm.STAGE_BY_KEY.get(key) or cm.stage_of(key)
    ps = cl.stage_in(pipeline, key) or {}
    d.update({"stage": st["key"], "stage_label": ps.get("label") or st["label"], "stage_group": st["group"], "stage_order": st["order"], "phase": st["phase"],
              "entered_stage_date": today, "days_in_stage": 0 if st["group"] == "open" else None, "stalled": False})
    d["closed_on"] = today if st["group"] in ("won", "lost", "no_opp") else None


async def save_deal(old: dict, new: dict, user: dict, ctx: Ctx, *, stage_changed: bool = False, lines_changed: bool = False,
                    extra_events: Optional[List[dict]] = None, check_mandate: bool = True, source: str = "markhub") -> dict:
    """Recompute, check, record and write one change to a deal. Raises 422 lines_required / approval_pending."""
    import crm
    today = _today()
    new.pop("_stage_before", None)
    pl = ctx.pipeline_for(new)
    had_lines = old.get("amount_source") == "lines"
    cl.apply_lines(new)
    if had_lines and not new.get("lines"):
        new["amount"] = old.get("source_amount")  # the last line went: back to the amount the deal came with
        new["source_amount"] = None
    if stage_changed and not (new.get("local_edits") or {}).get("forecast_category"):
        new["forecast_category"] = cl.forecast_default(pl, new.get("stage"))
    if check_mandate and (stage_changed or lines_changed) and cl.needs_lines_at(pl, new.get("stage")) and not cl.lines_ok(new.get("lines")):
        stage_label = (cl.stage_in(pl, new.get("stage")) or {}).get("label") or new.get("stage_label")
        _err(422, "lines_required", f"Add at least one product line with a value before the deal can be at {stage_label}.", stage=new.get("stage"))
    # Approval: a line discount above the threshold needs the rep's manager.
    events = list(extra_events or [])
    md = cl.max_discount(new.get("lines"))
    appr = new.get("approval") or None
    if md > ctx.approval_pct:
        if not appr or (appr.get("status") == "approved" and md > float(appr.get("max_discount") or 0)) or (appr.get("status") == "rejected" and lines_changed):
            mgr = await _manager_email(new.get("owner"))
            new["approval"] = {"status": "pending", "requested_by": user.get("email"), "approver": mgr, "at": now_iso(), "max_discount": md,
                               "threshold": ctx.approval_pct}
            events.append({"kind": "approval_requested", "field": "approval", "to": "pending", "text": f"Discount {md:g}% is above {ctx.approval_pct:g}%"})
            await notify(mgr, "approval_requested", f"Approval needed: {new.get('name')}",
                         f"{user.get('name') or user.get('email')} asks to approve a {md:g}% discount.", new)
    elif appr and appr.get("status") in ("pending", "rejected"):
        new["approval"] = None  # nothing above the threshold any more
    if stage_changed and new.get("stage") in ("contract", "won") and md > ctx.approval_pct and (new.get("approval") or {}).get("status") != "approved":
        _err(422, "approval_pending", "A discount above the approval threshold must be approved before the deal moves to contract or won.")
    cl.weigh(new, pl, ctx.wcfg)
    new["overdue"] = bool(new.get("stage_group") == "open" and new.get("close_date") and new["close_date"] < today)
    new["mandate"] = True
    new["needs_lines"] = needs_lines(new, ctx) or None
    diffs = cm.diff_deal(old, new)
    if lines_changed and _line_sig(old.get("lines")) != _line_sig(new.get("lines")):
        diffs.append({"field": "lines", "kind": "lines_changed", "from": len(old.get("lines") or []), "to": len(new.get("lines") or [])})
    events = diffs + events
    if not events and (old.get("weighted_amount") or 0) != (new.get("weighted_amount") or 0):
        events.append({"field": "weighting", "kind": "reweighted"})
    local = dict(new.get("local_edits") or {})

    def _edit(f):  # what Digiprise had before (kept from the first unsynced edit), so the sync can tell who changed what
        prev = local.get(f)
        base = prev["from"] if prev and "from" in prev else old.get(f)
        local[f] = {"value": new.get(f), "from": base, "at": now_iso(), "by": user.get("email")}
    for ev in diffs:
        if ev["field"] in LOCAL_FIELDS:
            _edit(ev["field"])
    if (new.get("next_step") or None) != (old.get("next_step") or None):
        _edit("next_step")
    new["local_edits"] = local
    new["version"] = int(old.get("version") or 0) + 1
    new["updated_at"] = now_iso()
    sets = {k: v for k, v in new.items() if k != "_id" and v != old.get(k) and v not in (None, [], {}, "")}
    unsets = {k: "" for k, v in new.items() if v in (None, [], {}, "") and old.get(k) not in (None, [], {}, "")}
    unsets.update({k: "" for k in old if k not in new and k not in ("_id",)})
    if not sets and not unsets:
        return new
    upd = {}
    if sets:
        upd["$set"] = sets
    if unsets:
        upd["$unset"] = unsets
    await _db().crm_deals.update_one({"id": old["id"]}, upd)
    rows = [{"id": _id(), "deal_id": old["id"], "at": today, "detected_at": now_iso(), "source": source, "by": user.get("email"),
             **{k: v for k, v in (dict(ev) if ev.get("kind") == "note" else with_amounts(dict(ev), old, new)).items() if v is not None}}
            for ev in events]
    if rows:
        await _db().crm_deal_events.insert_many([dict(r) for r in rows])
    await ctx.save_new_pipelines()
    cache.bump("crm")
    import crm_work
    for r in rows:  # notes live on the timeline (crm_activities); the event stays in the deal's history
        if r.get("kind") == "note" and r.get("text"):
            await crm_work.log_activity("note", r["text"], user, deal_id=old["id"], company_id=new.get("company_id"), aid=f"note:{r['id']}")
    if source == "markhub":
        await crm_work.after_deal_change(old, new, rows, user)
    if diffs or lines_changed:
        await _push("deal.updated", new, [ev["field"] for ev in diffs] + (["lines"] if lines_changed else []), user.get("email"))
    if any(ev["field"] in ("stage", "amount", "owner", "lines") for ev in diffs):
        if _bg():
            import crm_links
            asyncio.create_task(crm_links._rollup())
        else:
            await crm.rollup_companies()
    return new


def _line_sig(lines) -> list:
    return [(x.get("product_id"), x.get("family"), x.get("value_usd"), x.get("discount_pct"), x.get("confirmed")) for x in lines or []]


async def _push(event: str, d: dict, changed: Optional[List[str]] = None, by: Optional[str] = None) -> None:
    """Digiprise gets the change through the outbox (two_way mode, crm_push): key = deal id and version, so no edit is
    dropped; an update carries only the fields that changed."""
    import crm_push
    await crm_push.record("deal", d, "create" if event == "deal.created" else "update", changed, by)


# --- Models ---------------------------------------------------------------------------------------------------------------

class LineIn(BaseModel):
    id: Optional[str] = Field(default=None, max_length=40)
    product_id: Optional[str] = Field(default=None, max_length=60)
    product: Optional[str] = Field(default=None, max_length=200)
    family: Optional[str] = Field(default=None, max_length=80)
    qty: Optional[float] = Field(default=None, ge=0, le=1e7)
    unit_price: Optional[float] = Field(default=None, ge=0, le=1e11)
    discount_pct: Optional[float] = Field(default=None, ge=0, le=100)
    value: Optional[float] = Field(default=None, ge=0, le=1e11)
    currency: Optional[str] = Field(default=None, max_length=3)
    term_months: Optional[int] = Field(default=None, ge=0, le=240)


class RoleIn(BaseModel):
    contact_id: str = Field(max_length=60)
    role: Optional[str] = Field(default=None, max_length=40)


class DealCreate(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    company_id: str = Field(min_length=1, max_length=60)
    primary_contact_id: str = Field(min_length=1, max_length=60)
    pipeline: str = Field(default="commercial", max_length=60)
    stage: str = Field(default="qualified", max_length=60)
    lines: List[LineIn] = Field(default_factory=list, max_length=50)
    amount: Optional[float] = Field(default=None, ge=0, le=1e11)
    close_date: Optional[str] = Field(default=None, max_length=10)
    owner: Optional[str] = Field(default=None, max_length=120)
    next_step: Optional[str] = Field(default=None, max_length=2000)
    forecast_category: Optional[Literal["commit", "best_case", "pipeline", "omitted"]] = None
    deal_type_raw: Optional[str] = Field(default=None, max_length=80)
    source_raw: Optional[str] = Field(default=None, max_length=80)
    contact_roles: Optional[List[RoleIn]] = Field(default=None, max_length=50)
    note: Optional[str] = Field(default=None, max_length=4000)


class DealPatch(BaseModel):
    name: Optional[str] = Field(default=None, max_length=300)
    company_name: Optional[str] = Field(default=None, max_length=300)
    stage: Optional[str] = Field(default=None, max_length=60)
    pipeline: Optional[str] = Field(default=None, max_length=60)
    amount: Optional[float] = Field(default=None, ge=0, le=1e11)
    close_date: Optional[str] = Field(default=None, max_length=10)
    owner: Optional[str] = Field(default=None, max_length=120)
    next_step: Optional[str] = Field(default=None, max_length=2000)
    forecast_category: Optional[Literal["commit", "best_case", "pipeline", "omitted"]] = None
    lines: Optional[List[LineIn]] = Field(default=None, max_length=50)
    primary_contact_id: Optional[str] = Field(default=None, max_length=60)
    contact_roles: Optional[List[RoleIn]] = Field(default=None, max_length=50)
    products: Optional[List[str]] = None
    deal_type_raw: Optional[str] = Field(default=None, max_length=80)
    region_raw: Optional[str] = Field(default=None, max_length=80)
    loss_reason: Optional[str] = Field(default=None, max_length=300)
    note: Optional[str] = Field(default=None, max_length=4000)


class MoveIn(BaseModel):
    stage: str = Field(min_length=1, max_length=60)
    reason: Optional[str] = Field(default=None, max_length=300)


class ApprovalIn(BaseModel):
    action: Literal["request", "approve", "reject"]
    note: Optional[str] = Field(default=None, max_length=1000)


def _product_for(inp: LineIn, ctx: Ctx) -> Optional[dict]:
    if inp.product_id:
        p = ctx.cat.by_id.get(inp.product_id)
        if not p:
            _err(422, "unknown_product", "That product is not in the catalogue")
        return p
    if inp.product:
        m = ctx.cat.match(inp.product)
        if m and m[2] in ("exact", "alias"):
            return m[0]
        _err(422, "unknown_product", f"{inp.product} is not in the catalogue: pick a product from the list")
    return None


def build_lines(items: List[LineIn], ctx: Ctx, existing: Optional[List[dict]] = None) -> List[dict]:
    """Lines as a person entered them. An item with the id of an existing line edits it (and confirms it)."""
    by_id = {x["id"]: x for x in existing or []}
    fams = {f["name"] for f in ctx.families}
    out = []
    now = now_iso()
    for it in items:
        base = by_id.get(it.id) if it.id else None
        inp = it.model_dump(exclude_none=True, exclude={"id", "product_id", "product"})
        if it.family and it.family not in fams:
            _err(422, "unknown_family", f"{it.family} is not a product line")
        try:
            line = cl.build_line(inp, _product_for(it, ctx), ctx.fx, now, base)
        except ValueError as exc:
            _err(422, "invalid_line", str(exc))
        line["confirmed"] = True
        line.setdefault("source", "manual")
        out.append(line)
    return out


async def _apply_roles(deal_id: str, primary: Optional[str], roles: Optional[List[RoleIn]], user: dict) -> bool:
    import crm_links
    touched = False
    if primary:
        await crm_links._get("contact", primary, user)
        await crm_links.set_link("deal_contact", deal_id, primary, user, primary=True)
        touched = True
    for r in roles or []:
        if r.role and r.role not in crm_links.ROLES:
            _err(422, "unknown_role", f"Role must be one of {', '.join(crm_links.ROLES)}")
        await crm_links._get("contact", r.contact_id, user)
        await crm_links.set_link("deal_contact", deal_id, r.contact_id, user, role=r.role or "")
        touched = True
    return touched


# --- API: deals -------------------------------------------------------------------------------------------------------------

@router.post("/deals", status_code=201, dependencies=[can_work])
async def create_deal(body: DealCreate, user: dict = Depends(get_current_admin)):
    """A new deal on an account, with its primary contact, pipeline, stage and product lines."""
    import crm
    import crm_links
    ctx = await context()
    account = await crm_links._get("company", body.company_id, user)
    contact = await crm_links._get("contact", body.primary_contact_id, user)
    pl = ctx.pipelines.get(body.pipeline)
    if not pl or not pl.get("active", True):
        _err(422, "unknown_pipeline", "Pick an active pipeline")
    if not cl.stage_in(pl, body.stage):
        _err(422, "unknown_stage", f"{body.stage} is not a stage of {pl['name']}")
    if body.close_date and not cm.parse_date(body.close_date):
        _err(422, "invalid_date", "Close date must be YYYY-MM-DD")
    lines = build_lines(body.lines, ctx)
    if lines and body.amount is not None:
        _err(422, "amount_from_lines", "The amount is the sum of the product lines: leave it blank")
    cfg = await crm.settings()
    owner = body.owner or user.get("name")
    raw = {"name": body.name.strip(), "company_name": account.get("name"), "stage_raw": (cm.STAGE_BY_KEY.get(body.stage) or {}).get("raw", [body.stage])[0],
           "amount_raw": body.amount,
           "close_date": cm.parse_date(body.close_date) if body.close_date else None, "owner_raw": owner, "created_date": _today(),
           "deal_type_raw": body.deal_type_raw, "source_raw": body.source_raw, "next_step": body.next_step, "pipeline": pl["name"],
           "country_raw": account.get("country"), "forecast_category": body.forecast_category}
    n = cm.normalise_deal(raw, aliases=cfg.get("owner_aliases"), legacy_before=cfg.get("legacy_before"), stalled_days=cfg.get("stalled_days"))
    if account.get("region") and n.get("region") == "Not recorded":
        n["region"] = account["region"]
    did = _id()
    n["currency_assumed"] = False  # the lines carry their currency
    set_stage(n, body.stage, pl, _today())
    n["owner_active"] = _owner_active(n.get("owner"), await crm.people_map())
    n.update({"id": did, "match_key": f"markhub:{did}", "source": "markhub", "origin": "markhub", "in_source": True, "created_by_markhub": user.get("email"),
              "first_seen_at": now_iso(), "synced_at": now_iso(), "fingerprints": cm.fingerprints("deal", n), "company_id": account["id"],
              "primary_contact_id": contact["id"], "contact_ids": [contact["id"]], "lines": lines, "product_review": "done" if lines else None,
              "mandate": True, "version": 1, "products": [x["product"] for x in lines] or None})
    if body.forecast_category:
        n["local_edits"] = {"forecast_category": {"value": body.forecast_category, "at": now_iso(), "by": user.get("email")}}
    ctx.pipeline_for(n)
    cl.apply_lines(n)
    if not n.get("forecast_category"):
        n["forecast_category"] = cl.forecast_default(pl, n["stage"])
    if cl.needs_lines_at(pl, n["stage"]) and not cl.lines_ok(lines):
        _err(422, "lines_required", f"Add at least one product line with a value: deals at {cl.stage_in(pl, body.stage)['label']} need them.",
             stage=body.stage)
    md = cl.max_discount(lines)
    if md > ctx.approval_pct:
        mgr = await _manager_email(n.get("owner"))
        n["approval"] = {"status": "pending", "requested_by": user.get("email"), "approver": mgr, "at": now_iso(), "max_discount": md,
                         "threshold": ctx.approval_pct}
        if body.stage in ("contract", "won"):
            _err(422, "approval_pending", "A discount above the approval threshold must be approved before the deal is at contract or won.")
    cl.weigh(n, pl, ctx.wcfg)
    doc = crm._compact({k: v for k, v in n.items() if v is not False or k in ("owner_active", "in_source")}, "deal")
    await _db().crm_deals.insert_one(dict(doc))
    evs = crm.derived_events(doc, "markhub", None, now_iso())
    for ev in evs:
        ev["by"] = user.get("email")
        if ev["kind"] == "created":
            ev.update({"amount_after": doc.get("amount"), "weighted_after": doc.get("weighted_amount")})
        ev["source"] = "markhub"
    if body.note:
        evs.append({"id": _id(), "deal_id": did, "at": _today(), "detected_at": now_iso(), "source": "markhub", "by": user.get("email"), "kind": "note",
                    "field": None, "text": body.note})
    if evs:
        await _db().crm_deal_events.insert_many([dict(e) for e in evs])
    import crm_work
    for ev in evs:
        if ev.get("kind") == "note" and ev.get("text"):
            await crm_work.log_activity("note", ev["text"], user, deal_id=did, company_id=account["id"], aid=f"note:{ev['id']}")
    await crm_work.after_deal_change(None, doc, evs, user)
    if n.get("approval"):
        await notify(n["approval"].get("approver"), "approval_requested", f"Approval needed: {n['name']}",
                     f"{user.get('name') or user.get('email')} asks to approve a {md:g}% discount.", n)
    await crm_links.set_link("deal_account", did, account["id"], user)
    await crm_links.set_link("deal_contact", did, contact["id"], user, primary=True)
    await _apply_roles(did, None, body.contact_roles, user)
    await crm_links._after_change(deal_ids=[did])
    await _push("deal.created", doc, by=user.get("email"))
    return await crm.get_deal(did, user)


@router.patch("/deals/{deal_id}", dependencies=[can_work])
async def patch_deal(deal_id: str, body: DealPatch, user: dict = Depends(get_current_admin)):
    """Edit a deal: stage, lines, close date, owner, forecast category, next step, primary contact and roles, note."""
    import crm
    import crm_links
    old = await load_deal(deal_id, user)
    ctx = await context()
    new = {**old, "_stage_before": old.get("stage")}
    stage_changed = lines_changed = False
    if body.close_date is not None and body.close_date and not cm.parse_date(body.close_date):
        _err(422, "invalid_date", "Close date must be YYYY-MM-DD")
    if body.pipeline is not None:
        pl = ctx.pipelines.get(body.pipeline)
        if not pl:
            _err(422, "unknown_pipeline", "Unknown pipeline")
        if pl["key"] != old.get("pipeline_key"):
            new["pipeline"], new["pipeline_key"], new["pipeline_id"] = pl["name"], pl["key"], pl.get("digiprise_id")
            stage_changed = True
    pl = ctx.pipeline_for(new)
    if body.name is not None and body.name.strip():
        new["name"] = body.name.strip()
    if body.close_date is not None:
        new["close_date"] = cm.parse_date(body.close_date) if body.close_date else None
    if body.next_step is not None:
        new["next_step"] = body.next_step or None
    if body.owner is not None:
        cfg = await crm.settings()
        name, active = cm.owner_name(body.owner, cfg.get("owner_aliases"))
        new["owner"] = name
        new["owner_active"] = _owner_active(name, await crm.people_map(), active)
    if body.forecast_category is not None:
        new["forecast_category"] = body.forecast_category
    if body.loss_reason is not None:
        new["loss_reason"] = body.loss_reason or None
    if body.deal_type_raw is not None:
        new["deal_type"] = cm.deal_type(body.deal_type_raw)
    if body.region_raw is not None:
        new["region"] = cm.region(body.region_raw, new.get("country"))
    if body.lines is not None:
        new["lines"] = build_lines(body.lines, ctx, old.get("lines"))
        new["product_review"] = "done" if new["lines"] else old.get("product_review")
        new["product_proposal"] = None if new["lines"] else old.get("product_proposal")
        new["product_flags"] = None if new["lines"] else old.get("product_flags")
        lines_changed = True
    if body.amount is not None:
        if new.get("lines"):
            _err(422, "amount_from_lines", "The amount is the sum of the product lines. Edit the lines instead.")
        new["amount"] = body.amount
    if body.stage:
        if body.stage != old.get("stage"):
            if not cl.stage_in(pl, body.stage):
                _err(422, "unknown_stage", "Unknown stage")
            set_stage(new, body.stage, pl, _today())
            stage_changed = True
    note_ev = [{"kind": "note", "field": None, "text": body.note}] if body.note else []
    if body.note:
        new["notes_markhub"] = [*(old.get("notes_markhub") or []), {"at": now_iso(), "by": user.get("email"), "text": body.note}][-50:]
    roles = await _apply_roles(deal_id, body.primary_contact_id, body.contact_roles, user)
    await save_deal(old, new, user, ctx, stage_changed=stage_changed, lines_changed=lines_changed, extra_events=note_ev)
    if roles:
        await crm_links._after_change(deal_ids=[deal_id], heavy=False)
    return await crm.get_deal(deal_id, user)


@router.post("/deals/{deal_id}/move", dependencies=[can_work])
async def move_deal(deal_id: str, body: MoveIn, user: dict = Depends(get_current_admin)):
    """Move a deal to a stage (the board). Returns the change in weighted value."""
    import crm
    old = await load_deal(deal_id, user)
    ctx = await context()
    new = {**old, "_stage_before": old.get("stage")}
    pl = ctx.pipeline_for(new)
    if not cl.stage_in(pl, body.stage):
        _err(422, "unknown_stage", f"{body.stage} is not a stage of {pl['name']}")
    if body.stage != old.get("stage"):
        set_stage(new, body.stage, pl, _today())
    if body.reason and new.get("stage_group") in ("lost", "no_opp"):
        new["loss_reason" if new["stage_group"] == "lost" else "no_opp_reason"] = body.reason
    saved = await save_deal(old, new, user, ctx, stage_changed=body.stage != old.get("stage"))
    wb, wa = old.get("weighted_amount") or 0, saved.get("weighted_amount") or 0
    return {"deal": crm._deal_row(saved), "stage": saved.get("stage"), "stage_label": saved.get("stage_label"), "amount": saved.get("amount"),
            "weighted_before": wb, "weighted_after": wa, "weighted_delta": round(wa - wb, 2), "weighting": saved.get("weighting")}


@router.post("/deals/{deal_id}/lines", status_code=201, dependencies=[can_work])
async def add_line(deal_id: str, body: LineIn, user: dict = Depends(get_current_admin)):
    import crm
    old = await load_deal(deal_id, user)
    ctx = await context()
    line = build_lines([body.model_copy(update={"id": None})], ctx)[0]
    new = {**old, "lines": [*(old.get("lines") or []), line]}
    if all(x.get("confirmed") for x in new["lines"]):
        new.update({"product_review": "done", "product_proposal": None, "product_flags": None})
    await save_deal(old, new, user, ctx, lines_changed=True)
    return await crm.get_deal(deal_id, user)


@router.patch("/deals/{deal_id}/lines/{line_id}", dependencies=[can_work])
async def patch_line(deal_id: str, line_id: str, body: LineIn, user: dict = Depends(get_current_admin)):
    import crm
    old = await load_deal(deal_id, user)
    lines = old.get("lines") or []
    if not any(x["id"] == line_id for x in lines):
        raise HTTPException(status_code=404, detail="Line not found")
    ctx = await context()
    edited = build_lines([body.model_copy(update={"id": line_id})], ctx, lines)[0] if (body.product_id or body.product) else None
    if edited is None:
        base = next(x for x in lines if x["id"] == line_id)
        p = ctx.cat.by_id.get(base.get("product_id")) or {"id": base.get("product_id"), "name": base.get("product"), "family": base.get("family")}
        try:
            edited = cl.build_line(body.model_dump(exclude_none=True, exclude={"id", "product_id", "product"}), p, ctx.fx, now_iso(), base)
        except ValueError as exc:
            _err(422, "invalid_line", str(exc))
        edited["confirmed"] = True
    new_lines = [edited if x["id"] == line_id else x for x in lines]
    new = {**old, "lines": new_lines}
    if all(x.get("confirmed") for x in new_lines):
        new.update({"product_review": "done", "product_proposal": None, "product_flags": None})
    await save_deal(old, new, user, ctx, lines_changed=True)
    return await crm.get_deal(deal_id, user)


@router.delete("/deals/{deal_id}/lines/{line_id}", dependencies=[can_work])
async def delete_line(deal_id: str, line_id: str, user: dict = Depends(get_current_admin)):
    import crm
    old = await load_deal(deal_id, user)
    lines = old.get("lines") or []
    if not any(x["id"] == line_id for x in lines):
        raise HTTPException(status_code=404, detail="Line not found")
    ctx = await context()
    new = {**old, "lines": [x for x in lines if x["id"] != line_id]}
    await save_deal(old, new, user, ctx, lines_changed=True)
    return await crm.get_deal(deal_id, user)


async def _can_approve(d: dict, user: dict) -> bool:
    import crm
    if user.get("role") == "admin":
        return True
    people = await crm.people_map()
    owner = crm.person_for(d.get("owner"), people) or {}
    me = cm.name_key(user.get("name"))
    if owner.get("reports_to") and cm.name_key(owner["reports_to"]) == me:
        return True
    appr = d.get("approval") or {}
    return bool(appr.get("approver") and appr["approver"].lower() == (user.get("email") or "").lower())


@router.post("/deals/{deal_id}/approval", dependencies=[can_work])
async def deal_approval(deal_id: str, body: ApprovalIn, user: dict = Depends(get_current_admin)):
    """Discount approval: the rep requests, their manager (or an admin) approves or rejects."""
    import crm
    old = await load_deal(deal_id, user)
    ctx = await context()
    md = cl.max_discount(old.get("lines"))
    appr = dict(old.get("approval") or {})
    new = dict(old)
    if body.action == "request":
        if md <= ctx.approval_pct:
            _err(422, "no_approval_needed", f"No line has a discount above {ctx.approval_pct:g}%: nothing to approve")
        if appr.get("status") == "pending":
            return {"approval": appr}
        mgr = await _manager_email(old.get("owner"))
        new["approval"] = {"status": "pending", "requested_by": user.get("email"), "approver": mgr, "at": now_iso(), "max_discount": md,
                           "threshold": ctx.approval_pct, "note": body.note}
        await notify(mgr, "approval_requested", f"Approval needed: {old.get('name')}", body.note or f"A {md:g}% discount needs your approval.", old)
        kind = "approval_requested"
    else:
        if appr.get("status") != "pending":
            _err(409, "not_pending", "There is no pending approval on this deal")
        if not await _can_approve(old, user):
            raise HTTPException(status_code=403, detail="Only the rep's manager or an admin can decide this approval")
        status = "approved" if body.action == "approve" else "rejected"
        new["approval"] = {**appr, "status": status, "decided_by": user.get("email"), "decided_at": now_iso(), "note": body.note, "max_discount": md}
        await notify(appr.get("requested_by"), f"approval_{status}", f"Discount {status}: {old.get('name')}", body.note or "", old)
        kind = f"approval_{status}"
    new["approval"] = {k: v for k, v in new["approval"].items() if v is not None}
    await save_deal(old, new, user, ctx, extra_events=[{"kind": kind, "field": "approval", "to": new["approval"]["status"], "text": body.note}],
                    check_mandate=False)
    return {"approval": new["approval"], "deal": crm._deal_row({**old, **new})}


# --- API: products ------------------------------------------------------------------------------------------------------------

class ProductIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    family: Optional[str] = Field(default=None, max_length=80)
    aliases: Optional[List[str]] = Field(default=None, max_length=50)
    list_price: Optional[float] = Field(default=None, ge=0, le=1e10)
    unit: Optional[str] = Field(default=None, max_length=30)
    kind: Optional[Literal["license", "service", "support"]] = None
    active: Optional[bool] = None


class FamilyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    active: bool = True


class FamiliesIn(BaseModel):
    lines: List[FamilyIn] = Field(max_length=100)


class SuggestIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=300)
    text: Optional[str] = Field(default=None, max_length=8000)
    products: Optional[str] = Field(default=None, max_length=2000)
    pipeline: Optional[str] = Field(default=None, max_length=60)
    amount: Optional[float] = Field(default=None, ge=0, le=1e11)


@router.get("/products")
async def list_products(include_inactive: bool = False):
    ctx = await context()
    used = Counter()
    for d in await _deals_light():
        for x in d.get("lines") or []:
            used[x.get("product_id")] += 1
    rows = [{**p, "deals": used.get(p["id"], 0)} for p in sorted(ctx.products, key=lambda p: (p.get("family") or "", p["name"]))
            if include_inactive or p.get("active", True)]
    fams = [{**f, "products": sum(1 for p in ctx.products if p.get("family") == f["name"])} for f in ctx.families]
    return {"products": rows, "families": fams}


async def _deals_light() -> List[dict]:
    import crm
    return await crm._deals_all()


async def _dup_product(name: str, exclude: Optional[str] = None) -> None:
    k = cl.norm(name)
    async for p in _db().crm_products.find({}, {"_id": 0, "id": 1, "name": 1}):
        if p["id"] != exclude and cl.norm(p["name"]) == k:
            _err(409, "duplicate", f"{p['name']} is already in the catalogue")


@router.post("/products", status_code=201, dependencies=[admin_only])
async def create_product(body: ProductIn, user: dict = Depends(get_current_admin)):
    if not body.name or not body.family:
        _err(422, "missing", "A product needs a name and a product line")
    ctx = await context()
    if body.family not in {f["name"] for f in ctx.families}:
        _err(422, "unknown_family", f"{body.family} is not a product line: add it first")
    await _dup_product(body.name)
    doc = {"id": _id(), "name": body.name.strip(), "family": body.family, "aliases": [a.strip() for a in body.aliases or [] if a.strip()],
           "list_price": body.list_price, "unit": body.unit or "each", "kind": body.kind or cl.kind_of(body.family),
           "active": True if body.active is None else body.active, "origin": "admin", "created_by": user.get("email"), "created_at": now_iso()}
    doc = {k: v for k, v in doc.items() if v is not None}
    await _db().crm_products.insert_one(dict(doc))
    cache.bump("crm")
    return doc


@router.patch("/products/{product_id}", dependencies=[admin_only])
async def patch_product(product_id: str, body: ProductIn, user: dict = Depends(get_current_admin)):
    db = _db()
    p = await db.crm_products.find_one({"id": product_id}, {"_id": 0})
    if not p:
        raise HTTPException(status_code=404, detail="Product not found")
    ctx = await context()
    vals = body.model_dump(exclude_none=True)
    if "family" in vals and vals["family"] not in {f["name"] for f in ctx.families}:
        _err(422, "unknown_family", f"{vals['family']} is not a product line")
    if "name" in vals:
        await _dup_product(vals["name"], exclude=product_id)
    if "aliases" in vals:
        vals["aliases"] = [a.strip() for a in vals["aliases"] if a.strip()]
    vals["updated_at"], vals["updated_by"] = now_iso(), user.get("email")
    await db.crm_products.update_one({"id": product_id}, {"$set": vals})
    cache.bump("crm")
    if ("family" in vals and vals["family"] != p.get("family")) or ("name" in vals and vals["name"] != p["name"]):
        job = relabel_lines(product_id, p, vals)
        if _bg():
            asyncio.create_task(job)
        else:
            await job
    return await db.crm_products.find_one({"id": product_id}, {"_id": 0})


async def relabel_lines(product_id: str, before: dict, vals: dict) -> int:
    """A product renamed or moved to another line: deal lines that carry it follow (support lines keep their own line)."""
    import ops
    ctx = await context()
    n = 0
    async for d in _db().crm_deals.find({"lines.product_id": product_id}, {"_id": 0, "extra": 0}):
        new = dict(d)
        lines = []
        for x in d.get("lines") or []:
            if x.get("product_id") == product_id:
                x = dict(x)
                if "name" in vals:
                    x["product"] = vals["name"]
                if "family" in vals and x.get("kind") != "support" and x.get("family") == before.get("family"):
                    x["family"] = vals["family"]
            lines.append(x)
        new["lines"] = lines
        cl.apply_lines(new)
        cl.weigh(new, ctx.pipeline_for(new), ctx.wcfg)
        await _db().crm_deals.update_one({"id": d["id"]}, {"$set": {k: new[k] for k in ("lines", "product_families", "line_products", "weighted_amount",
                                                                                         "probability", "weighting") if k in new}})
        n += 1
        await ops.breathe()
    cache.bump("crm")
    return n


@router.get("/product-lines")
async def get_product_lines():
    return {"lines": await families()}


@router.put("/product-lines", dependencies=[admin_only])
async def put_product_lines(body: FamiliesIn, user: dict = Depends(get_current_admin)):
    """Add product lines or switch them off. The default lines cannot be removed, only switched off."""
    seen = {}
    for f in body.lines:
        name = cm.text(f.name, 80)
        if name:
            seen[name] = {"name": name, "active": f.active}
    current = await families()
    for f in current:  # a line not in the list keeps its state; defaults always stay
        seen.setdefault(f["name"], {"name": f["name"], "active": f["active"]})
    await _db().settings.update_one({"key": LINES_KEY}, {"$set": {"lines": list(seen.values()), "updated_at": now_iso(), "updated_by": user.get("email")}},
                                    upsert=True)
    cache.bump("crm")
    return {"lines": await families()}


@router.post("/products/suggest", dependencies=[can_work])
async def suggest_products(body: SuggestIn, user: dict = Depends(get_current_admin)):
    """Proposed product lines from what is known about a new deal: its name, notes and a products text."""
    ctx = await context()
    pl = ctx.pipelines.get(body.pipeline or "commercial")
    r = cl.infer({"name": body.name, "notes": body.text, "products_raw": body.products, "amount": body.amount}, ctx.cat, pl)
    return {"lines": r["lines"], "matches": r["matches"], "hints": r["hints"], "flags": [f for f in r["flags"] if not f.startswith("No product named")],
            "unknown": r["unknown"]}


# --- API: the Needs product lines queue ---------------------------------------------------------------------------------------

class ReviewIn(BaseModel):
    action: Literal["accept", "reject"]
    lines: Optional[List[LineIn]] = Field(default=None, max_length=50)


@router.get("/review/products")
async def review_products(user: dict = Depends(get_current_admin), stage_group: Optional[str] = None, owner: Optional[str] = None,
                          page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200)):
    import crm
    deals = [d for d in await crm.deals_for(user) if d.get("product_review") == "pending"]
    if stage_group:
        deals = [d for d in deals if d.get("stage_group") in stage_group.split("|")]
    if owner:
        deals = [d for d in deals if (d.get("owner") or "") == owner]
    order = {"open": 0, "won": 1, "review": 2, "lost": 3, "no_opp": 4}
    deals.sort(key=lambda d: (order.get(d.get("stage_group"), 5), -(d.get("amount") or 0)))
    items = [{"deal": crm._deal_row(d), "lines": d.get("lines") or [], "proposal": d.get("product_proposal") or [], "flags": d.get("product_flags") or [],
              "products_text": "; ".join(d.get("products") or [])} for d in deals[(page - 1) * per_page: page * per_page]]
    return {"total": len(deals), "page": page, "per_page": per_page, "items": items,
            "by_group": dict(Counter(d.get("stage_group") or "unknown" for d in deals))}


@router.post("/review/products/{deal_id}", dependencies=[can_work])
async def review_product(deal_id: str, body: ReviewIn, user: dict = Depends(get_current_admin)):
    """Accept (with the values as proposed or edited) or reject a deal's proposed product lines."""
    import crm
    old = await load_deal(deal_id, user)
    ctx = await context()
    new = dict(old)
    if body.action == "accept":
        if body.lines is not None:
            lines = build_lines(body.lines, ctx, (old.get("lines") or []) + (old.get("product_proposal") or []))
        else:
            lines = [{**x, "confirmed": True} for x in (old.get("lines") or old.get("product_proposal") or [])]
        if not cl.lines_ok(lines):
            _err(422, "lines_required", "Every line needs a product and a value above zero before it can be accepted.")
        new.update({"lines": lines, "product_review": "done", "product_proposal": None, "product_flags": None})
        if old.get("amount_source") != "lines":
            new["source_amount"] = old.get("amount")
    else:
        new.update({"lines": [x for x in old.get("lines") or [] if x.get("source") != "inferred"], "product_review": "rejected",
                    "product_proposal": None, "product_flags": None})
    await save_deal(old, new, user, ctx, lines_changed=True, check_mandate=False)
    return await crm.get_deal(deal_id, user)


# --- API: pipelines, weighting, quotas -------------------------------------------------------------------------------------------

class StageIn(BaseModel):
    key: str = Field(max_length=60)
    label: Optional[str] = Field(default=None, max_length=80)
    pct: Optional[float] = Field(default=None, ge=0, le=1)
    forecast_category_default: Optional[Literal["commit", "best_case", "pipeline", "omitted"]] = None
    digiprise_stage_id: Optional[str] = Field(default=None, max_length=40)
    digiprise_names: Optional[List[str]] = Field(default=None, max_length=20)


class PipelineIn(BaseModel):
    key: str = Field(max_length=60)
    name: Optional[str] = Field(default=None, max_length=80)
    digiprise_id: Optional[str] = Field(default=None, max_length=40)
    aliases: Optional[List[str]] = Field(default=None, max_length=30)
    stages: Optional[List[StageIn]] = Field(default=None, max_length=30)
    require_lines_from: Optional[str] = Field(default=None, max_length=60)
    open_cap: Optional[float] = Field(default=None, ge=0.5, le=1)
    rep_factor_mode: Optional[Literal["off", "manual", "learned"]] = None
    implied_family: Optional[str] = Field(default=None, max_length=80)
    active: Optional[bool] = None


class PipelinesIn(BaseModel):
    pipelines: List[PipelineIn] = Field(max_length=30)


@router.get("/pipelines")
async def get_pipelines():
    ctx = await context()
    counts = Counter(d.get("pipeline_key") or "commercial" for d in await _deals_light())
    return {"pipelines": [{**p, "deals": counts.get(p["key"], 0)} for p in sorted(ctx.pipelines.values(), key=lambda p: (not p.get("active", True), p["key"] != "commercial", p["name"]))]}


@router.put("/pipelines", dependencies=[admin_only])
async def put_pipelines(body: PipelinesIn, user: dict = Depends(get_current_admin)):
    """Edit pipelines: stage %, labels, the stage from which product lines are required, the open cap, the rep factor mode,
    names and aliases (an inactive pipeline made from an unknown name is mapped by switching it on or adding its alias
    to another pipeline). Deals are re-weighed in the background."""
    db = _db()
    ctx = await context()
    for p in body.pipelines:
        cur = ctx.pipelines.get(p.key)
        if not cur:
            raise HTTPException(status_code=404, detail=f"No pipeline {p.key}")
        sets = p.model_dump(exclude_none=True, exclude={"key", "stages"})
        if "require_lines_from" in sets and not cl.stage_in(cur, sets["require_lines_from"]):
            _err(422, "unknown_stage", f"{sets['require_lines_from']} is not a stage of {cur['name']}")
        if "aliases" in sets:
            sets["aliases"] = sorted({cm.name_key(a) for a in sets["aliases"] if cm.name_key(a)})
        if p.stages:
            stages = [dict(s) for s in cur.get("stages") or []]
            by_key = {s["key"]: s for s in stages}
            for s in p.stages:
                if s.key not in by_key:
                    _err(422, "unknown_stage", f"{s.key} is not a stage of {cur['name']}")
                if by_key[s.key]["group"] != "open" and s.pct is not None:
                    _err(422, "fixed_pct", "Won is always 100% and lost 0%")
                by_key[s.key].update(s.model_dump(exclude_none=True, exclude={"key"}))
            sets["stages"] = stages
        if "active" in sets and sets["active"]:
            sets["unmapped"] = False
        sets["updated_at"], sets["updated_by"] = now_iso(), user.get("email")
        await db.crm_pipelines.update_one({"key": p.key}, {"$set": sets})
    cache.bump("crm")
    await schedule_reweigh("pipelines changed", user)
    return await get_pipelines()


class WeightingIn(BaseModel):
    family_overrides: Optional[Dict[str, Dict[str, Dict[str, Optional[float]]]]] = None
    rep_factors: Optional[Dict[str, Dict[str, float]]] = None
    rep_factor_mode: Optional[Literal["off", "manual", "learned"] | Dict[str, Literal["off", "manual", "learned"]]] = None


@router.get("/weighting")
async def get_weighting():
    ctx = await context()
    w = ctx.wcfg
    return {"family_overrides": w.get("family_overrides") or {}, "rep_factors": w.get("rep_factors") or {},
            "rep_factor_mode": {k: p.get("rep_factor_mode") or "manual" for k, p in ctx.pipelines.items()},
            "learned": {k: v for k, v in (w.get("learned") or {}).items() if k != "factors"}, "rule_version": cl.RULE_VERSION,
            "families": [f["name"] for f in ctx.families if f["active"]],
            "pipelines": [{"key": p["key"], "name": p["name"], "open_cap": p.get("open_cap", 0.95),
                           "stages": [{"key": s["key"], "label": s["label"], "pct": s.get("pct"), "group": s["group"]} for s in p.get("stages") or []]}
                          for p in ctx.pipelines.values() if p.get("active", True)],
            "rule": "Weighted value of a line = USD value x min(open cap, stage % (or the product line's override) x rep factor). "
                    "Won counts 100%, lost and no opportunity 0%."}


@router.put("/weighting", dependencies=[admin_only])
async def put_weighting(body: WeightingIn, user: dict = Depends(get_current_admin)):
    db = _db()
    ctx = await context()
    sets: dict = {}
    if body.family_overrides is not None:
        clean: dict = {}
        fams = {f["name"] for f in ctx.families}
        for pk, by_fam in body.family_overrides.items():
            pl = ctx.pipelines.get(pk)
            if not pl:
                _err(422, "unknown_pipeline", f"No pipeline {pk}")
            for fam, by_stage in (by_fam or {}).items():
                if fam not in fams:
                    _err(422, "unknown_family", f"{fam} is not a product line")
                for st, pct in (by_stage or {}).items():
                    s = cl.stage_in(pl, st)
                    if not s or s["group"] != "open":
                        _err(422, "unknown_stage", f"{st} is not an open stage of {pl['name']}")
                    if pct is None:
                        continue
                    if not 0 <= float(pct) <= 1:
                        _err(422, "invalid_pct", "Percentages are between 0 and 1")
                    clean.setdefault(pk, {}).setdefault(fam, {})[st] = float(pct)
        sets["family_overrides"] = clean
    if body.rep_factors is not None:
        clean = {}
        for owner, per in body.rep_factors.items():
            for fam, f in (per or {}).items():
                if not 0.5 <= float(f) <= 2:
                    _err(422, "invalid_factor", "Rep factors are between 0.5 and 2")
                if float(f) != 1.0:
                    clean.setdefault(owner.strip(), {})[fam] = float(f)
        sets["rep_factors"] = clean
    if sets:
        sets["updated_at"], sets["updated_by"] = now_iso(), user.get("email")
        await db.settings.update_one({"key": WEIGHTING_KEY}, {"$set": sets}, upsert=True)
    if body.rep_factor_mode is not None:
        modes = body.rep_factor_mode if isinstance(body.rep_factor_mode, dict) else {k: body.rep_factor_mode for k in ctx.pipelines}
        for k, m in modes.items():
            if k not in ctx.pipelines:
                _err(422, "unknown_pipeline", f"No pipeline {k}")
            await db.crm_pipelines.update_one({"key": k}, {"$set": {"rep_factor_mode": m}})
        if "learned" in modes.values():
            await refresh_learned(force=True)
    cache.bump("crm")
    await schedule_reweigh("weighting changed", user)
    return await get_weighting()


class QuotaIn(BaseModel):
    owner_email: str = Field(min_length=3, max_length=200)
    period: str = Field(max_length=10)
    amount_usd: float = Field(ge=0, le=1e11)
    family: Optional[str] = Field(default=None, max_length=80)


class QuotasIn(BaseModel):
    quotas: List[QuotaIn] = Field(max_length=2000)


_PERIOD = re.compile(r"\d{4}(-Q[1-4]|-\d{2})?")


@router.get("/quotas")
async def get_quotas(period: Optional[str] = None, owner_email: Optional[str] = None):
    q: dict = {}
    if period:
        q["period"] = period
    if owner_email:
        q["owner_email"] = owner_email.lower()
    rows = await _db().crm_quotas.find(q, {"_id": 0}).sort([("period", 1), ("owner_email", 1)]).to_list(5000)
    team: Dict[str, float] = {}
    for r in rows:
        if not r.get("family"):
            team[r["period"]] = round(team.get(r["period"], 0) + r["amount_usd"], 2)
    return {"quotas": rows, "team": [{"period": p, "amount_usd": v} for p, v in sorted(team.items())]}


@router.put("/quotas", dependencies=[admin_only])
async def put_quotas(body: QuotasIn, user: dict = Depends(get_current_admin)):
    """Set quotas per person and period (YYYY-Qn, YYYY-MM or YYYY), optionally per product line. 0 removes one."""
    db = _db()
    fams = {f["name"] for f in (await context()).families}
    for q in body.quotas:
        if not _PERIOD.fullmatch(q.period):
            _err(422, "invalid_period", "Periods are YYYY-Qn, YYYY-MM or YYYY")
        if q.family and q.family not in fams:
            _err(422, "unknown_family", f"{q.family} is not a product line")
        key = {"owner_email": q.owner_email.lower().strip(), "period": q.period, "family": q.family or None}
        if q.amount_usd == 0:
            await db.crm_quotas.delete_many(key)
            continue
        await db.crm_quotas.update_one(key, {"$set": {"amount_usd": round(q.amount_usd, 2), "updated_at": now_iso(), "updated_by": user.get("email")},
                                             "$setOnInsert": {"id": _id()}}, upsert=True)
    cache.bump("crm")
    return await get_quotas()


# --- Re-weighing every deal (rule or settings changed, the one-time migration, nightly learned factors) --------------------------

REWEIGH_LOCK = asyncio.Lock()


async def reweigh_all(reason: str, *, events: bool = True, by: Optional[str] = None) -> dict:
    """Map every deal to its pipeline and recompute its weighting. With `events`, each open deal whose weighted value
    changed gets a "reweighted" event (the movement waterfall explains it)."""
    import ops
    async with REWEIGH_LOCK:
        cache.bump("crm")
        ctx = await context()
        db = _db()
        n = Counter()
        ops_, evs = [], []
        fields = {"_id": 0, "id": 1, "stage": 1, "stage_group": 1, "lines": 1, "amount": 1, "owner": 1, "pipeline": 1, "pipeline_id": 1, "pipeline_key": 1,
                  "product_families": 1, "weighted_amount": 1, "probability": 1, "weighting": 1, "forecast_category": 1, "mandate": 1, "needs_lines": 1}
        async for d in db.crm_deals.find({"merged_into": {"$exists": False}}, fields):
            new = dict(d)
            pl = ctx.pipeline_for(new)
            if not new.get("forecast_category"):
                new["forecast_category"] = cl.forecast_default(pl, new.get("stage"))
            cl.weigh(new, pl, ctx.wcfg)
            new["needs_lines"] = needs_lines(new, ctx) or None
            sets = {k: new[k] for k in ("pipeline_key", "weighted_amount", "probability", "weighting", "forecast_category", "needs_lines")
                    if new.get(k) != d.get(k) and new.get(k) is not None}
            unset = {"needs_lines": ""} if d.get("needs_lines") and not new.get("needs_lines") else {}
            n["deals"] += 1
            if sets or unset:
                ops_.append(UpdateOne({"id": d["id"]}, {**({"$set": sets} if sets else {}), **({"$unset": unset} if unset else {})}))
                n["changed"] += 1
                if events and d.get("stage_group") == "open" and (d.get("weighted_amount") or 0) != (new.get("weighted_amount") or 0):
                    evs.append({"id": _id(), "deal_id": d["id"], "at": _today(), "detected_at": now_iso(), "source": "markhub", "kind": "reweighted",
                                "field": "weighting", "text": reason, "by": by, "amount_before": d.get("amount"), "amount_after": new.get("amount"),
                                "weighted_before": d.get("weighted_amount"), "weighted_after": new.get("weighted_amount")})
            if len(ops_) >= 500:
                await db.crm_deals.bulk_write(ops_, ordered=False)
                ops_ = []
            await ops.breathe()
        if ops_:
            await db.crm_deals.bulk_write(ops_, ordered=False)
        if evs:
            for i in range(0, len(evs), 500):
                await db.crm_deal_events.insert_many([{k: v for k, v in e.items() if v is not None} for e in evs[i:i + 500]])
        n["events"] = len(evs)
        await ctx.save_new_pipelines()
        cache.bump("crm")
        return dict(n)


async def schedule_reweigh(reason: str, user: Optional[dict] = None) -> None:
    job = reweigh_all(reason, by=(user or {}).get("email"))
    if _bg():
        async def go():
            try:
                await job
            except Exception:  # noqa: BLE001
                logger.exception("CRM re-weighing failed")
        asyncio.create_task(go())
    else:
        await job


async def refresh_learned(force: bool = False) -> bool:
    """Learned rep factors, once a day. True when they changed."""
    import crm
    w = await weighting_cfg()
    today = _today()
    if not force and (w.get("learned") or {}).get("computed_for") == today:
        return False
    deals = await crm._deals_all()
    learned = cl.learned_factors(deals, today)
    changed = (w.get("learned") or {}).get("factors") != learned["factors"]
    await _db().settings.update_one({"key": WEIGHTING_KEY}, {"$set": {"learned": learned}}, upsert=True)
    cache.bump("crm")
    return changed


async def maintain() -> None:
    """From the ops loop: the one-time weighting migration (pipelines mapped, weighted value by the new rule, no events),
    then the nightly learned rep factors."""
    db = _db()
    done = await db.settings.find_one({"key": "crm_migrations"}, {"_id": 0, "done": 1}) or {}
    if MIGRATION_KEY not in (done.get("done") or []):
        if not await db.crm_deals.find_one({}, {"_id": 1}):
            await db.settings.update_one({"key": "crm_migrations"}, {"$addToSet": {"done": MIGRATION_KEY}}, upsert=True)
        elif not REWEIGH_LOCK.locked():
            await reweigh_all("weighting rule v1", events=False)
            await db.settings.update_one({"key": "crm_migrations"}, {"$addToSet": {"done": MIGRATION_KEY}}, upsert=True)
    if await refresh_learned():
        if any(p.get("rep_factor_mode") == "learned" for p in (await context()).pipelines.values()):
            await reweigh_all("learned rep factors updated")


# --- Product repair (dry run -> apply -> undo) ------------------------------------------------------------------------------------

class _Log:
    """crm_product_migrations: what each chunk of a product repair changed, in order."""

    def __init__(self, run_id: str):
        self.run_id, self.seq = run_id, 0

    async def add(self, coll: str, op: str, items: list) -> None:
        if items:
            self.seq += 1
            await _db().crm_product_migrations.insert_one({"run_id": self.run_id, "seq": self.seq, "coll": coll, "op": op, "items": items, "at": now_iso()})


async def coverage() -> dict:
    """How well deals are tagged with product lines (the repair report's before and after)."""
    deals = await _db().crm_deals.find({"merged_into": {"$exists": False}, "in_source": {"$ne": False}},
                                       {"_id": 0, "lines": 1, "product_review": 1, "amount": 1, "stage_group": 1, "products": 1}).to_list(None)
    n = len(deals)
    with_lines = [d for d in deals if d.get("lines")]
    confirmed = [d for d in with_lines if all(x.get("confirmed") for x in d["lines"])]
    fam_amount: Counter = Counter()
    for d in deals:
        if d.get("stage_group") not in ("open", "won"):
            continue
        if d.get("lines"):
            for x in d["lines"]:
                fam_amount[x.get("family") or "Other"] += x.get("value_usd") or 0
        else:
            fam_amount["Unassigned"] += d.get("amount") or 0
    pct = lambda a: round(100 * a / n, 1) if n else 0
    return {"deals": n, "with_lines": len(with_lines), "with_lines_pct": pct(len(with_lines)), "confirmed": len(confirmed),
            "multi_product": sum(1 for d in deals if len(d.get("products") or []) > 1),
            "needs_review": sum(1 for d in deals if d.get("product_review") == "pending"),
            "open_won_amount_by_line": {k: round(v, 2) for k, v in fam_amount.most_common()}}


async def seed_from_imports(dry: bool, log: Optional[_Log]) -> dict:
    """Every product value seen in imported deals goes into the catalogue: a misspelling becomes an alias of the product
    it fits, an unknown name a new product in the line its words suggest."""
    db = _db()
    ctx = await context()
    cat = ctx.cat
    seen: Counter = Counter()
    async for d in db.crm_deals.find({"products": {"$exists": True}, "merged_into": {"$exists": False}}, {"_id": 0, "products": 1}):
        for seg in cl.segments(d.get("products")):
            whole = cat.match(seg[0])
            if whole and whole[2] in ("exact", "alias"):
                continue
            for t in (seg[1:] if len(seg) > 2 else seg[:1]):
                seen[t] += 1
    new_products, aliases = [], {}
    names = set(cat.exact) | set(cat.alias)
    for t, _cnt in seen.most_common():
        k = cl.norm(t)
        if not k or k in names:
            continue
        m = cat.match(t)
        if m and m[2] in ("exact", "alias"):
            continue
        if m and m[2] == "fuzzy":
            aliases.setdefault(m[0]["id"], []).append(t)
        else:
            fam = cm.product_family(t)
            new_products.append({"id": _id(), "name": t, "family": fam, "aliases": [], "unit": "each", "kind": cl.kind_of(fam), "active": True,
                                 "origin": "import", "created_at": now_iso()})
        names.add(k)
    if not dry:
        if new_products:
            await db.crm_products.insert_many([dict(p) for p in new_products])
            await log.add("crm_products", "inserted", [p["id"] for p in new_products])
        befores = []
        for pid, al in aliases.items():
            p = cat.by_id[pid]
            befores.append({"id": pid, "before": {"aliases": p.get("aliases") or []}})
            await db.crm_products.update_one({"id": pid}, {"$set": {"aliases": list(dict.fromkeys((p.get("aliases") or []) + al))}})
        await log.add("crm_products", "set", befores)
        cache.bump("crm")
    return {"products_added": len(new_products), "aliases_added": sum(len(v) for v in aliases.values()),
            "new_products": [{"name": p["name"], "family": p["family"]} for p in new_products][:60]}


async def run_product_repair(run: dict) -> None:
    import crm
    import ops
    db = _db()
    rid, dry = run["id"], bool(run.get("dry_run"))
    await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "running", "started_at": now_iso()}})
    try:
        before = await coverage()
        log = None if dry else _Log(rid)
        counts: Counter = Counter()
        seeded = await seed_from_imports(dry, log)
        counts.update({k: v for k, v in seeded.items() if isinstance(v, int)})
        cache.bump("crm")
        ctx = await context()
        if dry:  # what the catalogue would hold after seeding
            extra = [{"id": "new:" + p["name"], "name": p["name"], "family": p["family"], "kind": cl.kind_of(p["family"]), "aliases": []}
                     for p in seeded["new_products"]]
            ctx.cat = cl.Catalogue(ctx.products + extra)
        ops_, befores, evs, ev_ids = [], [], [], []
        today = _today()
        families_after: Counter = Counter()
        async for d in db.crm_deals.find({"merged_into": {"$exists": False}}, {"_id": 0}):
            counts["deals"] += 1
            if _kept(d) or d.get("product_review") in ("done", "rejected"):
                counts["kept"] += 1
                continue
            new = dict(d)
            pl = ctx.pipeline_for(new)
            if not new.get("forecast_category"):
                new["forecast_category"] = cl.forecast_default(pl, new.get("stage"))
            r = apply_inference(new, ctx, pl)
            cl.apply_lines(new)
            cl.weigh(new, pl, ctx.wcfg)
            new["needs_lines"] = needs_lines(new, ctx) or None
            if new["product_review"] == "auto":
                counts["applied_auto"] += 1
            elif new.get("lines"):
                counts["applied_needs_review"] += 1
            elif new.get("product_proposal"):
                counts["proposed_only"] += 1
            else:
                counts["no_product_found"] += 1
            if r.get("multi"):
                counts["multi_product"] += 1
            if any(f.startswith("Lines add up") for f in r["flags"]):
                counts["total_mismatch"] += 1
            for x in new.get("lines") or []:
                families_after[x.get("family")] += 1
            sets = {k: new.get(k) for k in REVIEW_FIELDS if new.get(k) != d.get(k)}
            if not sets:
                counts["unchanged"] += 1
                continue
            counts["deals_changed"] += 1
            if dry:
                continue
            befores.append({"id": d["id"], "before": {k: d.get(k) for k in sets}})
            real = {k: v for k, v in sets.items() if v not in (None, [], {}, "")}
            gone = {k: "" for k, v in sets.items() if v in (None, [], {}, "")}
            ops_.append(UpdateOne({"id": d["id"]}, {**({"$set": real} if real else {}), **({"$unset": gone} if gone else {})}))
            if _line_sig(d.get("lines")) != _line_sig(new.get("lines")):
                eid = _id()
                ev_ids.append(eid)
                evs.append({k: v for k, v in {"id": eid, "deal_id": d["id"], "at": today, "detected_at": now_iso(), "source": "repair", "kind": "lines_changed",
                                              "field": "lines", "from": len(d.get("lines") or []), "to": len(new.get("lines") or []),
                                              "amount_before": d.get("amount"), "amount_after": new.get("amount"), "weighted_before": d.get("weighted_amount"),
                                              "weighted_after": new.get("weighted_amount")}.items() if v is not None})
            if len(ops_) >= 200:
                await log.add("crm_deals", "set", befores)
                await db.crm_deals.bulk_write(ops_, ordered=False)
                ops_, befores = [], []
            await ops.breathe()
        if not dry:
            if ops_:
                await log.add("crm_deals", "set", befores)
                await db.crm_deals.bulk_write(ops_, ordered=False)
            if evs:
                await log.add("crm_deal_events", "inserted", ev_ids)
                for i in range(0, len(evs), 500):
                    await db.crm_deal_events.insert_many(evs[i:i + 500])
            await ctx.save_new_pipelines()
            cache.bump("crm")
            await crm.rollup_companies()
        after = None if dry else await coverage()
        report = {"before": before, "after": after, "counts": {(f"would_{k}" if dry and k not in ("deals", "kept") else k): v for k, v in counts.items()},
                  "new_products": seeded["new_products"], "lines_by_family": dict(families_after)}
        await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "done", "finished_at": now_iso(), "report": report}})
    except Exception as exc:  # noqa: BLE001
        logger.exception("CRM product repair %s failed", rid)
        await db.crm_repair_runs.update_one({"id": rid}, {"$set": {"status": "failed", "finished_at": now_iso(), "error": str(exc)[:500]}})


async def undo_product_run(run_id: str) -> dict:
    """Put back everything a product repair run changed, newest change first."""
    import ops
    db = _db()
    n = Counter()
    for e in await db.crm_product_migrations.find({"run_id": run_id}, {"_id": 0}).sort("seq", -1).to_list(None):
        coll = db[e["coll"]]
        if e["op"] == "inserted":
            await coll.delete_many({"id": {"$in": e["items"]}})
        elif e["op"] == "set":
            ops_ = []
            for it in e["items"]:
                sets = {k: v for k, v in it["before"].items() if v not in (None, [], {}, "")}
                unsets = {k: "" for k, v in it["before"].items() if v in (None, [], {}, "")}
                upd = {**({"$set": sets} if sets else {}), **({"$unset": unsets} if unsets else {})}
                if upd:
                    ops_.append(UpdateOne({"id": it["id"]}, upd))
            if ops_:
                await coll.bulk_write(ops_, ordered=False)
        n[e["op"]] += len(e["items"])
        await ops.breathe()
    cache.bump("crm")
    return dict(n)


async def run_product_undo(run: dict) -> None:
    import crm
    db = _db()
    try:
        n = await undo_product_run(run["id"])
        await crm.rollup_companies()
        await db.crm_repair_runs.update_one({"id": run["id"]}, {"$set": {"status": "undone", "undone_at": now_iso(), "undo_counts": n}})
    except Exception as exc:  # noqa: BLE001
        logger.exception("CRM product repair undo %s failed", run["id"])
        await db.crm_repair_runs.update_one({"id": run["id"]}, {"$set": {"status": "undo_failed", "error": str(exc)[:500]}})


class RepairIn(BaseModel):
    dry_run: bool = True


@router.post("/repair/products", status_code=202, dependencies=[admin_only])
async def start_product_repair(body: RepairIn, user: dict = Depends(get_current_admin)):
    """Tag imported deals with product lines (dry run by default: a report of what would change)."""
    import crm_links
    db = _db()
    if await db.crm_repair_runs.find_one({"status": {"$in": ["queued", "running", "undo_queued", "undoing"]}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail="A repair is already running. Wait for it to finish.")
    run = {"id": _id(), "kind": "products", "dry_run": body.dry_run, "status": "queued", "by": user.get("email"), "created_at": now_iso()}
    await db.crm_repair_runs.insert_one(dict(run))
    if _bg():
        crm_links.kick_repairs()
    return run


# --- Movement: the weighted waterfall --------------------------------------------------------------------------------------------

async def weighted_movement(deals: List[dict], start: str, end: str) -> dict:
    """The weighted waterfall for the deals a person sees (crm_lines.weighted_waterfall)."""
    ids = [d["id"] for d in deals]
    fields = {"_id": 0, "deal_id": 1, "at": 1, "detected_at": 1, "kind": 1, "field": 1, "from": 1, "to": 1, "weighted_before": 1, "weighted_after": 1,
              "amount_before": 1}
    events = []
    for i in range(0, len(ids), 2000):
        events += await _db().crm_deal_events.find({"deal_id": {"$in": ids[i:i + 2000]}, "at": {"$gte": start}, "kind": {"$ne": "note"}}, fields).to_list(None)
    return cl.weighted_waterfall(deals, events, start, end)


def line_shares(d: dict) -> List[tuple]:
    """(product line, share of the deal's amount, line) for each line; a deal without lines is one 'Unassigned' share."""
    lines = d.get("lines") or []
    amt = d.get("amount") or 0
    if not lines:
        return [("Unassigned", 1.0, None)]
    return [(x.get("family") or "Other", ((x.get("value_usd") or 0) / amt) if amt else 1 / len(lines), x) for x in lines]

