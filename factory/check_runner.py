"""Runs holdout checks against an app file in a SEPARATE process. stdin: {"app": path, "checks": [...]}
Prints one JSON line: {"results": [{"id","rule","passed","error"}]}. Never imported by builders."""
import copy
import types
import json
import os
import sys
import threading


class FakeWorld:
    def __init__(self, fixtures):
        self.fixtures, self.calls = fixtures or {}, []

    def call(self, tool, **args):
        self.calls.append({"tool": tool, "args": copy.deepcopy(args)})
        for fx in self.fixtures.get(tool, []):
            if subset(fx.get("match", {}), args):
                resp = copy.deepcopy(fx.get("response"))
                if isinstance(resp, dict) and "__error__" in resp:
                    raise RuntimeError(str(resp["__error__"]))
                return resp
        return {"ok": True}


class MemStore:
    def __init__(self):
        self.d, self.claims = {}, set()

    def get(self, k, default=None):
        return copy.deepcopy(self.d.get(k, default))

    def set(self, k, v):
        self.d[k] = copy.deepcopy(v)

    def claim(self, k):
        if k in self.claims:
            return False
        self.claims.add(k)
        return True


def subset(want, have):
    if isinstance(want, dict):
        if "$contains" in want:
            return isinstance(have, str) and str(want["$contains"]).lower() in have.lower()
        if "$any" in want:
            return have is not None
        return isinstance(have, dict) and all(k in have and subset(v, have[k]) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(have, list) and len(want) == len(have) and all(subset(a, b) for a, b in zip(want, have))
    if isinstance(want, (int, float)) and isinstance(have, (int, float)) and not isinstance(want, bool):
        return abs(want - have) < 1e-9
    return want == have


def run_one(mod, chk):
    world, store, statuses = FakeWorld(chk.get("fixtures")), MemStore(), []
    for i, d in enumerate(chk["deliveries"]):
        d = {"request_id": f"chk-{chk['id']}-{i}", **d}
        res = mod.handle(d, world, store)
        statuses.append((res or {}).get("status"))
    exp = chk.get("expect", {})
    for k, want in enumerate(exp.get("statuses", [])):
        if k >= len(statuses) or statuses[k] != want:
            return False, f"status[{k}] expected {want} got {statuses[k] if k < len(statuses) else None}"
    for spec in exp.get("calls", []):
        n = sum(1 for c in world.calls if c["tool"] == spec["tool"] and subset(spec.get("args", {}), c["args"]))
        ok = (n == spec["times"]) if "times" in spec else n >= 1
        if not ok:
            return False, f"expected call {spec['tool']} {spec.get('args', {})} x{spec.get('times', '>=1')}, saw {n}"
    for spec in exp.get("forbid", []):
        if any(c["tool"] == spec["tool"] and subset(spec.get("args", {}), c["args"]) for c in world.calls):
            return False, f"forbidden call made: {spec['tool']} {spec.get('args', {})}"
    return True, ""


def main():
    req = json.load(sys.stdin)
    try:
        mod = types.ModuleType("app_under_test")      # compile from source: never reuse stale .pyc
        src = open(req["app"], encoding="utf-8").read()
        exec(compile(src, req["app"], "exec"), mod.__dict__)
        assert callable(getattr(mod, "handle", None)), "app.py has no handle()"
    except BaseException as e:  # noqa: BLE001
        print(json.dumps({"fatal": f"{type(e).__name__}: {e}"[:400]}))
        return
    results = []
    for chk in req["checks"]:
        box = {}

        def target():
            try:
                box["r"] = run_one(mod, chk)
            except BaseException as e:  # noqa: BLE001
                box["r"] = (False, f"{type(e).__name__}: {e}"[:300])
        t = threading.Thread(target=target, daemon=True)
        t.start()
        t.join(8)
        ok, err = box.get("r", (False, "timeout"))
        results.append({"id": chk["id"], "rule": chk.get("rule"), "passed": ok, "error": err})
    print(json.dumps({"results": results}))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
