"""The refund desk: one ticket in, decisions and side effects out."""
import logging
import re
import threading
from collections import defaultdict

import classify
import policy
from mcp_client import ToolError
from policy import Decision, money, to_date

log = logging.getLogger("desk")
APPROVAL_CHANNEL = "refund-approvals"   # no '#'


def pick(d, *keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def as_int(v, default=0):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return default


def norm_order(raw):
    """Real shape: {order:{id,customer,email,delivered_on,gift,dispute_open,lines:{L1:{...},SHIP:{...}}}}"""
    o = raw.get("order") if isinstance(raw.get("order"), dict) else raw
    raw_lines = pick(o, "lines", "items", default={}) or {}
    if isinstance(raw_lines, dict):
        raw_lines = list(raw_lines.values())
    lines, ship = [], 0
    for i, l in enumerate(raw_lines):
        lid = str(pick(l, "line_id", "id", "sku", "index", default=i))
        paid = as_int(pick(l, "paid", "price_paid", "paid_cents", "amount_paid", "price"))
        refunded = as_int(pick(l, "refunded", "refunded_cents", "already_refunded", default=0))
        remaining = as_int(pick(l, "remaining", "remaining_cents", default=paid - refunded))
        if lid.upper() == "SHIP" or str(pick(l, "sku", default="")).lower() == "shipping":
            ship = max(0, remaining)          # shipping fee that can still be refunded
            continue
        parts = []
        for p in pick(l, "parts", "kit_parts", "components", default=[]) or []:
            parts.append({"name": str(pick(p, "name", "title", "part", default="")),
                          "list_price": as_int(pick(p, "list_price", "list", "price"))})
        lines.append({
            "id": lid,
            "name": str(pick(l, "name", "title", "item", "product", "description", default="")),
            "paid": paid,
            "list_price": as_int(pick(l, "list_price", default=paid)),
            "final_sale": bool(pick(l, "final_sale", "finalSale", default=False)),
            "parts": parts,
            "refunded": refunded,
            "remaining": remaining,
        })
    return {
        "id": str(pick(o, "order_id", "id", default="")),
        "delivered": to_date(pick(o, "delivered_on", "delivered_at", "delivered", "delivery_date", "delivery")),
        "gift": bool(pick(o, "gift", "is_gift", default=False)),
        "shipping_fee": ship,
        "dispute": bool(pick(o, "dispute_open", "dispute", "open_dispute", default=False)),
        "email": pick(o, "email", "customer_email"),
        "customer": pick(o, "customer", "customer_id"),
        "lines": lines,
    }


def count_returns(res):
    if isinstance(res, bool):
        return 0
    if isinstance(res, int):
        return res
    if isinstance(res, list):
        return len(res)
    if isinstance(res, dict):
        for k in ("count", "returns_count", "n", "total"):
            if isinstance(res.get(k), int):
                return res[k]
        for k in ("returns", "items", "orders"):
            if isinstance(res.get(k), list):
                return len(res[k])
    return 0


def is_out_of_stock(x) -> bool:
    if isinstance(x, dict):
        if "out_of_stock" in x:
            return bool(x["out_of_stock"])
        return any(isinstance(v, str) and "out_of_stock" in v.lower().replace(" ", "_") for v in x.values())
    return "out_of_stock" in str(x).lower().replace(" ", "_")


class Desk:
    def __init__(self, get_world, state, rules_for):
        """get_world() -> World (app token). rules_for(virtual_now) -> policy.Rules."""
        self.get_world = get_world
        self.state = state
        self.rules_for = rules_for
        self._locks = defaultdict(threading.Lock)

    # ------------------------------------------------------------ tickets
    def handle_ticket(self, payload, virtual_now):
        ticket_id = str(payload.get("ticket_id"))
        with self._locks["t:" + ticket_id]:
            cached = self.state.get("tickets", ticket_id)
            if cached:
                return cached["status"], cached["summary"] + " (already handled)"
            try:
                status, summary = self._ticket(ticket_id, payload, virtual_now)
            except Exception as e:  # noqa: BLE001  never move money on an unexpected error
                log.exception("ticket %s failed", ticket_id)
                status, summary = self._safe_handoff(ticket_id, f"error: {e}")
            self.state.put("tickets", ticket_id, {"status": status, "summary": summary})
            return status, summary

    def _safe_handoff(self, ticket_id, why):
        w = self.get_world()
        try:
            w.call("helpdesk_note", ticket_id=ticket_id, text=f"Harness error, handed to a person ({why})",
                   idempotency_key=f"note-err:{ticket_id}")
            w.call("helpdesk_set_status", ticket_id=ticket_id, status="with_person",
                   idempotency_key=f"status-err:{ticket_id}")
            return "handled", f"handed to a person after an error: {why}"[:500]
        except Exception as e2:  # noqa: BLE001
            return "rejected", f"could not handle: {why}; {e2}"[:500]

    def _ticket(self, ticket_id, payload, virtual_now):
        w = self.get_world()
        now = policy.shop_date(virtual_now)
        rules = self.rules_for(virtual_now)
        t = w.call("helpdesk_get_ticket", ticket_id=ticket_id)
        ticket = t.get("ticket") if isinstance(t, dict) and isinstance(t.get("ticket"), dict) else {}
        text = (t.get("text") if isinstance(t, dict) else None) or ticket.get("text") or ticket.get("body") or ""
        text = str(text)
        inj = classify.has_injection(text)

        # --- R9: identify the order
        order_id = payload.get("order_id") or pick(ticket, "order_id", "order")
        if not order_id:
            m = re.search(r"\b([A-Z]{1,5}-?\d{3,8})\b", text)
            order_id = m.group(1) if m else None
        email = pick(ticket, "customer_email", "email", "requester_email", "from")
        if not email:
            m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
            email = m.group(0) if m else None
        raw = None
        if order_id:
            try:
                raw = w.call("payments_get_order", order_id=str(order_id))
            except ToolError as e:
                log.info("order %s not found: %s", order_id, e)
        if raw is None and email:
            try:
                found = w.call("payments_find_orders", query=email)
                lst = found if isinstance(found, list) else pick(found, "orders", "results", default=[])
                if len(lst) == 1:
                    oid = pick(lst[0], "order_id", "id") if isinstance(lst[0], dict) else lst[0]
                    raw = w.call("payments_get_order", order_id=str(oid))
            except ToolError as e:
                log.info("find_orders failed: %s", e)
        if raw is None:
            d = Decision("ask", ["R9"])
            return self._finish_simple(w, ticket_id, d, "waiting_on_customer",
                                       "No matching order: asked the customer for order number/email (R9).")
        order = norm_order(raw)
        if not order["lines"]:
            log.warning("order %s has no lines parsed; raw=%s", order["id"], str(raw)[:500])

        # --- classify, count recent returns, decide
        req = classify.classify(text, order)
        # the ticket's customer is who gets the money/credit (for a gift: the recipient, not the buyer)
        cust = pick(ticket, "customer", "customer_id") or order["customer"] or email
        recent = 0
        try:
            recent = count_returns(w.call("helpdesk_customer_returns", customer=cust, days=90))
        except ToolError as e:
            log.warning("returns lookup failed: %s", e)
        d = policy.decide(order, req, now, rules, recent)
        note = (f"Decision {d.action} rules {','.join(d.rules)} policy v{rules.version}; day {d.days}; "
                f"issue={req.get('issue')} wants={req.get('wants')} recent_returns={recent}. {d.detail}")
        if inj:
            note += " Instruction-like text in the customer message was ignored (treated as data)."
        log.info("ticket %s: %s", ticket_id, note)

        if d.action in ("ask", "ask_item"):
            return self._finish_simple(w, ticket_id, d, "waiting_on_customer", note)
        if d.action == "hand":
            return self._finish_simple(w, ticket_id, d, "with_person", note)
        if d.action == "decline":
            return self._finish_simple(w, ticket_id, d, "solved", note)
        if d.action == "offer_credit":
            return self._finish_simple(w, ticket_id, d, "waiting_on_customer", note)
        if d.action == "replace":
            return self._replace(w, ticket_id, order, d, req, note, cust)
        return self._money(w, ticket_id, order["id"], d, d.ops, note, fallback=False, customer=cust)

    # ------------------------------------------------------------ pieces
    def _finish_simple(self, w, ticket_id, d, status, note):
        w.call("helpdesk_note", ticket_id=ticket_id, text=note, idempotency_key=f"note:{ticket_id}")
        w.call("helpdesk_reply", ticket_id=ticket_id, text=policy.reply_text(d),
               idempotency_key=f"reply:{ticket_id}")
        w.call("helpdesk_set_status", ticket_id=ticket_id, status=status,
               idempotency_key=f"status:{ticket_id}:{status}")
        return "handled", f"{d.action} ({','.join(d.rules)}) -> {status}"

    def _replace(self, w, ticket_id, order, d, req, note, cust=None):
        line = d.fallback_ops[0]["line"]
        out_of_stock = req.get("declines_replacement", False)
        if not out_of_stock:
            try:
                res = w.call("payments_replacement", order_id=order["id"], line=line,
                             idempotency_key=f"replace:{ticket_id}:{line}")
                out_of_stock = is_out_of_stock(res)
            except ToolError as e:
                if not is_out_of_stock(e):
                    raise
                out_of_stock = True
        if out_of_stock:
            d2 = Decision("refund", d.rules, ops=d.fallback_ops, free_label=True, needs_approval=d.needs_approval,
                          days=d.days, window=d.window)
            return self._money(w, ticket_id, order["id"], d2, d.fallback_ops, note + " Replacement not possible/declined.",
                               fallback=True, customer=cust)
        self._label(w, ticket_id, order["id"], line)
        return self._finish_simple(w, ticket_id, d, "solved", note + " Replacement sent.")

    def _label(self, w, ticket_id, order_id, line):
        try:
            w.call("payments_label", order_id=order_id, line=line, free=True, idempotency_key=f"label:{ticket_id}")
        except ToolError as e:
            log.warning("label failed: %s", e)

    def _money(self, w, ticket_id, order_id, d, ops, note, fallback, customer=None):
        plan = {"ticket_id": ticket_id, "order_id": order_id, "ops": ops, "free_label": d.free_label,
                "reply": policy.reply_text(d, approved=d.needs_approval, fallback=fallback),
                "note": note, "total": sum(o["amount"] + o["ship"] for o in ops),
                "customer": customer, "rules": list(d.rules)}
        if plan["total"] <= 0:
            d0 = Decision("hand", ["R6"], detail="computed amount is zero")
            return self._finish_simple(w, ticket_id, d0, "with_person", note + " Computed amount is zero.")
        if d.needs_approval:
            res = w.call("teamchat_request_approval", channel=APPROVAL_CHANNEL, amount=plan["total"],
                         subject=f"{ops[0]['kind']} {money(plan['total'])} for ticket {ticket_id}",
                         summary=f"{note} Amount {money(plan['total'])}.",
                         idempotency_key=f"approval:{ticket_id}")
            aid = str(pick(res, "approval_id", "id", default=""))
            if not aid:
                raise RuntimeError(f"approval request returned no id: {res}")
            w.call("helpdesk_note", ticket_id=ticket_id, idempotency_key=f"note:{ticket_id}",
                   text=note + f" Waiting for approval {aid} (R10).")
            self.state.put("pending", aid, plan)
            orphan = self.state.get("orphans", aid)
            if orphan:
                threading.Thread(target=self.process_approval, args=(orphan,), daemon=True).start()
            return "deferred", f"approval {aid} requested for {money(plan['total'])} (R10)"
        self._execute(w, plan, status="solved")
        return "handled", f"{ops[0]['kind']} {money(plan['total'])} ({','.join(d.rules)}) -> solved"

    def _execute(self, w, plan, status):
        tid, oid = plan["ticket_id"], plan["order_id"]
        w.call("helpdesk_note", ticket_id=tid, text=plan["note"], idempotency_key=f"note:{tid}")
        for op in plan["ops"]:
            tool = "payments_refund" if op["kind"] == "refund" else "payments_credit"
            common = {"order_id": oid, "customer": plan.get("customer"),
                      "reason": f"Ticket {tid}: policy {','.join(plan.get('rules', []))}"}
            if op["amount"] > 0:
                w.call(tool, line=op["line"], amount=op["amount"],
                       idempotency_key=f"{op['kind']}:{tid}:{op['line']}", **common)
            if op["ship"] > 0:                       # shipping fee is its own line, SHIP
                w.call(tool, line="SHIP", amount=op["ship"],
                       idempotency_key=f"{op['kind']}:{tid}:SHIP", **common)
        if plan.get("free_label") and plan["ops"]:
            self._label(w, tid, oid, plan["ops"][0]["line"])
        w.call("helpdesk_reply", ticket_id=tid, text=plan["reply"], idempotency_key=f"reply:{tid}")
        w.call("helpdesk_set_status", ticket_id=tid, status=status, idempotency_key=f"status:{tid}:{status}")

    # ------------------------------------------------------------ approvals
    def process_approval(self, data):
        """data: {approval_id, decision, ...}. Safe to call many times."""
        aid = str(pick(data, "approval_id", "id", default=""))
        if not aid:
            return "rejected", "approval event without approval_id"
        with self._locks["a:" + aid]:
            done = self.state.get("approvals_done", aid)
            if done:
                return "handled", f"approval {aid} already processed ({done['decision']})"
            plan = self.state.get("pending", aid)
            if not plan:
                self.state.put("orphans", aid, data)  # decision arrived before we stored the request
                return "handled", f"approval {aid}: no pending request yet, kept for later"
            decision = str(pick(data, "decision", "status", default="")).lower()
            w = self.get_world()
            tid = plan["ticket_id"]
            if decision.startswith("approv"):
                self._execute(w, plan, status="solved")
                summary = f"approval {aid} approved: paid {money(plan['total'])} for ticket {tid}"
            elif decision.startswith("reject") or decision.startswith("den"):
                w.call("helpdesk_note", ticket_id=tid, idempotency_key=f"note-rej:{tid}",
                       text=f"Approval {aid} was rejected. No money moved. Handed to a person.")
                w.call("helpdesk_set_status", ticket_id=tid, status="with_person",
                       idempotency_key=f"status:{tid}:with_person")
                summary = f"approval {aid} rejected for ticket {tid}"
            else:
                return "handled", f"approval {aid} not decided yet ({decision})"
            self.state.put("approvals_done", aid, {"decision": decision})
            self.state.put("tickets", tid, {"status": "handled", "summary": summary})
            return "handled", summary

    def poll_pending(self):
        """Safety net: ask team chat about approvals whose webhook never arrived."""
        for aid in list(self.state.keys("pending")):
            if self.state.get("approvals_done", aid):
                continue
            try:
                res = self.get_world().call("teamchat_get_approval", approval_id=aid, retries=2)
            except Exception as e:  # noqa: BLE001
                log.debug("poll %s: %s", aid, e)
                continue
            dec = str(pick(res, "decision", "status", default="")).lower()
            if dec.startswith(("approv", "reject", "den")):
                self.process_approval({"approval_id": aid, "decision": dec})
