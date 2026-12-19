import os
import uuid
import asyncio
import logging
from typing import List, Optional, Literal

from fastapi import FastAPI, APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, ConfigDict, EmailStr, Field

import perf  # noqa: E402 - JSON fast path, GC and thread limits, background jobs that give way to requests
from database import db, client, now_iso
from emailer import notify_lead
from auth import router as auth_router, seed_admin, get_current_admin
from admin import router as admin_router
from chat import router as chat_router
from sol_admin import router as sol_admin_router
import sol_search
from press import router as press_router
from accounts import router as accounts_router
from intent import router as intent_router, record_submission, rescore_all
from leads_admin import router as leads_admin_router
from content import public as content_router, admin as content_admin_router
from events import public as events_router, admin as events_admin_router
from delivery import public as delivery_router, admin as delivery_admin_router, api_base, deliver_for_submission
from migrate import router as migrate_router, resume_interrupted
from site_settings import public as site_router, admin as site_admin_router
from seo import router as seo_router
from radar import router as radar_router
from outbound import router as outbound_router, webhooks as outbound_webhooks
import inbound_email  # noqa: E402
from compliance import router as compliance_router, public as outbound_public
import ops
import mcp_server
import pipeline
import golive
import people
import internal_traffic

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("solix")

from contextlib import asynccontextmanager  # noqa: E402


@asynccontextmanager
async def _lifespan(_app):
    """Start-up and shutdown (FastAPI's lifespan; on_event is deprecated). The functions are defined further down."""
    # Render (and any load balancer) only sends traffic once /api/ answers, and nothing answers until this returns.
    # So start-up gets STARTUP_WAIT_SECONDS: whatever is still running then (an index build on a large collection, a
    # slow database) finishes in the background while the API serves, instead of failing the deploy's health check.
    perf.tune_runtime()
    lag = asyncio.create_task(perf.lag_loop())
    boot = asyncio.create_task(on_startup())
    # Once start-up is over, what it loaded stays for the life of the process: keep it out of every GC pass.
    boot.add_done_callback(lambda _t: perf.freeze_after_startup())
    try:
        await asyncio.wait_for(asyncio.shield(boot), STARTUP_WAIT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("Start-up still running after %ss; serving requests while it finishes", STARTUP_WAIT_SECONDS)
    except Exception:  # noqa: BLE001 - steps log their own failures; the API still starts
        logger.exception("Start-up failed; serving requests anyway")
    try:
        yield
    finally:
        if not boot.done():
            boot.cancel()
        lag.cancel()
        await shutdown_db_client()


perf.install()  # before the app is built: responses are encoded once, by the C JSON encoder
app = FastAPI(title="Solix Technologies API", lifespan=_lifespan)
api_router = APIRouter(prefix="/api")

SubmissionType = Literal["demo", "contact", "newsletter", "career", "partner", "download", "trial", "event", "chat"]
# What the public website's own forms send. Trials, event registrations and Sol chat leads arrive through their own
# paths (events.py, chat_leads.py, the keyed WordPress intake), so the open endpoint refuses them: otherwise anyone
# could post an instant MQL and its sales alert.
PUBLIC_SUBMISSION_TYPES = {"demo", "contact", "newsletter", "career", "partner", "download"}
SUBMISSION_IP_LIMIT = (10, 600)      # forms per address per 10 minutes
SUBMISSION_EMAIL_LIMIT = (5, 3600)   # forms per email address per hour
_submission_hits: dict = {}


def submission_rate_limited(key: str, limit: tuple) -> bool:
    import time
    from collections import deque
    n, window = limit
    now = time.monotonic()
    q = _submission_hits.setdefault(key, deque())
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= n:
        return True
    q.append(now)
    if len(_submission_hits) > 5000:  # bounded memory on a small instance
        for k in list(_submission_hits)[:1000]:
            _submission_hits.pop(k, None)
    return False


class SubmissionCreate(BaseModel):
    type: SubmissionType
    email: EmailStr
    name: Optional[str] = None
    company: Optional[str] = None
    phone: Optional[str] = None
    job_title: Optional[str] = None
    interest: Optional[str] = None
    message: Optional[str] = None
    role: Optional[str] = None
    resource: Optional[str] = None
    # Slug of the gated asset, so the download email can carry the right file.
    resource_slug: Optional[str] = Field(default=None, max_length=120)
    source_page: Optional[str] = None
    country: Optional[str] = Field(default=None, max_length=80)
    company_size: Optional[str] = Field(default=None, max_length=40)
    # Links the form to the visitor's tracked browsing (only sent after analytics consent).
    visitor_id: Optional[str] = Field(default=None, max_length=64)
    topics: Optional[List[str]] = Field(default=None, max_length=10)


class Submission(SubmissionCreate):
    model_config = ConfigDict(extra="ignore")
    id: str
    created_at: str
    source: Optional[str] = "web"


@api_router.get("/")
async def root():
    return {"service": "solix-api", "status": "ok"}


_MARKHUB_TAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "integrations", "solixcom", "markhub-tag.js")


@api_router.get("/markhub.js", include_in_schema=False)
async def markhub_tag():
    """The consent + tracking tag www.solix.com loads through Google Tag Manager (integrations/solixcom)."""
    from fastapi.responses import FileResponse
    return FileResponse(_MARKHUB_TAG, media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=3600", "Cross-Origin-Resource-Policy": "cross-origin"})


class PublicSubmission(SubmissionCreate):
    # A field people never see (hidden by the form): bots that fill every input fill it too.
    website: Optional[str] = Field(default=None, max_length=300)


@api_router.post("/submissions", response_model=Submission, status_code=201)
async def create_submission(payload: PublicSubmission, request: Request, background: BackgroundTasks):
    if payload.type not in PUBLIC_SUBMISSION_TYPES:
        raise HTTPException(status_code=422, detail="This form type can't be sent here")
    ip = internal_traffic.client_ip(request)
    if submission_rate_limited(f"ip:{ip}", SUBMISSION_IP_LIMIT) or submission_rate_limited(f"email:{payload.email.lower()}", SUBMISSION_EMAIL_LIMIT):
        raise HTTPException(status_code=429, detail="Too many forms sent. Please wait a few minutes and try again.")
    base = SubmissionCreate(**payload.model_dump(exclude={"website"}))
    if (payload.website or "").strip():
        # A bot: answer as if it worked (so it doesn't adapt), but store nothing, score nothing and alert nobody.
        logger.info("submission dropped: hidden field filled")
        return Submission(**base.model_dump(), id=str(uuid.uuid4()), created_at=now_iso(), source="web")
    return await _intake(base, request, background, source="web", ip=ip)


class WordPressSubmission(SubmissionCreate):
    # The visitor's address as WordPress saw it (only used to spot office traffic; never stored).
    client_ip: Optional[str] = Field(default=None, max_length=64)
    # Which WordPress form sent it (e.g. "request-demo", "contact-sales", "gated-download").
    form: Optional[str] = Field(default=None, max_length=60)
    # Sent from a browser staff marked with ?solix_internal=1 on www.solix.com.
    internal_device: bool = False
    # Plugin 1.3+: "production" on www.solix.com, "sandbox" (or staging, ...) on a test copy. A test copy's forms are
    # stored flagged as internal, so they never count as leads.
    environment: Optional[str] = Field(default=None, max_length=20)
    # Plugin 1.3+: the form page's path relative to the WordPress install, e.g. /products/request-demo/ for a sandbox
    # at http://10.0.0.5/solix.com/products/request-demo/, so the product line still resolves.
    page_path: Optional[str] = Field(default=None, max_length=300)


def _wordpress_key(request: Request) -> None:
    import hmac
    secret = (os.environ.get("WP_INTAKE_SECRET") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="WordPress intake is not configured (set WP_INTAKE_SECRET)")
    given = request.headers.get("x-markhub-key") or ""
    if not hmac.compare_digest(given.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Invalid MarkHub key")


@api_router.post("/integrations/wordpress/submissions", response_model=Submission, status_code=201,
                 dependencies=[Depends(_wordpress_key)])
async def wordpress_submission(payload: WordPressSubmission, request: Request, background: BackgroundTasks):
    """Forms on www.solix.com, forwarded server-to-server by the MarkHub Connector WordPress plugin."""
    base = SubmissionCreate(**payload.model_dump(exclude={"client_ip", "form", "internal_device", "environment", "page_path"}))
    # The product line: what they said they want, then the page or asset the form was on (the solix.com page map).
    import site_map
    page = payload.page_path if (payload.page_path or "").startswith("/") else (payload.source_page or "")
    derived = site_map.lead_topics(page, payload.interest or "", payload.resource_slug or "")
    if derived:
        base.topics = list(dict.fromkeys([*(base.topics or []), *derived]))[:10]
    extra = {k: v for k, v in (("form", payload.form), ("environment", (payload.environment or "").strip().lower() or None)) if v}
    return await _intake(base, request, background, source="solix.com", ip=(payload.client_ip or "").strip() or None,
                         extra=extra or None, device=payload.internal_device,
                         site=payload.source_page or None, environment=payload.environment)


async def _intake(payload: SubmissionCreate, request: Request, background: BackgroundTasks, *, source: str,
                  ip: Optional[str], extra: Optional[dict] = None, device: bool = False, site: Optional[str] = None,
                  environment: Optional[str] = None, alert: Optional[bool] = None):
    doc = payload.model_dump(exclude={"visitor_id", "topics"})
    doc["id"] = str(uuid.uuid4())
    doc["created_at"] = now_iso()
    doc["source"] = source
    if extra:
        doc.update(extra)
    # Staff testing the forms (internal email, office network, or a browser marked internal) are flagged now, so
    # the sales alert is skipped and no metric counts them.
    await internal_traffic.stamp(doc, ip=ip or "", visitor_id=payload.visitor_id, device=device, site=site, environment=environment)
    await db.submissions.insert_one(dict(doc))
    # solix.com already alerts sales (Digiprise) and emails the download itself: MarkHub observes those leads without
    # sending a second alert or a second email. WP_INTAKE_ALERTS=1 turns MarkHub's sales alert on for them.
    if alert if alert is not None else (source == "web" or os.environ.get("WP_INTAKE_ALERTS", "").strip() == "1"):
        asyncio.create_task(notify_lead(doc))
    if source == "web":  # solix.com's own form delivers its assets
        asyncio.create_task(deliver_for_submission(doc, api_base(request)))
    # The visitor gets their answer now; scoring, account linking and the outbound hand-off follow it.
    background.add_task(_score_submission, doc, payload.visitor_id, payload.topics)
    logger.info("submission %s from %s", doc["type"], doc["email"])
    return Submission(**doc)


async def _score_submission(doc: dict, visitor_id: Optional[str], topics: Optional[List[str]]) -> None:
    try:
        await record_submission(doc, visitor_id=visitor_id, topics=topics)
    except Exception:  # scoring must never lose a lead
        logger.exception("lead scoring failed for submission %s", doc["id"])


async def _inbox_reader(user: dict = Depends(get_current_admin)) -> dict:
    # This route sits outside /api/admin, so the per-feature check there never sees it: apply the same "inbox" level.
    import permissions
    if not await permissions.can(user, "inbox", "view"):
        raise HTTPException(status_code=403, detail="You don't have access to the form inbox")
    return user


# Staff only: these are people's names, emails and phone numbers. The admin uses
# /api/admin/submissions; this older list stays for scripts that hold a token.
@api_router.get("/submissions", response_model=List[Submission], dependencies=[Depends(_inbox_reader)])
async def list_submissions(type: Optional[SubmissionType] = Query(default=None), limit: int = Query(default=100, le=500)):
    query = {"type": type} if type else {}
    docs = await db.submissions.find(query, {"_id": 0}).sort("created_at", -1).to_list(limit)
    return [Submission(**d) for d in docs]


app.include_router(api_router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(chat_router)
app.include_router(sol_admin_router)
app.include_router(press_router)
app.include_router(accounts_router)
app.include_router(intent_router)
import jessica  # noqa: E402 - Jessica (nextlevel.ai) leads and conversations from www.solix.com
app.include_router(jessica.router)
app.include_router(leads_admin_router)
app.include_router(content_router)
app.include_router(content_admin_router)
app.include_router(events_router)
app.include_router(events_admin_router)
app.include_router(delivery_router)
app.include_router(delivery_admin_router)
app.include_router(migrate_router)
app.include_router(site_router)
app.include_router(site_admin_router)
app.include_router(seo_router)
app.include_router(radar_router)
app.include_router(outbound_router)
app.include_router(outbound_webhooks)
app.include_router(inbound_email.webhooks)  # Resend bounces and complaints, SMTP replies and delivery reports
app.include_router(outbound_public)
app.include_router(compliance_router)
app.include_router(pipeline.router)
app.include_router(golive.router)
app.include_router(people.router)
app.include_router(ops.router)
app.include_router(ops.public)
app.include_router(mcp_server.public)
app.include_router(mcp_server.router)
import home  # noqa: E402
import permissions  # noqa: E402
app.include_router(permissions.router)
app.include_router(home.router)
import intelligence  # noqa: E402
app.include_router(intelligence.router)
app.include_router(internal_traffic.router)
import crm  # noqa: E402 - the CRM inside MarkHub: Digiprise deals, companies, contacts, movement and reports
import crm_sync  # noqa: E402
import core  # noqa: E402 - the owner's core controls
app.include_router(crm_sync.router)  # before crm.router: /crm/connection must not match /crm/{...}
app.include_router(crm_sync.public)
import crm_links  # noqa: E402 - accounts, companies, contacts, links, Needs linking and link repair (before crm.router)
app.include_router(crm_links.router)
import crm_deals  # noqa: E402 - deal create and edit, product lines, products, pipelines, weighting, quotas, product repair
app.include_router(crm_deals.router)
import crm_work  # noqa: E402 - tasks, activities, signals, and the CRM inbox (/api/admin/inbox)
import crm_insights  # noqa: E402 - home per persona, pace, forecast, board, search, the generic query, data health
app.include_router(crm_work.router)
app.include_router(crm_work.inbox_router)
app.include_router(crm_insights.router)
import crm_copilot  # noqa: E402 - Sol for CRM, the staff Copilot (/api/admin/crm/copilot)
app.include_router(crm_copilot.router)
app.include_router(crm.router)
import storage  # noqa: E402
app.include_router(storage.router)
app.include_router(core.router)

# Innermost first: readable JSON errors, then idempotent writes (resilience.py). Both sit inside CORS, so the
# browser can always read what they send instead of reporting a bare "Network Error".
import resilience  # noqa: E402
app.add_middleware(resilience.JSONErrors)
import crm_view  # noqa: E402 - computed CRM pages are cached; a CRM write drops them
app.add_middleware(crm_view.InvalidateOnWrite)
app.add_middleware(resilience.Idempotency)

# Compress JSON/CSV responses; tiny responses aren't worth the CPU.
# Level 6 instead of Starlette's 9: about a quarter less CPU per response for a few percent more bytes.
app.add_middleware(GZipMiddleware, minimum_size=800, compresslevel=int(os.environ.get("GZIP_LEVEL", "6")))

def cors_settings() -> dict:
    """CORS from CORS_ORIGINS. The admin signs in with a bearer header, never a cookie, so credentials are only
    allowed for an explicit list of origins; the open default ("*", or unset) never sends Allow-Credentials."""
    origins = [o.strip() for o in (os.environ.get('CORS_ORIGINS') or '*').split(',') if o.strip()] or ['*']
    return {"allow_origins": origins, "allow_credentials": '*' not in origins}


app.add_middleware(
    CORSMiddleware,
    allow_methods=["*"],
    allow_headers=["*"],
    **cors_settings(),
)
# Outermost: counts the requests being served, so long background jobs pause between batches while people wait.
app.add_middleware(perf.InFlight)


STARTUP_WAIT_SECONDS = float(os.environ.get("STARTUP_WAIT_SECONDS", "20"))
STARTUP_STEP_SECONDS = float(os.environ.get("STARTUP_STEP_SECONDS", "120"))


async def _step(name: str, coro):
    """One start-up step. A failure is logged and start-up goes on: a full database (Atlas refuses every write when
    the plan's storage is used up) or a slow index must never keep the API, and the website with it, from starting."""
    import time
    t0 = time.monotonic()
    try:
        out = await asyncio.wait_for(coro, STARTUP_STEP_SECONDS)
        took = time.monotonic() - t0
        (logger.warning if took > 5 else logger.info)("Start-up step %s took %.1fs", name, took)
        return out
    except asyncio.TimeoutError:
        logger.error("Start-up step %s took over %ss and was stopped; carrying on", name, STARTUP_STEP_SECONDS)
        return None
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "code", None) == 8000 or "space quota" in str(exc):
            logger.error("Start-up step %s skipped: the database is full (no writes allowed). Free space or raise the plan.", name)
        else:
            logger.exception("Start-up step %s failed; carrying on", name)
        return None


async def on_startup():
    # Index creation is idempotent; running it concurrently turns ~40 round trips
    # to the database into about one, so a cold start answers sooner.
    await _step("indexes", asyncio.gather(
        db.submissions.create_index("created_at"),
        db.submissions.create_index("type"),
        db.chat_messages.create_index([("session_id", 1), ("created_at", 1)]),
        db.users.create_index("email", unique=True),
        db.accounts.create_index("email", unique=True),
        db.accounts.create_index("id", unique=True),
        db.login_attempts.create_index("identifier"),
        db.notifications.create_index("created_at"),
        *(db.leads.create_index(field, unique=unique) for field, unique in (("id", True), ("email", True), ("created_at", False), ("mql_at", False), ("last_activity_at", False), ("score", False), ("primary_line", False), ("stage", False))),
        db.visitors.create_index("id", unique=True),
        db.visitors.create_index("last_seen"),
        db.events.create_index([("visitor_id", 1), ("at", -1)]),
        db.events.create_index([("type", 1), ("at", -1)]),
        # Raw events expire after 180 days to keep the free database tier small.
        db.events.create_index("at_dt", expireAfterSeconds=180 * 86400),
        db.tracking_sites.create_index("host", unique=True),  # one row per website host sending beacons
        db.jessica_conversations.create_index("conversation_id", unique=True),
        db.jessica_conversations.create_index("email"),
        db.jessica_conversations.create_index("visitor_id"),
        db.events.create_index("meta.jessica_user", sparse=True),  # links a Jessica lead to the browser it chatted from
        db.events.create_index("meta.jessica_session", sparse=True),
        db.content.create_index("id", unique=True),
        db.site_pages.create_index("url", unique=True),
        db.site_pages.create_index([("site", 1), ("modified", -1)]),
        db.content.create_index("slug", unique=True),
        db.content.create_index([("status", 1), ("publish_at", -1)]),
        db.content_versions.create_index([("content_id", 1), ("version", -1)]),
        db.files.create_index("id", unique=True),
        db.files.create_index("sha256"),
        db.event_configs.create_index("slug", unique=True),
        db.event_registrations.create_index("id", unique=True),
        db.event_registrations.create_index([("event", 1), ("code", 1)], unique=True),
        db.event_registrations.create_index([("event", 1), ("email", 1)]),
        db.event_registrations.create_index([("event", 1), ("created_at", -1)]),
        db.event_registrations.create_index("email"),  # a lead's events across all events
        db.content.create_index("source_url", sparse=True),
        db.content.create_index("origin"),
        db.content.create_index([("status", 1), ("updated_at", -1)]),
        db.content.create_index([("updated_at", -1)]),
        db.deliveries.create_index("created_at"),
        db.deliveries.create_index([("email", 1), ("slug", 1), ("created_at", -1)]),
        db.migration_jobs.create_index("id", unique=True),
        db.migration_jobs.create_index("created_at"),
        db.seo_snapshots.create_index("geo", unique=True),
        db.seo_cache.create_index([("kind", 1), ("key", 1)], unique=True),
        db.seo_ai_runs.create_index("ran_at"),
        # Radar + EchoLocate.
        db.leads.create_index("company_id", sparse=True),
        db.companies.create_index("id", unique=True),
        db.companies.create_index("key"),
        db.companies.create_index("alias_keys"),
        db.companies.create_index("domains"),
        db.companies.create_index([("owner", 1), ("strength", 1)]),
        db.companies.create_index([("score", -1)]),
        db.company_signals.create_index("dedupe_key", unique=True),
        db.company_signals.create_index([("company_id", 1), ("posted_at", -1)]),
        db.company_signals.create_index([("type", 1), ("first_seen_at", -1)]),
        db.radar_research.create_index("id", unique=True),
        db.radar_research.create_index([("company_id", 1), ("created_at", -1)]),
        db.radar_research.create_index([("status", 1), ("created_at", 1)]),
        db.radar_seen.create_index([("user_id", 1), ("company_id", 1)], unique=True),
        db.contacts.create_index("id", unique=True),
        db.contacts.create_index("email", sparse=True),
        db.contacts.create_index("company_id"),
        db.sequences.create_index("id", unique=True),
        db.enrollments.create_index("id", unique=True),
        db.enrollments.create_index([("status", 1), ("next_send_at", 1)]),
        db.enrollments.create_index("contact_id"),
        db.sends.create_index([("sent_at", -1)]),
        db.sends.create_index("contact_id"),
        db.sends.create_index([("email", 1), ("sent_at", 1)]),  # outbound credit on every form, lead pages
        db.sends.create_index([("sequence_id", 1), ("variant", 1)]),
        db.reply_log.create_index([("received_at", -1)]),
        db.reply_log.create_index("contact_id"),
        db.reply_log.create_index("email", sparse=True),
        db.suppression.create_index("email_hash", unique=True),
        db.suppression.create_index("domain", sparse=True),
        db.ops_runs.create_index([("job", 1), ("started_at", -1)]),
        db.ops_outbox.create_index([("status", 1), ("next_attempt_at", 1)]),
        db.radar_dns.create_index("domain", unique=True),
        db.ops_alerts.create_index([("code", 1), ("created_at", -1)]),
        db.webhook_events.create_index("received_at"),
        db.webhook_events.create_index("dedupe_key", unique=True, sparse=True),  # Instantly retries carry no id
        db.sends.create_index("idem_key", unique=True, sparse=True),  # one row per enrollment step: never sent twice
        db.sends.create_index([("status", 1), ("created_at", 1)]),
        db.outreach_ledger.create_index("id", unique=True),
        db.outreach_ledger.create_index("keys"),
        db.suppression.create_index([("reason", 1), ("added_at", -1)]),
        db.reply_log.create_index([("label", 1), ("received_at", 1)]),
        db.llm_calls.create_index([("at", -1)]),
        db.llm_calls.create_index([("agent", 1), ("at", -1)]),
        db.llm_calls.create_index("at_dt", expireAfterSeconds=400 * 86400),
        db.contacts.create_index("linkedin_url", sparse=True),
        db.contacts.create_index([("created_at", 1), ("notice_sent_at", 1)]),
        db.sends.create_index([("channel", 1), ("campaign", 1), ("sent_at", -1)]),
        # Sol: learning, personalisation, answer cache, quality insights.
        db.sol_gaps.create_index("key", unique=True),
        db.sol_gaps.create_index([("status", 1), ("count", -1)]),
        db.sol_learned.create_index("id", unique=True),
        db.sol_profiles.create_index("session_id", unique=True),
        db.sol_profiles.create_index([("visitor_id", 1), ("updated_at", -1)]),
        db.sol_answer_cache.create_index("key", unique=True),
        db.sol_answer_cache.create_index("expires_at", expireAfterSeconds=0),
        db.chat_messages.create_index([("role", 1), ("created_at", -1)]),
        # Tool registry, MCP and the policy layer.
        db.tool_audit.create_index([("at", -1)]),
        db.tool_audit.create_index([("user", 1), ("at", -1)]),
        db.tool_audit.create_index("at_dt", expireAfterSeconds=365 * 86400),
        db.tool_confirmations.create_index("nonce", unique=True),  # a confirmation token works once
        db.tool_confirmations.create_index("expires_at", expireAfterSeconds=0),
        db.mcp_tokens.create_index("jti", unique=True),
        db.mcp_tokens.create_index("user_id"),
        db.idempotency.create_index("key", unique=True),  # a retried write runs once (resilience.py)
        db.idempotency.create_index("expires_at", expireAfterSeconds=0),
    ))
    await _step("outbox key index", ops.ensure_outbox_index())  # keyed deliveries unique (replaces the plain key index)
    await _step("internal traffic indexes", internal_traffic.ensure_indexes())
    await _step("crm indexes", crm.ensure_indexes())
    await _step("crm log indexes", asyncio.gather(db.crm_webhook_events.create_index("key", unique=True), db.crm_webhook_events.create_index("at"),
                                                  db.core_audit.create_index([("at", -1)]), db.crm_connection_log.create_index([("at", -1)])))
    await _step("admin", seed_admin())
    # Build the tool router's indexes now, so the first request routes in well under a millisecond, not ~13 ms.
    import tool_registry
    for surface in ("sol", "mcp"):
        tool_registry.REGISTRY.route("warm up", surface)
    import radar_service  # Settings → Sales team becomes the Leads Radar's reps, once
    team_changed = await _step("sales team", radar_service.ensure_sales_team())
    atlas_changed = await _step("territory atlas", radar_service.ensure_territory_atlas())  # the Nov 2026 territory atlas, once per database
    mailboxes = await _step("roster emails", people.ensure_roster_emails())  # confirmed sales mailboxes, once per database
    if atlas_changed or team_changed or (mailboxes and (mailboxes["changed"] or mailboxes["added"])):
        asyncio.create_task(radar_service.recompute_all())
    # Sol knows every published item from the first message, and keeps up on its own. Every process needs its own
    # copy of the index, so this one runs everywhere.
    asyncio.create_task(_sol_knowledge_loop())
    # Scheduled work writes data and sends email, so it must run in exactly one process. OPS_LOOP=0 marks a process
    # that only serves requests: with several API containers (e.g. on AWS ECS behind a load balancer) set it on all
    # of them but one, or run one separate worker container with OPS_LOOP=1 and the rest with 0.
    if os.environ.get("OPS_LOOP", "1") != "0":
        await _step("resume migrations", resume_interrupted())  # website migration jobs cut short by a restart
        await _step("crm radar sync", crm.queue_radar_sync_once())  # CRM accounts and contacts into Radar, once per version
        asyncio.create_task(crm.resume_imports())  # CRM imports cut short by a restart
        asyncio.create_task(storage.startup_tasks())  # storage clean-up (never deletes CRM data)
        asyncio.create_task(_rescore_loop())
        import site_knowledge
        if site_knowledge.sites():  # Sol learns www.solix.com (SOL_WORDPRESS_SITES); daily, after a warm-up
            asyncio.create_task(site_knowledge.loop())
        # Outbox, outbound sender, watchdog and the Radar's daily run (Radar + EchoLocate).
        ops.start_background()
        if keep_awake_url():
            asyncio.create_task(_keep_awake_loop())


def keep_awake_url() -> Optional[str]:
    """The public address to ping so the host never puts this service to sleep, or None. Render's free plan stops a
    service after ~15 minutes with no traffic and the next person waits up to a minute; a GitHub schedule can't prevent
    that (GitHub runs "every 10 minutes" schedules hours apart). On Render (RENDER is set) with PUBLIC_API_URL, unless
    KEEP_AWAKE=0. One always-on free service fits inside the free plan's 750 instance hours a month."""
    if os.environ.get("KEEP_AWAKE", "").strip() == "0":
        return None
    base = (os.environ.get("PUBLIC_API_URL") or "").strip().rstrip("/")
    if not base or not (os.environ.get("RENDER") or os.environ.get("KEEP_AWAKE") == "1"):
        return None
    return f"{base}/api/"


async def _keep_awake_loop():
    """Ping our own public address (through the host's router, which is what counts as traffic) every few minutes."""
    import httpx
    url = keep_awake_url()
    every = max(60.0, float(os.environ.get("KEEP_AWAKE_SECONDS", "540")))  # 9 minutes: well inside the ~15-minute idle limit
    while True:
        await asyncio.sleep(every)
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                await c.get(url, headers={"User-Agent": "markhub-keep-awake"})
        except Exception as exc:  # noqa: BLE001 - a missed ping is harmless; the next one follows
            logger.info("keep-awake ping failed: %s", exc)
        try:  # and the CRM's shared data stays loaded, so the first page after a quiet spell doesn't reload it
            await crm.warm()
        except Exception:  # noqa: BLE001
            logger.exception("CRM warm-up failed")


async def _rescore_loop():
    """Apply score decay to active leads every 6 hours."""
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await rescore_all()
        except Exception:
            logger.exception("periodic rescore failed")
        try:  # anonymous browsing profiles are kept no longer than the visitor id lives (13 months)
            from intent import purge_anonymous_visitors
            await purge_anonymous_visitors()
        except Exception:
            logger.exception("anonymous visitor purge failed")
        try:
            import radar_service  # decay moves Radar account scores too
            await radar_service.recompute_all()
        except Exception:
            logger.exception("periodic radar recompute failed")


async def _sol_knowledge_loop():
    """Load the site, CMS and learned knowledge at startup, then refresh every few minutes."""
    while True:
        try:
            await sol_search.refresh_cms(db, force=True)
        except Exception:
            logger.exception("Sol knowledge refresh failed")
        await asyncio.sleep(sol_search.CMS_REFRESH_SECONDS)


async def shutdown_db_client():
    client.close()
