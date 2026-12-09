"""v5.6 item 18: a seller signal that needs a phone call, not an automatic reply.

Short sale ("short sale", "lender approval", "last approval was 185k"): the deal is tagged SHORT_SALE and the lender's approved figure is kept;
no written number of ours ever goes under that figure (and none at all until one is known), and the operator gets one [CALL-NOW] asking for the
lowest number the lender has approved.

"""
from __future__ import annotations

import re
from datetime import datetime

from engine import deal_ledger

SHORT_SALE = re.compile(r"\bshort[- ]?sale\b|\b(?:lender|bank|lienholder)(?:'s)? approval\b|\bapproval (?:from|by) the (?:lender|bank)\b|"
                        r"\b(?:lender|bank) (?:has |had )?approved\b|\b(?:last|prior|previous) approval\b", re.I)
NOT_SHORT_SALE = re.compile(r"\b(?:not|no|isn'?t|never) (?:a )?short[- ]?sale\b|\bshort[- ]?sale\s*[:=-]\s*(?:no|n|none|standard)\b", re.I)
APPROVAL = re.compile(r"\b(?:(?:last|prior|previous|current) )?(?:approval|approved)\b(?:\s+(?:was|is|came in|at|of|for|amount|price))*\s*(?:at\s+)?"
                      r"\$?\s*([\d,]+(?:\.\d+)?)\s*(k)?\b", re.I)


def approval_amount(text: str) -> int:
    """The lender's approved figure stated in the text ("last approval was 185k", "the bank approved $150,000"), else 0."""
    for m in APPROVAL.finditer(str(text or "")):
        value = float(m[1].replace(",", "")) * (1000 if m[2] else 1)
        if 5_000 <= value <= 20_000_000:
            return int(value)
    return 0


def is_short_sale(text: str) -> bool:
    t = str(text or "")
    return bool(SHORT_SALE.search(t)) and not NOT_SHORT_SALE.search(t)


def observe(deal: dict, text: str, now: datetime, message_id: str = "") -> dict:
    """Mutates `deal` (inside a ledger edit). Returns {"short_sale", "approval", "short_sale_new"}."""
    out = {"short_sale": False, "approval": 0, "short_sale_new": False}
    if is_short_sale(text) or deal.get("short_sale"):
        new = not deal.get("short_sale")
        tags = deal.setdefault("tags", [])
        if "SHORT_SALE" not in tags:
            tags.append("SHORT_SALE")
        deal["short_sale"] = True
        approval = approval_amount(text) if is_short_sale(text) else 0
        if approval and approval != int(deal_ledger._amount(deal.get("short_sale_approval"))):
            deal["short_sale_approval"] = approval
            new = True
        out.update(short_sale=True, approval=int(deal_ledger._amount(deal.get("short_sale_approval"))), short_sale_new=new)
    return out


def price_block(deal: dict, price: float | int | None) -> str:
    """"" when a written number at `price` is allowed on a short sale; else why not. Never under the lender's approval; none before one is known."""
    if not deal.get("short_sale"):
        return ""
    approval = int(deal_ledger._amount(deal.get("short_sale_approval")))
    if not approval:
        return "short_sale_no_approval"
    if int(deal_ledger._amount(price)) < approval:
        return "below_short_sale_approval"
    return ""


def short_sale_alert(deal: dict) -> bool:
    from engine import desk_alerts
    approval = int(deal_ledger._amount(deal.get("short_sale_approval")))
    known = f"The last approval they mentioned: ${approval:,}. Never offer under it." if approval else "No approval figure yet: no number in writing."
    body = (f"{deal.get('street')} ({deal.get('state')}) is a short sale. {known}\n"
            f"Agent: {deal.get('agent_name') or 'listing agent'}  Phone: {deal.get('agent_phone') or 'see the listing'}\n\n"
            f'Say: "Hi, this is Maharsh Khatri about {deal.get("street")}. Since it\'s a short sale, what is the lowest number the lender has '
            f'approved, or would approve, and when did that approval come through?"\n'
            "Then: ask whether the approval letter can be shared, and how long the lender takes to answer an offer.")
    return desk_alerts.emit("SHORT-SALE-CALL", f"{deal.get('street')}: short sale", body)


def send_pending(deal_id: str) -> None:
    """The alerts observe() asked for, sent after the ledger edit (never under its lock); a flag is cleared only once its alert went out."""
    from engine import desk_state
    deal = deal_ledger.doc()["deals"].get(deal_id) or {}
    done = []
    for flag, send in (("short_sale_alert_pending", short_sale_alert),):
        if deal.get(flag):
            try:
                send(deal)
                done.append(flag)
            except Exception:                                  # noqa: BLE001 - kept pending: the next message retries it
                pass
    if done:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for flag in done:
                doc["deals"].get(deal_id, {}).pop(flag, None)


def flag(deal: dict, signals: dict) -> None:
    """Set the pending-alert flags for what observe() found."""
    if signals.get("short_sale_new"):
        deal["short_sale_alert_pending"] = True
