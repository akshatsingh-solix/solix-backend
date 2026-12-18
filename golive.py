"""Go-live readiness: one list of what MarkHub needs before a sandbox test and before real sends.

    GET /api/admin/pipeline/readiness   checks in three groups (platform, sandbox, live), each ok | warn | fail | info,
                                        with what to do and where; plus sandbox_ready and live_ready.

Sandbox means the whole journey runs on real data with the dry-run sender: nothing leaves, every gate still runs.
Live means a real provider sends. Every check reads configuration or the database; the only network call is the
sending domain's DNS (SPF, DMARC, DKIM), cached for ten minutes.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import httpx
from fastapi import APIRouter, Depends

import cache
import database
from auth import get_current_admin

logger = logging.getLogger("solix.golive")
router = APIRouter(prefix="/api/admin/pipeline", tags=["pipeline"], dependencies=[Depends(get_current_admin)])

DKIM_SELECTORS = ("google", "selector1", "selector2", "s1", "s2", "k1", "default", "dkim", "mail")


def _db():
    return database.db


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _check(group: str, key: str, label: str, state: str, detail: str, fix: Optional[str] = None, link: Optional[str] = None) -> dict:
    return {"group": group, "key": key, "label": label, "state": state, "detail": detail, "fix": fix if state in ("fail", "warn") else None, "link": link}


async def _txt(client: httpx.AsyncClient, name: str) -> Optional[List[str]]:
    """TXT records for a name; [] when there are none, None when the lookup itself failed."""
    import radar_collectors as rc
    got = await rc.dns_records(client, name, use_crtsh=False)
    return got.get("TXT")


async def domain_auth(domain: str) -> dict:
    """SPF, DMARC (with its policy) and the DKIM selectors found for a sending domain."""
    domain = (domain or "").strip().lower()

    async def produce():
        async with httpx.AsyncClient(timeout=10) as client:
            spf_txt, dmarc_txt, *dkim = await asyncio.gather(_txt(client, domain), _txt(client, f"_dmarc.{domain}"),
                                                             *[_txt(client, f"{s}._domainkey.{domain}") for s in DKIM_SELECTORS], return_exceptions=True)
        ok = lambda v: v if isinstance(v, list) else None  # noqa: E731
        spf = next((t for t in ok(spf_txt) or [] if t.lower().startswith("v=spf1")), None)
        dmarc = next((t for t in ok(dmarc_txt) or [] if t.lower().startswith("v=dmarc1")), None)
        policy = (re.search(r"\bp=(\w+)", dmarc or "", re.I) or [None, None])[1]
        selectors = [s for s, v in zip(DKIM_SELECTORS, dkim) if any("p=" in t for t in ok(v) or [])]
        looked_up = ok(spf_txt) is not None and ok(dmarc_txt) is not None
        return {"domain": domain, "looked_up": looked_up, "spf": spf, "dmarc": dmarc, "dmarc_policy": (policy or "").lower() or None, "dkim_selectors": selectors}
    return await cache.memo("golive", f"auth:{domain}", 600, produce)


def sending_domain(settings: dict) -> Optional[str]:
    import deliverability as dl
    if settings.get("provider") == "instantly":
        return settings.get("instantly_sending_domain") or None
    addr = os.environ.get("EMAIL_FROM") or os.environ.get("SMTP_USER") or ""
    return dl.domain_of(addr) if addr else None


async def readiness() -> dict:
    import compliance
    import llm
    import ops
    import radar_service as rs
    settings = await compliance.outbound_settings()
    cfg = await ops.integrations()
    checks: List[dict] = []

    # --- Platform: needed for anything, sandbox included -------------------------------------------------------
    secret = os.environ.get("JWT_SECRET") or ""
    checks.append(_check("platform", "jwt", "Sign-in secret", "ok" if len(secret) >= 32 else "fail",
                         "JWT_SECRET is long enough" if len(secret) >= 32 else "JWT_SECRET is missing or shorter than 32 characters",
                         "Set a random JWT_SECRET of 32+ characters on the server (Render → Environment)."))
    checks.append(_check("platform", "unsubscribe_secret", "Unsubscribe link secret", "ok" if os.environ.get("UNSUBSCRIBE_SECRET") else "warn",
                         "UNSUBSCRIBE_SECRET set" if os.environ.get("UNSUBSCRIBE_SECRET") else "unsubscribe links are signed with the sign-in secret",
                         "Set UNSUBSCRIBE_SECRET so rotating JWT_SECRET never breaks links already in inboxes."))
    providers = [p.name for p in llm.configured_providers()]
    checks.append(_check("platform", "ai", "AI model", "ok" if providers else "warn", ", ".join(providers) if providers else "no model key: openers and replies run on rules",
                         "Add a model key (e.g. GEMINI_API_KEY or OPENAI_API_KEY) for drafted openers and reply reading.", "/admin/tools"))
    wd = await _db().ops_runs.find_one({"job": "watchdog"}, {"_id": 0, "started_at": 1}, sort=[("started_at", -1)])
    fresh = bool(wd and wd.get("started_at", "") >= _ago(1))
    checks.append(_check("platform", "watchdog", "Watchdog", "ok" if fresh else "warn", f"last ran {wd['started_at'][:16]} UTC" if wd else "has not run yet",
                         "The watchdog runs every 30 minutes in the process with OPS_LOOP=1; check that one process has it."))
    checks.append(_check("platform", "deadman", "Dead-man's switch", "ok" if os.environ.get("DEADMAN_URL") else "warn",
                         "DEADMAN_URL set" if os.environ.get("DEADMAN_URL") else "a silent watchdog would go unnoticed",
                         "Set DEADMAN_URL to a heartbeat monitor (e.g. Healthchecks.io) that alerts when pings stop."))

    # --- Sandbox: the journey end to end, nothing leaves ---------------------------------------------------------
    atlas = await rs.atlas_view()
    no_email = [w for w in atlas["warnings"] if w["level"] == "fail"]
    checks.append(_check("sandbox", "territories", "Territories and rep emails", "fail" if no_email else "ok",
                         f"{len(no_email)} routed rep(s) without an email" if no_email else f"atlas {atlas.get('as_of') or 'set'}; every routed rep has an email",
                         "Add the missing emails in Settings → Sales people so their accounts and replies reach them.", "/admin/settings#sales-people"))
    checks.append(_check("sandbox", "routing", "Accounts placed", "warn" if atlas["needs_routing"] else "ok",
                         f"{atlas['needs_routing']} account(s) need routing" if atlas["needs_routing"] else "every account has a territory",
                         "Add a named account, state or country rule in Radar → Setup → Territories.", "/admin/radar?tab=setup"))
    sandbox_safe = settings.get("provider") == "dry_run" or not compliance.live_sending_allowed()
    checks.append(_check("sandbox", "dry_run", "Nothing leaves in sandbox", "ok" if sandbox_safe else "info",
                         "dry-run sender: every gate runs, nothing is sent" if sandbox_safe else "a real provider is on and the server switch allows it: this is live"))
    checks.append(_check("sandbox", "approval", "Human approval", "ok" if settings.get("approval_required", True) else "fail",
                         "every draft needs a named approver" if settings.get("approval_required", True) else "approval is switched off",
                         "Turn approval back on in Outbound → Compliance (spec G6).", "/admin/outbound?tab=compliance"))
    deals = await _db().crm_deals.count_documents({})
    last_imp = await _db().crm_imports.find_one({"status": "done"}, {"_id": 0, "finished_at": 1, "object": 1}, sort=[("finished_at", -1)])
    checks.append(_check("sandbox", "crm_data", "CRM data for exclusions", "ok" if deals else "warn",
                         f"{deals} Digiprise deals loaded" + (f", last import {str(last_imp.get('finished_at'))[:10]}" if last_imp else "") if deals
                         else "no Digiprise deals yet: EchoLocate can't hold back open deals and customers it doesn't know",
                         "Import the Digiprise deal, company and contact exports in Settings → CRM data.", "/admin/settings#crm-data"))
    dp = None
    try:  # one Digiprise connection (crm_sync.py): mode, pulls, lag, maps, dead letters
        import crm_sync
        dp = await crm_sync.health()
        last = dp["last_pull"]
        if dp["mode"] == "off" or not dp["configured"]:
            state, detail = "info", "not connected yet: the CRM uses the last imported files"
        elif dp["mode"] == "shadow":
            sh = dp.get("shadow") or {}
            state, detail = "info", ("shadow report ready: review it, claim, then switch to pull" if sh.get("complete") else "shadow mode: comparing without writing")
        else:
            state = "ok" if dp["ok"] else "warn"
            detail = (f"{dp['mode'].replace('_', '-')}: last pull {str(last.get('at'))[:16]} UTC" + (f", {dp['lag_hours']} h behind Digiprise" if dp["lag_hours"] is not None else "")
                      if dp["ok"] else "; ".join(dp["problems"]))
        checks.append(_check("sandbox", "digiprise_sync", "Digiprise live sync", state, detail,
                             "Settings → Digiprise connection: follow connect → test → shadow → claim → pull (docs/GO-LIVE.md).", "/admin/settings#digiprise"))
    except Exception:
        logger.exception("Digiprise health for go-live failed")
    sent = await _db().sends.count_documents({})
    checks.append(_check("sandbox", "journey", "Journey exercised", "ok" if sent else "info",
                         f"{sent} send(s) recorded" if sent else "no send recorded yet: approve one draft and run the sender in dry run to see the whole journey",
                         link="/admin/pipeline"))

    # --- Live: before the first real email ----------------------------------------------------------------------
    lia = (await _db().settings.find_one({"key": "lia"}, {"_id": 0}) or {}).get("records") or []
    signed = sorted({r.get("region") or "global" for r in lia if r.get("signed_at") and not r.get("revoked")})
    checks.append(_check("live", "lia", "Legitimate Interest Assessment", "ok" if signed else "fail",
                         f"signed for {', '.join(r.upper() for r in signed)}" if signed else "none signed: every send is blocked (G7)",
                         "Legal signs the LIA for each region you will send to, in Outbound → Compliance.", "/admin/outbound?tab=compliance"))
    dpia = settings.get("dpia_ref") and settings.get("dpia_date")
    checks.append(_check("live", "dpia", "DPIA and record of processing", "ok" if dpia and settings.get("ropa_ref") else "fail" if not dpia else "warn",
                         f"DPIA {settings.get('dpia_ref')} ({settings.get('dpia_date')})" + (f", RoPA {settings['ropa_ref']}" if settings.get("ropa_ref") else ", no RoPA reference")
                         if dpia else f"DPIA {settings['dpia_ref']} has no completion date" if settings.get("dpia_ref") else "no DPIA recorded (spec C-16)",
                         "Record the DPIA reference and date, and the record-of-processing reference, in Outbound → Compliance.", "/admin/outbound?tab=compliance"))
    identity = settings.get("postal_address") and settings.get("sender_name")
    checks.append(_check("live", "identity", "Sender identity and postal address", "ok" if identity else "fail",
                         f"{settings.get('sender_name')}, address set" if identity else "missing: required in every email (C-05)",
                         "Set the legal sender name and postal address in Outbound → Compliance.", "/admin/outbound?tab=compliance"))
    checks.append(_check("live", "public_url", "Working unsubscribe link", "ok" if os.environ.get("PUBLIC_API_URL") else "fail",
                         "PUBLIC_API_URL set: one-click unsubscribe headers and body link work" if os.environ.get("PUBLIC_API_URL") else "PUBLIC_API_URL is not set",
                         "Set PUBLIC_API_URL to the API's public address (C-06)."))
    instantly = bool(os.environ.get("INSTANTLY_API_KEY"))
    smtp = bool(os.environ.get("SMTP_HOST") or os.environ.get("RESEND_API_KEY"))
    checks.append(_check("live", "provider", "Email provider", "ok" if instantly or smtp else "fail",
                         "Instantly" if instantly else "SMTP" if smtp else "no provider key", "Add INSTANTLY_API_KEY (or SMTP settings) on the server.",
                         "/admin/outbound?tab=deliverability"))
    if instantly:
        checks.append(_check("live", "webhook", "Replies come back", "ok" if os.environ.get("INSTANTLY_WEBHOOK_SECRET") else "fail",
                             "INSTANTLY_WEBHOOK_SECRET set" if os.environ.get("INSTANTLY_WEBHOOK_SECRET") else "replies, bounces and opt-outs can't be received",
                             "Set INSTANTLY_WEBHOOK_SECRET and connect the webhook in Outbound → Deliverability.", "/admin/outbound?tab=deliverability"))
    domain = sending_domain(settings)
    if not domain:
        checks.append(_check("live", "domain_auth", "Sending domain authentication", "fail", "no sending domain known",
                             "Set the sending domain (Instantly) or EMAIL_FROM (SMTP).", "/admin/outbound?tab=deliverability"))
    else:
        try:
            auth = await domain_auth(domain)
        except Exception:  # noqa: BLE001 - DNS trouble must not break the page
            auth = {"looked_up": False}
        if not auth.get("looked_up"):
            checks.append(_check("live", "domain_auth", "Sending domain authentication", "warn", f"couldn't look up {domain}'s DNS from the server",
                                 "Check SPF, DKIM and DMARC for the domain with your DNS provider."))
        else:
            missing = [n for n, v in (("SPF", auth["spf"]), ("DMARC", auth["dmarc"]), ("DKIM", auth["dkim_selectors"])) if not v]
            state = "fail" if any(m in ("SPF", "DMARC") for m in missing) else "warn" if missing or auth.get("dmarc_policy") == "none" else "ok"
            detail = f"{domain}: " + ", ".join([*(f"{m} missing" for m in missing),
                                                *(["DMARC p=" + auth["dmarc_policy"]] if auth.get("dmarc_policy") else []),
                                                *([f"DKIM {', '.join(auth['dkim_selectors'])}"] if auth["dkim_selectors"] else [])])
            checks.append(_check("live", "domain_auth", "Sending domain authentication", state, detail,
                                 "Publish SPF, DKIM aligned to the From domain and DMARC (move from p=none to quarantine/reject once reports are clean)."
                                 if state != "ok" else None, "/admin/outbound?tab=deliverability"))
    checks.append(_check("live", "verifier", "Mailbox verifier", "ok" if os.environ.get("REACHER_URL") else "warn",
                         "Reacher checks mailboxes" if os.environ.get("REACHER_URL") else "MX check only: catch-all and dead mailboxes get through",
                         "Set REACHER_URL to a mailbox verifier (spec OD-09) so bounces stay under 1%."))
    unverified = [c for c, r in (settings.get("country_policies") or {}).items() if not r.get("verified")]
    checks.append(_check("live", "country_rules", "Country rules confirmed by counsel", "warn" if unverified else "ok",
                         f"{len(unverified)} country rule(s) not yet confirmed" if unverified else "every edited country rule is confirmed",
                         "Have counsel confirm each country row in Outbound → Compliance (spec §9).", "/admin/outbound?tab=compliance"))
    visitors_on = bool((await rs.radar_settings()).get("collectors", {}).get("visitors", True))
    checks.append(_check("live", "visitor_review", "Website-visitor signals reviewed", "ok" if not visitors_on or settings.get("visitor_review_ref") else "warn",
                         ("off" if not visitors_on else f"lawful-basis review {settings['visitor_review_ref']}") if not visitors_on or settings.get("visitor_review_ref")
                         else "website-visitor signals are on without a recorded lawful-basis review (spec C-22)",
                         "Record the review reference in Outbound → Compliance, or switch the visitors source off in Radar → Setup.", "/admin/outbound?tab=compliance"))
    checks.append(_check("live", "retention", "Retention and Art. 14 purge", "ok" if settings.get("retention_enforce") else "warn",
                         "enforced" if settings.get("retention_enforce") else "report-only: nothing is purged yet",
                         "Switch on enforcement in Outbound → Compliance once the retention period is agreed.", "/admin/outbound?tab=compliance"))
    slack = (cfg.get("slack") or {}).get("replies")
    checks.append(_check("live", "alerts", "Rep alerts", "ok" if slack else "warn", "#replies channel set" if slack else "positive replies only reach reps by email",
                         "Add the #replies Slack webhook in Settings → Integrations.", "/admin/settings"))
    two_way = bool(dp and dp["mode"] == "two_way" and dp["configured"])
    dead = (dp or {}).get("outbox", {}).get("dead_letter") or 0
    digi = two_way or bool(cfg.get("digiprise_enabled") and cfg.get("digiprise_url"))
    checks.append(_check("live", "crm", "Digiprise hand-off", ("warn" if dead else "ok") if digi else "warn",
                         (f"{dead} push(es) failed for good: replay them" if dead else ("two-way: MarkHub changes are pushed" if two_way else "lead events are pushed"))
                         if digi else "hand-off stays in MarkHub",
                         "Switch the Digiprise connection to two-way in Settings → Digiprise connection.", "/admin/settings#digiprise"))
    checks.append(_check("live", "switch", "Server live-sending switch", "ok" if compliance.live_sending_allowed() else "info",
                         "OUTBOUND_LIVE_SENDING is on" if compliance.live_sending_allowed() else "off: the last switch, turned on only when everything above is green"))

    fails = lambda groups: [c for c in checks if c["group"] in groups and c["state"] == "fail"]  # noqa: E731
    return {"checks": checks, "sandbox_ready": not fails(("platform", "sandbox")), "live_ready": not fails(("platform", "sandbox", "live")),
            "mode": "live" if not sandbox_safe else "sandbox", "generated_at": datetime.now(timezone.utc).isoformat()}


@router.get("/readiness")
async def get_readiness():
    return await readiness()
