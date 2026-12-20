"""Which conversation deserves the operator's next call: close probability x expected spread / days to close.

Standard library only (the reply engine runs where the database stack may not). Every input is a fact someone stated or the desk already computed; a missing price
or ceiling gives a score of 0 with the reason, never a guess. The probabilities are judgment weights for ORDERING, not measured odds."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

EMD_CAPITAL = 1000.0                       # the operator's liquid earnest money (2026-12-03)
DEFAULT_DAYS = 21
MIN_FEE = 2500.0

BASE = 0.04                                # a person answered
UP = {"seller_number": 0.06, "wants_offer": 0.06, "access": 0.03, "vacant": 0.02, "motivated": 0.03}
DOWN = {"competing_offers": 0.5, "arv_unverified": 0.6, "no_buyer": 0.7, "stepped_back": 0.4, "under_contract": 0.1}      # multipliers
DEAD = {"no_assignment_no_double_close": "no assignment and no way to double close", "nonrefundable_emd": "asks for a non-refundable deposit",
        "opted_out": "asked us to stop", "sold": "sold"}


@dataclass
class Priority:
    score: float
    p_close: float
    spread: float
    days: int
    why: list[str] = field(default_factory=list)


def priority(facts: dict[str, Any]) -> Priority:
    """facts: price (their number, else the ask), max_buy (what an end buyer pays), days, emd_required and the boolean keys of UP / DOWN / DEAD."""
    days = max(7, int(facts.get("days") or DEFAULT_DAYS))
    why = [text for key, text in DEAD.items() if facts.get(key)]
    if float(facts.get("emd_required") or 0) > EMD_CAPITAL:
        why.append(f"deposit above the ${EMD_CAPITAL:,.0f} on hand")
    if why:
        return Priority(0.0, 0.0, 0.0, days, why)
    price, max_buy = facts.get("price"), facts.get("max_buy")
    if not price or not max_buy:
        return Priority(0.0, 0.0, 0.0, days, ["no price or no value on record: get it before ranking"])
    spread = float(max_buy) - float(price)
    p = BASE + sum(w for key, w in UP.items() if facts.get(key))
    reach = (float(max_buy) - MIN_FEE) / float(price)       # what we can contract at, against their number
    if reach < 0.75:
        return Priority(0.0, 0.0, max(0.0, spread), days, [f"our ceiling is {reach:.0%} of their number (under the 75% floor)"])
    p *= 1.0 if reach >= 1.0 else max(0.1, (reach - 0.75) / 0.25)
    for key, mult in DOWN.items():
        if facts.get(key):
            p *= mult
            why.append(key.replace("_", " "))
    if reach < 1.0:
        why.append(f"they must come down: our ceiling is {reach:.0%} of their number")
    spread = max(MIN_FEE if reach >= 0.9 else 0.0, spread)  # a close gap is still worth the minimum fee if negotiated
    p = round(min(p, 0.35), 3)
    return Priority(round(p * spread / days, 1), p, round(spread), days, why)


# What one reply says, from the reply engine's own scenario names.
SCENARIO_WEIGHT = {"READY-TO-SIGN": 100, "CALL-REQUIRED": 80, "PRICE_REQUEST": 60, "PRICE_FLOOR": 55, "ATTACHMENT_RECEIVED": 40, "AUTO_QUAL": 35,
                   "AMBIGUOUS": 25, "REVIEW": 25, "BUYER_REPLY": 20, "POF_REQUEST": 20, "TITLE_ADMIN": 50, "TITLE_LIEN": 15, "NO_ASSIGNMENTS": 5, "UNDER_CONTRACT": 3, "OPT_OUT": 0}


def reply_weight(scenario: str | None) -> int:
    """How soon a waiting reply should be read: higher first."""
    return SCENARIO_WEIGHT.get(str(scenario or "").upper(), 10)
