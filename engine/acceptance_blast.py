"""v5.8 item 2: every accepted deal goes straight to the metro's verified buyers.

Buyer-first pricing (deal_ledger.buyer_first_block, v5.6) already keeps every written seller number at or under the best CONFIRMED buyer number
less $5K. Once the seller side accepts our number, the deal goes out in an instant metro blast (the metro teaser: city, beds / baths when
known, condition words and a $25K price band; never a street, ZIP, agent or exact price before "Confirmed"), a second blast 24 hours later
(to buyers matched since, under the same gates), and, when fewer than 3 buyers replied by then, a buyer-list growth pass for that metro
(anthropic_dispo_brain.refill_metro_buyers, which blasts the new buyers). Every gate of dispatch_metro_buyer_blast still applies, including
METRO_BLAST_ENABLED and the state's buyer-marketing rule.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from engine import desk_state, money_safety

SECOND_BLAST = timedelta(hours=24)
MIN_BUYER_REPLIES = 3
RETRY = timedelta(hours=1)


def blasts(key: str, deal: dict[str, Any], now: datetime) -> dict[str, int]:
    """Item 2: an accepted deal goes to the metro's verified buyers at once, again at 24 h, and grows the metro's buyer list when
    fewer than 3 buyers replied by then. The teaser and every gate are the metro blast's own (no street, ZIP, agent or exact price)."""
    from engine import anthropic_dispo_brain as brain
    out = {"blasts": 0, "second_blasts": 0, "list_growth": 0}
    from engine.deal_underwriting import is_viable_for_buyer_blast
    if not is_viable_for_buyer_blast(deal, now=now)[0]:
        return out
    accepted = datetime.fromisoformat(deal["accepted_at"])
    if not deal.get("acceptance_blast_at"):
        # v6.5: the stored shortlist goes first, at once (no retry wait); the metro blast follows for everyone else. The hourly retry
        # below only applies when there is no shortlist to send to.
        from engine import buyer_shortlist
        try:
            shortlisted = buyer_shortlist.blast(key, now)
        except Exception:                                             # noqa: BLE001 - the metro blast still goes
            shortlisted = 0
        tried = deal.get("acceptance_blast_try")
        if not shortlisted and tried and now - datetime.fromisoformat(tried) < RETRY:   # nobody matched (or the switch is off): hourly
            return out
        metro = brain.dispatch_metro_buyer_blast(key, now, accepted=True)
        if metro or shortlisted:
            out["blasts"] = 1
            _mark(key, acceptance_blast_at=now.isoformat())
        else:
            _mark(key, acceptance_blast_try=now.isoformat())
        if now - accepted < SECOND_BLAST:
            return out
    if now - accepted >= SECOND_BLAST and not deal.get("acceptance_second_blast_at"):
        if brain.dispatch_metro_buyer_blast(key, now, accepted=True):
            out["second_blasts"] = 1
        replies = sum(1 for b in (deal.get("buyers") or {}).values() if b.get("interested") and not b.get("withdrawn"))
        extra = {"acceptance_second_blast_at": now.isoformat()}
        if replies < MIN_BUYER_REPLIES and (deal.get("city") or deal.get("market")):
            extra["metro_discovery_due"] = now.isoformat()                # refill_metro_buyers grows the list, then blasts again
            out["list_growth"] = 1
        _mark(key, **extra)
    return out


def _mark(key: str, **fields: Any) -> None:
    from engine import deal_ledger
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        if current := data["deals"].get(key):
            current.update(fields)


money_safety._blasts = blasts                                         # the money-safety tick runs the blasts
