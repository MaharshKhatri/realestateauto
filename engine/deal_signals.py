"""v5.6 items 18-19: two seller signals that need a phone call, not an automatic reply.

Short sale ("short sale", "lender approval", "last approval was 185k"): the deal is tagged SHORT_SALE and the lender's approved figure is kept;
no written number of ours ever goes under that figure (and none at all until one is known), and the operator gets one [CALL-NOW] asking for the
lowest number the lender has approved.

Competing offer ("another cash offer", "multiple offers", "negotiating with a buyer"): a priority-1 [CALL-NOW] plus a phone push, and the
message is never answered by e-mail or text alone (the draft waits for the operator).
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
COMPETING = re.compile(r"\banother (?:cash )?offer\b|\b(?:multiple|several|other|a few|a couple(?: of)?|two|three) (?:cash )?offers\b|"
                       r"\bnegotiating with (?:a|another|other|the other) (?:cash )?buyers?\b|\b(?:highest|best) (?:and|&) (?:best|final)\b", re.I)
NOT_COMPETING = re.compile(r"\bno (?:other )?offers\b|\bnot (?:any|another) (?:other )?offers?\b|\bno one else\b", re.I)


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


def is_competing(text: str) -> bool:
    t = str(text or "")
    return bool(COMPETING.search(t)) and not NOT_COMPETING.search(t)


def observe(deal: dict, text: str, now: datetime, message_id: str = "") -> dict:
    """Mutates `deal` (inside a ledger edit). Returns {"short_sale", "approval", "short_sale_new", "competing"}."""
    out = {"short_sale": False, "approval": 0, "short_sale_new": False, "competing": False}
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
    if is_competing(text):
        deal.update(competing_offer_at=now.isoformat(), competing_offer_message=message_id, priority=0)
        out["competing"] = True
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


def competing_alert(deal: dict) -> bool:
    """Priority 1: the [CALL-NOW] e-mail and a phone push. Nothing goes to the counterparty by itself."""
    from engine import desk_alerts, push_notify
    body = (f"PRIORITY 1. {deal.get('street')} ({deal.get('state')}): the agent says there is another offer on the table.\n"
            f"Agent: {deal.get('agent_name') or 'listing agent'}  Phone: {deal.get('agent_phone') or 'see the listing'}\n\n"
            f'Say: "Hi, this is Maharsh Khatri about {deal.get("street")}. I heard there\'s another offer. What does the seller need to see '
            f'to pick ours, price, close date or terms, and what\'s the deadline?"\n'
            "Do not answer by e-mail or text alone: the automatic reply was held for you.")
    sent = desk_alerts.emit("COMPETING-OFFER", f"{deal.get('street')}: competing offer", body)
    push_notify.send_push("Competing offer: call now", "Another offer is on a deal of ours. The call script is in your inbox.", priority="high",
                          dedup_key=f"competing:{deal.get('id')}:{deal.get('competing_offer_message') or deal.get('competing_offer_at')}",
                          tags=["telephone_receiver"], category="call_required")
    return sent


def send_pending(deal_id: str) -> None:
    """The alerts observe() asked for, sent after the ledger edit (never under its lock); a flag is cleared only once its alert went out."""
    from engine import desk_state
    deal = deal_ledger.doc()["deals"].get(deal_id) or {}
    done = []
    for flag, send in (("short_sale_alert_pending", short_sale_alert), ("competing_alert_pending", competing_alert)):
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
    if signals.get("competing"):
        deal["competing_alert_pending"] = True
