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


# v8.1 (2026-12-16): the listing itself answers questions too: "vacant", "tenant occupied", "new roof and furnace" in the public description
# were asked again (three threads). reask(..., listing=<the deal's description / remarks>) counts what the
# listing states as known (its condition, occupancy, rent and photos; never a seller's number, which a listing can't state).
LISTING_AWARE = True


def listing_text(deal: dict | None) -> str:
    deal = deal or {}
    listing = deal.get("listing") if isinstance(deal.get("listing"), dict) else {}
    parts = [deal.get(k) for k in ("description", "remarks", "public_remarks", "listing_description")]
    parts += [listing.get(k) for k in ("description", "remarks", "public_remarks")]
    return " ".join(str(p) for p in parts if p)


def known(texts: Iterable[str], facts: dict | None = None, listing: str = "") -> set[str]:
    """Fact names already answered: stored facts plus everything the inbound texts (and, v8.1, the listing) state."""
    out = {SAME_FACT.get(k, k) for k, v in (facts or {}).items() if v}
    if LISTING_AWARE and listing:
        out |= {SAME_FACT.get(k, k) for k, v in deal_ledger.facts(str(listing)).items() if v and k != "price_floor"}
    for text in texts:
        out |= {SAME_FACT.get(k, k) for k, v in deal_ledger.facts(str(text or "")).items() if v}
    return out & set(ASKS)


def questions(draft: str) -> list[str]:
    """The sentences of `draft` that are questions."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", str(draft or "")) if s.strip().endswith("?")]


def reask(draft: str, texts: Iterable[str] = (), facts: dict | None = None, listing: str = "") -> str:
    """The first known fact the draft asks for again ("" when none)."""
    have = known(texts, facts, listing)
    for q in questions(draft):
        for name in (n for n in ASKS if n in have):
            if ASKS[name].search(q):
                return name
    return ""
