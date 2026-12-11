"""One firm offer per lead: the single number every surface states (learned 2026-11-03).

The operator asked for offers that are "final and on the record", as high as the numbers allow (they accept a
$5,000-$10,000 fee), and never insulting. An audit found the e-mail, the LOI, the call script, the battle card and the
negotiator could each state a different number for the same house, and that a "final" number could rest on an
estimated living area, two-year-old comps or an ARV above every comp. This module is now the only place that decides:

* buyer_max: what a local rehabber can pay and still clear 15% / the profit floor (engine/quant_pricing.py, unchanged);
* final  = buyer_max - fees.min_fee ($5,000): our best and final, never above the ask;
* offer  = buyer_max - fees.target_fee ($10,000), at most 90% of the ask: the one number in writing (no anchor
  discount, no ranges). The only move left is one step to the final;
* FRFPA-covered leads never go below the 82% floor; a floor above the final means no offer;
* a listed foreclosure opens at the payoff when that sits between offer and final; a payoff above the final is a
  lender short sale (no firm number from us).

The tier decides what goes out:

* "firm"      the final reaches `outreach.min_list_to_mao_75` (80%) of the ask AND every certainty check passes:
              a priced e-mail / LOI / call with the one number;
* "ask_first" the final reaches `outreach.ask_first_min_reach` (65%) of the ask, or a certainty check failed: no
              number from us; we ask what the seller needs and accept anything at or under the final;
* "skip"      too far from the ask, a no-offer verdict, or a broken valuation: no outreach.

Certainty checks (a price is stated only when all hold): pre-flight not HOLD; living area on record; the median comp
sold within `firm.max_comp_age_months`; the ARV no more than 5% above the highest comp; not a renovated / move-in-ready
retail listing; unit count confirmed for 2-4 families; no presumed owner-occupied foreclosure (FRFPA) without
confirmed occupancy.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from core.config import settings

# Bump when the pricing rules change (fees, rehab tiers, buyer economics): the cloud desk then re-prices every stored
# valuation before it sends anything (engine/cloud_desk.py::_work), so no e-mail goes out on numbers from the old rules.
PRICING_VERSION = "2026-11-03.firm1"
NO_OFFER_VERDICTS = {"EQUITY_RESCUE_REFERRAL", "FRFPA_BLOCKED", "PASS", "SHORT_SALE_ONLY"}
RETAIL = re.compile(r"\b(move[- ]in[- ]ready|fully renovated|newly renovated|completely renovated|recently renovated|"
                    r"totally renovated|gut renovated|renovated|updated|remodeled|brand[- ]new|turn[- ]?key|pristine|"
                    r"immaculate|meticulously|beautifully maintained|well[- ]maintained|lovingly maintained|"
                    r"stunning|gorgeous|showstopper|like new|mint condition|new construction|newly built|"
                    r"new development|pre-construction|to be built)\b", re.I)
DISTRESS = re.compile(r"\b(as[- ]is|cash only|cash buyers?|investor special|investors? only|calling all investors|handyman|fixer|tlc|needs? (some |a little |lots of )?"
                      r"(work|updating|updates|renovation|rehab|repairs?|tlc)|bring your (vision|imagination|ideas|"
                      r"contractor)|contractor special|estate sale|executor|fire damage|water damage|mold|foundation|"
                      r"gut|rehab|tear ?down|no fha|203k|in need of|sold as[- ]is|short sale|bank[- ]owned|reo)\b", re.I)
FOLLOW_TERMS = (
    "Cash, as-is: no mortgage or appraisal contingency, no repairs or credits asked of the seller.",
    "3-business-day attorney review, then a 10-business-day inspection period that includes an oil-tank sweep.",
    "The price assumes no underground oil tank and no open permits or code violations. If the inspection finds one, "
    "the seller removes or closes it (NJDEP closure) or the removal quote is held in escrow; the price itself stays.",
    "Closing on the seller's timeline, as soon as 21 days after attorney review.",
)


def _cfg() -> dict[str, Any]:
    return dict(settings().get("firm") or {})


def _floor100(x: float) -> float:
    return math.floor(x / 100.0) * 100.0


def _ceil100(x: float) -> float:
    return math.ceil(x / 100.0) * 100.0


def fees() -> tuple[float, float]:
    from engine.quant_pricing import costs
    f = costs().get("fees") or {}
    min_fee = float(f.get("min_fee", 5000))
    return min_fee, max(float(f.get("target_fee", 10000)), min_fee)


# Partner buyout fee tiers (operator 2026-11-18, Prompt 4 item 4.2; waterfall revised 2026-11-19): the co-principal JV
# release a partner pays at closing scales with the deal's pre-fee projected net profit P_gross (the end buyer's profit at our
# contract price). This is the fee a PARTNER sees in a memo / teaser; the seller-side offer math (`fees()`: buyer max - target
# fee) is unchanged. One $5,000 step down (never under $5,000) while the end buyer would miss 18% ROI or, when the ARV is
# known, the ARV-scaled profit floor (state_rules.profit_floor: $20K / $25K / $35K / $45K).
MIN_BUYOUT_FEE = 1_000          # v7.1 (operator 2026-12-11): any fee of $1K or more is a deal; steps 5K, then 2.5K, then 1K
BUYOUT_LOW_STEPS = (5_000, 2_500, 1_000)


def buyout_fee(p_gross: float, roi_at: Any = None, *, locked: float | None = None, min_roi: float = 0.18,
               arv: float | None = None) -> float:
    """The partner buyout fee: `locked` when one was already quoted, else the P_gross tier ($10K under $90K, $15K to
    $130K, $20K to $175K, $25K above), stepped down $5K at a time (min $5K) while the buyer at that fee misses the gate.

    `roi_at(fee)` returns the end buyer's ROI as a number, or an object with `.roi` and `.profit` (a
    `quant_pricing.BuyerEconomics`). The gate is ROI >= `min_roi`, and, when `arv` is given and `roi_at` also returns the
    profit, profit >= `state_rules.profit_floor(arv)` (the ARV-scaled floor). Passing a bare ROI skips the profit half."""
    if locked:
        return float(locked)
    if p_gross < 90_000:
        fee = 10_000
    elif p_gross <= 130_000:
        fee = 15_000
    elif p_gross <= 175_000:
        fee = 20_000
    else:
        fee = 25_000
    pfloor: float | None = None
    if arv is not None:
        from engine import state_rules
        pfloor = state_rules.profit_floor(arv)

    def clears(f: float) -> bool:
        got = roi_at(f)
        roi = float(getattr(got, "roi", got))
        if roi < min_roi:
            return False
        profit = getattr(got, "profit", None)
        return not (pfloor is not None and profit is not None and float(profit) < pfloor)

    while roi_at is not None and fee > MIN_BUYOUT_FEE and not clears(fee):
        lower = [s for s in BUYOUT_LOW_STEPS if s < fee and s >= MIN_BUYOUT_FEE]
        fee = fee - 5_000 if fee - 5_000 >= 5_000 else (max(lower) if lower else MIN_BUYOUT_FEE)
    return float(max(fee, MIN_BUYOUT_FEE))


STRETCH_FEE = 25_000        # the top tier: the most a partner is ever quoted


def stretch_fee(default_fee: float, at: Any, *, cap: float = STRETCH_FEE, min_roi: float = 0.15,
                min_profit: float = 45_000) -> float:
    """The "stretch" quote for a deal competing buyers are bidding up (operator 2026-11-18: a default price and a higher
    stretch price quoted to competing buyers): the highest fee in $5,000 steps above `default_fee`, up to `cap`,
    at which the end buyer still clears `min_roi` and `min_profit`. `at(fee)` returns (roi, profit). The default fee
    when no higher step passes: a stretch never breaks the buyer's floor."""
    best = float(default_fee)
    fee = best + 5_000
    while fee <= cap:
        roi, profit = at(fee)
        if float(roi) < min_roi or float(profit) < min_profit:
            break
        best = fee
        fee += 5_000
    return best


def listing_for(session: Any, lead: Any) -> Any:
    """The MLS listing behind a lead: the one its STALE_LISTING / ACTIVE_LISTING signal names (a wrong-parcel link
    included), else the property's newest listing."""
    from db.models import Listing
    p = lead.property
    refs = [sg.source_ref for sg in p.signals if sg.signal_type in ("STALE_LISTING", "ACTIVE_LISTING") and sg.source_ref]
    if session is not None and refs:
        lst = session.scalar(select(Listing).where(Listing.source_ref.in_(refs)).limit(1))
        if lst is not None:
            return lst
    return max(p.listings, key=lambda x: x.last_seen_at or datetime.min, default=None)


def listing_text(session: Any, lead: Any) -> str:
    lst = listing_for(session, lead)
    return str(getattr(lst, "description", "") or "") if lst is not None else ""


def condition(session: Any, lead: Any) -> str:
    """'fixer' (the listing says as-is / needs work / estate ...), 'retail' (move-in-ready / renovated / new, no
    distress words), 'unknown' (no description, or neither)."""
    text = listing_text(session, lead)
    if not text:
        return "unknown"
    if DISTRESS.search(text):
        return "fixer"
    return "retail" if RETAIL.search(text) else "unknown"


def distress_words(session: Any, lead: Any, limit: int = 3) -> list[str]:
    text = listing_text(session, lead)
    seen: list[str] = []
    for m in DISTRESS.finditer(text or ""):
        w = m.group(0).lower()
        if w not in seen:
            seen.append(w)
    return seen[:limit]


def _months(d: Any, today: date) -> float | None:
    try:
        return (today - date.fromisoformat(str(d)[:10])).days / 30.4
    except (TypeError, ValueError):
        return None


@dataclass
class FirmOffer:
    tier: str                                  # firm / ask_first / skip
    offer: float | None = None                 # the one number in writing (firm only)
    final: float | None = None                 # best and final: the most we pay (firm and ask_first)
    buyer_max: float | None = None
    ask: float | None = None
    reasons: list[str] = field(default_factory=list)    # why it isn't firm (or why skip)
    terms: tuple[str, ...] = FOLLOW_TERMS
    opening: float | None = None               # the number we'd state if asked (offer math before the tier gates)

    @property
    def priced(self) -> bool:
        return self.tier == "firm" and bool(self.offer)

    @property
    def reach(self) -> float | None:
        return round(self.final / self.ask, 3) if self.final and self.ask else None

    def fee_at(self, price: float | None) -> float | None:
        return _floor100(self.buyer_max - price) if self.buyer_max and price else None

    def to_json(self) -> dict[str, Any]:
        return {"tier": self.tier, "offer": self.offer, "final": self.final, "buyer_max": self.buyer_max,
                "ask": self.ask, "reach": self.reach, "fee_at_offer": self.fee_at(self.offer),
                "fee_at_final": self.fee_at(self.final), "reasons": list(self.reasons)}


def age_restricted(lead: Any, session: Any = None, text: str | None = None) -> bool:
    """A 55+ / adult / senior community (the listing's words or subdivision, or an operator note on the property):
    flagged `age_restricted_55_plus` on the property so every later look sees it."""
    from engine.comps import AGE_RESTRICTED
    p = lead.property
    raw = dict(p.raw_json or {})
    if raw.get("age_restricted_55_plus"):
        return True
    words = " ".join(str(x or "") for x in (text if text is not None else listing_text(session, lead),
                                            raw.get("subdivision"), p.building_desc))
    if AGE_RESTRICTED.search(words):
        p.raw_json = {**raw, "age_restricted_55_plus": 1}
        return True
    return False


def certainty_issues(lead: Any, session: Any = None, today: date | None = None) -> list[str]:
    """Why a stated price could turn out wrong. Empty = the number can go out as final."""
    from engine import preflight
    today = today or date.today()
    p = lead.property
    v = p.current_valuation
    a = (v.assumptions_json or {}) if v else {}
    out: list[str] = []
    pf = preflight.check(lead, today)
    if pf.status == "HOLD":
        out.extend(f"HOLD: {i}" for i in pf.issues)
    if a.get("sqft_source") != "record":
        out.append("the living area isn't on record")
    comps = list(v.comps_json or []) if v else []
    ages = sorted(m for m in (_months(c.get("sold_date"), today) for c in comps) if m is not None)
    max_age = float(_cfg().get("max_comp_age_months", 12))
    if ages and ages[len(ages) // 2] > max_age:
        out.append(f"the comparable sales are old (median {ages[len(ages) // 2]:.0f} months)")
    prices = [float(c.get("time_adjusted_price") or c.get("sold_price") or 0) for c in comps]
    top = max(prices, default=0)
    if v and v.arv_estimate and top and v.arv_estimate > 1.05 * top:
        out.append("the after-repair value is above every comparable sale")
    text = listing_text(session, lead)
    if age_restricted(lead, session, text):
        # 2026-11-18, 17 Fixture Dr (Four Seasons at Lakewood): a 55+ community sells to a narrower buyer pool;
        # ordinary single-family comps overstate it, so no final number until it is priced off 55+ sales
        out.append("age-restricted (55+) community: the comps must be 55+ sales")
    distress = bool(text and DISTRESS.search(text))
    retail = bool(text and RETAIL.search(text) and not distress)
    if retail:
        out.append("the listing describes a renovated, move-in-ready house (retail buyers pay more than an investor can)")
    # A fixed-up value far above a live ask means the comps are off or the house needs far more work than we priced
    # (2026-11-04: three "move-in-ready" listings carried ARVs 1.34-1.48x their asks). Never a final number on that.
    from engine.underwriter import asking_price
    ask = asking_price(p)
    max_ratio = float(_cfg().get("max_arv_to_ask", 1.30))
    # (a listing that reads as a fixer can be worth 1.3-1.5x its ask after work: pre-flight holds those above 1.5x;
    # one that doesn't is not priced 30% under its value, so the comps are what's wrong; no text = unknown = doubt)
    if text and distress:
        max_ratio = max(max_ratio, float(_cfg().get("max_arv_to_ask_fixer", 1.50)))
    if ask and v and v.arv_estimate and v.arv_estimate > max_ratio * float(ask):
        out.append(f"the after-repair value is {v.arv_estimate / float(ask):.2f}x the asking price: the comps may be "
                   "off or it needs more work than we priced; get the condition and what the seller needs first")
    units = int(p.dwellings or 1)
    mls_multi = str(getattr(listing_for(session, lead), "property_type", "") or "").startswith("multi")
    if mls_multi and units <= 1:
        out.append("the MLS says multi-family but the parcel record shows one unit: confirm the units and rents")
    if any("different unit count" in i for i in pf.issues):
        out.append("comps have a different unit count: confirm the units and the rent roll")
    if any("condo / townhouse unit valued" in i for i in pf.issues):
        out.append("condo unit without same-size unit sales: get those and the HOA first")
    audit = a.get("ai_comp_audit") or {}
    if audit and int(audit.get("confidence") or 0) < int(_ai_cfg().get("min_comp_confidence", 50)):
        out.append("an audit of the comparable sales found them a poor match for this house: confirm the comps first")
    out.extend(_ai_flag_issues(session, lead))
    track = str(lead.frfpa_track or a.get("frfpa_track") or "")
    if (a.get("frfpa_applies") or track in ("OWNER_OCCUPIED", "ESTATE_UNKNOWN_OCCUPANCY")) and \
            not lead.occupancy_confirmed_at:
        out.append("possible owner-occupied foreclosure: confirm who lives there before any price (FRFPA)")
    seen: set[str] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def _ai_cfg() -> dict[str, Any]:
    from core.config import settings
    return dict(settings().get("ai_batch") or {})


AI_FLAG_WORDS = {"leased_solar": "the listing mentions leased solar panels: confirm the lease terms before a price",
                 "structural_foundation": "the listing mentions structural or foundation problems: get the condition "
                                          "first",
                 "rent_control_locked": "the listing mentions rent control: confirm the rents and the rules first",
                 "uncooperative_tenant": "the listing points to a difficult tenant situation: confirm occupancy and "
                                         "access first"}


def _ai_flag_issues(session: Any, lead: Any) -> list[str]:
    """Red flags Claude read in the listing (engine/ai_batch.py job A) that make a firm number unsafe until confirmed."""
    if session is None or not _ai_cfg().get("use_insights", True):
        return []
    try:
        from engine.ai_jobs import insight_for
        ins = insight_for(session, lead)
    except Exception:                                      # noqa: BLE001 - no insight table / no listing
        return []
    flags = set((ins.red_flags_json or []) if ins is not None else [])
    return [AI_FLAG_WORDS[f] for f in AI_FLAG_WORDS if f in flags]


CASH_BUYER_ONLY = "cash_buyer_only"


def cash_flags(prop: Any) -> list[str]:
    """The property's lower-cased risk flags (`Property.raw_json["risk_flags"]`, written by engine/lead_seed.py); the one
    this module honors is `cash_buyer_only` (the scout ingester's PASS_CASH_SPEC tier)."""
    raw = getattr(prop, "raw_json", None)
    flags = (raw or {}).get("risk_flags") if isinstance(raw, dict) else None
    return [str(f).strip().lower() for f in (flags if isinstance(flags, (list, tuple, set)) else ())]


def operator_max_offer(prop: Any) -> float | None:
    """The contract price the operator's scout verified for this property (`Property.raw_json["operator_max_offer"]`, written
    by engine/lead_seed.py), or None. A hard ceiling: `firm_offer` never states an offer or a final above it, and the
    negotiator reads it from here. Never negative, never non-finite."""
    raw = getattr(prop, "raw_json", None)
    try:
        v = float((raw or {}).get("operator_max_offer") or 0) if isinstance(raw, dict) else 0.0
    except (TypeError, ValueError):
        return None
    return v if (math.isfinite(v) and v > 0) else None


def firm_offer(lead: Any, session: Any = None, *, today: date | None = None,
               check_certainty: bool = True) -> FirmOffer:
    from engine.underwriter import asking_price, known_debt
    p = lead.property
    from core.states import property_state
    from engine import state_rules
    ok_state, why_state = state_rules.check_state(property_state(p))      # 2026-11-19: IL / OK / SC never get a number
    if not ok_state:
        return FirmOffer("skip", reasons=[why_state])
    if CASH_BUYER_ONLY in cash_flags(p):
        # 2026-11-19 cash-spec tier: the evidence is thin (few comps / no sqft), so the deal is for cash buyers only and the
        # desk never states a number to a listing agent on it. The operator handles it by hand.
        return FirmOffer("skip", reasons=["cash-buyer-only spec deal: the desk states no number (human only)"])
    v = p.current_valuation
    if v is None or not v.arv_estimate:
        return FirmOffer("skip", reasons=["not underwritten"])
    a = v.assumptions_json or {}
    q = a.get("quant") or {}
    min_fee, target_fee = fees()
    buyer_max = float(q.get("buyer_max") or 0) or (float(v.mao_aggressive) + min_fee if v.mao_aggressive else 0.0)
    ask = asking_price(p) or (a.get("listing") or {}).get("list_price")
    ask = float(ask) if ask else None
    if v.verdict in NO_OFFER_VERDICTS:
        return FirmOffer("skip", buyer_max=buyer_max or None, ask=ask, reasons=[f"verdict {v.verdict}"])
    if buyer_max <= min_fee:
        return FirmOffer("skip", ask=ask, reasons=["no price an investor buyer could pay"])
    if ask and check_certainty and _cfg().get("skip_retail", True) and condition(session, lead) == "retail":
        # 2026-11-04 calls: every "no work needed / new kitchen / new construction" listing was a dead end (retail
        # buyers outbid an investor by far). No call and no cold e-mail; T0 replies and follow-ups still get answered.
        return FirmOffer("skip", buyer_max=buyer_max, ask=ask,
                         reasons=["move-in-ready or new listing: retail buyers outbid an investor"])
    if ask and buyer_max <= 0.10 * ask:
        return FirmOffer("skip", buyer_max=buyer_max, ask=ask,
                         reasons=["the valuation looks broken (buyer price under 10% of the ask)"])
    final = _floor100(buyer_max - min_fee)
    offer = _floor100(buyer_max - target_fee)
    if ask:
        final = min(final, _floor100(ask))
        offer = min(offer, _floor100(0.90 * ask))
    offer = min(offer, final)
    cap = operator_max_offer(p)
    if cap:
        # the scout's verified contract price is a hard ceiling (audit 2026-11-19: the desk opened and accepted above it)
        final = min(final, _floor100(cap))
        offer = min(offer, final)
    reasons: list[str] = []
    floor = a.get("frfpa_floor") if a.get("frfpa_applies") else None
    if floor:
        if float(floor) > final:
            return FirmOffer("skip", buyer_max=buyer_max, ask=ask, final=None,
                             reasons=["the FRFPA 82% floor is above what a buyer can pay: refer, don't offer"])
        offer = min(max(offer, _ceil100(float(floor))), final)
    debt = known_debt(p)
    if debt:
        if debt > final:
            return FirmOffer("skip", buyer_max=buyer_max, ask=ask, final=final,
                             reasons=["the payoff is above our final: only a lender short sale could work"])
        if debt > offer:
            offer = min(final, math.ceil(debt / 1000.0) * 1000.0)
    out = FirmOffer("skip", offer=offer, final=final, buyer_max=buyer_max, ask=ask, opening=offer)
    o = dict(settings().get("outreach") or {})
    firm_gate, ask_gate = float(o.get("min_list_to_mao_75", 0.80)), float(o.get("ask_first_min_reach", 0.65))
    reach = out.reach if ask else None
    issues = certainty_issues(lead, session, today) if check_certainty and _cfg().get("enforce", True) else []
    held = [i[len("HOLD: "):] for i in issues if i.startswith("HOLD: ")]
    if held:
        # the numbers themselves are in doubt (wrong parcel, mismatched comps, capped valuation): no cold outreach on them
        out.offer, out.reasons = None, held
        return out
    if ask and reach is not None and reach < ask_gate:
        out.reasons = [f"our final is {reach:.0%} of the ask (under {ask_gate:.0%}): too far apart to call or write"]
        out.offer = None
        return out
    if issues or (ask and reach is not None and reach < firm_gate):
        out.tier, out.offer = "ask_first", None
        out.reasons = issues + ([f"our final is {reach:.0%} of the ask: ask what the seller needs first"]
                                if ask and reach is not None and reach < firm_gate else [])
        return out
    out.tier = "firm"
    return out


# -- deal velocity (2026-11-19, national fast-close engine) ----------------------------------------------
VELOCITY_SPREAD_FLOOR = 45_000.0       # the end buyer's profit floor: spread above it earns points
VELOCITY_SPREAD_SPAN = 105_000.0       # ...up to a $150,000 spread
VELOCITY_SLOWEST_CLOSE = 40.0          # days: the midpoint of a close this slow earns no speed points


def _fact(facts: Any, key: str) -> Any:
    if isinstance(facts, dict):
        return facts.get(key)
    return getattr(facts, key, None)


def velocity_score(facts: Any) -> float:
    """How fast and how fat a deal is, 0-100 (a higher score closes sooner). Pure; it ONLY re-orders candidates and breaks
    ties: it never admits a deal that fails the economics gate, a blocked state, a human-only lock or a pass.

    `facts` is a dict (or an object with these attributes): state (code, name or ZIP), vacant (bool), spread (dollars: the
    end buyer's profit or the deal spread), dom (days on market), flood (1-10, 1 = safest, None = unknown). Points:
    35 closing speed (the profile's midpoint close: 7-14 day states top out, NJ 25-40 earns about a quarter, NY about
    a tenth), 25 spread above the $45,000 floor (full at $150,000), 15 days on market (full at 180 days), 15 vacant,
    10 flood (1-3 full, 4-10 falling to 0, unknown = 5, neutral). A blocked / unsupported state scores 0."""
    from engine import state_rules
    state = state_rules.normalize_state(_fact(facts, "state")) or None
    if state is None or not state_rules.check_state(state)[0]:
        return 0.0
    p = state_rules.profile(state)
    mid = (p.close_days_min + p.close_days_max) / 2.0
    speed = 35.0 * min(1.0, max(0.0, (VELOCITY_SLOWEST_CLOSE - mid) / (VELOCITY_SLOWEST_CLOSE - 10.5)))

    def _f(key: str) -> float | None:
        try:
            x = float(_fact(facts, key))
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    spread = _f("spread")
    fat = 25.0 * min(1.0, max(0.0, (spread - VELOCITY_SPREAD_FLOOR) / VELOCITY_SPREAD_SPAN)) if spread is not None else 0.0
    dom = _f("dom")
    stale = 15.0 * min(1.0, max(0.0, dom / 180.0)) if dom is not None else 0.0
    vacant = 15.0 if _fact(facts, "vacant") in (True, 1, "1", "true", "True", "yes") else 0.0
    flood = _f("flood")
    if flood is None or not 1 <= flood <= 10:
        water = 5.0
    elif flood <= 3:
        water = 10.0
    else:
        water = 10.0 * (10.0 - flood) / 7.0
    return round(speed + fat + stale + vacant + water, 2)


def store(session: Any, lead: Any, f: FirmOffer | None = None) -> FirmOffer:
    """Keep the firm numbers on the valuation (assumptions_json['firm']) so every surface and report reads the same."""
    f = f or firm_offer(lead, session)
    v = lead.property.current_valuation
    if v is not None:
        v.assumptions_json = {**(v.assumptions_json or {}), "firm": f.to_json()}
    return f


def locked(lead: Any, f: FirmOffer) -> FirmOffer:
    """No re-trading (2026-11-03: "when we give the offers, they are final and on the record"): once a number went
    out in writing, nothing later states a lower one, and nothing ever goes above the final."""
    sent = float(lead.offer_amount or 0)
    if sent and f.final:
        if f.offer is not None and f.offer < sent:
            f.offer = min(sent, f.final)
        if sent > f.final:
            f.reasons = [*f.reasons, f"a re-check puts our final ({f.final:,.0f}) under the {sent:,.0f} already "
                                     "offered: honor it only after the operator confirms"]
    return f


REACH_REASONS = ("our final is ",)


def note_price(session: Any, lead: Any, mode: str, *, today: date | None = None, at_least: float = 0) -> float:
    """A sealed note's symbolic price (2026-11-09, the operator: "send the promised numbers"): Claude writes the words
    and the desk fills in its own number, so no figure is ever typed from memory. Raises ValueError (the reason) when
    the house may not get a number in writing:

    - "firm": the one offer (`firm_offer().offer`); on an ask-first or too-far-apart house whose only gap is the reach
      (the agent asked for our number), the same offer math (`opening`), never under a number already sent;
    - "final": the best and final; "sent": the number already in writing, restated;
    - at_least: a number already stated in writing that lead.offer_amount doesn't hold (an older two-option offer's
      higher option): the price is never under it, and refused when it is above today's final.

    Never on HOLD, retail, FRFPA or verdict skips, a certainty issue (no living area, old comps: get the fact first) or
    a house whose re-check puts the final under what was already offered (the operator decides that one)."""
    mode = mode.strip().lower()
    if mode not in ("firm", "final", "sent"):
        raise ValueError(f"unknown price mode {mode!r}")
    f = locked(lead, firm_offer(lead, session, today=today))
    gaps = [r for r in f.reasons if not r.startswith(REACH_REASONS)]
    if not f.final or gaps:
        raise ValueError(gaps[0] if gaps else "no number for this house")
    sent = max(float(lead.offer_amount or 0), float(at_least or 0))
    if sent > f.final:
        raise ValueError(f"already offered {sent:,.0f}, above today's final {f.final:,.0f}: the operator decides")
    if mode == "sent":
        if not lead.offer_amount and not at_least:
            raise ValueError("no number in writing yet")
        return sent
    if mode == "final":
        low = None if sent else floor_block(session, lead, f.final, ask=f.ask)
        if low:
            raise ValueError(low)
        return f.final
    num = f.offer if f.tier == "firm" and f.offer else f.opening
    if not num:
        raise ValueError("no number for this house")
    price = min(max(float(num), sent), f.final)
    low = None if sent else floor_block(session, lead, price, ask=f.ask)
    if low:
        raise ValueError(low)
    return price


# -- the 75% floor (operator 2026-11-14: 38 Demo St got a $340,000 first number on a far higher ask) ---------------
_DISTRESS_WORDS = re.compile(r"\b(?:motivated|must sell|estate sale|bring (?:all )?offers|short sale|bank owned|reo|"
                             r"foreclosure|auction|relocat\w*|divorce|probate)\b", re.I)
_DISTRESS_SIGNALS = {"SHERIFF_SALE", "LIS_PENDENS", "ESTATE_OWNER", "TAX_DELINQUENT", "TAX_SALE_CERT", "VACANT"}


def distress(session: Any, lead: Any) -> str | None:
    """Why a number under the floor is still fine: the seller's own distress (a foreclosure, an estate, a tax lien, a
    vacant house, the listing's own "motivated / must sell / bring offers")."""
    prop = getattr(lead, "property", None)
    for sig in (getattr(prop, "active_signals", None) or []):
        if str(getattr(sig.signal_type, "value", sig.signal_type)) in _DISTRESS_SIGNALS:
            return str(getattr(sig.signal_type, "value", sig.signal_type)).lower().replace("_", " ")
    m = _DISTRESS_WORDS.search(listing_text(session, lead) or "") if session is not None else None
    return f'the listing says "{m.group(0)}"' if m else None


def floor_block(session: Any, lead: Any, price: float | None, *, ask: float | None = None,
                seller_net: float | None = None) -> str | None:
    """A first number in writing under `firm.min_offer_to_ask` (0.75) of the ask reads as a lowball: ask the seller's
    net or hold for review instead, unless the seller signaled a lower net (the agent's own number, which becomes the
    base) or distress. None = the price may go out."""
    pct = float(_cfg().get("min_offer_to_ask", 0.75) or 0)
    if not price or pct <= 0:
        return None
    if ask is None:
        try:
            ask = firm_offer(lead, session, check_certainty=False).ask
        except Exception:                        # noqa: BLE001 - no ask, no floor
            ask = None
    net = seller_net if seller_net is not None else getattr(lead, "last_counter_amount", None)
    base = min(x for x in (float(ask or 0), float(net or 0)) if x > 0) if (ask or net) else 0
    if not base or float(price) >= pct * base:
        return None
    why = distress(session, lead)
    if why:
        return None
    label = "the seller's number" if net and (not ask or float(net) < float(ask)) else "the ask"
    return (f"{float(price):,.0f} is {float(price) / base:.0%} of {label} (floor {pct:.0%}): ask what the seller needs "
            "to net, or hold for review")


# Certainty issues that fresh sold comps can clear (the rest need a fact from the agent or the operator).
DATA_ISSUES = ("the comparable sales are old", "the after-repair value is above every comparable sale",
               "the living area isn't on record", "the after-repair value is ")


def data_only(f: FirmOffer) -> bool:
    """True when the only thing between this lead and a firm number is stale or thin data."""
    return f.tier == "ask_first" and bool(f.reasons) and all(
        r.startswith(DATA_ISSUES) or "of the ask: ask what the seller needs first" in r for r in f.reasons) and \
        any(r.startswith(DATA_ISSUES) for r in f.reasons)


def firm_up(session: Any, lead: Any, *, today: date | None = None) -> FirmOffer:
    """Re-value one lead live: recent sold MLS comps (homeharvest, throttled and cached) cross-checked with the public
    records. Used when an agent named a number we can pay but the stored comps are old, and by the daily firm-up
    pass. If the live source is blocked the public-record valuation simply comes back again (nothing is lost)."""
    from engine.underwriter import Underwriter, _default_listing_provider
    try:
        Underwriter(listing_provider=_default_listing_provider()).underwrite(session, lead.property)
        session.flush()
        session.expire(lead.property, ["valuations"])
    except Exception:                               # noqa: BLE001 - keep the stored valuation
        import logging
        logging.getLogger(__name__).warning("firm-up failed for lead %s", lead.id, exc_info=True)
    return firm_offer(lead, session, today=today)


def firm_up_pass(session: Any, limit: int = 30, *, budget_seconds: float = 600, today: date | None = None,
                 first: set[int] | None = None) -> dict[str, int]:
    """Each day: the ask-first listings closest to a firm number whose only gap is data, re-valued live (best reach
    first, at most `limit`, inside `budget_seconds`). Converts "ask their number" rows into firm offers.

    `first`: leads on today's call sheet go ahead of everything, whatever their reach: a live re-value turns their
    "write it down, agree to nothing" into "yes at or under $X" (or a firm number) before the operator dials."""
    import time as _time

    from db.models import DistressSignal, Lead
    listed = select(DistressSignal.property_id).where(DistressSignal.active.is_(True),
                                                      DistressSignal.signal_type.in_(("STALE_LISTING",
                                                                                      "ACTIVE_LISTING")))
    gate = float((settings().get("outreach") or {}).get("min_list_to_mao_75", 0.80))
    todo: list[tuple[float, Any]] = []
    for lead in session.scalars(select(Lead).where(Lead.property_id.in_(listed))):
        try:
            f = firm_offer(lead, session, today=today)
        except Exception:                           # noqa: BLE001
            continue
        on_sheet = bool(first) and lead.id in first
        if data_only(f) and (on_sheet or (f.reach or 0) >= gate):
            todo.append(((f.reach or 0) + (10 if on_sheet else 0), lead))
    todo.sort(key=lambda x: -x[0])
    start, out = _time.monotonic(), {"candidates": len(todo), "revalued": 0, "now_firm": 0}
    for _, lead in todo[:limit]:
        if _time.monotonic() - start > budget_seconds:
            break
        f = firm_up(session, lead, today=today)
        out["revalued"] += 1
        out["now_firm"] += int(f.tier == "firm")
        session.commit()
    return out


TRICKLE_KEY = "revalue_trickle"


def trickle(session: Any, *, limit: int = 25, budget_seconds: float = 90, daily_cap: int = 500,
            today: date | None = None) -> dict[str, int]:
    """A few live re-valuations in every daytime desk run (2026-11-04: 94 listings sat on "stored comps failed hygiene"
    and could never be priced until the nightly refresh reached them). Listings whose valuation is flagged for a
    re-underwrite, fixer wording first, inside a small time budget and a daily cap (Realtor.com stays low volume: a
    refusal stops the provider for its cooldown, and the public-record valuation simply comes back)."""
    import time as _time

    from db.models import DistressSignal, Lead, SwarmState
    today = today or date.today()
    row = session.get(SwarmState, TRICKLE_KEY)
    state = dict(row.value_json or {}) if row is not None else {}
    done_today = int(state.get("n") or 0) if state.get("date") == today.isoformat() else 0
    if done_today >= daily_cap:
        return {"trickle": 0}
    listed = select(DistressSignal.property_id).where(DistressSignal.active.is_(True),
                                                      DistressSignal.signal_type.in_(("STALE_LISTING",
                                                                                      "ACTIVE_LISTING")))
    tried = set(state.get("tried") or []) if state.get("date") == today.isoformat() else set()
    todo: list[tuple[int, Any]] = []
    from engine.scoring import listing_off_market
    for lead in session.scalars(select(Lead).where(Lead.property_id.in_(listed), Lead.status_stage.notin_(
            ("DEAD", "DO_NOT_CONTACT", "CLOSED", "UNDER_CONTRACT", "ASSIGNED")))):
        v = lead.property.current_valuation
        a = (v.assumptions_json or {}) if v is not None else {}
        if v is None or lead.id in tried or not (a.get("comps_need_refresh") or a.get("revalue")):
            continue
        lst = listing_for(session, lead)
        status = str(getattr(lst, "status", "") or "").lower()
        if listing_off_market(lead.property) or any(w in status for w in ("pending", "contingent", "under contract")):
            continue                                  # 2026-11-18: no live re-value on a house that is off the table
        from engine import deal_locks as _dl
        if _dl.status_check(session, lead.id):
            continue                                  # flagged pending / removed by the operator until confirmed
        dom = int(getattr(lst, "days_on_market", 0) or 0)
        todo.append((0 if condition(session, lead) == "fixer" else 1, -dom, lead))
    todo.sort(key=lambda x: (x[0], x[1], -(x[2].priority_rank_score or 0)))
    todo = [(k, ld) for k, _d, ld in todo]
    start, n = _time.monotonic(), 0
    for _, lead in todo[:max(0, min(limit, daily_cap - done_today))]:
        if _time.monotonic() - start > budget_seconds:
            break
        firm_up(session, lead, today=today)
        tried.add(lead.id)
        n += 1
        session.commit()
    if row is None:
        row = SwarmState(key=TRICKLE_KEY, value_json={})
        session.add(row)
    row.value_json = {"date": today.isoformat(), "n": done_today + n, "tried": sorted(tried)[-400:]}
    session.commit()
    return {"trickle": n, "trickle_left": max(0, len(todo) - n)}


def _is_unit(session: Any, lead: Any) -> bool:
    """A condo / townhouse / co-op unit (MLS type, MOD-IV qualifier or building description)."""
    lst = listing_for(session, lead)
    kind = str(getattr(lst, "property_type", "") or "").lower()
    p = lead.property
    return any(k in kind for k in ("condo", "town", "coop", "co-op")) or str(p.qual or "").upper().startswith("C") \
        or "COND" in str(p.building_desc or "").upper()


def convertible(session: Any, lead: Any, f: FirmOffer | None = None) -> tuple[bool, str]:
    """Worth a call or a cold e-mail at all: the deals that actually sign (2026-11-04 calls: every dead end was a
    move-in-ready house, a condo with HOA / financing issues, or a seller holding at the ask).

    Yes: a firm number; a listed foreclosure with a number; a listing that reads as a fixer (as-is, needs work,
    estate, TLC ...); a neutral listing that has sat 120+ days or cut its price, with our final at 80%+ of the ask.
    No: retail / new construction, condo / townhouse units that don't read as fixers, everything else."""
    from engine.fast_track import is_listed_foreclosure
    f = f or firm_offer(lead, session)
    if f.tier == "skip":
        return False, (f.reasons[0] if f.reasons else "no offer we could make")
    cond = condition(session, lead)
    if cond == "fixer":
        return True, "the listing reads as a fixer"
    if is_listed_foreclosure(lead.property):
        return True, "listed foreclosure"
    if _is_unit(session, lead):
        return False, "condo / townhouse unit that doesn't read as a fixer (HOA, financing, retail buyers)"
    if f.tier == "firm":
        return True, "firm number"
    lst = listing_for(session, lead)
    dom = int(getattr(lst, "days_on_market", 0) or 0)
    cut = bool(getattr(lst, "price_reduced", False))
    if (f.reach or 0) >= float((settings().get("outreach") or {}).get("min_list_to_mao_75", 0.80)) and \
            (dom >= int(_cfg().get("stale_days", 120)) or cut):
        return True, f"{dom} days on the market" + (" and a price cut" if cut else "") + ", our final near the ask"
    return False, "no sign this seller will take an investor price yet"


# -- Dec 2026 funded sprint (2026-12-02): earnest money, the seller screen and the dual-exit price ------------------------
# The numbers live in config/pilot_policy.yaml (engine/quant_pricing.pilot_policy). Pure arithmetic and text screens: no
# network, no database, nothing sent. Nothing above changes (firm_offer and the NJ-era gates are untouched).
DUAL_EXIT_KEYS = ("flip_buyer_max", "rental_buyer_max", "buyer_max", "exit", "fee_floor", "fee_target", "max_contract",
                  "target_contract", "emd", "reach", "viable", "drag", "assignment_net", "double_close_net", "notes")
BLOCKED_PARCELS_ENV = "PILOT_BLOCKED_PARCELS"          # points a run (or a test) at another never-pursue list
PILOT_BLOCK_OWNER_KINDS = frozenset({"bank", "land_bank", "institutional", "ibuyer", "government", "receiver"})
# The seller screen's built-in minimum: config/pilot_policy.yaml `blocks:` adds to it and never removes it, so an
# unreadable policy still screens out the plain cases (the send gate's built-in rules work the same way).
_BUILTIN_OWNER_PATTERNS: dict[str, tuple[str, ...]] = {
    "bank_or_lender": (r"\bbank\b(?!\s+(?:st|street|rd|road|ave|avenue|dr|drive|ln|lane|holdings|homes|properties|"
                       r"investments?|capital|realty|rentals?|group|llc)\b)",
                       r"\bnational\s+(?:association|assn|assoc|trust)\b",
                       r"\bfederal\s+(?:national|home\s+loan)\s+mortgage\b",
                       r"\b(?:fannie\s+mae|freddie\s+mac|fnma|fhlmc)\b"),
    "land_bank": (r"\bland\s*bank\b", r"\bland\s+reutilization\b"),
    "government": (r"\bsecretary\s+of\s+(?:housing|veterans)\b", r"\bhousing\s+and\s+urban\s+development\b"),
    "receiver": (r"\breceiver(?:ship)?\b",),
    "institutional_sfr": (r"\binvitation\s+homes\b", r"\bprogress\s+residential\b", r"\bamerican\s+homes\s+4\s+rent\b"),
    "ibuyer": (r"\bopendoor\b", r"\bofferpad\b"),
}
_BUILTIN_LISTING_PATTERNS: dict[str, tuple[str, ...]] = {
    "reo": (r"\breo\b", r"\breal\s+estate\s+owned\b", r"\b(?:bank|lender)[- ]?owned\b"),
    "short_sale": (r"\bshort[\s-]*sale\b",),
    "auction": (r"\bauction\b",),
    "receivership": (r"\breceivership\b", r"\bcourt[- ]appointed\s+receiver\b"),
    "land_bank_covenant": (r"\bland\s*bank\b",),
}
_BUILTIN_BLOCK_FLAGS = ("reo", "bank_owned", "is_foreclosure", "is_short_sale", "short_sale", "auction", "receivership",
                        "land_bank")
_NEG_TERM = (r"(?:short[\s-]*sales?|auctions?|reo|real\s+estate\s+owned|(?:bank|lender)[- ]?owned|foreclosures?|"
             r"receivership|land\s*bank)")
# Removed from listing text before the patterns run: "not a short sale or REO", "non-REO", "never been bank owned",
# "not in receivership", "Short Sale: No", "Bank Owned - No", "Special Listing Conditions: Standard".
_LISTING_NEGATION = re.compile(
    r"\b(?:not|no|non|never|isn'?t)(?:[\s-]+(?:a|an|been|in|in\s+a))?[\s-]+" + _NEG_TERM
    + r"(?:\s*(?:,|/|\bor\b|\band\b|\bnor\b)\s*(?:an?\s+)?" + _NEG_TERM + r")*"
    + r"|\b" + _NEG_TERM + r"\s*[-:=]\s*(?:no|none|n/?a|false|standard)\b"
    + r"|\b(?:special\s+)?(?:listing|sale)\s+(?:conditions?|type)\s*[-:=]\s*(?:none|standard|regular|normal|no)\b", re.I)
_BLOCK_LABELS = {"bank_or_lender": "a bank or mortgage lender (REO)", "land_bank": "a land bank",
                 "government": "a government body", "receiver": "a court receiver",
                 "institutional_sfr": "an institutional rental operator", "ibuyer": "an iBuyer",
                 "reo": "a bank-owned (REO) sale", "short_sale": "a short sale", "auction": "an auction sale",
                 "receivership": "a receivership sale", "land_bank_covenant": "a land bank sale with covenants"}
_OWNER_KIND_LABELS = {"bank": "a bank", "land_bank": "a land bank", "institutional": "an institutional owner",
                      "ibuyer": "an iBuyer", "government": "a government body", "receiver": "a court receiver"}
_BLOCK_CACHE: dict[str, Any] = {"key": None, "rules": None}
_PARCEL_CACHE: dict[str, Any] = {"key": None, "ids": frozenset(), "error": None}


def _norm_word(value: Any) -> str:
    """'Land Bank' / 'land-bank' -> 'land_bank'."""
    return re.sub(r"[\s-]+", "_", str(value or "").strip().lower())


def _compile_all(patterns: Any) -> list[re.Pattern[str]]:
    out: list[re.Pattern[str]] = []
    for p in patterns if isinstance(patterns, (list, tuple)) else ():
        try:
            out.append(re.compile(str(p), re.I))
        except re.error:
            continue                # the policy loader refuses a file with a bad pattern; this only guards a hand-made dict
    return out


def _block_rules(policy: dict[str, Any]) -> dict[str, Any]:
    """The compiled seller screen: the built-in minimum plus the policy's `blocks:` (cached per policy content)."""
    blocks = policy.get("blocks") if isinstance(policy.get("blocks"), dict) else {}
    key = json.dumps(blocks, sort_keys=True, default=str)
    if _BLOCK_CACHE["key"] == key:
        return _BLOCK_CACHE["rules"]

    def merge(builtin: dict[str, tuple[str, ...]], extra: Any) -> list[tuple[str, list[re.Pattern[str]]]]:
        cats: dict[str, list[str]] = {cat: list(pats) for cat, pats in builtin.items()}
        for cat, pats in (extra.items() if isinstance(extra, dict) else ()):
            have = cats.setdefault(str(cat), [])
            have += [str(p) for p in (pats if isinstance(pats, list) else []) if str(p) not in have]
        return [(cat, _compile_all(pats)) for cat, pats in cats.items()]

    kinds = set(PILOT_BLOCK_OWNER_KINDS) | {_norm_word(k) for k in (blocks.get("owner_kinds") or []) if isinstance(k, str)}
    flags = set(_BUILTIN_BLOCK_FLAGS) | {_norm_word(f) for f in (blocks.get("flags") or []) if isinstance(f, str)}
    rules = {"kinds": frozenset(kinds), "flags": frozenset(flags),
             "owner": merge(_BUILTIN_OWNER_PATTERNS, blocks.get("owner_patterns")),
             "listing": merge(_BUILTIN_LISTING_PATTERNS, blocks.get("listing_patterns")),
             "negations": [_LISTING_NEGATION, *_compile_all(blocks.get("listing_negations"))]}
    _BLOCK_CACHE.update(key=key, rules=rules)
    return rules


def _flag_value(value: Any) -> bool:
    """A flag's truth: True / 1 / "Y" / "yes" / "true"; "N", "no", "0", "" and None are off."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "y", "yes", "true", "t")


def _flags_on(flags: Any) -> list[str]:
    if isinstance(flags, dict):
        return [_norm_word(k) for k, v in flags.items() if _flag_value(v)]
    if isinstance(flags, (list, tuple, set, frozenset)):
        return [_norm_word(f) for f in flags if isinstance(f, str)]
    return []


def _parcel_key(value: Any) -> str:
    """A parcel id without case or punctuation ('999-000001' and '999000001' are one parcel)."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _parcel_ids(data: Any) -> frozenset[str]:
    """Parcel ids from the never-pursue file: a list (of ids or {"parcel_id": ...} rows), {"parcels": [...]}, or a mapping
    whose keys are the ids. ValueError for anything else."""
    if isinstance(data, dict):
        rows = next((data[k] for k in ("parcels", "blocked", "items") if isinstance(data.get(k), list)), None)
        if rows is None:
            return frozenset(k for k in map(_parcel_key, data) if k)
        data = rows
    if not isinstance(data, list):
        raise ValueError("expected a list of parcel ids")
    ids = {_parcel_key(row.get("parcel_id") or row.get("id")) if isinstance(row, dict) else _parcel_key(row)
           for row in data}
    return frozenset(i for i in ids if i)


def _blocked_parcels_path(policy: dict[str, Any]) -> Path:
    from core.config import ROOT
    env = os.environ.get(BLOCKED_PARCELS_ENV, "").strip()
    if env:
        return Path(env)
    rel = Path(str(policy.get("blocked_parcels_file") or "state/blocked_parcels.json"))
    return rel if rel.is_absolute() else ROOT / rel


def _blocked_parcels(policy: dict[str, Any]) -> tuple[frozenset[str], str | None]:
    """(the blocked parcel ids, None) or (empty, why the file can't be read). A missing file blocks nothing."""
    path = _blocked_parcels_path(policy)
    try:
        st = path.stat()
    except FileNotFoundError:
        return frozenset(), None
    except OSError as exc:
        return frozenset(), f"unreadable ({type(exc).__name__})"
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _PARCEL_CACHE["key"] != key:
        try:
            ids, err = _parcel_ids(json.loads(path.read_text(encoding="utf-8"))), None
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            ids, err = frozenset(), f"unreadable ({type(exc).__name__})"
        _PARCEL_CACHE.update(key=key, ids=ids, error=err)
    return _PARCEL_CACHE["ids"], _PARCEL_CACHE["error"]


def pilot_block_reason(*, owner_name: str | None = None, owner_kind: str | None = None, listing_text: str | None = None,
                       flags: dict | None = None, parcel_id: str | None = None) -> str | None:
    """Why the pilot never pursues this seller, or None. Checked in order:

    1. owner_kind bank / land_bank / institutional / ibuyer / government / receiver (plus any the policy adds);
    2. the owner's ENTITY name against the bank / lender, land bank, government, receiver, institutional-rental and iBuyer
       patterns (config/pilot_policy.yaml `blocks.owner_patterns` on top of the built-in minimum);
    3. a listing / parcel flag that is on (reo, bank_owned, is_foreclosure, is_short_sale, auction, receivership, land_bank
       ...; "N", "no", 0 and False are off);
    4. the listing text: REO / bank-owned, short sale, auction, receivership, land bank covenants, read after negations are
       removed ("not a short sale", "Short Sale: No", "Special Listing Conditions: Standard");
    5. the parcel id on the operator's never-pursue list (state/blocked_parcels.json, env PILOT_BLOCKED_PARCELS); an
       unreadable list blocks every parcel until it is fixed.

    An ordinary LLC or a person is not blocked. The reason names the category, never the owner, so it can be logged."""
    from engine import quant_pricing as qp
    policy = qp.pilot_policy()
    rules = _block_rules(policy)
    kind = _norm_word(owner_kind)
    if kind and kind in rules["kinds"]:
        return f"the owner is {_OWNER_KIND_LABELS.get(kind, kind.replace('_', ' '))}: not a pilot seller"
    name = " ".join(str(owner_name or "").split())
    if name:
        for cat, pats in rules["owner"]:
            if any(p.search(name) for p in pats):
                return f"the owner's name reads as {_BLOCK_LABELS.get(cat, cat.replace('_', ' '))}: not a pilot seller"
    for flag in _flags_on(flags):
        if flag in rules["flags"]:
            return f"the record is flagged {flag}: not a pilot seller"
    text = " ".join(str(listing_text or "").split())
    if text:
        for neg in rules["negations"]:
            text = neg.sub(" ", text)
        for cat, pats in rules["listing"]:
            for p in pats:
                m = p.search(text)
                if m:
                    return f'the listing says "{m.group(0)[:40]}": {_BLOCK_LABELS.get(cat, cat.replace("_", " "))}'
    if parcel_id is not None and str(parcel_id).strip():
        ids, err = _blocked_parcels(policy)
        if err:
            return f"the blocked-parcel list is {err}: no parcel is pursued until it is fixed"
        if _parcel_key(parcel_id) in ids:
            return "the parcel is on the operator's blocked-parcel list"
    return None


def pilot_blocked_parcels_problem() -> str | None:
    """Why the operator's never-pursue list (state/blocked_parcels.json, env PILOT_BLOCKED_PARCELS) can't be read, or None (it reads, or
    there is no list). While it can't, pilot_block_reason blocks every parcel it is given, so a caller that records a block as final (a
    quarantine) holds the row back and tries it again later instead: a list caught mid-edit never becomes a permanent refusal."""
    from engine import quant_pricing as qp
    return _blocked_parcels(qp.pilot_policy())[1]


def _pilot_num(value: Any) -> float | None:
    """A finite number from a number or a numeric string ("1,250", "$900"); None otherwise (a bool is not a number)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
    else:
        try:
            f = float(re.sub(r"[\s$,]", "", str(value)))
        except ValueError:
            return None
    return f if math.isfinite(f) else None


def pilot_emd(price: float) -> int:
    """The refundable earnest money on a contract at `price` (Dec 2026 policy, config/pilot_policy.yaml `emd:`): the small
    amount (500) under the break price (150,000), the large one (1,000) at or above it; wired to the named title company
    within 3 business days of the Effective Date. ValueError for a price that is not a positive number."""
    p = _pilot_num(price)
    if p is None or p <= 0:
        raise ValueError("pilot_emd needs a positive contract price")
    from engine import quant_pricing as qp
    pol = qp.pilot_policy()
    small, large = qp.pilot_knob("emd.small", pol), qp.pilot_knob("emd.large", pol)
    return int(round(small if p < qp.pilot_knob("emd.break_price", pol) else large))


def _fmr_rents(fmr: Any, low: float, high: float) -> dict[int, float]:
    """{bedrooms 0-4: monthly rent} from {"0": 900, ...}, {0: 900, ...}, {"3BR": ...} or a whole hud_fmr() result
    ({"rents": {...}}). A rent outside low..high (engine/rental_yield's sanity band) is left out."""
    if isinstance(fmr, dict) and isinstance(fmr.get("rents"), dict):
        fmr = fmr["rents"]
    out: dict[int, float] = {}
    for key, value in (fmr.items() if isinstance(fmr, dict) else ()):
        m = re.fullmatch(r"\s*([0-4])\s*(?:br|bd|bed|beds|bedrooms?)?\s*", str(key), re.I)
        n = _pilot_num(value)
        if m and n is not None and low <= n <= high:
            out[int(m.group(1))] = n
    return out


def _flood_status(flood: Any) -> tuple[str, str]:
    """("flagged" | "clear" | "unknown", the zone) from the flood_zone() result; anything else is unknown."""
    if not isinstance(flood, dict):
        return "unknown", ""
    status = str(flood.get("status") or "").strip().lower()
    return (status if status in ("flagged", "clear") else "unknown"), str(flood.get("zone") or "").strip()


def _dec2026_rental(arv: float, rehab: float, units: int, beds: Any, fmr_rents: Any, annual_taxes: Any,
                    flood_flagged: bool, policy: dict[str, Any]) -> tuple[int | None, dict[str, Any] | None, list[str]]:
    """The rental exit. Source formula: engine/rental_yield.rental_yield (min(arv_ceiling x ARV, NOI / cap_rate) - rehab -
    reserve x units, floored to the 1,000), replicated because its inputs differ here: a HUD FMR by bedroom count instead of
    a SAFMR table by ZIP, the listing's annual taxes instead of millage x SEV, a vacancy deduction and flood insurance."""
    from engine import quant_pricing as qp
    from engine.rental_yield import MAX_RENT, MIN_RENT, floor_1000

    def knob(key: str) -> float:
        return qp.pilot_knob(key, policy)

    rents = _fmr_rents(fmr_rents, MIN_RENT, MAX_RENT)
    if not rents:
        return None, None, ["rental exit: no HUD FMR rents, so no rental number"]
    notes: list[str] = []
    b = _pilot_num(beds)
    if b is None or b < 0:
        per_unit = int(knob("rental.beds_when_unknown" if units == 1 else "rental.unit_beds_when_unknown"))
        notes.append(f"bedrooms unknown: {per_unit} assumed" + (" per unit" if units > 1 else ""))
    elif units == 1:
        per_unit = int(b)
    else:
        per_unit = int(b) // units
        notes.append(f"{int(b)} bedrooms over {units} units: {per_unit} per unit")
    if per_unit > 4:
        notes.append(f"{per_unit} bedrooms priced at the 4-bedroom rent")
        per_unit = 4
    rent = rents.get(per_unit)
    if rent is None:
        return None, None, notes + [f"rental exit: no {per_unit}-bedroom FMR, so no rental number"]
    vacancy, opex_share, cap_rate = knob("rental.vacancy"), knob("rental.opex_share"), knob("rental.cap_rate")
    arv_ceiling, reserve = knob("rental.arv_ceiling"), knob("rental.per_unit_reserve")
    gross = rent * units * 12
    effective = gross * (1 - vacancy)
    opex = opex_share * effective
    t = _pilot_num(annual_taxes)
    if t is not None and t > 0:
        taxes, tax_note = t, "the listing's annual taxes"
    else:
        rate = knob("rental.tax_rate_when_unknown")
        taxes, tax_note = rate * arv, f"taxes unknown: {rate:.1%} of ARV assumed"
    insurance = knob("flood.rental_insurance_per_year") if flood_flagged else 0.0
    noi = effective - opex - taxes - insurance
    cap_value = max(noi, 0.0) / cap_rate
    arv_cap = arv_ceiling * arv
    raw = min(cap_value, arv_cap) - rehab - reserve * units
    rental_max = floor_1000(raw) if raw > 0 else 0
    detail = {"bedrooms_per_unit": per_unit, "monthly_rent": round(rent, 2), "units": units, "gross_rent": round(gross, 2),
              "vacancy": vacancy, "operating_costs": round(opex, 2), "taxes": round(taxes, 2),
              "flood_insurance": round(insurance, 2), "noi": round(noi, 2), "cap_rate": cap_rate,
              "cap_value": round(cap_value, 2), "arv_ceiling_value": round(arv_cap, 2),
              "binding": "cap" if cap_value < arv_cap else "arv", "reserve": round(reserve * units, 2)}
    notes.append(f"rental exit: {per_unit}-bedroom FMR {rent:,.0f} x {units} unit(s) x 12 = {gross:,.0f}; less {vacancy:.0%} "
                 f"vacancy, {opex_share:.0%} operating costs (taxes not inside), taxes {taxes:,.0f} ({tax_note})"
                 + (f", flood insurance {insurance:,.0f}" if insurance else "")
                 + f": NOI {noi:,.0f}; at a {cap_rate:.0%} cap {cap_value:,.0f}, held to {arv_ceiling:.0%} of ARV "
                 f"({arv_cap:,.0f}); less rehab {rehab:,.0f} and a {reserve:,.0f}-per-unit reserve = {rental_max:,}")
    return rental_max, detail, notes


def dec2026_dual_exit(*, arv: float, rehab: float, ask: float, state: str, county: str | None = None, units: int = 1,
                      beds: int | None = None, fmr_rents: dict | None = None, annual_taxes: float | None = None,
                      flood: dict | None = None, velocity_haircut_pct: float = 0.0,
                      funding: str = "closed_title") -> dict[str, Any]:
    """Two exits for one house under the Dec 2026 policy, and the contract prices that leave our fee.

    flip      flip_arv = ARV x (1 - velocity_haircut_pct - the flood haircut when flood["status"] is "flagged");
              flip_buyer_max = 0.70 x flip_arv - rehab, floored to the 1,000 (0 when negative)
    rental    rent = the HUD FMR for the bedroom count x units x 12 (bedrooms: `beds`, a 2-4 unit building's total split
              evenly per unit and rounded down; 3 for a house / 2 a unit when unknown; capped at 4), less vacancy, less
              the operating-cost share (taxes not inside), less taxes (annual_taxes, else 2.5% of ARV, noted) and flood
              insurance when flagged = NOI; rental_buyer_max = min(0.78 x ARV, NOI / 0.09) - rehab - 3,000 x units,
              floored to the 1,000 (the engine/rental_yield.py formula); None without FMR rents
    buyer_max = the larger exit (exit "flip" or "rental"; a tie is "flip"; None when neither is above 0);
    fee_target = 5% of buyer_max held to 3,500 .. 8,000; max_contract = buyer_max - the 2,500 fee floor and
    target_contract = buyer_max - fee_target (never below 0); emd = pilot_emd(target_contract); reach = max_contract / ask;
    viable = max_contract > 0, target_contract > 0 and reach >= reach_min (0.70); drag = closing_drag_2026 on the target
    contract; assignment_net = buyer_max - target_contract; double_close_net = assignment_net - double_close_costs(target
    contract to buyer_max, `funding`)["total"] (None when the state has no deed costs on file).

    Every number comes from config/pilot_policy.yaml (its built-in copies while no policy is active) and every assumption is
    a line in `notes`. Never raises on missing data (no ARV, rehab, ask or rents: the affected numbers are None and viable is
    False); a funding name other than closed_title / transactional is a caller's bug (ValueError). Works for any state:
    nothing here reads the state profiles (a state without deed costs on file has no drag and no double-close net)."""
    from engine import quant_pricing as qp
    from engine.rental_yield import floor_1000
    mode = qp.funding_mode(funding)
    pol = qp.pilot_policy()

    def knob(key: str) -> float:
        return qp.pilot_knob(key, pol)

    notes: list[str] = []
    out: dict[str, Any] = {key: None for key in DUAL_EXIT_KEYS}
    out.update(viable=False, notes=notes, policy=str(pol.get("name") or "built-in"), flip_arv=None, rental_detail=None,
               double_close=None)
    if not pol:
        notes.append("no active pilot policy (config/pilot_policy.yaml): the built-in Dec 2026 numbers are used")
    a, r, ask_n = _pilot_num(arv), _pilot_num(rehab), _pilot_num(ask)
    if a is None or a <= 0:
        notes.append("no ARV: nothing to price")
        return out
    if r is None or r < 0:
        notes.append("no rehab figure: nothing to price")
        return out
    u = _pilot_num(units)
    if u is None or u < 1 or u != int(u):
        n_units = 1
        notes.append("unit count unknown: 1 assumed")
    else:
        n_units = int(u)
        if n_units > 4:
            notes.append(f"{n_units} units is outside the pilot's 1-4 unit houses")
    # the flip exit, after the market-velocity and flood haircuts
    cap = knob("velocity.total_cap")
    vh_in = _pilot_num(velocity_haircut_pct)
    vh = min(max(vh_in or 0.0, 0.0), cap)
    if vh_in is None:
        notes.append("no market-velocity figure: no velocity haircut")
    elif vh != vh_in:
        notes.append(f"velocity haircut {vh_in:g} held to {vh:.1%} (0 to the {cap:.0%} cap)")
    status, zone = _flood_status(flood)
    fh = knob("flood.flip_arv_haircut") if status == "flagged" else 0.0
    if status == "flagged":
        notes.append(f"flood zone flagged{f' (zone {zone})' if zone else ''}: flip ARV less {fh:.0%}, rental flood insurance "
                     f"{knob('flood.rental_insurance_per_year'):,.0f} a year")
    elif status == "clear":
        notes.append("flood zone clear: no flood adjustment")
    else:
        notes.append("flood status unknown: no flood adjustment (FEMA's map is never automated; check it by hand)")
    flip_arv = a * (1 - vh - fh)
    multiple = knob("flip.arv_multiple")
    flip_max = max(floor_1000(multiple * flip_arv - r), 0)
    out["flip_arv"] = round(flip_arv, 2)
    notes.append(f"flip exit: {multiple:.0%} x ARV {a:,.0f} less a {vh:.1%} market-velocity haircut"
                 + (f" and the {fh:.0%} flood haircut" if fh else "")
                 + f" = {multiple * flip_arv:,.0f}, less rehab {r:,.0f} = {flip_max:,}")
    # the rental exit
    rental_max, detail, rental_notes = _dec2026_rental(a, r, n_units, beds, fmr_rents, annual_taxes, status == "flagged", pol)
    notes += rental_notes
    out["rental_detail"] = detail
    buyer_max = max(flip_max, rental_max if rental_max is not None else 0)
    exit_name = None if buyer_max <= 0 else ("rental" if rental_max is not None and rental_max > flip_max else "flip")
    out.update(flip_buyer_max=flip_max, rental_buyer_max=rental_max, buyer_max=buyer_max, exit=exit_name)
    notes.append(f"exit: {exit_name or 'none'} (buyer max {buyer_max:,}: flip {flip_max:,}, rental "
                 f"{'none' if rental_max is None else format(rental_max, ',')})")
    # our fee and the contract prices
    fee_floor = int(round(knob("fees.floor")))
    low, high, share = knob("fees.target_low"), knob("fees.target_high"), knob("fees.target_share_of_buyer_max")
    fee_target = int(round(min(max(share * buyer_max, low), high)))
    max_contract, target_contract = max(buyer_max - fee_floor, 0), max(buyer_max - fee_target, 0)
    out.update(fee_floor=fee_floor, fee_target=fee_target, max_contract=max_contract, target_contract=target_contract)
    notes.append(f"fee: floor {fee_floor:,}; target {share:.0%} of the buyer max held to {low:,.0f}-{high:,.0f} = "
                 f"{fee_target:,}; max contract {max_contract:,}, target contract {target_contract:,}")
    reach_min = knob("reach_min")
    reach = max_contract / ask_n if ask_n and ask_n > 0 else None
    if reach is None:
        notes.append("no ask: no reach, so not viable")
    else:
        out["reach"] = round(reach, 4)
        notes.append(f"reach: max contract {max_contract:,} / ask {ask_n:,.0f} = {reach:.1%} (viable from {reach_min:.0%})")
    out["viable"] = bool(max_contract > 0 and target_contract > 0 and reach is not None and reach + 1e-9 >= reach_min)
    if target_contract <= 0:
        notes.append("no contract price leaves the fee: nothing to sign")
        return out
    out["emd"] = pilot_emd(target_contract)
    notes.append(f"earnest money {out['emd']:,} on a {target_contract:,} contract (refundable, due within "
                 f"{knob('emd.due_business_days'):.0f} business days of the Effective Date)")
    drag = qp.closing_drag_2026(state, county, target_contract)
    out["drag"] = drag
    if drag["total"] is None:
        notes.append(f"deed costs: none on file for {drag['state'] or 'this state'}")
    else:
        notes.append(f"deed costs on the {target_contract:,} contract: seller {drag['seller_tax'] + drag['seller_fixed']:,.2f}, "
                     f"buyer {drag['buyer_fixed']:,.2f}" + ("" if drag["complete"] else " (some charges not on file)"))
    out["assignment_net"] = buyer_max - target_contract
    dc = qp.double_close_costs(state, county, target_contract, buyer_max, funding=mode)
    out["double_close"] = dc
    if dc["total"] is None:
        notes.append("double close: no deed costs on file for this state, so no net")
    else:
        out["double_close_net"] = round(out["assignment_net"] - dc["total"], 2)
        notes.append(f"assignment nets {out['assignment_net']:,}; a {mode.replace('_', ' ')} double close nets "
                     f"{out['double_close_net']:,.2f} after {dc['total']:,.2f} in deed costs and funding"
                     + ("" if dc["viable"] else " (not viable in this state)"))
    return out
