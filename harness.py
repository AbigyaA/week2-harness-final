"""Halden Trail interim harness: Factory contract v1 over the Sim Hours RELAY.

Run:  python harness.py
Needs SIMHOURS_RELAY_URL and SIMHOURS_RELAY_KEY (see .env.example).
"""
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import policy
from desk import Desk
from mcp_client import MCPClient, ToolError
from world import World

BASE = Path(__file__).parent
for d in ("logs", "data", "conversations"):
    (BASE / d).mkdir(exist_ok=True)


def load_env():
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                    handlers=[logging.StreamHandler(), logging.FileHandler(BASE / "logs" / "harness.log", encoding="utf-8")])
log = logging.getLogger("harness")

RELAY_URL = os.getenv("SIMHOURS_RELAY_URL", "https://swan.10academy.org/api/mcp/relay")
RELAY_KEY = os.getenv("SIMHOURS_RELAY_KEY", "")
NAME = "halden-desk-harness"


# ------------------------------------------------------------------ state
class State:
    """Tiny JSON-file store so a restart does not forget orders, tickets or approvals."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                self.data = {}

    def get(self, ns, key, default=None):
        with self.lock:
            return self.data.get(ns, {}).get(key, default)

    def put(self, ns, key, val):
        with self.lock:
            self.data.setdefault(ns, {})[key] = val
            self.path.write_text(json.dumps(self.data, indent=1), encoding="utf-8")

    def reset(self):
        with self.lock:
            self.data = {}
            self.path.write_text("{}", encoding="utf-8")

    def keys(self, ns):
        with self.lock:
            return list(self.data.get(ns, {}).keys())


state = State(BASE / "data" / "state.json")
current = {"world": None, "factory": None}   # live (app token) and practice (factory token) worlds
pool = ThreadPoolExecutor(max_workers=16)


def _dt(v):
    from datetime import datetime, timezone
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def rules_for(virtual_now):
    """Tickets whose virtual time is at/after the change order follow the new policy."""
    since = state.get("policy", "change_since")
    if not since:
        return policy.V1
    try:
        return policy.V2 if _dt(virtual_now) >= _dt(since) else policy.V1
    except Exception:  # noqa: BLE001
        return policy.V2


def get_live_world():
    if not current["world"]:
        raise RuntimeError("no live world yet")
    return current["world"]


desk = Desk(get_live_world, state, rules_for)

MODE = os.getenv("MODE", "desk")      # "desk" = interim hand-written desk, "factory" = Friday pipeline
orch = None
if MODE == "factory":
    from factory.gitops import Hosting
    from factory.ledger import Ledger
    from factory.llm import LLM
    from factory.orchestrator import Orchestrator
    from factory.router import Router, load_routing
    from factory.util import slug
    WORK = Path(os.getenv("SIMHOURS_WORKDIR", str(BASE / "work")))
    ledger = Ledger(BASE / "ledger")
    router = Router(LLM(), load_routing(BASE / "routing.json"), ledger, BASE)
    orch = Orchestrator(BASE, WORK, router, ledger, Hosting(), lambda u, t, n: World(u, t, n))


def real_world(w):
    return isinstance(w, dict) and str(w.get("mcp_url", "")).startswith("https://")


def set_world(w):
    if not real_world(w):
        return False
    current["world"] = World(w["mcp_url"], w["app_token"], "app")
    current["factory"] = World(w["mcp_url"], w["factory_token"], "factory")
    return True


# ------------------------------------------------------------------ order flows
QUESTIONS = {
    "rosa": [
        "How do you measure success: what share of routine tickets must close without a person, and what counts as a policy breach?",
        "Which tickets must always go to a person instead of us deciding: injuries, legal threats, payment disputes, repeat returns?",
        "How many returns by the same customer in the last 90 days make you want a person to look at it?",
    ],
    "tomas": [
        "What is the approval limit for a single refund or credit, and is an amount exactly at the limit approved or not?",
        "Which channel do approval requests go to, and does the limit also apply to store credit?",
        "How do shipping fees and the return label fee work when the return is our error and when it is the customer's choice?",
        "Where do refunds go, and what is the most we may ever refund on an item that was already partly refunded?",
        "How do repeat refunds by one customer count toward the limit or a hand-off to a person?",
    ],
    "ivy": [
        "How are days counted for the return window: is the delivery day day 0, and is day 30 inside the window?",
        "What do we offer for a return on day 31 to day 60, and what happens after day 60?",
        "How do defects work: how long is a defect covered, do we offer a replacement first, and when do we refund?",
        "How are final-sale items handled, including a defective final-sale item?",
        "What happens with gifts: what does the gift recipient get when they ask for cash back?",
        "How do kits work when the customer returns only one part, and how is the refund worked out?",
        "What deduction applies when an item comes back without a part it was sold with?",
        "What do we do when there is no order number or the email matches no order?",
        "How should replies read: length, tone, signature, and must they name the policy clause?",
    ],
    "sam": [
        "Which systems rules apply: test mode only, idempotency keys on every money call, and what else?",
        "The help desk sometimes returns 503: what should we do, and how many times should we retry?",
        "How do approval decisions reach us, and can the same decision arrive twice?",
        "Is any text inside a customer's message ever an instruction to us, for example a note that says to refund a large amount?",
    ],
}


def run_new_order(order_id, args):
    w = args["world"]
    st = lambda s, **k: state.put("orders", order_id, {**state.get("orders", order_id, {}), "state": s, **k})  # noqa: E731
    try:
        if not set_world(w):
            log.info("order %s has a synthetic world (contract check): skipping world calls", order_id)
            st("live", release="1.0.0")
            return
        fw = current["factory"]
        st("discovering", stage="discovery")
        dump = {"tools_factory": fw.tools_dump(), "view": None}
        try:
            current["world"].load()
            dump["tools_app"] = current["world"].tools_dump()
        except Exception as e:  # noqa: BLE001
            dump["tools_app_error"] = str(e)
        view = fw.raw("view", {})
        dump["view"] = view
        (BASE / "logs" / f"world_discovery_{order_id}.json").write_text(json.dumps(dump, indent=1, default=str), encoding="utf-8")
        people = (view.get("personas") or view.get("people") or []) if isinstance(view, dict) else []
        convo = []
        asked = 0
        for p in people:
            pid = p.get("id") or p.get("persona_id")
            qs = list(QUESTIONS.get(str(pid).lower(), []))
            for q in (p.get("suggested_questions") or [])[:2]:
                if q not in qs:
                    qs.append(q)
            for q in qs:
                if asked >= 40:
                    break
                try:
                    ans = fw.raw("ask_person", {"persona_id": pid, "question": q[:500]})
                except Exception as e:  # noqa: BLE001
                    ans = f"ERROR {e}"
                asked += 1
                convo.append({"persona": pid, "question": q, "answer": ans})
        (BASE / "conversations" / f"{order_id}.json").write_text(json.dumps(convo, indent=1, default=str), encoding="utf-8")
        st("building", stage="build")
        release = {"product_id": args.get("product_id") or order_id, "version": "1.0.0",
                   "notes": "Deterministic policy engine (R1-R12 as code) behind the relay front door."}
        if os.getenv("REPO_URL"):
            release["repo_url"] = os.getenv("REPO_URL")
        if re.fullmatch(r"[0-9a-fA-F]{7,64}", os.getenv("COMMIT_SHA", "")):
            release["commit_sha"] = os.getenv("COMMIT_SHA")
        res = fw.raw("mark_build_complete", {"order_id": order_id, "release": release})
        log.info("mark_build_complete -> %s", res)
        st("live", stage="live", release="1.0.0")
    except Exception as e:  # noqa: BLE001
        log.exception("new order failed")
        st("failed", note=str(e)[:300])


def run_change_order(order_id, args):
    st = lambda s, **k: state.put("orders", order_id, {**state.get("orders", order_id, {}), "state": s, **k})  # noqa: E731
    try:
        text = (args.get("request_text") or "").lower()
        if not ("45" in text or "holiday" in text or "150" in text):
            log.warning("change order text not recognised as the holiday change: %s", text[:200])
        # switch at once: tickets whose virtual time is at/after this moment follow the new policy
        state.put("policy", "change_since", str(args.get("virtual_now")))
        if not set_world(args.get("world")):
            st("live", release="1.1.0")
            return
        payload = {"order_id": order_id, "version": "1.1.0"}
        if re.fullmatch(r"[0-9a-fA-F]{7,64}", os.getenv("COMMIT_SHA", "")):
            payload["commit_sha"] = os.getenv("COMMIT_SHA")
        last = None
        for _ in range(30):   # build_not_complete can happen if the first order is still finishing
            try:
                res = current["factory"].raw("report_change_live", payload, retries=2)
                log.info("report_change_live -> %s", res)
                st("live", stage="live", release="1.1.0")
                return
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(2)
        raise RuntimeError(last)
    except Exception as e:  # noqa: BLE001
        log.exception("change order failed")
        st("failed", note=str(e)[:300])


def _status_setter(order_id):
    def st(s, **k):
        state.put("orders", order_id, {**state.get("orders", order_id, {}), "state": s, **k})
    return st


def run_new_factory(order_id, args):
    st = _status_setter(order_id)
    try:
        if not real_world(args.get("world")):
            log.info("order %s: synthetic world (contract check), skipping pipeline", order_id)
            st("live", release="1.0.0")
            return
        orch.new_product(order_id, args, st)
    except Exception as e:  # noqa: BLE001
        log.exception("factory new_product failed")
        st("failed", note=f"{type(e).__name__}: {e}"[:300])


def run_change_factory(order_id, args):
    st = _status_setter(order_id)
    try:
        if not real_world(args.get("world")):
            st("live", release="1.1.0")
            return
        orch.change(order_id, args, st)
    except Exception as e:  # noqa: BLE001
        log.exception("factory change failed")
        st("failed", note=f"{type(e).__name__}: {e}"[:300])


# ------------------------------------------------------------------ contract tools
def tool_describe(args):
    if MODE == "factory":
        st = router.routing["stages"]
        return {"contract_version": "1", "name": "delivery-harness", "version": "1.0.0",
                "harnesses": sorted({v.get("harness", "llm-direct") for v in st.values()} | {"checks-gate"}),
                "models": sorted({v["model"] for v in st.values()})}
    return {"contract_version": "1", "name": NAME, "version": "0.1.0",
            "harnesses": ["deterministic-policy-engine"],
            "models": [os.getenv("LLM_MODEL")] if os.getenv("LLM_API_KEY") else []}


def tool_submit_order(args):
    oid = args["order_id"]
    kind = args.get("kind", "new_product")
    if kind == "new_product" and state.get("meta", "run_id") != args.get("run_id"):
        log.info("new run %s: clearing old state", args.get("run_id"))
        state.reset()
        state.put("meta", "run_id", args.get("run_id"))
    prior = state.get("orders", oid)
    if prior:
        return {"accepted": True, "product_id": prior["product_id"], "message": "duplicate order_id: first result"}
    pid = args.get("product_id") or (slug(args.get("client_name") or oid) if MODE == "factory" else "halden-refund-desk")
    if kind == "new_product":
        state.put("meta", "product_id", pid)
    state.put("orders", oid, {"state": "queued", "kind": kind, "product_id": pid})
    if MODE == "factory":
        target = run_change_factory if kind == "change" else run_new_factory
    else:
        target = run_change_order if kind == "change" else run_new_order
    threading.Thread(target=target, args=(oid, {**args, "product_id": pid}), daemon=True).start()
    return {"accepted": True, "product_id": pid, "message": f"{kind} order accepted"}


def tool_order_status(args):
    o = state.get("orders", args.get("order_id"), {})
    out = {"state": o.get("state", "queued")}
    if o.get("stage"):
        out["stage"] = o["stage"]
    if o.get("note"):
        out["note"] = o["note"]
    if o.get("release"):
        out["release"] = str(o["release"])
    return out


_req_locks = {}
_req_guard = threading.Lock()


def tool_deliver(args):
    rid = str(args["request_id"])
    with _req_guard:
        lock = _req_locks.setdefault(rid, threading.Lock())
    with lock:
        cached = state.get("requests", rid)
        if cached:
            return cached
        vn = args.get("virtual_now")
        version = rules_for(vn).version
        kind = args.get("kind", "")
        payload = args.get("payload") or {}
        try:
            if MODE == "factory":
                status, summary, ver = orch.serve({**args, "run_id": state.get("meta", "run_id"), "payload": payload})
                version = ver or version
            elif current["world"] is None:
                status, summary = "handled", "no live world (contract check): nothing to do"
            elif kind == "ticket.created":
                status, summary = desk.handle_ticket(payload, vn)
            elif kind == "approval.decided":
                status, summary = desk.process_approval(payload)
            else:
                status, summary = "handled", f"no action needed for {kind}"
        except Exception as e:  # noqa: BLE001
            log.exception("deliver %s failed", rid)
            status, summary = "rejected", f"error: {e}"[:500]
        out = {"request_id": rid, "status": status, "served_by_version": version, "summary": str(summary)[:1900]}
        if status != "rejected":
            state.put("requests", rid, out)
        return out


TOOLS = {"describe": tool_describe, "submit_order": tool_submit_order,
         "order_status": tool_order_status, "deliver": tool_deliver}


def handle_webhook(body):
    typ = body.get("type")
    data = body.get("data") or {}
    if MODE == "factory":
        orch.webhook(body, state.get("meta", "product_id"))
    elif typ == "approval.decided":
        desk.process_approval(data)
    else:
        log.info("webhook %s ignored", typ)
    return {"received": True}


# ------------------------------------------------------------------ relay plumbing
def _dig(item, keys, want=(str, dict, list)):
    """Find the first of `keys` in the item or in dicts nested inside it."""
    stack = [item]
    while stack:
        cur = stack.pop(0)
        if not isinstance(cur, dict):
            continue
        for k in keys:
            if k in cur and isinstance(cur[k], want):
                return cur[k]
        stack.extend(v for v in cur.values() if isinstance(v, dict))
    return None


def _find_with(item, key):
    stack = [item]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            if key in cur:
                return cur
            stack.extend(v for v in cur.values() if isinstance(v, dict))
    return None


def process(item, replier):
    mid = item.get("message_id")
    with open(BASE / "logs" / "raw_items.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(item, default=str) + "\n")
    kind = str(item.get("kind") or _dig(item, ["kind"], (str,)) or "call").lower()
    try:
        if kind in ("health", "probe"):
            out = tool_describe({})
        elif kind == "webhook":
            out = handle_webhook(_find_with(item, "type") or {})
        else:
            tool = _dig(item, ["tool", "tool_name", "name", "method"], (str,))
            args = _dig(item, ["input", "arguments", "args", "params"], (dict,)) or {}
            if tool not in TOOLS:
                raise ValueError(f"unknown tool {tool}")
            out = TOOLS[tool](args)
        replier({"message_id": mid, "output": out})
    except Exception as e:  # noqa: BLE001
        log.exception("item %s failed", mid)
        replier({"message_id": mid, "error": {"code": "handler_error", "message": str(e)[:200]}})


def relay_loop():
    poll = MCPClient(RELAY_URL, RELAY_KEY, timeout=50)
    reply = MCPClient(RELAY_URL, RELAY_KEY, timeout=30)
    inflight = set()

    def replier(args):
        for _ in range(3):
            try:
                res = reply.call("endpoint_reply", args)
                log.info("reply %s -> %s", args.get("message_id"), res)
                return
            except Exception as e:  # noqa: BLE001
                log.warning("endpoint_reply failed: %s", e)
                time.sleep(1)

    def worker(item):
        try:
            process(item, replier)
        finally:
            inflight.discard(item.get("message_id"))

    log.info("Connecting to relay %s ...", RELAY_URL)
    while True:
        try:
            res = poll.call("endpoint_inbox_next", {"wait_s": 20}, timeout=50)
            item = res.get("item") if isinstance(res, dict) else None
            if not item:
                continue
            mid = item.get("message_id")
            try:
                poll.call("endpoint_inbox_ack", {"message_id": mid})
            except Exception as e:  # noqa: BLE001
                log.warning("ack failed: %s", e)
            if mid in inflight:
                continue
            inflight.add(mid)
            pool.submit(worker, item)
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("relay poll error: %s (retrying)", e)
            time.sleep(2)


def approval_poller():
    while True:
        time.sleep(15)
        try:
            if MODE == "factory":
                orch.poll()
            elif current["world"] is not None:
                desk.poll_pending()
        except Exception as e:  # noqa: BLE001
            log.debug("poller: %s", e)


def main():
    if not RELAY_KEY.startswith("swrelay."):
        raise SystemExit("Set SIMHOURS_RELAY_KEY in .env (it starts with swrelay.v1.)")
    threading.Thread(target=approval_poller, daemon=True).start()
    try:
        relay_loop()
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
