"""v5.6 item 17: what the desk does the moment a seller's net is known ("needs to net 110k", "breaks even at 35k", "at least 165k").

The net is stored once on the deal as `seller_floor` (the floor reader in deal_ledger already fills facts.price_floor), so no reply ever asks
for it again. Then:
  * floor <= our ceiling -> one [CALL-NOW] to the operator with the exact spoken offer script (calls stay human; nothing goes to the seller);
  * floor > our ceiling  -> one polite pass to the seller (no number of ours) and a check-in 21 days out.
Each outcome happens once per floor value; a new, different floor from the seller is decided again.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from engine import deal_ledger

CHECKIN_DAYS = 21
POLITE_PASS = ("Thank you for sharing the seller's number. I can't make the as-is cash numbers work there right now, "
               "so I'll check back in about three weeks in case anything changes.")


def hold_number(deal: dict) -> int:
    """v6.0 item 14: the number our hold names: the highest offer already in writing, never above the ceiling or buyer_max. 0 = none on
    record (the polite pass then names no number: a first number goes only through the offer ladder)."""
    made = [int(x) for x in deal_ledger.offers_made(deal) if x]
    if not made:
        return 0
    top = max(made)
    ceiling = int(deal_ledger.ceiling(deal) or 0)
    try:
        from engine import offer_ladder
        lad = offer_ladder.compute(deal)
        if lad.ok:
            ceiling = min(ceiling or lad.ceiling, lad.ceiling, lad.buyer_max)
    except Exception:                                                # noqa: BLE001
        pass
    return min(top, ceiling) if ceiling else 0


def hold_text(deal: dict, counter: int) -> str:
    number = hold_number(deal)
    if not number:
        return POLITE_PASS
    return (f"Thank you for coming back with the seller's number. My offer stays at {money(number)} cash, as-is, and that's as high as "
            "I can go on this one. If the seller's position changes, I'm here.")


def money(value: float) -> str:
    return f"${int(value):,}"


def call_script(deal: dict, floor: int, ceiling: int) -> str:
    """The exact words for the call. Offer the seller's own number (it fits our ceiling); never above it."""
    agent = str(deal.get("agent_name") or "").split(" ")[0] or "there"
    street = str(deal.get("street") or "the house")
    writing = ("A confirmed buyer number backs it, so you can put it in writing after the call."
               if deal_ledger.buyer_first_block(deal, floor) == "" else
               "No confirmed buyer number backs it yet: agree on the call, and put nothing in writing until a buyer confirms (buyer-first).")
    return (f'Say: "Hi {agent}, this is Maharsh Khatri about {street}. Thanks for the seller\'s number. '
            f'I can do {money(floor)} cash, as-is, a refundable deposit with a 10-business-day inspection, and close in 14-21 days. '
            f'Can we move forward at {money(floor)}?"\n'
            f"If they push higher: our ceiling is {money(ceiling)}; do not go above it, and do not volunteer it.\n"
            f"{writing}")


def decide(deal: dict, now: datetime) -> dict:
    """Mutates `deal` (call inside a ledger edit). Returns {"kind": "call_now" | "polite_pass" | "", "text", "script"}."""
    floor = int(deal_ledger._amount((deal.get("facts") or {}).get("price_floor")))
    if not floor or deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"):
        return {"kind": ""}
    if int(deal_ledger._amount(deal.get("seller_floor"))) == floor and deal.get("seller_floor_outcome"):
        return {"kind": ""}                                    # this net was already acted on
    deal["seller_floor"] = floor
    ceiling = int(deal_ledger.ceiling(deal) or 0)
    if ceiling and floor <= ceiling:
        deal.update(seller_floor_outcome="call_now", seller_floor_at=now.isoformat(), priority=0)
        return {"kind": "call_now", "script": call_script(deal, floor, ceiling)}
    if not ceiling:
        deal["seller_floor_outcome"] = "no_ceiling"            # not underwritten yet: decided again once a ceiling exists
        return {"kind": ""}
    deal.update(seller_floor_outcome="polite_pass", seller_floor_at=now.isoformat(), priority=5,
                checkin_at=(now + timedelta(days=CHECKIN_DAYS)).isoformat())
    return {"kind": "polite_pass", "text": hold_text(deal, floor)}


def alert(deal: dict, outcome: dict) -> bool:
    """The [CALL-NOW] e-mail to the operator's own inbox (phone in full: a self-mail)."""
    if outcome.get("kind") != "call_now":
        return False
    from engine import desk_alerts
    phone = str(deal.get("agent_phone") or "")
    body = (f"{deal.get('street')} ({deal.get('state')}): the seller's net is {money(deal['seller_floor'])}, inside our ceiling.\n"
            f"Agent: {deal.get('agent_name') or 'listing agent'}  Phone: {phone or 'see the listing'}  E-mail: {deal.get('agent_email') or '-'}\n\n"
            f"{outcome['script']}")
    return desk_alerts.emit("SELLER-NET-CALL", f"{deal.get('street')}: seller net {money(deal['seller_floor'])}", body)


def mark_pass(deal_id: str | None, now: datetime) -> None:
    """The polite pass was drafted for this deal: never a second one (the 21-day check-in is the next touch)."""
    if not deal_id:
        return
    from engine import desk_state
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"].get(deal_id)
        if deal is not None:
            deal.setdefault("polite_pass_sent_at", now.isoformat())
            deal.setdefault("checkin_at", (now + timedelta(days=CHECKIN_DAYS)).isoformat())
