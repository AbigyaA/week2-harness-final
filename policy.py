"""Halden Trail returns policy as plain code. All money is in US cents.

This file is the single place where refund amounts are decided.
A model is never allowed to decide an amount.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

LABEL_FEE = 800  # R5: $8 label fee


@dataclass(frozen=True)
class Rules:
    version: str
    approval_limit: int  # R10: strictly above this needs approval
    holiday: bool        # holiday change order


V1 = Rules("1.0.0", 25000, False)
V2 = Rules("1.1.0", 15000, True)


def to_date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
        if not m:
            raise
        return date(int(m[1]), int(m[2]), int(m[3]))


def shop_date(v) -> date:
    """Calendar date at the shop (tickets are timed in US Eastern, UTC-5 in winter)."""
    from datetime import timedelta, timezone
    d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone(timedelta(hours=-5))).date()


def rnd(x) -> int:
    return int(Decimal(x).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money(c: int) -> str:
    return f"${c / 100:,.2f}"


def window_days(rules: Rules, delivered: date) -> int:
    if rules.holiday and date(delivered.year, 11, 15) <= delivered <= date(delivered.year, 12, 31):
        return 45
    return 30


@dataclass
class Decision:
    action: str                       # refund credit offer_credit replace decline ask ask_item hand
    rules: list = field(default_factory=list)
    ops: list = field(default_factory=list)       # [{kind, line, amount, ship}]
    fallback_ops: list = field(default_factory=list)  # used when a replacement is impossible/declined
    needs_approval: bool = False
    free_label: bool = False
    days: int = 0
    window: int = 30
    detail: str = ""

    def total(self, ops=None) -> int:
        return sum(o["amount"] + o.get("ship", 0) for o in (self.ops if ops is None else ops))


def _select(order, req):
    ids = req.get("line_ids")
    lines = order["lines"]
    if ids:
        return [l for l in lines if l["id"] in ids]
    return lines if len(lines) == 1 else []


def _line_amount(line, req):
    """Gross amount for the line or for the kit parts being returned (R12)."""
    parts = line.get("parts") or []
    chosen = (req.get("parts") or {}).get(line["id"])
    if parts and chosen:
        total_list = sum(p["list_price"] for p in parts)
        base = Decimal(0)
        for p in parts:
            if p["name"] in chosen:
                base += Decimal(line["paid"]) * Decimal(p["list_price"]) / Decimal(total_list)
        return rnd(base), True
    return line["paid"], False


def _build_ops(lines, req, order, kind, halden_error, bonus):
    ops = []
    for i, l in enumerate(lines):
        base, kit = _line_amount(l, req)
        if req.get("missing_parts"):          # R7
            base = rnd(Decimal(base) * Decimal("0.85"))
        ship = 0
        if i == 0:
            if halden_error:                  # R5: shipping fee comes back, label free
                ship = order["shipping_fee"]
            else:                             # R5: $8 label fee once per return
                base -= LABEL_FEE
        base = min(base, l["remaining"])      # R6 cap
        base = max(base, 0)
        if bonus and base > 0:
            base = base + rnd(Decimal(base) * Decimal("0.10"))
        ops.append({"kind": kind, "line": l["id"], "amount": base, "ship": ship})
    return ops


def decide(order, req, now: date, rules: Rules, recent_returns: int = 0) -> Decision:
    """order: normalised order dict (see desk.norm_order). req: what the customer wants."""
    # R11: hand to a person
    if order["dispute"] or req.get("safety") or req.get("legal") or recent_returns > 3:
        why = []
        if req.get("safety"):
            why.append("injury or safety incident")
        if req.get("legal"):
            why.append("legal threat")
        if order["dispute"]:
            why.append("open payment dispute")
        if recent_returns > 3:
            why.append(f"{recent_returns} returns in the last 90 days")
        return Decision("hand", ["R11"], detail=", ".join(why))

    lines = _select(order, req)
    if not lines:
        return Decision("ask_item", [])

    days = (now - order["delivered"]).days
    w = window_days(rules, order["delivered"])
    issue = req.get("issue")
    covered_defect = issue in ("defective", "damaged") and days <= 365   # R3
    halden_error = covered_defect or issue == "wrong_item"
    d = Decision("decline", days=days, window=w)

    # R4 final sale
    if not covered_defect:
        lines = [l for l in lines if not l["final_sale"]]
        if not lines:
            d.rules = ["R4"]
            return d

    gift = order["gift"]
    kind_for_gift = "credit" if gift else "refund"

    if covered_defect:                                            # R3 + R5
        fb = _build_ops(lines, req, order, kind_for_gift, True, False)
        d.action = "replace"
        d.rules = ["R3", "R5"] + (["R8"] if gift else [])
        d.fallback_ops = fb
        d.free_label = True
        d.needs_approval = any(o["amount"] + o["ship"] > rules.approval_limit for o in fb)
        return d

    if days > 60:                                                 # R2
        d.rules = ["R2"]
        return d

    late = days > w
    if gift:                                                      # R8
        ops = _build_ops(lines, req, order, "credit", halden_error, late and rules.holiday)
        d.action, d.ops = "credit", ops
        d.rules = ["R8", "R5"] + (["R2"] if late else [])
    elif late:                                                    # R2: credit or exchange
        ops = _build_ops(lines, req, order, "credit", halden_error, rules.holiday)
        d.ops = ops
        d.rules = ["R2", "R5"]
        d.action = "credit" if req.get("wants") == "credit" else "offer_credit"
    else:                                                         # R1
        ops = _build_ops(lines, req, order, "refund", halden_error, False)
        d.action, d.ops = "refund", ops
        d.rules = ["R1", "R5"]
    d.free_label = halden_error
    if req.get("missing_parts"):
        d.rules.append("R7")
    if any(l.get("parts") and (req.get("parts") or {}).get(l["id"]) for l in lines):
        d.rules.append("R12")
    if d.action in ("refund", "credit"):
        d.needs_approval = any(o["amount"] + o["ship"] > rules.approval_limit for o in d.ops)
        if d.needs_approval:
            d.rules.append("R10")
    return d


# ------------------------------------------------------------------ replies
SIGN = "Halden Trail Support"


def reply_text(d: Decision, approved: bool = False, fallback: bool = False) -> str:
    ops = d.fallback_ops if fallback else d.ops
    tot = money(d.total(ops)) if ops else ""
    r = ", ".join(d.rules)
    lab = ("The return label is free and your original shipping fee is included (R5)."
           if d.free_label else f"A {money(LABEL_FEE)} label fee is deducted (R5).")
    ap = " Because the amount is above our approval limit, a team member approved it first (R10)." if approved else ""
    if d.action == "ask":
        return ("Thanks for contacting us. To find your order, please send your order number "
                f"or the email address on the order (R9). {SIGN}")
    if d.action == "ask_item":
        return ("Thanks for contacting us. Please tell us which item from your order you "
                f"want to return, so we can check it against our policy. {SIGN}")
    if d.action == "hand":
        return ("Thank you for telling us. A member of our team will review your case and "
                f"follow up with you personally (R11). {SIGN}")
    if d.action == "decline":
        if "R4" in d.rules:
            return ("Final-sale items cannot be returned unless they are defective (R4), "
                    f"so we are unable to accept this return. {SIGN}")
        return ("The return window has closed. Returns after day 60 are not accepted unless "
                f"the item is defective (R2, R3). {SIGN}")
    if d.action == "offer_credit":
        return (f"Your item is past the {d.window}-day refund window (R2), so we can offer "
                f"store credit of {tot} or an exchange. {lab} Reply and tell us which you prefer. {SIGN}")
    if d.action == "replace" and not fallback:
        return ("Sorry about the trouble. We are sending a replacement with a free return label "
                f"(R3, R5). If you would rather have your money back, reply and we will "
                f"refund {money(d.total(d.fallback_ops))}. {SIGN}")
    kind = ops[0]["kind"] if ops else d.action
    if kind == "credit":
        return (f"We have issued store credit of {tot} (rules: {r}). {lab}{ap} {SIGN}")
    return (f"We have refunded {tot} to your original payment method (rules: {r}). {lab}{ap} {SIGN}")
