"""perf.py: JSON responses encoded once with identical output, exports gated, background work giving way to requests."""
import asyncio
import enum
import json
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import Depends, FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from pydantic import BaseModel

import perf

assert perf.install(), "FastAPI internals changed: the JSON fast path is off (see perf.install)"


class Colour(enum.Enum):
    red = "red"


class Item(BaseModel):
    name: str
    at: datetime
    secret: str = "x"


class Public(BaseModel):
    name: str


def _payload():
    return {"when": datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc), "day": date(2026, 1, 2), "tags": {"a"}, "colour": Colour.red,
            "id": uuid.UUID(int=7), "price": Decimal("1.5"), "model": Item(name="n", at=datetime(2026, 1, 1)), "tuple": (1, 2),
            "nested": [{"x": None, "y": [1.5, True, "é"]}], 3: "int key"}


def _app():
    app = FastAPI()

    @app.get("/plain")
    async def plain():
        return _payload()

    @app.get("/model", response_model=Public)
    async def model():
        return Item(name="n", at=datetime(2026, 1, 1))

    @app.get("/date-keys")
    async def date_keys():
        return {date(2026, 1, 1): 1}

    @app.get("/export", dependencies=[Depends(perf.heavy_slot)])
    async def export():
        await asyncio.sleep(0.05)
        return {"ok": True}
    return app


def test_output_matches_fastapi_default_encoding():
    body = TestClient(_app()).get("/plain").json()
    assert body == json.loads(json.dumps(jsonable_encoder(_payload())))


def test_response_model_still_filters_fields():
    assert TestClient(_app()).get("/model").json() == {"name": "n"}


def test_keys_json_cannot_encode_fall_back_to_the_full_encoder():
    assert TestClient(_app()).get("/date-keys").json() == {"2026-01-01": 1}


def test_fast_path_is_several_times_cheaper_for_a_large_list():
    rows = [{**{f"f{i}": f"value {i}" for i in range(30)}, "n": n, "tags": ["a", "b"], "nested": {"x": [1, 2, 3]}} for n in range(3000)]
    t = time.perf_counter()
    json.dumps(jsonable_encoder(rows))
    slow = time.perf_counter() - t
    t = time.perf_counter()
    perf.dumps(rows)
    fast = time.perf_counter() - t
    assert fast * 3 < slow, (fast, slow)


def test_heavy_requests_run_a_few_at_a_time():
    app = _app()
    seen = []

    async def go():
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def one():
                r = await c.get("/export")
                seen.append(perf.stats()["heavy_running"])
                return r.status_code
            return await asyncio.gather(*[one() for _ in range(6)])
    t = time.perf_counter()
    codes = asyncio.run(go())
    took = time.perf_counter() - t
    assert codes == [200] * 6
    assert took >= 0.05 * 6 / perf.HEAVY_CONCURRENCY * 0.9  # queued, HEAVY_CONCURRENCY at a time
    assert max(seen) <= perf.HEAVY_CONCURRENCY


def test_a_request_never_waits_for_itself_but_background_work_waits_for_it():
    async def go():
        token = object()
        perf._active.add(token)
        reset = perf._request.set(token)
        try:
            mine = perf.others_waiting()  # inside the request: only itself is in flight
        finally:
            perf._request.reset(reset)
        try:
            other = perf.others_waiting()  # a background job while that request is served
            t = time.monotonic()
            await perf.yield_to_requests(max_wait=0.1)
            waited = time.monotonic() - t
        finally:
            perf._active.discard(token)
        t = time.monotonic()
        await perf.yield_to_requests(max_wait=0.1)  # nobody waiting: no pause
        return mine, other, waited, time.monotonic() - t
    mine, other, waited, idle = asyncio.run(go())
    assert (mine, other) == (0, 1)
    assert waited >= 0.09 and idle < 0.02


def test_in_flight_middleware_counts_requests_and_ignores_health_checks():
    app = FastAPI()
    counts = {}

    @app.get("/api/")
    async def root():
        counts["root"] = perf.in_flight()
        return {}

    @app.get("/api/work")
    async def work():
        counts["work"] = perf.in_flight()
        return {}
    app.add_middleware(perf.InFlight)
    c = TestClient(app)
    c.get("/api/")
    c.get("/api/work")
    assert counts == {"root": 0, "work": 1} and perf.in_flight() == 0
