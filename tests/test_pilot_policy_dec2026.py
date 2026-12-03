"""The Dec 2026 funded sprint policy (config/pilot_policy.yaml): the loader and the 2026 deed costs / double close in
engine/quant_pricing.py, and the earnest money, the seller screen and the dual-exit price in engine/offer_math.py.

Every house number here is an invented test number; the only real figures are the statutory deed costs the policy file
itself carries (checked on its cited sources). No test touches the network, the database or the real state/ folder."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
import yaml

from engine import offer_math as om
from engine import quant_pricing as qp
from engine import send_state_gate as sg
from engine import state_rules as sr
from tests.test_pii_and_spread_guard import OFFER_WORDS, ladder_line, live_figures_in, live_names_in, live_streets_in

ROOT = Path(__file__).resolve().parent.parent
POLICY = ROOT / "config" / "pilot_policy.yaml"
PROFILES = ROOT / "config" / "state_profiles.yaml"
NAME = "dec_2026_funded_sprint"
FMR = {"0": 900, "1": 1000, "2": 1200, "3": 1500, "4": 1800}
BASE = dict(arv=150000, rehab=30000, ask=100000, state="OH", county="Hamilton", units=1, beds=3, fmr_rents=FMR,
            annual_taxes=2400)


@pytest.fixture(autouse=True)
def _scratch_parcel_list(tmp_path, monkeypatch):
    """No test reads the operator's real never-pursue list (state/blocked_parcels.json)."""
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "no_blocked_parcels.json"))


def scratch_policy(tmp_path, monkeypatch, edit=None, *, selector: str | None = None) -> Path:
    """Point the loader at scratch copies of the policy (after `edit`) and of the state profiles."""
    data = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    if edit:
        edit(data)
    policy = tmp_path / "pilot_policy.yaml"
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    profiles = tmp_path / "state_profiles.yaml"
    profiles.write_text(PROFILES.read_text(encoding="utf-8") if selector is None else selector, encoding="utf-8")
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", policy)
    monkeypatch.setattr(qp, "PILOT_SELECTOR_FILE", profiles)
    return policy


def policy_off(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", tmp_path / "missing_pilot_policy.yaml")
    assert qp.pilot_policy() == {}


# -- the policy file and its switch ------------------------------------------------------------------------------------------------
def test_the_policy_loads_whole_and_is_named_by_the_state_profiles_line():
    pol = qp.pilot_policy()
    assert pol["name"] == NAME and qp.pilot_policy_problems() == []
    assert pol["capital"] == 1500 and pol["reach_min"] == 0.70
    assert pol["emd"] == {"small": 500, "large": 1000, "break_price": 150000, "due_business_days": 3,
                          "refundable_inspection_business_days": 10, "kill_switch_business_day": 8,
                          "wired_to": "named title company"}
    assert (pol["fees"]["floor"], pol["fees"]["target_low"], pol["fees"]["target_high"]) == (2500, 3500, 8000)
    assert pol["close_days"] == {"min": 14, "max": 21}
    assert pol["velocity"] == {"dom_free_yoy": 0.10, "dom_slope": 0.10, "dom_cap": 0.04, "reduced_free_pts": 5,
                               "reduced_slope": 0.002, "reduced_cap": 0.02, "total_cap": 0.05}
    assert pol["flood"] == {"flip_arv_haircut": 0.05, "rental_insurance_per_year": 1500}
    assert {k: pol["rental"][k] for k in ("cap_rate", "arv_ceiling", "opex_share", "vacancy", "per_unit_reserve")} == \
        {"cap_rate": 0.09, "arv_ceiling": 0.78, "opex_share": 0.47, "vacancy": 0.08, "per_unit_reserve": 3000}
    assert pol["funding"] == {"closed_title_fee_pct": 0.0, "fallback_fee_pct": 0.015,
                              "source": "operator-confirmed 2026-12-02, not independently verified"}
    assert pol["budgets"] == {"apify_usd_month": 4.50, "hunter_searches_month": 45, "serper_queries_month": 300,
                              "rentcast_calls_month": 45}
    assert pol["queue"] == {"target_depth": 40, "max_new_per_refill": 15}
    pacing = pol["pacing"]
    assert (pacing["pool1"], pacing["pool4"], pacing["primary"]) == (18, 18, "reserved")
    assert pacing["pool2"] == pacing["pool3"] == {"reply_only_until_bounce_below": 0.02, "then": 12, "ramp_to": 18}
    assert pacing["pool5_plus_ramp"] == [3, 5, 10, 15, 20, 30] and pacing["pool5_plus_ramp_days"] == 14
    assert pol["blocked_parcels_file"] == "state/blocked_parcels.json"
    assert set(pol["blocks"]["owner_kinds"]) == set(om.PILOT_BLOCK_OWNER_KINDS)
    assert set(pol["closing"]) == {"OH", "IN", "MI", "TX", "NJ"}


def test_the_built_in_copies_are_the_shipped_values():
    """pilot_knob falls back on PILOT_KNOBS while no policy is active: those copies must be what the file says today."""
    raw = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    for key, (value, low, high, required) in qp.PILOT_KNOBS.items():
        got = qp._dig(raw, key)
        assert got is not None or not required, key
        if got is not None:
            assert got == value and low <= value <= high, key
    rental = yaml.safe_load((ROOT / "config" / "rental_yield.yaml").read_text(encoding="utf-8"))
    # the rental head's shared assumptions are the operator's rental_yield.yaml values (vacancy differs on purpose)
    assert qp.PILOT_KNOBS["rental.cap_rate"][0] == rental["cap_rate"]["value"]
    assert qp.PILOT_KNOBS["rental.arv_ceiling"][0] == rental["arv_factor"]["value"]
    assert qp.PILOT_KNOBS["rental.opex_share"][0] == rental["opex_ratio"]["value"]
    assert qp.PILOT_KNOBS["rental.per_unit_reserve"][0] == rental["compliance_buffer_per_unit"]["value"]
    assert qp.PILOT_KNOBS["rental.unit_beds_when_unknown"][0] == rental["assumed_unit_beds"]["value"]
    assert rental["opex_includes_taxes"]["value"] is False


def test_the_market_zips_are_the_sniper_targets_for_each_city():
    pol = qp.pilot_policy()
    targets = yaml.safe_load((ROOT / "config" / "sniper_targets.yaml").read_text(encoding="utf-8"))["targets"]
    expect = {"cincinnati": ("OH", "Hamilton", "39061", "45"), "columbus": ("OH", "Franklin", "39049", "43"),
              "indianapolis": ("IN", "Marion", "18097", "46")}
    assert set(pol["markets"]) == set(expect)
    for key, (state, county, fips, prefix) in expect.items():
        m = pol["markets"][key]
        assert (m["state"], m["county"], m["fips"]) == (state, county, fips)
        sniper = {z for t in targets if t["label"].lower().startswith(key) for z in t["zips"]}
        assert m["zips"] and set(m["zips"]) <= sniper and all(z.startswith(prefix) for z in m["zips"]), key
        assert len(m["zips"]) == len(set(m["zips"]))
        assert m["price"] == {"min": 60000, "max": 230000} and m["min_dom"] == 45 and m["units"] == {"min": 1, "max": 4}


def test_state_profiles_keeps_loading_for_the_send_gate_and_state_rules():
    text = PROFILES.read_text(encoding="utf-8")
    assert [ln for ln in text.splitlines() if ln.startswith("pilot_policy:")] == \
        [ln for ln in text.splitlines() if "pilot_policy" in ln.split("#")[0]]
    assert len([ln for ln in text.splitlines() if re.match(rf"^pilot_policy:\s+{NAME}\b", ln)]) == 1
    assert {"version", "pilot_policy", "deal_floors", "send_gate", "states"} <= set(yaml.safe_load(text))
    rules = sg.load_rules()
    assert rules.readable and rules.source == "config/state_profiles.yaml"
    assert {"NJ", "IL", "OK", "SC", "PA"} <= rules.blocked and {"OH", "IN", "MI", "TX"} <= set(rules.entries)
    sr.reload()
    try:
        assert sr.supported_states() == ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS"]
        assert sr.blocked_states() == ["IL", "OK", "SC"]
        assert sr._raw()["pilot_policy"] == NAME
        assert qp.costs_for("NJ") is qp.costs()                      # the NJ identity the tri-state tests pin
    finally:
        sr.reload()


def test_removing_the_state_profiles_line_switches_the_pilot_off(tmp_path, monkeypatch):
    without = "".join(ln for ln in PROFILES.read_text(encoding="utf-8").splitlines(keepends=True)
                      if not ln.startswith("pilot_policy:"))
    scratch_policy(tmp_path, monkeypatch, selector=without)
    assert qp.pilot_policy() == {}
    assert any("names no pilot_policy" in p for p in qp.pilot_policy_problems())


@pytest.mark.parametrize("edit, needle", [
    (lambda d: d.update(name="another_policy"), "another_policy"),
    (lambda d: d.pop("name"), "no name"),
    (lambda d: d["fees"].update(floor="2,500"), "fees.floor"),
    (lambda d: d["fees"].update(target_low=9000), "fees: needs floor"),
    (lambda d: d["emd"].update(small=5000), "emd.small is above"),
    (lambda d: d["rental"].pop("vacancy"), "rental.vacancy: missing"),
    (lambda d: d["velocity"].update(total_cap=0.9), "velocity.total_cap"),
    (lambda d: d["blocks"]["listing_patterns"]["reo"].append("(unclosed"), "not a valid regular expression"),
    (lambda d: d["markets"]["columbus"].update(zips=[43201]), "markets.columbus.zips"),
    (lambda d: d["markets"]["cincinnati"].update(units={"min": 1, "max": 6}), "markets.cincinnati.units"),
    (lambda d: d["closing"]["OH"].update(unit=0), "closing.OH.unit"),
    (lambda d: d["closing"]["OH"]["counties"]["hamilton"].update(fips=39061), "hamilton.fips"),
    (lambda d: d["closing"]["TX"]["owner_title_premium"].update(rate_over_base=4.94), "owner_title_premium"),
    (lambda d: d.pop("closing"), "closing: missing"),
    (lambda d: d.pop("blocked_parcels_file"), "blocked_parcels_file"),
])
def test_one_bad_value_turns_the_whole_policy_off(tmp_path, monkeypatch, edit, needle):
    scratch_policy(tmp_path, monkeypatch, edit)
    assert qp.pilot_policy() == {}
    problems = qp.pilot_policy_problems()
    assert problems and any(needle in p for p in problems), problems


def test_a_missing_or_broken_file_means_no_policy(tmp_path, monkeypatch):
    path = scratch_policy(tmp_path, monkeypatch)
    assert qp.pilot_policy()["name"] == NAME                           # the untouched scratch copy is valid
    path.write_text("name: [unclosed\n", encoding="utf-8")
    assert qp.pilot_policy() == {} and "unreadable" in qp.pilot_policy_problems()[0]
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", tmp_path / "gone.yaml")
    assert qp.pilot_policy() == {} and qp.pilot_policy_problems() == ["gone.yaml is missing"]
    scratch_policy(tmp_path, monkeypatch)
    monkeypatch.setattr(qp, "PILOT_SELECTOR_FILE", tmp_path / "no_profiles.yaml")
    assert qp.pilot_policy() == {} and qp.pilot_policy_problems() == ["no_profiles.yaml is missing"]


def test_the_loader_ignores_a_replaced_state_rules_raw(monkeypatch):
    monkeypatch.setattr(sr, "_raw", lambda: {})
    assert qp.pilot_policy()["name"] == NAME


def test_each_call_gets_its_own_copy_and_an_edit_is_read_at_once(tmp_path, monkeypatch):
    path = scratch_policy(tmp_path, monkeypatch)
    first = qp.pilot_policy()
    first["fees"]["floor"] = 1
    first["markets"].clear()
    again = qp.pilot_policy()
    assert again["fees"]["floor"] == 2500 and len(again["markets"]) == 3
    path.write_text(path.read_text(encoding="utf-8").replace("floor: 2500", "floor: 250"), encoding="utf-8")
    later = path.stat().st_mtime_ns + 5_000_000_000
    os.utime(path, ns=(later, later))
    assert qp.pilot_policy()["fees"]["floor"] == 250 and qp.pilot_knob("fees.floor") == 250


def test_pilot_knob_uses_the_shipped_values_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert qp.pilot_knob("fees.floor") == 2500 and qp.pilot_knob("rental.cap_rate") == 0.09
    assert qp.pilot_knob("funding.fallback_fee_pct") == 0.015 and qp.pilot_knob("reach_min") == 0.70
    with pytest.raises(KeyError):
        qp.pilot_knob("fees.tip")


# -- earnest money -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("price, emd", [(499.99, 500), (89000, 500), (149999, 500), (150000, 1000), (230000, 1000)])
def test_earnest_money_is_500_under_150k_and_1000_at_or_above(price, emd):
    assert om.pilot_emd(price) == emd


@pytest.mark.parametrize("price", [0, -1000, None, "a price", True, float("nan")])
def test_earnest_money_needs_a_positive_price(price):
    with pytest.raises(ValueError):
        om.pilot_emd(price)


def test_earnest_money_keeps_the_policy_numbers_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert (om.pilot_emd(149999), om.pilot_emd(150000)) == (500, 1000)


# -- 2026 deed costs on one deed ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, county, seller_tax, seller_fixed, buyer_fixed, total, dc_viable, complete", [
    ("OH", "Hamilton", 300.0, 0.5, 34.0, 334.5, True, True),
    ("OH", "Franklin", 300.0, 0.5, 34.0, 334.5, True, True),
    ("OH", "Cuyahoga", 400.0, 0.5, 39.0, 439.5, True, True),
    ("IN", "Marion", 0.0, 0.0, 65.0, 65.0, True, True),
    ("MI", "Wayne", 860.0, 0.0, 30.0, 890.0, True, True),
    ("TX", None, 0.0, 780.0, 0.0, 780.0, True, False),
    ("NJ", "Essex", 400.0, 0.0, 0.0, 400.0, False, False),
])
def test_deed_costs_on_a_100k_deal(state, county, seller_tax, seller_fixed, buyer_fixed, total, dc_viable, complete):
    d = qp.closing_drag_2026(state, county, 100000)
    assert (d["seller_tax"], d["seller_fixed"], d["buyer_fixed"], d["total"]) == (seller_tax, seller_fixed, buyer_fixed, total)
    assert d["double_close_viable"] is dc_viable and d["complete"] is complete and d["state"] == state
    assert d["sources"] and round(sum(i["amount"] for i in d["items"]), 2) == total
    if state != "NJ":
        assert any("verified 2026-12-02" in s for s in d["sources"])
    if not complete:
        assert d["missing"] == ["deed recording"] and any("not on file" in n for n in d["notes"])


@pytest.mark.parametrize("county", ["Hamilton", "hamilton county", "Hamilton County, OH", "39061", 39061, "061"])
def test_a_county_is_found_by_name_or_fips(county):
    d = qp.closing_drag_2026("ohio", county, 100000)
    assert d["county"] == "hamilton" and d["total"] == 334.5 and d["state"] == "OH"


def test_an_unlisted_county_uses_the_state_figures_and_says_so():
    other_oh = qp.closing_drag_2026("OH", "Sample", 100000)
    assert (other_oh["seller_tax"], other_oh["buyer_fixed"]) == (400.0, 34.0)    # the R.C. 322.02 maximum: 1 + 3 per 1,000
    assert any("statutory maximum county rate" in n for n in other_oh["notes"])
    assert qp.closing_drag_2026("OH", None, 100000)["seller_tax"] == 400.0
    other_in = qp.closing_drag_2026("IN", "Sample", 100000)
    assert other_in["buyer_fixed"] == 20.0 and other_in["complete"] is False
    assert other_in["missing"] == ["deed recording", "the per-parcel endorsement fee"]
    assert qp.closing_drag_2026("IN", "18097", 100000)["buyer_fixed"] == 65.0


def test_partial_units_minimums_parcels_and_the_texas_premium():
    assert qp.closing_drag_2026("OH", "Hamilton", 100001)["seller_tax"] == 303.0      # a partial 1,000 counts whole
    assert qp.closing_drag_2026("OH", "Franklin", 500)["seller_tax"] == 3.0           # the county minimum
    assert qp.closing_drag_2026("OH", "Cuyahoga", 500)["seller_tax"] == 4.0
    assert qp.closing_drag_2026("MI", None, 100250)["seller_tax"] == 864.3            # 201 units of 500 x 4.30
    assert qp.closing_drag_2026("OH", "Hamilton", 100000, parcels=2)["seller_fixed"] == 1.0
    assert qp.closing_drag_2026("IN", "Marion", 100000, parcels=2)["buyer_fixed"] == 75.0
    assert qp.closing_drag_2026("TX", None, 150000)["seller_fixed"] == 1027.0         # 780 + 0.494% of 50,000
    low = qp.closing_drag_2026("TX", None, 60000)
    assert low["seller_fixed"] == 780.0 and any("upper estimate" in n for n in low["notes"])


@pytest.mark.parametrize("state", ["TN", "AL", "Tennessee", "ZZ", "", None])
def test_a_state_without_figures_gets_none_never_a_guess(state):
    d = qp.closing_drag_2026(state, "Sample", 100000)
    assert d["seller_tax"] is None and d["total"] is None and d["double_close_viable"] is False
    assert any("no 2026 deed costs on file" in n for n in d["notes"])


@pytest.mark.parametrize("price, parcels", [(0, 1), (-5, 1), (None, 1), ("100000", 1), (100000, 0), (100000, True),
                                            (100000, 1.5)])
def test_deed_costs_refuse_a_bad_price_or_parcel_count(price, parcels):
    with pytest.raises(ValueError):
        qp.closing_drag_2026("OH", "Hamilton", price, parcels=parcels)


def test_deed_costs_come_only_from_an_active_policy(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    d = qp.closing_drag_2026("OH", "Hamilton", 100000)
    assert d["total"] is None and "no active pilot policy" in d["notes"][0]


# -- the double close ----------------------------------------------------------------------------------------------------------------
def test_closed_title_funding_costs_nothing_and_transactional_costs_one_and_a_half_percent_of_leg_a():
    dc = qp.double_close_costs("OH", "Hamilton", 100000, 110000)
    assert (dc["leg_a"], dc["leg_b"], dc["funding_fee"], dc["total"]) == (34.0, 330.5, 0.0, 364.5)
    assert dc["funding"] == "closed_title" and dc["viable"] is True and dc["complete"] is True
    assert any("not independently verified" in n for n in dc["notes"])
    assert any("319.54(G)(3)(l)" in n for n in dc["notes"])                     # the prompt-resale exemption is not relied on
    tx = qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="transactional")
    assert (tx["funding_fee"], tx["total"]) == (1500.0, 1864.5)
    assert qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="Closed Title")["total"] == 364.5


def test_double_close_by_state():
    marion = qp.double_close_costs("IN", "Marion", 100000, 110000)
    assert (marion["leg_a"], marion["leg_b"], marion["total"]) == (65.0, 0.0, 65.0)
    nj = qp.double_close_costs("NJ", None, 100000, 110000)
    assert nj["viable"] is False and nj["leg_b"] == 440.0 and any("not viable" in n for n in nj["notes"])
    tn = qp.double_close_costs("TN", None, 100000, 110000)
    assert tn["total"] is None and tn["funding_fee"] == 0.0 and tn["viable"] is False
    with pytest.raises(ValueError):
        qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="wire")
    with pytest.raises(ValueError):
        qp.double_close_costs("OH", "Hamilton", 0, 110000)


# -- the market-velocity haircut ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("dom_yoy, cut_pts, haircut", [
    (0.30, 10, 0.03), (0.10, 5, 0.0), (0.60, None, 0.04), (None, 20, 0.02), (2.0, 50, 0.05), (None, None, 0.0),
    (-0.2, -3, 0.0),
])
def test_the_velocity_haircut_rule(dom_yoy, cut_pts, haircut):
    assert qp.pilot_velocity_haircut(dom_yoy, cut_pts) == pytest.approx(haircut)


# -- the dual-exit price ----------------------------------------------------------------------------------------------------------------
def test_the_flip_exit_wins_on_a_cheap_rent_house():
    r = om.dec2026_dual_exit(**BASE)
    assert set(om.DUAL_EXIT_KEYS) <= set(r)
    assert (r["flip_buyer_max"], r["rental_buyer_max"], r["buyer_max"], r["exit"]) == (75000, 37000, 75000, "flip")
    assert (r["fee_floor"], r["fee_target"], r["max_contract"], r["target_contract"]) == (2500, 3750, 72500, 71250)
    assert (r["emd"], r["reach"], r["viable"], r["policy"]) == (500, 0.725, True, NAME)
    assert r["drag"]["total"] == 250.5 and r["assignment_net"] == 3750 and r["double_close_net"] == 3490.5
    assert r["rental_detail"]["noi"] == pytest.approx(6376.8) and r["rental_detail"]["binding"] == "cap"
    text = " | ".join(r["notes"])
    for needle in ("flood status unknown", "70% x ARV 150,000", "rental exit", "the listing's annual taxes",
                   "exit: flip", "fee: floor 2,500", "reach:", "earnest money 500", "deed costs on the 71,250 contract",
                   "double close nets 3,490.50"):
        assert needle in text, needle


def test_velocity_and_flood_haircuts_lower_the_flip_max():
    assert om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.04})["flip_buyer_max"] == 70000
    flooded = om.dec2026_dual_exit(**{**BASE, "flood": {"status": "flagged", "zone": "AE", "sfha": True, "source": "test"}})
    assert flooded["flip_buyer_max"] == 69000 and flooded["rental_buyer_max"] == 21000
    assert flooded["rental_detail"]["flood_insurance"] == 1500.0
    assert any("zone AE" in n for n in flooded["notes"])
    both = om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.04, "flood": {"status": "flagged"}})
    assert both["flip_buyer_max"] == 65000 and both["flip_arv"] == 136500.0
    clear = om.dec2026_dual_exit(**{**BASE, "flood": {"status": "clear"}})
    assert clear["flip_buyer_max"] == 75000
    held = om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.20})
    assert held["flip_buyer_max"] == 69000 and any("held to 5.0%" in n for n in held["notes"])


def test_hud_rents_give_a_rental_max_and_the_larger_exit_wins():
    r = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="IN", county="Marion", beds=3,
                             fmr_rents={"rents": {"2": 1500, "3": 1900}}, annual_taxes=1500)
    assert (r["flip_buyer_max"], r["rental_buyer_max"], r["buyer_max"], r["exit"]) == (50000, 55000, 55000, "rental")
    assert r["rental_detail"]["binding"] == "arv"                         # 78% of ARV caps the cap-rate value
    assert (r["fee_target"], r["max_contract"], r["target_contract"], r["reach"]) == (3500, 52500, 51500, 0.75)
    assert r["viable"] is True and r["emd"] == 500
    assert r["drag"]["total"] == 65.0 and r["double_close_net"] == 3435.0


def test_fee_target_band_and_the_large_earnest_money():
    big = om.dec2026_dual_exit(arv=400000, rehab=50000, ask=300000, state="OH", county="Franklin")
    assert (big["buyer_max"], big["fee_target"], big["target_contract"], big["emd"]) == (230000, 8000, 222000, 1000)
    assert big["rental_buyer_max"] is None and big["exit"] == "flip" and big["viable"] is True
    small = om.dec2026_dual_exit(arv=80000, rehab=10000, ask=60000, state="OH", county="Franklin")
    assert (small["buyer_max"], small["fee_target"], small["max_contract"], small["reach"]) == (46000, 3500, 43500, 0.725)


def test_reach_under_70_percent_is_not_viable_but_keeps_its_numbers():
    r = om.dec2026_dual_exit(**{**BASE, "ask": 110000})
    assert r["viable"] is False and r["reach"] == pytest.approx(0.6591, abs=1e-4)
    assert r["max_contract"] == 72500 and r["emd"] == 500 and r["double_close_net"] == 3490.5


def test_michigan_and_tennessee_are_priced_without_state_profiles():
    mi = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="MI", county="Wayne", beds=3, fmr_rents={"3": 1900},
                              annual_taxes=1500)
    assert mi["buyer_max"] == 55000 and mi["viable"] is True
    assert (mi["drag"]["seller_tax"], mi["drag"]["buyer_fixed"], mi["double_close_net"]) == (442.9, 30.0, 2997.0)
    tn = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="TN", beds=3, fmr_rents={"3": 1900},
                              annual_taxes=1500)
    assert tn["buyer_max"] == 55000 and tn["viable"] is True and tn["emd"] == 500
    assert tn["drag"]["total"] is None and tn["double_close_net"] is None
    assert any("no deed costs on file" in n for n in tn["notes"])


def test_multi_unit_rent_and_reserve_are_per_unit():
    duplex = om.dec2026_dual_exit(**{**BASE, "units": 2, "beds": 6})
    d = duplex["rental_detail"]
    assert (d["bedrooms_per_unit"], d["units"], d["gross_rent"], d["reserve"]) == (3, 2, 36000.0, 6000.0)
    unknown = om.dec2026_dual_exit(**{**BASE, "units": 2, "beds": None})
    assert unknown["rental_detail"]["bedrooms_per_unit"] == 2 and any("2 assumed per unit" in n for n in unknown["notes"])
    house = om.dec2026_dual_exit(**{**BASE, "beds": None, "annual_taxes": None})
    assert house["rental_detail"]["bedrooms_per_unit"] == 3 and house["rental_detail"]["taxes"] == 3750.0
    assert any("2.5% of ARV assumed" in n for n in house["notes"])


def test_transactional_funding_lowers_the_double_close_net():
    r = om.dec2026_dual_exit(**{**BASE, "funding": "transactional"})
    assert r["double_close"]["funding_fee"] == 1068.75 and r["double_close_net"] == 2421.75
    assert r["assignment_net"] == 3750
    with pytest.raises(ValueError):
        om.dec2026_dual_exit(**{**BASE, "funding": "wire"})


@pytest.mark.parametrize("change, note", [({"arv": None}, "no ARV"), ({"arv": 0}, "no ARV"), ({"rehab": None}, "no rehab")])
def test_missing_valuation_inputs_return_no_numbers(change, note):
    r = om.dec2026_dual_exit(**{**BASE, **change})
    assert r["viable"] is False and r["buyer_max"] is None and r["emd"] is None and any(note in n for n in r["notes"])


def test_no_ask_or_no_rents_still_price_what_they_can():
    no_ask = om.dec2026_dual_exit(**{**BASE, "ask": None})
    assert no_ask["buyer_max"] == 75000 and no_ask["reach"] is None and no_ask["viable"] is False
    no_rent = om.dec2026_dual_exit(**{**BASE, "fmr_rents": None})
    assert no_rent["rental_buyer_max"] is None and no_rent["exit"] == "flip" and no_rent["viable"] is True
    underwater = om.dec2026_dual_exit(**{**BASE, "rehab": 120000, "fmr_rents": None})
    assert underwater["buyer_max"] == 0 and underwater["exit"] is None and underwater["viable"] is False
    assert underwater["target_contract"] == 0 and underwater["emd"] is None and underwater["drag"] is None


def test_the_dual_exit_keeps_its_numbers_while_the_policy_is_off(tmp_path, monkeypatch):
    on = om.dec2026_dual_exit(**BASE)
    policy_off(tmp_path, monkeypatch)
    off = om.dec2026_dual_exit(**BASE)
    for key in ("flip_buyer_max", "rental_buyer_max", "buyer_max", "fee_target", "target_contract", "emd", "viable"):
        assert off[key] == on[key], key
    assert off["policy"] == "built-in" and off["drag"]["total"] is None and off["double_close_net"] is None
    assert "no active pilot policy" in off["notes"][0]


# -- the seller screen -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["bank", "land_bank", "Land Bank", "institutional", "ibuyer", "government", "receiver"])
def test_institutional_owner_kinds_block(kind):
    assert "not a pilot seller" in om.pilot_block_reason(owner_kind=kind, owner_name="Sample Holdings LLC")


@pytest.mark.parametrize("name, label", [
    ("First Example Bank", "bank or mortgage lender"),
    ("Sample National Association, as Trustee", "bank or mortgage lender"),
    ("Example County Land Reutilization Corporation", "land bank"),
    ("City of Example", "government body"),
    ("Secretary of Housing and Urban Development", "government body"),
    ("Sample Receiver for Example Holdings", "court receiver"),
    ("Invitation Homes Example LP", "institutional rental operator"),
    ("Opendoor Property Example LLC", "iBuyer"),
])
def test_institutional_owner_names_block_without_repeating_the_name(name, label):
    why = om.pilot_block_reason(owner_kind="entity", owner_name=name)
    assert label in why and "Example" not in why and "Sample" not in why


@pytest.mark.parametrize("kind, name", [
    ("entity", "Sample Holdings LLC"), ("individual", "Test Buyer"), ("entity", "Example Bank Street Holdings LLC"),
    ("entity", "Banks Family Rentals LLC"), ("unknown", None), (None, None),
])
def test_an_ordinary_llc_or_a_person_is_not_blocked(kind, name):
    assert om.pilot_block_reason(owner_kind=kind, owner_name=name) is None


@pytest.mark.parametrize("text, label", [
    ("Bank-owned property, sold as-is.", "REO"),
    ("REO. Cash or conventional.", "REO"),
    ("Online auction, bidding ends Friday.", "auction"),
    ("Sold by a court-appointed receiver.", "receivership"),
    ("Land bank property; rehabilitation agreement required.", "land bank"),
    ("Potential short sale.", "short sale"),
    ("Subject to lender approval.", "short sale"),
])
def test_listing_text_blocks(text, label):
    assert label in om.pilot_block_reason(listing_text=text)


@pytest.mark.parametrize("text", [
    "This is not a short sale or REO. Estate sale, needs work.",
    "Short Sale: No. Special Listing Conditions: Standard.",
    "Not an auction. Not bank owned. Tenant occupied duplex.",
    "non-REO, never been bank-owned, not in receivership",
    "Motivated seller, sold as-is, investor special.",
])
def test_negated_or_ordinary_listing_text_does_not_block(text):
    assert om.pilot_block_reason(listing_text=text) is None


def test_flags_block_only_when_on():
    assert "is_foreclosure" in om.pilot_block_reason(flags={"is_foreclosure": True})
    assert "auction" in om.pilot_block_reason(flags=["auction"])
    assert om.pilot_block_reason(flags={"reo": "N", "is_short_sale": False, "auction": 0}) is None
    assert om.pilot_block_reason(flags={"foreclosure_flag": "Y", "delinquent": True}) is None    # a person's distress, not an institution


def test_the_blocked_parcel_list(tmp_path, monkeypatch):
    listed = tmp_path / "blocked_parcels.json"
    listed.write_text(json.dumps({"parcels": ["999-000001", {"parcel_id": "Sample 9"}]}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(listed))
    assert "blocked-parcel list" in om.pilot_block_reason(parcel_id="999000001")
    assert "blocked-parcel list" in om.pilot_block_reason(parcel_id="sample-9")
    assert om.pilot_block_reason(parcel_id="999-000002") is None
    as_list = tmp_path / "as_list.json"
    as_list.write_text(json.dumps(["123-45"]), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(as_list))
    assert om.pilot_block_reason(parcel_id="12345") is not None
    as_map = tmp_path / "as_map.json"
    as_map.write_text(json.dumps({"777-1": "dead deal"}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(as_map))
    assert om.pilot_block_reason(parcel_id="7771") is not None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(broken))
    assert "unreadable" in om.pilot_block_reason(parcel_id="any-parcel")      # fail closed while the list can't be read
    assert om.pilot_block_reason(owner_kind="entity") is None                    # no parcel id: the list is not consulted
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "absent.json"))
    assert om.pilot_block_reason(parcel_id="999000001") is None


def test_the_blocked_parcel_list_problem_is_reported_for_callers_that_record_final_blocks(tmp_path, monkeypatch):
    """pilot_blocked_parcels_problem() says when every parcel would be blocked only because the list can't be read (the importer then
    retries instead of quarantining)."""
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "absent.json"))
    assert om.pilot_blocked_parcels_problem() is None                              # no list: nothing blocked, nothing wrong
    listed = tmp_path / "blocked_parcels.json"
    listed.write_text(json.dumps({"parcels": ["999-000001"]}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(listed))
    assert om.pilot_blocked_parcels_problem() is None
    listed.write_text('{"parcels": ["999-0000', encoding="utf-8")                  # cut off mid-edit
    assert "unreadable" in om.pilot_blocked_parcels_problem()
    assert "unreadable" in om.pilot_block_reason(parcel_id="999000001")


def test_the_built_in_minimum_screens_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert om.pilot_block_reason(owner_kind="bank") is not None
    assert om.pilot_block_reason(listing_text="Bank-owned, as-is.") is not None
    assert om.pilot_block_reason(flags={"is_short_sale": "yes"}) is not None
    assert om.pilot_block_reason(owner_name="Sample Land Bank Authority") is not None
    assert om.pilot_block_reason(owner_kind="entity", owner_name="Sample Holdings LLC") is None


def test_every_shipped_pattern_compiles_and_the_screen_reads_the_file():
    pol = qp.pilot_policy()
    rules = om._block_rules(pol)
    for section, compiled in (("owner_patterns", dict(rules["owner"])), ("listing_patterns", dict(rules["listing"]))):
        for cat, pats in pol["blocks"][section].items():
            assert len(compiled[cat]) >= len(pats), (section, cat)            # every pattern compiled, the built-ins kept
    assert len(dict(rules["owner"])["institutional_sfr"]) > len(om._BUILTIN_OWNER_PATTERNS["institutional_sfr"])
    assert om.pilot_block_reason(owner_name="Sample SFR Borrower LLC") is not None       # a file-only pattern
    assert om.pilot_block_reason(listing_text="Listed on Hubzu.") is not None


# -- the public-repo guard ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("rel", ["config/pilot_policy.yaml", "config/state_profiles.yaml", "engine/quant_pricing.py",
                                 "engine/offer_math.py", "tests/test_pilot_policy_dec2026.py"])
def test_the_new_files_carry_no_live_deal_and_no_negotiating_figure(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert not live_streets_in(text) and not live_names_in(text) and not live_figures_in(text)
    if not rel.startswith("tests/"):
        bad = [n for n, line in enumerate(text.splitlines(), 1) if ladder_line(line) or OFFER_WORDS.search(line)]
        assert not bad, f"{rel}: lines {bad}"
