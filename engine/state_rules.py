"""National fast-close engine: per-state operating profiles, the blocked-state guard and `verify_deal`.

The desk was built for New Jersey and grew to Eastern PA and Downstate NY (core/states.py). This module adds the
fast-close states (FL TX GA OH IN) and blocks the anti-wholesaling states (IL OK SC) in one place:

* config/state_profiles.yaml holds one profile per state (closing speed, attorney review, resale cost, contract type,
  compliance notes, sources, `verify:` lines for anything that could not be confirmed). It is operating-rule data,
  never legal advice.
* `check_state(state) -> (ok, reason)` is the single refusal every entry point calls (the underwriter's
  `quant_pricing.costs_for` / `quant_offer`, `offer_math.firm_offer`, `partner_blast.pick` / `auto_spec`,
  `contracts` LOI / PSA / assignment / JV). A blocked or unknown state is never scouted, priced, pitched or accepted.
* `costs_for_state` returns the end-buyer cost assumptions for any supported state. One formula, documented below.
* `verify_deal` re-computes a deal from first principles (pure, no network, no database) and rejects it unless the end
  buyer clears 18% ROI and the operator keeps a spread of at least $20,000.

Public API (stable; other modules code against these names): normalize_state, profile, is_blocked, supported_states,
blocked_states, check_state, state_for_zip, costs_for_state, verify_deal. `resale_cost_pct` is a FRACTION (0.06 = 6.0%),
like every `*_pct` in this repository.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import yaml

from core import states as _core_states
from core.config import CONFIG_DIR

log = logging.getLogger(__name__)
PROFILES_FILE = CONFIG_DIR / "state_profiles.yaml"
_ZIP_TEXT = re.compile(r"^\d{5}(?:-?\d{4})?$")
# The Texas equitable-interest disclosure (Tex. Occ. Code 1101.0045; Prop. Code 5.0205): a plain-English sentence, NOT the
# statutory wording (that text could not be retrieved 2026-11-19: the Texas attorney's / TREC form text governs).
TX_EQUITABLE_LINE = ("Texas disclosure: Buyer holds only an equitable interest under this contract and does not own the "
                     "property; Buyer may assign this contract or resell that interest, and Buyer is not acting as the "
                     "Seller's broker or agent.")


@dataclass(frozen=True)
class StateProfile:
    code: str
    name: str
    close_days_min: int
    close_days_max: int
    attorney_review: bool
    review_days: int
    resale_cost_pct: float              # fraction: total seller-side resale cost (commission + closing + transfer)
    contract_type: str
    compliance_notes: list[str]
    assignable: bool
    double_close_default: bool
    blocked_regulatory: bool
    sources: list[str]
    live: bool
    resale_cost_pct_max: float | None = None
    hold_months: int = 6
    blocked_reason: str = ""
    verify_notes: list[str] = field(default_factory=list)
    loi_disclosure: str = ""            # the state's required-disclosure sentence for an offer (plain words, what the review found)
    loi_disclosure_verify: bool = False  # True = the disclosure cannot be stated with confidence: no offer document until an attorney supplies it

    @property
    def inspection_days(self) -> int:
        """Inspection period in a fast-close LOI: the profile's fastest close, held to the operator's 7-10 day band."""
        return int(min(10, max(7, self.close_days_min)))

    @property
    def equitable_interest_disclosure(self) -> bool:
        return self.code == "TX"


@dataclass
class DealVerdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    numbers: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "reasons": list(self.reasons), "numbers": dict(self.numbers)}


@lru_cache(maxsize=1)
def _raw() -> dict[str, Any]:
    try:
        data = yaml.safe_load(PROFILES_FILE.read_text())
    except (OSError, yaml.YAMLError) as exc:          # noqa: BLE001 - a missing / broken file: built-in defaults, fail closed
        log.warning("state_profiles.yaml unreadable (%s): built-in defaults", type(exc).__name__)
        return {}
    return data if isinstance(data, dict) else {}


def reload() -> None:
    _raw.cache_clear()
    _profiles.cache_clear()


# Safe per-state defaults when the YAML entry is missing or malformed (never a reason to lose NJ / NY / PA, never a way to
# unblock IL / OK / SC): the nominal resale-cost percent of each state's profile.
_DEFAULT_RESALE = {"NJ": 0.065, "NY": 0.07, "PA": 0.065}
_FALLBACK_RESALE = 0.06


def _pct(value: Any, default: float, *, allow_zero: bool = False) -> tuple[float, bool]:
    """(fraction, valid). A resale percent must be a FRACTION in (0, 0.2): 6 or '6%' (a typo for 0.06) is replaced."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default, False
    if not math.isfinite(f) or f < 0 or f >= 0.2 or (f == 0 and not allow_zero):
        return default, False
    return f, True


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _build_profile(code: str, d: dict[str, Any]) -> StateProfile:
    """One profile from its YAML entry, validated: a missing / malformed field takes a safe default (noted in verify_notes
    and logged), the anti-wholesaling states stay blocked whatever the YAML says."""
    d = d if isinstance(d, dict) else {}
    notes = [str(x) for x in _list(d.get("verify"))]
    hard_blocked = code in _core_states.BLOCKED_STATES
    close = _list(d.get("close_days"))[:2]
    lo, hi = (_int(close[0], 0), _int(close[1], 0)) if len(close) == 2 else (0, 0)
    blocked = hard_blocked or bool(d.get("blocked_regulatory", False))
    default_pct = _DEFAULT_RESALE.get(code, _FALLBACK_RESALE)
    pct, ok = _pct(d.get("resale_cost_pct", default_pct if not blocked else 0.0), 0.0 if blocked else default_pct,
                   allow_zero=blocked)
    if not ok:
        notes.append(f"config: resale_cost_pct {d.get('resale_cost_pct')!r} is not a fraction between 0 and 0.2; "
                     f"{pct:g} is used until the YAML is fixed")
        log.warning("state_profiles.yaml: %s resale_cost_pct %r is invalid", code, d.get("resale_cost_pct"))
    pct_max = None
    if d.get("resale_cost_pct_max") is not None:
        pct_max, ok_max = _pct(d.get("resale_cost_pct_max"), pct)
        if not ok_max:
            notes.append(f"config: resale_cost_pct_max {d.get('resale_cost_pct_max')!r} is invalid and was replaced")
    return StateProfile(
        code=code, name=str(d.get("name") or _core_states.NAMES.get(code) or code), close_days_min=lo, close_days_max=hi,
        attorney_review=bool(d.get("attorney_review", False)), review_days=_int(d.get("review_days"), 0),
        resale_cost_pct=pct, contract_type=str(d.get("contract_type") or ""),
        compliance_notes=[str(x) for x in _list(d.get("compliance_notes"))], assignable=bool(d.get("assignable", False)),
        double_close_default=bool(d.get("double_close_default", False)), blocked_regulatory=blocked,
        sources=[str(x) for x in _list(d.get("sources"))], live=bool(d.get("live", False)),
        resale_cost_pct_max=pct_max, hold_months=_int(d.get("hold_months"), 6), blocked_reason=str(d.get("blocked_reason") or ""),
        verify_notes=notes, loi_disclosure=str(d.get("loi_disclosure") or "").strip(),
        loi_disclosure_verify=bool(d.get("loi_disclosure_verify", False)))


@lru_cache(maxsize=1)
def _profiles() -> dict[str, StateProfile]:
    out: dict[str, StateProfile] = {}
    states = _raw().get("states")
    for code, d in (states.items() if isinstance(states, dict) else ()):
        code = str(code).strip().upper()
        try:
            out[code] = _build_profile(code, d)
        except Exception as exc:                      # noqa: BLE001 - one bad entry never takes the other states down
            log.warning("state_profiles.yaml: %s skipped (%s)", code, type(exc).__name__)
    # the states core/states.py hard-codes always have a profile: NJ / NY / PA keep working, IL / OK / SC stay blocked
    for code in _core_states.STATES + _core_states.BLOCKED_STATES:
        if code not in out:
            out[code] = _build_profile(code, {"name": _core_states.NAMES.get(code)})
    return out


def floors() -> dict[str, float]:
    """The operator's deal floors for verify_deal (config/state_profiles.yaml `deal_floors`)."""
    base = {"min_roi": 0.18, "min_profit": 45000.0, "min_spread": 20000.0, "default_fee": 20000.0,
            "arv_to_ask_max": 1.6, "min_comps": 3}
    base.update({k: float(v) for k, v in (_raw().get("deal_floors") or {}).items()})
    return base


# -- state identity -------------------------------------------------------------------------------------
def state_for_zip(zip_code: Any) -> str | None:
    """USPS ZIP prefix -> state code for the 11 states the desk knows (core/states.py owns the ranges)."""
    return _core_states.state_for_zip(zip_code)


def normalize_state(value: Any) -> str | None:
    """Two-letter code from a code ("fl"), a name ("Florida") or a ZIP ("33101", "33101-1234"); None when unknown."""
    st = _core_states.normalize(value)
    if st:
        return st
    s = str(value or "").strip()
    if _ZIP_TEXT.match(s):
        return state_for_zip(s)
    return None


def profile(state: Any) -> StateProfile:
    """The profile for a state (a code, a name or a ZIP). ValueError for a state the desk does not know."""
    st = normalize_state(state)
    p = _profiles().get(st or "")
    if p is None:
        raise ValueError(f"unknown state {state!r}: the desk knows {', '.join(supported_states() + blocked_states())}")
    return p


def is_blocked(state: Any) -> bool:
    """True for an anti-wholesaling state (IL OK SC): never scouted, priced, pitched or accepted."""
    st = normalize_state(state)
    p = _profiles().get(st or "")
    return bool((st in _core_states.BLOCKED_STATES) or (p and p.blocked_regulatory))


def supported_states() -> list[str]:
    """The sellable states, in order: NJ NY PA FL TX GA OH IN."""
    return [c for c, p in _profiles().items() if not (p.blocked_regulatory or c in _core_states.BLOCKED_STATES)]


def blocked_states() -> list[str]:
    return [c for c, p in _profiles().items() if p.blocked_regulatory or c in _core_states.BLOCKED_STATES]


def check_state(state: Any) -> tuple[bool, str]:
    """(ok, reason). Not ok for a blocked state (the reason names the statute) or one the desk does not operate in."""
    st = normalize_state(state)
    raw = str(state or "").strip()
    if st is None:
        if not raw:
            return False, "no state given: the desk does not price or contact a deal without one"
        return False, (f"{raw!r} is not a state the desk operates in (supported: {', '.join(supported_states())}); "
                       f"blocked: {', '.join(blocked_states())}")
    p = _profiles().get(st)
    if st in _core_states.BLOCKED_STATES or (p is not None and p.blocked_regulatory):
        # core.states.BLOCKED_STATES is the floor: a YAML edit can add a blocked state but never unblock IL / OK / SC
        name = p.name if p is not None else _core_states.NAMES.get(st, st)
        return False, (f"{name} is blocked (anti-wholesaling state, operator rule): no scouting, pricing, pitching or "
                       f"acceptance. {p.blocked_reason if p is not None else ''}").strip()
    if p is None:
        return False, f"{st} has no state profile"
    return True, ""


def disclosure_line(state: Any) -> str:
    """The plain-words required-disclosure sentence an offer to a seller in this state carries ("" when none applies).
    Texas keeps its equitable-interest sentence; OH / IN come from config/state_profiles.yaml `loi_disclosure`."""
    st = normalize_state(state)
    if st == "TX":
        return TX_EQUITABLE_LINE
    p = _profiles().get(st or "")
    return p.loi_disclosure if (p is not None and not p.loi_disclosure_verify) else ""


def check_disclosure(state: Any) -> tuple[bool, str]:
    """(ok, reason). Not ok when the state's required seller disclosure could not be stated with confidence
    (`loi_disclosure_verify: true`): no offer document, priced offer or contract paper until an attorney supplies the text."""
    st = normalize_state(state)
    p = _profiles().get(st or "")
    if p is not None and p.loi_disclosure_verify:
        return False, (f"{p.name}: the required seller disclosure for a wholesale offer could not be confirmed (see "
                       f"config/state_profiles.yaml states.{p.code}.verify); no offer or contract document until a "
                       f"{p.name} attorney supplies the text and the profile's loi_disclosure_verify flag is cleared.")
    return True, ""


def require_state(state: Any) -> str:
    """The normalized code of a supported state, or ValueError with the reason (blocked / unknown)."""
    ok, reason = check_state(state)
    if not ok:
        raise ValueError(reason)
    return str(normalize_state(state))


# -- costs ----------------------------------------------------------------------------------------------
def resale_transfer_block(state: str) -> dict[str, Any]:
    """The `transfer_tax` block quant_pricing uses for a profile-priced state (FL TX GA OH IN).

    ONE formula: the profile's `resale_cost_pct` is the reseller's TOTAL seller-side cost as a share of the resale price,
    and quant_pricing already charges a 5% commission (`resale_commission_pct`) and a 0.5% seller closing
    (`seller_closing_pct`), so the transfer-tax / other-fees share is
    ``resale_cost_pct - commission - seller_closing`` (6.0% - 5.0% - 0.5% = 0.5%), paid entirely by the seller
    (seller_share 1.0: the purchase side adds nothing beyond the buyer closing %). Resale costs then total exactly
    ``resale_cost_pct x price``."""
    from engine import quant_pricing as qp
    p = profile(state)
    eb = qp.costs()["end_buyer"]
    rate = max(0.0, round(p.resale_cost_pct - float(eb["resale_commission_pct"]) - float(eb["seller_closing_pct"]), 6))
    return {"model": "flat_pct", "state_pct": rate, "local_default_pct": 0.0, "seller_share": 1.0,
            "source": f"config/state_profiles.yaml states.{p.code}.resale_cost_pct"}


def costs_for_state(state: Any, *, city: str | None = None, county: str | None = None) -> dict[str, Any]:
    """The quant_pricing cost assumptions for any supported state (ValueError for a blocked / unknown one).

    NJ / PA / NY are exactly `quant_pricing.costs_for` (their statutory transfer-tax tables and local PA / NY rates);
    FL / TX / GA / OH / IN are the NJ operating defaults with the `states:` block of config/nj_deal_costs.yaml laid on
    top (tax rate, insurance) and the transfer-tax share solved from the profile's resale percent
    (`resale_transfer_block`), the profile's hold months, and `state_code` set."""
    from engine import quant_pricing as qp
    st = require_state(state)
    return qp.costs_for(st, city=city, county=county)


# -- verify_deal ----------------------------------------------------------------------------------------
def _num(deal: dict[str, Any], key: str, bad: list[str]) -> float | None:
    v = deal.get(key)
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        bad.append(f"{key} is not a number")
        return None
    if not math.isfinite(f):
        bad.append(f"{key} is not a finite number")
        return None
    return f


def _comp_count(deal: dict[str, Any]) -> int:
    c = deal.get("comps")
    if isinstance(c, (list, tuple)):
        return len(c)
    try:
        return int(c or 0)
    except (TypeError, ValueError):
        return 0


def verify_deal(deal: dict[str, Any], *, min_spread: float | None = None) -> DealVerdict:
    """Re-compute a deal from first principles and accept or reject it. Pure: no network, no database.

    deal keys: state, address, city, county, zip, ask, arv, rehab, offer (the all-in price the end buyer pays = our
    contract price + fee) OR max_offer (our contract price; offer = max_offer + fee), fee (default $20,000), sqft, taxes,
    units, vacant, dom, flood (1-10 or None), comps (a count or a list; needed when arv > 1.6 x ask).

    The end buyer's P&L is `quant_pricing.buyer_economics` under the state's cost profile: price + rehab + 10% rehab
    contingency + buyer closing + taxes / insurance / utilities for the hold months + capital cost, against the resale at
    ARV less the profile's resale costs (commission + closing + transfer). Rejected when: the state is blocked or not
    supported (or the ZIP and state disagree); any number is not finite; ask is missing; arv <= 0; rehab missing or < 0;
    arv > 1.6 x ask without 3+ comps; flood outside 1-10; the buyer's ROI is under 18%; the buyer's profit is under the
    $45,000 floor (the other half of buyer_max); the operator spread (offer - contract price) is under $20,000 or the fee
    is. `numbers` always carries buyer_max (the highest all-in price at which the buyer still clears 18% ROI and the
    profit floor), roi_at_offer, profit_at_offer, spread, carry (taxes + insurance + utilities over the hold),
    resale_costs and more, whenever the inputs were computable."""
    from engine import offer_math as om
    from engine import quant_pricing as qp
    fl = floors()
    if min_spread is not None:                         # an explicit, operator-chosen floor (scripts/ingest_scout_batch --min-spread)
        fl = {**fl, "min_spread": float(min_spread)}
    reasons: list[str] = []
    numbers: dict[str, Any] = {}
    bad: list[str] = []
    # -- which state -----------------------------------------------------------------------------------
    named = normalize_state(deal.get("state"))
    by_zip = state_for_zip(deal.get("zip"))
    raw_state = str(deal.get("state") or "").strip()
    state = named or by_zip
    if raw_state and named is None:
        # a state text the engine cannot read ("Ill.", "Okla.") is refused whatever the ZIP says: it is never ignored
        reasons.append(check_state(raw_state)[1])
        state = None
    elif not raw_state and not by_zip:
        reasons.append(check_state(None)[1])
    elif named and by_zip and named != by_zip:
        reasons.append(f"state {named} and ZIP {deal.get('zip')} ({by_zip}) disagree")
    for st in {named, by_zip} - {None}:
        ok, why = check_state(st)
        if not ok:
            reasons.append(why)
    numbers["state"] = state
    ask = _num(deal, "ask", bad)
    arv = _num(deal, "arv", bad)
    rehab = _num(deal, "rehab", bad)
    offer = _num(deal, "offer", bad)
    max_offer = _num(deal, "max_offer", bad)
    fee_in = _num(deal, "fee", bad)
    taxes = _num(deal, "taxes", bad)
    contract_in = _num(deal, "contract_price", bad)
    flood = deal.get("flood")
    reasons.extend(bad)                              # after the last _num call: every unreadable number is reported
    if ask is None or ask <= 0:
        if "ask is not" not in " ".join(bad):
            reasons.append("ask is missing")
    if arv is None or arv <= 0:
        if "arv is not" not in " ".join(bad):
            reasons.append("arv must be above zero")
    if rehab is None:
        if "rehab is not" not in " ".join(bad):
            reasons.append("rehab is missing")
    elif rehab < 0:
        reasons.append("rehab cannot be negative")
    if flood is not None:
        try:
            if not (1 <= float(flood) <= 10) or not math.isfinite(float(flood)):
                reasons.append("flood must be 1-10 or None")
        except (TypeError, ValueError):
            reasons.append("flood must be 1-10 or None")
    if arv and ask and arv > fl["arv_to_ask_max"] * ask and _comp_count(deal) < int(fl["min_comps"]):
        reasons.append(f"ARV is above {fl['arv_to_ask_max']:.1f} x the ask with fewer than {int(fl['min_comps'])} comps")
    # -- price, fee, spread ----------------------------------------------------------------------------
    contract = max_offer if max_offer is not None else contract_in
    if contract is not None and contract <= 0:
        reasons.append("contract price must be above zero")
    if offer is None and contract is None:
        reasons.append("no offer or max_offer")
    if offer is None and contract is not None:
        offer = contract + (fee_in if fee_in is not None else fl["default_fee"])
    if offer is not None and offer <= 0:
        reasons.append("offer must be above zero")
    fee = fee_in if fee_in is not None else (offer - contract if (offer is not None and contract is not None)
                                             else fl["default_fee"])
    spread = (offer - contract) if (offer is not None and contract is not None) else fee
    numbers.update({"offer": offer, "contract_price": contract, "fee": fee, "spread": spread})
    if fee is not None and fee < fl["min_spread"]:
        reasons.append(f"fee {fee:,.0f} is under the {fl['min_spread']:,.0f} minimum")
    if spread is not None and spread < fl["min_spread"] and (contract is not None):
        reasons.append(f"operator spread {spread:,.0f} is under the {fl['min_spread']:,.0f} minimum")
    # -- the end buyer's math --------------------------------------------------------------------------
    computable = (state is not None and not any(is_blocked(s) for s in {named, by_zip} - {None}) and arv and arv > 0
                  and rehab is not None and rehab >= 0 and offer is not None and offer > 0 and not bad)
    if computable:
        try:
            cfg = costs_for_state(state, city=deal.get("city"), county=deal.get("county"))
            econ = qp.buyer_economics(offer, arv=arv, repairs=rehab, annual_taxes=taxes, cfg=cfg)
            bmax_raw, binding = qp.solve_buyer_max(arv=arv, repairs=rehab, annual_taxes=taxes,
                                                   min_roi=fl["min_roi"], min_profit=fl["min_profit"], cfg=cfg)
            resale = qp.resale_costs(arv, cfg)
        except Exception as exc:                     # noqa: BLE001 - a deal that cannot be priced is rejected, not guessed
            reasons.append(f"pricing failed: {type(exc).__name__}")
        else:
            profit = float(econ.profit)
            # the floor is compared on the UNROUNDED ratio (buyer_economics rounds roi to 4 decimals, so 17.996% shows as
            # 18.00%); `roi_at_offer` keeps the rounded figure for display
            roi_exact = (profit / float(econ.total_investment)) if float(econ.total_investment) > 0 else float(econ.roi)
            roi = round(roi_exact, 4)
            numbers.update({
                "buyer_max": float(math.floor(bmax_raw / 100) * 100), "buyer_max_binding": binding,
                "roi_at_offer": roi, "profit_at_offer": profit, "carry": round(econ.taxes_held + econ.carry, 2),
                "taxes_held": econ.taxes_held, "insurance_utilities": econ.carry, "capital_cost": econ.capital_cost,
                "buyer_closing": econ.buyer_closing, "rehab_with_contingency": round(econ.rehab + econ.rehab_contingency, 2),
                "total_investment": econ.total_investment, "resale_costs": resale.total,
                "resale_cost_pct": round(resale.total / arv, 4), "resale_net": econ.resale_net,
                "hold_months": econ.holding_months, "state_resale_cost_pct": profile(state).resale_cost_pct})
            if roi_exact < fl["min_roi"] - 1e-9:
                shown = f"{roi_exact:.1%}"
                if shown == f"{fl['min_roi']:.1%}":
                    shown = f"{roi_exact:.3%}"
                reasons.append(f"buyer ROI {shown} is under the {fl['min_roi']:.0%} floor")
            if profit < fl["min_profit"]:
                reasons.append(f"buyer profit {profit:,.0f} is under the {fl['min_profit']:,.0f} floor")
            if numbers["buyer_max"] <= 0:
                reasons.append("no price an end buyer could pay clears the floors")
            try:
                numbers["velocity"] = om.velocity_score({
                    "state": state, "vacant": deal.get("vacant"), "dom": deal.get("dom"), "flood": flood,
                    "spread": profit})
            except Exception:                        # noqa: BLE001 - the score is informational
                numbers["velocity"] = None
    return DealVerdict(ok=not reasons, reasons=list(dict.fromkeys(reasons)), numbers=numbers)
