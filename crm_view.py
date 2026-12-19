"""Computed CRM pages (home, forecast, board, overview, movement, lists, data health), cached per person and question.

Render's free plan gives the API a tenth of a CPU, and the API answers one request at a time: a page that takes a
second to compute on a laptop takes ten there, and every other click waits behind it (the admin then sees
"Reconnecting"). The same page asked again within VIEW_TTL seconds is served from memory; identical requests that
arrive while it is being computed share that one computation (cache.memo).

Fresh by construction: any CRM change (an import, a sync, a deal or record edit: cache.bump("crm")) and any successful
write under /api/admin/crm or /api/admin/inbox (tasks, activities, signals: see `invalidate_on_write`) drops every
cached page at once."""
import json
import os
from typing import Any, Awaitable, Callable

import cache

NAMESPACE = "crm_view"
VIEW_TTL = float(os.environ.get("CRM_VIEW_TTL_SECONDS", "300"))
WRITE_PREFIXES = ("/api/admin/crm", "/api/admin/inbox")


def generation() -> str:
    """Both the CRM data's generation and the pages' own: a bump of either makes every cached page stale."""
    return f"{cache.generation('crm')}.{cache.generation(NAMESPACE)}"


async def cached(user: dict, name: str, params: dict, produce: Callable[[], Awaitable[Any]], ttl: float = VIEW_TTL) -> Any:
    who = user.get("id") or user.get("email") or "?"  # scope, team and persona all follow the person
    key = f"{generation()}:{name}:{who}:{json.dumps(params, sort_keys=True, default=_plain)}"
    return await cache.memo(NAMESPACE, key, ttl, produce)


def _plain(x: Any) -> Any:
    return x.model_dump() if hasattr(x, "model_dump") else str(x)


def invalidate() -> None:
    cache.bump(NAMESPACE)


# Writes that never change deals, accounts or contacts: they drop the cached pages but keep the loaded deal data.
WORK_ONLY = ("/api/admin/crm/tasks", "/api/admin/crm/activities", "/api/admin/crm/signals", "/api/admin/crm/copilot/messages",
             "/api/admin/crm/copilot/feedback", "/api/admin/crm/copilot/threads", "/api/admin/inbox",
             "/api/admin/crm/reports", "/api/admin/crm/views")


def invalidate_on_write(method: str, path: str, status: int) -> None:
    if method in ("GET", "HEAD", "OPTIONS") or status >= 400 or not path.startswith(WRITE_PREFIXES):
        return
    if path.startswith(WORK_ONLY):
        invalidate()
    else:  # a record changed: the loaded deals, people and placeholders reload too (an edit no handler bumped included)
        cache.bump("crm")


class InvalidateOnWrite:
    """ASGI middleware: after a successful write under the CRM or inbox API, every cached CRM page is dropped, so the
    next read shows the change (tasks, activities and signals included, which don't touch the deal data)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS") or not scope["path"].startswith(WRITE_PREFIXES):
            return await self.app(scope, receive, send)
        status = {"code": 500}

        async def wrapped(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                # Before the response leaves: a read sent the moment this answer arrives already sees fresh pages.
                invalidate_on_write(scope["method"], scope["path"], status["code"])
            await send(message)

        await self.app(scope, receive, wrapped)
