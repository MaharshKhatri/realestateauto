"""Which state a house is in, and the state-specific words every offer, LOI and script uses (NJ / PA / NY).

The desk was built for New Jersey; the 2026-11-15 tri-state expansion adds Eastern Pennsylvania and Downstate New York.
A property's state is `Property.state_code` when the harvest set it, else its ZIP (USPS ranges: NJ 07xxx-08xxx, PA
150xx-196xx, NY 100xx-149xx), else New Jersey (every record before the expansion is a NJ parcel).

What differs, and why (sources in config/nj_deal_costs.yaml `states:` and CLAUDE.md "Tri-state expansion"):

* **New Jersey**: the 3-business-day attorney review (N.J. State Bar v. N.J. Ass'n of Realtor Boards, 1983), then a
  10-business-day inspection; the seller pays the Realty Transfer Fee; the contract may be assigned (disclosed).
* **Pennsylvania**: no attorney-review custom; the offer carries a 10-business-day inspection and due-diligence
  contingency with full termination and deposit refund. Since Act 52 of 2024 (effective 2025-01-04) marketing an
  equitable interest in residential property for a fee is a licensed activity, and Philadelphia also licenses
  residential wholesalers (Phila. Code, eff. 2021), so a Pennsylvania offer is never assignable: the operator buys
  directly, alone or in a disclosed joint-venture entity the operator is a member of (one deed, one transfer tax).
* **New York**: the seller's attorney drafts the contract and the buyer's attorney reviews it; the offer is subject to
  that contract and a 10-business-day physical inspection before contract execution.
"""
from __future__ import annotations

from typing import Any

STATES = ("NJ", "PA", "NY")
NAMES = {"NJ": "New Jersey", "PA": "Pennsylvania", "NY": "New York"}


def state_for_zip(zip_code: Any) -> str | None:
    """USPS ZIP prefix -> NJ / PA / NY (None for anything else or no ZIP)."""
    z = str(zip_code or "").strip()[:5]
    if len(z) < 3 or not z[:3].isdigit():
        return None
    p = int(z[:3])
    if 70 <= p <= 89:
        return "NJ"
    if 150 <= p <= 196:
        return "PA"
    if 100 <= p <= 149:
        return "NY"
    return None


def normalize(code: Any) -> str | None:
    c = str(code or "").strip().upper()
    if c in STATES:
        return c
    for k, v in NAMES.items():
        if c == v.upper():
            return k
    return None


def property_state(prop: Any) -> str:
    """The state a property is in: its stored state_code, else its ZIP, else New Jersey."""
    if prop is None:
        return "NJ"
    return (normalize(getattr(prop, "state_code", None)) or state_for_zip(getattr(prop, "zip_code", None))
            or state_for_zip(getattr(prop, "_listing_zip", None)) or "NJ")


def lead_state(lead: Any) -> str:
    return property_state(getattr(lead, "property", None)) if lead is not None else "NJ"


def name(state: str | None) -> str:
    return NAMES.get(normalize(state) or "NJ", "New Jersey")


def assignable(state: str | None) -> bool:
    """May the purchase contract be assigned (disclosed)? Not in Pennsylvania (Act 52 of 2024: a licensed activity)."""
    return (normalize(state) or "NJ") != "PA"


def review_words(state: str | None) -> str:
    """What our opener asks about: NJ contracts sit in attorney review; elsewhere they are simply under contract."""
    return "attorney review" if (normalize(state) or "NJ") == "NJ" else "under contract"


def follow_terms(state: str | None) -> tuple[str, ...]:
    """The terms lines under a priced offer (engine/offer_math.FOLLOW_TERMS is the NJ set)."""
    st = normalize(state) or "NJ"
    cash = "Cash, as-is: no mortgage or appraisal contingency, no repairs or credits asked of the seller."
    if st == "PA":
        return (cash,
                "A 10-business-day inspection and due-diligence contingency with full termination rights and the "
                "deposit refunded if I cancel inside it.",
                "I buy directly, in my own name or a joint-venture entity I'm a member of, so there's one deed and one "
                "transfer tax; the contract is not assigned.",
                "Transfer tax split as customary; closing at a Pennsylvania title company on the seller's timeline.")
    if st == "NY":
        return (cash,
                "Subject to a formal contract drafted by the seller's attorney and reviewed and approved by my attorney, "
                "and a 10-business-day physical inspection before contract execution.",
                "Closing at a New York title closing on the seller's timeline, as soon as the attorneys finish.")
    return ()


def contract_terms_line(state: str | None) -> str:
    """One sentence for the e-mail Offer Summary on how the contract works in that state."""
    st = normalize(state) or "NJ"
    if st == "PA":
        return ("The agreement of sale includes a 10-business-day inspection and due-diligence contingency with full "
                "termination rights and a refund of the deposit.")
    if st == "NY":
        return ("Subject to a formal contract drafted by the seller's attorney and reviewed and approved by my attorney, "
                "and a 10-business-day physical inspection before contract execution.")
    return "The agreement of sale includes a 3-business-day attorney review and a 10-business-day inspection period."


def agent_rules_words(state: str | None) -> str:
    """'NJ rules' / 'Pennsylvania rules' / 'New York rules' in the unrepresented-buyer line."""
    st = normalize(state) or "NJ"
    return "NJ rules" if st == "NJ" else f"{NAMES[st]} rules"


def cold_hold(prop: Any) -> str | None:
    """Why a property's listing agent gets no cold e-mail, or None (operator 2026-11-15: Philadelphia city proper,
    ZIPs 191xx, is on hold: its 4.578% transfer tax and the city's Residential Property Wholesaler License; the
    Pennsylvania volume goes to the Lehigh Valley and the suburbs). `outreach.cold_hold_zip_prefixes` in settings.
    Replies to an agent who already wrote back are never held."""
    from core.config import settings
    prefixes = [str(x) for x in ((settings().get("outreach") or {}).get("cold_hold_zip_prefixes") or []) if str(x)]
    z = str(getattr(prop, "zip_code", None) or "").strip()
    for pre in prefixes:
        if z.startswith(pre):
            return (f"Philadelphia city (ZIP {z}): cold openers on hold" if pre.startswith("191")
                    else f"ZIP {z}: cold openers on hold")
    return None
