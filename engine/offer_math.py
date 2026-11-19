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

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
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
MIN_BUYOUT_FEE = 5_000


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
        fee -= 5_000
    return float(fee)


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
