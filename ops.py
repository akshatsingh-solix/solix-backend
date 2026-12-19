"""Operational plumbing shared by the Radar and EchoLocate.

* Runs: every scheduled job writes an `ops_runs` record (start, finish, counts,
  error), which doubles as its heartbeat.
* Outbox: anything leaving the system - a Slack ping, a Digiprise push, an AE
  email - is queued in `ops_outbox` and delivered with retries, so a slow or
  broken receiver never blocks the pipeline and nothing is lost on a restart.
* Watchdog: catches the silent stall (a job that simply stops running), not
  just crashes, and raises one alert per problem per half day.
* Background loop: runs inside the API process while it is awake (the warm-up
  ping keeps it awake); `POST /api/ops/tick` lets an external scheduler drive
  the same work when it is not.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

import database
from auth import get_current_admin, require_roles
from database import now_iso

logger = logging.getLogger("solix.ops")
router = APIRouter(prefix="/api/admin/ops", tags=["ops"], dependencies=[Depends(get_current_admin)])
public = APIRouter(prefix="/api/ops", tags=["ops"])
admin_only = Depends(require_roles("admin"))

RETRY_MINUTES = [1, 5, 15, 60, 240, 720]
SLACK_CHANNELS = ("replies", "pipeline", "conflicts", "watchdog")


def _db():
    return database.db


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


# --- Runs -------------------------------------------------------------------------

@asynccontextmanager
async def run(job: str, by: str = "system"):
    """`async with ops.run("radar_collect") as r: r["counts"]["new"] += 1`"""
    rec = {"id": str(uuid.uuid4()), "job": job, "by": by, "status": "running", "started_at": now_iso(), "heartbeat_at": now_iso(), "counts": {}, "notes": [],
           "progress": {}}
    await _db().ops_runs.insert_one(dict(rec))
    try:
        yield rec
    except Exception as exc:
        await _db().ops_runs.update_one({"id": rec["id"]}, {"$set": {"status": "failed", "finished_at": now_iso(), "counts": rec["counts"], "notes": rec["notes"][-50:], "error": str(exc)[:500]}})
        logger.exception("job %s failed", job)
        raise
    else:
        await _db().ops_runs.update_one({"id": rec["id"]}, {"$set": {"status": rec.get("status_override") or "ok", "finished_at": now_iso(), "counts": rec["counts"], "notes": rec["notes"][-50:]}})


async def heartbeat(rec: dict, **progress) -> None:
    """Record that a long job is alive and how far it has got. A job whose heartbeat stops was cut off (a restart or a
    deploy) and is resumed from this progress, not started again from scratch."""
    sets = {"heartbeat_at": now_iso(), "counts": rec["counts"]}
    if progress:
        rec.setdefault("progress", {}).update(progress)
        sets["progress"] = rec["progress"]
    await _db().ops_runs.update_one({"id": rec["id"]}, {"$set": sets})


async def last_run(job: str, status: Optional[str] = "ok") -> Optional[dict]:
    q = {"job": job}
    if status:
        q["status"] = status
    return await _db().ops_runs.find_one(q, {"_id": 0}, sort=[("started_at", -1)])


# --- Integrations settings --------------------------------------------------------

async def integrations() -> dict:
    """Slack channels, plus the Digiprise push as the one Digiprise connection sees it (crm_sync.connection): the old
    `digiprise_url` / `digiprise_enabled` here are read there as fallbacks for the events address."""
    doc = await _db().settings.find_one({"key": "integrations"}, {"_id": 0}) or {}
    slack = {c: (doc.get("slack") or {}).get(c) or os.environ.get(f"SLACK_WEBHOOK_{c.upper()}") for c in SLACK_CHANNELS}
    import crm_sync
    c = await crm_sync.connection()
    return {
        "slack": slack,
        "digiprise_url": c.get("events_url") or None,
        "digiprise_enabled": bool((c.get("push_events") and c.get("events_url")) or (c["mode"] == "two_way" and c["base_url"])),
        "digiprise_mode": c["mode"],
    }


# --- Outbox -----------------------------------------------------------------------

class RetryLater(Exception):
    """The receiver asked to wait (429, 5xx): retried with backoff, never sooner than `seconds`."""

    def __init__(self, message: str, seconds: Optional[float] = None):
        super().__init__(message)
        self.seconds = seconds


class Permanent(Exception):
    """The receiver refused the item (4xx): retrying won't help. Digiprise items become dead letters."""


async def enqueue(target: str, event: str, payload: dict, key: Optional[str] = None) -> Optional[dict]:
    """Queue one outbound delivery. `key` makes it idempotent (same key = sent once): an atomic insert-if-missing,
    backed by a unique index on keyed items (ensure_outbox_index), so two callers at once can't both queue it."""
    from pymongo.errors import DuplicateKeyError
    doc = {"id": str(uuid.uuid4()), "target": target, "event": event, "payload": payload, "key": key, "status": "pending", "attempts": 0,
           "next_attempt_at": now_iso(), "created_at": now_iso()}
    if not key:
        await _db().ops_outbox.insert_one(dict(doc))
        return doc
    try:
        res = await _db().ops_outbox.update_one({"key": key}, {"$setOnInsert": dict(doc)}, upsert=True)
    except DuplicateKeyError:
        return None
    return doc if res.upserted_id is not None else None


async def ensure_outbox_index() -> None:
    """Keyed outbox items are unique (only items with a string key; the rest carry none). Replaces the old plain
    `key_1` index. If existing duplicates keep the unique index from building, the plain one is put back and the
    insert-if-missing in enqueue still applies. Only an index changes; no item is touched."""
    coll = _db().ops_outbox
    info = await coll.index_information()
    if "key_unique" in info:
        return
    if "key_1" in info:
        await coll.drop_index("key_1")
    try:
        await coll.create_index("key", name="key_unique", unique=True, partialFilterExpression={"key": {"$type": "string"}})
    except Exception:  # noqa: BLE001 - duplicates from before: keep the lookup index, log, carry on
        logger.warning("outbox keys are not unique yet (older duplicates); kept a plain index")
        await coll.create_index("key", sparse=True)


async def notify(channel: str, text: str, *, event: str = "message", key: Optional[str] = None, data: Optional[dict] = None) -> None:
    """Slack message to one of the four channels (#replies, #pipeline, #conflicts, #watchdog), if configured."""
    await enqueue("slack", event, {"channel": channel, "text": text, "data": data or {}}, key)


async def digiprise(event: str, data: dict, key: Optional[str] = None) -> None:
    """A lead, reply or suppression event for Digiprise, through the one Digiprise connection (crm_push.event)."""
    import crm_push
    await crm_push.event(event, data, key)


async def _deliver(client: httpx.AsyncClient, item: dict, cfg: dict) -> str:
    target, payload = item["target"], item["payload"]
    if target == "slack":
        url = cfg["slack"].get(payload.get("channel") or "pipeline")
        if not url:
            return "skipped"
        r = await client.post(url, json={"text": payload.get("text", "")}, timeout=20)
        r.raise_for_status()
        return "sent"
    if target == "digiprise":  # records and events, through the one Digiprise connection
        import crm_push
        return await crm_push.deliver(item)
    if target == "email":
        from emailer import email_provider, send_email
        if not email_provider() or not payload.get("to"):
            return "skipped"
        await send_email(to=payload["to"], subject=payload.get("subject", "Solix"), html=payload.get("html", ""), reply_to=payload.get("reply_to"))
        return "sent"
    if target == "instantly_block":
        from outbound import instantly_block
        await instantly_block(payload["email"])
        return "sent"
    if target == "dripify_blacklist":
        import linkedin
        if not linkedin.ready():
            return "skipped"
        await linkedin.blacklist(payload["linkedin_url"])
        return "sent"
    if target == "instantly_remove":  # a pause or stop in MarkHub: out of the Instantly campaign
        if not os.environ.get("INSTANTLY_API_KEY"):
            return "skipped"
        from outbound import instantly_remove_lead
        await instantly_remove_lead(payload["email"], payload.get("campaign"))
        return "sent"
    if target == "dripify_remove":
        import linkedin
        if not linkedin.ready():
            return "skipped"
        await linkedin.remove(payload["linkedin_url"], payload.get("campaign"))
        return "sent"
    if target == "instantly_delete":
        from outbound import instantly_delete_lead
        await instantly_delete_lead(payload["email"])
        return "sent"
    return "skipped"


async def process_outbox(limit: int = 50) -> dict:
    cfg = await integrations()
    counts = {"sent": 0, "skipped": 0, "retry": 0, "failed": 0}
    items = await _db().ops_outbox.find({"status": "pending", "next_attempt_at": {"$lte": now_iso()}}, {"_id": 0}).sort("created_at", 1).to_list(limit)
    if not items:
        return counts
    async with httpx.AsyncClient() as client:
        for item in items:
            # Claim it first so overlapping runs (in-API loop, external tick, "Run now") deliver it once.
            lease = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
            if not await _db().ops_outbox.find_one_and_update(
                    {"id": item["id"], "status": "pending", "$or": [{"lease_until": None}, {"lease_until": {"$lt": now_iso()}}]}, {"$set": {"lease_until": lease}}):
                continue
            try:
                result = await _deliver(client, item, cfg)
                await _db().ops_outbox.update_one({"id": item["id"]}, {"$set": {"status": result, "done_at": now_iso(), "attempts": item["attempts"] + 1},
                                                                       "$unset": {"error": ""}})
                counts[result] = counts.get(result, 0) + 1
            except Exception as exc:  # noqa: BLE001 - any receiver failure is retried
                import crm_push
                if isinstance(exc, crm_push.Wait):  # not a failure: something it needs comes first
                    nxt = (datetime.now(timezone.utc) + timedelta(seconds=exc.seconds)).isoformat()
                    await _db().ops_outbox.update_one({"id": item["id"]}, {"$set": {"error": str(exc)[:300], "next_attempt_at": nxt, "lease_until": None}})
                    counts["waiting"] = counts.get("waiting", 0) + 1
                    continue
                n = item["attempts"] + 1
                gone = "dead_letter" if item["target"] == "digiprise" else "failed"
                if isinstance(exc, Permanent) or n >= len(RETRY_MINUTES) + 1:
                    await _db().ops_outbox.update_one({"id": item["id"]}, {"$set": {"status": gone, "attempts": n, "error": str(exc)[:300], "done_at": now_iso()}})
                    counts["failed"] += 1
                    if gone == "dead_letter":
                        counts["dead_letter"] = counts.get("dead_letter", 0) + 1
                else:
                    wait = RETRY_MINUTES[n - 1] * 60
                    if isinstance(exc, RetryLater) and exc.seconds:
                        wait = max(wait, exc.seconds)
                    nxt = (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat()
                    await _db().ops_outbox.update_one({"id": item["id"]}, {"$set": {"attempts": n, "error": str(exc)[:300], "next_attempt_at": nxt, "lease_until": None}})
                    counts["retry"] += 1
    return counts


# --- Alerts and watchdog ----------------------------------------------------------

async def alert(code: str, message: str, *, channel: str = "watchdog", severity: str = "warn", dedupe_hours: float = 12) -> bool:
    """Record an alert and ping Slack + the alert inbox, at most once per `dedupe_hours`."""
    if await _db().ops_alerts.find_one({"code": code, "created_at": {"$gte": _ago(dedupe_hours)}}, {"_id": 1}):
        return False
    await _db().ops_alerts.insert_one({"id": str(uuid.uuid4()), "code": code, "message": message, "severity": severity, "created_at": now_iso()})
    await notify(channel, f":rotating_light: {message}", event="alert")
    try:
        from emailer import get_alert_recipient
        to = await get_alert_recipient()
        if to:
            await enqueue("email", "alert", {"to": to, "subject": f"[Solix ops] {message[:90]}", "html": f"<p>{message}</p><p>Open Admin → Outbound → Health for details.</p>"})
    except Exception:  # noqa: BLE001
        logger.exception("alert email could not be queued")
    return True


async def watchdog(ping: bool = False) -> list:
    """Health checks; each failing check raises a deduplicated alert. Only the scheduled tick pings the dead-man's
    switch (ping=True): opening the Health page must never keep it green while the loop is dead."""
    db = _db()
    checks = []

    async def check(code, ok, label, detail, severity="warn"):
        checks.append({"code": code, "ok": ok, "label": label, "detail": detail, "severity": "ok" if ok else severity})
        if not ok:
            await alert(code, f"{label}: {detail}", severity=severity)

    collect, good, out, tick_run, unrouted, conflicts, failed = await asyncio.gather(
        last_run("radar_daily", None), last_run("radar_daily"), db.settings.find_one({"key": "outbound"}, {"_id": 0}), last_run("outbound_tick"),
        db.companies.count_documents({"strength": "Strong", "owner": {"$in": [None, ""]}, "created_at": {"$lte": _ago(24)}, "excluded_reason": None}),
        db.companies.count_documents({"route_basis": "needs_routing", "strength": {"$in": ["Strong", "Medium"]}}),
        db.ops_outbox.count_documents({"status": {"$in": ["failed", "dead_letter"]}, "done_at": {"$gte": _ago(24)}}))
    out = out or {}
    if collect:
        fresh = bool(good and good["started_at"] >= _ago(26))
        await check("radar_stale", fresh, "Radar daily run", f"last successful run {good['started_at'][:16] if good else 'never'} UTC" + ("" if fresh else " (over 26 hours ago)"))
    else:
        checks.append({"code": "radar_stale", "ok": True, "label": "Radar daily run", "detail": "not scheduled yet", "severity": "ok"})

    if out.get("sending_enabled") and not out.get("paused"):
        fresh = bool(tick_run and tick_run["started_at"] >= _ago(0.75))
        await check("outbound_stale", fresh, "Outbound sender", f"last tick {tick_run['started_at'][:16] if tick_run else 'never'} UTC" + ("" if fresh else " (sending is on but the sender has gone quiet)"), "fail")
    else:
        checks.append({"code": "outbound_stale", "ok": True, "label": "Outbound sender", "detail": "paused" if out.get("paused") else "sending is off", "severity": "ok"})
    if out.get("paused") and out.get("pause_reason"):
        await check("outbound_paused", False, "Outbound paused", out["pause_reason"], "fail")

    dry, searchable, credits = await radar_sources_health()
    await check("radar_sources", not dry, "Radar data sources",
                f"every provider is resting or out of its free allowance for: {', '.join(dry)}. Add another key in Radar > Setup > Data sources" if dry
                else "every chain with a key has a provider ready" if searchable else "no web-search key set up yet: deep dives and Find people use signals only")
    await check("radar_credits", not credits, "Radar one-time credits", "; ".join(credits) if credits else "no one-time credits expiring or nearly used")
    await check("unassigned", unrouted == 0, "Unassigned strong accounts", f"{unrouted} strong account(s) without an owner for over 24h")
    await check("needs_routing", conflicts == 0, "Accounts needing routing", f"{conflicts} account(s) the territory rules couldn't place")
    await check("outbox_failed", failed == 0, "Deliveries", f"{failed} Slack/Digiprise/email deliveries failed in the last 24h")
    rss = memory_mb()
    limit = int(os.environ.get("MEMORY_LIMIT_MB") or 512)
    if rss:
        await check("memory", rss < 0.8 * limit, "API memory", f"{rss} MB of {limit} MB" + (" (over 80%: the host restarts the API at 100%)" if rss >= 0.8 * limit else ""))
    import perf
    load = perf.stats()
    if load["samples"] >= 30:  # how long a request waits before the API even looks at it (event loop lag)
        slow = (load["lag_ms_p95"] or 0) >= LAG_WARN_MS
        await check("responsiveness", not slow, "API responsiveness",
                    f"requests waited up to {load['lag_ms_p95']:.0f} ms (95th percentile, last 5 minutes; worst {load['lag_ms_max']:.0f} ms)"
                    + (": something is holding the CPU; see Ops > Health > load" if slow else ""))

    # EchoLocate spec additions: model shutdowns, human queues, uncertain sends, LLM volume.
    import deliverability
    import llm_log
    today = datetime.now(timezone.utc).date()
    soon = []
    for m in await llm_log.models_in_use():
        when = llm_log.shutdowns().get(m)
        if when:
            days = (datetime.fromisoformat(when).date() - today).days
            if days <= 30:
                soon.append((m, days))
    await check("model_shutdown", not soon, "Model shutdown dates",
                "; ".join(f"{m} {'was shut down ' + str(-d) + ' days ago' if d < 0 else 'shuts down in ' + str(d) + ' days'}" for m, d in soon) + ": move it in Sol > Control or the provider settings"
                if soon else "no model in use is within 30 days of its shutdown date", "fail" if any(d < 0 for _, d in soon) else "warn")
    oldest = await db.enrollments.find_one({"status": "pending_approval"}, {"_id": 0, "created_at": 1}, sort=[("created_at", 1)])
    stale_approval = bool(oldest and oldest.get("created_at", "9") < _ago(48))
    await check("approval_backlog", not stale_approval, "Approval queue", f"oldest draft waiting since {oldest['created_at'][:16]} UTC" if stale_approval else "nothing older than 48 hours")
    review = await db.reply_log.count_documents({"label": "needs_review", "review.status": "open", "received_at": {"$lte": _ago(24)}})
    await check("review_backlog", review == 0, "Replies needing a person", f"{review} reply(ies) waiting over 24 hours in Outbound > Review (opt-outs must be honoured the same day)",
                "fail" if review else "warn")
    stuck = await deliverability.uncertain()
    await check("uncertain_sends", not stuck, "Uncertain sends", f"{len(stuck)} send(s) stopped mid-call: check the provider before releasing them (never resent automatically)"
                if stuck else "none", "fail")
    budget = int(os.environ.get("LLM_DAILY_CALL_BUDGET") or 0)
    if budget:
        calls = await db.llm_calls.count_documents({"at": {"$gte": _ago(24)}})
        await check("llm_budget", calls <= budget, "Model calls (24h)", f"{calls} of a {budget} daily budget")
    if ping:
        await _deadman()
    return checks


def memory_mb() -> Optional[int]:
    """This process's resident memory (Linux), for the health page and the memory check."""
    try:
        with open("/proc/self/status") as f:
            return int(f.read().split("VmRSS:")[1].split()[0]) // 1024
    except (OSError, IndexError, ValueError):
        return None


async def _deadman() -> None:
    """An external dead-man's switch (healthchecks.io, Better Uptime...): if this ping stops, *they* alert, so a dead
    watchdog is never silent."""
    url = os.environ.get("DEADMAN_URL")
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.get(url)
    except httpx.HTTPError:
        logger.warning("dead-man's switch ping failed")


CREDIT_WARN_DAYS = 14


async def radar_sources_health() -> tuple:
    """(chains whose keyed providers are all resting or out of allowance, whether any web search is set up,
    warnings about one-time credits that expire within two weeks, have expired or are 90% used)."""
    try:
        import providers as pv
        st = await pv.status()
    except Exception:  # noqa: BLE001 - a health check must not fail the watchdog
        logger.exception("provider status failed")
        return [], True, []
    dry = [c["label"] for c in st["capabilities"] if c["ready"] == 0 and any(p["configured"] and p["enabled"] and not p["keyless"] for p in c["providers"])]
    searchable = any(p["configured"] and p["enabled"] for c in st["capabilities"] if c["key"] == "web_search" for p in c["providers"])
    credits, seen = [], set()
    for c in st["capabilities"]:
        for p in c["providers"]:
            if not (p["configured"] and p["enabled"] and p.get("grant_total")) or p["pool"] in seen:
                continue
            seen.add(p["pool"])
            days = p.get("expires_in_days")
            if days is not None and days < 0:
                credits.append(f"{p['label']} credits expired on {p['expires']}: renew them and enter the new grant, or switch it off")
            elif days is not None and days <= CREDIT_WARN_DAYS:
                credits.append(f"{p['label']} credits expire on {p['expires']} ({days} day{'s' if days != 1 else ''})")
            elif (p.get("grant_used") or 0) >= 0.9 * p["grant_total"]:
                credits.append(f"{p['label']} has used {p['grant_used']} of {p['grant_total']} one-time credits")
    return dry, searchable, credits


# --- Background loop ---------------------------------------------------------------

_loop_task: Optional[asyncio.Task] = None


async def tick(jobs: tuple = ("outbox", "outbound", "watchdog")) -> dict:
    out = {}
    if "outbox" in jobs:
        out["outbox"] = await process_outbox()
    if "outbound" in jobs:
        import outbound
        out["outbound"] = await outbound.tick()
    if "watchdog" in jobs:
        async with run("watchdog") as r:
            checks = await watchdog(ping=True)
            r["counts"] = {"failing": sum(1 for c in checks if not c["ok"])}
        out["watchdog"] = r["counts"]
    return out


async def keep_awake() -> None:
    """Render's free tier sleeps after 15 idle minutes and takes up to a minute to wake. A request to our own public
    address goes through Render's router like any visitor's, so pinging it every 10 minutes keeps the API awake.
    KEEP_AWAKE=0 turns it off (for example on a paid instance)."""
    base = (os.environ.get("PUBLIC_API_URL") or "").rstrip("/")
    if not base.startswith("https://") or os.environ.get("KEEP_AWAKE", "1") == "0":
        return
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            await client.get(f"{base}/api/")
    except httpx.HTTPError:
        pass


_last_yield = 0.0


LAG_WARN_MS = float(os.environ.get("LAG_WARN_MS") or 500)


async def breathe(every_ms: float = 50) -> None:
    """Let the web server answer requests during long loops in background jobs.

    The API runs on a fraction of one CPU (Render free: 0.1). A loop that scores hundreds of accounts without
    awaiting holds the event loop for many seconds, Render's 5-second health check times out, and the instance is
    restarted mid-job. Calling this inside such loops hands control back at least every `every_ms` of work, and
    while other people's requests are being served it waits a little longer so they are answered first."""
    global _last_yield
    import time as _t
    now = _t.monotonic()
    if (now - _last_yield) * 1000 >= every_ms:
        _last_yield = now
        await asyncio.sleep(0.01)  # a real pause, not sleep(0): requests waiting on I/O get a turn
        import perf
        if perf.others_waiting():  # people are waiting for pages: they go first, for up to a quarter of a second
            await perf.yield_to_requests()
        _last_yield = _t.monotonic()


# Who starts the scheduled daily run: the ops loop ("schedule"), the CLI ("scheduler"), older records ("system" or none).
SCHEDULED_BY = ("schedule", "scheduler", "system")
SCHEDULED_RUN = {"$or": [{"by": {"$in": list(SCHEDULED_BY)}}, {"by": {"$exists": False}}]}
RADAR_LEASE_KEY = "radar_run_lease"
RADAR_ALERT_AFTER = 3  # interruptions in one day before the watchdog says so (the run still resumes and completes)
RADAR_STALE = timedelta(minutes=15)  # no heartbeat for this long: the run was cut off and is resumed
_radar_task: Optional[asyncio.Task] = None


def radar_slot(now: Optional[datetime] = None) -> Optional[datetime]:
    """Start of the current daily Radar slot (RADAR_DAILY_UTC today, or yesterday when that time hasn't come yet);
    None when the daily run is switched off."""
    at = (os.environ.get("RADAR_DAILY_UTC") or "05:00").strip().lower()
    if at in ("off", "0", "none"):
        return None
    hour, minute = (int(x) for x in at.split(":"))
    now = now or datetime.now(timezone.utc)
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return slot - timedelta(days=1) if now < slot else slot  # before today's time, yesterday's run must have happened


async def radar_due(now: Optional[datetime] = None) -> bool:
    """The Radar's daily run (collect, score, research, digest) is due once a day from RADAR_DAILY_UTC (default 05:00;
    "off" turns it off), unless a run has started since then: "Run now" counts, and a run cut off by a restart is retried.
    It runs inside the API, so the database credentials never have to be copied into GitHub."""
    now = now or datetime.now(timezone.utc)
    slot = radar_slot(now)
    if slot is None:
        return False
    # Only the scheduled run counts: a "Run now" (by a person, without the digest) never takes the day's slot.
    last = await _db().ops_runs.find_one({"job": "radar_daily", "started_at": {"$gte": slot.isoformat()}, **SCHEDULED_RUN}, {"_id": 0, "status": 1, "started_at": 1, "heartbeat_at": 1},
                                         sort=[("started_at", -1)])
    if not last:
        return True
    if last["status"] != "running":
        return False
    # Still "running": alive if its heartbeat is recent, otherwise cut off (a restart or a deploy) and resumed from its
    # last checkpoint, however many times that takes. The day's run always completes; it is never skipped.
    beat = last.get("heartbeat_at") or last["started_at"]
    if beat >= (now - RADAR_STALE).isoformat():
        return False
    cut = await _db().ops_runs.count_documents({"job": "radar_daily", "status": {"$in": ["running", "interrupted"]}, "started_at": {"$gte": slot.isoformat()}, **SCHEDULED_RUN})
    if cut >= RADAR_ALERT_AFTER:
        await alert("radar_interrupted", f"The daily Radar run has been interrupted {cut} times today (the instance restarted mid-run). It keeps "
                                         "resuming from where it stopped and will complete; if this repeats daily, move the run to GitHub Actions (docs/GO-LIVE.md).",
                    dedupe_hours=12)
    return True


async def take_radar_lease(run_id: str) -> bool:
    """One Radar run at a time across processes and triggers (the schedule, "Run now", the CLI): a lease in settings,
    renewed by the run's heartbeat and released when it ends. A lease nobody renewed for RADAR_STALE is free again."""
    now = datetime.now(timezone.utc)
    until = (now + RADAR_STALE).isoformat()
    res = await _db().settings.update_one({"key": RADAR_LEASE_KEY, "$or": [{"holder": None}, {"holder": run_id}, {"until": {"$lt": now.isoformat()}}]},
                                          {"$set": {"holder": run_id, "until": until}})
    if res.matched_count:
        return True
    if not await _db().settings.find_one({"key": RADAR_LEASE_KEY}, {"_id": 1}):
        await _db().settings.update_one({"key": RADAR_LEASE_KEY}, {"$setOnInsert": {"key": RADAR_LEASE_KEY}, "$set": {"holder": run_id, "until": until}}, upsert=True)
        doc = await _db().settings.find_one({"key": RADAR_LEASE_KEY}, {"_id": 0, "holder": 1})
        return (doc or {}).get("holder") == run_id
    return False


async def release_radar_lease(run_id: str) -> None:
    await _db().settings.update_one({"key": RADAR_LEASE_KEY, "holder": run_id}, {"$set": {"holder": None, "until": None}})


async def radar_lease_holder() -> Optional[str]:
    """The id of the Radar run holding a live lease, or None."""
    doc = await _db().settings.find_one({"key": RADAR_LEASE_KEY}, {"_id": 0}) or {}
    if doc.get("holder") and (doc.get("until") or "") >= now_iso():
        return doc["holder"]
    return None


async def radar_schedule() -> bool:
    """Start the daily Radar run in the background when it's due. True when one was started."""
    global _radar_task
    if (_radar_task and not _radar_task.done()) or not await radar_due():
        return False
    if await radar_lease_holder():  # a "Run now" is live: the scheduled run starts once it has finished
        return False
    import radar_run

    async def go():
        try:
            await radar_run.daily(by="schedule")
        except Exception:  # noqa: BLE001 - recorded on the run by ops.run; the next day tries again
            logger.exception("scheduled radar run failed")
    _radar_task = asyncio.create_task(go())
    return True


async def background_loop() -> None:
    """Outbox every minute, sender every 10 minutes, watchdog every 30 minutes, keep-awake ping every 10 minutes,
    and the Radar's daily run when it's due (checked every 10 minutes)."""
    n = 0
    await asyncio.sleep(20)
    try:  # one-time data repairs (Radar company keys and sizes), so they don't wait for the daily run
        import radar_service
        await radar_service.ensure_size_migration()
    except Exception:  # noqa: BLE001
        logger.exception("radar size repair failed; it is retried by the daily run")
    while True:
        if n % 10 == 0:
            await keep_awake()
        if n % 10 == 5:
            try:
                await radar_schedule()
            except Exception:  # noqa: BLE001
                logger.exception("radar schedule check failed")
        try:  # CRM imports cut short by a restart continue from their checkpoint
            import crm
            await crm.resume_imports()
        except Exception:  # noqa: BLE001
            logger.exception("CRM import resume failed")
        if n % 5 == 4:
            try:  # CRM signals, time-based notifications, weekly forecast snapshot, daily digest (crm_work.py)
                import crm_work
                await crm_work.maintain()
            except Exception:  # noqa: BLE001
                logger.exception("CRM work upkeep failed")
        if n % 10 == 3:
            try:  # CRM weighting: the one-time migration, then the nightly learned rep factors (crm_deals.py)
                import crm_deals
                await crm_deals.maintain()
            except Exception:  # noqa: BLE001
                logger.exception("CRM weighting upkeep failed")
        try:  # move uploaded files out of the database into file storage, when connected (filestore.py)
            import filestore
            if await filestore.restore():  # first finish putting records back after a rescue
                await filestore.offload(limit=25)
        except Exception:  # noqa: BLE001
            logger.exception("moving files to file storage failed")
        if n % 60 == 30:
            try:  # keep the database well inside its plan (storage.py)
                import storage
                await storage.housekeep()
            except Exception:  # noqa: BLE001
                logger.exception("storage clean-up failed")
        if n % 10 == 7:
            try:  # replies and delivery reports from the SMTP reply mailbox, when IMAP is set up (inbound_email.py)
                import inbound_email
                if inbound_email.imap_ready():
                    await inbound_email.poll_imap()
            except Exception:  # noqa: BLE001
                logger.exception("reply mailbox read failed")
        if n % 5 == 2:
            try:  # Digiprise pull, when the connection is on and its interval has passed (crm_sync.py)
                import crm_sync
                await crm_sync.maybe_sync()
            except Exception:  # noqa: BLE001
                logger.exception("Digiprise sync failed")
        try:
            jobs = ["outbox"]
            if n % 10 == 0:
                jobs.append("outbound")
            if n % 30 == 0:
                jobs.append("watchdog")
            await tick(tuple(jobs))
        except Exception:  # noqa: BLE001
            logger.exception("ops loop iteration failed")
        n += 1
        await asyncio.sleep(60)


def start_background() -> None:
    global _loop_task
    if os.environ.get("OPS_LOOP", "1") != "0" and (_loop_task is None or _loop_task.done()):
        _loop_task = asyncio.create_task(background_loop())


# --- API --------------------------------------------------------------------------

@router.get("/client-ip", dependencies=[admin_only])
async def client_ip_check(request: Request):
    """The address headers this request arrived with and what each client_ip.py setting would pick. Open it from a
    browser on a known network to choose TRUSTED_PROXY_HOPS or CLIENT_IP_HEADER (see client_ip.py)."""
    import client_ip
    return client_ip.describe(request)


@router.get("/health")
async def health():
    db = _db()
    checks, runs, pending, failed, alerts, links = await asyncio.gather(
        watchdog(), db.ops_runs.find({}, {"_id": 0, "notes": 0}).sort("started_at", -1).to_list(40), db.ops_outbox.count_documents({"status": "pending"}),
        db.ops_outbox.count_documents({"status": {"$in": ["failed", "dead_letter"]}}), db.ops_alerts.find({}, {"_id": 0}).sort("created_at", -1).to_list(20), integrations())
    import perf
    return {"checks": checks, "runs": runs, "outbox": {"pending": pending, "failed": failed}, "alerts": alerts, "integrations": links,
            "load": {**perf.stats(), "memory_mb": memory_mb()}}


@router.get("/runs")
async def list_runs(job: Optional[str] = None, limit: int = Query(50, le=200)):
    q = {"job": job} if job else {}
    return await _db().ops_runs.find(q, {"_id": 0}).sort("started_at", -1).to_list(limit)


@router.get("/outbox")
async def list_outbox(status: Optional[str] = None, limit: int = Query(50, le=200)):
    q = {"status": status} if status else {}
    return await _db().ops_outbox.find(q, {"_id": 0}).sort("created_at", -1).to_list(limit)


@router.post("/outbox/{item_id}/retry", dependencies=[admin_only])
async def retry_outbox(item_id: str):
    """Send a failed delivery again. Only a failed one (or a Digiprise dead letter): an item already sent or skipped
    is never resent, and a pending one is already on its way."""
    res = await _db().ops_outbox.update_one({"id": item_id, "status": {"$in": ["failed", "dead_letter"]}},
                                            {"$set": {"status": "pending", "next_attempt_at": now_iso(), "attempts": 0, "lease_until": None},
                                             "$unset": {"done_at": ""}})
    if not res.matched_count:
        item = await _db().ops_outbox.find_one({"id": item_id}, {"_id": 0, "status": 1})
        if not item:
            raise HTTPException(status_code=404, detail="Delivery not found")
        raise HTTPException(status_code=409, detail=f"This delivery is {item.get('status')}: only failed deliveries can be retried.")
    return await process_outbox()


class IntegrationsIn(BaseModel):
    slack: dict = Field(default_factory=dict)
    digiprise_url: Optional[str] = Field(default=None, max_length=500)
    digiprise_enabled: bool = False


@router.get("/integrations")
async def get_integrations():
    return {**await integrations(), "digiprise_moved": "Digiprise is set up in one place now: Settings > Digiprise connection", "env": {
        "instantly": bool(os.environ.get("INSTANTLY_API_KEY")), "instantly_webhook_secret": bool(os.environ.get("INSTANTLY_WEBHOOK_SECRET")),
        "digiprise_token": bool(os.environ.get("DIGIPRISE_API_TOKEN") or os.environ.get("DIGIPRISE_TOKEN")), "reacher": bool(os.environ.get("REACHER_URL")),
        "crustdata": bool(os.environ.get("CRUSTDATA_API_KEY")), "ops_token": bool(os.environ.get("OPS_TOKEN")),
    }}


@router.put("/integrations", dependencies=[admin_only])
async def put_integrations(body: IntegrationsIn):
    slack = {c: (body.slack.get(c) or "").strip() or None for c in SLACK_CHANNELS}
    for url in [u for u in slack.values() if u] + ([body.digiprise_url] if body.digiprise_url else []):
        if not url.startswith("https://"):
            raise HTTPException(status_code=422, detail="Webhook addresses must start with https://")
    await _db().settings.update_one({"key": "integrations"}, {"$set": {"slack": slack, "updated_at": now_iso()}}, upsert=True)
    if body.digiprise_url is not None or "digiprise_enabled" in body.model_fields_set:
        # Older screens still send the Digiprise fields: they land on the one Digiprise connection (events address).
        sets = {"push_events": body.digiprise_enabled}
        if body.digiprise_url is not None:
            sets["events_url"] = body.digiprise_url.rstrip("/")
        await _db().settings.update_one({"key": "digiprise_connection"}, {"$set": sets}, upsert=True)
    return await get_integrations()


@router.post("/integrations/test", dependencies=[admin_only])
async def test_integrations():
    for c in SLACK_CHANNELS:
        await notify(c, f"Test message for #{c} from the Solix admin ({now_iso()[:16]} UTC).", event="test")
    await digiprise("test", {"message": "Test event from the Solix admin"}, None)
    return await process_outbox()


@router.post("/tick", dependencies=[admin_only])
async def manual_tick():
    return await tick()


@public.post("/tick")
async def external_tick(x_ops_token: Optional[str] = Header(default=None)):
    """For an external scheduler (GitHub Actions, cron-job.org) when the API sleeps."""
    expected = os.environ.get("OPS_TOKEN")
    if not expected or not x_ops_token or not hmac.compare_digest(expected, x_ops_token):
        raise HTTPException(status_code=401, detail="Invalid token")
    return await tick()
