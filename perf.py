"""Keeps the API fast and inside a small instance (Render's free plan: 512 MB, a tenth of a CPU) when several people
use it at once.

One uvicorn process serves everyone on one event loop, so anything that holds the loop holds every other user, and
anything that holds a lot of memory at once can restart the API for everyone. This module removes the largest such
costs in one place:

* **JSON responses.** FastAPI's default path runs ``jsonable_encoder`` over every value of a response before
  ``json.dumps``. For a 5,000-row list that is ~270 ms of pure Python against ~25 ms for ``json.dumps`` alone, and
  ten times that on a tenth of a CPU, during which nobody else is served. :func:`install` encodes responses directly
  with the C encoder; only values ``json`` cannot encode itself (dates, pydantic models, sets, ...) go through
  ``jsonable_encoder``, so the output is the same.
* **Garbage collection.** The objects loaded at start-up (modules, routes, Sol's index) live as long as the process;
  :func:`freeze_after_startup` takes them out of the collector's view so full collections stop walking them. The
  collection thresholds stay at Python's defaults: a higher first-generation threshold saved CPU when building large
  results, but kept request objects (and the response bodies they reference) alive longer, ~15 MB more at peak in the
  benchmark, and on 512 MB memory is the scarcer of the two. ``GC_THRESHOLD`` changes them where memory is plentiful.
* **Threads.** ``asyncio.to_thread`` and Motor size their thread pools from the host's CPU count, not the instance's
  share, so a container on a large host can start hundreds of threads, each with its own memory arena.
  :func:`tune_runtime` caps them (``THREAD_WORKERS``; ``MOTOR_MAX_WORKERS`` in database.py).
* **Heavy work.** Exports and generated files are built whole in memory. :func:`heavy_slot` lets at most
  ``HEAVY_CONCURRENCY`` run at once; the rest wait their turn instead of stacking copies in memory.
* **Background jobs give way to people.** :class:`InFlight` tracks the requests being served, and
  :func:`yield_to_requests` (called from ``ops.breathe`` inside every long background loop: Radar runs and
  recomputes, CRM imports, links and weighting) pauses the job briefly while someone else is waiting for a page.
* **Responsiveness is measured.** :func:`lag_loop` samples how late the event loop runs (the time a request waits
  before it is even looked at); Ops > Health shows it next to memory.
"""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger("solix.perf")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


# --- JSON responses ---------------------------------------------------------------------------------------------

def _fallback(obj: Any) -> Any:
    """For the values ``json`` can't encode itself: the same conversion FastAPI applies (dates to ISO strings,
    pydantic models to dicts, sets to lists, enums to values, ...)."""
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(obj)


def dumps(content: Any) -> bytes:
    """``content`` as compact JSON bytes, as FastAPI's JSONResponse would send it after ``jsonable_encoder``."""
    try:
        return json.dumps(content, default=_fallback, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except TypeError:  # e.g. a dict keyed by dates, which only the full encoder converts
        return json.dumps(_fallback(content), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


_installed = False


def install() -> bool:
    """Skip FastAPI's per-value encoding for routes without a response_model, and let every JSONResponse encode
    with :func:`dumps`. Returns False (and changes nothing) if FastAPI's internals are not the ones this was written
    for, so an upgrade can never break responses, only lose the speed-up (tests/test_perf.py notices)."""
    global _installed
    if _installed:
        return True
    import inspect

    import fastapi.routing as routing
    from starlette.responses import JSONResponse

    original = routing.serialize_response
    params = set(inspect.signature(original).parameters)
    if not {"field", "response_content", "exclude_unset", "exclude_defaults", "exclude_none"} <= params:
        logger.warning("FastAPI's serialize_response changed; JSON fast path not installed")
        return False

    async def serialize_response(*, field=None, response_content=None, **kwargs):
        # No response_model: FastAPI would only run jsonable_encoder here. The response class encodes instead.
        if field is None:
            return response_content
        return await original(field=field, response_content=response_content, **kwargs)

    def render(self, content: Any) -> bytes:
        return dumps(content)

    routing.serialize_response = serialize_response
    JSONResponse.render = render
    _installed = True
    return True


# --- Runtime --------------------------------------------------------------------------------------------------

GC_THRESHOLD = tuple(int(x) for x in os.environ.get("GC_THRESHOLD", "").split(",") if x.strip())[:3]  # unset: Python's defaults
THREAD_WORKERS = max(2, _int("THREAD_WORKERS", 8))
HEAVY_CONCURRENCY = max(1, _int("HEAVY_CONCURRENCY", 2))


def tune_runtime() -> None:
    """A bounded thread pool for asyncio.to_thread and Starlette's sync work, and GC_THRESHOLD when it is set. Call
    from the running loop at start-up."""
    if len(GC_THRESHOLD) == 3 and GC_THRESHOLD[0] > 0:
        gc.set_threshold(*GC_THRESHOLD)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=THREAD_WORKERS, thread_name_prefix="markhub"))
    try:  # Starlette runs sync endpoints and file reads on anyio's pool: 40 threads by default
        import anyio.to_thread
        anyio.to_thread.current_default_thread_limiter().total_tokens = max(THREAD_WORKERS, 8)
    except Exception:  # noqa: BLE001 - an anyio without the limiter keeps its default
        pass


def freeze_after_startup() -> None:
    """Move everything loaded at start-up (modules, routes, the tool registry, Sol's index) out of the collector's
    view: it lives as long as the process, so walking it on every full collection is wasted CPU."""
    gc.collect()
    gc.freeze()


# --- Requests in flight, and background work that waits for them -------------------------------------------------

import contextvars  # noqa: E402

_active: set = set()
_request: contextvars.ContextVar = contextvars.ContextVar("markhub_request", default=None)
# Health checks and the keep-awake ping are not people waiting; a streamed chat answer spends its time waiting on
# the AI provider, not on this CPU, so it doesn't hold background work back either.
QUIET_PATHS = ("/api/", "/api/health")


def _quiet(path: str) -> bool:
    return path in QUIET_PATHS or path.endswith("/stream")


class InFlight:
    """Pure ASGI middleware (no extra task per request, unlike BaseHTTPMiddleware) tracking the requests being served."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS" or _quiet(scope.get("path") or ""):
            return await self.app(scope, receive, send)
        token = object()
        _active.add(token)
        reset = _request.set(token)
        try:
            await self.app(scope, receive, send)
        finally:
            _active.discard(token)
            _request.reset(reset)


def in_flight() -> int:
    return len(_active)


def others_waiting() -> int:
    """Requests being served other than the one this code runs for (a request that runs a long loop itself, such as
    an import started from the admin, must not wait for itself)."""
    mine = _request.get()
    return len(_active) - (1 if mine is not None and mine in _active else 0)


BACKGROUND_YIELD_SECONDS = float(os.environ.get("BACKGROUND_YIELD_SECONDS") or 0.25)


async def yield_to_requests(max_wait: float = BACKGROUND_YIELD_SECONDS) -> None:
    """Call between steps of a long background job. While other requests are being served it waits (up to
    ``max_wait``) so they get the CPU first; otherwise it only lets the loop run other ready work. The job always
    goes on, just behind the people using the app."""
    deadline = time.monotonic() + max_wait
    await asyncio.sleep(0)
    while others_waiting() > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


# --- Heavy work ------------------------------------------------------------------------------------------------

_heavy: asyncio.Semaphore | None = None
_heavy_waiting = 0


def _gate() -> asyncio.Semaphore:
    global _heavy
    if _heavy is None:
        _heavy = asyncio.Semaphore(HEAVY_CONCURRENCY)
    return _heavy


async def heavy_slot():
    """FastAPI dependency for a request that builds a large file or report in memory: at most HEAVY_CONCURRENCY run
    at once and the rest queue, so five people exporting together cost two exports' memory, not five."""
    global _heavy_waiting
    gate = _gate()
    _heavy_waiting += 1
    try:
        await gate.acquire()
    finally:
        _heavy_waiting -= 1
    try:
        yield
    finally:
        gate.release()


# --- Event loop lag ----------------------------------------------------------------------------------------------

LAG_EVERY = 1.0
_lag: deque = deque(maxlen=300)  # five minutes of one-second samples (ms)


async def lag_loop() -> None:
    """How late the loop wakes from a one-second sleep: the wait any request has before it is looked at."""
    while True:
        t = time.monotonic()
        await asyncio.sleep(LAG_EVERY)
        _lag.append(max(0.0, (time.monotonic() - t - LAG_EVERY) * 1000))


def stats() -> dict:
    """Ops > Health: event loop lag over the last five minutes, requests and heavy jobs right now."""
    samples = sorted(_lag)
    pick = (lambda q: round(samples[min(len(samples) - 1, int(q * len(samples)))], 1)) if samples else (lambda q: None)
    return {"lag_ms_p50": pick(0.5), "lag_ms_p95": pick(0.95), "lag_ms_max": round(samples[-1], 1) if samples else None,
            "samples": len(samples), "in_flight": len(_active), "heavy_running": HEAVY_CONCURRENCY - _gate()._value,
            "heavy_waiting": _heavy_waiting, "heavy_limit": HEAVY_CONCURRENCY, "thread_workers": THREAD_WORKERS,
            "gc_threshold": list(gc.get_threshold()), "gc_frozen": gc.get_freeze_count()}
