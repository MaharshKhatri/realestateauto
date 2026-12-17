"""v8.2: the per-deal fact ledger every reply writer sees (e-mail reply_brain, SMS negotiator).

One deterministic dict built from the deal record only (no model, no message text): what is known (roof / HVAC / water heater, occupancy, the
ask, the seller's floor, MLS status, photos online), what we already sent (a written offer with its price and time, proof of funds) and the
buyer price. The writers are told to answer the direct question first, never ask a fact listed here, never say an offer or proof of funds
"will follow" once it went out, and end with one concrete next step. `problems` is the code check behind the last two rules.
"""
from __future__ import annotations

import re
from typing import Any

ENABLED = True                       # conftest pins this off for fixtures written before v8.2

RULES = ("Answer their direct question in the first sentence. Never ask for anything listed in fact_ledger.known. Never say an offer or "
         "proof of funds will follow, is coming or was not sent when fact_ledger.sent says it went out. End with one concrete next step.")

_SYSTEMS = ("roof", "roof_age", "hvac", "furnace", "furnace_age", "water_heater", "water_heater_age", "electrical", "plumbing", "foundation",
            "occupancy", "occupied", "vacant", "tenant", "rent", "lease", "beds", "baths", "sqft", "condition", "repairs", "timeline",
            "motivation")

POF_NOT_SENT = re.compile(
    r"(?i)\b(?:proof of funds|pof|funds letter|bank letter)\b[^.?!\n]{0,60}?\b(?:will follow|to follow|is coming|coming (?:shortly|soon|over|later)|"
    r"on (?:its|the) way|(?:has|have)n'?t|not (?:yet )?(?:been )?(?:sent|emailed))\b|"
    r"\b(?:I'?ll|I will|will|going to) (?:email|send|get) (?:you )?(?:the |our |my |a )?(?:proof of funds|pof)\b")


def _first(*values: Any) -> Any:
    for v in values:
        if v not in (None, "", [], {}):
            return v
    return None


def build(deal: dict[str, Any] | None, *, buyer: bool = False) -> dict[str, Any]:
    deal = deal if isinstance(deal, dict) else {}
    facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
    known: dict[str, Any] = {}
    for key in _SYSTEMS:
        v = _first(facts.get(key), deal.get(key))
        if v is not None:
            known[key] = v
    for key, *src in (("asking_price", "ask", "list_price", "asking_price"), ("seller_floor", "price_floor"),
                      ("mls_status", "mls_status", "listing_status")):
        v = _first(*(facts.get(s) for s in src), *(deal.get(s) for s in src))
        if v is not None:
            known[key] = v
    intel = deal.get("listing_intel") if isinstance(deal.get("listing_intel"), dict) else {}
    if intel.get("status") and "mls_status" not in known:
        known["mls_status"] = intel["status"]
    photos = bool(deal.get("photos_online") or facts.get("photos_online") or int(intel.get("photo_count") or 0) >= 3)
    if photos:
        known["photos_online"] = True
    sent: dict[str, Any] = {}
    if deal.get("written_offer_sent") or deal.get("written_offer_sent_at"):
        sent["written_offer"] = {"price": deal.get("written_offer_price"), "at": deal.get("written_offer_sent_at")}
    if deal.get("pof_sent") or deal.get("pof_sent_at"):
        sent["proof_of_funds"] = {"at": deal.get("pof_sent_at")}
    from engine import deal_ledger
    offers = deal_ledger.offers_made(deal)
    out = {"known": known, "sent": sent, "rules": RULES}
    if offers:
        out["last_offer"] = offers[-1]
    if buyer and deal.get("buyer_price"):                      # never our buyer price on a seller thread
        out["buyer_price"] = deal.get("buyer_price")
    return out


def problems(body: str, deal: dict[str, Any] | None) -> list[str]:
    """The code checks behind RULES that no other gate already makes (the written-offer "will follow" check is offer_ladder.self_audit's)."""
    if not ENABLED or not isinstance(deal, dict):
        return []
    out = []
    if (deal.get("pof_sent") or deal.get("pof_sent_at")) and POF_NOT_SENT.search(body or ""):
        out.append("says proof of funds will follow, but it was already sent")
    return out
