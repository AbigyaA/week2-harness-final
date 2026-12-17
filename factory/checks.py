"""Gate and mutation testing for holdout checks (they run apart from the builders)."""
import io
import json
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
OPS = {">=": ">", ">": ">=", "<=": "<", "<": "<=", "==": "!=", "!=": "==", "+": "-", "-": "+"}
WORDS = {"and": "or", "or": "and"}


def run_checks(app_path, checks, timeout=180):
    """One pass of all checks. Returns {"fatal": str} or {"results": [...]}."""
    p = subprocess.run([sys.executable, "-m", "factory.check_runner"], cwd=BASE, capture_output=True, text=True,
                       input=json.dumps({"app": str(app_path), "checks": checks}), timeout=timeout)
    lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
    if not lines:
        return {"fatal": (p.stderr or "runner produced no output")[-400:]}
    return json.loads(lines[-1])


def gate(app_path, checks, repeats=3, waived=()):
    """Release only if every check passes; money-moving checks must pass `repeats` times in a row."""
    active = [c for c in checks if c["id"] not in waived]
    first = run_checks(app_path, active)
    if "fatal" in first:
        return {"passed": False, "fatal": first["fatal"], "failed": [], "total": len(active), "runs": 1}
    res = first["results"]
    money = [c for c in active if c.get("money")]
    runs = 1
    for _ in range(repeats - 1):
        if not money:
            break
        more = run_checks(app_path, money)
        runs += 1
        for r in more.get("results", []):
            for old in res:
                if old["id"] == r["id"] and not r["passed"]:
                    old["passed"], old["error"] = False, "unstable: " + r["error"]
    failed = [{"id": r["id"], "rule": r["rule"], "error": r["error"]} for r in res if not r["passed"]]
    return {"passed": not failed, "failed": failed, "total": len(active), "runs": runs, "waived": list(waived)}


def mutants(src, limit=24):
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    cands = []
    for t in toks:
        if t.start[0] != t.end[0]:
            continue
        if t.type == tokenize.OP and t.string in OPS:
            cands.append((t.start, t.end, OPS[t.string]))
        elif t.type == tokenize.NAME and t.string in WORDS:
            cands.append((t.start, t.end, WORDS[t.string]))
        elif t.type == tokenize.NUMBER and t.string.isdigit():
            cands.append((t.start, t.end, str(int(t.string) + 1)))
    if len(cands) > limit:
        step = len(cands) / limit
        cands = [cands[int(i * step)] for i in range(limit)]
    lines = src.splitlines(keepends=True)
    for (sr, sc), (_, ec), new in cands:
        l = lines[:]
        l[sr - 1] = l[sr - 1][:sc] + new + l[sr - 1][ec:]
        yield "".join(l), f"line {sr}: {lines[sr - 1][sc:ec]!r}->{new!r}"


def mutation_report(app_path, checks, limit=24):
    src = Path(app_path).read_text(encoding="utf-8")
    out = {"checks": len(checks), "mutants": 0, "killed": 0, "survived": [], "invalid": 0}
    for code, desc in mutants(src, limit):
        try:
            compile(code, "mutant", "exec")
        except SyntaxError:
            out["invalid"] += 1
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(code)
        try:
            r = run_checks(f.name, checks, timeout=120)
        except subprocess.TimeoutExpired:
            r = {"fatal": "timeout"}
        finally:
            Path(f.name).unlink(missing_ok=True)
        out["mutants"] += 1
        if "fatal" in r or any(not x["passed"] for x in r["results"]):
            out["killed"] += 1
        else:
            out["survived"].append(desc)
    out["kill_rate"] = round(out["killed"] / out["mutants"], 3) if out["mutants"] else None
    return out
