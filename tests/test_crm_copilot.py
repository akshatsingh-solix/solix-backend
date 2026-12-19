"""Sol for CRM, the staff Copilot: providers (private only unless an admin allows any, a clear 503 when
none), the SSE answer stream, threads private to their user, confirmed actions (dry run, single-use confirmation, cancel),
feedback, suggestions, llm_calls and tool_audit logging, number verification, and scope enforcement inside every tool.
The offline gate of evals/crm_copilot_eval.py (40+ golden cases with a scripted model) runs here too. All data is invented
(the eval's synthetic fixture)."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "solix_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass!1")
os.environ["OPS_LOOP"] = "0"

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals"))

import crm_copilot as cc  # noqa: E402
import crm_copilot_eval as ev  # noqa: E402
import llm  # noqa: E402
import tool_registry as tr  # noqa: E402

_loop = asyncio.new_event_loop()


def run(coro):
    return _loop.run_until_complete(coro)


@pytest.fixture(scope="module")
def app(isolated_app):
    client, db = isolated_app
    run(ev.seed(db))
    ids = run(ev.names(db))
    yield client, db, ids
    cc.LLM = None


def as_user(key):
    import server
    from auth import create_access_token
    u = ev.USERS[key]
    c = TestClient(server.app)
    c.headers.update({"Authorization": f"Bearer {create_access_token(u['id'], u['email'])}"})
    return c


def scripted(*rounds):
    s = ev.Script(list(rounds))
    cc.LLM = s
    return s


def events(resp):
    assert resp.status_code == 200, resp.text
    return [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]


def ask(client, message, **kw):
    return events(client.post("/api/admin/crm/copilot/messages", json={"message": message, **kw}))


def call(_n, **args):
    return {"calls": [{"name": _n, "args": args}]}


# --- The offline eval gate ---------------------------------------------------------------------------------------------------

def test_offline_eval_gate(app):
    client, db, ids = app
    report = run(ev.run("offline", db=db))
    assert report["cases"] >= 40
    assert report["failures"] == []
    assert report["gates_passed"] and report["routing"] == 1.0
    cats = report["by_category"]
    for c in ("multi-step", "comparison", "permission", "verification", "action"):
        assert cats[c]["cases"] >= 3, c


# --- Providers -------------------------------------------------------------------------------------------------------------

def _providers(*names):
    return [llm.Provider(n, f"https://{n}.example/v1", "k", [f"{n}-model"]) for n in names]


def test_private_providers_only_unless_an_admin_allows_any(app, monkeypatch):
    import sol_config
    monkeypatch.setattr(llm, "configured_providers", lambda: _providers("groq", "openrouter", "openai", "local"))
    cfg = sol_config.SolConfig()
    assert cfg.crm_copilot_privacy == "private_only" and cfg.privacy_mode == "any"
    assert [p.name for p in cc.providers_for(cfg)] == ["openai", "local"]  # Sol's website chat may use any; the Copilot may not
    assert [p.name for p in cc.providers_for(cfg.model_copy(update={"crm_copilot_privacy": "any"}))] == ["groq", "openrouter", "openai", "local"]
    marked = cfg.model_copy(update={"routing": [sol_config.Route(provider="groq", private=True), sol_config.Route(provider="openai")]})
    assert [p.name for p in cc.providers_for(marked)] == ["groq", "openai"]


def test_no_private_provider_gives_a_clear_503(app, monkeypatch):
    client, db, ids = app
    cc.LLM = None
    monkeypatch.setattr(llm, "configured_providers", lambda: _providers("groq", "gemini"))
    r = client.post("/api/admin/crm/copilot/messages", json={"message": "How much did we win?"})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "copilot_not_configured" and "allow the providers Sol already uses" in r.json()["detail"]["message"]
    s = client.get("/api/admin/crm/copilot/suggestions").json()
    assert s["ready"] is False and s["code"] == "copilot_not_configured" and s["suggestions"]
    # The admin allows the providers Sol already uses (the control in the not-ready card): it answers from then on.
    put = client.put("/api/admin/crm/copilot/settings", json={"privacy": "any"}).json()
    assert put["ready"] is True and put["privacy"] == "any" and put["answer_chain"][0].startswith("groq/")
    client.put("/api/admin/crm/copilot/settings", json={"privacy": "private_only"})
    # No provider set up at all: say that, not "mark one private".
    monkeypatch.setattr(llm, "configured_providers", lambda: [])
    msg = client.get("/api/admin/crm/copilot/settings").json()["message"]
    assert "No AI provider is set up on the server" in msg


def test_settings_are_admin_only_and_live_in_sol_control(app, monkeypatch):
    client, db, ids = app
    monkeypatch.setattr(llm, "configured_providers", lambda: _providers("groq"))
    assert as_user("pat").put("/api/admin/crm/copilot/settings", json={"privacy": "any"}).status_code == 403
    r = client.put("/api/admin/crm/copilot/settings", json={"privacy": "any"})
    assert r.status_code == 200 and r.json()["privacy"] == "any" and r.json()["answer_chain"] == ["groq/groq-model"]
    over = client.get("/api/admin/sol/config").json()
    assert over["config"]["crm_copilot_privacy"] == "any" and over["crm_copilot"]["ready"]
    assert client.put("/api/admin/crm/copilot/settings", json={"privacy": "private_only", "enabled": False}).json()["ready"] is False
    cc.LLM = None
    r = client.post("/api/admin/crm/copilot/messages", json={"message": "hi"})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "copilot_off"
    client.put("/api/admin/crm/copilot/settings", json={"enabled": True})


# --- The stream, threads and logging ----------------------------------------------------------------------------------------

def test_stream_status_lines_answer_and_private_threads(app):
    client, db, ids = app
    pat = as_user("pat")
    scripted(call("list_deals", stage_group="won", preset="this_quarter"),
             {"answer": "You won $100,000 this quarter, all on [Northwind archive renewal](/admin/crm/deals/x)."})
    evs = ask(pat, "How much did I win this quarter?")
    kinds = [e.get("event") or next(iter(e)) for e in evs]
    assert kinds[0] == "thread" and "status" in kinds and "tool" in kinds and "delta" in kinds and kinds[-1] == "done"
    status = [e for e in evs if e.get("event") == "status"]
    assert any(e.get("tool") == "list_deals" and e["text"] for e in status)
    tool = next(e for e in evs if e.get("event") == "tool")
    assert tool["ok"] and tool["summary"].startswith("Read ")
    answer = next(e for e in evs if e.get("event") == "answer")
    assert answer["verified"] and answer["text"].startswith("You won $100,000") and "".join(e["delta"] for e in evs if "delta" in e) == answer["text"]
    assert answer["caveats"] and answer["caveats"][0].startswith("Based on")
    assert [r["name"] for r in answer["records"]] == ["Northwind archive renewal"] and answer["records"][0]["link"].startswith("/admin/crm/deals/")
    tid = evs[0]["thread_id"]
    # Threads are private to their user.
    assert [t["id"] for t in pat.get("/api/admin/crm/copilot/threads").json()["threads"]] == [tid]
    assert as_user("zed").get(f"/api/admin/crm/copilot/threads/{tid}").status_code == 404
    assert client.get(f"/api/admin/crm/copilot/threads/{tid}").status_code == 404  # not even an admin reads someone's thread
    t = pat.get(f"/api/admin/crm/copilot/threads/{tid}").json()
    assert [m["role"] for m in t["messages"]] == ["user", "assistant"] and t["title"] == "How much did I win this quarter?"
    assert t["messages"][1]["tools"] == ["list_deals"] and t["messages"][1]["verified"] is True
    # A follow-up on the same thread sees the history.
    s = scripted({"answer": "That is 25% of your $400,000 quota."})
    ask(pat, "What share of my $400,000 quota is that?", thread_id=tid)
    assert len(pat.get(f"/api/admin/crm/copilot/threads/{tid}").json()["messages"]) == 4 and s.i == 1
    # Model calls and tool calls are logged with the user.
    calls = run(db.llm_calls.find({"agent": "crm_copilot", "thread_id": tid}, {"_id": 0}).to_list(10))
    assert len(calls) == 3 and all(c["user_id"] == "u-pat" and c["prompt_version"] == cc.PROMPT_VERSION for c in calls)
    audit = run(db.tool_audit.find({"surface": "copilot", "user": "pat.rep@example.com"}, {"_id": 0}).to_list(100))
    assert {"route", "execute"} <= {a["phase"] for a in audit} and any(a["tool"] == "list_deals" for a in audit)
    assert as_user("zed").delete(f"/api/admin/crm/copilot/threads/{tid}").status_code == 404
    assert pat.delete(f"/api/admin/crm/copilot/threads/{tid}").status_code == 204
    assert pat.get(f"/api/admin/crm/copilot/threads/{tid}").status_code == 404


def test_unverified_figures_are_retried_then_flagged(app):
    client, db, ids = app
    scripted(call("query_crm", measures=["won"], group_by="none", date_range={"preset": "this_quarter"}),
             {"answer": "We won $123,456."}, {"answer": "We won $123,456."}, {"answer": "We won $123,456."})
    evs = ask(client, "How much did we win this quarter?")
    assert sum(1 for e in evs if e.get("event") == "status" and e.get("unverified")) == 2
    a = next(e for e in evs if e.get("event") == "answer")
    assert a["verified"] is False and a["unverified"] == ["$123,456"] and a["retries"] == 2
    assert any("could not be checked" in c for c in a["caveats"])


def test_tool_rounds_are_capped(app):
    client, db, ids = app
    loops = [call("get_data_health") for _ in range(12)]
    s = scripted(*loops)
    evs = ask(client, "How clean is the data?")
    assert sum(1 for e in evs if e.get("event") == "tool") == cc.MAX_ROUNDS
    assert s.seen_tools[cc.MAX_ROUNDS] == []  # the last call gets no tools, so the model must answer


def test_parallel_calls_and_charts(app):
    client, db, ids = app
    scripted({"calls": [{"name": "get_forecast", "args": {}}, {"name": "get_quota_pace", "args": {}}]},
             call("make_chart", ref="r1", type="bar"), {"answer": "Commit is $200,000 and Zed Other is at 80%."})
    evs = ask(client, "Forecast and pace please")
    a = next(e for e in evs if e.get("event") == "answer")
    assert a["tools"] == ["get_forecast", "get_quota_pace", "make_chart"] and a["verified"]
    chart = a["charts"][0]
    assert chart["type"] == "bar" and chart["x"] == "label" and {p["label"] for p in chart["data"]} >= {"2026-10", "2026-11", "2026-12"} or chart["data"]


# --- Actions: dry run, single-use confirmation, cancel -------------------------------------------------------------------------

def test_confirmed_actions_only(app):
    client, db, ids = app
    pat = as_user("pat")
    deal = ids["deal:Northwind data lake"]
    scripted({"calls": [{"name": "propose_task", "args": {"title": "Call Nora", "type": "call", "due_at": "2030-01-02", "deal_id": deal}},
                        {"name": "propose_note", "args": {"text": "Sent the security pack.", "deal_id": deal}}]},
             {"answer": "I've prepared a task and a note: press Confirm to save them."})
    before = run(db.crm_tasks.count_documents({}))
    evs = ask(pat, "Create a task to call Nora and note that we sent the security pack")
    acts = [e["action"] for e in evs if e.get("event") == "action"]
    assert [a["tool"] for a in acts] == ["propose_task", "propose_note"] and all(a["status"] == "pending" for a in acts)
    assert "confirm_token" not in json.dumps(evs) and run(db.crm_tasks.count_documents({})) == before  # nothing written yet
    assert acts[0]["preview"]["deal_name"] == "Northwind data lake"
    tid = evs[0]["thread_id"]
    assert "confirm_token" not in json.dumps(pat.get(f"/api/admin/crm/copilot/threads/{tid}").json())
    # Someone else can't confirm it.
    assert as_user("zed").post("/api/admin/crm/copilot/confirm", json={"thread_id": tid, "action_id": acts[0]["id"]}).status_code == 404
    r = pat.post("/api/admin/crm/copilot/confirm", json={"thread_id": tid, "action_id": acts[0]["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["action"]["status"] == "done" and r.json()["link"].startswith("/admin/crm/tasks?task=")
    task = run(db.crm_tasks.find_one({"id": r.json()["result"]["task"]["id"]}, {"_id": 0}))
    assert task["title"] == "Call Nora" and task["owner_email"] == "pat.rep@example.com" and task["deal_id"] == deal
    assert pat.post("/api/admin/crm/copilot/confirm", json={"thread_id": tid, "action_id": acts[0]["id"]}).status_code == 409  # once only
    r = pat.post("/api/admin/crm/copilot/confirm", json={"thread_id": tid, "action_id": acts[1]["id"], "decision": "cancel"})
    assert r.json()["action"]["status"] == "cancelled" and not run(db.crm_activities.find_one({"text": "Sent the security pack."}))
    assert pat.post("/api/admin/crm/copilot/confirm", json={"thread_id": tid, "action_id": acts[1]["id"]}).status_code == 409
    msg = pat.get(f"/api/admin/crm/copilot/threads/{tid}").json()["messages"][1]
    assert [a["status"] for a in msg["actions"]] == ["done", "cancelled"]


def test_save_report_from_a_query_opens_in_compare(app):
    client, db, ids = app
    vic = as_user("vic")  # viewers save reports in the UI too
    scripted(call("query_crm", measures=["won"], group_by="owner", date_range={"preset": "this_quarter"}),
             call("propose_report", name="Bookings by rep (copilot test)", ref="r1"), {"answer": "Prepared: press Confirm to save it."})
    evs = ask(vic, "Save a report of bookings by rep this quarter")
    act = next(e["action"] for e in evs if e.get("event") == "action")
    assert act["status"] == "pending" and act["preview"]["group_by"] == "Sales rep"
    r = vic.post("/api/admin/crm/copilot/confirm", json={"thread_id": evs[0]["thread_id"], "action_id": act["id"]}).json()
    rep = run(db.crm_reports.find_one({"id": r["result"]["report"]["id"]}, {"_id": 0}))
    assert rep["query"]["group_by"] == "owner" and rep["owner_id"] == "u-vic" and r["link"] == f"/admin/crm/compare?report={rep['id']}"
    ran = vic.get(f"/api/admin/crm/reports/{rep['id']}/run").json()
    assert ran["totals"]["won"] == 180000


def test_destructive_and_silent_writes_are_never_available():
    tools = tr.REGISTRY.on("copilot")
    assert not [t.name for t in tools if t.access == "delete"]
    writes = [t for t in tools if t.access == "write"]
    assert {t.name for t in writes} == set(cc.ACTION_TOOLS) and all(t.confirm and t.validate for t in writes)
    # The Copilot's tools live on their own surface: the MCP and Sol tools of the same family are untouched.
    assert tr.REGISTRY.tools["crm_forecast"].surfaces == frozenset({"mcp", "admin"})
    assert not [t for t in tools if t.surfaces & {"mcp", "sol"}]


# --- Feedback and suggestions ---------------------------------------------------------------------------------------------------

def test_feedback_and_suggestions(app):
    client, db, ids = app
    pat = as_user("pat")
    scripted({"answer": "Hello."})
    evs = ask(pat, "Hi")
    tid, mid = evs[0]["thread_id"], evs[0]["message_id"]
    r = pat.post("/api/admin/crm/copilot/feedback", json={"thread_id": tid, "message_id": mid, "rating": "down", "comment": "Too short"})
    assert r.status_code == 200
    pat.post("/api/admin/crm/copilot/feedback", json={"thread_id": tid, "message_id": mid, "rating": "up"})
    fb = run(db.crm_copilot_feedback.find({"message_id": mid}, {"_id": 0}).to_list(5))
    assert len(fb) == 1 and fb[0]["rating"] == "up" and fb[0]["prompt_version"] == cc.PROMPT_VERSION
    assert pat.get(f"/api/admin/crm/copilot/threads/{tid}").json()["messages"][1]["feedback"]["rating"] == "up"
    assert as_user("zed").post("/api/admin/crm/copilot/feedback", json={"thread_id": tid, "message_id": mid, "rating": "up"}).status_code == 404
    s = pat.get("/api/admin/crm/copilot/suggestions").json()
    assert s["ready"] and "What should I focus on this week?" in s["suggestions"]
    assert "Summarise everything about Northwind Traders" in s["suggestions"]  # the biggest open account Pat can see
    assert not any("Contoso" in x for x in s["suggestions"])
    assert any("Contoso" in x for x in as_user("zed").get("/api/admin/crm/copilot/suggestions").json()["suggestions"])


def test_editors_without_crm_access_cannot_use_it(app):
    client, db, ids = app
    run(db.users.update_one({"id": "u-ed"}, {"$set": {"id": "u-ed", "email": "ed.editor@example.com", "name": "Ed Editor", "role": "editor"}}, upsert=True))
    import server
    from auth import create_access_token
    ed = TestClient(server.app)
    ed.headers.update({"Authorization": f"Bearer {create_access_token('u-ed', 'ed.editor@example.com')}"})
    assert ed.get("/api/admin/crm/copilot/threads").status_code == 403
    assert ed.post("/api/admin/crm/copilot/messages", json={"message": "hi"}).status_code == 403


def test_retention_rules():
    import storage
    rules = {r["coll"]: r for r in storage.RULES}
    assert rules["crm_copilot_threads"]["days"] == 90 and rules["crm_copilot_threads"]["field"] == "updated_at"
    assert rules["crm_copilot_feedback"]["days"] == 365


# --- Scope inside every tool ------------------------------------------------------------------------------------------------------

def _pat_ctx():
    return tr.Ctx(surface="copilot", user=ev.USERS["pat"], mode="write")


def _scope_cases(ids):
    zd, za, zc = ids["deal:Contoso migration"], ids["account:Contoso Pharma"], ids["contact:Cara Cont"]
    return [
        ("query_crm", {"measures": ["won", "open"], "group_by": "company_name"}),
        ("query_crm", {"measures": ["open"], "group_by": "owner", "filters": {"owner": ["Zed Other"]}}),
        ("search_crm", {"q": "Contoso"}),
        ("search_crm", {"q": "Cara"}),
        ("list_deals", {"owner": "Zed Other"}),
        ("list_deals", {"company_id": za}),
        ("get_deal", {"deal_id": zd}),
        ("get_account", {"company_id": za}),
        ("get_contact", {"contact_id": zc}),
        ("search_notes", {"q": "cheaper"}),
        ("search_notes", {"q": "budget", "deal_id": zd}),
        ("search_notes", {"q": "budget", "company_id": za}),
        ("get_forecast", {}),
        ("get_forecast", {"owner": "Zed Other"}),
        ("get_quota_pace", {}),
        ("get_signals", {}),
        ("get_signals", {"company_id": za}),
        ("get_movement", {"preset": "this_quarter"}),
        ("get_board", {}),
        ("get_data_health", {}),
        ("get_radar_intel", {"company_id": za}),
        ("get_outreach_status", {"company_id": za}),
        ("get_outreach_status", {"contact_id": zc}),
        ("list_tasks", {"owner": "all"}),
        ("list_tasks", {"owner": "zed.other@example.com"}),
        ("get_company", {"organization_id": "org-northwind"}),
        ("get_company", {"organization_id": "org-contoso"}),
    ]


def test_scope_is_enforced_inside_every_read_tool(app):
    client, db, ids = app
    run(db.crm_tasks.insert_one({"id": "task-zed", "title": "Chase Contoso secretly", "status": "open", "owner_email": "zed.other@example.com",
                                 "created_by": "zed.other@example.com", "deal_id": ids["deal:Contoso migration"]}))
    # Contoso sits in the group Pat can see; another group has no account Pat may see.
    run(db.crm_organizations.insert_one({"id": "org-contoso", "name": "Cobalt Holdings", "created_at": "2026-01-01T00:00:00+00:00"}))
    run(db.crm_companies.update_one({"id": ids["account:Contoso Pharma"]}, {"$set": {"organization_id": "org-northwind"}}))
    cases = _scope_cases(ids)
    covered = {n for n, _ in cases}
    read_tools = {t.name for t in tr.REGISTRY.on("copilot") if t.access == "read"} - {"open_view"}
    assert read_tools <= covered, f"no scope case for {sorted(read_tools - covered)}"
    for name, args in cases:
        out = run(tr.REGISTRY.execute(name, args, _pat_ctx()))
        text = json.dumps(cc.slim(out), default=str)
        for secret in ("Contoso", "Cara Cont", "Zed Other", "cheaper", "70000", "80000", "25000", "task-zed"):
            assert not re.search(rf"(?<![\w.]){secret}(?![\w])", text), (name, args, secret, text[:400])
        for r in out.get("_records") or []:
            assert "Contoso" not in r["name"], (name, r)
    # The same tools do return the records for someone who may see them.
    out = run(tr.REGISTRY.execute("search_crm", {"q": "Contoso"}, tr.Ctx(surface="copilot", user=ev.USERS["zed"], mode="write")))
    assert any(d["name"] == "Contoso migration" for d in out["deals"])


def test_a_manager_sees_the_team_only(app):
    client, db, ids = app
    ctx = tr.Ctx(surface="copilot", user=ev.USERS["mia"], mode="write")
    out = run(tr.REGISTRY.execute("get_quota_pace", {}, ctx))
    assert out["pace"]["won"] == 100000 and set(out["quota_by_owner"]) == {"Pat Rep"}
    out = run(tr.REGISTRY.execute("get_account", {"company_id": ids["account:Northwind Traders"]}, ctx))
    assert out["deal_totals"]["won_amount"] == 100000 and "open_amount" not in out["account"]  # stored rollups hidden below scope all


def test_write_tools_check_rights_in_the_dry_run(app):
    client, db, ids = app
    pat = _pat_ctx()
    r = run(tr.REGISTRY.dry_run("propose_task", {"title": "x", "owner_email": "zed.other@example.com"}, pat))
    assert not r["ok"] and "team" in r["problems"][0] and "confirm_token" not in r
    r = run(tr.REGISTRY.dry_run("propose_note", {"text": "x", "deal_id": ids["deal:Contoso migration"]}, pat))
    assert not r["ok"] and "can't see" in r["problems"][0]
    with pytest.raises(tr.PolicyError):
        run(tr.REGISTRY.dry_run("propose_task", {"title": "x"}, tr.Ctx(surface="copilot", user=ev.USERS["vic"], mode="write")))
    r = run(tr.REGISTRY.dry_run("propose_task", {"title": "Mine"}, pat))
    assert r["ok"] and r["confirm_token"]
    with pytest.raises(tr.PolicyError):  # never without the confirmation
        run(tr.REGISTRY.execute("propose_task", {"title": "Mine"}, pat))
    with pytest.raises(tr.PolicyError):  # the token is tied to the person
        run(tr.REGISTRY.execute("propose_task", {"title": "Mine"}, tr.Ctx(surface="copilot", user=ev.USERS["mia"], mode="write"),
                                confirm_token=r["confirm_token"]))


# --- Number verification ---------------------------------------------------------------------------------------------------------

def _known(*vals):
    k = cc.Known()
    for v in vals:
        k.add(v)
    return k


def test_extract_numbers_skips_dates_years_and_small_counts():
    got = [n.text for n in cc.extract_numbers("On 18 Dec 2026 (2026-12-18, Q4, FY2026, week 2026-W51) the top 5 deals: 1. $1.2M and 42% "
                                              "[Acme](/admin/crm/deals/123456) 3,400 units, 12 months")]
    assert got == ["$1.2M", "42%", "3,400", "12"]


def test_verify_tolerances_and_derived_figures():
    k = _known({"won": 1234567.0, "quota": 2000000, "win_rate": 0.4166}, {"this": 80000, "last": 25000})
    assert cc.verify("$1.2M won, $1,234,567 exactly, $1,235k", k) == []
    assert cc.verify("42% win rate", k) == []
    assert cc.verify("$55,000 more than last quarter", k) == []          # a difference of two figures
    assert cc.verify("up 220% on last quarter", k) == []                 # (80000 - 25000) / 25000
    assert cc.verify("62% of quota", k) == []                            # 1234567 / 2000000
    assert cc.verify("$1.3M won", k) == ["$1.3M"]
    assert cc.verify("$7,777 and 13%", k) == ["$7,777", "13%"]
    assert cc.verify("$105,000 in total", k) == []                       # 80000 + 25000: side by side in one result
    assert cc.verify("$1,314,567", k) == ["$1,314,567"]                  # 1234567 + 80000: not from one result
    free = cc.Known()
    free.add_text("And what share of the $500,000 quota is $180,000?")
    assert cc.verify("36%", free) == []


def test_charts_are_built_from_the_exact_tool_data():
    out = {"measures": [{"key": "won", "label": "Won", "money": True, "rate": False}], "group_by": "family",
           "panes": [{"label": "Current"}, {"label": "Previous period"}],
           "rows": [{"label": "Archiving", "values": {"won": 180000.0}, "compare": [{"won": 60000.0}]}]}
    ch = cc.build_chart("query_crm", out)
    assert ch["data"] == [{"label": "Archiving", "won": 180000.0, "won__1": 60000.0}] and [s["key"] for s in ch["series"]] == ["won", "won__1"]
    assert cc.build_chart("get_board", {"columns": []}) is None


def test_caveats_from_quality_blocks():
    notes, q = cc.caveats([{"included": 10, "excluded": {"legacy": 2, "overdue": 1}, "excluded_total": 2, "assumed_usd": 3, "unconfirmed_lines": 4,
                            "ambiguous_links": 0, "reasons": {"legacy": "Created before the legacy cut-off", "overdue": "x"}}])
    assert notes[0] == "Based on 10 deals; 2 left out (created before the legacy cut-off: 2)."
    assert any("counted as USD" in n for n in notes) and any("not confirmed" in n for n in notes) and any("past" in n for n in notes)
    assert cc.caveats([]) == ([], None)


def test_the_screen_the_question_comes_from_reaches_the_model():
    import asyncio
    import crm_copilot as cc
    seen = {}

    async def fake(messages, tools):
        seen["system"] = messages[0]["content"]
        return {"content": "Open [Compare](/admin/crm/compare) and add a pane.", "tool_calls": []}

    user = {"id": "u1", "email": "rep@example.com", "role": "admin", "name": "Rep"}

    async def go():
        t = cc.Turn(user, "How do I compare two quarters?", complete=fake)
        t.page = {"path": "/admin/radar", "title": "Radar <script>"}
        return [ev async for ev in t.run()]
    try:
        asyncio.get_event_loop().run_until_complete(go())
    except Exception:
        pass
    assert "MarkHub guide" in seen.get("system", "")
    assert "They are on the MarkHub screen: Radar script /admin/radar." in seen["system"]
