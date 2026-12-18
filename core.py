"""Core controls: the settings only MarkHub's owner can see or change.

Admins run MarkHub day to day, but a few settings decide what MarkHub is connected to and who can do what. Those
belong to the owner, not to everyone with the admin role:

* the owner is the account named in OWNER_EMAILS (comma separated), or ADMIN_EMAIL when that isn't set - the first
  admin seeded at install - plus anyone an owner marks as owner;
* each core control below lists the APIs it covers. A non-owner calling one gets 404 Not Found: the control is
  hidden, not merely refused, and the admin app doesn't show it;
* the owner can hand a control to admins ("delegate") and take it back at any time;
* admins can't create or promote admins, change an owner's account, or change their own role, unless the owner
  delegated "Users and access".

Every change to a core control is written to `core_audit`, which only the owner can read.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

import cache
import database
from database import now_iso

# key -> label, what it covers (for the owner's screen), and (methods, path regex) rules. "*" = every method.
CONTROLS: Dict[str, dict] = {
    "integrations": {
        "label": "Integrations and connections",
        "covers": "Slack channels, the Digiprise push, Instantly connection, Radar data-source keys, the outbox retry",
        "rules": [("*", r"^/api/admin/ops/integrations"), ("POST", r"^/api/admin/ops/outbox/.+/retry"), ("PUT", r"^/api/admin/radar/providers"),
                  ("POST", r"^/api/admin/radar/providers/.+/test"), ("POST", r"^/api/admin/outbound/instantly/connect")],
    },
    "crm_connection": {
        "label": "Digiprise CRM connection",
        "covers": "API address and token, webhook secret, sync schedule, Sync now, connection log",
        "rules": [("*", r"^/api/admin/crm/connection")],
    },
    "crm_data": {
        "label": "CRM imports and field mapping",
        "covers": "Uploading Digiprise exports, field mapping, owner-name matching, CRM rules for EchoLocate, relinking",
        "rules": [("*", r"^/api/admin/crm/uploads"), ("POST", r"^/api/admin/crm/imports/"), ("PUT", r"^/api/admin/crm/settings"), ("POST", r"^/api/admin/crm/relink")],
    },
    "access": {
        "label": "Users and access",
        "covers": "Role templates, features switched off, CRM data scope, and giving or changing admin rights (admins can still add non-admin users)",
        "rules": [("*", r"^/api/admin/access")],
    },
    "ai_tools": {
        "label": "AI tools policy and MCP tokens",
        "covers": "Which AI tools may write, write-access tokens for connected assistants, Sol's model providers",
        "rules": [("PUT", r"^/api/admin/tools/policy"), ("PUT", r"^/api/admin/sol/config"),
                  ("POST", r"^/api/admin/sol/test")],
    },
    "sending": {
        "label": "Live sending and compliance rules",
        "covers": "Outbound compliance settings (blocked countries, gates, caps), signal-weight learning switches",
        "rules": [("PUT", r"^/api/admin/compliance/settings"), ("PUT", r"^/api/admin/outbound/learn/settings")],
    },
    "storage": {
        "label": "Database storage",
        "covers": "Storage limit and target, automatic clean-up, deleting all CRM data",
        "rules": [("*", r"^/api/admin/storage")],
    },
    "data_admin": {
        "label": "Bulk data changes",
        "covers": "Radar bulk import and re-run, starting a website migration, internal-traffic rules",
        # Only starting a migration is core: its preview changes nothing and cancelling only stops one, so the
        # people who may run migrations (editors) can always do both.
        "rules": [("POST", r"^/api/admin/radar/import"), ("PUT", r"^/api/admin/internal$"), ("POST", r"^/api/admin/internal/rescan"),
                  ("POST", r"^/api/admin/migrations/?$")],
    },
}
_COMPILED = [(key, m, re.compile(rx)) for key, spec in CONTROLS.items() for m, rx in spec["rules"]]
# Always the owner's: the core controls screen itself and its audit log.
OWNER_ONLY = re.compile(r"^/api/admin/core")
# Reading these is fine for anyone who could already read them: only changes are core.
READ_OK = {"crm_data", "ai_tools", "sending", "data_admin"}


def _db():
    return database.db


def owner_emails() -> set:
    raw = os.environ.get("OWNER_EMAILS") or os.environ.get("ADMIN_EMAIL") or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def is_owner(user: Optional[dict]) -> bool:
    if not user or user.get("role") != "admin" or user.get("disabled"):
        return False
    return bool(user.get("owner")) or (user.get("email") or "").lower() in owner_emails()


async def config() -> dict:
    async def load():
        doc = await _db().settings.find_one({"key": "core_controls"}, {"_id": 0}) or {}
        return {"delegated": [k for k in doc.get("delegated") or [] if k in CONTROLS]}
    return await cache.memo("core", "cfg", 30, load)


def control_for(method: str, path: str) -> Optional[str]:
    for key, m, rx in _COMPILED:
        if (m == "*" or m == method) and rx.search(path):
            if key in READ_OK and method in ("GET", "HEAD"):
                return None
            return key
    return None


async def check_request(user: dict, request: Request) -> None:
    """Called for every signed-in /api/admin request, before the feature levels."""
    path, method = request.url.path, request.method
    if OWNER_ONLY.search(path):
        if not is_owner(user):
            raise HTTPException(status_code=404, detail="Not Found")
        return
    key = control_for(method, path)
    if not key or is_owner(user):
        return
    if user.get("role") == "admin" and key in (await config())["delegated"]:
        return
    raise HTTPException(status_code=404, detail="Not Found")


async def allowed(user: dict, key: str) -> bool:
    return is_owner(user) or (user.get("role") == "admin" and key in (await config())["delegated"])


async def guard_user_change(me: dict, target: Optional[dict], new_role: Optional[str], disabling: bool = False) -> None:
    """Admins without the "Users and access" control can't make admins, touch the owner, or change admins."""
    if is_owner(me):
        if target and is_owner(target) and target.get("id") != me.get("id") and (disabling or (new_role and new_role != "admin")):
            raise HTTPException(status_code=403, detail="Another owner's account can only be changed by that owner")
        return
    if target and is_owner(target):
        raise HTTPException(status_code=404, detail="User not found")
    if await allowed(me, "access"):
        return
    if new_role == "admin" or (target and target.get("role") == "admin"):
        raise HTTPException(status_code=403, detail="Only the owner can give or change admin access")


async def audit(event: str, by: str, **detail) -> None:
    await _db().core_audit.insert_one({"at": now_iso(), "event": event, "by": by, "detail": detail})


# --- The owner's screen ----------------------------------------------------------------------------------------------

router = APIRouter(prefix="/api/admin/core", tags=["core"])


def _owner_dep():
    from auth import get_current_admin

    async def check(user: dict = Depends(get_current_admin)) -> dict:
        if not is_owner(user):
            raise HTTPException(status_code=404, detail="Not Found")
        return user
    return Depends(check)


class CoreIn(BaseModel):
    delegated: List[str]


class OwnerIn(BaseModel):
    owner: bool


@router.get("")
async def get_core(user: dict = _owner_dep()):
    cfg = await config()
    users = await _db().users.find({"role": "admin"}, {"_id": 0, "password_hash": 0}).to_list(200)
    return {"controls": [{"key": k, "label": v["label"], "covers": v["covers"], "delegated": k in cfg["delegated"]} for k, v in CONTROLS.items()],
            "owners_from_env": sorted(owner_emails()), "admins": [{"id": u["id"], "email": u["email"], "name": u.get("name"), "owner": is_owner(u),
                                                                   "owner_from_env": (u["email"] or "").lower() in owner_emails(), "disabled": u.get("disabled")} for u in users],
            "audit": await _db().core_audit.find({}, {"_id": 0}).sort("at", -1).to_list(100), "me": user["email"]}


@router.put("")
async def put_core(body: CoreIn, user: dict = _owner_dep()):
    bad = [k for k in body.delegated if k not in CONTROLS]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown control: {', '.join(bad)}")
    before = (await config())["delegated"]
    await _db().settings.update_one({"key": "core_controls"}, {"$set": {"delegated": body.delegated, "updated_at": now_iso(), "updated_by": user["email"]}}, upsert=True)
    cache.bump("core")
    await audit("delegation.changed", user["email"], before=before, after=body.delegated)
    return await get_core(user)


@router.put("/owners/{user_id}")
async def set_owner(user_id: str, body: OwnerIn, user: dict = _owner_dep()):
    target = await _db().users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
    if not target or target.get("role") != "admin":
        raise HTTPException(status_code=404, detail="Only an admin can be made an owner")
    if not body.owner and (target["email"] or "").lower() in owner_emails():
        raise HTTPException(status_code=422, detail="This owner is set by the server (OWNER_EMAILS / ADMIN_EMAIL) and can't be removed here")
    if not body.owner and target["id"] == user["id"]:
        raise HTTPException(status_code=422, detail="You can't remove your own ownership")
    await _db().users.update_one({"id": user_id}, {"$set": {"owner": body.owner}})
    cache.bump("users")
    await audit("owner.granted" if body.owner else "owner.removed", user["email"], target=target["email"])
    return await get_core(user)
