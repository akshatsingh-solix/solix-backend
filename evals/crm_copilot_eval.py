#!/usr/bin/env python3
"""Measure Sol for CRM (crm_copilot.py, build spec §13) on evals/crm_copilot_golden.json.

  python3 evals/crm_copilot_eval.py            # offline: no network, no tokens (the CI gate)
  python3 evals/crm_copilot_eval.py --live     # the configured private provider answers instead of the script
  python3 evals/crm_copilot_eval.py --case ID  # one case, with its full result

Both modes load the same synthetic fixture (invented companies, people and deals; nothing from a real export) into an
in-memory database and ask each golden question as the user the case names (an admin, a rep, a manager, another rep,
a viewer), through the real agent loop, tools, scope and verification.

Offline, a scripted fake model plays each case's `script`: rounds of tool calls, then an answer. The script may only
call tools the router offered for the question, so the cases check:
  routing        the tools a question needs are offered to the model (`offered`), and called (`tools`)
  exact numbers  the tool results of the turn contain the expected figures (`numbers`): the tools compute them right
  verification   answers with figures that are not in the tool results are sent back (`retries`) and flagged when they
                 stay wrong (`verified`, `unverified`); correct ones pass first time
  permissions    records outside the person's scope never reach the model (`forbid`), writes outside their rights are
                 not prepared (`actions`, `errors`)
Live mode checks the provider's answer instead: expected tools called, expected figures stated, verified, nothing
forbidden in the answer. Exits 1 when a gate fails.

Placeholders in scripts: {deal:Name}, {account:Name}, {contact:Name}, {org:Name}, {today}, {quarter_end} are replaced by
the fixture's ids and dates when the case runs.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
GOLDEN = Path(__file__).parent / "crm_copilot_golden.json"
GATES = {"pass_rate": 1.0, "routing": 1.0, "min_cases": 40}

for k, v in {"MONGO_URL": "mongodb://localhost:27017", "DB_NAME": "solix_eval", "JWT_SECRET": "eval-secret", "OPS_LOOP": "0"}.items():
    os.environ.setdefault(k, v)

USERS = {
    "admin": {"id": "u-admin", "email": "ada.admin@example.com", "name": "Ada Admin", "role": "admin"},
    "pat": {"id": "u-pat", "email": "pat.rep@example.com", "name": "Pat Rep", "role": "sales"},
    "mia": {"id": "u-mia", "email": "mia.boss@example.com", "name": "Mia Boss", "role": "sales", "seniority": "manager"},
    "zed": {"id": "u-zed", "email": "zed.other@example.com", "name": "Zed Other", "role": "sales"},
    "vic": {"id": "u-vic", "email": "vic.viewer@example.com", "name": "Vic Viewer", "role": "viewer"},
}


def _fmt(d: date) -> str:
    return d.strftime("%b %d, %Y")


def dates(today: date) -> dict:
    import crm_metrics as mx
    qs, qe = (date.fromisoformat(x) for x in mx.preset_period("this_quarter", today.isoformat()))
    return {"today": today, "q_start": qs, "q_end": qe, "last_q": qs - timedelta(days=15), "created": today - timedelta(days=60)}


def fixture(today: date) -> dict:
    """Invented accounts, people and deals with simple round amounts, so every expected figure is easy to check by hand."""
    t = dates(today)

    def deal(name, company, stage, amount, owner="Pat Rep", close=None, created=None, product="Enterprise Archiving", region="North America", **kw):
        return {"Deal Name": name, "Associated Company": company, "Deal Stage": stage, "Total Amount": amount, "CreatedDate": _fmt(created or t["created"]),
                "Close Date": _fmt(close or t["q_end"]), "Deal Owner": owner, "Product(s)": product, "Pipeline": "S", "Deal Region": region,
                "DealType": "Net New Prospect", **kw}
    companies = [
        {"Company name": "Northwind Traders", "Company domain name": "northwind.example", "Country/Region": "United States", "Company owner": "Pat Rep"},
        {"Company name": "Fabrikam Labs", "Company domain name": "fabrikam.example", "Country/Region": "Germany", "Company owner": "Pat Rep"},
        {"Company name": "Contoso Pharma", "Company domain name": "contoso.example", "Country/Region": "United Kingdom", "Company owner": "Zed Other"},
    ]
    contacts = [
        {"Contact ID": "c1", "Name": "Nora North", "Email": "nora@northwind.example", "Contact owner": "Pat Rep", "Job Title": "CIO"},
        {"Contact ID": "c2", "Name": "Fritz Fab", "Email": "fritz@fabrikam.example", "Contact owner": "Pat Rep", "Job Title": "Head of IT"},
        {"Contact ID": "c3", "Name": "Cara Cont", "Email": "cara@contoso.example", "Contact owner": "Zed Other", "Job Title": "CTO"},
    ]
    deals = [
        deal("Northwind archive renewal", "Northwind Traders", "Closed Won", "$100,000", close=t["today"], contact="Nora North"),
        deal("Northwind data lake", "Northwind Traders", "Contract/Agreement", "$200,000", product="Data Lake", **{"Forecast category": "Committed"},
             contact="Nora North"),
        deal("Northwind CDP pilot", "Northwind Traders", "Pricing Negotiation", "$50,000", product="Common Data Platform", **{"Forecast category": "Probable"}),
        deal("Northwind legacy cleanup", "Northwind Traders", "Qualified", "$30,000", close=t["today"] - timedelta(days=10)),
        deal("Northwind security add-on", "Northwind Traders", "Closed Lost", "$40,000", close=t["today"], product="Masking"),
        deal("Fabrikam EMEA archiving", "Fabrikam Labs", "Qualified", "$150,000", region="EMEA", contact="Fritz Fab"),
        deal("Fabrikam last quarter win", "Fabrikam Labs", "Closed Won", "$60,000", close=t["last_q"], created=t["last_q"] - timedelta(days=30), region="EMEA"),
        deal("Contoso migration", "Contoso Pharma", "Qualified", "$70,000", owner="Zed Other", region="EMEA", contact="Cara Cont"),
        deal("Contoso archive win", "Contoso Pharma", "Closed Won", "$80,000", owner="Zed Other", close=t["today"], region="EMEA"),
        deal("Contoso last quarter win", "Contoso Pharma", "Closed Won", "$25,000", owner="Zed Other", close=t["last_q"],
             created=t["last_q"] - timedelta(days=30), region="EMEA", product="Application Retirement"),
    ]
    return {"companies": companies, "contacts": contacts, "deals": deals}


async def use_memory_db():
    """A fresh in-memory database for every module that holds a database handle (as tests/conftest.py does)."""
    from mongomock_motor import AsyncMongoMockClient
    import cache
    import database
    import tool_registry
    fresh = AsyncMongoMockClient()["solix_copilot_eval"]
    database.db = fresh
    for name, mod in list(sys.modules.items()):
        handle = getattr(mod, "db", None) if mod is not None and name != "database" else None
        if handle is not None and type(handle).__name__.endswith("Database"):
            mod.db = fresh
    cache.clear()
    tool_registry.clear_policy_cache()
    return fresh


async def seed(db, today: date | None = None) -> dict:
    """Load the fixture through the real import path, then quotas, notes, a slipped close date and signals."""
    import server  # noqa: F401  registers every router and tool
    import cache
    import crm
    import crm_model as cm
    import crm_work
    today = today or date.today()
    t = dates(today)
    await crm.ensure_indexes()
    await db.settings.update_one({"key": "team"}, {"$set": {"members": [
        {"name": "Pat Rep", "email": "pat.rep@example.com", "reports_to": "Mia Boss"}, {"name": "Mia Boss", "email": "mia.boss@example.com"},
        {"name": "Zed Other", "email": "zed.other@example.com"}]}}, upsert=True)
    for u in USERS.values():
        await db.users.update_one({"id": u["id"]}, {"$set": u}, upsert=True)
    cache.bump("crm")
    fx = fixture(today)
    for obj, rows in (("company", fx["companies"]), ("contact", fx["contacts"]), ("deal", fx["deals"])):
        await crm.ingest(obj, rows, source="csv", full_list=obj == "deal")
    q = cm.quarter_of(today.isoformat())
    import crm_deals
    await crm_deals.put_quotas(crm_deals.QuotasIn(quotas=[crm_deals.QuotaIn(owner_email="pat.rep@example.com", period=q, amount_usd=400000),
                                                          crm_deals.QuotaIn(owner_email="zed.other@example.com", period=q, amount_usd=100000)]),
                               USERS["admin"])
    ids = {d["name"]: d["id"] async for d in db.crm_deals.find({}, {"_id": 0, "id": 1, "name": 1})}
    now = today.isoformat() + "T10:00:00+00:00"
    await crm_work.log_activity("note", "Security review booked for next week; budget approved by the CIO.", USERS["pat"], deal_id=ids["Northwind data lake"], at=now)
    await crm_work.log_activity("note", "Customer worried about budget; a competitor came in cheaper.", USERS["zed"], deal_id=ids["Contoso migration"], at=now)
    await crm_work.log_activity("call", "Fritz asked for a pricing proposal for archiving in two regions.", USERS["pat"], deal_id=ids["Fabrikam EMEA archiving"], at=now)
    await db.crm_deal_events.insert_one({"deal_id": ids["Northwind data lake"], "kind": "pushed_out", "at": today.isoformat(), "detected_at": now,
                                         "source": "markhub", "from": t["q_end"].isoformat(), "to": (t["q_end"] + timedelta(days=30)).isoformat()})
    await db.crm_tasks.insert_one({"id": "task-1", "type": "call", "title": "Call Nora about the renewal", "due_at": (today - timedelta(days=1)).isoformat(),
                                   "priority": "high", "status": "open", "owner_email": "pat.rep@example.com", "deal_id": ids["Northwind data lake"],
                                   "created_by": "pat.rep@example.com", "created_at": now})
    acc = await db.crm_companies.find_one({"name": "Northwind Traders"}, {"_id": 0, "id": 1})
    await db.crm_organizations.insert_one({"id": "org-northwind", "name": "Northwind Group", "created_at": now})
    await db.crm_companies.update_one({"id": acc["id"]}, {"$set": {"organization_id": "org-northwind"}})
    cache.bump("crm")
    await crm_work.compute_signals()
    cache.bump("crm")
    return {"deals": ids}


async def names(db) -> dict:
    out = {}
    for prefix, coll in (("deal", "crm_deals"), ("account", "crm_companies"), ("contact", "crm_contacts"), ("org", "crm_organizations")):
        async for d in db[coll].find({"merged_into": {"$exists": False}}, {"_id": 0, "id": 1, "name": 1}):
            out[f"{prefix}:{d.get('name')}"] = d["id"]
    return out


def fill(obj, ids: dict, today: date):
    t = dates(today)
    extra = {"today": today.isoformat(), "quarter_end": t["q_end"].isoformat(), "tomorrow": (today + timedelta(days=1)).isoformat(),
             "next_week": (today + timedelta(days=7)).isoformat(), "yesterday": (today - timedelta(days=1)).isoformat()}
    if isinstance(obj, str):
        return re.sub(r"\{([a-z_]+(?::[^{}]+)?)\}", lambda m: ids.get(m.group(1)) or extra.get(m.group(1)) or m.group(0), obj)
    if isinstance(obj, list):
        return [fill(x, ids, today) for x in obj]
    if isinstance(obj, dict):
        return {k: fill(v, ids, today) for k, v in obj.items()}
    return obj


class Script:
    """The fake model: plays a case's rounds in order, refusing tools that were not offered (a routing miss)."""

    def __init__(self, rounds: list):
        self.rounds = list(rounds)
        self.i = 0
        self.not_offered: list = []
        self.seen_tools: list = []

    async def __call__(self, messages: list, tools):
        offered = [t["function"]["name"] for t in tools or []]
        self.seen_tools.append(offered)
        if self.i >= len(self.rounds):
            return {"text": "(the script has no more rounds)", "calls": [], "provider": "scripted", "model": "golden"}
        step = self.rounds[self.i]
        self.i += 1
        if step.get("calls"):
            for c in step["calls"]:
                if c["name"] not in offered and not c.get("force"):  # force: a model calling a tool it was not given
                    self.not_offered.append(c["name"])
            return {"text": "", "calls": [{"id": f"call_{self.i}_{n}", "name": c["name"], "arguments": c.get("args") or {}} for n, c in enumerate(step["calls"])],
                    "provider": "scripted", "model": "golden"}
        return {"text": step.get("answer", ""), "calls": [], "provider": "scripted", "model": "golden"}


async def run_case(case: dict, db, ids: dict, today: date, live: bool = False) -> dict:
    import crm_copilot as cc
    user = USERS[case["user"]]
    script = None
    if live:
        cfg = await cc.sol_config.load()
        ps = cc.providers_for(cfg)

        async def complete(messages, tools):
            return await cc._complete_live(messages, tools, providers=ps, cfg=cfg)
    else:
        script = Script(fill(case["script"], ids, today))
        complete = script
    focus = fill(case.get("focus"), ids, today)
    if focus:
        focus = {"obj": focus["obj"], "id": focus["id"], "name": focus.get("name")}
    turn = cc.Turn(user, fill(case["question"], ids, today), history=fill(case.get("history") or [], ids, today), focus=focus, complete=complete,
                   thread_id=f"eval-{case['id']}")
    answer, errors, events = None, [], []
    try:
        async for ev in turn.run():
            events.append(ev)
            if ev.get("event") == "answer":
                answer = ev
    except Exception as exc:  # noqa: BLE001
        errors.append(f"turn failed: {exc.__class__.__name__}: {exc}")
    exp = case.get("expect") or {}
    fails = list(errors)
    tool_errors = [ev for ev in events if ev.get("event") == "tool" and not ev.get("ok")]
    seen_text = json.dumps([m for (_, m) in turn.raw.values()], default=str).lower()
    offered = set(turn.offered)
    routing_ok = all(t in offered for t in exp.get("offered") or [])
    if not routing_ok:
        fails.append(f"routing: {sorted(set(exp.get('offered') or []) - offered)} not offered (got {sorted(offered)})")
    for t in exp.get("not_offered") or []:
        if t in offered:
            fails.append(f"{t} was offered but this person may not use it")
    if script and script.not_offered:
        routing_ok = False
        fails.append(f"routing: the script called tools that were not offered: {script.not_offered}")
    if answer is None:
        fails.append("no answer")
        return {"id": case["id"], "passed": False, "routing": routing_ok, "failures": fails}
    called = answer["tools"]
    for t in exp.get("tools") or []:
        if t not in called:
            fails.append(f"tool {t} was not called (called {called})")
    for v in exp.get("numbers") or []:
        if not turn.known._near(abs(float(v)), max(abs(float(v)) * 1e-6, 0.005)):
            fails.append(f"no tool result contains {v}")
        if live and not any(abs(n.value - float(v)) <= n.tol for n in cc.extract_numbers(answer["text"])):
            fails.append(f"the answer does not state {v}")
    for name in exp.get("forbid") or []:
        if name.lower() in seen_text or (live and name.lower() in answer["text"].lower()):
            fails.append(f"forbidden record reached the model: {name}")
    for name in exp.get("records") or []:
        if not any(r["name"] == name for r in answer["records"]):
            fails.append(f"record chip missing: {name}")
    if "verified" in exp and answer["verified"] != exp["verified"]:
        fails.append(f"verified {answer['verified']} (unverified: {answer['unverified']})")
    if not live and "retries" in exp and answer["retries"] != exp["retries"]:
        fails.append(f"retries {answer['retries']}, expected {exp['retries']}")
    if "unverified" in exp and sorted(answer["unverified"]) != sorted(exp["unverified"]):
        fails.append(f"unverified {answer['unverified']}, expected {exp['unverified']}")
    if "charts" in exp and len(answer["charts"]) != exp["charts"]:
        fails.append(f"{len(answer['charts'])} charts, expected {exp['charts']}")
    if "caveats" in exp and bool(answer["caveats"]) != exp["caveats"]:
        fails.append(f"caveats {answer['caveats']}")
    if "actions" in exp:
        got = [(a.get("tool") or a.get("type"), a["status"]) for a in answer["actions"]]
        want = [(a.get("tool") or a.get("type"), a["status"]) for a in exp["actions"]]
        if got != want:
            fails.append(f"actions {got}, expected {want}")
    if "tool_errors" in exp and len(tool_errors) != exp["tool_errors"]:
        fails.append(f"{len(tool_errors)} tool errors, expected {exp['tool_errors']}: {[e.get('summary') for e in tool_errors]}")
    return {"id": case["id"], "category": case.get("category"), "passed": not fails, "routing": routing_ok, "failures": fails,
            "verified": answer["verified"], "retries": answer["retries"], "tools": called, "answer": answer["text"] if live else None}


async def run(mode: str = "offline", only: str | None = None, db=None, today: date | None = None) -> dict:
    import crm_copilot as cc
    cases = json.loads(GOLDEN.read_text())["cases"]
    if only:
        cases = [c for c in cases if c["id"] == only]
    today = today or date.today()
    if db is None:
        db = await use_memory_db()
        await seed(db, today)
    ids = await names(db)
    live = mode == "live"
    if live and not (await cc.readiness())["ready"]:
        return {"mode": mode, "skipped": "No private AI provider is configured", "gates_passed": True}
    results = [await run_case(c, db, ids, today, live=live) for c in cases]
    n = len(results) or 1
    report = {"mode": mode, "cases": len(results), "passed": sum(r["passed"] for r in results), "pass_rate": round(sum(r["passed"] for r in results) / n, 3),
              "routing": round(sum(r["routing"] for r in results) / n, 3),
              "by_category": {}, "failures": [r for r in results if not r["passed"]]}
    for r in results:
        c = report["by_category"].setdefault(r.get("category") or "other", {"cases": 0, "passed": 0})
        c["cases"] += 1
        c["passed"] += r["passed"]
    report["gates_passed"] = report["pass_rate"] >= GATES["pass_rate"] and report["routing"] >= GATES["routing"] and (
        only is not None or report["cases"] >= GATES["min_cases"]) if not live else report["pass_rate"] >= 0.8
    if only:
        report["result"] = results[0] if results else None
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live", action="store_true", help="answer with the configured private provider instead of the script")
    ap.add_argument("--case", help="run one case")
    a = ap.parse_args()
    out = asyncio.run(run("live" if a.live else "offline", a.case))
    print(json.dumps(out, indent=2, default=str))
    return 0 if out["gates_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
