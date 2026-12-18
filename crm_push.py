"""Push (two_way): MarkHub changes reach Digiprise through the ops outbox (build spec §6).

* Per-object adapters: company, contact and deal create/update, contact anonymise (GDPR erasure) by contactId. The
  method and path of each come from the connection (`push_paths`); the field names are Digiprise's own (camelCase).
* Every item is keyed `markhub_id:version`. A record's `version` goes up with every change, so a second edit in the
  same minute is a second push, and a retried delivery of one version is sent once (Idempotency-Key header).
* An update carries only the fields that changed in that version (field ownership: MarkHub never re-sends a field it
  did not change). A deal's amount is the sum of its lines, its probability the stage weighting, and its lines go to
  Digiprise as a block in `notes` (or a mapped field), which the pull strips again.
* Delivery is retried with backoff (and Retry-After); a request Digiprise refuses, or one that keeps failing, becomes a
  dead letter that the owner can replay. A record Digiprise has no ID for yet waits ("held"): records that came from
  Digiprise are claimed first (shadow report), and records created in MarkHub are created there.
* A create's answer carries the new Digiprise ID: it is written to crm_external_ids at once (`push_ack`), so the echo the
  next pull brings back updates the same record.
* Lead, reply and suppression events have no Digiprise object: they go, as events, to the connection's events address.
"""
from __future__ import annotations

import logging
from typing import Iterable, List, Optional
from urllib.parse import quote

import cache
import crm_model as cm
import database
from database import now_iso

logger = logging.getLogger("solix.crm_push")

COLL = {"deal": "crm_deals", "company": "crm_companies", "contact": "crm_contacts"}
PUSHED = {  # MarkHub fields each adapter may send
    "deal": ("name", "stage", "pipeline_key", "owner", "close_date", "amount", "probability", "company_id", "lines"),
    "company": ("name", "domain", "industry", "country", "owner"),
    "contact": ("name", "email", "title", "owner", "company_id", "company_name", "lead_status", "lead_source", "country"),
}
LEAD_STATUS = {"mql": "MQL", "sal": "SAL", "sql": "SQL", "opportunity": "Opportunity", "won": "Customer"}


def _db():
    return database.db


class Wait(Exception):
    """Not yet: something this push needs (an earlier version, the account's Digiprise ID) is still on its way."""

    def __init__(self, message: str, seconds: float = 60):
        super().__init__(message)
        self.seconds = seconds


async def enabled(obj: Optional[str] = None) -> Optional[dict]:
    import crm_sync
    c = await crm_sync.connection()
    if c["mode"] != "two_way" or not c["base_url"] or (obj and not (c.get("push") or {}).get(obj, True)):
        return None
    return c


def lines_summary(d: dict) -> Optional[str]:
    lines = d.get("lines") or []
    out = [f"{x.get('product') or x.get('family')}: {x['value_usd']:,.0f} USD" for x in lines if x.get("value_usd") is not None]
    return "; ".join(out) or None


def snapshot(obj: str, rec: dict, changed: Optional[Iterable[str]] = None) -> dict:
    """The MarkHub values this version sends: every pushed field for a create, the changed ones for an update."""
    keys = set(PUSHED[obj]) if changed is None else {k for k in changed if k in PUSHED[obj]} | ({"pipeline_key"} if "pipeline" in set(changed or ()) else set())
    if obj == "deal" and changed is not None:
        if keys & {"lines", "amount"}:
            keys |= {"amount", "lines", "probability"}
        if "stage" in keys:
            keys |= {"pipeline_key", "probability"}
    out = {}
    for k in keys:
        if k == "lines":
            out["lines_summary"] = lines_summary(rec)
        elif k == "probability":
            if rec.get("amount"):
                out["probability"] = int(round(100 * float(rec.get("weighted_amount") or 0) / float(rec["amount"])))
            elif rec.get("probability") is not None:
                out["probability"] = int(round(100 * float(rec["probability"])))
        else:
            out[k] = rec.get(k)
    return out


async def record(obj: str, rec: dict, op: str = "update", changed: Optional[Iterable[str]] = None, by: Optional[str] = None) -> Optional[dict]:
    """Queue one record change for Digiprise (two_way mode only). Key = markhub_id:version."""
    import ops
    if not await enabled(obj):
        return None
    fields = snapshot(obj, rec, None if op == "create" else list(changed or []))
    if op == "update" and not fields:
        return None
    version = int(rec.get("version") or 0)
    return await ops.enqueue("digiprise", f"{obj}.{op}", {"obj": obj, "op": op, "markhub_id": rec["id"], "version": version, "fields": fields, "by": by},
                             key=f"{rec['id']}:{version}" if op != "anonymise" else f"{rec['id']}:erase")


async def event(name: str, data: dict, key: Optional[str] = None) -> None:
    """A lead, reply or suppression event, to the events address of the same connection."""
    import crm_sync
    import ops
    c = await crm_sync.connection()
    if c.get("push_events") and c.get("events_url"):
        await ops.enqueue("digiprise", name, data, key)


# --- Delivery ---------------------------------------------------------------------------------------------------------------

def _id_from(payload, obj: str) -> Optional[str]:
    if not isinstance(payload, dict):
        return None
    for k in (f"{obj}Id", "id", "Id", "ID", "recordId"):
        if payload.get(k) not in (None, ""):
            return str(payload[k])
    for k in ("data", "result", "record", obj):
        if isinstance(payload.get(k), dict):
            found = _id_from(payload[k], obj)
            if found:
                return found
    return None


async def ack(obj: str, markhub_id: str, external_id: str) -> None:
    """Digiprise created the record: its ID goes into the map now, so the echo the next pull brings is the same record."""
    db = _db()
    await db.crm_external_ids.update_one({"obj": obj, "system": "digiprise", "external_id": external_id},
                                         {"$set": {"markhub_id": markhub_id, "claimed_at": now_iso(), "claimed_by": "push_ack"}}, upsert=True)
    await db[COLL[obj]].update_one({"id": markhub_id}, {"$set": {"external_id": external_id, "match_key": f"dp:{external_id}"}})
    cache.bump("crm")


def _split_name(name: Optional[str]):
    parts = (name or "").strip().split()
    if not parts:
        return None, None
    return (" ".join(parts[:-1]) or parts[0]), (parts[-1] if len(parts) > 1 else None)


async def body_for(obj: str, op: str, rec: dict, fields: dict, c: dict):
    """The request body in Digiprise's field names. Raises Wait while the account a deal or contact needs has no ID."""
    import crm_sync
    maps = await crm_sync.load_maps()
    db = _db()
    out: dict = {}
    if op == "anonymise":
        return {"contactId": rec.get("external_id"), "anonymise": True}
    if obj == "deal":
        for k, dp in (("name", "opportunityName"), ("close_date", "closeDate"), ("amount", "amount"), ("probability", "probability")):
            if k in fields:
                out[dp] = fields[k]
        if "stage" in fields or "pipeline_key" in fields:
            pid, sid = maps.stage_ids_for(rec.get("pipeline_key"), rec.get("stage"))
            if pid:
                out["pipelineId"] = pid
            if sid:
                out["stageId"] = sid
        if "owner" in fields:
            uid = maps.user_id_for(fields["owner"])
            if uid:
                out["opportunityOwner"] = uid
        if "lines_summary" in fields and fields["lines_summary"]:
            if c.get("lines_field"):
                out[c["lines_field"]] = fields["lines_summary"]
            elif c.get("lines_to_notes", True):
                notes = crm_sync.strip_block(rec.get("notes")) or ""
                out["notes"] = (notes + "\n\n" if notes else "") + f"{crm_sync.NOTES_START}\n{fields['lines_summary']}\n{crm_sync.NOTES_END}"
        if op == "create" or "company_id" in fields:
            acc = await db.crm_companies.find_one({"id": rec.get("company_id")}, {"_id": 0, "external_id": 1, "origin": 1, "id": 1, "version": 1}) \
                if rec.get("company_id") else None
            if acc and acc.get("external_id"):
                out["accountId"] = acc["external_id"]
            elif acc and acc.get("origin") == "markhub":
                full = await db.crm_companies.find_one({"id": acc["id"]}, {"_id": 0})
                await record("company", {**full, "version": full.get("version") or 1}, "create")
                raise Wait("Waiting for the account to be created in Digiprise first")
            elif op == "create":
                raise Wait("The account has no Digiprise ID yet: claim it from the shadow report", 3600)
    elif obj == "company":
        for k, dp in (("name", "companyName"), ("domain", "domainName"), ("industry", "industry"), ("country", "country")):
            if k in fields:
                out[dp] = fields[k]
        if "owner" in fields:
            uid = maps.user_id_for(fields["owner"])
            if uid:
                out["ownerUserId"] = uid
    elif obj == "contact":
        if "name" in fields:
            out["firstName"], out["lastName"] = _split_name(fields["name"])
        for k, dp in (("email", "email"), ("title", "jobTitle"), ("lead_status", "leadStatus"), ("lead_source", "leadSource"), ("country", "country")):
            if k in fields:
                out[dp] = fields[k]
        if "owner" in fields:
            uid = maps.user_id_for(fields["owner"])
            if uid:
                out["contactOwner"] = uid
        if op == "create" or "company_id" in fields or "company_name" in fields:
            acc = await db.crm_companies.find_one({"id": rec.get("company_id")}, {"_id": 0, "external_id": 1, "name": 1}) if rec.get("company_id") else None
            out["companyName"] = (acc or {}).get("name") or rec.get("company_name")
            if (acc or {}).get("external_id"):
                out["companyId"] = acc["external_id"]
    if op == "update":
        out[{"deal": "dealId", "company": "companyId", "contact": "contactId"}[obj]] = rec.get("external_id")
    return {k: v for k, v in out.items() if v is not None}


async def deliver(item: dict) -> str:
    """ops.process_outbox hands every Digiprise item here. Returns sent | skipped | held; raises to retry."""
    import crm_sync
    import ops
    p = item.get("payload") or {}
    if not (p.get("obj") and p.get("op") and p.get("markhub_id")):
        return await _deliver_event(item)
    c = await crm_sync.connection()
    if c["mode"] != "two_way" or not c["base_url"]:
        return "held"  # sent when two_way is switched on again
    db = _db()
    obj, op = p["obj"], p["op"]
    earlier = await db.ops_outbox.find_one({"target": "digiprise", "payload.markhub_id": p["markhub_id"], "status": {"$in": ["pending", "held"]},
                                            "created_at": {"$lt": item["created_at"]}, "id": {"$ne": item["id"]}}, {"_id": 1})
    if earlier:
        raise Wait("An earlier change to this record goes first")
    rec = await db[COLL[obj]].find_one({"id": p["markhub_id"]}, {"_id": 0, "extra": 0})
    if not rec:
        return "skipped"
    while rec.get("merged_into"):
        rec = await db[COLL[obj]].find_one({"id": rec["merged_into"]}, {"_id": 0, "extra": 0}) or {}
        if not rec:
            return "skipped"
    ext = rec.get("external_id")
    fields = p.get("fields") or {}
    if op == "create" and ext:
        op = "update"
    if op in ("update", "anonymise") and not ext:
        if op == "anonymise":
            return "skipped"
        if rec.get("origin") != "markhub":
            return "held"  # a record from Digiprise without its ID: claim it first, never create a second copy
        op, fields = "create", snapshot(obj, rec)
    route = (c.get("push_paths") or {}).get(f"{obj}.{op}")
    if not route:
        return "skipped"
    method, path = route.split(" ", 1)
    body = await body_for(obj, op, rec, fields, c)
    headers = {**crm_sync.headers(c), "Content-Type": "application/json", "Idempotency-Key": item.get("key") or item["id"]}
    async with crm_sync.client() as http:
        r = await http.request(method, c["base_url"] + path.replace("{id}", quote(str(ext or ""), safe="")), json=body, headers=headers, timeout=30)
    if r.status_code == 429 or r.status_code >= 500:
        raise ops.RetryLater(f"Digiprise answered {r.status_code}", crm_sync.retry_after(r))
    if r.status_code >= 400:
        raise ops.Permanent(f"Digiprise refused the {obj} {op} ({r.status_code}): {(r.text or '')[:200]}")
    if op == "create":
        try:
            new_id = _id_from(r.json(), obj)
        except ValueError:
            new_id = None
        if new_id:
            await ack(obj, rec["id"], new_id)
    return "sent"


async def _deliver_event(item: dict) -> str:
    import crm_sync
    import ops
    c = await crm_sync.connection()
    if not c.get("events_url"):
        return "skipped"
    headers = {**crm_sync.headers(c), "Content-Type": "application/json", "Idempotency-Key": item.get("key") or item["id"]}
    async with crm_sync.client() as http:
        r = await http.post(c["events_url"], json={"event": item["event"], "data": item["payload"], "id": item["id"], "sent_at": now_iso()},
                            headers=headers, timeout=30)
    if r.status_code == 429 or r.status_code >= 500:
        raise ops.RetryLater(f"Digiprise answered {r.status_code}", crm_sync.retry_after(r))
    if r.status_code >= 400:
        raise ops.Permanent(f"Digiprise refused the event ({r.status_code}): {(r.text or '')[:200]}")
    return "sent"


async def release_held() -> int:
    """Held pushes try again (after a claim gave records their Digiprise IDs, or two_way was switched back on)."""
    res = await _db().ops_outbox.update_many({"target": "digiprise", "status": "held"},
                                             {"$set": {"status": "pending", "next_attempt_at": now_iso(), "lease_until": None}, "$unset": {"done_at": ""}})
    return res.modified_count


async def replay(ids: Optional[List[str]] = None) -> int:
    """Dead letters (and held items) go back in the queue, with a fresh set of retries."""
    q: dict = {"target": "digiprise", "status": {"$in": ["dead_letter", "held", "failed"]}}
    if ids:
        q["id"] = {"$in": ids}
    res = await _db().ops_outbox.update_many(q, {"$set": {"status": "pending", "attempts": 0, "next_attempt_at": now_iso(), "lease_until": None},
                                                 "$unset": {"done_at": "", "error": ""}})
    return res.modified_count


# --- The other Digiprise touchpoints --------------------------------------------------------------------------------------

async def lead(lead: dict, by: str = "system") -> Optional[str]:
    """An MQL (or a later lead stage) reaches Digiprise as a contact: updated when Digiprise has the person, created
    when it doesn't. Two_way mode only; the event address (if any) still gets the lead event."""
    if not await enabled("contact") or not lead.get("email") or lead.get("stage") not in LEAD_STATUS:
        return None
    db = _db()
    email = lead["email"].strip().lower()
    status = LEAD_STATUS[lead["stage"]]
    con = await db.crm_contacts.find_one({"email": email, "merged_into": {"$exists": False}}, {"_id": 0, "extra": 0})
    if con:
        if con.get("lead_status") == status:
            return con["id"]
        version = int(con.get("version") or 0) + 1
        await db.crm_contacts.update_one({"id": con["id"]}, {"$set": {"lead_status": status, "version": version, "updated_at": now_iso()}})
        await record("contact", {**con, "lead_status": status, "version": version}, "update", ["lead_status"], by)
        return con["id"]
    import uuid
    cid = str(uuid.uuid4())
    doc = {k: v for k, v in {
        "id": cid, "name": lead.get("name") or email.split("@")[0], "email": email, "email_domain": cm.domain_of(email), "title": lead.get("job_title"),
        "company_name": lead.get("company"), "company_key": cm.company_key(lead.get("company")) if lead.get("company") else None,
        "country": cm.country(lead.get("country")), "owner": lead.get("owner_name"), "lead_status": status, "lead_source": "MarkHub",
        "origin": "markhub", "source": "markhub", "in_source": True, "created_by_markhub": by, "created_date": now_iso()[:10], "first_seen_at": now_iso(),
        "synced_at": now_iso(), "version": 1, "lead_id": lead.get("id")}.items() if v not in (None, "")}
    doc["fingerprints"] = cm.fingerprints("contact", doc)
    doc["match_key"] = doc["fingerprints"][0] if doc["fingerprints"] else f"markhub:{cid}"
    await db.crm_contacts.insert_one(dict(doc))
    import crm_links
    await crm_links.link_some(contact_ids=[cid])
    full = await db.crm_contacts.find_one({"id": cid}, {"_id": 0})
    await record("contact", full, "create", by=by)
    cache.bump("crm")
    return cid


async def account_owner(radar_company: dict, owner_email: Optional[str], by: str) -> bool:
    """A Radar owner change on an account linked to the CRM becomes the account's owner in Digiprise too."""
    cid = (radar_company.get("crm") or {}).get("company_id")
    if not cid or not owner_email or not await enabled("company"):
        return False
    import crm
    db = _db()
    acc = await db.crm_companies.find_one({"id": cid}, {"_id": 0, "extra": 0})
    p = await crm.person_by_email(owner_email)
    name = (p or {}).get("name")
    if not acc or not name or acc.get("owner") == name:
        return False
    local = dict(acc.get("local_edits") or {})
    local["owner"] = {"value": name, "from": acc.get("owner"), "at": now_iso(), "by": by}
    version = int(acc.get("version") or 0) + 1
    await db.crm_companies.update_one({"id": cid}, {"$set": {"owner": name, "owner_active": True, "local_edits": local, "version": version, "updated_at": now_iso()}})
    await record("company", {**acc, "owner": name, "version": version}, "update", ["owner"], by)
    cache.bump("crm")
    return True


ERASED = ("name", "email", "email_domain", "phone", "mobile", "title", "linkedin", "first_name", "last_name", "middle_name", "fingerprints", "lead_id",
          "contact_names", "message")


async def erase(email: str, by: str) -> int:
    """GDPR erasure: the person's CRM contact copies lose their personal data, stay out of later pulls, and Digiprise is
    asked to anonymise the contact by its contactId."""
    db = _db()
    email = (email or "").strip().lower()
    if not email:
        return 0
    n = 0
    async for con in db.crm_contacts.find({"email": email}, {"_id": 0, "id": 1, "external_id": 1, "version": 1}):
        version = int(con.get("version") or 0) + 1
        await db.crm_contacts.update_one({"id": con["id"]}, {"$set": {"name": "Erased contact", "erased": True, "erased_at": now_iso(), "version": version,
                                                                       "match_key": f"erased:{con['id']}"}, "$unset": {k: "" for k in ERASED if k != "name"}})
        if con.get("external_id"):
            await record("contact", {**con, "version": version}, "anonymise", by=by)
        n += 1
    if n:
        cache.bump("crm")
    return n
