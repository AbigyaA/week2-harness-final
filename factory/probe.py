"""Collects REAL response samples from the practice world, so builders and examiners see true shapes."""
import logging

from mcp_client import ToolError
from .util import flatten, short

log = logging.getLogger("probe")
SKIP = {"view", "ask_person", "practice_reset", "mark_build_complete", "report_change_live"}
READ_HINTS = ("get", "list", "search", "find", "read", "cutoff")
WRITE_HINTS = ("reply", "set_", "post", "request", "refund", "credit", "update", "skip", "pause", "cancel",
               "swap", "merge", "file", "exchange", "replacement", "label", "note", "send", "create", "delete")


def is_read(name):
    return any(h in name for h in READ_HINTS) and not any(h in name for h in WRITE_HINTS)


def collect_samples(world, view, tools, rounds=3, per_tool=3):
    pool = flatten(view)
    samples = {}
    for _ in range(rounds):
        for name, schema in tools.items():
            if name in SKIP or not is_read(name) or len(samples.get(name, [])) >= per_tool:
                continue
            props = (schema or {}).get("properties") or {}
            req = (schema or {}).get("required") or []
            cands = []
            if not req:
                cands = [{}]
            else:
                pools = [sorted(pool.get(p, []), key=str)[:per_tool] for p in req]
                if all(pools):
                    cands = [{p: pools[i][k] for i, p in enumerate(req)}
                             for k in range(min(len(x) for x in pools))]
            for args in cands:
                if any(s["args"] == args for s in samples.get(name, [])):
                    continue
                try:
                    res = world.raw(name, args, retries=2)
                except (ToolError, Exception) as e:  # noqa: BLE001
                    log.debug("probe %s %s failed: %s", name, args, e)
                    continue
                samples.setdefault(name, []).append({"args": args, "response": res})
                flatten(res, pool)
    # policy pages: policy_list -> policy_read for every page
    if "policy_list" in samples and "policy_read" in tools:
        listing = samples["policy_list"][0]["response"]
        items = listing if isinstance(listing, list) else next((v for v in listing.values() if isinstance(v, list)), []) \
            if isinstance(listing, dict) else []
        req = (tools["policy_read"].get("required") or [])
        for it in items[:10]:
            val = it if not isinstance(it, dict) else next((it[k] for k in ("id", "slug", "name", "page", "title") if k in it), None)
            if val is None or len(req) != 1:
                continue
            try:
                samples.setdefault("policy_read", []).append(
                    {"args": {req[0]: val}, "response": world.raw("policy_read", {req[0]: val}, retries=2)})
            except Exception as e:  # noqa: BLE001
                log.debug("policy_read %s failed: %s", val, e)
    log.info("sampled tools: %s", {k: len(v) for k, v in samples.items()})
    return samples


def policy_text(samples):
    out = []
    for s in samples.get("policy_read", []):
        out.append(f"## policy page {s['args']}\n{short(s['response'], 6000)}")
    return "\n\n".join(out)
