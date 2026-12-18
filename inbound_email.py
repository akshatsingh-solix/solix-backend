"""Bounces, complaints and replies for EchoLocate emails sent by MarkHub itself (SMTP or Resend).

Instantly reports its own bounces and replies by webhook (outbound.instantly_webhook). For the emails MarkHub sends
through SMTP or Resend, three feeds bring the same facts back, and all of them land in the same places: the send row
is marked `bounced` (so the per-domain bounce and complaint guardrails in deliverability.py see it), the address is
suppressed, and a reply goes through outbound.handle_reply like any other.

* Resend webhooks (POST /api/outbound/webhooks/resend): `email.bounced`, `email.complained`, `email.delivered`,
  signed the Svix way with RESEND_WEBHOOK_SECRET (whsec_...). Only a permanent bounce counts as a bounce.
* An inbound-mail hook (POST /api/outbound/webhooks/inbound-email) for SMTP: point the reply-to mailbox's forwarding
  (a Cloudflare Email Worker, Mailgun or SendGrid inbound parse, Postmark inbound, a Power Automate flow) at it with
  the X-Solix-Webhook-Secret header = INBOUND_EMAIL_SECRET. It takes JSON or form fields: from, to, subject, text,
  headers and (best) the raw message in `raw`/`email`. Delivery reports (DSNs) become bounces; anything else from a
  known contact is a reply.
* Or, with no forwarding service, an IMAP mailbox (IMAP_HOST, IMAP_USER, IMAP_PASSWORD; IMAP_FOLDER, default INBOX)
  is read by the ops loop every 10 minutes: unseen messages only, at most 50 a run, under a lock, in a worker thread,
  each marked seen once handled.

Nothing here stores the message itself beyond what a reply record already keeps (the first 5,000 characters of a
reply's text); a bounce stores only the status code.
"""
from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import List, Optional

from fastapi import APIRouter, Header, HTTPException, Request

import database
from database import now_iso

logger = logging.getLogger("solix.inbound_email")
webhooks = APIRouter(prefix="/api/outbound/webhooks", tags=["outbound-webhooks"])

SVIX_TOLERANCE = 300  # seconds either side of now
_DSN_FROM = re.compile(r"(mailer-daemon|postmaster|mail delivery (sub)?system)", re.I)
_DSN_SUBJECT = re.compile(r"(undeliver|delivery status notification|returned mail|delivery (has )?failed|failure notice|mail delivery failed|"
                          r"could not be delivered|non-?delivery)", re.I)
_STATUS = re.compile(r"\b([245])\.(\d{1,3})\.(\d{1,3})\b")


def _db():
    return database.db


# --- Svix signatures (Resend) ----------------------------------------------------------------

def svix_valid(secret: str, msg_id: str, timestamp: str, body: bytes, signatures: str, now: Optional[float] = None) -> bool:
    """Resend signs webhooks the Svix way: base64 HMAC-SHA256 of "{id}.{timestamp}.{body}" with the secret after
    "whsec_", sent as one or more "v1,<sig>" in svix-signature. Old timestamps are refused (replays)."""
    if not (secret and msg_id and timestamp and signatures):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > SVIX_TOLERANCE:
        return False
    key = secret.split("_", 1)[1] if secret.startswith("whsec_") else secret
    try:
        raw_key = base64.b64decode(key)
    except ValueError:
        return False
    expected = base64.b64encode(hmac.new(raw_key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()).decode()
    for part in signatures.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig, expected):
            return True
    return False


async def _first_time(source: str, key: str, event: str) -> bool:
    """Record a webhook delivery once; False when it was already handled (providers retry)."""
    try:
        await _db().webhook_events.insert_one({"id": str(uuid.uuid4()), "dedupe_key": f"{source}:{key}"[:80], "source": source, "event": event, "received_at": now_iso()})
        return True
    except Exception as e:  # noqa: BLE001 - duplicate key: already processed
        if "duplicate" in str(e).lower() or "E11000" in str(e):
            return False
        raise


# --- What a bounce, complaint or reply changes -------------------------------------------------

async def _latest_send(address: str, ref: Optional[str] = None) -> Optional[dict]:
    """The send this report is about: the one with the provider's message id, else the latest email to the address."""
    address = (address or "").strip().lower()
    if not address:
        return None
    rows = await _db().sends.find({"email": address, "channel": {"$ne": "linkedin"}}, {"_id": 0}).sort("sent_at", -1).to_list(20)
    if ref:
        clean = ref.strip().strip("<>")
        hit = next((r for r in rows if (r.get("provider_ref") or "").strip().strip("<>") == clean), None)
        if hit:
            return hit
    return next((r for r in rows if r.get("status") in ("sent", "delivered", "handed_off")), None)


async def record_bounce(address: str, *, ref: Optional[str], source: str, code: Optional[str] = None) -> dict:
    """A hard bounce: the send that bounced is marked (deliverability counts it), the address is marked invalid and
    suppressed, and its source is scored."""
    import compliance
    import outbound
    address = (address or "").strip().lower()
    send = await _latest_send(address, ref)
    if send:
        await _db().sends.update_one({"id": send["id"]}, {"$set": {"bounced": True, "bounced_at": now_iso(), **({"bounce_code": code} if code else {})}})
    contact = await _db().contacts.find_one({"email": address}, {"_id": 0})
    if contact:
        await _db().contacts.update_one({"id": contact["id"]}, {"$set": {"email_status": "invalid", "verify_detail": f"Hard bounce{f' ({code})' if code else ''}"}})
        await outbound.score_email_source(contact, False, "bounce")
    if address:
        await compliance.suppress(address, "bounced", source=source, by=source)
    return {"bounce": True, "matched_send": bool(send), "matched_contact": bool(contact)}


async def record_complaint(address: str, *, ref: Optional[str], source: str) -> dict:
    import compliance
    address = (address or "").strip().lower()
    send = await _latest_send(address, ref)
    await compliance.suppress(address, "complaint", source=source, by=source)
    await _db().suppression.update_one({"email_hash": compliance.email_hash(address)}, {"$set": {"sending_domain": (send or {}).get("sending_domain")}})
    return {"complaint": True, "matched_send": bool(send)}


async def record_reply(sender: str, text: str, *, source: str, meta: Optional[dict] = None) -> dict:
    import outbound
    contact = await _db().contacts.find_one({"email": (sender or "").strip().lower()}, {"_id": 0})
    if not contact:
        return {"reply": False, "matched": False}
    rec = await outbound.handle_reply(contact, text, source=source, meta=meta or {})
    return {"reply": True, "matched": True, "label": rec.get("label")}


# --- Resend -------------------------------------------------------------------------------------

@webhooks.post("/resend")
async def resend_webhook(request: Request, svix_id: Optional[str] = Header(default=None), svix_timestamp: Optional[str] = Header(default=None),
                         svix_signature: Optional[str] = Header(default=None)):
    secret = os.environ.get("RESEND_WEBHOOK_SECRET")
    body = await request.body()
    if not secret or not svix_valid(secret, svix_id or "", svix_timestamp or "", body, svix_signature or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        import json
        p = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    kind = p.get("type") or ""
    if not await _first_time("resend", svix_id or "", kind):
        return {"ok": True, "duplicate": True}
    data = p.get("data") or {}
    to = data.get("to") or []
    address = (to[0] if isinstance(to, list) and to else to) or ""
    address = parseaddr(address)[1] if isinstance(address, str) else ""
    ref = data.get("email_id")
    if kind == "email.bounced":
        bounce = data.get("bounce") or {}
        if str(bounce.get("type") or "Permanent").lower() not in ("permanent", "hard"):
            return {"ok": True, "ignored": "soft bounce"}  # a full mailbox or a greylist: delivery is retried, not a bad address
        return {"ok": True, **await record_bounce(address, ref=ref, source="resend", code=bounce.get("subType"))}
    if kind == "email.complained":
        return {"ok": True, **await record_complaint(address, ref=ref, source="resend")}
    if kind == "email.delivered":
        send = await _latest_send(address, ref)
        if send and send.get("status") == "sent":
            await _db().sends.update_one({"id": send["id"]}, {"$set": {"status": "delivered", "delivered_at": now_iso()}})
        return {"ok": True, "delivered": bool(send)}
    return {"ok": True, "ignored": kind}


# --- Raw messages: delivery reports and replies -------------------------------------------------

def parse_message(raw: bytes | str) -> EmailMessage:
    data = raw.encode("utf-8", "replace") if isinstance(raw, str) else raw
    return email.message_from_bytes(data, policy=email.policy.default)


def _text_of(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html")) if msg.is_multipart() else msg
    try:
        content = part.get_content() if part is not None else ""
    except (LookupError, KeyError, ValueError):
        content = ""
    if part is not None and part.get_content_type() == "text/html":
        content = re.sub(r"<[^>]+>", " ", content)
    return str(content or "")


def strip_quoted(text: str) -> str:
    """The new part of a reply: everything above the quoted original."""
    lines = []
    for line in (text or "").splitlines():
        if line.startswith(">") or re.match(r"^\s*(On .+ wrote:|-----\s*Original Message\s*-----|From:\s.+|Sent from my )", line, re.I):
            break
        lines.append(line)
    return "\n".join(lines).strip() or (text or "").strip()


def dsn_failures(msg: EmailMessage) -> List[dict]:
    """Hard failures in a delivery report (RFC 3464): [{recipient, status, ref}]. Soft (4.x.x) and delayed
    notices are not failures. Falls back to X-Failed-Recipients and the report's text for servers that don't send a
    machine-readable part."""
    out: List[dict] = []
    ref = None
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype in ("message/rfc822", "text/rfc822-headers"):
            try:
                inner = part.get_payload(0) if part.is_multipart() else parse_message(part.get_payload(decode=True) or b"")
                ref = ref or (inner.get("Message-ID") if inner else None)
            except (IndexError, TypeError, AttributeError):
                pass
        if ctype == "message/delivery-status":
            blocks = []
            for sub in part.get_payload() if part.is_multipart() else []:
                blocks.append({k.lower(): str(v) for k, v in sub.items()})
            if not blocks:
                raw = part.get_payload(decode=True) or b""
                for chunk in raw.decode("utf-8", "replace").split("\n\n"):
                    blocks.append({k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in chunk.splitlines()) if v})
            for b in blocks:
                rcpt = (b.get("final-recipient") or b.get("original-recipient") or "").split(";")[-1].strip()
                status = (b.get("status") or "").strip()
                action = (b.get("action") or "").strip().lower()
                if rcpt and (action == "failed" or status.startswith("5")) and not status.startswith("4"):
                    out.append({"recipient": rcpt.lower(), "status": status or None})
    if not out:
        failed = msg.get("X-Failed-Recipients")
        if failed:
            text = _text_of(msg)
            m = _STATUS.search(text)
            if not m or m.group(1) == "5":
                out = [{"recipient": a.lower(), "status": m.group(0) if m else None} for _, a in getaddresses([str(failed)]) if a]
    for o in out:
        o["ref"] = ref
    return out


def is_report(msg: EmailMessage) -> bool:
    ctype = msg.get_content_type()
    if ctype == "multipart/report":
        return True
    return bool(_DSN_FROM.search(str(msg.get("From") or "")) and _DSN_SUBJECT.search(str(msg.get("Subject") or "")))


async def handle_message(msg: EmailMessage, *, source: str) -> dict:
    """One message from the reply mailbox: a delivery report becomes bounces, anything else from a contact a reply."""
    if is_report(msg):
        fails = dsn_failures(msg)
        for f in fails:
            await record_bounce(f["recipient"], ref=f.get("ref"), source=source, code=f.get("status"))
        return {"kind": "bounce", "bounces": len(fails)}
    sender = parseaddr(str(msg.get("Reply-To") or msg.get("From") or ""))[1]
    if str(msg.get("Auto-Submitted") or "").lower().startswith("auto-") and not re.search(r"out of (the )?office|away|leave|vacation", str(msg.get("Subject") or ""), re.I):
        return {"kind": "ignored", "why": "automatic message"}
    text = strip_quoted(_text_of(msg))
    got = await record_reply(sender, text, source=source, meta={"subject": str(msg.get("Subject") or "")[:200]})
    return {"kind": "reply" if got.get("matched") else "unknown_sender", **got}


@webhooks.post("/inbound-email")
async def inbound_email(request: Request, x_solix_webhook_secret: Optional[str] = Header(default=None)):
    secret = os.environ.get("INBOUND_EMAIL_SECRET")
    if not secret or not x_solix_webhook_secret or not hmac.compare_digest(secret, x_solix_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    ctype = request.headers.get("content-type") or ""
    if "json" in ctype:
        try:
            p = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid JSON")
    else:
        form = await request.form()
        p = {k: (v if isinstance(v, str) else "") for k, v in form.items()}
    raw = p.get("raw") or p.get("email") or p.get("RawEmail")
    if raw:
        msg = parse_message(raw)
    else:  # parsed fields only: rebuild a message from them
        msg = EmailMessage()
        hdrs = p.get("headers")
        if isinstance(hdrs, str):  # SendGrid sends the header block as text
            hdrs = dict(email.message_from_string(hdrs, policy=email.policy.default).items())
        hdrs = hdrs if isinstance(hdrs, dict) else {}
        for k in ("From", "To", "Subject", "Reply-To", "Auto-Submitted", "X-Failed-Recipients", "Message-ID"):
            v = p.get(k.lower()) or p.get(k) or hdrs.get(k) or hdrs.get(k.lower())
            if v:
                msg[k] = str(v)[:500].replace("\r", " ").replace("\n", " ")
        msg.set_content(str(p.get("text") or p.get("TextBody") or p.get("plain") or "")[:20000])
    key = str(msg.get("Message-ID") or hashlib.sha256(str(raw or p).encode()).hexdigest())
    if not await _first_time("inbound", hashlib.sha256(key.encode()).hexdigest()[:40], "inbound_email"):
        return {"ok": True, "duplicate": True}
    return {"ok": True, **await handle_message(msg, source="email")}


# --- IMAP ---------------------------------------------------------------------------------------

_imap_lock = asyncio.Lock()
IMAP_BATCH = 50


def imap_ready() -> bool:
    return all(os.environ.get(k) for k in ("IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD"))


def _imap_fetch(limit: int) -> List[tuple]:
    """Unseen messages from the folder, at most `limit`: [(uid, raw bytes)]. Runs in a worker thread."""
    import imaplib
    host, port = os.environ["IMAP_HOST"], int(os.environ.get("IMAP_PORT") or 993)
    box = imaplib.IMAP4_SSL(host, port, timeout=30)
    try:
        box.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
        box.select(os.environ.get("IMAP_FOLDER") or "INBOX")
        typ, data = box.uid("search", None, "UNSEEN")
        uids = (data[0] or b"").split()[:limit] if typ == "OK" else []
        out = []
        for uid in uids:
            typ, msg = box.uid("fetch", uid, "(BODY.PEEK[])")
            if typ == "OK" and msg and isinstance(msg[0], tuple):
                out.append((uid, msg[0][1]))
        return out
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def _imap_mark_seen(uids: List[bytes]) -> None:
    import imaplib
    if not uids:
        return
    box = imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], int(os.environ.get("IMAP_PORT") or 993), timeout=30)
    try:
        box.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
        box.select(os.environ.get("IMAP_FOLDER") or "INBOX")
        box.uid("store", b",".join(uids), "+FLAGS", "(\\Seen)")
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


async def poll_imap() -> dict:
    """Read the reply mailbox once (the ops loop calls this every 10 minutes when IMAP is set up). One run at a time;
    a message that fails to process stays unseen and is tried again next time."""
    if not imap_ready():
        return {"skipped": "IMAP not set up"}
    if _imap_lock.locked():
        return {"skipped": "already running"}
    async with _imap_lock:
        counts = {"read": 0, "bounces": 0, "replies": 0, "other": 0, "errors": 0}
        try:
            batch = await asyncio.to_thread(_imap_fetch, IMAP_BATCH)
        except Exception as exc:  # noqa: BLE001 - a mailbox outage must not stop the loop
            logger.warning("IMAP read failed: %s", type(exc).__name__)
            return {"error": type(exc).__name__}
        done = []
        for uid, raw in batch:
            counts["read"] += 1
            try:
                msg = parse_message(raw)
                key = hashlib.sha256(str(msg.get("Message-ID") or hashlib.sha256(raw).hexdigest()).encode()).hexdigest()[:40]
                if not await _first_time("inbound", key, "imap"):  # seen before (the mark-seen of an earlier run failed)
                    done.append(uid)
                    continue
                out = await handle_message(msg, source="email")
                counts["bounces" if out["kind"] == "bounce" else "replies" if out["kind"] == "reply" else "other"] += 1
                done.append(uid)
            except Exception:  # noqa: BLE001
                counts["errors"] += 1
                logger.exception("an inbound message could not be handled")
        try:
            await asyncio.to_thread(_imap_mark_seen, done)
        except Exception as exc:  # noqa: BLE001
            logger.warning("IMAP mark-seen failed: %s", type(exc).__name__)
        return counts
