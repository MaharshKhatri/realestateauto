"""v6.9: how much evidence stands behind a deal's ceiling.

The 2026-12-11 audit found that a deal with no ARV got `flex_buyer_max = 0.80 x ask` (engine/deal_underwriting.py), so most live ceilings were
a fixed share of the list price ("ceiling ~ 0.76 x ask") with no sold comps behind them. That number then:

  * blocked the free comps underwrite (written_offer.start skips a deal that "has a ceiling"),
  * could not be replaced by it (written_offer.underwrite never overwrote an underwriting already on file),
  * and drove contracts (one live contract: buyer max = 0.8 x ask, while local cash buyers said they would pay less than the contract plus our fee).

Evidence levels, strongest first:

  operator    the operator typed a ceiling / max offer for this deal
  buyer_bid   a buyer committed a number in writing
  comps       3+ sold comps (deal underwriting or the comps-only underwrite)
  record_arv  an ARV from the comps math already on the record plus a rehab figure (flip / rental exit solved)
  ask_guess   no ARV at all: the exit is a share of the asking price
  none        nothing

Only `ask_guess` is weak. A weak ceiling is capped (ASK_GUESS_BUYER_MAX_PCT of the ask), keeps buyer-first pricing strict, and is queued for
the free comps underwrite, which then replaces it.
"""
from __future__ import annotations

import os
from typing import Any

EVIDENCED = frozenset({"operator", "buyer_bid", "comps", "record_arv"})
WEAK = "ask_guess"
ASK_GUESS_BUYER_MAX_PCT = 0.75        # buyer max cap on an ask-only guess (ceiling = this x ask - the $5K fee floor, ~0.70 x ask)
MIN_COMPS = 3


def _amount(value: Any) -> float:
    try:
        return float(str(value if value is not None else 0).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return 0.0


def ask_guess_pct() -> float:
    try:
        value = float(os.environ.get("ASK_GUESS_BUYER_MAX_PCT") or ASK_GUESS_BUYER_MAX_PCT)
    except ValueError:
        return ASK_GUESS_BUYER_MAX_PCT
    return min(0.85, max(0.50, value))


def _comps_count(under: dict[str, Any]) -> int:
    count = len(under.get("comps") or []) if isinstance(under.get("comps"), list) else 0
    co = under.get("comps_only") if isinstance(under.get("comps_only"), dict) else {}
    if _amount(co.get("arv")) > 0:
        count = max(count, int(_amount(co.get("comps"))))
    return count


def level(deal: dict[str, Any] | None) -> str:
    """The evidence behind the deal's ceiling (see the module docstring). Pure: reads the deal record only."""
    deal = deal or {}
    under = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    if any(_amount(deal.get(k)) > 0 for k in ("operator_ceiling", "operator_max_offer")):
        return "operator"
    if any(isinstance(b, dict) and not b.get("withdrawn") and _amount(b.get("committed_price")) > 0
           for b in (deal.get("buyers") or {}).values()):
        return "buyer_bid"
    stamped = str(under.get("ceiling_evidence") or "")
    if stamped in EVIDENCED:
        return stamped
    if _comps_count(under) >= MIN_COMPS:
        return "comps"
    arv = _amount(under.get("arv")) or _amount(deal.get("arv"))
    exits = any(_amount(under.get(k)) > 0 for k in ("flip_max", "rental_max"))
    if arv > 0 and exits:
        return "record_arv"
    if stamped == WEAK:
        return WEAK
    if exits:
        return "record_arv"            # a flip / rental exit someone solved (deal_underwriting only solves them from an ARV)
    if _amount(under.get("flex_buyer_max")) > 0:
        return WEAK if arv <= 0 else "record_arv"
    return "none"


def weak(deal: dict[str, Any] | None) -> bool:
    return level(deal) == WEAK


def evidenced(deal: dict[str, Any] | None) -> bool:
    return level(deal) in EVIDENCED


def cap(deal: dict[str, Any] | None, buyer_max: float) -> float:
    """The buyer max after the weak-evidence cap: an ask-only guess never promises more than ASK_GUESS_BUYER_MAX_PCT of the ask."""
    deal = deal or {}
    if not weak(deal):
        return buyer_max
    ask = _amount(deal.get("ask")) or _amount((deal.get("underwriting") or {}).get("ask") if isinstance(deal.get("underwriting"), dict) else 0)
    if ask <= 0:
        return buyer_max
    return min(buyer_max, ask_guess_pct() * ask)
