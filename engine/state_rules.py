"""National fast-close engine: per-state operating profiles, the blocked-state guard and `verify_deal`.

The desk was built for New Jersey and grew to Eastern PA and Downstate NY (core/states.py). This module adds the
fast-close states (FL TX GA OH IN NC) and blocks the anti-wholesaling states (IL OK SC) in one place:

* config/state_profiles.yaml holds one profile per state (closing speed, attorney review, resale cost, contract type,
  compliance notes, sources, `verify:` lines for anything that could not be confirmed). It is operating-rule data,
  never legal advice.
* `check_state(state) -> (ok, reason)` is the single refusal every entry point calls (the underwriter's
  `quant_pricing.costs_for` / `quant_offer`, `offer_math.firm_offer`, `partner_blast.pick` / `auto_spec`,
  `contracts` LOI / PSA / assignment / JV). A blocked or unknown state is never scouted, priced, pitched or accepted.
* `costs_for_state` returns the end-buyer cost assumptions for any supported state. One formula, documented below.
* `verify_deal` re-computes a deal from first principles (pure, no network, no database). The operator's fee is a
  DESCENDING WATERFALL ($25,000 -> $20,000 -> $15,000 -> $10,000 -> $5,000): the highest fee at which the end buyer still
  clears 18% ROI and the ARV-scaled profit floor ($20K / $25K / $35K / $45K by ARV, config/state_profiles.yaml
  `deal_floors`); `fee_below_floor` only when even $5,000 does not clear. A deal that clears but rests on thin evidence
  (fewer than 3 comps, or no sqft) is tier PASS_CASH_SPEC: cash buyers only, human only, never auto-offered.

Public API (stable; other modules code against these names): normalize_state, profile, is_blocked, supported_states,
blocked_states, check_state, state_for_zip, costs_for_state, verify_deal, floors, fee_ladder, profit_floor. `resale_cost_pct` is a FRACTION (0.06 = 6.0%),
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
STATUTORY_FILE = CONFIG_DIR / "statutory_disclosures.yaml"
# States whose offer paper carries a verbatim statutory disclosure document (config/statutory_disclosures.yaml): Ohio's
# separate wholesaler disclosure (R.C. 5301.95) and Texas's equitable-interest text (Occ. Code 1101.0045; Prop. Code 5.0205).
STATUTORY_STATES = ("OH", "TX")
# The Texas equitable-interest disclosure sentence the LOI and e-mail terms carry. The statutes prescribe no wording (the
# Occupations Code asks for the nature of the interest in writing), so this is the operator's plain-English statement; the
# verbatim statute text travels beside it in the separate tx_disclosure document (2026-11-19, statutory_disclosures.yaml).
TX_EQUITABLE_LINE = ("Texas disclosure: Buyer holds only an equitable interest under this contract and does not own the "
                     "property; Buyer intends to assign this contract or resell that interest, and Buyer is not acting as the "
                     "Seller's broker or agent.")
# BEFORE an acquisition contract is executed the buyer holds NO interest, so no draft may say it does (operator P0, 2026-12-01). The line above is the
# executed-contract wording; this one is what every pre-contract LOI / e-mail carries.
TX_PRECONTRACT_LINE = ("Texas disclosure: Buyer holds no interest in the property today. If the parties sign a contract, Buyer would hold only an equitable "
                       "interest under it and not ownership of the property; Buyer may assign or resell that interest, and Buyer is not acting as the "
                       "Seller's broker or agent.")
_EXECUTED_STAGES = {"UNDER_CONTRACT", "ASSIGNED", "CLOSED", "CLOSING"}


def acquisition_executed(deal: Any) -> bool:
    """True only when the deal record shows an executed acquisition contract: a recorded contract date, a contract / closing stage, or an explicit
    `contract_executed` flag. A lead object or a dict; anything else (None, an offer stage, a queue item) is NOT executed."""
    if deal is None:
        return False
    get = (lambda k: deal.get(k)) if isinstance(deal, dict) else (lambda k: getattr(deal, k, None))
    if get("contract_executed") is True or bool(get("contract_date")):
        return True
    return str(get("stage") or "").upper() in _EXECUTED_STAGES


def tx_equitable_line(executed: bool = False) -> str:
    return TX_EQUITABLE_LINE if executed else TX_PRECONTRACT_LINE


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
    outreach_cleared: bool = False      # a state attorney cleared automatic outreach (default: NJ and NY only; every other state false)
    market_contract_only: bool = False  # marketing is limited to the contract interest, never the property (NC)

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
    tier: str = ""                      # "PASS" / "PASS_CASH_SPEC" when ok, "" when rejected

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "reasons": list(self.reasons), "numbers": dict(self.numbers), "tier": self.tier}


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
    _statutory.cache_clear()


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
        loi_disclosure_verify=bool(d.get("loi_disclosure_verify", False)),
        # outreach_cleared: true only for NJ / NY unless the YAML says so; a blocked state is never cleared
        outreach_cleared=bool(d.get("outreach_cleared", code in ("NJ", "NY"))) and not blocked,
        market_contract_only=bool(d.get("market_contract_only", False)))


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


DEFAULT_FEE_LADDER = (25000.0, 20000.0, 15000.0, 10000.0, 5000.0, 2500.0, 1000.0)
MIN_FEE_OVERRIDE: float | None = None    # v7.1: tests pin the pre-v7.1 $5,000 floor here; production reads deal_floors.min_spread ($1,000)
# (ARV below, the end buyer's minimum profit); None = no ceiling. The operator's numbers, 2026-11-19.
DEFAULT_PROFIT_TIERS: tuple[tuple[float | None, float], ...] = ((200000.0, 20000.0), (300000.0, 25000.0),
                                                                (500000.0, 35000.0), (None, 45000.0))


def floors() -> dict[str, float]:
    """The operator's scalar deal floors for verify_deal (config/state_profiles.yaml `deal_floors`). The fee ladder and the
    ARV-scaled profit tiers have their own readers: `fee_ladder()` and `profit_floor(arv)`."""
    base = {"min_roi": 0.18, "min_spread": 1000.0, "arv_to_ask_max": 1.6, "min_comps": 3, "thin_comps": 3,
            "thin_arv_as_cash_spec": 1.0}
    for k, v in (_raw().get("deal_floors") or {}).items():
        if k in base:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                base[k] = f
    if MIN_FEE_OVERRIDE is not None:
        base["min_spread"] = float(MIN_FEE_OVERRIDE)
    return base


def fee_ladder(min_fee: float | None = None) -> list[float]:
    """The fees verify_deal tries, highest first (default $25,000 / $20,000 / $15,000 / $10,000 / $5,000), keeping only
    those at or above `min_fee` (default: deal_floors.min_spread). A malformed YAML list falls back to the default."""
    raw = (_raw().get("deal_floors") or {}).get("fee_ladder")
    vals: list[float] = []
    for v in (raw if isinstance(raw, (list, tuple)) else ()):
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and f > 0:
            vals.append(f)
    ladder = sorted(set(vals), reverse=True) or list(DEFAULT_FEE_LADDER)
    floor = floors()["min_spread"] if min_fee is None else float(min_fee)
    return [f for f in ladder if f >= floor - 1e-9]


def profit_tiers() -> list[tuple[float | None, float]]:
    """The ARV-scaled end-buyer profit floors, ascending: [(200000, 20000), (300000, 25000), (500000, 35000), (None, 45000)].
    Read from `deal_floors.profit_tiers`; a malformed list falls back to the built-in tiers."""
    raw = (_raw().get("deal_floors") or {}).get("profit_tiers")
    out: list[tuple[float | None, float]] = []
    for t in (raw if isinstance(raw, (list, tuple)) else ()):
        if not isinstance(t, dict):
            return list(DEFAULT_PROFIT_TIERS)
        try:
            below = None if t.get("arv_below") in (None, "") else float(t["arv_below"])
            prof = float(t["min_profit"])
        except (KeyError, TypeError, ValueError):
            return list(DEFAULT_PROFIT_TIERS)
        if (below is not None and not math.isfinite(below)) or not math.isfinite(prof) or prof < 0:
            return list(DEFAULT_PROFIT_TIERS)
        out.append((below, prof))
    out.sort(key=lambda t: (t[0] is None, t[0] or 0.0))
    if not out or out[-1][0] is not None:
        return list(DEFAULT_PROFIT_TIERS)                # a table with no open-ended top tier is incomplete
    return out


def profit_floor(arv: Any) -> float:
    """The end buyer's minimum profit at this ARV: $20,000 below $200K, $25,000 below $300K, $35,000 below $500K, $45,000
    from $500K up (config/state_profiles.yaml `deal_floors.profit_tiers`); always paired with ROI >= 18%. An unreadable
    ARV gets the top tier. quant_pricing's live NJ buyer_max floors are separate and unchanged."""
    try:
        a = float(arv)
    except (TypeError, ValueError):
        a = math.inf
    if not math.isfinite(a):
        a = math.inf
    for below, prof in profit_tiers():
        if below is None or a < below:
            return prof
    return profit_tiers()[-1][1]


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
    """The sellable states, in order: NJ NY PA FL TX GA OH IN NC."""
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


# -- verbatim statutory disclosures ---------------------------------------------------------------------
@dataclass(frozen=True)
class StatutoryDisclosure:
    """One state's verbatim statute text (config/statutory_disclosures.yaml), validated at load."""
    state: str
    name: str
    citation: str
    source_url: str
    retrieved: str
    verified_by: str
    document_type: str
    title: str
    text: str                                   # OH: the form text; TX: the two sections, blank-line separated
    sections: tuple[tuple[str, str], ...]       # (citation, verbatim text); OH: one entry, the form
    signature_lines: tuple[str, ...] = ()       # OH: the statute's own owner / wholesaler signature lines, as printed
    min_font_points: int = 0                    # OH: 12
    boldface: bool = False
    separate_document: bool = False
    requirements: tuple[tuple[str, str], ...] = ()   # the statute's own words for each requirement (substrings of the statute)
    statute_text: str = ""                      # OH: the whole section, for the attorney; TX: ""
    effective: str = ""
    enacted_by: str = ""


_WS = re.compile(r"\s+")


def _norm_text(text: str) -> str:
    return _WS.sub(" ", str(text or "")).strip()


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _need_str(d: dict[str, Any], key: str) -> str:
    v = d.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{key} is missing")
    return v


def _check_common(code: str, d: dict[str, Any]) -> None:
    from datetime import date
    if not str(_need_str(d, "source_url")).startswith("https://"):
        raise ValueError("source_url must be an https URL")
    date.fromisoformat(_need_str(d, "retrieved"))
    if "attorney must confirm" not in _need_str(d, "verified_by"):
        raise ValueError("verified_by must say an attorney must confirm before use")
    for key in ("name", "document_type", "title"):
        _need_str(d, key)


def _build_ohio(d: dict[str, Any]) -> StatutoryDisclosure:
    _check_common("OH", d)
    form, full = _need_str(d, "form_text").strip(), _need_str(d, "statute_text").strip()
    for text, key in ((form, "form_text_sha256"), (full, "statute_text_sha256")):
        if _sha(text) != d.get(key):
            raise ValueError(f"{key} does not match the text (an edit to the statute wording)")
    if _norm_text(form) not in _norm_text(full):
        raise ValueError("form_text is not part of statute_text")
    sig = tuple(str(x) for x in (d.get("signature_lines") or ()))
    if len(sig) != 2 or " ".join(sig) != form[-len(" ".join(sig)):] or "Property owner signature" not in sig[0] \
            or "Wholesaler signature" not in sig[1]:
        raise ValueError("signature_lines must be the statute's two signature lines, the end of form_text")
    pts = d.get("min_font_points")
    if not isinstance(pts, int) or isinstance(pts, bool) or pts < 12:
        raise ValueError("min_font_points must be an integer of at least 12")
    if d.get("boldface") is not True or d.get("separate_document") is not True:
        raise ValueError("boldface and separate_document must be true")
    for needle in ("twelve points", "signed and dated by the record owner", "wholesaler"):
        if needle not in form:
            raise ValueError(f"form_text lacks {needle!r}")
    reqs = d.get("requirements") or {}
    if not isinstance(reqs, dict) or not reqs:
        raise ValueError("requirements are missing")
    for key, text in reqs.items():
        if _norm_text(text) not in _norm_text(full):
            raise ValueError(f"requirement {key} is not the statute's own words")
    return StatutoryDisclosure(
        "OH", str(d["name"]), _need_str(d, "citation"), d["source_url"], d["retrieved"], d["verified_by"],
        d["document_type"], d["title"], form, ((d["citation"], form),), sig, pts, True, True,
        tuple((str(k), str(v)) for k, v in reqs.items()), full, str(d.get("effective") or ""),
        str(d.get("enacted_by") or ""))


def _build_texas(d: dict[str, Any]) -> StatutoryDisclosure:
    _check_common("TX", d)
    secs = d.get("sections")
    if not isinstance(secs, list) or len(secs) < 2:
        raise ValueError("sections must list Occupations Code 1101.0045 and Property Code 5.0205")
    out: list[tuple[str, str]] = []
    reqs: list[tuple[str, str]] = []
    for sec in secs:
        text = _need_str(sec, "text").strip()
        if _sha(text) != sec.get("sha256"):
            raise ValueError(f"sha256 does not match the text of {sec.get('citation')} (an edit to the statute wording)")
        req = _need_str(sec, "requirement")
        if _norm_text(req) not in _norm_text(text):
            raise ValueError("requirement is not the statute's own words")
        out.append((_need_str(sec, "citation"), text))
        reqs.append((sec["citation"], req))
    joined = " ".join(c for c, _ in out)
    if "1101.0045" not in joined or "5.0205" not in joined:
        raise ValueError("sections must be Occupations Code 1101.0045 and Property Code 5.0205")
    return StatutoryDisclosure(
        "TX", str(d["name"]), " and ".join(c for c, _ in out), d["source_url"], d["retrieved"], d["verified_by"],
        d["document_type"], d["title"], "\n\n".join(t for _, t in out), tuple(out), (), 0, False, False,
        tuple(reqs), "", str(d.get("effective") or ""), str(d.get("enacted_by") or ""))


@lru_cache(maxsize=1)
def _statutory() -> tuple[dict[str, StatutoryDisclosure], dict[str, str]]:
    """({state: disclosure}, {state: why it was rejected}). A state that fails validation is absent (fail closed)."""
    good: dict[str, StatutoryDisclosure] = {}
    bad: dict[str, str] = {}
    try:
        data = yaml.safe_load(STATUTORY_FILE.read_text(encoding="utf-8"))
        states = data.get("states") if isinstance(data, dict) else None
        if not isinstance(states, dict):
            raise ValueError("no states block")
    except (OSError, yaml.YAMLError, ValueError, AttributeError) as exc:      # noqa: BLE001 - unreadable: nothing is available
        reason = f"statutory_disclosures.yaml unreadable ({type(exc).__name__})"
        log.warning(reason)
        return {}, {st: reason for st in STATUTORY_STATES}
    for st in STATUTORY_STATES:
        try:
            d = states.get(st)
            if not isinstance(d, dict):
                raise ValueError(f"no {st} entry")
            good[st] = _build_ohio(d) if st == "OH" else _build_texas(d)
        except (ValueError, KeyError, TypeError) as exc:
            bad[st] = f"{st}: {exc}"
            log.warning("statutory disclosure %s rejected: %s", st, exc)
    return good, bad


def statutory_disclosure(state: Any) -> StatutoryDisclosure | None:
    """The validated verbatim disclosure for OH / TX, or None (another state, or the YAML failed validation)."""
    st = normalize_state(state)
    return _statutory()[0].get(st or "")


def disclosure_text(state: Any) -> str:
    """The verbatim statutory disclosure text for a state ("" when none applies or it failed validation): Ohio's form
    text (R.C. 5301.95(B)(1)); Texas's Occupations Code 1101.0045 and Property Code 5.0205 sections, blank-line separated."""
    d = statutory_disclosure(state)
    return d.text if d is not None else ""


def statutory_errors() -> dict[str, str]:
    """Why each statutory state's disclosure was rejected at load (empty when all are valid)."""
    return dict(_statutory()[1])


def statutory_texts() -> list[str]:
    """Every verbatim statutory string (form, whole section, each Texas section), longest first: the e-mail guard never
    rewrites any of them."""
    out: list[str] = []
    for d in _statutory()[0].values():
        out += [t for _, t in d.sections]
        if d.statute_text:
            out.append(d.statute_text)
    return sorted({_norm_text(t) for t in out if t}, key=len, reverse=True)


def disclosure_line(state: Any, executed: bool = False) -> str:
    """The plain-words required-disclosure sentence an offer to a seller in this state carries ("" when none applies).
    Texas keeps its equitable-interest sentence; OH / IN come from config/state_profiles.yaml `loi_disclosure`."""
    st = normalize_state(state)
    if st == "TX":
        return tx_equitable_line(executed)
    p = _profiles().get(st or "")
    return p.loi_disclosure if (p is not None and not p.loi_disclosure_verify) else ""


def check_disclosure(state: Any) -> tuple[bool, str]:
    """(ok, reason). Not ok when the state's required seller disclosure could not be stated with confidence
    (`loi_disclosure_verify: true`): no offer document, priced offer or contract paper until an attorney supplies the text."""
    st = normalize_state(state)
    p = _profiles().get(st or "")
    if st in STATUTORY_STATES and statutory_disclosure(st) is None:
        name = p.name if p is not None else str(st)
        return False, (f"{name}: the verbatim statutory disclosure in config/statutory_disclosures.yaml is missing or failed "
                       f"validation ({_statutory()[1].get(str(st), 'unknown')}); no offer or contract document until it is "
                       "restored.")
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

    deal keys: state, address, city, county, zip, ask, arv, rehab, max_offer (our contract price with the seller) or
    contract_price, offer (the all-in price the end buyer pays = contract + fee), fee (the CEILING of our fee), sqft, taxes,
    units, vacant, dom, flood (1-10 or None), comps (a count or a list; needed when arv > 1.6 x ask).

    THE FEE WATERFALL (operator 2026-11-19). With a contract price known, the fee is the HIGHEST of $25,000 / $20,000 /
    $15,000 / $10,000 / $5,000 at which the end buyer, paying contract + fee, still clears BOTH floors: ROI >= 18% and the
    ARV-scaled profit floor (`profit_floor`: $20K below $200K ARV, $25K below $300K, $35K below $500K, $45K above). A fee
    stated on the deal, and the gap between `offer` and the contract price when both are given, are CEILINGS: the ladder
    never goes above them. `--min-spread` / deal_floors.min_spread (default $5,000) is the lowest fee taken. When no step
    clears, the deal is rejected with `fee_below_floor`. The chosen fee is `numbers["fee_tier"]` (= `fee` = `spread`) and
    `numbers["offer"]` is contract + that fee. With only an all-in `offer` (no contract price) the buyer's price is fixed:
    the floors are checked once there and the fee is the highest ladder step under the ceiling.

    TIER. An accepted deal is "PASS", or "PASS_CASH_SPEC" when its evidence is thin (fewer than `thin_comps` comps, or no
    sqft, or an ARV above 1.6 x the ask on fewer than 3 comps while `deal_floors.thin_arv_as_cash_spec` is on): it cleared
    every floor but is for cash buyers only, human only, never auto-offered (`numbers["cash_spec_reasons"]`).

    Rejected also when: the state is blocked or not supported (or the ZIP and state disagree); any number is not finite;
    ask is missing; arv <= 0; rehab missing or < 0; arv > 1.6 x ask without 3+ comps (only when thin_arv_as_cash_spec is
    off); flood outside 1-10; or no price an end buyer could pay clears the floors. `numbers` carries buyer_max (the highest all-in price at which the buyer still clears
    both floors), roi_at_offer, profit_at_offer, profit_floor, spread, carry, resale_costs and more whenever the inputs were
    computable."""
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
    thin: list[str] = []
    if arv and ask and arv > fl["arv_to_ask_max"] * ask and _comp_count(deal) < int(fl["min_comps"]):
        why_arv = f"ARV is above {fl['arv_to_ask_max']:.1f} x the ask with fewer than {int(fl['min_comps'])} comps"
        if fl["thin_arv_as_cash_spec"]:
            thin.append(why_arv)                       # operator 2026-11-19: thin ARV evidence = the cash-spec tier, not a reject
        else:
            reasons.append(why_arv)
    # -- price and the fee ladder ----------------------------------------------------------------------
    contract = max_offer if max_offer is not None else contract_in
    if contract is not None and contract <= 0:
        reasons.append("contract price must be above zero")
    if offer is None and contract is None:
        reasons.append("no offer or max_offer")
    if offer is not None and offer <= 0:
        reasons.append("offer must be above zero")
    ceilings = [c for c in (fee_in, (offer - contract) if (offer is not None and contract is not None) else None)
                if c is not None]
    ceiling = min(ceilings) if ceilings else None        # the deal's own fee is the ceiling; None = the top of the ladder
    ladder = fee_ladder(fl["min_spread"])
    tiers = [f for f in ladder if ceiling is None or f <= ceiling + 1e-9]
    numbers.update({"fee_ceiling": ceiling, "fee_ladder": [int(f) for f in ladder]})
    # -- the end buyer's math --------------------------------------------------------------------------
    price_known = (contract is not None and contract > 0) or (offer is not None and offer > 0)
    computable = (state is not None and not any(is_blocked(s) for s in {named, by_zip} - {None}) and arv and arv > 0
                  and rehab is not None and rehab >= 0 and price_known and not bad)
    fee = tiers[0] if tiers else (ceiling if ceiling is not None else fl["min_spread"])
    chosen: float | None = None
    if computable:
        pfloor = profit_floor(arv)
        min_roi = fl["min_roi"]
        numbers["profit_floor"] = pfloor
        try:
            cfg = costs_for_state(state, city=deal.get("city"), county=deal.get("county"))
            bmax_raw, binding = qp.solve_buyer_max(arv=arv, repairs=rehab, annual_taxes=taxes,
                                                   min_roi=min_roi, min_profit=pfloor, cfg=cfg)
            resale = qp.resale_costs(arv, cfg)

            def at(price: float) -> tuple[Any, float, float]:
                e = qp.buyer_economics(price, arv=arv, repairs=rehab, annual_taxes=taxes, cfg=cfg)
                prof = float(e.profit)
                # the floor is compared on the UNROUNDED ratio (buyer_economics rounds roi to 4 decimals, so 17.996% shows as
                # 18.00%); `roi_at_offer` keeps the rounded figure for display
                exact = (prof / float(e.total_investment)) if float(e.total_investment) > 0 else float(e.roi)
                return e, prof, exact

            def clears(prof: float, exact: float) -> bool:
                return exact >= min_roi - 1e-9 and prof >= pfloor

            shown_price: float | None = None
            if contract is not None and contract > 0:
                for f in tiers:                      # highest fee first: the first that clears both floors wins
                    _, prof, exact = at(contract + f)
                    if clears(prof, exact):
                        chosen = f
                        break
                low = tiers[-1] if tiers else fl["min_spread"]
                shown_price = contract + (chosen if chosen is not None else low)
                econ, profit, roi_exact = at(shown_price)
                if chosen is None and tiers:
                    shown = f"{roi_exact:.1%}"
                    if shown == f"{min_roi:.1%}" and roi_exact < min_roi:
                        shown = f"{roi_exact:.3%}"
                    reasons.append(f"fee_below_floor: even a {low:,.0f} fee leaves the end buyer at {shown} ROI and "
                                   f"{profit:,.0f} profit, under the {min_roi:.0%} ROI and {pfloor:,.0f} profit floors "
                                   f"for an ARV of {arv:,.0f}")
            else:                                    # only the all-in price: the buyer's price is fixed, check it once
                shown_price = offer
                econ, profit, roi_exact = at(offer)
                if not clears(profit, roi_exact):
                    shown = f"{roi_exact:.1%}"
                    if shown == f"{min_roi:.1%}" and roi_exact < min_roi:
                        shown = f"{roi_exact:.3%}"
                    if roi_exact < min_roi - 1e-9:
                        reasons.append(f"buyer ROI {shown} is under the {min_roi:.0%} floor")
                    if profit < pfloor:
                        reasons.append(f"buyer profit {profit:,.0f} is under the {pfloor:,.0f} floor")
                else:
                    chosen = next((f for f in tiers if offer - f > 0), None)
        except Exception as exc:                     # noqa: BLE001 - a deal that cannot be priced is rejected, not guessed
            reasons.append(f"pricing failed: {type(exc).__name__}")
        else:
            roi = round(roi_exact, 4)
            numbers.update({
                "buyer_max": float(math.floor(bmax_raw / 100) * 100), "buyer_max_binding": binding,
                "roi_at_offer": roi, "profit_at_offer": profit, "carry": round(econ.taxes_held + econ.carry, 2),
                "taxes_held": econ.taxes_held, "insurance_utilities": econ.carry, "capital_cost": econ.capital_cost,
                "buyer_closing": econ.buyer_closing, "rehab_with_contingency": round(econ.rehab + econ.rehab_contingency, 2),
                "total_investment": econ.total_investment, "resale_costs": resale.total,
                "resale_cost_pct": round(resale.total / arv, 4), "resale_net": econ.resale_net,
                "hold_months": econ.holding_months, "state_resale_cost_pct": profile(state).resale_cost_pct})
            if numbers["buyer_max"] <= 0:
                reasons.append("no price an end buyer could pay clears the floors")
            if chosen is not None:
                fee = chosen
            try:
                numbers["velocity"] = om.velocity_score({
                    "state": state, "vacant": deal.get("vacant"), "dom": deal.get("dom"), "flood": flood,
                    "spread": profit})
            except Exception:                        # noqa: BLE001 - the score is informational
                numbers["velocity"] = None
    if not tiers:                                    # the ceiling (the deal's own fee) is under the lowest step we take
        reasons.append(f"fee_below_floor: the fee ceiling "
                       f"{(ceiling if ceiling is not None else 0):,.0f} is under the {fl['min_spread']:,.0f} minimum")
    # -- what we keep -----------------------------------------------------------------------------------
    if contract is None and offer is not None:
        contract = offer - fee
    if contract is not None and offer is None:
        offer = contract + fee
    if chosen is not None and contract is not None:
        offer = contract + chosen                    # the waterfall's all-in price (the scout's own `offer` was a ceiling)
    numbers.update({"offer": offer, "contract_price": contract, "fee": fee, "spread": fee,
                    "fee_tier": int(chosen) if chosen is not None else None})
    # -- evidence ---------------------------------------------------------------------------------------
    if _comp_count(deal) < int(fl["thin_comps"]):
        thin.append(f"fewer than {int(fl['thin_comps'])} comps")
    sq = _num(deal, "sqft", [])
    if sq is None or sq <= 0:
        thin.append("no sqft")
    ok = not reasons
    tier = ("PASS_CASH_SPEC" if thin else "PASS") if ok else ""
    numbers["tier"] = tier
    if ok and thin:
        numbers["cash_spec_reasons"] = thin
    return DealVerdict(ok=ok, reasons=list(dict.fromkeys(reasons)), numbers=numbers, tier=tier)
