"""Leads and conversations from Jessica, the AI assistant on www.solix.com (nextlevel.ai's AI Agents web widget).

Jessica runs on nextlevel.ai's servers: what a visitor types and any details they give in the chat never pass through
WordPress or the page, so neither the MarkHub plugin nor the tag can see them. nextlevel.ai sends them here instead:

    POST /api/integrations/jessica/leads
    X-MarkHub-Key: <JESSICA_INTAKE_SECRET>          (or  Authorization: Bearer <JESSICA_INTAKE_SECRET>)
    Content-Type: application/json

once a conversation captures a lead, when it ends, or both (the same conversation can be sent again as it grows:
it is updated, never duplicated). The full contract, for nextlevel.ai: integrations/solixcom/cms-handover/
jessica-webhook-spec.md. Field names are matched loosely (email / email_address / user_email ..., nested under lead,
contact, user, data ...), so a vendor's existing webhook format usually works as it is.

What MarkHub does with it:
* With an email: one "chat" submission (source solix.com, form "jessica") becomes a lead, scored and mapped to a
  product line from what was discussed and the page it started on, exactly like a solix.com form. No sales alert
  unless JESSICA_INTAKE_ALERTS=1 (nextlevel.ai or Digiprise may already alert sales).
* With or without an email: the conversation joins the visitor's journey. The MarkHub tag records Jessica's user and
  session id when a chat starts (chat_start), so a webhook carrying either is linked to the visitor's browsing,
  with no change to the widget. A webhook may also carry markhub_visitor_id directly.
* The summary and transcript are kept (transcript capped) in jessica_conversations, removed by a GDPR erasure.
An empty body with the right key answers 422 and stores nothing: a connection test.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import uuid
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

import database
from database import now_iso

logger = logging.getLogger("solix.jessica")


def _db():
    """The current database (read at call time, so tests and a reconnect always get the live handle)."""
    return database.db
router = APIRouter(prefix="/api/integrations/jessica", tags=["jessica"])

MAX_BODY = 256 * 1024
TRANSCRIPT_MAX = 20000
_EMAIL_RX = re.compile(r"^[^@\s<>]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}$")
_FOUND_EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")

# Where a vendor may nest the fields, and the names each field goes by (first non-empty wins).
CONTAINERS = ("data", "payload", "lead", "contact", "user", "customer", "visitor", "conversation", "session", "attributes",
              "custom_fields", "customFields", "cf", "metadata", "meta", "fields", "form", "form_data", "formData")
ALIASES = {
    "email": ("email", "email_address", "emailAddress", "user_email", "contact_email", "business_email", "work_email", "Business Email", "Email"),
    "name": ("name", "full_name", "fullName", "user_name", "contact_name", "Name"),
    "first_name": ("first_name", "firstName", "firstname", "given_name", "First Name"),
    "last_name": ("last_name", "lastName", "lastname", "family_name", "surname", "Last Name"),
    "company": ("company", "company_name", "companyName", "organization", "organisation", "account", "Company Name", "Company"),
    "phone": ("phone", "phone_number", "phoneNumber", "mobile", "telephone", "Phone"),
    "job_title": ("job_title", "jobTitle", "job", "role", "designation", "Job Title"),
    "country": ("country", "country_name", "location", "Country"),
    "summary": ("summary", "conversation_summary", "conversationSummary", "ai_summary", "notes", "message", "question", "inquiry", "enquiry", "need", "Message"),
    "interest": ("interest", "intent", "topic", "product", "products", "solution", "area_of_interest", "areas_of_interest", "Areas of Interest", "use_case"),
    "conversation_id": ("conversation_id", "conversationId", "chat_id", "chatId", "thread_id", "room_id", "roomId", "room_name", "roomName", "call_id"),
    "session_id": ("session_id", "sessionId", "jessica_session"),
    "user_id": ("user_id", "userId", "jessica_user", "jessica_user_id", "widget_user_id", "anonymous_id"),
    "markhub_visitor_id": ("markhub_visitor_id", "markhubVisitorId", "markhub_vid"),
    "page_url": ("page_url", "pageUrl", "url", "href", "source_page", "sourcePage", "page", "referrer_url", "origin"),
    "agent_id": ("agent_id", "agentId", "agent"),
    "event": ("event", "event_type", "eventType", "type", "trigger"),
    "transcript": ("transcript", "messages", "conversation_transcript", "chat_history", "history", "log"),
    "test": ("test", "is_test", "sandbox"),
}


def _intake_key(request: Request) -> None:
    secret = (os.environ.get("JESSICA_INTAKE_SECRET") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Jessica intake is not configured (set JESSICA_INTAKE_SECRET)")
    given = (request.headers.get("x-markhub-key") or "").strip()
    auth = request.headers.get("authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if not hmac.compare_digest(given.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Invalid MarkHub key")


def _flatten(body: dict) -> dict:
    """The body's own fields, then those of any container it nests them in (one or two levels deep)."""
    out: dict = {}
    stack = [body]
    for _ in range(3):
        nxt = []
        for d in stack:
            for k, v in d.items():
                if isinstance(v, dict) and k in CONTAINERS:
                    nxt.append(v)
                elif k not in out and v not in (None, "", [], {}):
                    out[k] = v
        stack = nxt
    return out


def _pick(flat: dict, field: str) -> Any:
    lower = {k.lower(): v for k, v in flat.items()}
    for name in ALIASES[field]:
        v = flat.get(name, lower.get(name.lower()))
        if v not in (None, "", [], {}):
            return v
    return None


def _text(v: Any, n: int) -> Optional[str]:
    if v in (None, ""):
        return None
    if isinstance(v, (list, tuple)):
        v = ", ".join(str(x) for x in v if x not in (None, ""))
    elif isinstance(v, dict):
        v = json.dumps(v, ensure_ascii=False)
    v = re.sub(r"\s+", " ", str(v)).strip()
    return v[:n] or None


def _transcript(v: Any) -> Optional[str]:
    """A readable transcript from a string or a list of messages ({role|sender|from, text|content|message})."""
    if v in (None, "", []):
        return None
    if isinstance(v, str):
        return v[:TRANSCRIPT_MAX]
    lines = []
    if isinstance(v, list):
        for m in v[:500]:
            if isinstance(m, dict):
                who = m.get("role") or m.get("sender") or m.get("from") or m.get("author") or ""
                what = m.get("text") or m.get("content") or m.get("message") or m.get("body") or ""
                if isinstance(what, (list, dict)):
                    what = json.dumps(what, ensure_ascii=False)
                if what:
                    lines.append(f"{str(who)[:20]}: {str(what)}".strip(": "))
            elif m not in (None, ""):
                lines.append(str(m))
    return "\n".join(lines)[:TRANSCRIPT_MAX] or None


def _user_lines(transcript: Optional[str]) -> str:
    """What the visitor said (where the transcript marks speakers), for finding an email they typed."""
    if not transcript:
        return ""
    said = [ln.split(":", 1)[1] for ln in transcript.splitlines() if re.match(r"^(user|visitor|customer|human|client)\s*:", ln, re.I)]
    return "\n".join(said) if said else transcript


def parse(body: dict) -> dict:
    """The fields MarkHub uses, from whatever shape nextlevel.ai sends."""
    flat = _flatten(body)
    f = {k: _pick(flat, k) for k in ALIASES}
    # {"conversation": {"id": ...}} / {"session": {"id": ...}}: an "id" inside one of those names it (a bare top-level
    # "id" is usually the webhook delivery's own id, so it is not used).
    for holder, field in (("conversation", "conversation_id"), ("chat", "conversation_id"), ("room", "conversation_id"), ("session", "session_id")):
        if f[field]:
            continue
        for d in [body] + [v for v in body.values() if isinstance(v, dict)]:
            inner = d.get(holder) if isinstance(d, dict) else None
            if isinstance(inner, dict) and inner.get("id") not in (None, ""):
                f[field] = inner["id"]
                break
    transcript = _transcript(f["transcript"])
    email = (_text(f["email"], 254) or "").lower()
    if not _EMAIL_RX.match(email):
        email = ""
    if not email:  # an address the visitor typed into the chat
        found = _FOUND_EMAIL_RX.search(_user_lines(transcript))
        email = found.group(0).lower() if found else ""
    name = _text(f["name"], 120) or _text(" ".join(x for x in (_text(f["first_name"], 60), _text(f["last_name"], 60)) if x), 120)
    vid = _text(f["markhub_visitor_id"], 64)
    page = _text(f["page_url"], 500)
    return {
        "email": email or None, "name": name, "company": _text(f["company"], 160), "phone": _text(f["phone"], 40),
        "job_title": _text(f["job_title"], 120), "country": _text(f["country"], 80),
        "summary": _text(f["summary"], 2000), "interest": _text(f["interest"], 300),
        "conversation_id": _text(f["conversation_id"], 120), "session_id": _text(f["session_id"], 120),
        "user_id": _text(f["user_id"], 120), "markhub_visitor_id": vid if vid and 8 <= len(vid) <= 64 else None,
        "page_url": page if page and page.startswith(("http://", "https://", "/")) else None,
        "agent_id": _text(f["agent_id"], 80), "event": _text(f["event"], 60), "transcript": transcript,
        "test": str(f["test"]).lower() in ("1", "true", "yes") if f["test"] is not None else False,
    }


async def resolve_visitor(p: dict) -> Optional[str]:
    """The MarkHub visitor behind a conversation: sent directly, else the browser whose chat_start carried Jessica's
    session or user id (the tag records both when a chat starts)."""
    if p.get("markhub_visitor_id"):
        return p["markhub_visitor_id"]
    for key, val in (("meta.jessica_session", p.get("session_id")), ("meta.jessica_session", p.get("conversation_id")),
                     ("meta.jessica_user", p.get("user_id"))):
        if val:
            ev = await _db().events.find_one({"type": "chat_start", key: val[:200]}, {"_id": 0, "visitor_id": 1}, sort=[("at", -1)])
            if ev:
                return ev["visitor_id"]
    return None


def _page_path(url: Optional[str]) -> str:
    if not url:
        return ""
    if url.startswith("/"):
        return url
    from urllib.parse import urlparse
    return urlparse(url).path or "/"


def _host(url: Optional[str]) -> Optional[str]:
    if not url or url.startswith("/"):
        return None
    from urllib.parse import urlparse
    return (urlparse(url).hostname or "").lower() or None


@router.post("/leads", status_code=201, dependencies=[Depends(_intake_key)])
async def jessica_lead(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if isinstance(body, list) and body and all(isinstance(x, dict) for x in body):
        results = [await _one(x, request, background) for x in body[:50]]  # a batch
        return JSONResponse(status_code=201, content={"status": "ok", "results": results})
    if not isinstance(body, dict) or not body:
        raise HTTPException(status_code=422, detail="Empty payload: send a conversation or lead (connection test OK)")
    return JSONResponse(status_code=201, content=await _one(body, request, background))


async def _one(body: dict, request: Request, background: BackgroundTasks) -> dict:
    p = parse(body)
    if not any(p.get(k) for k in ("email", "conversation_id", "session_id", "user_id", "summary", "transcript", "markhub_visitor_id")):
        raise HTTPException(status_code=422, detail="Nothing to record: send at least an email, a conversation id or the conversation")
    now = now_iso()
    conv_key = p["conversation_id"] or p["session_id"] or f"no-id-{uuid.uuid4()}"
    existing = await _db().jessica_conversations.find_one({"conversation_id": conv_key}, {"_id": 0})
    vid = await resolve_visitor(p) or (existing or {}).get("visitor_id")
    host = _host(p["page_url"])
    import internal_traffic
    test = p["test"] or bool(host and internal_traffic.sandbox_reason(host))
    doc = {k: v for k, v in {
        "conversation_id": conv_key, "session_id": p["session_id"], "user_id": p["user_id"], "agent_id": p["agent_id"],
        "email": p["email"], "name": p["name"], "company": p["company"], "summary": p["summary"], "interest": p["interest"],
        "transcript": p["transcript"], "page_url": p["page_url"], "visitor_id": vid, "last_event": p["event"], "updated_at": now,
        **({"test": True} if test else {}),
    }.items() if v not in (None, "")}
    await _db().jessica_conversations.update_one({"conversation_id": conv_key}, {
        "$set": doc, "$setOnInsert": {"id": str(uuid.uuid4()), "received_at": now}, "$inc": {"deliveries": 1}}, upsert=True)

    result = {"status": "ok", "conversation_id": conv_key, "visitor_linked": bool(vid), "lead": False}
    # A lead: once per conversation and email (a later update with more detail doesn't create a second one).
    if p["email"] and not ((existing or {}).get("submission_id") and (existing or {}).get("email") == p["email"]):
        sub = await _submit(p, vid, request, background, test=test)
        if sub:
            await _db().jessica_conversations.update_one({"conversation_id": conv_key}, {"$set": {"submission_id": sub["id"], "email": p["email"]}})
            result.update(lead=True, submission_id=sub["id"])
    elif p["email"]:
        result.update(lead=True, submission_id=existing.get("submission_id"), duplicate=True)
    # No email yet: what they talked about still counts toward the visitor's interest (once per conversation).
    if vid and not p["email"] and not (existing or {}).get("journey_recorded") and (p["summary"] or p["interest"] or p["transcript"]):
        await _journey_step(vid, p, host)
        await _db().jessica_conversations.update_one({"conversation_id": conv_key}, {"$set": {"journey_recorded": True}})
    logger.info("jessica conversation %s: lead=%s visitor=%s", conv_key, result["lead"], bool(vid))
    return result


def _topics(p: dict) -> list:
    import site_map
    words = " ".join(x for x in (p.get("interest"), p.get("summary"), (p.get("transcript") or "")[:3000]) if x)
    return site_map.lead_topics(_page_path(p.get("page_url")), words)


async def _submit(p: dict, vid: Optional[str], request: Request, background: BackgroundTasks, *, test: bool) -> Optional[dict]:
    import server
    try:
        payload = server.SubmissionCreate(
            type="chat", email=p["email"], name=p["name"], company=p["company"], phone=p["phone"], job_title=p["job_title"],
            country=p["country"], interest=p["interest"], message=p["summary"] or (p["transcript"] or "")[:2000] or "Conversation with Jessica",
            source_page=p["page_url"], visitor_id=vid, topics=_topics(p) or None)
    except Exception:  # noqa: BLE001 - an address the model won't accept: keep the conversation, skip the lead
        logger.warning("jessica lead skipped: invalid fields")
        return None
    alert = os.environ.get("JESSICA_INTAKE_ALERTS", "").strip() == "1"
    sub = await server._intake(payload, request, background, source="solix.com", ip=None,  # noqa: SLF001
                               extra={"form": "jessica", "conversation_id": p["conversation_id"] or p["session_id"]},
                               site=p["page_url"], environment="test" if test else None, alert=alert)
    return sub.model_dump()


async def _journey_step(vid: str, p: dict, host: Optional[str]) -> None:
    """A chat_topic step on the visitor's journey, about the products the conversation touched."""
    import intent
    v = await _db().visitors.find_one({"id": vid}, {"_id": 0, "last_session": 1})
    topics = _topics(p)
    meta = {"via": "jessica", "summary": (p.get("summary") or p.get("interest") or "")[:200]}
    await intent.ingest(vid, (v or {}).get("last_session") or "jessica", [{"type": "chat_topic", "path": _page_path(p.get("page_url")) or "/",
                                                                         "topics": topics, "meta": meta}],
                        {"site": host or "www.solix.com"})


# --- MarkHub admin: the conversations, for the lead drawer and a quick check that the webhook works ----------------

async def for_lead(email: str, visitor_ids: list) -> list:
    q = {"$or": [{"email": email}] + ([{"visitor_id": {"$in": visitor_ids}}] if visitor_ids else [])}
    return await _db().jessica_conversations.find(q, {"_id": 0, "transcript": 0}).sort("updated_at", -1).to_list(20)
