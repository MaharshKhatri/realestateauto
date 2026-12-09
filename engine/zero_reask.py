"""v5.6 item 22: zero re-ask. Facts already in the thread (the seller's net, occupancy, where the photos are, including "on Zillow / Realtor",
the rent, the condition) are read from every inbound message, and a draft whose question asks for one of them again is refused.

Only questions count: "Thanks, I see it's vacant." restates a fact and is fine; "Is it vacant or occupied?" asks it again.
"""
from __future__ import annotations

import re
from typing import Iterable

from engine import deal_ledger

# fact name in deal_ledger.facts() -> a question asking for it
ASKS = {
    # the seller's own number; never the lender's ("the lowest number the lender has approved" is a short-sale question)
    "price_floor": re.compile(r"\b(?:net|bottom line|lowest (?:number|price)(?![^?]{0,25}\b(?:lender|bank|approv))|least the seller|"
                              r"seller(?:'s)? (?:number|price)|what (?:does|would|will) the seller (?:need|want|take|accept))\b", re.I),
    "occupancy": re.compile(r"\b(?:vacant|occupied|tenants?|anyone living|who(?:'s| is) living|lives? there|empty)\b", re.I),
    "photos_available": re.compile(r"\b(?:photos?|pictures?|pics?|video|walk-?through video)\b", re.I),
    "monthly_rent": re.compile(r"\b(?:rent|rents|rental income|lease amount)\b", re.I),
    "systems_condition": re.compile(r"\b(?:roof|furnace|hvac|water heater|mechanicals|plumbing|electrical|foundation|condition|repairs?)\b", re.I),
}
SAME_FACT = {"photos_external": "photos_available"}


def known(texts: Iterable[str], facts: dict | None = None) -> set[str]:
    """Fact names already answered: stored facts plus everything the inbound texts state."""
    out = {SAME_FACT.get(k, k) for k, v in (facts or {}).items() if v}
    for text in texts:
        out |= {SAME_FACT.get(k, k) for k, v in deal_ledger.facts(str(text or "")).items() if v}
    return out & set(ASKS)


def questions(draft: str) -> list[str]:
    """The sentences of `draft` that are questions."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", str(draft or "")) if s.strip().endswith("?")]


def reask(draft: str, texts: Iterable[str] = (), facts: dict | None = None) -> str:
    """The first known fact the draft asks for again ("" when none)."""
    have = known(texts, facts)
    for q in questions(draft):
        for name in (n for n in ASKS if n in have):
            if ASKS[name].search(q):
                return name
    return ""
