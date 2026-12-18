"""Visitor intent tracking and lead rollup.

POST /api/track receives batched behaviour events from the website (sent with
navigator.sendBeacon only after the visitor accepts analytics cookies). Each
anonymous visitor accumulates decayed product scores. When the visitor
identifies themselves through any form, the visitor is linked to a lead
(one per email) and the lead is re-scored and staged - see scoring.py.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response

import cache
import scoring
from database import db, now_iso

logger = logging.getLogger("solix.intent")
router = APIRouter(prefix="/api", tags=["intent"])

MAX_BODY = 32 * 1024
MAX_EVENTS = 50
RATE_WINDOW, RATE_MAX = 60, 60  # batches per IP per minute
SEEN_KEEP = 300
_hits: dict[str, deque] = defaultdict(deque)


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_MAX:
        return True
    q.append(now)
    if len(_hits) > 5000:  # keep memory bounded on a small instance
        for k in list(_hits)[:1000]:
            _hits.pop(k, None)
    return False


def _client_ip(request: Request) -> str:
    """The client address, resolved by client_ip.py (configurable, not the spoofable first entry)."""
    import client_ip as _cip
    return _cip.client_ip(request)


def _s(v, n: int) -> Optional[str]:
    return str(v)[:n] if v not in (None, "") else None


async def get_scoring_settings() -> dict:
    """Read on every tracking beacon, so memoised briefly; saving the settings clears it (cache.bump("scoring"))."""
    async def load():
        doc = await db.settings.find_one({"key": "scoring"}, {"_id": 0}) or {}
        return {**scoring.DEFAULT_SETTINGS, **{k: doc[k] for k in scoring.DEFAULT_SETTINGS if k in doc}}
    return dict(await cache.memo("scoring", "settings", 30, load))


def _touch(ctx: dict, landing: Optional[str]) -> dict:
    import tracking_sites
    return {**tracking_sites.stamp(ctx),
        "utm_source": _s(ctx.get("utm_source"), 80), "utm_medium": _s(ctx.get("utm_medium"), 80),
        "utm_campaign": _s(ctx.get("utm_campaign"), 120), "utm_term": _s(ctx.get("utm_term"), 120),
        "utm_content": _s(ctx.get("utm_content"), 120),
        # Only the referring site and path: a query string can carry personal data (older tags sent the full URL).
        "referrer": _s(str(ctx.get("referrer") or "").split("?", 1)[0].split("#", 1)[0], 300),
        "landing": _s(landing or ctx.get("landing"), 300), "at": now_iso(),
    }


@router.post("/track", status_code=204)
async def track(request: Request):
    """Batched behaviour events. Body is JSON sent as text/plain (sendBeacon)."""
    if _rate_limited(_client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many requests")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")
    vid = _s(body.get("visitor_id"), 64)
    sid = _s(body.get("session_id"), 64)
    events = body.get("events") if isinstance(body.get("events"), list) else []
    if not vid or len(vid) < 8 or not events:
        return Response(status_code=204)
    ctx = body.get("context") if isinstance(body.get("context"), dict) else {}
    ip = _client_ip(request)
    internal = None
    try:  # staff: a sandbox copy of the site, an internal network, or a browser marked internal (?solix_internal=1)
        import internal_traffic
        internal = await internal_traffic.classify(ip=ip, device=ctx.get("internal") in (True, 1, "1", "true"),
                                                   site=_s(ctx.get("site"), 255) or None,
                                                   environment="test" if ctx.get("test") in (True, 1, "1", "true") else None)
    except Exception:  # noqa: BLE001 - never affects tracking
        logger.exception("internal traffic check failed")
    visitor = await ingest(vid, sid or "none", events[:MAX_EVENTS], ctx, internal=internal)
    try:  # which sites are sending beacons, and with which tag version (Admin > Dashboard > Tracking by site)
        await _note_site(ctx, visitor)
    except Exception:  # noqa: BLE001 - never affects tracking
        logger.exception("tracking site note failed")
    try:  # which organisation's network this consenting visitor is on (Radar "visit" signal); the address is never stored.
        # Not for a visitor whose browser sends Global Privacy Control: the lookup uses third-party providers.
        import radar_visitors
        if ctx.get("gpc") not in (True, 1, "1", "true"):
            radar_visitors.schedule(vid, ip, visitor.get("org_checked_at"))
    except Exception:  # noqa: BLE001 - never affects tracking
        logger.exception("visitor identification could not start")
    return Response(status_code=204)


# Events about a page or file: each is stamped with what that content is (type, buying stage, industry).
CONTENT_EVENTS = {"page_view", "engaged", "deep_scroll", "resource_view", "resource_download", "cta_click", "pricing_intent", "form_view", "form_submit"}


def site_map_stage_rank(stage: Optional[str]) -> int:
    import site_map
    return site_map.STAGE_ORDER.get(stage or "", -1)


def _content(site: str, path: str, title: str = "", wp_type: str = "", terms: str = "") -> Optional[dict]:
    """What the page or file is. solix.com (and its sandbox copies): the page map, else classified on the spot.
    The prototype: its address rules (its own resources register their products on the page)."""
    if not path.startswith("/"):
        return None
    try:
        import site_map
        if site == "prototype":
            kind, stage = site_map.page_type(site_map.norm_path(path))
            return {"type": kind, "stage": stage, "products": [], "industry": None}
        return site_map.describe(site_map.norm_path(path), (title or "")[:200], (wp_type or "")[:40], (terms or "")[:300])
    except Exception:  # noqa: BLE001 - describing content never stops tracking
        logger.exception("content description failed for %s", path)
        return None


async def _note_site(ctx: dict, visitor: dict) -> None:
    """One small record per sending host: when it last sent, which tag version, so MarkHub can show that a site's
    tracking is live (or silent) without scanning events."""
    import tracking_sites
    site = tracking_sites.stamp(ctx)
    host = site.get("host") or "(no host: prototype before Dec 2026)"
    now = now_iso()
    await db.tracking_sites.update_one({"host": host}, {
        "$set": {"site": site["site"], "origin": site.get("origin"), "last_at": now,
                 **({"tag": _s(ctx.get("v"), 20)} if ctx.get("v") else {}),
                 **({} if visitor.get("internal") else {"last_external_at": now})},
        "$setOnInsert": {"first_at": now}, "$inc": {"beacons": 1}}, upsert=True)


# Fields ingest computes; only these are written back, so a lead link, an internal flag or an organisation another
# writer stored meanwhile is never overwritten by a stale copy.
INGEST_FIELDS = ("first_touch", "sessions", "last_session", "last_touch", "content_types", "furthest_stage", "pages_count",
                 "industries", "candidate", "sites", "product_scores", "scored_at", "last_seen", "seen", "events_count")
_ingest_locks: dict = {}


async def ingest(vid: str, sid: str, events: list, ctx: dict, internal: Optional[dict] = None) -> dict:
    """One beacon batch. Concurrent batches for one visitor (several tabs, a timed flush overlapping pagehide) are
    serialised in this process and, across processes, written with compare-and-set on the visitor's `rev`: a batch
    that lost the race recomputes from the fresh record, and its events are stored only once its update has won."""
    import asyncio
    from pymongo.errors import DuplicateKeyError
    entry = _ingest_locks.setdefault(vid, [asyncio.Lock(), 0])  # [lock, batches using it]
    entry[1] += 1
    try:
        async with entry[0]:
            for _ in range(5):
                try:
                    out = await _ingest_once(vid, sid, events, ctx, internal)
                except DuplicateKeyError:  # another process created the visitor first
                    out = None
                if out is not None:
                    return out
            logger.warning("visitor %s: ingest kept losing the race; batch dropped", vid[:12])
            return await db.visitors.find_one({"id": vid}, {"_id": 0}) or {"id": vid}
    finally:
        entry[1] -= 1
        if entry[1] <= 0:
            _ingest_locks.pop(vid, None)


async def _ingest_once(vid: str, sid: str, events: list, ctx: dict, internal: Optional[dict] = None) -> Optional[dict]:
    """One attempt; None when another writer changed the visitor first (the caller tries again)."""
    import tracking_sites
    settings = await get_scoring_settings()
    now = now_iso()
    site = tracking_sites.stamp(ctx)
    visitor = await db.visitors.find_one({"id": vid}, {"_id": 0})
    new_visitor = visitor is None
    rev = (visitor or {}).get("rev")
    import internal_traffic
    newly_internal = bool(internal) and not (visitor or {}).get("internal") and not internal_traffic.locked_out(visitor)
    if new_visitor:
        visitor = {
            "id": vid, "created_at": now, "sessions": 0, "last_session": None, "product_scores": {}, "scored_at": now,
            "industries": {}, "events_count": 0, "pages_count": 0, "first_touch": _touch(ctx, None), "seen": [],
            "lang": _s(ctx.get("lang"), 8), "lead_id": None, "candidate": False, "sites": [],
        }
    scores = scoring.decay_scores(visitor.get("product_scores") or {}, visitor.get("scored_at"), settings["half_life_days"])
    seen = deque(visitor.get("seen") or [], maxlen=SEEN_KEEP)
    if not visitor.get("first_touch"):  # stub created by a form that beat the first beacon
        visitor["first_touch"] = _touch(ctx, None)
    if visitor.get("last_session") != sid:
        visitor["sessions"] = (visitor.get("sessions") or 0) + 1
        visitor["last_session"] = sid
        visitor["last_touch"] = _touch(ctx, None)
    docs = []
    titles: dict = {}  # path -> page title from this batch's page view, so its other events are described alike
    for ev in events:
        if isinstance(ev, dict) and isinstance(ev.get("meta"), dict) and ev["meta"].get("title"):
            titles.setdefault(_s(ev.get("path"), 300) or "", _s(ev["meta"]["title"], 200))
    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = _s(ev.get("type"), 32)
        if etype not in scoring.EVENT_TYPES:
            continue
        path = _s(ev.get("path"), 300) or ""
        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        meta = {k: _s(v, 200) for k, v in list(meta.items())[:8] if isinstance(k, str)}
        server_topics = scoring.topics_for_path(path)
        client_topics = scoring.clean_topics(ev.get("topics"))
        content = _content(site["site"], path, titles.get(path) or meta.get("title") or "", meta.get("wp") or "", meta.get("terms") or "") \
            if etype in CONTENT_EVENTS else None
        if content and not server_topics and site["site"] != "prototype":
            # A solix.com page the reviewed map doesn't hold yet (new since the last rebuild, or an answer page):
            # its products come from its address, title and WordPress categories/tags.
            server_topics = content["products"]
        if etype in ("page_view", "engaged", "deep_scroll"):
            topics = server_topics or (client_topics if path.startswith("/resources/") else [])
        elif etype == "pricing_intent":
            topics = client_topics or server_topics or ([max(scores, key=scores.get)] if scores else [])
        else:
            topics = client_topics or server_topics
        # Score each (session, type, path/topic) once, so reloads and repeat clicks don't inflate intent.
        key = f"{sid}|{etype}|{path}|{','.join(topics)}|{meta.get('q') or ''}"
        points = 0.0
        if topics and key not in seen:
            points = scoring.EVENT_WEIGHTS.get(etype, 0)
            scoring.add_points(scores, topics, points)
            seen.append(key)
        if content and etype in ("page_view", "resource_view", "resource_download"):
            counts = visitor.setdefault("content_types", {})
            counts[content["type"]] = counts.get(content["type"], 0) + 1
            if site_map_stage_rank(content["stage"]) > site_map_stage_rank(visitor.get("furthest_stage")):
                visitor["furthest_stage"] = content["stage"]
        if etype == "page_view":
            visitor["pages_count"] = (visitor.get("pages_count") or 0) + 1
            ind = scoring.industry_for_path(path) or (content or {}).get("industry")
            if ind:
                visitor.setdefault("industries", {})[ind] = visitor["industries"].get(ind, 0) + 1
            if path.rstrip("/").endswith("/careers"):
                visitor["candidate"] = True
        docs.append({
            "id": str(uuid.uuid4()), "visitor_id": vid, "session_id": sid, "type": etype, "path": path,
            "topics": topics, "points": points, "meta": meta, "at": now, "at_dt": datetime.now(timezone.utc), **site,
            **({"content_type": content["type"], "stage": content["stage"], **({"industry": content["industry"]} if content.get("industry") else {})} if content else {}),
            **({"internal": True} if visitor.get("internal") or newly_internal else {}),
        })
    sites = [x for x in (visitor.get("sites") or []) if x in tracking_sites.SITES]
    if site["site"] not in sites:
        sites.append(site["site"])
    visitor.update({
        "sites": sites, "product_scores": scores, "scored_at": now, "last_seen": now, "seen": list(seen),
        "events_count": (visitor.get("events_count") or 0) + len(docs),
    })
    if new_visitor:
        res = await db.visitors.update_one({"id": vid}, {"$setOnInsert": {**visitor, "rev": 1}}, upsert=True)
        if res.upserted_id is None:
            return None  # created by someone else in the meantime
        visitor["rev"] = 1
    else:
        guard = {"id": vid, "rev": rev} if rev is not None else {"id": vid, "rev": {"$exists": False}}
        res = await db.visitors.update_one(guard, {"$set": {k: visitor[k] for k in INGEST_FIELDS if k in visitor}, "$inc": {"rev": 1}})
        if not res.matched_count:
            return None
        visitor["rev"] = (rev or 0) + 1
    if docs:
        await db.events.insert_many(docs)
    if newly_internal:  # flags this browser's history, its chats and its lead too
        await internal_traffic.mark_visitor(vid, internal)
        visitor["internal"], visitor["internal_reason"] = True, internal
    if visitor.get("lead_id"):
        await rollup_lead(visitor["lead_id"], settings)
    return visitor


# --- Leads --------------------------------------------------------------------

async def rollup_lead(lead_id: str, settings: Optional[dict] = None) -> Optional[dict]:
    """Recompute a lead's scores from its own form activity and every linked visitor."""
    settings = settings or await get_scoring_settings()
    lead = await db.leads.find_one({"id": lead_id}, {"_id": 0})
    if not lead:
        return None
    hl = settings["half_life_days"]
    direct = scoring.decay_scores(lead.get("direct_scores") or {}, lead.get("direct_scored_at"), hl)
    scores = dict(direct)
    industries: dict = {}
    pages = sessions = 0
    last_seen = lead.get("last_activity_at")
    touches = []
    content_types: dict = {}
    furthest = None
    for vid in lead.get("visitor_ids") or []:
        v = await db.visitors.find_one({"id": vid}, {"_id": 0, "product_scores": 1, "scored_at": 1, "industries": 1, "pages_count": 1, "sessions": 1, "last_seen": 1, "first_touch": 1,
                                                    "content_types": 1, "furthest_stage": 1})
        if not v:
            continue
        for k, val in scoring.decay_scores(v.get("product_scores") or {}, v.get("scored_at"), hl).items():
            scores[k] = round(scores.get(k, 0) + val, 2)
        for k, n in (v.get("industries") or {}).items():
            industries[k] = industries.get(k, 0) + n
        pages += v.get("pages_count") or 0
        sessions += v.get("sessions") or 0
        if v.get("last_seen") and (not last_seen or v["last_seen"] > last_seen):
            last_seen = v["last_seen"]
        if v.get("first_touch"):
            touches.append(v["first_touch"])
        for k, n in (v.get("content_types") or {}).items():
            content_types[k] = content_types.get(k, 0) + n
        if site_map_stage_rank(v.get("furthest_stage")) > site_map_stage_rank(furthest):
            furthest = v["furthest_stage"]
    first_touch = lead.get("first_touch") or {}
    if touches and not any(first_touch.get(k) for k in ("referrer", "utm_source", "utm_medium", "chat", "outbound")):
        # The form only knew its own page; the visitor's real landing is better attribution.
        first_touch = min(touches, key=lambda t: t.get("at") or "")
        lead["first_touch"] = first_touch
    fit, fit_breakdown = scoring.fit_score(lead)
    summary = scoring.summarize(scores, fit)
    update = {
        "direct_scores": direct, "direct_scored_at": now_iso(), "product_scores": scores, "fit_score": fit,
        "fit_breakdown": fit_breakdown, **summary, "pages_viewed": pages, "sessions": sessions,
        "industry": lead.get("industry") or (max(industries, key=industries.get) if industries else None),
        "industries": industries, "last_activity_at": last_seen,
        # The content behind the score: how many of each kind they read, and the furthest buying stage it reached.
        "content_types": content_types, "buying_stage": furthest, "channel": scoring.channel_for(first_touch), "first_touch": first_touch or None,
        "rescored_at": now_iso(),
    }
    merged = {**lead, **update}
    stage, reason = scoring.evaluate_stage(merged, settings)
    if stage != lead.get("stage"):
        update["stage"] = stage
        update["stage_reason"] = reason
        update["stage_changed_at"] = now_iso()
        if stage == "mql" and not lead.get("mql_at"):
            update["mql_at"] = now_iso()
            update["mql_line"] = summary["primary_line"]
            update["mql_product"] = summary["primary_product"]
        history = (lead.get("stage_history") or []) + [{"stage": stage, "at": now_iso(), "by": "system", "reason": reason}]
        update["stage_history"] = history[-50:]
    await db.leads.update_one({"id": lead_id}, {"$set": update})
    if update.get("stage") == "mql":
        try:  # an MQL reaches Digiprise as a contact, through the one Digiprise connection (two_way mode; crm_push.py)
            import crm_push
            await crm_push.lead({**lead, **update}, by="scoring")
        except Exception:  # noqa: BLE001 - scoring never fails because of the CRM push
            logger.exception("Digiprise push for a new MQL failed")
    return {**lead, **update}


PROFILE_FIELDS = ("name", "company", "job_title", "phone", "country", "company_size")


async def record_submission(sub: dict, *, visitor_id: Optional[str] = None, topics: Optional[list] = None, extra: Optional[dict] = None, tags: Optional[list] = None,
                            count: bool = True) -> Optional[dict]:
    """Create/update the lead behind a form submission, sign-up or chat booking. `count=False` updates the profile,
    visitor link and scores of a submission already counted (a chat sharing more details later): it adds no
    submission points and doesn't count it again."""
    stype = sub.get("type")
    email = (sub.get("email") or "").strip().lower()
    if not email or stype == "career":
        return None
    settings = await get_scoring_settings()
    now = now_iso()
    lead = await db.leads.find_one({"email": email}, {"_id": 0})
    if not lead:
        lead = {
            "id": str(uuid.uuid4()), "email": email, "created_at": now, "stage": "lead", "visitor_ids": [],
            "direct_scores": {}, "direct_scored_at": now, "submission_types": [], "submissions_count": 0,
            "owner": None, "notes": "", "tags": [], "stage_history": [{"stage": "lead", "at": now, "by": "system", "reason": f"First form: {stype}"}],
            "first_touch": None, "source": sub.get("source") or "web",
        }
        await db.leads.insert_one(dict(lead))
    profile = {**(extra or {}), **{k: sub.get(k) for k in PROFILE_FIELDS if sub.get(k)}}
    changes = {k: _s(v, 200) for k, v in profile.items() if k in PROFILE_FIELDS + ("language",) and v}
    wanted = scoring.clean_topics((topics or []) + [sub.get("interest") or ""])
    if stype == "trial" and "enterprise-content-services" not in wanted:
        wanted.append("enterprise-content-services")
    direct = scoring.decay_scores(lead.get("direct_scores") or {}, lead.get("direct_scored_at"), settings["half_life_days"])
    if count:
        scoring.add_points(direct, wanted, scoring.SUBMISSION_WEIGHTS.get(stype, 0))
    types = list(lead.get("submission_types") or [])
    if stype not in types:
        types.append(stype)
    extra_tags = [str(t)[:40] for t in (tags or [])]
    tags = list(lead.get("tags") or [])
    if stype == "partner" and "partner" not in tags:
        tags.append("partner")
    for t in extra_tags:
        if t not in tags:
            tags.append(t)
    visitor_ids = list(lead.get("visitor_ids") or [])
    first_touch = lead.get("first_touch")
    if visitor_id and 8 <= len(visitor_id) <= 64:
        # The form can arrive before the visitor's first tracking batch: reserve the
        # visitor so browsing that lands afterwards still rolls up into this lead.
        await db.visitors.update_one(
            {"id": visitor_id},
            {"$set": {"lead_id": lead["id"], "email": email}, "$setOnInsert": {"created_at": now, "product_scores": {}, "scored_at": now, "sessions": 0, "events_count": 0, "pages_count": 0}},
            upsert=True,
        )
        if visitor_id not in visitor_ids:
            visitor_ids.append(visitor_id)
        v = await db.visitors.find_one({"id": visitor_id}, {"_id": 0, "first_touch": 1})
        first_touch = first_touch or (v or {}).get("first_touch")
    if not first_touch:
        first_touch = {"chat": True, "at": now} if sub.get("source") == "chat" else {"landing": sub.get("source_page"), "at": now}
    await db.leads.update_one({"id": lead["id"]}, {"$set": {
        **changes, "direct_scores": direct, "direct_scored_at": now, "submission_types": types, "tags": tags,
        "visitor_ids": visitor_ids[-20:], "first_touch": first_touch, "last_activity_at": now, "updated_at": now,
        **({"last_submission_type": stype, "submissions_count": (lead.get("submissions_count") or 0) + 1} if count else {}),
        # A new hand-raise after a person demoted the lead lets it become an MQL again.
        **({"stage_manual": False} if count and stype in scoring.HAND_RAISE and lead.get("stage_manual") else {}),
    }})
    result = await rollup_lead(lead["id"], settings)
    import internal_traffic
    try:  # staff testing a form: flag the lead and everything linked to it, so no metric counts it
        if result:
            await internal_traffic.on_lead(result, sub)
    except Exception:
        logger.exception("internal traffic check failed for lead %s", lead["id"])
    if result and not await internal_traffic.keep_out_of_pipeline(result):
        try:  # attach the lead to its Radar account (same email domain); never blocks the lead
            import radar_service
            cid = await radar_service.link_lead(result)
            if cid:
                result["company_id"] = cid
        except Exception:
            logger.exception("radar link failed for lead %s", lead["id"])
        try:  # someone in an outbound sequence engaged here: stop emailing them and hand off
            import outbound
            await outbound.on_inbound(result, stype)
        except Exception:
            logger.exception("outbound hand-off failed for lead %s", lead["id"])
    cache.bump("reports")  # the dashboard shows new leads now, not after its cache expires
    if result and sub.get("id"):
        await db.submissions.update_one({"id": sub["id"]}, {"$set": {
            "lead_id": lead["id"], "lead_stage": result.get("stage"), "primary_line": result.get("primary_line"),
            "primary_product": result.get("primary_product"), "lead_score": result.get("score"),
        }})
    return result


ANONYMOUS_VISITOR_DAYS = 395  # 13 months, the lifetime of the tag's visitor id


async def purge_anonymous_visitors(days: int = ANONYMOUS_VISITOR_DAYS) -> int:
    """Delete browsing profiles that never became a lead and haven't been seen for `days` (their events expire
    after 180 days on their own). A lead's browsing stays with the lead and goes with it on erasure."""
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    stale = [v["id"] async for v in db.visitors.find({"lead_id": None, "last_seen": {"$lt": cut}}, {"_id": 0, "id": 1}).limit(20000)]
    for i in range(0, len(stale), 500):
        await db.events.delete_many({"visitor_id": {"$in": stale[i:i + 500]}})
        await db.visitors.delete_many({"id": {"$in": stale[i:i + 500]}})
    if stale:
        logger.info("purged %d anonymous visitor profiles not seen for %d days", len(stale), days)
    return len(stale)


async def rescore_all(limit: int = 5000) -> int:
    """Apply decay to every recently active lead (run periodically)."""
    settings = await get_scoring_settings()
    n = 0
    async for lead in db.leads.find({}, {"_id": 0, "id": 1}).sort("last_activity_at", -1).limit(limit):
        await rollup_lead(lead["id"], settings)
        n += 1
    return n
