"""Quantitative buyer-implied pricing: what a local end buyer can actually pay, solved from NJ flip economics and
calibrated to recorded investor purchases — the replacement for the flat 70% rule.

Three prices per deal (dollars the seller receives, before our fee):

* ``buyer_max``    — End-Buyer Max Acquisition Price: the most a rehabber can pay and still clear BOTH a 15% net ROI
                     and a $45,000 net profit after the rehab (with contingency), acquisition closing costs, six months of
                     taxes / insurance / utilities / cost of capital, the resale commission and the seller's NJ Realty
                     Transfer Fee (plus the graduated fee over $1M) on the resale — capped at what investors in that town
                     have actually paid (alpha, below).
* ``mao_walkaway`` — buyer_max minus our $10,000 minimum fee: never contract above this.
* ``mao_target``   — the price at which the buyer still clears 16% and we keep a $15K / $20K / $25K fee (by ARV band).
* ``opening_offer`` — the anchor: 12% under the target, never above 90% of a live asking price.

alpha, the Empirical Investor ARV Multiplier, is (buyer price + rehab) / ARV. The classic rule fixes it at 0.70; here it
floats in [0.68, 0.80] with the town. ``manage.py calibrate`` measures, for every recorded investor purchase we hold
(cash_buyers.recent_purchases_json), the price paid divided by the parcel's equalized market value (MOD-IV assessment x
the town's sale/assessment ratio, both from NJGIN) and stores the lower quartile per town / county / state in
config/market_calibration.yaml — aggregates only, no parcels and no names. A town whose investors pay a larger share of
market value (dense rehabber demand, fast resale) gets a higher alpha; a thin market a lower one. buyer_max is the LOWER
of the alpha ceiling and the ROI / profit solve, so the end buyer's margin is always preserved.

Costs and thresholds live in config/nj_deal_costs.yaml (statutory sources inside).
"""
from __future__ import annotations

import copy
import logging
import math
import numbers
import re
import threading
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from core.config import CONFIG_DIR, settings

log = logging.getLogger(__name__)

COSTS_FILE = CONFIG_DIR / "nj_deal_costs.yaml"
CALIBRATION_FILE = CONFIG_DIR / "market_calibration.yaml"
BINDING_LABELS = {"min_profit": "the $ profit floor", "min_roi": "the ROI floor", "local_alpha": "what local investors pay"}


@lru_cache(maxsize=1)
def costs() -> dict[str, Any]:
    return yaml.safe_load(COSTS_FILE.read_text()) or {}


@lru_cache(maxsize=1)
def calibration() -> dict[str, Any]:
    if not CALIBRATION_FILE.exists():
        return {}
    return yaml.safe_load(CALIBRATION_FILE.read_text()) or {}


def reload() -> None:
    costs.cache_clear()
    calibration.cache_clear()


# -- tri-state (2026-11-15): one cost profile per state ------------------------------------------------------------
def _key(value: Any) -> str:
    return " ".join(str(value or "").lower().replace(" city", "").replace(" township", "").replace(" twp", "")
                    .replace(" borough", "").replace(" boro", "").split())


def costs_for(state: str | None = None, *, city: str | None = None, county: str | None = None) -> dict[str, Any]:
    """The cost profile for a house: New Jersey = costs() itself; PA / NY = the NJ defaults with the state's
    `states:` block laid over them, the local transfer-tax rate resolved for the city / county, and `state_code` set.
    A fresh dict each call (cheap), so a test that patches costs() still flows through."""
    from engine import state_rules
    raw = str(state or "").strip()
    st = state_rules.normalize_state(raw) if raw else "NJ"
    if st is None:
        # a non-blank state the engine cannot read ("CA", "ZZ", "Ill.") is never priced as New Jersey
        raise ValueError(state_rules.check_state(raw)[1])
    if st not in ("NJ", "PA", "NY"):
        # 2026-11-19 national engine: a blocked (IL OK SC) state is never priced, and never silently NJ
        ok, why = state_rules.check_state(st)
        if not ok:
            raise ValueError(why)
    base = costs()
    block = (base.get("states") or {}).get(st)
    if st == "NJ" or not block:
        return base
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    cfg["end_buyer"] = {**base["end_buyer"], **(block.get("end_buyer") or {})}
    if block.get("resale_from_profile"):
        from engine import state_rules
        cfg["end_buyer"]["holding_months"] = state_rules.profile(st).hold_months
    tax_by_county = block.get("tax_rate_by_county") or {}
    if county and _key(county) in tax_by_county:
        cfg["end_buyer"]["default_effective_tax_rate"] = float(tax_by_county[_key(county)])
    tt = dict(block.get("transfer_tax") or {})
    if block.get("resale_from_profile"):
        from engine import state_rules
        tt = state_rules.resale_transfer_block(st)
    local = float(tt.get("local_default_pct", 0.0))
    by_city, by_county = tt.get("local_by_city") or {}, tt.get("local_by_county") or {}
    if county and _key(county) in by_county:
        local = float(by_county[_key(county)])
    if city and _key(city) in by_city:
        local = float(by_city[_key(city)])
    tt["local_pct"] = local
    cfg["transfer_tax"] = tt
    cfg["state_code"] = st
    cfg["alpha_default"] = float(block.get("alpha_default", base["alpha"]["baseline"]))
    return cfg


def state_of(cfg: dict[str, Any] | None) -> str:
    return str((cfg or {}).get("state_code") or "NJ")


@dataclass
class TransferTax:
    seller: float           # paid by the seller of `price` (the end buyer when they resell)
    buyer: float            # paid by the buyer of `price` (the end buyer when they acquire)
    label: str


def transfer_tax(price: float, cfg: dict[str, Any] | None = None) -> TransferTax:
    """Transfer taxes on a sale at `price` in the profile's state.

    NJ: the seller's Realty Transfer Fee + graduated fee (N.J.S.A. 46:15-7; P.L.2025, c.69); the buyer pays none.
    PA: (state 1% + local) x price, split by `seller_share` (customary 50/50).
    NY: the seller pays state 0.4% + any city tax (Yonkers / Mount Vernon 1.5%, Peekskill 1%); the buyer pays the 1%
        mansion tax at $1M and up."""
    cfg = cfg or costs()
    tt = cfg.get("transfer_tax")
    if not tt:
        return TransferTax(round(realty_transfer_fee(price, cfg) + graduated_percent_fee(price, cfg), 2), 0.0,
                           "NJ Realty Transfer Fee")
    rate = float(tt.get("state_pct", 0.0)) + float(tt.get("local_pct", 0.0))
    seller_share = float(tt.get("seller_share", 1.0))
    total = price * rate
    buyer = total * (1 - seller_share)
    if tt.get("model") == "ny" and price >= float(tt.get("mansion_threshold", 1_000_000)):
        buyer += price * float(tt.get("mansion_pct", 0.01))
    label = f"{state_of(cfg)} transfer tax {rate:.3%}".replace(".000%", "%")
    return TransferTax(round(total * seller_share, 2), round(buyer, 2), label)


def pricing_model(cfg: dict[str, Any] | None = None) -> str:
    """'quant' (default) or 'fixed_pct' (the classic 70% / 75% rule) — settings.yaml deal.pricing_model."""
    model = str((cfg or settings().deal).get("pricing_model", "quant")).lower()
    return model if model in ("quant", "fixed_pct") else "quant"


# -- NJ transfer fees (seller pays) -------------------------------------------------------------------
def realty_transfer_fee(consideration: float, cfg: dict[str, Any] | None = None) -> float:
    """N.J.S.A. 46:15-7: fee per $500 (or fraction) of the consideration, bracketed; two schedules split at $350K.

    Verified against the Division of Taxation schedules: $150,500 -> $603.35, $350,000 -> $2,105, $600,000 -> $5,185,
    $1,000,500 -> $9,581.05. Consideration under $100 records without a fee.
    """
    rtf = (cfg or costs())["realty_transfer_fee"]
    if consideration < 100:
        return 0.0
    schedule = rtf["schedules"]["not_over_350k" if consideration <= float(rtf["threshold"]) else "over_350k"]
    units = math.ceil(consideration / 500)
    fee, done = 0.0, 0
    for band in schedule:
        top_units = math.ceil(float(band["up_to"]) / 500) if band.get("up_to") else units
        n = max(0, min(units, top_units) - done)
        fee += n * float(band["per_500"])
        done += n
        if done >= units:
            break
    return round(fee, 2)


def graduated_percent_fee(consideration: float, cfg: dict[str, Any] | None = None) -> float:
    """P.L.2025, c.69 (deeds recorded on/after 2025-07-10): 1% - 3.5% of the ENTIRE consideration over $1M, seller pays."""
    tiers = (cfg or costs())["realty_transfer_fee"]["graduated_percent_fee"]["tiers"]
    for t in tiers:
        if consideration > float(t["over"]) and (t.get("up_to") is None or consideration <= float(t["up_to"])):
            return round(consideration * float(t["pct"]), 2)
    return 0.0


@dataclass
class ResaleCosts:
    price: float
    commission: float
    seller_closing: float
    rtf: float
    graduated_fee: float
    transfer_tax: float = 0.0       # PA / NY: the reseller's share of the state + local transfer tax (NJ: rtf above)
    state: str = "NJ"

    @property
    def total(self) -> float:
        return round(self.commission + self.seller_closing + self.rtf + self.graduated_fee + self.transfer_tax, 2)

    @property
    def net(self) -> float:
        return round(self.price - self.total, 2)

    def to_json(self) -> dict[str, float]:
        return {**asdict(self), "total": self.total, "net": self.net}


def resale_costs(price: float, cfg: dict[str, Any] | None = None) -> ResaleCosts:
    """What the end buyer nets when they resell at `price` (commission, seller closing, RTF, graduated fee)."""
    cfg = cfg or costs()
    eb = cfg["end_buyer"]
    closing = round(price * float(eb["seller_closing_pct"]) + float(eb.get("seller_closing_fixed", 0.0)), 2)
    if cfg.get("transfer_tax"):         # PA / NY
        return ResaleCosts(price=round(price, 2), commission=round(price * float(eb["resale_commission_pct"]), 2),
                           seller_closing=closing, rtf=0.0, graduated_fee=0.0,
                           transfer_tax=transfer_tax(price, cfg).seller, state=state_of(cfg))
    return ResaleCosts(price=round(price, 2), commission=round(price * float(eb["resale_commission_pct"]), 2),
                       seller_closing=closing,
                       rtf=realty_transfer_fee(price, cfg), graduated_fee=graduated_percent_fee(price, cfg))


# -- end-buyer (flipper) economics ---------------------------------------------------------------------
@dataclass
class BuyerEconomics:
    purchase_price: float
    rehab: float
    rehab_contingency: float
    buyer_closing: float
    taxes_held: float
    carry: float            # insurance + utilities over the hold
    capital_cost: float     # interest + points on purchase + rehab
    resale_net: float
    total_investment: float
    profit: float
    roi: float
    holding_months: int

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _hold_inputs(arv: float, repairs: float, annual_taxes: float | None, cfg: dict[str, Any]) -> dict[str, float]:
    eb = cfg["end_buyer"]
    months = int(eb["holding_months"])
    taxes_annual = float(annual_taxes) if annual_taxes else arv * float(eb["default_effective_tax_rate"])
    interest, points = float(eb["capital_cost_annual_pct"]) * months / 12, float(eb["capital_points_pct"])
    draw = float(eb.get("rehab_draw_factor", 1.0))
    rehab_total = repairs * (1 + float(eb["rehab_contingency_pct"]))
    tt = cfg.get("transfer_tax") or {}
    # PA: the buyer's customary share of the transfer tax on the purchase is a % of the price, so it joins the closing %
    # (the NY mansion tax starts at $1M, above the harvest's price cap; NJ: the seller pays the RTF)
    buyer_tt = ((float(tt.get("state_pct", 0)) + float(tt.get("local_pct", 0))) * (1 - float(tt.get("seller_share", 1.0)))
                if tt else 0.0)
    return {
        "months": months,
        "k": interest + points,                                   # capital cost per $ of purchase price
        "k_rehab": interest * draw + points,                      # per $ of rehab: interest only on the drawn share
        "bc": float(eb["buyer_closing_pct"]) + buyer_tt,
        "bc_fixed": float(eb.get("buyer_closing_fixed", 0.0)),    # NY: the buyer's attorney
        "rehab_total": rehab_total,
        "contingency": repairs * float(eb["rehab_contingency_pct"]),
        "taxes": taxes_annual * months / 12,
        "carry": (float(eb["insurance_per_month"]) + float(eb["utilities_per_month"])) * months,
    }


def buyer_economics(price: float, *, arv: float, repairs: float, annual_taxes: float | None = None,
                    cfg: dict[str, Any] | None = None) -> BuyerEconomics:
    """The rehabber's full P&L if they buy at `price`, spend `repairs` (+ contingency) and resell at `arv`."""
    cfg = cfg or costs()
    h = _hold_inputs(arv, repairs, annual_taxes, cfg)
    capital = price * h["k"] + h["rehab_total"] * h["k_rehab"]
    closing = price * h["bc"] + h["bc_fixed"]
    investment = price + closing + h["rehab_total"] + h["taxes"] + h["carry"] + capital
    net = resale_costs(arv, cfg).net
    profit = net - investment
    return BuyerEconomics(purchase_price=round(price, 2), rehab=round(repairs, 2), rehab_contingency=round(h["contingency"], 2),
                          buyer_closing=round(closing, 2), taxes_held=round(h["taxes"], 2), carry=round(h["carry"], 2),
                          capital_cost=round(capital, 2), resale_net=net, total_investment=round(investment, 2),
                          profit=round(profit, 2), roi=round(profit / investment, 4) if investment > 0 else 0.0,
                          holding_months=h["months"])


def solve_buyer_max(*, arv: float, repairs: float, annual_taxes: float | None = None, min_roi: float | None = None,
                    min_profit: float | None = None, cfg: dict[str, Any] | None = None) -> tuple[float, str]:
    """Largest purchase price P with profit(P) >= min_profit AND profit(P) / investment(P) >= min_roi.

    profit is linear in P: profit = F - g*P with g = 1 + closing% + capital% and F = resale net - C, where
    C = rehab*(1 + rehab capital%) + taxes + carry is the cash in that does not depend on P; investment = g*P + C.
    Both constraints are closed-form, the tighter one wins ("binding").
    """
    cfg = cfg or costs()
    eb = cfg["end_buyer"]
    r = float(eb["min_roi"] if min_roi is None else min_roi)
    floor_profit = float(eb["min_profit"] if min_profit is None else min_profit)
    h = _hold_inputs(arv, repairs, annual_taxes, cfg)
    g = 1 + h["bc"] + h["k"]
    c = h["rehab_total"] * (1 + h["k_rehab"]) + h["taxes"] + h["carry"] + h["bc_fixed"]
    f = resale_costs(arv, cfg).net - c
    p_profit = (f - floor_profit) / g
    p_roi = (f - r * c) / (g * (1 + r))
    if p_profit <= p_roi:
        return max(p_profit, 0.0), "min_profit"
    return max(p_roi, 0.0), "min_roi"


# -- empirical alpha -------------------------------------------------------------------------------------
@dataclass
class LocalAlpha:
    alpha: float
    level: str              # town / county / state / default
    name: str | None
    n: int
    q25: float | None
    q50: float | None
    share: float | None     # investor purchases / class-2 sales sampled in the town
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def local_alpha(mun_code: str | None = None, county: str | None = None, cfg: dict[str, Any] | None = None,
                cal: dict[str, Any] | None = None) -> LocalAlpha:
    """alpha for a town: baseline + slope x (local q25 - statewide q25), nudged by demand density, clamped."""
    a = (cfg or costs())["alpha"]
    if state_of(cfg) != "NJ":
        # recorded-purchase calibration exists only for our NJ towns (MOD-IV + deed exports): the state's default
        base = float((cfg or {}).get("alpha_default", a["baseline"]))
        return LocalAlpha(base, "default", None, 0, None, None, None,
                          [f"no recorded-purchase calibration in {state_of(cfg)} yet: the classic {base:.0%} all-in "
                           "multiple"])
    cal = calibration() if cal is None else cal
    floor, ceiling, base, slope = (float(a["floor"]), float(a["ceiling"]), float(a["baseline"]), float(a["slope"]))
    state = cal.get("statewide") or {}
    state_q25 = state.get("q25")
    if not state_q25:
        return LocalAlpha(base, "default", None, 0, None, None, None,
                          ["no market calibration on file (run `manage.py calibrate`): classic 70% all-in multiple"])
    town = (cal.get("towns") or {}).get(str(mun_code)) if mun_code else None
    cty = (cal.get("counties") or {}).get(str(county).title()) if county else None
    notes: list[str] = []
    if town and int(town.get("n", 0)) >= int(a["min_town_sample"]):
        level, src, name = "town", town, town.get("name") or str(mun_code)
    elif cty and int(cty.get("n", 0)) >= int(a["min_county_sample"]):
        level, src, name = "county", cty, f"{str(county).title()} County"
    else:
        level, src, name = "state", state, "New Jersey (our target counties)"
    q25, q50, n = float(src["q25"]), float(src.get("q50") or 0) or None, int(src.get("n", 0))
    alpha = base + slope * (q25 - float(state_q25))
    notes.append(f"{level} evidence: {n} recorded investor purchases, lower-quartile price = {q25:.0%} of equalized value "
                 f"(statewide {float(state_q25):.0%})")
    share = src.get("share") if level == "town" else None
    if share is not None:
        if float(share) >= float(a["dense_market_share"]):
            alpha += 0.01
            notes.append(f"dense investor market ({float(share):.1%} of recent sales went to repeat buyers): +0.01")
        elif float(share) < float(a["thin_market_share"]):
            alpha -= 0.01
            notes.append(f"thin investor market ({float(share):.1%} of recent sales): -0.01")
    clamped = min(max(alpha, floor), ceiling)
    if clamped != alpha:
        notes.append(f"clamped to the {floor:.2f}-{ceiling:.2f} band")
    return LocalAlpha(round(clamped, 3), level, name, n, q25, q50, float(share) if share is not None else None, notes)


def fee_target_for(arv: float, cfg: dict[str, Any] | None = None) -> float:
    fees = (cfg or costs())["fees"]
    if fees.get("target_fee") is not None:              # 2026-11-03: one flat fee, so the offer is as high as possible
        return float(fees["target_fee"])
    for band in fees["target_by_arv"]:
        if band.get("up_to") is None or arv <= float(band["up_to"]):
            return float(band["fee"])
    return float((cfg or costs())["fees"]["target_by_arv"][-1]["fee"])


# -- the offer ------------------------------------------------------------------------------------------
@dataclass
class QuantOffer:
    arv: float
    repairs: float
    annual_taxes_used: float
    alpha: LocalAlpha
    alpha_effective: float
    buyer_max: float
    buyer_max_solve: float
    buyer_max_alpha: float
    binding: str
    mao_walkaway: float
    mao_target: float
    opening_offer: float
    fee_target: float
    min_fee: float
    buyer: BuyerEconomics          # the rehabber's P&L at buyer_max
    resale: ResaleCosts
    ask: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def buyer_profit(self) -> float:
        return self.buyer.profit

    @property
    def buyer_roi(self) -> float:
        return self.buyer.roi

    def to_json(self) -> dict[str, Any]:
        return {
            "model": "quant", "arv": self.arv, "repairs": self.repairs, "annual_taxes_used": self.annual_taxes_used,
            "alpha": self.alpha.to_json(), "alpha_effective": self.alpha_effective, "buyer_max": self.buyer_max,
            "buyer_max_solve": self.buyer_max_solve, "buyer_max_alpha": self.buyer_max_alpha, "binding": self.binding,
            "mao_walkaway": self.mao_walkaway, "mao_target": self.mao_target, "opening_offer": self.opening_offer,
            "fee_target": self.fee_target, "min_fee": self.min_fee, "buyer": self.buyer.to_json(),
            "resale": self.resale.to_json(), "ask": self.ask, "state": self.resale.state,
            "list_to_target": round(self.mao_target / self.ask, 3) if self.ask else None,
            "list_to_walkaway": round(self.mao_walkaway / self.ask, 3) if self.ask else None, "notes": self.notes,
        }


def quant_offer(*, arv: float, repairs: float, annual_taxes: float | None = None, ask: float | None = None,
                mun_code: str | None = None, county: str | None = None, frfpa_floor: float | None = None,
                min_roi: float | None = None, min_profit: float | None = None, target_roi: float | None = None,
                anchor_discount: float | None = None, cfg: dict[str, Any] | None = None, state: str | None = None,
                city: str | None = None) -> QuantOffer:
    cfg = cfg or costs_for(state, city=city, county=county)
    eb, fees = cfg["end_buyer"], cfg["fees"]
    la = local_alpha(mun_code, county, cfg)
    p_solve, binding = solve_buyer_max(arv=arv, repairs=repairs, annual_taxes=annual_taxes, min_roi=min_roi,
                                       min_profit=min_profit, cfg=cfg)
    p_alpha = la.alpha * arv - repairs
    if p_alpha < p_solve:
        buyer_max, binding = p_alpha, "local_alpha"
    else:
        buyer_max = p_solve
    buyer_max = max(math.floor(buyer_max / 100) * 100.0, 0.0)      # down to the $100: the floors always hold
    p_target, _ = solve_buyer_max(arv=arv, repairs=repairs, annual_taxes=annual_taxes,
                                  min_roi=float(eb["target_roi"] if target_roi is None else target_roi),
                                  min_profit=min_profit, cfg=cfg)
    fee_target, min_fee = fee_target_for(arv, cfg), float(fees["min_fee"])
    # Never negative (2026-11-03 audit: 114 PASS valuations stored -$10K walk-aways): no buyer price = nothing to offer.
    mao_walkaway = max(math.floor((buyer_max - min_fee) / 100) * 100.0, 0.0)
    mao_target = max(min(math.floor((min(p_target, p_alpha) - fee_target) / 100) * 100.0, mao_walkaway), 0.0)
    discount = float(settings().deal.get("anchor_discount_pct", 0.0) if anchor_discount is None else anchor_discount)
    opening = mao_target * (1 - discount)
    if ask:
        opening = min(opening, 0.90 * ask)
    if frfpa_floor:
        # the FRFPA floor raises the opening, but never above the walk-away (the audit found 460 valuations whose stored
        # opening sat above their own walk-away): a floor above it means no offer, and the verdict says so
        opening = min(max(opening, frfpa_floor), mao_walkaway)
    opening = max(round(opening, -2), 0.0)
    econ = buyer_economics(buyer_max, arv=arv, repairs=repairs, annual_taxes=annual_taxes, cfg=cfg)
    h = _hold_inputs(arv, repairs, annual_taxes, cfg)
    alpha_eff = round((buyer_max + repairs) / arv, 3) if arv else 0.0
    notes = list(la.notes)
    notes.append(f"buyer max {buyer_max:,.0f} is set by {BINDING_LABELS.get(binding, binding)}: a rehabber paying it clears "
                 f"{econ.profit:,.0f} ({econ.roi:.0%} on {econ.total_investment:,.0f} invested) after {h['rehab_total']:,.0f} "
                 f"rehab incl. contingency, {h['taxes']:,.0f} taxes and {h['carry']:,.0f} carry for {h['months']} months, "
                 f"{econ.capital_cost:,.0f} cost of capital and {resale_costs(arv, cfg).total:,.0f} to resell "
                 f"(commission, transfer {'fee' if state_of(cfg) == 'NJ' else 'tax'})")
    if state_of(cfg) != "NJ":
        tt = cfg.get("transfer_tax") or {}
        notes.append(f"{state_of(cfg)} costs: transfer tax {float(tt.get('state_pct', 0)) + float(tt.get('local_pct', 0)):.3%} "
                     f"({float(tt.get('seller_share', 1.0)):.0%} seller / {1 - float(tt.get('seller_share', 1.0)):.0%} "
                     f"buyer), buyer closing {h['bc']:.1%} + {h['bc_fixed']:,.0f}, {h['months']}-month hold")
    if alpha_eff != la.alpha:
        notes.append(f"all-in multiple {alpha_eff:.0%} of ARV (local investors accept up to {la.alpha:.0%})")
    return QuantOffer(arv=round(arv, -2), repairs=round(repairs, -2), annual_taxes_used=round(h["taxes"] * 12 / h["months"]),
                      alpha=la, alpha_effective=alpha_eff, buyer_max=buyer_max, buyer_max_solve=round(p_solve, -2),
                      buyer_max_alpha=round(p_alpha, -2), binding=binding, mao_walkaway=mao_walkaway,
                      mao_target=mao_target, opening_offer=opening, fee_target=fee_target, min_fee=min_fee, buyer=econ,
                      resale=resale_costs(arv, cfg), ask=ask, notes=notes)


def counter_economics(counter: float, *, arv: float, repairs: float, annual_taxes: float | None, buyer_max: float,
                      cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """What a seller's counter leaves everyone: the buyer's P&L if they paid buyer_max and our fee = buyer_max - counter."""
    econ = buyer_economics(buyer_max, arv=arv, repairs=repairs, annual_taxes=annual_taxes, cfg=cfg)
    at_counter = buyer_economics(counter, arv=arv, repairs=repairs, annual_taxes=annual_taxes, cfg=cfg)
    return {"counter": round(counter, -2), "fee_at_counter": round(buyer_max - counter, -2),
            "buyer_profit_at_max": econ.profit, "buyer_roi_at_max": econ.roi,
            "buyer_profit_if_paid_counter": at_counter.profit, "buyer_roi_if_paid_counter": at_counter.roi}


# -- calibration from recorded investor purchases -------------------------------------------------------------
def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def harvest_investor_ratios(session: Any, gis: Any, *, progress: Any = None) -> list[dict[str, Any]]:
    """For every priced purchase in cash_buyers.recent_purchases_json with a parcel key: the parcel's current MOD-IV
    assessment (NJGIN, block-batched) and the town's sale/assessment ratio -> q = price / equalized value."""
    from db.models import CashBuyer
    from db.repository import normalize_block_lot
    from engine.market import muni_stats
    purchases: list[dict[str, Any]] = []
    for b in session.query(CashBuyer).all():
        for x in (b.recent_purchases_json or []):
            if isinstance(x, dict) and (x.get("price") or 0) > 0 and x.get("mun_code") and x.get("block") and x.get("lot"):
                purchases.append({**x, "buyer_id": b.id, "buyer_type": b.buyer_type, "flips": b.flips_count or 0})
    by_mun: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in purchases:
        by_mun[str(p["mun_code"])].append(p)
    done = 0
    for mun, items in by_mun.items():
        blocks = sorted({str(p["block"]) for p in items})
        index: dict[tuple[str, str, str], dict[str, Any]] = {}
        for i in range(0, len(blocks), 40):
            chunk = ",".join("'" + b.replace("'", "''") + "'" for b in blocks[i:i + 40])
            try:
                for f in gis.query(f"PCL_MUN='{mun}' AND PCLBLOCK IN ({chunk})",
                                   out_fields=["PCLBLOCK", "PCLLOT", "PCLQCODE", "NET_VALUE", "PROP_CLASS", "COUNTY",
                                               "MUN_NAME"], centroid=False):
                    a = f["attributes"]
                    index[(normalize_block_lot(a.get("PCLBLOCK")), normalize_block_lot(a.get("PCLLOT")),
                           (a.get("PCLQCODE") or "").strip().upper())] = a
            except Exception as exc:  # noqa: BLE001 - one town's parcels missing only thins that town's sample
                log.warning("calibration: parcel query failed for %s: %s", mun, exc)
        try:
            st = muni_stats(gis, mun, items[0].get("municipality") or "")
            ratio, sampled = st.median_ratio, st.sales_sampled
        except Exception as exc:  # noqa: BLE001
            log.warning("calibration: muni_stats failed for %s: %s", mun, exc)
            ratio, sampled = None, 0
        for p in items:
            key = (normalize_block_lot(str(p["block"])), normalize_block_lot(str(p["lot"])), "")
            a = index.get(key)
            if a is None:
                cands = [v for k, v in index.items() if k[0] == key[0] and k[1] == key[1]]
                a = cands[0] if len(cands) == 1 else None
            p["net_value"] = a.get("NET_VALUE") if a else None
            p["prop_class"] = a.get("PROP_CLASS") if a else None
            p["county_gis"] = a.get("COUNTY") if a else None
            p["town_ratio"], p["town_sales_sampled"] = ratio, sampled
            if a and a.get("NET_VALUE") and ratio:
                p["equalized"] = round(a["NET_VALUE"] * ratio)
                p["q"] = round(p["price"] / p["equalized"], 4)
        done += len(items)
        if progress:
            progress(f"{mun} {items[0].get('municipality')}: {len(items)} purchases, ratio {ratio} [{done}/{len(purchases)}]")
    return purchases


def clean_purchase(p: dict[str, Any], cfg: dict[str, Any] | None = None) -> bool:
    """Arm's-length house purchases only: class 2, sane price, sane ratio, a town ratio measured on >= 20 sales."""
    guard = settings().deal.get("outlier_guard", {})
    lo, hi = float(guard.get("comp_min_price", 40000)), float(guard.get("comp_max_price", 2500000))
    return bool(p.get("q") and p.get("prop_class") == "2" and lo <= float(p["price"]) <= hi
                and 0.15 <= float(p["q"]) <= 2.5 and int(p.get("town_sales_sampled") or 0) >= 20)


def aggregate(purchases: list[dict[str, Any]], cfg: dict[str, Any] | None = None, *, as_of: date | None = None
              ) -> dict[str, Any]:
    """Town / county / statewide lower-quartile and median of q, plus the town's investor share of recent sales."""
    clean = [p for p in purchases if clean_purchase(p, cfg)]
    towns: dict[str, list[dict[str, Any]]] = defaultdict(list)
    counties: dict[str, list[float]] = defaultdict(list)
    for p in clean:
        towns[str(p["mun_code"])].append(p)
        county = (p.get("county") or p.get("county_gis") or "").strip().title()
        if county:
            counties[county].append(float(p["q"]))
    qs = [float(p["q"]) for p in clean]
    out: dict[str, Any] = {
        "generated_on": (as_of or date.today()).isoformat(),
        "method": "q = recorded investor purchase price / (MOD-IV assessment x town sale-assessment ratio); "
                  "lower quartile (q25) per town (>= 8 purchases), county (>= 20), statewide",
        "purchases_total": len(purchases), "purchases_clean": len(clean),
        "statewide": {"n": len(qs), "q25": round(_pct(qs, 0.25) or 0, 4), "q50": round(_pct(qs, 0.5) or 0, 4)},
        "counties": {c: {"n": len(v), "q25": round(_pct(v, 0.25) or 0, 4), "q50": round(_pct(v, 0.5) or 0, 4)}
                     for c, v in sorted(counties.items())},
        "towns": {},
    }
    for code, items in sorted(towns.items()):
        v = [float(p["q"]) for p in items]
        sampled = max((int(p.get("town_sales_sampled") or 0) for p in items), default=0)
        out["towns"][code] = {"name": items[0].get("municipality"),
                              "county": (items[0].get("county") or items[0].get("county_gis") or "").title() or None,
                              "n": len(v), "q25": round(_pct(v, 0.25) or 0, 4), "q50": round(_pct(v, 0.5) or 0, 4),
                              "sales_sampled": sampled, "share": round(len(v) / sampled, 4) if sampled else None}
    return out


def calibrate(session: Any, gis: Any, *, out: Path = CALIBRATION_FILE, progress: Any = None) -> dict[str, Any]:
    """Harvest + aggregate + write config/market_calibration.yaml (aggregates only; safe to commit)."""
    data = aggregate(harvest_investor_ratios(session, gis, progress=progress))
    write_calibration(data, out)
    return data


def write_calibration(data: dict[str, Any], out: Path = CALIBRATION_FILE) -> None:
    header = ("# Empirical investor pricing calibration — written by `manage.py calibrate` (engine/quant_pricing.py).\n"
              "# Aggregates only: per-town lower-quartile / median of (investor purchase price / equalized market value)\n"
              "# and the share of recent class-2 sales bought by repeat investors. No parcels, no names.\n")
    out.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    calibration.cache_clear()


# -- recalibrating the stored valuations -------------------------------------------------------------------
def striking_metrics(session: Any, *, gate: float = 0.75, report: float = 0.78) -> dict[str, Any]:
    """How many listed leads our ceiling reaches at `gate` and at `report` of the ask (MLS fixers vs listed foreclosures)."""
    from sqlalchemy import select

    from db.models import Lead, Property, SignalType, Valuation
    from engine.underwriter import asking_price
    rows = session.execute(select(Valuation, Property).join(Property, Valuation.property_id == Property.id)
                           .join(Lead, Lead.property_id == Property.id).where(Valuation.is_current.is_(True))).all()
    m: dict[str, Any] = {"valuations": len(rows), "listed": 0, "fixers": 0, "foreclosures": 0,
                         f"strike_{int(gate * 100)}": 0, f"strike_{int(report * 100)}": 0,
                         f"fixers_{int(gate * 100)}": 0, f"fixers_{int(report * 100)}": 0,
                         f"foreclosures_{int(gate * 100)}": 0, f"foreclosures_{int(report * 100)}": 0,
                         "buyer_roi_below_min": 0, "quant": 0, "conflicts": 0}
    rois: list[float] = []
    min_roi = float(costs()["end_buyer"]["min_roi"])
    for val, prop in rows:
        a = val.assumptions_json or {}
        q = a.get("quant") or {}
        if q:
            m["quant"] += 1
            roi = (q.get("buyer") or {}).get("roi")
            if roi is not None and (q.get("buyer_max") or 0) > 0:      # buyer_max 0 = PASS, no buyer price to test
                rois.append(float(roi))
                if q.get("binding") != "local_alpha" and float(roi) < min_roi - 0.005:
                    m["buyer_roi_below_min"] += 1
        ask = asking_price(prop) or (a.get("listing") or {}).get("list_price")
        if not ask or not val.mao_aggressive:
            continue
        m["listed"] += 1
        kinds = {s.signal_type for s in prop.active_signals}
        fc = bool(kinds & {SignalType.SHERIFF_SALE, SignalType.LIS_PENDENS})
        m["foreclosures" if fc else "fixers"] += 1
        if val.arv_estimate and val.arv_estimate > 1.6 * ask:
            m["conflicts"] += 1
            continue
        ratio = val.mao_aggressive / ask
        for th in (gate, report):
            if ratio >= th:
                m[f"strike_{int(th * 100)}"] += 1
                m[f"{'foreclosures' if fc else 'fixers'}_{int(th * 100)}"] += 1
    if rois:
        m["buyer_roi_median"] = round(_pct(rois, 0.5) or 0, 3)
        m["buyer_roi_min"] = round(min(rois), 3)
    return m


def recalibrate_all(session: Any, *, limit: int | None = None, progress: Any = None) -> dict[str, Any]:
    """Re-price every current valuation with the configured model (no new comps) and report before / after."""
    from sqlalchemy import select

    from db.models import Property, Valuation
    from engine.underwriter import reprice
    before = striking_metrics(session)
    ids = [r[0] for r in session.execute(select(Property.id).join(Valuation, Valuation.property_id == Property.id)
                                         .where(Valuation.is_current.is_(True)).order_by(Property.id))]
    if limit:
        ids = ids[:limit]
    done = errors = 0
    for i, pid in enumerate(ids, 1):
        prop = session.get(Property, pid)
        try:
            if reprice(session, prop) is not None:
                done += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
            errors += 1
            log.warning("reprice failed for property %s: %s", pid, exc)
        if i % 200 == 0:
            session.commit()
            if progress:
                progress(f"repriced {i}/{len(ids)}")
    session.commit()
    after = striking_metrics(session)
    return {"repriced": done, "errors": errors, "before": before, "after": after,
            "delta": {k: (after.get(k, 0) - before.get(k, 0)) for k in before if isinstance(before.get(k), (int, float))}}


# -- Dec 2026 funded sprint (2026-12-02): the pilot policy, 2026 deed costs and the double close -------------------------
# config/pilot_policy.yaml holds the sprint's numbers and config/state_profiles.yaml's top-level `pilot_policy:` line switches
# it on. Everything below is pure arithmetic over those two files: no network, no database, nothing sent, and nothing above
# changes (costs_for("NJ") is still costs() itself; the cost dicts are never mutated).
PILOT_POLICY_FILE = CONFIG_DIR / "pilot_policy.yaml"
PILOT_SELECTOR_FILE = CONFIG_DIR / "state_profiles.yaml"      # its top-level `pilot_policy:` line names the active policy
FUNDING_MODES = ("closed_title", "transactional")

# Every numeric pilot setting: dotted key -> (the value shipped in config/pilot_policy.yaml, lowest sane, highest sane,
# required in the file). The value is what callers fall back on while no policy is active; a test pins it to the file.
PILOT_KNOBS: dict[str, tuple[float, float, float, bool]] = {
    "capital": (1500, 0, 1e7, True),
    "emd.small": (500, 1, 1e5, True),
    "emd.large": (1000, 1, 1e5, True),
    "emd.break_price": (150000, 1, 1e8, True),
    "emd.due_business_days": (3, 0, 30, True),
    "emd.refundable_inspection_business_days": (10, 0, 60, True),
    "emd.kill_switch_business_day": (8, 0, 60, True),
    "fees.floor": (2500, 0, 1e6, True),
    "fees.target_low": (3500, 0, 1e6, True),
    "fees.target_high": (8000, 0, 1e6, True),
    "fees.target_share_of_buyer_max": (0.05, 0, 0.5, False),
    "close_days.min": (14, 1, 365, True),
    "close_days.max": (21, 1, 365, True),
    "reach_min": (0.70, 0.05, 1.5, True),
    "flip.arv_multiple": (0.70, 0.3, 1.0, False),
    "velocity.dom_free_yoy": (0.10, 0, 5, True),
    "velocity.dom_slope": (0.10, 0, 1, True),
    "velocity.dom_cap": (0.04, 0, 0.5, True),
    "velocity.reduced_free_pts": (5, 0, 100, True),
    "velocity.reduced_slope": (0.002, 0, 0.1, True),
    "velocity.reduced_cap": (0.02, 0, 0.5, True),
    "velocity.total_cap": (0.05, 0, 0.5, True),
    "flood.flip_arv_haircut": (0.05, 0, 0.5, True),
    "flood.rental_insurance_per_year": (1500, 0, 1e5, True),
    "rental.cap_rate": (0.09, 0.01, 0.5, True),
    "rental.arv_ceiling": (0.78, 0.1, 1.0, True),
    "rental.opex_share": (0.47, 0, 0.95, True),
    "rental.vacancy": (0.08, 0, 0.6, True),
    "rental.per_unit_reserve": (3000, 0, 1e5, True),
    "rental.tax_rate_when_unknown": (0.025, 0, 0.2, False),
    "rental.beds_when_unknown": (3, 0, 4, False),
    "rental.unit_beds_when_unknown": (2, 0, 4, False),
    "funding.closed_title_fee_pct": (0.0, 0, 0.2, True),
    "funding.fallback_fee_pct": (0.015, 0, 0.2, True),
    "budgets.apify_usd_month": (4.50, 0, 1e4, True),
    "budgets.hunter_searches_month": (45, 0, 1e6, True),
    "budgets.serper_queries_month": (300, 0, 1e6, True),
    "budgets.rentcast_calls_month": (45, 0, 1e6, True),
    "budgets.rentcast_arv_month": (0, 0, 1e6, True),              # a part of rentcast_calls_month, never more (checked below)
    "budgets.rentcast_listings_month": (0, 0, 1e6, True),         # another part of it (engine/rentcast_supply.py), checked below; 0
                                                                  # while RentCast answers 403 (zero calls until it is reactivated)
    "budgets.rentcast_hot_reply_reserve": (20, 0, 1e6, True),     # calls sourcing always leaves to the hot replies, checked below
    "budgets.tavily_searches_month": (300, 0, 1e6, True),
    "budgets.jina_requests_month": (150, 0, 1e6, True),
    "budgets.firecrawl_pages_month": (300, 0, 1e6, True),
    "budgets.millionverifier_checks_month": (200, 0, 1e6, True),
    "queue.target_depth": (150, 0, 1e4, True),                    # the floor of the capacity-driven target (free_lead_sourcing.refill_target)
    "queue.capacity_multiple": (2, 0.5, 10, True),                # target = this x the mailboxes' next-day cold capacity ...
    "queue.target_depth_max": (1000, 1, 5000, True),              # ... never above this (checked against target_depth below)
    "queue.max_new_per_refill": (40, 0, 1e4, True),
    "queue.overnight_max_new_per_refill": (100, 0, 150, True),    # 8 PM-8 AM ET; 150 = free_lead_sourcing.MAX_NEW_CAP, its hard ceiling
    "queue.overnight_pull_multiple": (2, 1, 4, True),             # 8 PM-8 AM ET: each market's listing pull this many times deeper
    "queue.tier1_share": (0.6, 0, 1, True),
    "queue.contact_lookups_per_refill": (12, 0, 100, True),
    "listing.price.min": (50000, 1, 1e8, True),
    "listing.price.max": (230000, 1, 1e8, True),
    "listing.min_dom": (45, 0, 365, True),
    "listing.units.min": (1, 1, 4, True),
    "listing.units.max": (4, 1, 4, True),
}
_PILOT_SECTIONS = ("emd", "fees", "close_days", "listing", "markets", "velocity", "flood", "rental", "funding", "budgets",
                   "queue", "ranker", "pacing", "blocks", "closing")
# 1 = the original markets, kept at full depth; 2 = the Midwest expansion; 3 = the public-disclosure, low-EMD spillover markets
# (Memphis, Birmingham), which take no room in a refill's first pass: only what tiers 1-2 leave (pilot_refill_quota).
MARKET_TIERS = (1, 2, 3)
SPILLOVER_TIER = 3                                             # a market of this tier or above is spillover only
# States no pilot market may sit in, whatever the file says: the send gate hard-blocks them (config/state_profiles.yaml send_gate:
# Pennsylvania's Act 52 of 2024 and Missouri's SB 973 regulate wholesaling there, New Jersey is the operator's own rule, Illinois /
# Oklahoma / South Carolina are blocked_regulatory). A market in one of them turns the whole policy off (its leads could never be
# written to); tests/test_pilot_policy_dec2026.py also checks the shipped markets against the live gate's whole blocked list.
NEVER_SOURCED_STATES = frozenset({"NJ", "PA", "MO", "IL", "OK", "SC"})
# The Close-Probability ranker's section (`ranker:`), read by engine/close_probability.ranker_settings(), which keeps its own default
# for any key the section leaves out. The checks below are that reader's own ranges, so a policy this loader accepts is one the ranker
# uses whole; a key the ranker does not know is left to its ranker_problems() (a report, not a refusal).
_RANKER_BAND_KEYS = ("price_band", "ideal_price", "ideal_price_band", "ideal_band")      # the ideal ask band (the ranker's aliases)
_RANKER_NUMBERS: dict[str, tuple[float, float]] = {"dom_strong": (1, 3650), "dom_partial": (0, 3650), "buyer_density_full": (1, 1000),
                                                     "cut_deep_share": (0.01, 0.9), "reach_strong": (0.05, 3.0), "reach_weak": (0.0, 3.0),
                                                     "price_partial_max": (1000, 3_000_000)}
_RANKER_REQUIRED = ("dom_strong", "weights")                   # and one of _RANKER_BAND_KEYS
_RANKER_WEIGHT_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CLOSING_NUMBERS = ("unit", "state_rate_per_unit", "county_rate_per_unit", "county_rate_per_unit_max", "total_rate_per_unit",
                    "seller_per_parcel", "buyer_recording", "buyer_per_parcel", "buyer_per_form", "minimum", "extra_page",
                    "tax_receipt_fee")
TAX_PAYERS = ("seller", "buyer")                               # who pays a deed's transfer tax (closing.<ST>.tax_payer; seller when unset)
_CLOSING_MISSING_LABELS = {"buyer_recording": "deed recording", "buyer_per_parcel": "the per-parcel endorsement fee",
                           "buyer_per_form": "the sales disclosure form fee", "seller_per_parcel": "the per-parcel fee"}
_STATE_NAMES = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR", "CALIFORNIA": "CA", "COLORADO": "CO",
    "CONNECTICUT": "CT", "DELAWARE": "DE", "DISTRICT OF COLUMBIA": "DC", "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI",
    "IDAHO": "ID", "ILLINOIS": "IL", "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS", "KENTUCKY": "KY", "LOUISIANA": "LA",
    "MAINE": "ME", "MARYLAND": "MD", "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN", "MISSISSIPPI": "MS",
    "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV", "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ",
    "NEW MEXICO": "NM", "NEW YORK": "NY", "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK",
    "OREGON": "OR", "PENNSYLVANIA": "PA", "RHODE ISLAND": "RI", "SOUTH CAROLINA": "SC", "SOUTH DAKOTA": "SD",
    "TENNESSEE": "TN", "TEXAS": "TX", "UTAH": "UT", "VERMONT": "VT", "VIRGINIA": "VA", "WASHINGTON": "WA",
    "WEST VIRGINIA": "WV", "WISCONSIN": "WI", "WYOMING": "WY",
}
_STATE_CODES = frozenset(_STATE_NAMES.values())
_PILOT_LOCK = threading.Lock()
_PILOT_CACHE: dict[str, Any] = {"key": None, "policy": {}, "problems": []}


def _finite_number(value: Any) -> float | None:
    """A real, finite number (int / float / numpy scalar), never a bool or a string; None otherwise."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _dig(data: Any, dotted: str) -> Any:
    """data["a"]["b"] for "a.b"; None when any step is missing or not a mapping."""
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _pattern_problems(where: str, patterns: Any) -> list[str]:
    if not isinstance(patterns, list) or not all(isinstance(p, str) and p.strip() for p in patterns):
        return [f"{where}: expected a list of regular expressions"]
    out = []
    for i, p in enumerate(patterns):
        try:
            re.compile(p, re.I)
        except re.error as exc:
            out.append(f"{where}[{i}]: not a valid regular expression ({exc.msg})")
    return out


def _text_list(value: Any) -> bool:
    """A non-empty list of non-blank strings."""
    return isinstance(value, list) and bool(value) and all(isinstance(x, str) and x.strip() for x in value)


def _zip_list(value: Any) -> bool:
    """A non-empty list of quoted 5-digit ZIP codes."""
    return isinstance(value, list) and bool(value) and all(isinstance(z, str) and re.fullmatch(r"\d{5}", z) for z in value)


def _market_tier(value: Any) -> int | None:
    """A market's tier (one of MARKET_TIERS: a whole number, never a bool or a string); None for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value in MARKET_TIERS else None


def _market_problems(markets: Any, listing: Any = None) -> list[str]:
    """Everything wrong with `markets:`. `listing` is the policy's listing screen: a market's own price band must sit inside it (a
    market may be stricter than the screen, never looser: the screen is what every refill and import applies first)."""
    if not isinstance(markets, dict) or not markets:
        return ["markets: none listed"]
    screen = listing.get("price") if isinstance(listing, dict) and isinstance(listing.get("price"), dict) else {}
    s_lo, s_hi = _finite_number(screen.get("min")), _finite_number(screen.get("max"))
    out: list[str] = []
    zip_home: dict[str, str] = {}                                # a ZIP belongs to one market only (its tier must be unambiguous)
    for key, m in markets.items():
        where = f"markets.{key}"
        if not re.fullmatch(r"[a-z][a-z0-9_]*", str(key)):
            out.append(f"{where}: the market key must be lower-case letters, digits and underscores")
        if not isinstance(m, dict):
            out.append(f"{where}: not a mapping")
            continue
        if _market_tier(m.get("tier")) is None:
            out.append(f"{where}.tier: must be one of {', '.join(map(str, MARKET_TIERS))}")
        if not re.fullmatch(r"[A-Z]{2}", str(m.get("state") or "")):
            out.append(f"{where}.state: not a two-letter state code")
        elif m["state"] in NEVER_SOURCED_STATES:
            out.append(f"{where}.state: {m['state']} is a state the send gate hard-blocks: never sourced")
        if not str(m.get("county") or "").strip():
            out.append(f"{where}.county: missing")
        if not (isinstance(m.get("fips"), str) and re.fullmatch(r"\d{5}", m["fips"])):
            out.append(f"{where}.fips: not a quoted 5-digit county FIPS code")
        zips = m.get("zips")
        zips_ok = _zip_list(zips)
        if not zips_ok:
            out.append(f"{where}.zips: not a list of quoted 5-digit ZIP codes")
        else:
            for z in zips:
                if z in zip_home:
                    out.append(f"{where}.zips: {z} is already listed under markets.{zip_home[z]}")
                else:
                    zip_home[z] = str(key)
        if m.get("exclude_cities") is not None and not _text_list(m["exclude_cities"]):
            out.append(f"{where}.exclude_cities: expected a list of city names")
        left_out = m.get("exclude_zips")
        if left_out is not None:
            if not _zip_list(left_out):
                out.append(f"{where}.exclude_zips: not a list of quoted 5-digit ZIP codes")
            elif zips_ok and set(left_out) & set(zips):
                out.append(f"{where}.exclude_zips: {', '.join(sorted(set(left_out) & set(zips)))} is also in its zips")
        price = m.get("price") if isinstance(m.get("price"), dict) else {}
        lo, hi = _finite_number(price.get("min")), _finite_number(price.get("max"))
        if lo is None or hi is None or not 0 < lo < hi:
            out.append(f"{where}.price: needs min < max, both above 0")
        elif s_lo is not None and s_hi is not None and not s_lo <= lo < hi <= s_hi:
            out.append(f"{where}.price: {lo:,.0f}-{hi:,.0f} is not inside the listing screen's {s_lo:,.0f}-{s_hi:,.0f}")
        dom = _finite_number(m.get("min_dom"))
        if dom is None or not 0 <= dom <= 365:
            out.append(f"{where}.min_dom: not a number of days (0-365)")
        units = m.get("units") if isinstance(m.get("units"), dict) else {}
        u_lo, u_hi = _finite_number(units.get("min")), _finite_number(units.get("max"))
        if u_lo is None or u_hi is None or not 1 <= u_lo <= u_hi <= 4:
            out.append(f"{where}.units: needs 1 <= min <= max <= 4")
    return out


def _listing_problems(listing: Any) -> list[str]:
    """The shared listing screen's switches (its numbers are PILOT_KNOBS listing.*)."""
    if not isinstance(listing, dict):
        return ["listing: not a mapping"]
    return [f"listing.{key}: must be true or false" for key in ("price_reduced_qualifies", "non_institutional")
            if key in listing and not isinstance(listing[key], bool)]


def _band_pair(raw: Any) -> tuple[float | None, float | None]:
    """(min, max) from {min, max} (or {low, high}) or a two-item list; Nones when it is neither."""
    if isinstance(raw, dict):
        return _finite_number(raw.get("min", raw.get("low"))), _finite_number(raw.get("max", raw.get("high")))
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return _finite_number(raw[0]), _finite_number(raw[1])
    return None, None


def _ranker_problems(ranker: Any) -> list[str]:
    """The ranker section: the ideal ask band, the day / density / reach thresholds, the score bands and the points per component
    (engine/close_probability.ranker_settings reads them; these are its ranges)."""
    if not isinstance(ranker, dict):
        return ["ranker: not a mapping"]
    out = [f"ranker.{key}: missing" for key in _RANKER_REQUIRED if key not in ranker]
    bands_given = [k for k in _RANKER_BAND_KEYS if k in ranker]
    if not bands_given:
        out.append(f"ranker.{_RANKER_BAND_KEYS[0]}: missing (the ideal ask band)")
    band_max = None
    for key in bands_given:
        lo, hi = _band_pair(ranker[key])
        if lo is None or hi is None or not 1_000 <= lo < hi <= 2_000_000:
            out.append(f"ranker.{key}: needs min < max between 1,000 and 2,000,000")
        elif band_max is None:
            band_max = hi
    for key, (lo, hi) in _RANKER_NUMBERS.items():
        if key in ranker:
            n = _finite_number(ranker[key])
            if n is None or not lo <= n <= hi:
                out.append(f"ranker.{key}={ranker[key]!r} is outside {lo:g}..{hi:g}")
    num = {k: _finite_number(ranker.get(k)) for k in _RANKER_NUMBERS}
    if num["dom_partial"] is not None and num["dom_strong"] is not None and num["dom_partial"] > num["dom_strong"]:
        out.append("ranker.dom_partial is above ranker.dom_strong")
    if num["reach_weak"] is not None and num["reach_strong"] is not None and num["reach_weak"] >= num["reach_strong"]:
        out.append("ranker.reach_weak is not below ranker.reach_strong")
    if num["price_partial_max"] is not None and band_max is not None and num["price_partial_max"] < band_max:
        out.append("ranker.price_partial_max is below the ideal band's max")
    if "bands" in ranker:
        b = ranker["bands"] if isinstance(ranker["bands"], dict) else {}
        vals = [_finite_number(b.get(k)) for k in ("A", "B", "C")]
        if None in vals or not 100 >= vals[0] > vals[1] > vals[2] >= 0:
            out.append("ranker.bands: needs 100 >= A > B > C >= 0")
    weights = ranker.get("weights")
    if "weights" in ranker and (not isinstance(weights, dict) or not weights):
        out.append("ranker.weights: expected a mapping of component -> points")
    elif isinstance(weights, dict):
        for name, raw in weights.items():
            n = _finite_number(raw)
            if not _RANKER_WEIGHT_NAME.fullmatch(str(name)):
                out.append(f"ranker.weights.{name}: a component name is lower-case letters, digits and underscores")
            if n is None or not -100 <= n <= 100:
                out.append(f"ranker.weights.{name}={raw!r} is outside -100..100")
    return out


def _block_problems(blocks: Any) -> list[str]:
    if not isinstance(blocks, dict):
        return ["blocks: not a mapping"]
    out: list[str] = []
    kinds = blocks.get("owner_kinds")
    if not (isinstance(kinds, list) and all(isinstance(k, str) and k.strip() for k in kinds)):
        out.append("blocks.owner_kinds: expected a list of owner kinds")
    for section in ("owner_patterns", "listing_patterns"):
        cats = blocks.get(section)
        if not isinstance(cats, dict) or not cats:
            out.append(f"blocks.{section}: expected categories of patterns")
            continue
        for cat, pats in cats.items():
            out += _pattern_problems(f"blocks.{section}.{cat}", pats)
    if blocks.get("listing_negations") is not None:
        out += _pattern_problems("blocks.listing_negations", blocks["listing_negations"])
    flags = blocks.get("flags")
    if flags is not None and not (isinstance(flags, list) and all(isinstance(f, str) and f.strip() for f in flags)):
        out.append("blocks.flags: expected a list of flag names")
    return out


def _closing_block_problems(where: str, block: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in _CLOSING_NUMBERS:
        if block.get(key) is None:
            continue
        n = _finite_number(block[key])
        if n is None or n < 0:
            out.append(f"{where}.{key}: not a number of 0 or more")
    if block.get("unit") is not None and not (_finite_number(block["unit"]) or 0) > 0:
        out.append(f"{where}.unit: must be above 0")
    if block.get("tax_payer") is not None and block["tax_payer"] not in TAX_PAYERS:
        out.append(f"{where}.tax_payer: must be one of {', '.join(TAX_PAYERS)}")
    for key in ("sources", "notes", "expected"):
        val = block.get(key)
        if val is not None and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
            out.append(f"{where}.{key}: expected a list of text lines")
    return out


def _closing_problems(closing: Any) -> list[str]:
    if not isinstance(closing, dict) or not closing:
        return ["closing: no states listed"]
    out: list[str] = []
    for st, block in closing.items():
        where = f"closing.{st}"
        if not re.fullmatch(r"[A-Z]{2}", str(st)):
            out.append(f"{where}: not a two-letter state code")
        if not isinstance(block, dict):
            out.append(f"{where}: not a mapping")
            continue
        out += _closing_block_problems(where, block)
        if not block.get("nj_realty_transfer_fee") and block.get("unit") is None:
            out.append(f"{where}.unit: missing")
        if "double_close_viable" in block and not isinstance(block["double_close_viable"], bool):
            out.append(f"{where}.double_close_viable: must be true or false")
        counties = block.get("counties")
        if counties is not None:
            if not isinstance(counties, dict):
                out.append(f"{where}.counties: not a mapping")
                counties = {}
            for ck, cb in counties.items():
                if not isinstance(cb, dict):
                    out.append(f"{where}.counties.{ck}: not a mapping")
                    continue
                if not (isinstance(cb.get("fips"), str) and re.fullmatch(r"\d{5}", cb["fips"])):
                    out.append(f"{where}.counties.{ck}.fips: not a quoted 5-digit county FIPS code")
                if cb.get("unit") is not None and cb.get("total_rate_per_unit") is None:
                    out.append(f"{where}.counties.{ck}.unit: a county's own unit needs its own total_rate_per_unit")
                out += _closing_block_problems(f"{where}.counties.{ck}", cb)
        premium = block.get("owner_title_premium")
        if premium is not None:
            p = premium if isinstance(premium, dict) else {}
            base, at_base = _finite_number(p.get("base_amount")), _finite_number(p.get("at_base"))
            rate, top = _finite_number(p.get("rate_over_base")), _finite_number(p.get("schedule_top"))
            if base is None or base <= 0 or at_base is None or at_base < 0 or rate is None or not 0 <= rate <= 0.1 \
                    or (top is not None and top < base):
                out.append(f"{where}.owner_title_premium: needs base_amount, at_base, rate_over_base (0-0.1), schedule_top")
    return out


def _pilot_problems(policy: dict[str, Any]) -> list[str]:
    """Everything wrong with a parsed policy file (an empty list = valid)."""
    out = [f"{s}: missing" for s in _PILOT_SECTIONS if s not in policy]
    for key, (_value, lo, hi, required) in PILOT_KNOBS.items():
        raw = _dig(policy, key)
        if raw is None:
            if required:
                out.append(f"{key}: missing")
            continue
        n = _finite_number(raw)
        if n is None or not lo <= n <= hi:
            out.append(f"{key}={raw!r} is outside {lo:g}..{hi:g}")
    if not out:
        if _dig(policy, "emd.small") > _dig(policy, "emd.large"):
            out.append("emd.small is above emd.large")
        if not _dig(policy, "fees.floor") <= _dig(policy, "fees.target_low") <= _dig(policy, "fees.target_high"):
            out.append("fees: needs floor <= target_low <= target_high")
        if _dig(policy, "close_days.min") > _dig(policy, "close_days.max"):
            out.append("close_days.min is above close_days.max")
        if _dig(policy, "listing.price.min") >= _dig(policy, "listing.price.max"):
            out.append("listing.price.min is not below listing.price.max")
        if _dig(policy, "listing.units.min") > _dig(policy, "listing.units.max"):
            out.append("listing.units.min is above listing.units.max")
        if _dig(policy, "budgets.rentcast_arv_month") > _dig(policy, "budgets.rentcast_calls_month"):
            out.append("budgets.rentcast_arv_month is above budgets.rentcast_calls_month (it is a part of that one counter)")
        if (_dig(policy, "budgets.rentcast_arv_month") + _dig(policy, "budgets.rentcast_listings_month")
                + _dig(policy, "budgets.rentcast_hot_reply_reserve") > _dig(policy, "budgets.rentcast_calls_month")):
            out.append("budgets: rentcast_arv_month + rentcast_listings_month + rentcast_hot_reply_reserve is above rentcast_calls_month "
                       "(the hot replies' reserve must stay whole)")
        if _dig(policy, "queue.max_new_per_refill") > _dig(policy, "queue.target_depth"):
            out.append("queue.max_new_per_refill is above queue.target_depth")
        if _dig(policy, "queue.target_depth_max") < _dig(policy, "queue.target_depth"):
            out.append("queue.target_depth_max is below queue.target_depth (the capacity-driven target's floor)")
        if _dig(policy, "queue.overnight_max_new_per_refill") < _dig(policy, "queue.max_new_per_refill"):
            out.append("queue.overnight_max_new_per_refill is below queue.max_new_per_refill (the overnight refill never takes less)")
        if _dig(policy, "queue.overnight_max_new_per_refill") > _dig(policy, "queue.target_depth_max"):
            out.append("queue.overnight_max_new_per_refill is above queue.target_depth_max")
    if "listing" in policy:
        out += _listing_problems(policy["listing"])
    if "markets" in policy:
        out += _market_problems(policy["markets"], policy.get("listing"))
    if "ranker" in policy:
        out += _ranker_problems(policy["ranker"])
    if "pacing" in policy and not (isinstance(policy["pacing"], dict) and policy["pacing"]):
        out.append("pacing: expected a mapping of mailboxes")
    if "blocks" in policy:
        out += _block_problems(policy["blocks"])
    bpf = policy.get("blocked_parcels_file")
    if not (isinstance(bpf, str) and bpf.strip()):
        out.append("blocked_parcels_file: missing")
    if "closing" in policy:
        out += _closing_problems(policy["closing"])
    return out


def _read_pilot(policy_path: Path, selector_path: Path) -> tuple[dict[str, Any], list[str]]:
    """(the active policy with its name, []) or ({}, why it is off)."""
    docs: list[Any] = []
    for path in (selector_path, policy_path):
        try:
            docs.append(yaml.safe_load(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {}, [f"{path.name} is missing"]
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            return {}, [f"{path.name} is unreadable ({type(exc).__name__})"]
    selector, policy = docs
    if not isinstance(selector, dict):
        return {}, [f"{selector_path.name}: not a mapping"]
    name = str(selector.get("pilot_policy") or "").strip()
    if not name:
        return {}, [f"{selector_path.name} names no pilot_policy: the pilot is off"]
    if not isinstance(policy, dict):
        return {}, [f"{policy_path.name}: not a mapping"]
    own = str(policy.get("name") or "").strip()
    if own != name:
        return {}, [f"{selector_path.name} names {name!r} but {policy_path.name} holds {own or 'no name'!r}"]
    problems = _pilot_problems(policy)
    return ({**policy, "name": name}, []) if not problems else ({}, problems)


def _file_stamp(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _pilot_cached() -> tuple[dict[str, Any], list[str]]:
    key = (str(PILOT_POLICY_FILE), _file_stamp(PILOT_POLICY_FILE), str(PILOT_SELECTOR_FILE), _file_stamp(PILOT_SELECTOR_FILE))
    with _PILOT_LOCK:
        if _PILOT_CACHE["key"] != key:
            policy, problems = _read_pilot(PILOT_POLICY_FILE, PILOT_SELECTOR_FILE)
            if problems:
                log.warning("pilot policy off: %s", "; ".join(problems[:6]))
            _PILOT_CACHE.update(key=key, policy=policy, problems=problems)
        return _PILOT_CACHE["policy"], list(_PILOT_CACHE["problems"])


def pilot_policy() -> dict[str, Any]:
    """The active pilot policy: config/pilot_policy.yaml as parsed, with "name" set from config/state_profiles.yaml's
    top-level `pilot_policy:` line. {} when either file is missing or unreadable, when that line is absent (the pilot is
    off), when the two names differ, or when any value fails its check (pilot_policy_problems() says which): the policy is
    applied whole or not at all.

    Reads both files itself (never through state_rules._raw, which tests replace), re-reads them when either file changes
    (mtime and size), and returns a fresh deep copy each call, so a caller can never change what the next one reads."""
    return copy.deepcopy(_pilot_cached()[0])


def pilot_policy_problems() -> list[str]:
    """Why pilot_policy() is {} (an empty list = the policy is valid and active)."""
    return _pilot_cached()[1]


def pilot_knob(dotted: str, policy: dict[str, Any] | None = None) -> float:
    """One numeric pilot setting ("fees.floor", "rental.cap_rate" ...): the active policy's value, else the shipped value in
    PILOT_KNOBS (used only while no policy is active). `policy` saves a re-read when the caller already holds one."""
    if dotted not in PILOT_KNOBS:
        raise KeyError(f"unknown pilot setting {dotted!r}")
    pol = pilot_policy() if policy is None else policy
    n = _finite_number(_dig(pol, dotted))
    return n if n is not None else float(PILOT_KNOBS[dotted][0])


def _market_key(text: Any) -> str:
    """'Cincinnati' / 'cincinnati' -> 'cincinnati' (the key engine/free_lead_sourcing gives a market too)."""
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def _listed(value: Any) -> list[str]:
    """The strings of a list (anything else: none), so a hand-made policy can never make a membership test misread."""
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _city_key(text: Any) -> str:
    """A city name without case, punctuation or extra spaces ('Shaker Heights,' -> 'shaker heights')."""
    return " ".join(re.sub(r"[^a-z ]", " ", str(text or "").lower()).split())


def pilot_market_for(*, zip_code: Any = None, city: Any = None, state: Any = None, market: Any = None,
                     policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Which pilot market, and which tier (1, 2 or the spillover tier 3), a house is in (config/pilot_policy.yaml `markets:`).

    -> {"key", "tier", "state", "county", "fips", "matched_by", "excluded"}
       matched_by  "zip": its 5-digit ZIP is one of a market's zips; else "market": `market` names one ("Cincinnati"). A
                   `state` (a code or a name), when given, must be the market's state; one that is not a state matches nothing.
       key / tier  None when nothing matches, when the ZIP is on any market's exclude_zips (a ZIP an Ohio point-of-sale-
                   inspection suburb covers much of, whatever market the lead names), when `city` is on the matched market's
                   exclude_cities, or when the matched market sits in a NEVER_SOURCED_STATES state (only a hand-made `policy` can
                   hold one: the loader refuses it): `excluded` then says why. Fail-safe: a house the policy does not place is
                   never a pilot market.
    No active policy: no market (every field None). Never raises."""
    out: dict[str, Any] = {"key": None, "tier": None, "state": None, "county": None, "fips": None, "matched_by": None,
                           "excluded": None}
    pol = pilot_policy() if policy is None else policy
    markets = pol.get("markets") if isinstance(pol, dict) and isinstance(pol.get("markets"), dict) else {}
    st = None
    if str(state or "").strip():
        st = _pilot_state(state)
        if st is None:
            return out
    digits = re.sub(r"\D", "", str(zip_code if zip_code is not None else ""))
    zip5 = digits[:5] if len(digits) >= 5 else ""
    found, how = None, None
    for key, m in markets.items():
        if isinstance(m, dict) and zip5 and zip5 in _listed(m.get("zips")) and st in (None, m.get("state")):
            found, how = str(key), "zip"
            break
    if found is None and zip5:                                  # a ZIP a market leaves out stays out, whatever market a lead names
        for key, m in markets.items():
            if isinstance(m, dict) and zip5 in _listed(m.get("exclude_zips")):
                out["excluded"] = f"ZIP {zip5} is on the {key} market's exclude_zips: not a pilot market"
                return out
    if found is None and _market_key(market):
        for key, m in markets.items():
            if isinstance(m, dict) and _market_key(key) == _market_key(market) and st in (None, m.get("state")):
                found, how = str(key), "market"
                break
    if found is None:
        return out
    m = markets[found]
    if str(m.get("state") or "").strip().upper() in NEVER_SOURCED_STATES:
        out["excluded"] = f"the {found} market is in {str(m.get('state')).strip().upper()}, a state the send gate hard-blocks: never sourced"
        return out
    excluded = {_city_key(c) for c in _listed(m.get("exclude_cities"))}
    if city is not None and _city_key(city) and _city_key(city) in excluded:
        out["excluded"] = f"{str(city).strip()} is on the {found} market's exclude_cities: not a pilot market"
        return out
    out.update(key=found, tier=_market_tier(m.get("tier")), state=m.get("state"), county=m.get("county"), fips=m.get("fips"),
               matched_by=how)
    return out


def pilot_refill_quota(room: int, market_keys: Any, *, policy: dict[str, Any] | None = None,
                       spillover: bool = False) -> dict[str, int]:
    """How many new queue items each market may take in one refill (`room` = how many the refill may still add).

    First pass (the default): the spillover markets (tier SPILLOVER_TIER = 3 and up: Memphis, Birmingham) get 0, whatever else is in
    play; they are never a first choice, only where tiers 1-2 run thin. Among the other markets the tier 1 markets share
    queue.tier1_share of the room (0.6, rounded up) and the rest take what is left; each part is split evenly among that tier's
    markets in play and rounded up. A market the policy does not list counts as tier 2. When only one of tiers 1-2 is in play (or no
    policy is active) the whole room is split evenly among them: the refill as it was before tiers.
    spillover=True (the pass after tiers 1-2 had their turn, with the room they left): the room is split evenly among the spillover
    markets in play and every other market gets 0.
    The quotas can add up to a little more than the room (rounding up); the refill stops at the room anyway, and leftover room still
    goes to candidates it already pulled. ValueError for a room that is not a whole number; a negative room is 0."""
    if isinstance(room, bool) or not isinstance(room, int):
        raise ValueError("room must be a whole number")
    keys = [k for k in dict.fromkeys(str(k).strip() for k in (market_keys or ()) if k is not None) if k]
    out = dict.fromkeys(keys, 0)
    n = max(0, room)
    if n == 0 or not keys:
        return out
    pol = pilot_policy() if policy is None else policy
    markets = pol.get("markets") if isinstance(pol, dict) and isinstance(pol.get("markets"), dict) else {}

    def tier(k: str) -> int | None:
        return _market_tier(markets[k].get("tier")) if isinstance(markets.get(k), dict) else None

    spill = [k for k in keys if (tier(k) or 0) >= SPILLOVER_TIER]
    if spillover:
        each = math.ceil(n / len(spill)) if spill else 0
        out.update(dict.fromkeys(spill, each))
        return out
    first = [k for k in keys if k not in spill]
    if not first:
        return out                                              # only spillover markets in play: nothing in a first pass
    tier1 = {k for k in first if tier(k) == 1}
    rest = [k for k in first if k not in tier1]
    if not tier1 or not rest:
        out.update(dict.fromkeys(first, math.ceil(n / len(first))))
        return out
    part1 = min(n, math.ceil(n * pilot_knob("queue.tier1_share", pol) - 1e-9))
    part2 = n - part1
    q1 = math.ceil(part1 / len(tier1)) if part1 > 0 else 0
    q2 = math.ceil(part2 / len(rest)) if part2 > 0 else 0
    out.update({k: (q1 if k in tier1 else q2) for k in first})
    return out


def pilot_velocity_haircut(dom_yoy: float | None, reduced_share_yoy_pts: float | None, *,
                           policy: dict[str, Any] | None = None) -> float:
    """The market-velocity haircut on a flip ARV (a fraction: 0.03 = 3%), by the rule written in config/pilot_policy.yaml:
    days-on-market part min(dom_cap, max(0, dom_yoy - dom_free_yoy) x dom_slope) plus price-cut part min(reduced_cap,
    max(0, reduced_share_yoy_pts - reduced_free_pts) x reduced_slope), held to total_cap.

    dom_yoy is a fraction (0.25 = median days on market 25% above a year earlier); reduced_share_yoy_pts is the change, in
    percentage points, of the share of listings with a price cut. A missing input adds nothing."""
    pol = pilot_policy() if policy is None else policy

    def knob(key: str) -> float:
        return pilot_knob("velocity." + key, pol)

    dom, cut = _finite_number(dom_yoy), _finite_number(reduced_share_yoy_pts)
    dom_part = min(knob("dom_cap"), max(0.0, dom - knob("dom_free_yoy")) * knob("dom_slope")) if dom is not None else 0.0
    cut_part = (min(knob("reduced_cap"), max(0.0, cut - knob("reduced_free_pts")) * knob("reduced_slope"))
                if cut is not None else 0.0)
    return round(min(knob("total_cap"), dom_part + cut_part), 6)


def _pilot_state(state: Any) -> str | None:
    """A two-letter US state code from a code or a state name ("oh", "Ohio"); None when it is neither."""
    s = " ".join(str(state or "").upper().replace(".", " ").split())
    if s in _STATE_CODES:
        return s
    return _STATE_NAMES.get(s)


def _positive_amount(value: Any, what: str) -> float:
    n = _finite_number(value)
    if n is None or n <= 0:
        raise ValueError(f"{what} must be a positive number")
    return n


def funding_mode(funding: Any) -> str:
    """'closed_title' or 'transactional' (case, spaces and hyphens ignored); ValueError for anything else."""
    mode = re.sub(r"[\s-]+", "_", str(funding or "").strip().lower())
    if mode not in FUNDING_MODES:
        raise ValueError(f"funding must be one of {', '.join(FUNDING_MODES)}, not {funding!r}")
    return mode


def _county_name_key(value: Any) -> str:
    """'Hamilton County, OH' -> 'hamilton'."""
    s = str(value or "").lower().split(",")[0]
    s = re.sub(r"\b(?:county|parish)\b", " ", s)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _closing_county(block: dict[str, Any], county: Any) -> tuple[str | None, dict[str, Any]]:
    """(the county key, its entry) from a name ('Hamilton', 'Hamilton County, OH') or a FIPS code ('39061', 39061, '061').
    ({key}, {}) when the county is not listed, (None, {}) when none was given."""
    counties = block.get("counties") if isinstance(block.get("counties"), dict) else {}
    raw = "" if county is None else str(county).strip()
    if not raw:
        return None, {}
    if raw.isdigit():
        code = raw.zfill(3) if len(raw) <= 3 else raw
        for key, entry in counties.items():
            fips = str((entry or {}).get("fips") or "")
            if (len(code) == 5 and fips == code) or (len(code) == 3 and fips[-3:] == code):
                return str(key), dict(entry)
        return raw, {}
    key = _county_name_key(raw)
    entry = counties.get(key)
    return (key or None), (dict(entry) if isinstance(entry, dict) else {})


def _owner_title_premium(price: float, spec: dict[str, Any]) -> tuple[float, str | None]:
    """The promulgated owner's title premium on `price` (Texas): at_base up to base_amount, then rate_over_base on the
    excess. Below base_amount the table is not transcribed, so the base premium stands in as an upper estimate."""
    base, at_base = float(spec["base_amount"]), float(spec["at_base"])
    rate, top = float(spec["rate_over_base"]), float(spec.get("schedule_top") or 0)
    if price <= base:
        why = None if price == base else (f"below {base:,.0f} the promulgated premium table is not transcribed: the "
                                          f"{base:,.0f} premium ({at_base:,.0f}) is used as an upper estimate")
        return round(at_base, 2), why
    why = f"above {top:,.0f} the transcribed schedule ends: its rate is extended" if top and price > top else None
    return round(at_base + rate * (price - base), 2), why


def closing_drag_2026(state: str, county: str | None, price: float, *, parcels: int = 1) -> dict[str, Any]:
    """2026 deed costs on ONE deed at `price`, from config/pilot_policy.yaml `closing:` (each figure with its source).

    -> seller_tax    the deed transfer tax / conveyance fee the seller of this deed pays (a rate per `unit` of the price; a
                     partial unit counts as a whole one; a county minimum applies; a county that states its own rate may
                     state its own unit too: Summit's 4 per 1,000 is charged per 100); 0 where the buyer pays the tax
       seller_fixed  the seller's other charges on the deed (per-parcel fees, the Texas owner's title premium)
       buyer_fixed   the buyer's charges at recording: recording and filing, plus the transfer tax and its receipt fee where the
                     buyer pays them (Tennessee: the grantee, T.C.A. 67-4-409(a)(1)(F))
       buyer_tax     that buyer-paid transfer tax (already inside buyer_fixed); 0 where the seller pays it
       tax_payer     "seller" or "buyer": who pays this deed's transfer tax (closing.<ST>.tax_payer; seller when the file is silent)
       total, sources, double_close_viable (False for New Jersey: its fee is charged on each deed), complete (every
       expected charge is on file), items (each line: who pays, what, amount), missing, notes, state, county, price.

    A state with no figures on file (or no active policy) gets None amounts and a note: never a guess. A county not listed
    uses its state's figures (Ohio: the R.C. 322.02 maximum county rate, the most it can be). Raises ValueError only for
    a price that is not a positive number or a parcel count under 1."""
    p = _positive_amount(price, "price")
    if isinstance(parcels, bool) or not isinstance(parcels, int) or parcels < 1:
        raise ValueError("parcels must be a whole number, 1 or more")
    st = _pilot_state(state)
    out: dict[str, Any] = {"state": st, "county": None, "price": round(p, 2), "seller_tax": None, "seller_fixed": None,
                           "buyer_fixed": None, "buyer_tax": None, "tax_payer": None, "total": None, "sources": [],
                           "double_close_viable": False, "complete": False, "items": [], "missing": [], "notes": []}
    table = pilot_policy().get("closing")
    if not isinstance(table, dict):
        out["notes"].append("no active pilot policy (config/pilot_policy.yaml): no 2026 deed costs on file")
        return out
    block = table.get(st) if st else None
    if not isinstance(block, dict):
        out["notes"].append(f"no 2026 deed costs on file for {st or 'an unrecognized state'}: nothing is estimated")
        return out
    ck, cb = _closing_county(block, county)
    out["county"] = ck

    def pick(key: str) -> Any:
        return cb[key] if cb.get(key) is not None else block.get(key)

    label = str(block.get("tax_label") or "transfer tax")
    payer = pick("tax_payer") if pick("tax_payer") in TAX_PAYERS else "seller"
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    # 1. the transfer tax / conveyance fee on this deed (the seller's, unless the state puts it on the buyer: Tennessee)
    if block.get("nj_realty_transfer_fee"):
        payer = "seller"                                        # N.J.S.A. 46:15-7: the seller (grantor) pays the realty transfer fee
        try:
            nj = costs()
            tax = round(realty_transfer_fee(p, nj) + graduated_percent_fee(p, nj), 2)
        except Exception as exc:                # noqa: BLE001 - an unreadable nj_deal_costs.yaml: no figure, never a guess
            out["notes"].append(f"the NJ realty transfer fee table is unreadable ({type(exc).__name__}): no figure")
            return out
        items.append({"who": "seller", "what": label, "amount": tax})
    else:
        if cb.get("total_rate_per_unit") is not None:          # the county's own rate, per its own unit when it states one
            unit = float(pick("unit") or 0)                     # (Summit: per 100); a state rate is only ever per the state's unit
            rate = float(cb["total_rate_per_unit"])
        else:
            unit = float(block.get("unit") or 0)
            county_rate = block.get("county_rate_per_unit")
            if county_rate is None:
                county_rate = float(block.get("county_rate_per_unit_max") or 0)
                if county_rate:
                    who = f"county {ck!r} not on file" if ck else "no county given"
                    notes.append(f"{who}: the statutory maximum county rate is used")
            rate = float(block.get("state_rate_per_unit") or 0) + float(county_rate)
        units = math.ceil(p / unit - 1e-9) if unit > 0 and rate > 0 else 0
        tax = round(units * rate, 2)
        minimum = pick("minimum")
        if minimum is not None and rate > 0 and tax < float(minimum):
            tax = round(float(minimum), 2)
            notes.append(f"the {label} minimum of {tax:,.2f} applies")
        what = f"{label} ({rate:g} per {unit:,.0f})" if rate > 0 else f"no {label}"
        items.append({"who": payer, "what": what, "amount": tax})
        receipt = pick("tax_receipt_fee")                       # the register's fee for each tax receipt, paid with the tax (Tennessee)
        if receipt and tax > 0:
            items.append({"who": payer, "what": f"{label} receipt fee", "amount": round(float(receipt), 2)})
    # 2. the seller's other charges on the deed
    per_parcel = pick("seller_per_parcel")
    if per_parcel:
        items.append({"who": "seller", "what": f"per-parcel fee x {parcels}", "amount": round(float(per_parcel) * parcels, 2)})
    premium_spec = block.get("owner_title_premium")
    if isinstance(premium_spec, dict):
        premium, why = _owner_title_premium(p, premium_spec)
        items.append({"who": "seller", "what": "owner's title policy premium (promulgated)", "amount": premium})
        if why:
            notes.append(why)
    # 3. the buyer's recording and filing charges
    recording = pick("buyer_recording")
    if recording is not None:
        extra = pick("extra_page")
        what = "deed recording" + (f" (two pages; {float(extra):g} per extra page)" if extra else "")
        items.append({"who": "buyer", "what": what, "amount": round(float(recording), 2)})
    per_parcel_b = pick("buyer_per_parcel")
    if per_parcel_b:
        items.append({"who": "buyer", "what": f"endorsement fee x {parcels}", "amount": round(float(per_parcel_b) * parcels, 2)})
    per_form = pick("buyer_per_form")
    if per_form:
        items.append({"who": "buyer", "what": "sales disclosure form", "amount": round(float(per_form), 2)})
    missing = [_CLOSING_MISSING_LABELS.get(k, k) for k in (block.get("expected") or ["buyer_recording"])
               if pick(k) is None]
    if missing:
        notes.append(f"not on file, left out of the totals: {', '.join(missing)}")
    tax_amount = float(items[0]["amount"])                      # items[0] is always this deed's transfer tax line
    seller_tax = tax_amount if payer == "seller" else 0.0
    buyer_tax = tax_amount if payer == "buyer" else 0.0
    seller_fixed = round(float(sum(i["amount"] for i in items[1:] if i["who"] == "seller")), 2)
    buyer_fixed = round(float(sum(i["amount"] for i in items if i["who"] == "buyer")), 2)      # a buyer-paid tax included
    sources = [str(s) for s in (block.get("sources") or [])] + ([str(cb["source"])] if cb.get("source") else [])
    out.update(seller_tax=seller_tax, seller_fixed=seller_fixed, buyer_fixed=buyer_fixed, buyer_tax=buyer_tax, tax_payer=payer,
               total=round(seller_tax + seller_fixed + buyer_fixed, 2), sources=sources,
               double_close_viable=block.get("double_close_viable") is True, complete=not missing, items=items,
               missing=missing, notes=notes + [str(n) for n in (block.get("notes") or [])])
    return out


def double_close_costs(state: str, county: str | None, a_price: float, b_price: float, *,
                       funding: str = "closed_title") -> dict[str, Any]:
    """Our costs in a same-day double close: we buy at `a_price` (leg A) and sell to the end buyer at `b_price` (leg B).

    leg_a        what we pay as the BUYER on leg A: its recording and filing charges, plus its transfer tax where the buyer pays
                 it (Tennessee); otherwise the original seller pays its own transfer tax / conveyance fee on A
    leg_b        what we pay as the SELLER on leg B: its transfer tax / conveyance fee where the seller pays it, and the seller's
                 charges (in Tennessee the end buyer pays leg B's tax)
    funding_fee  "closed_title": CLOSED Title passes the funding through at the policy's closed_title_fee_pct (0%) where the
                 deal is eligible (operator-confirmed 2026-12-02, not independently verified); "transactional":
                 fallback_fee_pct (1.5%) of leg A
    total        leg_a + leg_b + funding_fee; None when the state has no deed costs on file
    -> also funding, viable (False for New Jersey, whose fee is charged on each deed), complete, notes.
    Raises ValueError for a price that is not positive or a funding name other than the two above."""
    a = _positive_amount(a_price, "a_price")
    b = _positive_amount(b_price, "b_price")
    mode = funding_mode(funding)
    pol = pilot_policy()
    pct = pilot_knob("funding.closed_title_fee_pct" if mode == "closed_title" else "funding.fallback_fee_pct", pol)
    fee = round(a * pct, 2)
    leg_a_drag = closing_drag_2026(state, county, a)
    leg_b_drag = closing_drag_2026(state, county, b)
    leg_a = leg_a_drag["buyer_fixed"]
    leg_b = (round(leg_b_drag["seller_tax"] + leg_b_drag["seller_fixed"], 2)
             if leg_b_drag["seller_tax"] is not None and leg_b_drag["seller_fixed"] is not None else None)
    total = round(leg_a + leg_b + fee, 2) if leg_a is not None and leg_b is not None else None
    notes: list[str] = []
    buyer_pays = leg_a_drag.get("tax_payer") == "buyer"
    if leg_a is not None:
        notes.append(f"leg A (we buy at {a:,.0f}): as the buyer we pay that deed's transfer tax and recording charges, {leg_a:,.2f}; "
                     "the original seller pays its own charges" if buyer_pays else
                     f"leg A (we buy at {a:,.0f}): the original seller pays its own transfer charges; we pay the buyer's "
                     f"recording and filing charges, {leg_a:,.2f}")
    if leg_b is not None:
        notes.append(f"leg B (we sell at {b:,.0f}): the end buyer pays that deed's transfer tax; we pay the seller's charges, "
                     f"{leg_b:,.2f}" if buyer_pays else
                     f"leg B (we sell at {b:,.0f}): we pay the seller's transfer tax / conveyance fee and charges, {leg_b:,.2f}")
    source = str(_dig(pol, "funding.source") or "operator-confirmed 2026-12-02, not independently verified")
    if mode == "closed_title":
        notes.append(f"funding: CLOSED Title passes it through at {pct:.1%} where the deal is eligible ({source}); "
                     "when it is not eligible, price it with funding='transactional'")
    else:
        notes.append(f"funding: transactional, {pct:.1%} of leg A = {fee:,.2f}")
    if not pol:
        notes.append("no active pilot policy: the built-in funding rates are used")
    if total is None:
        notes.append("no deed costs on file for this state: no double-close total")
    elif not (leg_a_drag["complete"] and leg_b_drag["complete"]):
        notes.append("some charges are not on file and are left out: the total is a floor")
    viable = bool(leg_b_drag["double_close_viable"])
    if total is not None and not viable:
        notes.append("a double close is not viable in this state")
    for n in leg_a_drag["notes"] + leg_b_drag["notes"]:
        if n not in notes:
            notes.append(n)
    return {"leg_a": leg_a, "leg_b": leg_b, "funding_fee": fee, "total": total, "funding": mode, "viable": viable,
            "complete": bool(leg_a_drag["complete"] and leg_b_drag["complete"]), "notes": notes}
