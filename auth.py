import os
import uuid
import asyncio
import logging
from datetime import datetime, timezone, timedelta

import bcrypt
import jwt
from fastapi import APIRouter, HTTPException, Request, Depends
from typing import Dict, List, Optional

from pydantic import BaseModel, EmailStr

import cache
from database import db, now_iso

logger = logging.getLogger("solix.auth")
router = APIRouter(prefix="/api/auth", tags=["auth"])

JWT_ALGORITHM = "HS256"
ACCESS_TTL = timedelta(hours=12)
MAX_ATTEMPTS = 5
EMAIL_MAX_ATTEMPTS = 20
LOCKOUT = timedelta(minutes=15)

# Staff roles. admin: everything; sales: work leads; editor: publish content;
# viewer: read-only leads and reports (leadership); compliance: suppression,
# erasure and the LIA register for outbound.
ROLES = ("admin", "sales", "editor", "viewer", "compliance")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


# bcrypt is deliberately slow (~0.3s of CPU per call, several seconds on a small
# instance). Run on the event loop it freezes every other request - site
# visitors, the admin, the chat - for that long, so request handlers use these.
async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(plain: str, hashed: str) -> bool:
    return await asyncio.to_thread(verify_password, plain, hashed)


# Checked against a password when the email is unknown, so an unknown email takes as long to refuse as a wrong
# password (no timing oracle for which staff emails exist). Made once, lazily.
_DUMMY_HASH: Optional[str] = None


async def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = await hash_password_async(uuid.uuid4().hex)
    return _DUMMY_HASH


def create_access_token(user_id: str, email: str, token_version: int = 0) -> str:
    """`tv` is the user's token version: a password change, an admin reset or signing out raises it, and every token
    carrying an older version stops working (within the 30 s user cache)."""
    payload = {"sub": user_id, "email": email, "type": "access", "tv": int(token_version or 0),
               "exp": datetime.now(timezone.utc) + ACCESS_TTL}
    return jwt.encode(payload, os.environ["JWT_SECRET"], algorithm=JWT_ALGORITHM)


async def revoke_tokens(user_id: str) -> int:
    """Sign the user out everywhere: raise their token version. Returns the new version."""
    await db.users.update_one({"id": user_id}, {"$inc": {"token_version": 1}})
    doc = await db.users.find_one({"id": user_id}, {"_id": 0, "token_version": 1})
    cache.bump("users")
    return int((doc or {}).get("token_version") or 0)


async def seed_admin() -> None:
    email = os.environ["ADMIN_EMAIL"].lower()
    password = os.environ["ADMIN_PASSWORD"]
    existing = await db.users.find_one({"email": email})
    if existing is None:
        await db.users.insert_one({"id": str(uuid.uuid4()), "email": email, "password_hash": await hash_password_async(password), "name": "Solix Admin", "role": "admin", "created_at": now_iso()})
        logger.info("admin user seeded")
    elif os.environ.get("ADMIN_PASSWORD_RESET", "").strip().lower() in ("1", "true", "yes"):
        # Recovery only: ADMIN_PASSWORD is the first password, not a standing one. Without this flag a password the
        # admin changed in MarkHub survives restarts; with it, the env value wins (set it, restart, then unset it).
        if not await verify_password_async(password, existing["password_hash"]):
            await db.users.update_one({"email": email}, {"$set": {"password_hash": await hash_password_async(password), "password_changed_at": now_iso()},
                                                          "$inc": {"token_version": 1}})  # sessions on the old password end
            cache.bump("users")
            logger.warning("admin password reset from ADMIN_PASSWORD (ADMIN_PASSWORD_RESET is set; unset it now)")


async def get_current_admin(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else None
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(token, os.environ["JWT_SECRET"], algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")
    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Invalid token type")
    # Cached briefly: every admin request needs the user, and on a remote database
    # that lookup is a full round trip. Any change to users clears the cache.
    sub = payload["sub"]
    user = await cache.memo("users", sub, 30, lambda: db.users.find_one({"id": sub, "role": {"$in": list(ROLES)}}, {"_id": 0, "password_hash": 0}))
    if not user or user.get("disabled"):
        raise HTTPException(status_code=401, detail="User not found")
    if int(payload.get("tv") or 0) != int(user.get("token_version") or 0):
        raise HTTPException(status_code=401, detail="Session ended. Please sign in again.")
    import core
    import permissions
    await core.check_request(user, request)  # the owner's core controls are hidden from everyone else (core.py)
    await permissions.check_request(user, request)  # no access below "view" on the feature this API belongs to
    return user


def require_roles(*roles: str):
    """Dependency: the signed-in staff user must hold one of `roles`, and the access level the admin set for the
    feature (permissions.py): a role's write needs "edit"; "full" also allows what the role alone would not."""
    async def check(request: Request, user: dict = Depends(get_current_admin)) -> dict:
        import permissions
        if not await permissions.allowed_by_roles(user, request, roles):
            raise HTTPException(status_code=403, detail="You don't have permission to do this")
        return user
    return check


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class AdminUser(BaseModel):
    id: str
    email: str
    name: str
    role: str
    # What the admin shapes itself with (permissions.profile): level per feature, dashboard, seniority.
    access: Optional[Dict[str, str]] = None
    dashboard: Optional[str] = None
    seniority: Optional[str] = None
    disabled_features: Optional[List[str]] = None
    # The owner (core.py) and the core controls this person may use; their CRM data scope (all / team / own).
    owner: Optional[bool] = None
    core_controls: Optional[List[str]] = None
    crm_scope: Optional[str] = None


class LoginResponse(BaseModel):
    access_token: str
    user: AdminUser


def _client_ip(request: Request) -> str:
    """The client address, resolved by client_ip.py (configurable, not the spoofable first entry)."""
    import client_ip as _cip
    return _cip.client_ip(request)


def attempt_keys(prefix: str, ip: str, email: str) -> list:
    """Lockout counters for one sign-in: per address + email (5 tries), and per email alone (20 tries), so changing
    the address a request claims to come from never buys unlimited guesses at one account."""
    return [(f"{prefix}{ip}:{email}", MAX_ATTEMPTS), (f"{prefix}email:{email}", EMAIL_MAX_ATTEMPTS)]


async def check_lockout(keys: list, now: datetime) -> None:
    for identifier, limit in keys:
        attempt = await db.login_attempts.find_one({"identifier": identifier})
        if attempt and attempt.get("count", 0) >= limit:
            if now < datetime.fromisoformat(attempt["last_attempt"]) + LOCKOUT:
                raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 15 minutes.")
            await db.login_attempts.delete_one({"identifier": identifier})


async def record_failure(keys: list, now: datetime) -> None:
    for identifier, _ in keys:
        await db.login_attempts.update_one({"identifier": identifier}, {"$inc": {"count": 1}, "$set": {"last_attempt": now.isoformat()}}, upsert=True)


async def clear_attempts(keys: list) -> None:
    await db.login_attempts.delete_many({"identifier": {"$in": [identifier for identifier, _ in keys]}})


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, request: Request):
    email = body.email.lower()
    keys = attempt_keys("", _client_ip(request), email)
    now = datetime.now(timezone.utc)
    await check_lockout(keys, now)

    user = await db.users.find_one({"email": email, "role": {"$in": list(ROLES)}})
    # Always one bcrypt check, so an unknown or disabled email is refused as slowly as a wrong password.
    hashed = user["password_hash"] if user and user.get("password_hash") else await _dummy_hash()
    good = await verify_password_async(body.password, hashed)
    if not user or user.get("disabled") or not good:
        await record_failure(keys, now)
        raise HTTPException(status_code=401, detail="Invalid email or password")

    await clear_attempts(keys)
    import permissions
    return LoginResponse(access_token=create_access_token(user["id"], user["email"], user.get("token_version") or 0),
                         user=AdminUser(id=user["id"], email=user["email"], name=user["name"], role=user["role"], **await permissions.profile(user)))


@router.get("/me", response_model=AdminUser)
async def me(user: dict = Depends(get_current_admin)):
    import permissions
    return AdminUser(**{k: user.get(k) for k in ("id", "email", "name", "role")}, **await permissions.profile(user))


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@router.post("/logout", status_code=204)
async def logout(user: dict = Depends(get_current_admin)):
    """Sign out: every token this person holds (on any device) stops working."""
    await revoke_tokens(user["id"])


@router.post("/password")
async def change_password(body: PasswordChange, user: dict = Depends(get_current_admin)):
    """Changes the password and ends every other session. Answers {access_token}: a fresh token for this session,
    because the one that made the request no longer works."""
    full = await db.users.find_one({"id": user["id"]})
    if not full or not await verify_password_async(body.current_password, full["password_hash"]):
        raise HTTPException(status_code=400, detail="Your current password is incorrect")
    pw = body.new_password
    if len(pw) < 10 or not any(c.isalpha() for c in pw) or not any(c.isdigit() for c in pw):
        raise HTTPException(status_code=422, detail="Use at least 10 characters with letters and numbers")
    await db.users.update_one({"id": user["id"]}, {"$set": {"password_hash": await hash_password_async(pw), "password_changed_at": now_iso()}})
    version = await revoke_tokens(user["id"])
    return {"access_token": create_access_token(user["id"], user["email"], version)}
