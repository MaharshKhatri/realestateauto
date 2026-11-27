"""The 2026-11-19 national fast-close engine: config/state_profiles.yaml, engine/state_rules.py, the blocked-state guard
at every entry point, verify_deal, the fast-close LOI and deal velocity.

All numbers here are invented test numbers (nothing seller-side or negotiating of the operator's)."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from core import states as cs
from core.config import settings
from db.models import ContactType, InboundReply, SwarmState
from engine import contracts
from engine import offer_math as om
from engine import partner_blast as pb
from engine import quant_pricing as qp
from engine import state_rules as sr
from engine.crm import TZ
from tests.factories import add_contact, make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import operator  # noqa: F401 - pytest fixture

# -- the eight profiles -------------------------------------------------------------------------------------------
EXPECT = {      # code: (close min, close max, attorney review, review days, resale pct, assignable, double close default)
    "FL": (7, 14, False, 0, 0.06, True, False),
    "TX": (7, 14, False, 0, 0.06, True, True),
    "OH": (10, 14, False, 0, 0.06, True, False),
    "GA": (10, 14, False, 0, 0.06, True, False),
    "IN": (7, 14, False, 0, 0.06, True, False),
    "PA": (14, 21, False, 0, 0.065, False, False),
    "NJ": (25, 40, True, 3, 0.065, True, False),
    "NY": (30, 45, True, 0, 0.07, True, False),
    "NC": (14, 21, False, 0, 0.057, True, False),
}


def test_supported_and_blocked_lists_in_order():
    assert sr.supported_states() == ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS"]
    assert sr.blocked_states() == ["IL", "OK", "SC"]


@pytest.mark.parametrize("code", sorted(EXPECT))
def test_every_profile_carries_the_operators_fields_and_sources(code):
    lo, hi, ar, days, pct, assign, dc = EXPECT[code]
    p = sr.profile(code)
    assert (p.close_days_min, p.close_days_max, p.attorney_review, p.review_days) == (lo, hi, ar, days)
    assert math.isclose(p.resale_cost_pct, pct) and p.assignable is assign and p.double_close_default is dc
    assert p.code == code and p.name and p.contract_type and not p.blocked_regulatory and p.live
    assert p.compliance_notes and p.sources and all(u.startswith("https://") for u in p.sources)
    with pytest.raises(Exception):
        p.code = "ZZ"                                    # frozen


def test_contract_types_and_specific_rules():
    assert "FAR/BAR" in sr.profile("FL").contract_type and "As Is" in sr.profile("FL").contract_type
    assert "TREC" in sr.profile("TX").contract_type and sr.profile("TX").equitable_interest_disclosure
    assert "attorney" in sr.profile("GA").contract_type.lower()
    assert "title" in sr.profile("OH").contract_type.lower() and "title" in sr.profile("IN").contract_type.lower()
    assert sr.profile("PA").resale_cost_pct_max == 0.075 and sr.profile("PA").assignable is False
    assert any("Act 52" in n for n in sr.profile("PA").compliance_notes)
    assert any("equitable" in n.lower() for n in sr.profile("TX").compliance_notes)
    assert any("double close" in n.lower() for n in sr.profile("TX").compliance_notes)
    assert any("CO" in n or "certificate of occupancy" in n.lower() for n in sr.profile("NJ").verify_notes + [
        sr.profile("NJ").contract_type])
    assert sr.profile("FL").verify_notes and sr.profile("TX").verify_notes       # unconfirmed facts are written down


@pytest.mark.parametrize("code", ["IL", "OK", "SC"])
def test_blocked_states_are_blocked_everywhere(code):
    p = sr.profile(code)
    assert p.blocked_regulatory and sr.is_blocked(code) and not p.live and not p.assignable
    ok, reason = sr.check_state(code)
    assert not ok and p.name in reason and "blocked" in reason and p.blocked_reason
    with pytest.raises(ValueError):
        sr.costs_for_state(code)
    with pytest.raises(ValueError):
        qp.costs_for(code)
    with pytest.raises(ValueError):
        qp.quant_offer(arv=300000, repairs=40000, state=code)
    assert om.velocity_score({"state": code, "vacant": True, "dom": 200, "spread": 150000, "flood": 1}) == 0.0


def test_the_operators_il_ok_sc_discrepancy_is_written_down():
    assert any("DISCREPANCY" in n and "REGULATING" in n for n in sr.profile("OK").verify_notes)
    assert "225 ILCS 454" in sr.profile("IL").blocked_reason and "40-57" in sr.profile("SC").blocked_reason


def test_check_state_and_normalize():
    assert sr.check_state("FL") == (True, "") and sr.check_state("florida") == (True, "")
    assert sr.check_state("33101")[0] and not sr.check_state("60601")[0]        # an Illinois ZIP is blocked
    ok, why = sr.check_state("CA")
    assert not ok and "CA" in why and "NJ" in why
    assert sr.check_state(None)[0] is False and sr.check_state("")[0] is False
    assert sr.normalize_state("tx") == "TX" and sr.normalize_state("New Jersey") == "NJ"
    assert sr.normalize_state("77002-1234") == "TX" and sr.normalize_state("Narnia") is None
    assert sr.normalize_state(None) is None and sr.normalize_state("94103") is None
    with pytest.raises(ValueError):
        sr.profile("CA")
    with pytest.raises(ValueError):
        sr.require_state("IL")


# -- ZIP mapping ----------------------------------------------------------------------------------------------------
def test_zip_mapping_keeps_nj_ny_pa_and_adds_the_rest():
    cases = {"07102": "NJ", "08401": "NJ", "10001": "NY", "11550": "NY", "12550": "NY", "19103": "PA", "15213": "PA",
             "18101": "PA", "33101": "FL", "32202": "FL", "34102": "FL", "34990": "FL", "75201": "TX", "77002": "TX",
             "79901": "TX", "73301": "TX", "88510": "TX", "30301": "GA", "31401": "GA", "39901": "GA", "43215": "OH",
             "45202": "OH", "46204": "IN", "47708": "IN", "60601": "IL", "62701": "IL", "73102": "OK", "74103": "OK",
             "29201": "SC", "29401": "SC", "27601": "NC", "28202": "NC", "27006": "NC", "28909": "NC", "27099": "NC"}
    for z, st in cases.items():
        assert sr.state_for_zip(z) == st == cs.state_for_zip(z), z
    for z in ("34001", "00501", "94103", "02101", "", None, "ab123", "07"):
        assert sr.state_for_zip(z) is None, z
    assert sr.state_for_zip("33101-4455") == "FL"
    # the original tri-state results, unchanged
    assert [cs.state_for_zip(z) for z in ("07106", "08401", "19134", "18101", "10701", "11550", "12550")] == \
        ["NJ", "NJ", "PA", "PA", "NY", "NY", "NY"]


def test_property_state_knows_the_new_states_and_never_turns_an_unknown_one_into_jersey():
    assert cs.property_state(SimpleNamespace(state_code="FL", zip_code=None)) == "FL"
    assert cs.property_state(SimpleNamespace(state_code=None, zip_code="60601")) == "IL"
    assert cs.property_state(SimpleNamespace(state_code=None, zip_code=None)) == "NJ"
    assert cs.property_state(SimpleNamespace(state_code="CA", zip_code=None)) == "CA"
    assert cs.assignable("FL") and cs.assignable("TX") and not cs.assignable("PA") and not cs.assignable("IL")
    assert cs.NAMES["TX"] == "Texas" and cs.normalize("Georgia") == "GA"


# -- costs ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, city, county", [("NJ", None, None), ("NJ", "Newark", "Essex"),
                                                 ("PA", "Philadelphia", "Philadelphia"), ("PA", "Allentown", "Lehigh"),
                                                 ("PA", "Norristown", "Montgomery"), ("NY", "Yonkers", "Westchester"),
                                                 ("NY", None, "Nassau")])
def test_costs_for_state_is_quant_pricing_costs_for_for_nj_ny_pa(state, city, county):
    assert sr.costs_for_state(state, city=city, county=county) == qp.costs_for(state, city=city, county=county)
    assert sr.costs_for_state(state) is qp.costs_for(state) or sr.costs_for_state(state) == qp.costs_for(state)


def test_new_jersey_costs_object_is_still_the_base():
    assert sr.costs_for_state("NJ") is qp.costs() and qp.costs_for("NJ") is qp.costs()


@pytest.mark.parametrize("state", ["FL", "TX", "GA", "OH", "IN"])
def test_profile_states_resell_at_exactly_the_profile_percent(state):
    cfg = sr.costs_for_state(state)
    assert cfg["state_code"] == state and cfg["alpha_default"] == 0.70
    for arv in (150000, 325000, 800000):
        r = qp.resale_costs(arv, cfg)
        assert math.isclose(r.total, arv * 0.06, abs_tol=0.02), (state, arv, r.total)
        assert r.commission == round(arv * 0.05, 2) and r.seller_closing == round(arv * 0.005, 2)
    # nothing extra on the purchase side: the buyer closing % is the NJ default
    assert qp.transfer_tax(400000, cfg).buyer == 0.0
    assert cfg["end_buyer"]["holding_months"] == sr.profile(state).hold_months
    offer = qp.quant_offer(arv=300000, repairs=40000, state=state)
    assert offer.buyer_max > 0 and offer.resale.state == state and offer.alpha.level == "default"
    assert offer.buyer.roi >= 0.15 - 1e-3


def test_profile_state_resale_follows_the_yaml_percent(monkeypatch):
    import dataclasses
    profiles = dict(sr._profiles())
    profiles["TX"] = dataclasses.replace(profiles["TX"], resale_cost_pct=0.065)
    monkeypatch.setattr(sr, "_profiles", lambda: profiles)
    cfg = qp.costs_for("TX")
    assert math.isclose(qp.resale_costs(100000, cfg).total, 6500.0, abs_tol=0.02)


# -- verify_deal ----------------------------------------------------------------------------------------------------
BASE = {"state": "FL", "address": "1 Sample St", "city": "Tampa", "county": "Hillsborough", "zip": "33602",
        "ask": 230000, "arv": 320000, "rehab": 40000, "max_offer": 150000, "fee": 20000, "sqft": 1500, "taxes": 3200,
        "units": 1, "vacant": True, "dom": 120, "flood": 2}


def test_a_good_deal_is_accepted_with_every_number_present():
    v = sr.verify_deal(BASE)
    assert v.ok and v.reasons == []
    for k in ("buyer_max", "roi_at_offer", "profit_at_offer", "spread", "carry", "resale_costs", "offer", "fee"):
        assert k in v.numbers, k
    assert v.numbers["offer"] == 170000 and v.numbers["spread"] == 20000 and v.numbers["resale_costs"] == 19200
    assert v.numbers["roi_at_offer"] >= 0.18 and v.numbers["profit_at_offer"] >= 45000
    assert v.numbers["buyer_max"] >= v.numbers["offer"]
    assert v.to_json()["ok"] is True


def test_buyer_max_is_the_edge_of_the_18_percent_floor():
    bm = sr.verify_deal(BASE).numbers["buyer_max"]
    # the waterfall's last step is a $5,000 fee: our contract price at buyer_max - $5,000 clears, $4,000 does not
    at = sr.verify_deal({**BASE, "offer": None, "max_offer": bm - 5000, "fee": 5000})
    assert at.ok and at.numbers["roi_at_offer"] >= 0.18 and at.numbers["fee_tier"] == 5000
    over = sr.verify_deal({**BASE, "offer": None, "max_offer": bm - 4000, "fee": 5000})
    assert not over.ok and any(r.startswith("fee_below_floor") and "ROI" in r for r in over.reasons)


def _fake_econ(roi, profit=60000.0):
    # consistent economics: the floor is compared on profit / total_investment, so the fake investment follows the roi
    return qp.BuyerEconomics(purchase_price=170000, rehab=40000, rehab_contingency=4000, buyer_closing=2550,
                             taxes_held=1600, carry=2700, capital_cost=14840, resale_net=300800,
                             total_investment=profit / roi, profit=profit, roi=roi, holding_months=6)


def test_roi_17_9_rejects_and_18_0_accepts(monkeypatch):
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: _fake_econ(0.179, profit=60000.0))
    bad = sr.verify_deal(BASE)
    assert not bad.ok and any("fee_below_floor" in r and "17.9% ROI" in r for r in bad.reasons)
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: _fake_econ(0.18))
    good = sr.verify_deal(BASE)
    assert good.ok and good.numbers["roi_at_offer"] == 0.18


@pytest.mark.parametrize("arv, floor", [(150000, 20000), (199999, 20000), (200000, 25000), (299999, 25000),
                                        (300000, 35000), (499999, 35000), (500000, 45000), (900000, 45000)])
def test_profit_floor_is_scaled_by_arv_and_still_needs_18_percent_roi(monkeypatch, arv, floor):
    assert sr.profit_floor(arv) == floor
    deal = {**BASE, "arv": arv, "ask": arv, "rehab": 10000, "max_offer": 60000, "fee": 5000}
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: _fake_econ(0.30, profit=float(floor) - 1))
    low = sr.verify_deal(deal)
    assert not low.ok and any("fee_below_floor" in r and f"{floor:,.0f} profit floor" in r for r in low.reasons)
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: _fake_econ(0.30, profit=float(floor)))
    assert sr.verify_deal(deal).ok
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: _fake_econ(0.179, profit=float(floor) + 50000))
    assert not sr.verify_deal(deal).ok                                    # profit alone never clears an 18% ROI miss


def test_the_profit_tiers_are_read_from_the_yaml(monkeypatch):
    monkeypatch.setitem(sr._raw(), "deal_floors", {**sr._raw()["deal_floors"], "profit_tiers": [
        {"arv_below": 100000, "min_profit": 7000}, {"arv_below": None, "min_profit": 9000}]})
    assert (sr.profit_floor(99999), sr.profit_floor(100000), sr.profit_floor("x")) == (7000, 9000, 9000)
    monkeypatch.setitem(sr._raw(), "deal_floors", {"profit_tiers": [{"arv_below": 100000, "min_profit": 7000}]})
    assert sr.profit_floor(400000) == 35000                               # no open-ended top tier: the built-in table


def test_the_fee_floor_is_five_thousand_and_a_lower_ceiling_rejects():
    assert sr.floors()["min_spread"] == 5000 and sr.fee_ladder() == [25000, 20000, 15000, 10000, 5000]
    bad = sr.verify_deal({**BASE, "max_offer": 150000, "offer": 154999, "fee": None})
    assert not bad.ok and any(r.startswith("fee_below_floor") and "minimum" in r for r in bad.reasons)
    good = sr.verify_deal({**BASE, "max_offer": 150000, "offer": 155000, "fee": None})
    assert good.ok and good.numbers["spread"] == 5000 == good.numbers["fee_tier"]
    low_fee = sr.verify_deal({**BASE, "fee": 4999})
    assert not low_fee.ok and any(r.startswith("fee_below_floor") for r in low_fee.reasons)
    # no fee and no offer: the ladder starts at the top, and the end buyer's room decides the tier
    only_max = {k: v for k, v in BASE.items() if k != "fee"}
    dflt = sr.verify_deal(only_max)
    assert dflt.ok and dflt.numbers["fee"] == 25000 == dflt.numbers["fee_tier"] and dflt.numbers["offer"] == 175000
    # an all-in offer alone (no contract price): the buyer's price is fixed, the fee is the stated ceiling
    alone = sr.verify_deal({**{k: v for k, v in BASE.items() if k not in ("max_offer", "fee")}, "offer": 170000})
    assert alone.ok and alone.numbers["spread"] == 25000 and alone.numbers["contract_price"] == 145000


@pytest.mark.parametrize("state, zip_code", [("IL", "60601"), ("OK", "73102"), ("SC", "29201"), (None, "60601"),
                                              ("IL", None)])
def test_blocked_states_reject(state, zip_code):
    v = sr.verify_deal({**BASE, "state": state, "zip": zip_code, "county": None, "city": None})
    assert not v.ok and any("blocked" in r for r in v.reasons)
    assert "roi_at_offer" not in v.numbers                      # never priced


def test_unsupported_missing_and_mismatched_states_reject():
    assert any("CA" in r for r in sr.verify_deal({**BASE, "state": "CA", "zip": None}).reasons)
    assert any("no state" in r for r in sr.verify_deal({**BASE, "state": None, "zip": None}).reasons)
    mismatch = sr.verify_deal({**BASE, "state": "FL", "zip": "75201"})
    assert not mismatch.ok and any("disagree" in r for r in mismatch.reasons)
    assert sr.verify_deal({**BASE, "state": None, "zip": "33602"}).ok                   # the ZIP names the state


def test_input_guards():
    assert any("ask" in r for r in sr.verify_deal({**BASE, "ask": None}).reasons)
    assert any("ask" in r for r in sr.verify_deal({**BASE, "ask": 0}).reasons)
    assert any("arv" in r for r in sr.verify_deal({**BASE, "arv": 0}).reasons)
    assert any("arv" in r for r in sr.verify_deal({**BASE, "arv": -5}).reasons)
    assert any("rehab" in r for r in sr.verify_deal({**BASE, "rehab": -1}).reasons)
    assert any("rehab" in r for r in sr.verify_deal({**BASE, "rehab": None}).reasons)
    assert any("no offer" in r for r in sr.verify_deal({k: v for k, v in BASE.items() if k != "max_offer"} | {"fee": 20000}).reasons)
    for key in ("arv", "rehab", "ask", "max_offer", "taxes", "fee", "contract_price"):
        for bad in (float("nan"), float("inf"), "abc"):
            v = sr.verify_deal({**BASE, key: bad})
            assert not v.ok and any(key in r for r in v.reasons), (key, bad)
    assert any("flood" in r for r in sr.verify_deal({**BASE, "flood": 11}).reasons)
    assert any("flood" in r for r in sr.verify_deal({**BASE, "flood": 0}).reasons)
    assert sr.verify_deal({**BASE, "flood": None}).ok


def test_arv_above_1_6_ask_needs_comps(monkeypatch):
    # with the cash-spec switch off (the pre-2026-11-19 rule) a thin ARV claim is a hard reject
    monkeypatch.setitem(sr._raw()["deal_floors"], "thin_arv_as_cash_spec", False)
    deal = {**BASE, "ask": 150000, "arv": 320000}
    assert any("1.6" in r for r in sr.verify_deal(deal).reasons)
    assert not any("1.6" in r for r in sr.verify_deal({**deal, "comps": 3}).reasons)
    assert not any("1.6" in r for r in sr.verify_deal({**deal, "comps": [1, 2, 3, 4]}).reasons)
    assert any("1.6" in r for r in sr.verify_deal({**deal, "comps": 2}).reasons)


def test_verify_deal_is_pure_and_deterministic_and_works_in_every_supported_state():
    a, b = sr.verify_deal(dict(BASE)), sr.verify_deal(dict(BASE))
    assert a.numbers == b.numbers and a.reasons == b.reasons
    before = dict(BASE)
    sr.verify_deal(BASE)
    assert BASE == before
    zips = {"NJ": "07102", "NY": "10701", "PA": "18101", "FL": "33602", "TX": "77002", "GA": "30301", "OH": "43215",
            "IN": "46204"}
    for st, z in zips.items():
        v = sr.verify_deal({**BASE, "state": st, "zip": z, "city": None, "county": None})
        assert v.numbers.get("buyer_max", 0) > 0 and v.numbers["resale_costs"] > 0, st
    # NJ resale uses the exact Realty Transfer Fee table, not the nominal percent
    nj = sr.verify_deal({**BASE, "state": "NJ", "zip": "07102", "city": None, "county": None})
    assert nj.numbers["resale_costs"] == qp.resale_costs(320000).total


# -- velocity ---------------------------------------------------------------------------------------------------------
def test_velocity_score_orders_fast_vacant_fat_stale_dry_deals_first():
    fl = om.velocity_score({"state": "FL", "vacant": True, "dom": 150, "spread": 90000, "flood": 2})
    nj = om.velocity_score({"state": "NJ", "vacant": False, "dom": 150, "spread": 90000, "flood": 2})
    assert fl > nj and 0 <= nj < fl <= 100
    # FL vacant 7-day high-DOM beats NJ 30-day with an EQUAL spread (the operator's case)
    assert om.velocity_score({"state": "FL", "vacant": True, "dom": 160, "spread": 70000}) > \
        om.velocity_score({"state": "NJ", "vacant": True, "dom": 160, "spread": 70000})
    s = lambda **k: om.velocity_score({"state": "FL", **k})                       # noqa: E731
    assert s(vacant=True) > s(vacant=False) and s(spread=120000) > s(spread=50000) > s(spread=30000) - 0.01
    assert s(dom=180) > s(dom=30) > s(dom=None) - 0.01 and s(flood=1) == s(flood=3) > s(flood=None) > s(flood=8)
    assert s(flood=None) == s(flood=99) and s(flood=2) > s(flood=7)
    assert om.velocity_score({"state": "FL"}) == om.velocity_score(SimpleNamespace(state="FL"))
    speed = {c: om.velocity_score({"state": c}) for c in ("FL", "TX", "IN", "OH", "GA", "PA", "NJ", "NY")}
    assert speed["FL"] == speed["TX"] == speed["IN"] > speed["OH"] == speed["GA"] > speed["PA"] > speed["NJ"] > speed["NY"]
    assert om.velocity_score({"state": "IL", "vacant": True}) == 0 and om.velocity_score({}) == 0
    assert om.velocity_score({"state": "FL", "spread": float("nan"), "dom": "x"}) == s()       # junk facts score zero points


def test_velocity_rank_is_stable_never_drops_and_reorders_by_score():
    nj = [{"id": i, "state": "NJ", "dom": 60, "spread": 70000} for i in range(5)]
    assert [d["id"] for d in pb.velocity_rank(nj)] == [0, 1, 2, 3, 4]               # equal facts: input order
    fast = {"id": "fl", "state": "FL", "vacant": True, "dom": 160, "spread": 70000}
    mixed = nj[:2] + [fast] + nj[2:]
    ranked = pb.velocity_rank(mixed)
    assert [d["id"] for d in ranked] == ["fl", 0, 1, 2, 3, 4] and len(ranked) == len(mixed)
    blocked = {"id": "il", "state": "IL", "vacant": True, "dom": 200, "spread": 150000}
    ranked = pb.velocity_rank([blocked, *nj[:2]])
    assert [d["id"] for d in ranked] == [0, 1, "il"] and len(ranked) == 3         # re-orders only: gating is elsewhere
    assert pb.velocity_rank([]) == [] and pb.velocity_rank(iter(nj[:1])) == nj[:1]
    # facts_of callable
    assert pb.velocity_rank([("a", nj[0]), ("b", fast)], lambda t: t[1])[0][0] == "b"


def test_velocity_rank_can_be_switched_off(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "velocity_rank": False})
    fast = {"id": "fl", "state": "FL", "vacant": True, "dom": 160, "spread": 70000}
    slow = {"id": "nj", "state": "NJ"}
    assert [d["id"] for d in pb.velocity_rank([slow, fast])] == ["nj", "fl"]


SAT = datetime(2026, 11, 14, 9, 0)
SAT_ET = SAT.replace(tzinfo=TZ)
MON = {"county": "Monmouth", "municipality": "ASBURY PARK CITY", "mun_code": "1304", "city": "Asbury Park",
       "zip_code": "07712", "lat": 40.22, "lon": -74.01}


def _warm(db, n, **kw):
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=520000, **{**MON, "lat": 40.22 + n / 1000}, **kw)
    lead.offer_amount = 455000
    add_contact(db, lead, contact_type=ContactType.LISTING_AGENT, name=f"Agent {n}", phone=None,
                email=f"agent{n}@warm{n}.example")
    return lead


def _replies(db, leads):
    for i, ld in enumerate(leads):
        db.add(InboundReply(message_id=f"<w{ld.id}@x>", lead_id=ld.id, from_email=f"agent{i}@warm{i}.example",
                            status="dismissed", intents_json=["POF_REQUEST"],
                            created_at=SAT - timedelta(hours=len(leads) - i)))     # the later lead is the newer reply


def _auto_world(db, monkeypatch, *, velocity: bool):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "enabled": True, "pof_priority": False,
                                                     "max_per_day": 1, "velocity_rank": velocity})
    monkeypatch.setattr(om, "firm_offer", lambda lead, session=None, **k: om.FirmOffer(tier="ask_first", final=470000,
                                                                                      ask=520000))
    plain, vacant = _warm(db, 1), _warm(db, 2, vacant=True)
    # the vacant house's reply is OLDER than the plain house's: recency alone would pick the plain one
    _replies(db, [vacant, plain])
    db.commit()
    return plain, vacant


def test_velocity_lifts_the_vacant_house_in_the_days_blast_queue(live, monkeypatch):
    plain, vacant = _auto_world(live, monkeypatch, velocity=True)
    out = pb.auto_run(live, SAT_ET)
    live.commit()
    done = live.get(SwarmState, pb.AUTO_KEY).value_json["leads"]
    assert out["auto_blasts"] == 1 and list(done) == [str(vacant.id)]


def test_without_velocity_the_newest_reply_goes_first(live, monkeypatch):
    plain, vacant = _auto_world(live, monkeypatch, velocity=False)
    out = pb.auto_run(live, SAT_ET)
    live.commit()
    done = live.get(SwarmState, pb.AUTO_KEY).value_json["leads"]
    assert out["auto_blasts"] == 1 and list(done) == [str(plain.id)]


def test_velocity_never_admits_a_blocked_state_deal(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "enabled": True, "pof_priority": False,
                                                     "max_per_day": 5, "velocity_rank": True})
    monkeypatch.setattr(om, "firm_offer", lambda lead, session=None, **k: om.FirmOffer(tier="ask_first", final=470000,
                                                                                      ask=520000))
    il = make_lead(db, sheriff_days=None, stale_listing=True, list_price=520000, vacant=True, county="Cook",
                   municipality="CHICAGO", mun_code=None, city="Chicago", zip_code="60601", state_code="IL", lat=41.88)
    il.offer_amount = 455000
    add_contact(db, il, contact_type=ContactType.LISTING_AGENT, name="Ila Agent", phone=None, email="ila@chi.example")
    _replies(db, [il])
    db.commit()
    assert pb.auto_spec(il, "accepted") is None
    out = pb.auto_run(db, SAT_ET)
    assert out["auto_blasts"] == 0 and out["auto_queued"] == 0


def test_pick_refuses_blocked_and_unknown_states(live):
    assert pb.pick(live, "Cook", 10, state="IL") == [] and pb.pick(live, "Tulsa", 10, state="OK") == []
    assert pb.pick(live, "Lexington", 10, state="SC") == [] and pb.pick(live, "Orange", 10, state="CA") == []


def test_firm_offer_refuses_a_blocked_state_lead(db):
    il = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Cook", municipality="CHICAGO",
                   mun_code=None, city="Chicago", zip_code="60601", state_code="IL")
    f = om.firm_offer(il, db)
    assert f.tier == "skip" and not f.priced and any("Illinois is blocked" in r for r in f.reasons)
    # a lead whose ZIP is in Oklahoma and which carries no state code is refused too
    ok = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Tulsa", municipality="TULSA",
                   mun_code=None, city="Tulsa", zip_code="74103", state_code=None)
    assert om.firm_offer(ok, db).tier == "skip"
    nj = make_lead(db, sheriff_days=None, stale_listing=True, list_price=380000)
    assert not any("blocked" in r for r in om.firm_offer(nj, db).reasons)


# -- contracts ------------------------------------------------------------------------------------------------------
def _text(doc) -> str:
    out = []
    for _kind, val in doc.blocks:
        if isinstance(val, list):
            out += [" ".join(map(str, x)) if isinstance(x, list) else str(x) for x in val]
        else:
            out.append(str(val))
    return "\n".join(out)


def _with_agent(db, lead):
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="8135550100", email="pat@broker.test",
                company="Bay Realty")
    return lead


FLORIDA = {"county": "Hillsborough", "municipality": "TAMPA", "city": "Tampa", "zip_code": "33602", "mun_code": None,
           "state_code": "FL", "property_class": None, "assessed_total": None}


@pytest.mark.parametrize("state, zip_code, city", [("FL", "33602", "Tampa"), ("TX", "77002", "Houston"),
                                                    ("OH", "43215", "Columbus"), ("IN", "46204", "Indianapolis")])
def test_fast_close_lois_have_no_attorney_review_a_refundable_inspection_and_principal_wording(db, operator, state,
                                                                                               zip_code, city):
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Test",
                                     municipality=city.upper(), city=city, zip_code=zip_code, mun_code=None,
                                     state_code=state, property_class=None, assessed_total=None))
    prof = sr.profile(state)
    text = _text(contracts.build_loi(lead, 180000, date(2026, 11, 19)))
    low = text.lower()
    assert "attorney review" not in low and "attorney-review" not in low and "study by attorney" not in low
    assert f"{prof.inspection_days} days from the effective date" in text and "full refund of the deposit" in text
    assert 7 <= prof.inspection_days <= 10
    assert prof.contract_type in text
    assert f"Within {prof.close_days_min}-{prof.close_days_max} days" in text or "Within" in text
    assert "(or designated purchasing entity, \"Buyer\")" in text and "Principal" in text
    assert "and/or assigns" not in text and "Block" not in text and f", {state} {zip_code}" in text
    assert ("Texas disclosure" in text and "equitable interest" in text) == (state == "TX")
    assert ("Ohio disclosure" in text and "signed written wholesaler disclosure" in text) == (state == "OH")
    assert ("Indiana disclosure" in text and "not from a licensed real estate broker" in text) == (state == "IN")
    # the PSA draft and rider are NJ forms: the gate says so
    assert not contracts.contract_gate(lead, "psa", 180000).allowed


def test_fast_close_loi_fits_one_page(db, operator, tmp_path):
    pypdf = pytest.importorskip("pypdf")
    for state, zip_code in (("TX", "77002"), ("OH", "43215"), ("IN", "46204")):
        lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Harris",
                                         municipality="HOUSTON", city="Houston", zip_code=zip_code, mun_code=None,
                                         state_code=state, property_class=None, assessed_total=None))
        out = tmp_path / f"{state}.pdf"
        contracts.to_pdf(contracts.build_loi(lead, 180000, date(2026, 11, 19)), out)
        assert len(pypdf.PdfReader(str(out)).pages) == 1, state


def test_nj_ny_pa_lois_are_unchanged(db, operator):
    nj = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=380000))
    assert "three-business-day attorney-review period" in _text(contracts.build_loi(nj, 300000, date(2026, 11, 19)))
    pa = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Philadelphia",
                                   municipality="PHILADELPHIA", city="Philadelphia", zip_code="19134", mun_code=None,
                                   state_code="PA", property_class=None, assessed_total=None))
    assert "not assigned or sold to anyone for a fee" in _text(contracts.build_loi(pa, 200000, date(2026, 11, 19)))
    ny = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=520000, county="Westchester",
                                   municipality="YONKERS", city="Yonkers", zip_code="10701", mun_code=None,
                                   state_code="NY", property_class=None, assessed_total=None))
    assert "drafted by the Seller's attorney" in _text(contracts.build_loi(ny, 410000, date(2026, 11, 19)))


@pytest.mark.parametrize("state, zip_code", [("IL", "60601"), ("OK", "73102"), ("SC", "29201")])
def test_contracts_refuse_blocked_states_with_a_value_error(db, operator, state, zip_code):
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county="Test",
                                     municipality="TESTVILLE", city="Testville", zip_code=zip_code, mun_code=None,
                                     state_code=state, property_class=None, assessed_total=None))
    name = sr.profile(state).name
    for build in (lambda: contracts.build_loi(lead, 180000), lambda: contracts.build_psa(lead, 180000),
                  lambda: contracts.build_assignment(lead, None, 190000), lambda: contracts.build_jv(lead),
                  lambda: contracts.generate(db, lead, "loi", price=180000),
                  lambda: contracts.generate(db, lead, "psa", price=180000)):
        with pytest.raises(ValueError, match=f"{name} is blocked"):
            build()
    with pytest.raises(contracts.ContractBlocked):                      # callers that catch ContractBlocked still do
        contracts.generate(db, lead, "loi", price=180000)
    gate = contracts.contract_gate(lead, "loi", 180000)
    assert not gate.allowed and "blocked" in gate.reasons[0]
    done, blocked = contracts.generate_package(db, lead)
    assert not done and set(blocked) == set(contracts.DOC_TYPES)


def test_core_states_words_for_the_new_states():
    for st in ("FL", "TX", "GA", "OH", "IN"):
        terms = cs.follow_terms(st)
        assert terms and all("attorney review" not in t.lower() for t in terms)
        assert any("inspection period" in t and "refunded" in t for t in terms)
        line = cs.contract_terms_line(st)
        assert sr.profile(st).contract_type in line and "no attorney-review period" in line
        assert cs.agent_rules_words(st) == f"{cs.NAMES[st]} rules"
    assert any("Texas disclosure" in t for t in cs.follow_terms("TX"))
    assert not any("Texas disclosure" in t for t in cs.follow_terms("FL"))
    assert cs.follow_terms("IL") == () and cs.follow_terms("NJ") == ()
    assert cs.contract_terms_line("NJ").startswith("The agreement of sale includes a 3-business-day attorney review")


# -- state resolution: an unreadable state is never New Jersey (2026-11-19 review) ------------------------------------
@pytest.mark.parametrize("raw", ["Ill.", "ILL", "Okla", "S.C.", "Penn", "CA", "illinois nowhere"])
@pytest.mark.parametrize("zip_code", [None, "", "07102", "33602"])
def test_an_explicit_unrecognised_state_code_is_never_turned_into_new_jersey(raw, zip_code):
    st = cs.property_state(SimpleNamespace(state_code=raw, zip_code=zip_code))
    assert st != "NJ" and st == raw.upper()
    assert sr.check_state(st)[0] is False


def test_only_a_blank_state_code_falls_back_to_the_zip_then_to_jersey():
    assert cs.property_state(SimpleNamespace(state_code=None, zip_code="07102")) == "NJ"
    assert cs.property_state(SimpleNamespace(state_code="  ", zip_code="60601")) == "IL"
    assert cs.property_state(SimpleNamespace(state_code="", zip_code=None)) == "NJ"
    assert cs.property_state(SimpleNamespace(state_code="", zip_code="94103")) == "NJ"      # blank state, unknown ZIP: legacy NJ
    assert cs.property_state(SimpleNamespace(state_code="illinois ", zip_code="07102")) == "IL"
    assert cs.property_state(SimpleNamespace(state_code="il", zip_code="07102")) == "IL"


def test_a_zip_is_exactly_five_digits_so_a_jersey_zip_that_lost_its_zero_is_not_texas():
    for z in ("7501", "7601", "7302", "7401", "750", "75", 7501, "123456", "7501x", "1234 Main St"):
        assert cs.state_for_zip(z) is None and sr.state_for_zip(z) is None, z
        assert sr.normalize_state(z) is None, z
    assert cs.state_for_zip("07501") == "NJ" and cs.state_for_zip("07501-1234") == "NJ" and cs.state_for_zip("075011234") == "NJ"
    assert cs.state_for_zip("33101-4455") == "FL" and sr.normalize_state("77002-1234") == "TX"
    assert cs.property_state(SimpleNamespace(state_code=None, zip_code="7501")) == "NJ"      # legacy fallback, not TX


def test_costs_for_never_prices_an_unreadable_state_as_new_jersey():
    for bad in ("CA", "ZZ", "Ill.", "Okla.", "94103", "Narnia"):
        with pytest.raises(ValueError):
            qp.costs_for(bad)
    for blocked in ("IL", "il", "Illinois", "60601"):
        with pytest.raises(ValueError, match="Illinois is blocked"):
            qp.costs_for(blocked)
    assert qp.costs_for(None) is not None and qp.costs_for("") is not None and qp.costs_for("nj") is not None
    assert qp.costs_for("33101")["end_buyer"]["holding_months"] == sr.profile("FL").hold_months      # a ZIP names its state


def test_verify_deal_refuses_a_state_text_it_cannot_read_even_with_a_good_zip():
    for raw in ("Ill.", "Okla.", "S.C.", "CA"):
        v = sr.verify_deal({**BASE, "state": raw, "zip": "33602"})
        assert not v.ok and any(raw in r for r in v.reasons), raw
        assert "roi_at_offer" not in v.numbers


def test_verify_deal_rejects_a_bad_or_non_positive_contract_price():
    base = {k: v for k, v in BASE.items() if k not in ("max_offer", "offer", "fee")}
    for bad in ("abc", float("nan")):
        v = sr.verify_deal({**base, "contract_price": bad, "fee": 20000})
        assert not v.ok and any("contract_price is not" in r for r in v.reasons), bad
    for amount in (0, -5000):
        for key in ("contract_price", "max_offer"):
            v = sr.verify_deal({**base, key: amount})
            assert not v.ok and any("must be above zero" in r for r in v.reasons), (key, amount)
    assert sr.verify_deal({**base, "contract_price": 150000, "fee": 20000}).ok


def test_the_roi_floor_is_compared_on_the_unrounded_ratio(monkeypatch):
    # profit / investment = 17.996% rounds to 0.18 (4 decimals) but is under the floor
    econ = qp.BuyerEconomics(purchase_price=170000, rehab=40000, rehab_contingency=4000, buyer_closing=2550,
                             taxes_held=1600, carry=2700, capital_cost=14840, resale_net=300800,
                             total_investment=300000.0, profit=53988.0, roi=0.18, holding_months=6)
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: econ)
    v = sr.verify_deal(BASE)
    assert not v.ok and any("17.996%" in r for r in v.reasons)
    assert v.numbers["roi_at_offer"] == 0.18                                 # display figure stays rounded
    monkeypatch.setattr(qp, "buyer_economics", lambda *a, **k: qp.BuyerEconomics(
        **{**econ.__dict__, "profit": 54000.0}))
    assert sr.verify_deal(BASE).ok


# -- profile loading: one bad YAML edit cannot unblock a state or take down NJ pricing --------------------------------
@pytest.fixture
def yaml_data(monkeypatch):
    def apply(data):
        monkeypatch.setattr(sr, "_raw", lambda: data)
        sr._profiles.cache_clear()
    yield apply
    monkeypatch.undo()
    sr._profiles.cache_clear()


def _states_yaml():
    import copy
    return copy.deepcopy(sr._raw())


def test_a_malformed_profile_takes_safe_defaults_and_never_breaks_other_states(yaml_data):
    data = _states_yaml()
    del data["states"]["FL"]["name"]
    data["states"]["TX"]["resale_cost_pct"] = "6%"
    data["states"]["OH"]["resale_cost_pct"] = 6                      # a percent typed as a fraction
    data["states"]["IN"]["close_days"] = "fast"
    data["states"]["GA"]["resale_cost_pct"] = -0.01
    data["states"]["NY"] = "not a mapping"
    yaml_data(data)
    assert sr.check_state("NJ") == (True, "") and sr.profile("NJ").resale_cost_pct == 0.065
    assert sr.profile("FL").name == "Florida"
    for code in ("TX", "OH", "GA"):
        assert 0 < sr.profile(code).resale_cost_pct < 0.2 and sr.profile(code).resale_cost_pct == 0.06, code
        assert any("resale_cost_pct" in n for n in sr.profile(code).verify_notes), code
    assert (sr.profile("IN").close_days_min, sr.profile("IN").close_days_max) == (0, 0)
    assert sr.profile("NY").resale_cost_pct == 0.07 and sr.check_state("NY")[0]
    assert qp.costs_for("NJ") and qp.costs_for("TX")                 # pricing keeps working
    assert math.isclose(qp.resale_costs(100000, qp.costs_for("TX")).total, 6000.0, abs_tol=0.02)


def test_the_blocked_states_stay_blocked_whatever_the_yaml_says(yaml_data):
    data = _states_yaml()
    for code in ("IL", "OK", "SC"):
        data["states"][code].pop("blocked_regulatory", None)
    yaml_data(data)
    for code in ("IL", "OK", "SC"):
        ok, why = sr.check_state(code)
        assert not ok and "blocked" in why and sr.is_blocked(code) and code in sr.blocked_states()
        with pytest.raises(ValueError):
            qp.costs_for(code)
    del data["states"]["IL"]                                          # removed entirely: still blocked
    data["states"]["OK"]["blocked_regulatory"] = False                # explicitly unblocked: still blocked
    yaml_data(data)
    assert not sr.check_state("IL")[0] and not sr.check_state("OK")[0] and not sr.check_state("60601")[0]
    assert "IL" not in sr.supported_states() and "OK" not in sr.supported_states()
    assert sr.check_state("NJ")[0] and sr.verify_deal({**BASE, "state": "IL", "zip": "60601"}).ok is False


def test_an_unreadable_or_empty_yaml_fails_closed_for_the_new_states_and_open_for_jersey(monkeypatch):
    monkeypatch.setattr(sr, "_raw", lambda: {})
    sr._profiles.cache_clear()
    try:
        assert sr.check_state("NJ")[0] and sr.check_state("PA")[0] and sr.check_state("NY")[0]
        assert not sr.check_state("FL")[0] and not sr.check_state("IL")[0]
    finally:
        monkeypatch.undo()
        sr._profiles.cache_clear()


# -- required seller disclosures and the assignment gate --------------------------------------------------------------
def _lead_in(db, state, zip_code, city, county="Test"):
    return _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, county=county,
                                     municipality=city.upper(), city=city, zip_code=zip_code, mun_code=None,
                                     state_code=state, property_class=None, assessed_total=None))


def test_ohio_and_indiana_offers_carry_their_disclosure_and_the_email_terms_do_too():
    oh, ind = cs.follow_terms("OH"), cs.follow_terms("IN")
    assert any("Ohio disclosure" in t and "signed written wholesaler disclosure" in t for t in oh)
    assert any("Indiana disclosure" in t and "not from a licensed real estate broker" in t for t in ind)
    assert "Ohio disclosure" in cs.contract_terms_line("OH") and "Indiana disclosure" in cs.contract_terms_line("IN")
    assert not any("disclosure:" in t for t in cs.follow_terms("FL"))
    # no price, no street, no negotiating number in the profile text; plain words that survive the seller e-mail guard
    from engine import human_copy as hc
    for st in ("OH", "IN", "TX"):
        line = sr.disclosure_line(st)
        assert line and "$" not in line and "—" not in line
    for st in ("OH", "IN"):
        assert hc.seller_guard(sr.disclosure_line(st)) == sr.disclosure_line(st)


def test_georgia_offers_are_refused_until_an_attorney_supplies_the_disclosure(db, operator):
    lead = _lead_in(db, "GA", "30301", "Atlanta")
    assert sr.check_state("GA") == (True, "")                          # scouting and pricing continue
    assert sr.profile("GA").loi_disclosure_verify and sr.disclosure_line("GA") == ""
    ok, why = sr.check_disclosure("GA")
    assert not ok and "Georgia attorney" in why
    for doc_type in contracts.DOC_TYPES:
        gate = contracts.contract_gate(lead, doc_type, 180000)
        assert not gate.allowed and "Georgia attorney" in gate.reasons[0], doc_type
    for build in (lambda: contracts.build_loi(lead, 180000), lambda: contracts.build_jv(lead),
                  lambda: contracts.generate(db, lead, "loi", price=180000)):
        with pytest.raises(ValueError, match="Georgia attorney"):
            build()
    for st in ("FL", "TX", "OH", "IN", "NJ", "NY", "PA"):
        assert sr.check_disclosure(st) == (True, ""), st


def test_pennsylvania_is_never_assigned_and_texas_double_closes(db, operator):
    from core.states import assignable
    for state, zip_code, city, words in (("PA", "19134", "Philadelphia", "joint-venture"),
                                          ("TX", "77002", "Houston", "double close")):
        lead = _lead_in(db, state, zip_code, city)
        lead.contract_date = date.today()
        db.flush()
        gate = contracts.contract_gate(lead, "assignment", None)
        assert not gate.allowed and words in gate.reasons[0], state
        with pytest.raises(contracts.StateBlocked, match=words):
            contracts.build_assignment(lead, None, 190000)
        with pytest.raises(contracts.ContractBlocked):
            contracts.generate(db, lead, "assignment", price=190000)
    assert not assignable("PA") and assignable("TX")                    # TX stays assignable in general; the profile prefers a double close
    assert sr.profile("TX").double_close_default


def test_assignment_stays_open_where_the_profile_allows_it(db, operator):
    for state, zip_code, city in (("NJ", "07102", "Newark"), ("FL", "33602", "Tampa"), ("NY", "10701", "Yonkers"),
                                  ("OH", "43215", "Columbus")):
        lead = _lead_in(db, state, zip_code, city)
        lead.contract_date = date.today()
        db.flush()
        gate = contracts.contract_gate(lead, "assignment", None)
        assert gate.allowed, (state, gate.reasons)
        assert contracts.assignment_refusal(state) is None
    # 2026-11-19: a JV / deal-sheet document that markets a fee is refused where assignment is (PA); the direct-purchase JV
    # route is generate_partner_buyout_agreement_pdf, which refuses PA itself
    jv = contracts.contract_gate(_lead_in(db, "PA", "19134", "Philadelphia"), "jv", None)
    assert not jv.allowed and "never assigned" in " ".join(jv.reasons)
