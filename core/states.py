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

import re
from typing import Any

STATES = ("NJ", "PA", "NY")
# 2026-11-19 national fast-close engine (engine/state_rules.py, config/state_profiles.yaml): five more sellable states
# and three blocked ones (IL, OK, SC: anti-wholesaling). `STATES` stays the original tri-state set.
NEW_STATES = ("FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS")      # WI, MS added 2026-11-27 (send gate: WI allowed / MS inquiry-only, attorney pending)
BLOCKED_STATES = ("IL", "OK", "SC")
ALL_STATES = STATES + NEW_STATES + BLOCKED_STATES
NAMES = {"NJ": "New Jersey", "PA": "Pennsylvania", "NY": "New York", "FL": "Florida", "TX": "Texas", "GA": "Georgia",
         "OH": "Ohio", "IN": "Indiana", "NC": "North Carolina", "WI": "Wisconsin", "MS": "Mississippi", "IL": "Illinois", "OK": "Oklahoma", "SC": "South Carolina"}
# USPS 3-digit ZIP prefixes (inclusive ranges). 733 is the IRS Austin center (TX, inside the Oklahoma block); 885 is
# El Paso (TX); 340 is the Armed Forces Americas block (not Florida). Source: USPS ZIP prefix assignments.
_ZIP_RANGES: tuple[tuple[int, int, str], ...] = (
    (70, 89, "NJ"), (100, 149, "NY"), (150, 196, "PA"),
    (270, 289, "NC"), (290, 299, "SC"), (300, 319, "GA"), (398, 399, "GA"),
    (320, 339, "FL"), (341, 342, "FL"), (344, 344, "FL"), (346, 347, "FL"), (349, 349, "FL"),
    (430, 459, "OH"), (460, 479, "IN"), (530, 549, "WI"), (386, 397, "MS"), (600, 629, "IL"),
    (730, 732, "OK"), (734, 749, "OK"), (733, 733, "TX"), (750, 799, "TX"), (885, 885, "TX"),
)

_ZIP_RE = re.compile(r"^(\d{5})(?:-?\d{4})?$")


def state_for_zip(zip_code: Any) -> str | None:
    """USPS ZIP prefix -> state code for NJ / NY / PA and the national set (FL TX GA OH IN, blocked IL OK SC); None for
    anything else or no ZIP. Exactly five digits (ZIP+4 is stripped): a NJ ZIP that lost its leading zero ("7501") is
    unknown, never Texas. NJ / NY / PA results are unchanged from the tri-state release."""
    m = _ZIP_RE.match(str(zip_code or "").strip())
    if not m:
        return None
    p = int(m.group(1)[:3])
    for lo, hi, st in _ZIP_RANGES:
        if lo <= p <= hi:
            return st
    return None


def normalize(code: Any) -> str | None:
    """Two-letter code from a code or a state name (any of the 11 states the desk knows); None otherwise."""
    c = str(code or "").strip().upper()
    if c in ALL_STATES:
        return c
    for k, v in NAMES.items():
        if c == v.upper():
            return k
    return None


def property_state(prop: Any) -> str:
    """The state a property is in: its stored state_code, else its ZIP, else New Jersey (legacy records: blank state_code and
    no known ZIP). An explicit state_code the desk does not know (CA, "Ill.", ...) is returned as is, never silently treated
    as New Jersey: engine/state_rules.check_state then refuses it."""
    if prop is None:
        return "NJ"
    raw = str(getattr(prop, "state_code", None) or "").strip().upper()
    if raw:
        # an explicit state_code the desk does not recognise ("Ill.", "Okla", "S.C.", "CA") is returned as typed, whatever the
        # ZIP says: engine/state_rules.check_state refuses it. Only a blank state_code falls back to the ZIP, then to NJ.
        return normalize(raw) or raw
    return (state_for_zip(getattr(prop, "zip_code", None)) or state_for_zip(getattr(prop, "_listing_zip", None)) or "NJ")


def lead_state(lead: Any) -> str:
    return property_state(getattr(lead, "property", None)) if lead is not None else "NJ"


def name(state: str | None) -> str:
    return NAMES.get(normalize(state) or "NJ", "New Jersey")


def assignable(state: str | None) -> bool:
    """May the purchase contract be assigned (disclosed)? Not in Pennsylvania (Act 52 of 2024: a licensed activity),
    never in a blocked state, and elsewhere as the state's profile says."""
    st = normalize(state) or "NJ"
    if st == "PA" or st in BLOCKED_STATES:
        return False
    if st in NEW_STATES:
        from engine import state_rules
        return state_rules.profile(st).assignable
    return True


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
    if st in NEW_STATES:
        return _profile_terms(st, cash)
    return ()


def _profile_terms(st: str, cash: str) -> tuple[str, ...]:
    """The terms lines for FL / TX / GA / OH / IN (config/state_profiles.yaml): no attorney review, a short inspection
    with the deposit refunded, a title-company / closing-attorney close inside the state's fast window."""
    from engine import state_rules
    p = state_rules.profile(st)
    closer = f"a {p.name} closing attorney" if st in ("GA", "NC") else f"a {p.name} title company"
    lines = [cash,
             f"A {p.inspection_days}-day inspection period with the deposit fully refunded if I cancel inside it.",
             f"Closing at {closer} in {p.close_days_min}-{p.close_days_max} days, or on the seller's date."]
    disclosure = state_rules.disclosure_line(st)
    if disclosure:
        lines.append(disclosure)
    return tuple(lines)


def contract_terms_line(state: str | None) -> str:
    """One sentence for the e-mail Offer Summary on how the contract works in that state."""
    st = normalize(state) or "NJ"
    if st == "PA":
        return ("The agreement of sale includes a 10-business-day inspection and due-diligence contingency with full "
                "termination rights and a refund of the deposit.")
    if st == "NY":
        return ("Subject to a formal contract drafted by the seller's attorney and reviewed and approved by my attorney, "
                "and a 10-business-day physical inspection before contract execution.")
    if st in NEW_STATES:
        from engine import state_rules
        p = state_rules.profile(st)
        disclosure = state_rules.disclosure_line(st)
        return (f"The purchase contract is the {p.contract_type}, with a {p.inspection_days}-day inspection period and a "
                "refund of the deposit if I cancel inside it; there is no attorney-review period." +
                (" " + disclosure if disclosure else ""))
    return "The agreement of sale includes a 3-business-day attorney review and a 10-business-day inspection period."


# -- state-aware contract / deposit / review wording (2026-11-19, audit M-P1-6 and the FL / TX / GA / OH / IN negotiator gap) --
# NJ attorney review (3 business days) is New Jersey's own custom: "attorney review", "attorney-review rider" and "the seller's
# attorney can start review" never go to an agent in any other state. Each helper returns the NJ wording unchanged for NJ
# (and for a missing state: every legacy record is a NJ parcel) and the profile's words elsewhere
# (config/state_profiles.yaml: contract_type, inspection_days, attorney_review).
_SHORT_CONTRACT = {"FL": "FAR/BAR As-Is contract", "TX": "TREC contract", "GA": "Georgia purchase and sale agreement",
                   "OH": "Ohio purchase agreement", "IN": "Indiana purchase agreement"}


def _state_profile(st: str) -> Any:
    from engine import state_rules
    try:
        return state_rules.profile(st)
    except ValueError:
        return None


def attorney_review_applies(state: str | None) -> bool:
    """Does an attorney-review period (or the attorneys' approval of the contract) exist in this state, per its profile?"""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return True
    p = _state_profile(st)
    return bool(p is not None and p.attorney_review)


def inspection_words(state: str | None) -> str:
    """'a 7-day inspection period' / 'a 10-business-day due-diligence period' (the period the offer's refund runs on)."""
    st = normalize(state) or "NJ"
    if st in ("NJ", "NY", "PA"):
        return "a 10-business-day inspection period" if st != "PA" else "a 10-business-day due-diligence period"
    p = _state_profile(st)
    return f"a {p.inspection_days}-day inspection period" if p is not None else "an inspection period"


def contract_paper_words(state: str | None) -> str:
    """What follows 'I'll send the written offer at that number today, ...' once the seller agrees."""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return ("on your contract with a short attorney-review rider, so the seller's attorney can start review")
    if st == "NY":
        return "so the seller's attorney can draft the contract of sale for my attorney to approve"
    if st == "PA":
        return "on your agreement of sale, with a 10-business-day due-diligence period"
    p = _state_profile(st)
    name = _SHORT_CONTRACT.get(st) or (p.contract_type if p is not None and p.contract_type else "purchase contract")
    return f"on the {name} with {inspection_words(st)}"


def contract_paper_action(state: str | None) -> str:
    """The operator-facing 'next paper' line (actions list)."""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return "Ask the agent for the seller's contract and attach the attorney-review rider (purchasing entity)."
    return f"Ask the agent for the seller's contract ({contract_paper_words(st)})."


def walk_after_words(state: str | None) -> str:
    """'once attorney review ends' for NJ; the other states' walkthrough happens inside the inspection period."""
    return "once attorney review ends" if (normalize(state) or "NJ") == "NJ" else "inside the inspection period"


def coordinate_question(state: str | None) -> str:
    st = normalize(state) or "NJ"
    if st in ("NJ", "NY"):
        return "Which attorney is the seller using, so ours can coordinate?"
    return ("Which closing attorney is the seller using, so we can coordinate the close?" if st == "GA" else
            "Which title company is the seller using, so we can coordinate the close?")


def fall_out_words(state: str | None) -> str:
    """'If it falls out in <this> I'd appreciate the first call'."""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return "review or inspection"
    return "contract or inspection" if st == "NY" else "the inspection period"


def fall_out_actions_words(state: str | None) -> str:
    st = normalize(state) or "NJ"
    return "attorney review and inspection" if st == "NJ" else ("contract and inspection" if st == "NY"
                                                                else "the inspection period")


def pof_confirm_words(state: str | None) -> str:
    """Who confirms proof of funds, and when (it comes with the signed contract)."""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return "the seller's attorney confirms it during attorney review"
    if st == "NY":
        return "the seller's attorney can confirm it before the contract is signed"
    return f"the seller's side can confirm it during {inspection_words(st)}"


def named_before_words(state: str | None) -> str:
    """When the purchasing entity is named ('before attorney review ends' in NJ)."""
    return "before attorney review ends" if (normalize(state) or "NJ") == "NJ" else "before the contract is signed"


def deposit_terms(state: str | None) -> str:
    """When the deposit is paid and how it is protected (the tiered amount comes from contracts.deposit_for)."""
    st = normalize(state) or "NJ"
    if st == "NJ":
        return "paid after attorney review"
    if st == "NY":
        return "paid when the formal contract of sale is signed, after the inspection period"
    return f"held in escrow and fully refundable if I cancel inside {inspection_words(st)}"


def ask_first_terms(state: str | None) -> str:
    """The tail of the ask-first note's terms line ('Cash, as-is, no mortgage or appraisal contingency; <this>')."""
    st = normalize(state) or "NJ"
    if st == "PA":
        return "a 10-business-day inspection and due-diligence period."
    if st == "NY":
        return "an attorney-drafted contract and a 10-business-day inspection."
    if st == "NJ":
        return "attorney review and an inspection period."
    return f"{inspection_words(st)}, and no attorney-review period."


def occupancy_rules_words(state: str | None) -> str:
    """The no-price note's 'rules for owner-occupants' (NJ foreclosure-rescue rules only for NJ)."""
    st = normalize(state) or "NJ"
    return {"NY": "New York's home-equity theft rules", "PA": "foreclosure-rescue rules",
            "NJ": "NJ foreclosure-rescue rules"}.get(st, "state foreclosure-rescue rules")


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
