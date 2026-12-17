"""End-to-end test of the factory pipeline with a fake model and a fake world (no network)."""
import json
import re
import subprocess

import pytest

from factory.checks import gate, mutation_report, mutants
from factory.gitops import Hosting
from factory.ledger import Ledger
from factory.orchestrator import GateFailed, Orchestrator, hide_expectations
from factory.router import Router

APP_V1 = '''
def handle(delivery, world, store):
    if delivery["kind"] != "ticket.created":
        return {"status": "handled", "summary": "ignored"}
    tid = delivery["payload"]["ticket_id"]
    t = world.call("helpdesk_get_ticket", ticket_id=tid)
    if not store.claim("refund:" + tid):
        return {"status": "handled", "summary": "duplicate"}
    amount = 1000 if t["text"].find("refund") >= 0 else 0
    if amount > 5000:
        return {"status": "deferred", "summary": "needs approval"}
    if amount:
        world.call("payments_refund", order_id="O1", line_id="L1", amount=amount, idempotency_key="refund:" + tid)
    return {"status": "handled", "summary": "refunded %d" % amount}
'''
APP_BAD = APP_V1.replace("amount = 1000", "amount = 999")
APP_V2 = APP_V1.replace("amount = 1000", "amount = 2000")


def mold(v2=False):
    return {"product": "toy", "summary": "toy", "rules": [
        {"id": "R1", "text": "refund 10.00" if not v2 else "refund 20.00", "source": "boss", "default": False, "reason": "x"},
        {"id": "R2", "text": "duplicates do nothing", "source": "default", "default": True, "reason": "assumed"}],
        "superseded_rules": ["R1"] if v2 else []}


def check(cid, rule, amount, deliveries=1, times=1):
    d = {"kind": "ticket.created", "payload": {"ticket_id": "T1"}, "virtual_now": "2026-12-18T10:00:00Z"}
    args = {"amount": amount} if amount else {}
    return {"id": cid, "rule": rule, "name": cid, "money": True, "deliveries": [d] * deliveries,
            "fixtures": {"helpdesk_get_ticket": [{"match": {"ticket_id": "T1"}, "response": {"text": "please refund me"}}]},
            "expect": {"calls": [{"tool": "payments_refund", "args": args, "times": times}]}}


class FakeLLM:
    def __init__(self, bad_first=False):
        self.bad_first, self.implements = bad_first, 0

    def chat(self, model, messages, **kw):
        sysm, user = messages[0]["content"], messages[-1]["content"]
        use = {"in": 100, "out": 50}
        if "requirements analyst" in sysm:
            return "[]", use
        if "business analyst" in sysm:
            return json.dumps(mold("CHANGE ORDER" in user)), use
        if "independent examiner" in sysm:
            if "This is a CHANGE" in user:
                return json.dumps({"checks": [check("C9", "R1", 2000)]}), use
            return json.dumps({"checks": [check("C1", "R1", 1000), check("C2", "R2", 0, deliveries=2)]}), use
        if "senior engineer" in sysm:
            self.implements += 1
            if "CHANGE ORDER to implement" in user:
                return "```python\n" + APP_V2 + "```", use
            return "```python\n" + (APP_BAD if self.bad_first and self.implements == 1 else APP_V1) + "```", use
        return "plan text", use


class FakeWorld:
    def __init__(self):
        self.calls, self.marked, self.changed = [], None, None

    def tools_dump(self):
        return {"helpdesk_get_ticket": {"properties": {"ticket_id": {"type": "string"}}, "required": ["ticket_id"]},
                "payments_refund": {"properties": {"order_id": {}, "line_id": {}, "amount": {}, "idempotency_key": {}},
                                    "required": ["order_id", "line_id", "amount", "idempotency_key"]}}

    def raw(self, tool, args, retries=6):
        self.calls.append((tool, args))
        if tool == "view":
            return {"personas": [{"id": "boss", "role": "owner", "suggested_questions": ["anything else?"]}],
                    "inbox": [{"ticket_id": "T1"}]}
        if tool == "ask_person":
            return {"answer": "Refund ten dollars."}
        if tool == "helpdesk_get_ticket":
            return {"ticket_id": args["ticket_id"], "text": "please refund me"}
        if tool == "mark_build_complete":
            self.marked = args
        if tool == "report_change_live":
            self.changed = args
        return {"ok": True}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SIMHOURS_GIT_REMOTE", raising=False)
    monkeypatch.setenv("MUTANTS", "6")
    routing = {"stages": {k: {"harness": "llm-direct", "model": "builder" if k == "implement" else "other"}
                          for k in ("discovery", "analyse", "plan", "implement", "examine")},
               "prices_usd_per_mtok": {"builder": {"in": 1, "out": 2}, "other": {"in": 1, "out": 2}}}
    base, work = tmp_path / "base", tmp_path / "work"
    base.mkdir()

    def build(bad_first=False):
        fw = FakeWorld()
        ledger = Ledger(base / "ledger")
        router = Router(FakeLLM(bad_first), routing, ledger, base)
        orch = Orchestrator(base, work, router, ledger, Hosting(), lambda u, t, n: fw)
        return orch, fw, ledger, base, work
    return build


ARGS = {"run_id": "run-1", "product_id": "toy", "client_name": "Toy", "request_text": "refund tickets",
        "world": {"mcp_url": "https://x/api/mcp/runs/r", "factory_token": "f", "app_token": "a"}}


def status_log():
    log = []
    return log, lambda s, **k: log.append((s, k))


def test_full_pipeline_release_change_and_blue_green(env):
    orch, fw, ledger, base, work = env()
    log, st = status_log()
    orch.new_product("o1", ARGS, st)
    assert log[-1][0] == "live" and orch.fleet.live_version("toy") == "1.0.0"
    assert re.fullmatch(r"[0-9a-f]{40}", fw.marked["release"]["commit_sha"]) and fw.marked["release"]["version"] == "1.0.0"
    rows = ledger.rows()
    stages = [r["stage"] for r in rows]
    assert {"discovery", "analyse", "plan", "examine", "implement", "evaluate"} <= set(stages)
    impl = [r for r in rows if r["stage"] == "implement"][0]
    assert impl["commit"] == fw.marked["release"]["commit_sha"] and impl["cost_usd"] > 0
    msg = subprocess.run(["git", "log", "--format=%s%n%b"], cwd=work / "products" / "toy", capture_output=True, text=True).stdout
    assert "#2 implement 1.0.0" in msg and "Run: run-1" in msg and f"Ledger: {impl['id']}" in msg
    assert not (work / "products" / "toy" / "checks.json").exists()          # holdout is not in the product repo
    assert (work / "holdout" / "toy-checks" / "mutation_report.json").exists()
    assert "| toy | 1.0.0 |" in (base / "RELEASES.md").read_text()

    d = {"product_id": "toy", "request_id": "r1", "kind": "ticket.created", "payload": {"ticket_id": "T1"}, "virtual_now": "x", "run_id": "run-1"}
    assert orch.serve(d) == ("handled", "refunded 1000", "1.0.0")
    orch.serve({**d, "request_id": "r2-resend"})                                  # same ticket, new request id
    assert len([c for c in fw.calls if c[0] == "payments_refund"]) == 1           # paid once
    assert len((base / "deliveries" / "run-1.jsonl").read_text().splitlines()) == 2

    orch.change("o2", {**ARGS, "request_text": "pay 20.00 now"}, st)
    assert orch.fleet.live_version("toy") == "1.1.0" and fw.changed["version"] == "1.1.0"
    assert orch.serve({**d, "request_id": "r3", "payload": {"ticket_id": "T2"}})[2] == "1.1.0"
    assert [c for c in fw.calls if c[0] == "payments_refund"][-1][1]["amount"] == 2000
    assert orch.fleet.mods[("toy", "1.0.0")] is not None                          # old version still deployed beside the new


def test_gate_blocks_bad_build_and_hides_expectations(env):
    orch, fw, ledger, base, work = env(bad_first=True)
    log, st = status_log()
    orch.new_product("o1", ARGS, st)
    fails = [r for r in ledger.rows() if r["stage"] == "evaluate"]
    assert fails[0]["outcome"].startswith("fail") and fails[1]["outcome"] == "pass"
    gl = (work / "holdout" / "toy-checks" / "gate_log.jsonl").read_text()
    assert '"passed": false' in gl and '"passed": true' in gl
    fb = hide_expectations([{"rule": "R1", "id": "C1", "error": "expected call payments_refund {'amount': 1000} x>=1, saw 0"},
                            {"rule": "R2", "id": "C2", "error": "KeyError: 'x'"}])
    assert "1000" not in json.dumps(fb[0]) and "KeyError" in fb[1]["problem"]


def test_gate_fails_closed(env, monkeypatch):
    monkeypatch.setenv("MAX_ATTEMPTS", "1")
    orch, fw, ledger, base, work = env(bad_first=True)
    with pytest.raises(GateFailed):
        orch.new_product("o1", ARGS, lambda s, **k: None)
    assert orch.fleet.live_version("toy") is None and fw.marked is None


def test_mutation_testing_catches_planted_bugs(tmp_path):
    app = tmp_path / "app.py"
    app.write_text(APP_V1, encoding="utf-8")
    checks = [check("C1", "R1", 1000), check("C2", "R2", 0, deliveries=2)]
    assert gate(app, checks)["passed"]
    rep = mutation_report(app, checks, 10)
    assert rep["mutants"] > 0 and rep["killed"] >= 1 and rep["kill_rate"] is not None
    assert list(mutants("x = 1\nif x >= 2:\n    pass\n", 5))


def test_weak_checks_let_mutants_survive(tmp_path):
    app = tmp_path / "app.py"
    app.write_text(APP_V1, encoding="utf-8")
    weak = [{"id": "W1", "rule": "R1", "deliveries": [{"kind": "other", "payload": {}, "virtual_now": "x"}], "expect": {}}]
    rep = mutation_report(app, weak, 10)
    assert rep["survived"] and rep["kill_rate"] < 1        # a weak check set is visible in the report
