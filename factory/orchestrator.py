"""The delivery pipeline: order -> discovery -> mold -> checks -> build -> gate -> deploy -> live -> change."""
import json
import logging
import os
import re
import time
from pathlib import Path

from . import stages
from .checks import gate, mutation_report
from .gitops import Repo
from .probe import collect_samples, policy_text
from .runtime import Fleet
from .util import now_iso, short, slug

log = logging.getLogger("orchestrator")


class GateFailed(Exception):
    pass


def bump(version):
    a, b, _ = (version.split(".") + ["0", "0"])[:3]
    return f"{a}.{int(b) + 1}.0"


def hide_expectations(failed):
    """Builders learn WHICH rule failed and any crash text, but not what the check expected."""
    out = []
    for f in failed:
        err = f.get("error") or ""
        crash = bool(re.match(r"^\w+(Error|Exception)\b", err)) or err.startswith("timeout")
        out.append({"rule": f.get("rule"), "check": f.get("id"),
                    "problem": err[:300] if crash else "behaviour differs from the rule"})
    return out


class Orchestrator:
    def __init__(self, base, work, router, ledger, hosting, make_world):
        self.base, self.work = Path(base), Path(work)
        self.router, self.ledger, self.hosting, self.make_world = router, ledger, hosting, make_world
        self.fleet = Fleet(self.work / "data")
        self.worlds = {"app": None, "factory": None}
        self.products = {}
        (self.work / "products").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ worlds
    def set_worlds(self, w):
        self.worlds["app"] = self.make_world(w["mcp_url"], w["app_token"], "app")
        self.worlds["factory"] = self.make_world(w["mcp_url"], w["factory_token"], "factory")

    # ------------------------------------------------------------ records
    def _release_row(self, pid, version, sha, run_id, order_id):
        f = self.base / "RELEASES.md"
        if not f.exists():
            f.write_text("# Releases\n\n| product | version | commit | time (UTC) | Sim Hours run | order |\n|---|---|---|---|---|---|\n",
                         encoding="utf-8")
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"| {pid} | {version} | {sha} | {now_iso()} | {run_id} | {order_id} |\n")

    def _commit(self, repo, stage_id, files, subject, issue, run_id):
        sha = repo.commit(files, subject, issue, run_id, ledger_id=stage_id)
        if stage_id:
            self.ledger.set_commit(stage_id, sha)
        return sha

    def _evaluate_row(self, pid, run_id, version, sha, seconds, res):
        self.ledger.add({"product": pid, "run_id": run_id, "stage": "evaluate", "release": version, "harness": "checks-gate",
                         "model": None, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "cost_known": True,
                         "seconds": round(seconds, 2), "commit": sha,
                         "outcome": "pass" if res["passed"] else f"fail: {[f['rule'] for f in res.get('failed', [])]} {res.get('fatal', '')}"[:300],
                         "note": f"{res.get('total')} checks, {res.get('runs')} runs, waived={res.get('waived', [])}"})

    # ------------------------------------------------------------ build + gate loop
    def _build_gate(self, P, run_id, version, issue, change=None, release=None):
        repo, hold = P["repo"], P["holdout"]
        waived = tuple(x.strip() for x in os.getenv("GATE_WAIVER", "").split(",") if x.strip())
        feedback, code = None, P.get("code")
        for attempt in range(1, int(os.getenv("MAX_ATTEMPTS", "3")) + 1):
            code, sid = stages.implement(self.router, P["pid"], run_id, P["mold"], P.get("plan", ""), P["tools"], P["samples"],
                                         P["pages"], feedback=feedback, prior_code=P.get("code") if change else None,
                                         change=change, release=version, attempt=attempt)
            sha = self._commit(repo, sid, {"app.py": code}, f"implement {version} (attempt {attempt})", issue, run_id)
            t0 = time.time()
            res = gate(repo.path / "app.py", P["checks"], waived=waived)
            self._evaluate_row(P["pid"], run_id, version, sha, time.time() - t0, res)
            log_line = json.dumps({"ts": now_iso(), "version": version, "attempt": attempt, "commit": sha, **res})
            old = (hold.path / "gate_log.jsonl")
            prev = old.read_text(encoding="utf-8") if old.exists() else ""
            hold.commit({"gate_log.jsonl": prev + log_line + "\n"}, f"gate {version} attempt {attempt}: {'pass' if res['passed'] else 'fail'}",
                        P["hold_issue"], run_id)
            if res["passed"]:
                return code, sha, res
            feedback = hide_expectations(res.get("failed", [])) or [{"problem": res.get("fatal", "app did not load")}]
            log.warning("gate failed (attempt %s): %s", attempt, feedback)
        raise GateFailed(f"gate failed after {attempt} attempts: {feedback}")

    def _release(self, P, run_id, order_id, version, sha, set_status, first):
        set_status("deploying", stage="deploy")
        app = P["repo"].path / "app.py"
        self.fleet.deploy(P["pid"], version, app)          # starts beside the live version, health-checked
        old = self.fleet.switch(P["pid"], version)         # then one atomic switch
        P["repo"].tag(f"v{version}")
        P["version"], P["code"] = version, app.read_text(encoding="utf-8")
        self._release_row(P["pid"], version, sha, run_id, order_id)
        return old

    # ------------------------------------------------------------ new product
    def new_product(self, order_id, args, set_status):
        run_id, pid = args.get("run_id", "run"), args.get("product_id") or slug(args.get("client_name") or order_id)
        self.set_worlds(args["world"])
        fw = self.worlds["factory"]
        self.fleet.reset_store(pid)
        set_status("discovering", stage="discovery")
        tools = fw.tools_dump()
        view = fw.raw("view", {})
        samples = collect_samples(fw, view, tools)
        pages = policy_text(samples)
        request_text = args.get("request_text", "")
        convo = stages.discover(self.router, pid, run_id, fw, view, request_text, pages)
        conv_json = json.dumps(convo, indent=1)
        (self.base / "conversations").mkdir(exist_ok=True)
        (self.base / "conversations" / f"{pid}-{order_id}.json").write_text(conv_json, encoding="utf-8")

        repo = Repo(self.work / "products" / pid, pid, self.hosting)
        hold = Repo(self.work / "holdout" / f"{pid}-checks", f"{pid}-checks", self.hosting)
        i1 = repo.issue("Discovery and mold", "Interview the client's people, write the mold.")
        i2 = repo.issue("Plan, implement v1.0.0", "Build the app from the mold; release only when the holdout gate passes.")
        ih = hold.issue("Holdout checks and gate log", "Checks written by the examiner; never shared with builders.")
        set_status("building", stage="analyse")
        mold, sid = stages.analyse(self.router, pid, run_id, request_text, convo, pages, tools)
        self._commit(repo, sid, {"mold.json": mold, "MOLD.md": stages.mold_md(mold), "conversations/discovery.json": conv_json,
                                 "tools.json": tools, "samples.json": samples, "docs/policy_pages.md": pages or "(none)"},
                     "add mold from discovery (defaults marked)", i1, run_id)
        plan_text, sid = stages.plan(self.router, pid, run_id, mold, tools)
        self._commit(repo, sid, {"docs/plan.md": plan_text}, "add implementation plan", i2, run_id)
        set_status("testing", stage="examine")
        checks, sid = stages.examine(self.router, pid, run_id, mold, tools, samples, request_text, convo)
        self._commit(hold, sid, {"checks.json": {"checks": checks}}, f"add {len(checks)} holdout checks v1", ih, run_id)
        P = {"pid": pid, "repo": repo, "holdout": hold, "hold_issue": ih, "mold": mold, "plan": plan_text, "tools": tools,
             "samples": samples, "pages": pages, "checks": checks, "convo": convo, "request_text": request_text, "version": None}
        self.products[pid] = P
        set_status("testing", stage="implement+gate")
        code, sha, res = self._build_gate(P, run_id, "1.0.0", i2)
        t0 = time.time()
        rep = mutation_report(repo.path / "app.py", checks, int(os.getenv("MUTANTS", "16")))
        hold.commit({"mutation_report.json": rep}, f"mutation report v1.0.0: killed {rep['killed']}/{rep['mutants']}", ih, run_id)
        self._release(P, run_id, order_id, "1.0.0", sha, set_status, True)
        release = {"product_id": pid, "version": "1.0.0", "commit_sha": sha,
                   "notes": f"mold {len(mold.get('rules', []))} rules; gate {res['total']} checks; mutants killed {rep['killed']}/{rep['mutants']}"}
        if repo.url():
            release["repo_url"] = repo.url()
        if re.fullmatch(r"sha256:[0-9a-f]{64}", os.getenv("IMAGE_DIGEST", "")):
            release["image_digest"] = os.getenv("IMAGE_DIGEST")
        out = fw.raw("mark_build_complete", {"order_id": order_id, "release": release})
        log.info("mark_build_complete -> %s", out)
        set_status("live", stage="live", release="1.0.0")

    # ------------------------------------------------------------ change order
    def change(self, order_id, args, set_status):
        run_id, pid = args.get("run_id", "run"), args.get("product_id")
        if args.get("world"):
            self.set_worlds(args["world"])
        P = self.products.get(pid)
        if P is None:
            raise RuntimeError(f"unknown product {pid}")
        text = args.get("request_text", "")
        set_status("building", stage="change-analyse")
        version = bump(P["version"])
        issue = P["repo"].issue(f"Change order {order_id}", text)
        mold, sid = stages.analyse(self.router, pid, run_id, P["request_text"], P["convo"], P["pages"], P["tools"],
                                   release=version, prior_mold=P["mold"], change=text)
        self._commit(P["repo"], sid, {"mold.json": mold, "MOLD.md": stages.mold_md(mold)}, f"update mold for change order {order_id}",
                     issue, run_id)
        P["mold"] = mold
        set_status("testing", stage="change-examine")
        delta, sid = stages.examine(self.router, pid, run_id, mold, P["tools"], P["samples"], P["request_text"], P["convo"],
                                    release=version, change=text, old_checks=P["checks"])
        superseded = set(mold.get("superseded_rules") or [])
        P["checks"] = [c for c in P["checks"] if c.get("rule") not in superseded] + delta
        self._commit(P["holdout"], sid, {"checks.json": {"checks": P["checks"]}}, f"checks for {version}: +{len(delta)} new",
                     P["hold_issue"], run_id)
        code, sha, res = self._build_gate(P, run_id, version, issue, change=text, release=version)
        self._release(P, run_id, order_id, version, sha, set_status, False)
        payload = {"order_id": order_id, "version": version, "commit_sha": sha}
        for _ in range(20):
            try:
                out = self.worlds["factory"].raw("report_change_live", payload, retries=2)
                log.info("report_change_live -> %s", out)
                break
            except Exception as e:  # noqa: BLE001
                log.warning("report_change_live: %s", e)
                time.sleep(2)
        set_status("live", stage="live", release=version)

    # ------------------------------------------------------------ live traffic
    def serve(self, args):
        pid = args.get("product_id")
        rid = str(args.get("request_id"))
        d = {"kind": args.get("kind"), "payload": args.get("payload") or {}, "virtual_now": args.get("virtual_now"), "request_id": rid}
        t0 = time.time()
        if self.worlds["app"] is None or self.fleet.live_version(pid) is None:
            status, summary, ver = "handled", "no live product (contract check): nothing to do", None
        else:
            try:
                status, summary, ver = self.fleet.serve(pid, d, self.worlds["app"])
            except Exception as e:  # noqa: BLE001
                log.exception("app failed on %s", rid)
                status, summary, ver = "rejected", f"app error: {e}"[:500], self.fleet.live_version(pid)
        run = (self.products.get(pid) or {}).get("run", "run")
        (self.base / "deliveries").mkdir(exist_ok=True)
        with open(self.base / "deliveries" / f"{args.get('run_id') or 'live'}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), "request_id": rid, "kind": d["kind"], "version": ver, "status": status,
                                "ms": int((time.time() - t0) * 1000), "virtual_now": d["virtual_now"]}) + "\n")
        return status, summary, ver

    def webhook(self, body, product_id):
        data = body.get("data") or {}
        eid = body.get("id") or data.get("event_id") or data.get("approval_id") or data.get("refund_id") or json.dumps(data, sort_keys=True)[:60]
        return self.serve({"product_id": product_id, "request_id": f"wh:{body.get('type')}:{eid}", "kind": body.get("type"),
                           "payload": data, "virtual_now": body.get("timestamp")})

    def poll(self):
        if self.worlds["app"] is not None:
            self.fleet.poll(self.worlds["app"])
