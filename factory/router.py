"""Routes each stage to a (harness, model), keeps the ledger, enforces budget and kill switch."""
import json
import os
import time
from pathlib import Path

from .llm import LLMError


class Killed(Exception):
    pass


class BudgetExceeded(Exception):
    pass


class StageRun:
    def __init__(self, router, product, run_id, stage, release=None, note=""):
        self.r, self.product, self.run_id, self.stage = router, product, run_id, stage
        self.release, self.note = release, note
        self.id = router.ledger.new_id()
        self.outcome, self.commit = "ok", None
        self.tin = self.tout = 0
        self.cost, self.cost_known = 0.0, True
        self.model = None

    def __enter__(self):
        self.t0 = time.time()
        return self

    def llm(self, messages, **kw):
        cfg = self.r.routing["stages"][self.stage]
        models = [cfg["model"]] + ([cfg["fallback"]] if cfg.get("fallback") else [])
        last = None
        for i, m in enumerate(models):
            self.r.guard()
            try:
                text, use = self.r.llm.chat(m, messages, **kw)
            except LLMError as e:
                last = e
                if i + 1 < len(models):
                    self.r.ledger.routing_change({"stage": self.stage, "from": m, "to": models[i + 1],
                                                  "reason": f"call failed: {str(e)[:160]}", "product": self.product})
                continue
            self.model = m if self.model in (None, m) else f"{self.model}+{m}"
            self.tin += use["in"]
            self.tout += use["out"]
            price = self.r.routing.get("prices_usd_per_mtok", {}).get(m)
            if price:
                c = (use["in"] * price["in"] + use["out"] * price["out"]) / 1e6
                self.cost += c
                self.r.spent += c
            else:
                self.cost_known = False
            self.r.calls += 1
            return text
        raise LLMError(f"all models failed for stage {self.stage}: {last}")

    def __exit__(self, et, ev, tb):
        if et is not None:
            self.outcome = f"error: {et.__name__}: {str(ev)[:160]}"
        cfg = self.r.routing["stages"].get(self.stage, {})
        self.r.ledger.add({
            "id": self.id, "product": self.product, "run_id": self.run_id, "stage": self.stage,
            "release": self.release, "harness": cfg.get("harness", "llm-direct"), "model": self.model or cfg.get("model"),
            "tokens_in": self.tin, "tokens_out": self.tout, "cost_usd": round(self.cost, 6),
            "cost_known": self.cost_known, "seconds": round(time.time() - self.t0, 2),
            "outcome": self.outcome, "commit": self.commit, "note": self.note})
        return False


class Router:
    def __init__(self, llm, routing, ledger, base_dir):
        self.llm, self.routing, self.ledger = llm, routing, ledger
        self.base = Path(base_dir)
        self.spent, self.calls = 0.0, 0
        self.budget = float(os.getenv("SIMHOURS_BUDGET_USD") or os.getenv("BUDGET_USD") or 0) or None
        self.max_calls = int(os.getenv("MAX_LLM_CALLS", "150"))
        stg = routing["stages"]
        same = stg["examine"]["model"] == stg["implement"]["model"]
        if same and os.getenv("ALLOW_SAME_MODEL_EXAMINER") != "1":
            raise SystemExit("routing.json: the examiner model must differ from the implement model "
                             "(or set ALLOW_SAME_MODEL_EXAMINER=1 and disclose it in CLAIMS.md)")

    def guard(self):
        if (self.base / "KILL").exists() or os.getenv("KILL_SWITCH") == "1":
            raise Killed("kill switch is on")
        if self.budget and self.spent > self.budget:
            raise BudgetExceeded(f"spent ${self.spent:.2f} of ${self.budget:.2f}")
        if self.calls >= self.max_calls:
            raise BudgetExceeded(f"max model calls ({self.max_calls}) reached")

    def stage(self, product, run_id, stage, release=None, note=""):
        return StageRun(self, product, run_id, stage, release, note)


def load_routing(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
