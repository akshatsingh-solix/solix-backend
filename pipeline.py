"""The EchoLocate journey in one read, for MarkHub's Pipeline screen and sidebar.

MarkHub already runs every part of the EchoLocate design (Radar signals, contacts, the compliance gate,
grounded openers, approval, sending, replies, hand-off, learning), but each part lives on its own screen.
This module reads them together, in the order a lead travels, so a person can see where work is waiting
and jump straight to it:

    GET /api/admin/pipeline          stages 1-5 + the learning loop, the control plane, connector sync state
    GET /api/admin/pipeline/badges   the few "waiting on a person" counts the sidebar shows, cheap enough to poll

The stages follow section 3 of the EchoLocate engineering spec (its proposed five-stage grouping of the 17
recorded steps); gates carry the spec's IDs (G1-G11) so engineers and the business read the same map.

Read-only. Nothing here changes state. Each block is filled only when the user may see the feature it draws
on (Settings > Access), the same rule as the home dashboards; the rest comes back as `locked`.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends

import database
import permissions
from auth import get_current_admin

router = APIRouter(prefix="/api/admin/pipeline", tags=["pipeline"])

POSITIVE = ["interested", "meeting"]
LIVE_ENROLLMENT = ["scheduled", "active", "paused"]


def _db():
    return database.db


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _can(access: dict, feature: str, level: str = "view") -> bool:
    return permissions.RANK[access.get(feature, "none")] >= permissions.RANK[level]


def _gate(gid: str, label: str, rule: str, state: str, detail: str, link: Optional[str] = None) -> dict:
    """state: ok (enforced, nothing wrong), warn (enforced, needs a look), block (holding the line right now), off (not enforced)."""
    return {"id": gid, "label": label, "rule": rule, "state": state, "detail": detail, "link": link}


def _todo(label: str, n: int, link: str, tone: str = "warn") -> Optional[dict]:
    return {"label": label, "n": n, "link": link, "tone": tone} if n else None


async def _count(coll: str, q: dict) -> int:
    return await _db()[coll].count_documents(q)


async def _last(coll: str, q: dict, field: str) -> Optional[str]:
    doc = await _db()[coll].find_one(q, {"_id": 0, field: 1}, sort=[(field, -1)])
    return (doc or {}).get(field)


# --- Stages -------------------------------------------------------------------------------------------

async def _detect(settings: dict) -> dict:
    (accounts, signals_7d, surging, excluded, contacts, verified, new_contacts, no_email, suppressed, unrouted, unowned) = await asyncio.gather(
        _count("companies", {"signal_count": {"$gt": 0}}),
        _count("company_signals", {"first_seen_at": {"$gte": _ago(24 * 7)}}),
        _count("companies", {"surge": True}),
        _count("companies", {"excluded_reason": {"$nin": [None, ""]}}),
        _count("contacts", {}),
        _count("contacts", {"email_status": "valid"}),
        _count("contacts", {"created_at": {"$gte": _ago(24 * 7)}}),
        _count("contacts", {"email_status": "missing"}),
        _count("suppression", {}),
        _count("companies", {"route_basis": "needs_routing", "strength": {"$in": ["Strong", "Medium"]}}),
        _count("companies", {"strength": "Strong", "owner": {"$in": [None, ""]}, "excluded_reason": None}),
    )
    last_run = await _last("ops_runs", {"job": "radar_daily", "status": "ok"}, "started_at")
    return {
        "metrics": [
            {"key": "accounts", "label": "Accounts with a signal", "value": accounts, "link": "/admin/radar"},
            {"key": "signals_7d", "label": "New signals, 7 days", "value": signals_7d, "link": "/admin/radar?tab=new"},
            {"key": "surging", "label": "Surging", "value": surging, "link": "/admin/radar?tab=surge"},
            {"key": "contacts", "label": "Contacts sourced", "value": contacts, "sub": f"{verified} verified · {new_contacts} this week", "link": "/admin/outbound?tab=contacts"},
        ],
        "gates": [
            _gate("G1", "Exclusion", "Accounts in a live deal, customers and competitors are never sourced",
                  "ok", f"{excluded} account(s) excluded", "/admin/radar?tab=excluded"),
            _gate("G2", "Suppression", "Opt-outs, bounces and erasures are checked at import, enrolment and every send",
                  "ok", f"{suppressed} address(es) suppressed", "/admin/outbound?tab=compliance"),
        ],
        "todo": [t for t in (
            _todo("Strong accounts with no owner", unowned, "/admin/radar?strength=Strong&owner=unassigned"),
            _todo("Accounts the territory rules couldn't place", unrouted, "/admin/radar?tab=territory"),
            _todo("Contacts with no email yet", no_email, "/admin/outbound?tab=contacts", "info"),
        ) if t],
        "last_run": last_run,
    }


async def _qualify(settings: dict) -> dict:
    floor = float(settings.get("min_account_score") or 0)
    (above, ready, drafts, approved, researching, held, waiting) = await asyncio.gather(
        _count("companies", {"score": {"$gte": floor}, "excluded_reason": None}),
        _count("companies", {"status": "ready"}),
        _count("radar_research", {"status": "draft"}),
        _count("radar_research", {"status": "approved"}),
        _count("radar_research", {"status": {"$in": ["queued", "running"]}}),
        _count("companies", {"signal_count": {"$gt": 0}, "score": {"$lt": floor}, "excluded_reason": None}),
        # Spec service level: a Priority (Strong) account is in outreach within 24 hours of reaching the tier.
        _count("companies", {"strength": "Strong", "excluded_reason": None, "status": {"$in": ["new", "researching", "ready"]}, "strength_since": {"$lte": _ago(24)}}),
    )
    return {
        "metrics": [
            {"key": "above_floor", "label": f"Accounts scoring {int(floor)}+", "value": above, "link": "/admin/radar"},
            {"key": "ready", "label": "Ready for outreach", "value": ready, "link": "/admin/radar?tab=ready"},
            {"key": "dives", "label": "Approved deep dives", "value": approved, "sub": f"{researching} being researched", "link": "/admin/radar?tab=dives"},
            {"key": "held", "label": "Held under the floor", "value": held, "sub": "kept on watch, never sent", "link": "/admin/radar?tab=all"},
        ],
        "gates": [
            _gate("G3", "Confidence", f"Verified business email, name, buyer-role title, lawful basis, company size, a signal and an account score of {int(floor)}+",
                  "ok" if floor else "warn", f"score floor {int(floor)}" if floor else "no score floor set", "/admin/outbound?tab=compliance"),
            _gate("SLA", "Priority in 24 h", "A Strong account is in outreach within 24 hours of reaching the tier",
                  "warn" if waiting else "ok", f"{waiting} Strong account(s) waiting over 24 hours" if waiting else "none waiting", "/admin/radar?tab=todo"),
        ],
        "todo": [t for t in (_todo("Deep dives waiting for review", drafts, "/admin/radar?tab=review"),
                             _todo("Strong accounts not in outreach after 24 hours", waiting, "/admin/radar?tab=todo")) if t],
    }


async def _compose(settings: dict) -> dict:
    (pending, oldest, grounded_blocks) = await asyncio.gather(
        _count("enrollments", {"status": "pending_approval"}),
        _db().enrollments.find_one({"status": "pending_approval"}, {"_id": 0, "created_at": 1}, sort=[("created_at", 1)]),
        _count("enrollments", {"status": "pending_approval", "grounding.ok": False}),
    )
    stale = bool(oldest and str(oldest.get("created_at") or "9") < _ago(48))
    approval = settings.get("approval_required", True)
    return {
        "metrics": [
            {"key": "approvals", "label": "Drafts waiting for approval", "value": pending, "link": "/admin/outbound?tab=approvals"},
            {"key": "ungrounded", "label": "Drafts with an unsupported claim", "value": grounded_blocks, "sub": "blocked until edited", "link": "/admin/outbound?tab=approvals"},
        ],
        "gates": [
            _gate("G4", "Schema", "Every model output is validated; a malformed one is retried once, then flagged", "ok", "enforced in code"),
            _gate("G5", "Grounding", "Every figure, product and claim in an opener must appear in its signal, deep dive or Solix's published content",
                  "warn" if grounded_blocks else "ok", f"{grounded_blocks} draft(s) blocked" if grounded_blocks else "no unsupported claims waiting"),
            _gate("G6", "Human approval", "A named person approves each draft before anything reaches a prospect",
                  ("warn" if stale else "ok") if approval else "off",
                  ("oldest draft over 48 hours old" if stale else f"{pending} waiting") if approval else "approval is switched off in Compliance",
                  "/admin/outbound?tab=approvals"),
        ],
        "todo": [t for t in (_todo("Drafts to approve", pending, "/admin/outbound?tab=approvals", "fail" if stale else "warn"),) if t],
    }


async def _send(settings: dict) -> dict:
    import compliance
    import deliverability
    (live, sends_7d, bounced_7d, ledger, lia_doc, stuck) = await asyncio.gather(
        _count("enrollments", {"status": {"$in": LIVE_ENROLLMENT}}),
        _count("sends", {"sent_at": {"$gte": _ago(24 * 7)}}),
        _count("sends", {"sent_at": {"$gte": _ago(24 * 7)}, "bounced": True}),
        _count("outreach_ledger", {}),
        _db().settings.find_one({"key": "lia"}, {"_id": 0}),
        deliverability.uncertain(),
    )
    lias = [r for r in (lia_doc or {}).get("records") or [] if r.get("signed_at") and not r.get("revoked")]
    regions = sorted({r.get("region") or "global" for r in lias})
    bounce = round(100 * bounced_7d / sends_7d, 2) if sends_7d else None
    paused = bool(settings.get("paused"))
    blocked = settings.get("blocked_countries") or []
    return {
        "metrics": [
            {"key": "live", "label": "People in a live sequence", "value": live, "link": "/admin/outbound?tab=sequences"},
            {"key": "sends_7d", "label": "Sends, 7 days", "value": sends_7d, "sub": f"cap {settings.get('daily_cap')} a day", "link": "/admin/outbound"},
            {"key": "bounce", "label": "Bounce rate, 7 days", "value": f"{bounce}%" if bounce is not None else "–",
             "tone": "fail" if bounce is not None and bounce >= float(settings.get("bounce_pause_pct") or 2) else "ok", "link": "/admin/outbound?tab=deliverability"},
        ],
        "gates": [
            _gate("G7", "Kill switch (LIA)", "No send to a region without a signed Legitimate Interest Assessment",
                  "ok" if lias else "block", f"signed for {', '.join(r.upper() for r in regions)}" if lias else "no signed LIA: every send is held",
                  "/admin/outbound?tab=compliance"),
            _gate("G8", "Country policy", "Allow-list per country; unknown countries take the strictest rule",
                  "ok", f"blocked: {', '.join(blocked)}; others by policy" if blocked else "policy engine only", "/admin/outbound?tab=compliance"),
            _gate("G9", "One channel per person", f"The first channel owns a person for {settings.get('channel_cooldown_days', 90)} days",
                  "ok", f"{ledger} person(s) on the ledger", "/admin/outbound?tab=deliverability"),
            _gate("G10", "Touch caps", f"At most {settings.get('max_touches')} touches a person; {settings.get('daily_cap')} emails and "
                  f"{settings.get('linkedin_daily_cap')} LinkedIn invites a day", "ok", "enforced at send"),
            _gate("G11", "Deliverability breaker", f"Hold new enrolments at {settings.get('bounce_warn_pct')}% bounce, pause at {settings.get('bounce_pause_pct')}%",
                  "block" if paused else ("warn" if settings.get("enroll_hold") else "ok"),
                  settings.get("pause_reason") or "sending paused" if paused else (settings.get("enroll_hold_reason") or "new enrolments held") if settings.get("enroll_hold") else "healthy",
                  "/admin/outbound?tab=deliverability"),
        ],
        "todo": [t for t in (
            _todo("Sends stopped mid-call: check the provider", len(stuck), "/admin/outbound?tab=health", "fail"),
            _todo("Regions with no signed LIA", 0 if lias else 1, "/admin/outbound?tab=compliance", "fail"),
        ) if t],
        "live_sending": compliance.live_sending_allowed(),
    }


async def _respond(settings: dict) -> dict:
    (replies_14d, positive_30d, review_open, review_stale, handed, meetings) = await asyncio.gather(
        _count("reply_log", {"received_at": {"$gte": _ago(24 * 14)}}),
        _count("reply_log", {"received_at": {"$gte": _ago(24 * 30)}, "label": {"$in": POSITIVE}}),
        _count("reply_log", {"label": "needs_review", "review.status": "open"}),
        _count("reply_log", {"label": "needs_review", "review.status": "open", "received_at": {"$lte": _ago(24)}}),
        _count("leads", {"tags": "outbound", "stage": {"$in": ["mql", "sal", "sql", "opportunity", "won"]}}),
        _count("reply_log", {"received_at": {"$gte": _ago(24 * 30)}, "label": "meeting"}),
    )
    return {
        "metrics": [
            {"key": "replies", "label": "Replies, 14 days", "value": replies_14d, "link": "/admin/outbound?tab=replies"},
            {"key": "positive", "label": "Interested or meeting, 30 days", "value": positive_30d, "sub": f"{meetings} meeting(s)", "link": "/admin/outbound?tab=replies"},
            {"key": "handed_off", "label": "Handed to sales", "value": handed, "sub": "outbound leads at MQL or later", "link": "/admin/leads?linked=outbound"},
        ],
        "gates": [
            _gate("R1", "Opt-out first", "Opt-out phrases and bounces are handled by rules before any model, and suppressed at once", "ok", "rules run first"),
            _gate("R2", "Ambiguity to a person", "Mixed intents or low confidence pause the sequence and wait for a person",
                  "fail" if review_stale else ("warn" if review_open else "ok"),
                  f"{review_open} waiting" + (f", {review_stale} over 24 hours" if review_stale else "") if review_open else "nothing waiting",
                  "/admin/outbound?tab=review"),
            _gate("R3", "CRM before alert", "The lead and CRM record are written before the rep is alerted", "ok", "enforced in code"),
        ],
        "todo": [t for t in (_todo("Replies a person must classify", review_open, "/admin/outbound?tab=review", "fail" if review_stale else "warn"),) if t],
    }


async def _learn(settings: dict) -> dict:
    last = await _db().ops_runs.find_one({"job": "learn"}, {"_id": 0, "started_at": 1, "status": 1, "counts": 1}, sort=[("started_at", -1)])
    outcomes = await _count("companies", {"status": {"$in": ["replied", "meeting_booked", "opportunity", "won", "lost", "not_a_fit"]}})
    state = await _db().settings.find_one({"key": "learning"}, {"_id": 0, "proposal": 1, "auto_apply": 1}) or {}
    pending = (state.get("proposal") or {}).get("status") == "pending" and (state.get("proposal") or {}).get("weights")
    gate_state = "warn" if pending else ("ok" if outcomes >= 20 else "off")
    detail = ("a weight change is waiting for your review" if pending else
              ("auto-apply on" if state.get("auto_apply") else "changes wait for a person") if outcomes >= 20 else f"{max(0, 20 - outcomes)} more outcome(s) before it starts")
    return {
        "metrics": [
            {"key": "outcomes", "label": "Accounts with an outcome", "value": outcomes, "sub": "learning needs 20", "link": "/admin/radar"},
        ],
        "gates": [_gate("L1", "Weights reviewed", "Signal weights re-learn on Mondays once 20 outcomes exist; a person approves each change", gate_state, detail)],
        "todo": [t for t in (_todo("Signal-weight change to review", len(pending or {}), "/admin/pipeline?learn=1", "warn"),) if t] if pending else [],
        "last_run": (last or {}).get("started_at"),
        "proposal": state.get("proposal") if pending else None,
    }


STAGES = [
    {"key": "detect", "n": 1, "title": "Detect & source", "steps": "1–4", "feature": "radar",
     "summary": "Radar watches target accounts every day for competitor jobs, problem postings, DNS fingerprints, filings, tenders, news and website intent; contacts are sourced and verified with their provenance.",
     "agents": ["intent-signal", "job-signal", "competitor context (inline)", "contact-verify"], "home": "/admin/radar", "build": _detect},
    {"key": "qualify", "n": 2, "title": "Qualify", "steps": "5–6", "feature": "radar",
     "summary": "Accounts are scored by rules from structured signals (30-day half-life), researched in a cited deep dive, and held under the floor until the confidence gate passes.",
     "agents": ["account-scoring", "Master Prospector deep dive", "confidence-gate"], "home": "/admin/radar?tab=ready", "build": _qualify},
    {"key": "compose", "n": 3, "title": "Compose & approve", "steps": "7–8", "feature": "outbound",
     "summary": "A two-sentence opener is written from the account's real signal, every claim is checked against its source, and a person approves it.",
     "agents": ["personalisation", "citation gate", "review queue"], "home": "/admin/outbound?tab=approvals", "build": _compose},
    {"key": "send", "n": 4, "title": "Gate & send", "steps": "9–12", "feature": "outbound",
     "summary": "Kill switch, country policy, suppression, overlap ledger and caps are re-checked, then the send goes out exactly once through Instantly, SMTP or Dripify.",
     "agents": ["campaign-sync", "ab-test-router", "instantly-export", "dripify-export"], "home": "/admin/outbound?tab=sequences", "build": _send},
    {"key": "respond", "n": 5, "title": "Respond & hand off", "steps": "13–16", "feature": "outbound",
     "summary": "Replies are classified (rules first), sequences stop, interested people become MQL/SQL leads with full context, then the rep, Slack and DigiPrise hear about it.",
     "agents": ["reply-classifier", "crm-writeback", "territory routing"], "home": "/admin/outbound?tab=replies", "build": _respond},
    {"key": "learn", "n": 6, "title": "Learn", "steps": "17", "feature": "outbound", "loop": True,
     "summary": "Every Monday, closed outcomes re-weight the signal types that feed scoring; A/B winners are declared only on a pre-declared sample.",
     "agents": ["scoring-self-learn", "ab-test-router"], "home": "/admin/outbound?tab=health", "build": _learn},
]


# --- Connectors: what MarkHub syncs with, and when each last spoke --------------------------------------

async def _connectors(access: dict) -> list:
    import llm
    import linkedin
    import ops
    import seamless
    cfg = await ops.integrations()
    (radar_last, lead_last, seamless_last, instantly_last, dripify_last, digi_last, digi_failed, slack_last, slack_failed, llm_last, llm_fail_24h) = await asyncio.gather(
        _last("ops_runs", {"job": "radar_daily", "status": "ok"}, "started_at"),
        _last("leads", {}, "created_at"),
        _last("vendor_usage", {"vendor": "seamless"}, "at"),
        _last("webhook_events", {"source": "instantly"}, "received_at"),
        _last("webhook_events", {"source": "dripify"}, "received_at"),
        _last("ops_outbox", {"target": "digiprise", "status": "sent"}, "done_at"),
        _count("ops_outbox", {"target": "digiprise", "status": {"$in": ["failed", "dead_letter"]}, "done_at": {"$gte": _ago(24)}}),
        _last("ops_outbox", {"target": "slack", "status": "sent"}, "done_at"),
        _count("ops_outbox", {"target": "slack", "status": "failed", "done_at": {"$gte": _ago(24)}}),
        _last("llm_calls", {}, "at"),
        _count("llm_calls", {"at": {"$gte": _ago(24)}, "ok": False}),
    )
    import crm_sync
    dp = await crm_sync.health()
    providers = [p.name for p in llm.configured_providers()]
    slack_on = [c for c, url in (cfg.get("slack") or {}).items() if url]

    def row(key, name, role, direction, configured, last_at=None, failed=0, detail="", link=None, feature=None):
        status = "off" if not configured else ("error" if failed else ("live" if last_at else "ready"))
        return {"key": key, "name": name, "role": role, "direction": direction, "status": status, "last_at": last_at, "failed_24h": failed,
                "detail": detail, "link": link, "locked": bool(feature and not _can(access, feature))}

    return [
        row("radar", "MarkHub Radar", "Signals: jobs, DNS, filings, tenders, news, website intent", "in", True, radar_last,
            detail="daily run at 05:00 UTC", link="/admin/radar?tab=setup", feature="radar"),
        row("website", "Website & Sol", "Inbound intent, forms, chat bookings", "in", True, lead_last, detail="every form and chat becomes a scored lead", link="/admin/leads", feature="leads"),
        row("seamless", "Seamless.AI", "Contact research and do-not-email flags", "both", seamless.ready(), seamless_last,
            detail="SEAMLESS_API_KEY set" if seamless.ready() else "add SEAMLESS_API_KEY to enable", link="/admin/outbound?tab=contacts", feature="outbound"),
        row("verifier", "Mailbox verifier", "Checks a mailbox before the first send", "both", bool(os.environ.get("REACHER_URL")), None,
            detail="Reacher" if os.environ.get("REACHER_URL") else "MX check only: set REACHER_URL for mailbox checks", feature="outbound"),
        row("instantly", "Instantly", "Email sending; replies, bounces and opt-outs back by webhook", "both", bool(os.environ.get("INSTANTLY_API_KEY")), instantly_last,
            detail="webhook secret set" if os.environ.get("INSTANTLY_WEBHOOK_SECRET") else "set INSTANTLY_WEBHOOK_SECRET to receive replies",
            link="/admin/outbound?tab=deliverability", feature="outbound"),
        row("dripify", "Dripify", "LinkedIn hand-off into campaigns built in Dripify", "both", linkedin.ready(), dripify_last,
            detail="DRIPIFY_API_KEY set" if linkedin.ready() else "add DRIPIFY_API_KEY to enable", link="/admin/outbound?tab=deliverability", feature="outbound"),
        row("digiprise", "Digiprise CRM", "System of record: MarkHub changes, MQLs, replies and erasures pushed through the outbox", "out",
            bool(cfg.get("digiprise_enabled")), digi_last, digi_failed,
            detail=(f"two-way; {dp['outbox']['pending']} waiting, {dp['outbox']['dead_letter']} dead letter(s)" if dp["mode"] == "two_way"
                    else "lead events only" if cfg.get("digiprise_enabled") else "switch the Digiprise connection to two-way in Settings"),
            link="/admin/settings#digiprise", feature="settings"),
        row("digiprise_pull", "Digiprise CRM (pull)", "Deals, accounts and contacts brought in from Digiprise (pull and webhook)", "in",
            dp["mode"] in ("pull", "two_way") and dp["configured"], dp["last_pull"].get("at"), 0 if dp["ok"] or dp["mode"] not in ("pull", "two_way") else 1,
            detail=(("lag unknown" if dp["lag_hours"] is None else f"{dp['lag_hours']} h behind Digiprise") + ("; resuming a partial pull" if dp["partial"] else "")
                    if dp["mode"] in ("pull", "two_way") else ("shadow: comparing without writing" if dp["mode"] == "shadow" else "connection off: CRM data comes from imports")),
            link="/admin/settings#digiprise", feature="settings"),
        row("slack", "Slack", "Rep alerts: #replies, #pipeline, #conflicts, #watchdog", "out", bool(slack_on), slack_last, slack_failed,
            detail=f"{len(slack_on)} of 4 channels" if slack_on else "no channel webhooks set", link="/admin/settings", feature="settings"),
        row("llm", "AI models", "Openers, deep dives, reply classification", "both", bool(providers), llm_last, llm_fail_24h,
            detail=", ".join(providers) if providers else "no model key: rules-based drafts only", link="/admin/tools"),
    ]


# --- Control plane ---------------------------------------------------------------------------------

async def _control(settings: dict) -> dict:
    import compliance
    lia = (await _db().settings.find_one({"key": "lia"}, {"_id": 0}) or {}).get("records") or []
    alerts = await _db().ops_alerts.find({"created_at": {"$gte": _ago(24)}}, {"_id": 0, "code": 1, "message": 1, "severity": 1, "created_at": 1}) \
        .sort("created_at", -1).to_list(5)
    watchdog = await _last("ops_runs", {"job": "watchdog"}, "started_at")
    tick = await _last("ops_runs", {"job": "outbound_tick"}, "started_at")
    paused = bool(settings.get("paused"))
    on = bool(settings.get("sending_enabled"))
    mode = "paused" if paused else ("off" if not on else ("dry_run" if settings.get("provider") == "dry_run" or not compliance.live_sending_allowed() else "live"))
    return {
        "mode": mode, "provider": settings.get("provider"), "pause_reason": settings.get("pause_reason"), "daily_cap": settings.get("daily_cap"),
        "approval_required": settings.get("approval_required", True), "live_sending_allowed": compliance.live_sending_allowed(),
        "lias": [{"region": r.get("region") or "global", "signed": bool(r.get("signed_at")) and not r.get("revoked")} for r in lia],
        "alerts_24h": alerts, "watchdog_at": watchdog, "sender_at": tick,
    }


@router.get("")
async def pipeline(user: dict = Depends(get_current_admin)):
    import compliance
    access = (await permissions.profile(user))["access"]
    settings = await compliance.outbound_settings()
    stages = []
    for spec in STAGES:
        base = {k: v for k, v in spec.items() if k != "build"}
        if not _can(access, spec["feature"]):
            stages.append({**base, "locked": True, "metrics": [], "gates": [], "todo": []})
            continue
        stages.append({**base, "locked": False, **await spec["build"](settings)})
    todo = sorted(({**t, "stage": s["key"], "stage_title": s["title"]} for s in stages for t in s.get("todo") or []),
                  key=lambda t: ({"fail": 0, "warn": 1, "info": 2}.get(t["tone"], 3), -t["n"]))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stages": stages,
        "todo": todo,
        "control": await _control(settings) if _can(access, "outbound") or _can(access, "compliance") else None,
        "connectors": await _connectors(access),
    }


@router.get("/badges")
async def badges(user: dict = Depends(get_current_admin)):
    """Counts of work waiting on a person, for the sidebar. Only the features the user can see."""
    access = (await permissions.profile(user))["access"]
    out: dict = {}
    if _can(access, "outbound"):
        out["approvals"], out["review"] = await asyncio.gather(
            _count("enrollments", {"status": "pending_approval"}),
            _count("reply_log", {"label": "needs_review", "review.status": "open"}))
    if _can(access, "radar"):
        out["dives"] = await _count("radar_research", {"status": "draft"})
    if _can(access, "inbox"):
        out["inbox"] = await _count("submissions", {"status": {"$in": [None, "new"]}, "type": {"$ne": "newsletter"}})
    out["pipeline"] = out.get("approvals", 0) + out.get("review", 0) + out.get("dives", 0)
    return out
