"""engine/close_probability.py (the close-probability priority ranker) and `scripts/queue_ops.py rerank`.

Everything is offline and synthetic: the queues, sender state and buyer registry live in a scratch folder (the sender fixture `na`), the policy
is a small dict written here, and every street, name, address and price below is invented. Each rule has a test that fails when the rule is
removed (checked with a self-restoring mutation run)."""
from __future__ import annotations

import contextlib
import importlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import close_probability as cp
from test_national_autopilot import na  # noqa: F401  (the sender fixture: queues, state and locks in a scratch folder)

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
SAFE, CATCH, FAIL = "SAFE_TO_EMAIL", "CATCH_ALL_OR_SMS_ONLY", "UNVERIFIED_FAIL_CLOSED"
POLICY = {
    "name": "test_policy",
    "listing": {"price": {"min": 50_000, "max": 230_000}},
    "markets": {
        "columbus": {"state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43205", "43207"], "tier": 1},
        "dayton": {"state": "OH", "county": "Montgomery", "fips": "39113", "zips": ["45402", "45405"], "tier": 2},
    },
}


# -- builders ---------------------------------------------------------------------------------------------------------------------------
def item(**over):
    """A neutral item: no ask, no days, no signals, an unscreened source (so the import-screen floor stays out of the way)."""
    base = {"id": "T-1", "source": "unit_test", "state": "OH", "city": "Columbus", "zip": "43205", "market": "Columbus",
            "street": "1 Example St", "to": "agent@example-realty.com", "subject": "1 Example St", "status": "queued"}
    base.update(over)
    return base


def details(*lines, **over):
    return item(audit={"raw": {"details": [{"category": "Test", "text": list(lines)}]}}, **over)


def parts(c, **kw):
    return cp.score(c, policy=kw.pop("policy", POLICY), **kw)["parts"]


def reasons(c, **kw):
    return cp.score(c, policy=kw.pop("policy", POLICY), **kw)["reasons"]


# -- price band -------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("ask,points", [(50_000, 20), (120_000, 20), (195_000, 20), (195_001, 10), (230_000, 10), (230_001, 0),
                                        (49_999, 4), (25_000, 4), (None, 0)])
def test_the_ask_scores_by_the_band_a_small_emd_fits(ask, points):
    assert parts(item(ask=ask))["price"] == points


def test_a_cheap_ask_says_land_or_demolition_risk_and_a_string_ask_is_read():
    assert any("land / demolition risk" in r for r in reasons(item(ask=30_000)))
    assert parts(item(ask="$120,000"))["price"] == 20


# -- days on market ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("dom,points", [(60, 15), (200, 15), (59, 8), (45, 8), (44, 0), (0, 0)])
def test_days_on_market_full_from_60_partial_from_45(dom, points):
    assert parts(item(dom=dom))["dom"] == points


def test_stated_days_age_since_the_item_was_queued_and_a_listing_date_counts():
    queued = (NOW - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = details("Days on Market: 50", added=queued)
    assert parts(c)["dom"] == 8                                            # no clock given: the stated 50 days
    assert parts(c, now=NOW)["dom"] == 15                                  # 50 + 12 days in the queue = 62
    listed = (NOW - timedelta(days=70)).date().isoformat()
    assert parts(details(f"Listing Date: {listed}"), now=NOW)["dom"] == 15
    assert any("since its listing date" in r for r in reasons(details(f"Listing Date: {listed}"), now=NOW))


def test_an_item_that_passed_the_import_screen_keeps_partial_days_when_none_are_on_record():
    for source in ("research_pack", "free_lead_sourcing"):
        assert parts(item(source=source))["dom"] == 8
    assert parts(item(source="listing_sniper"))["dom"] == 0               # never screened: no floor
    assert parts(item(source="research_pack", dom=90))["dom"] == 15       # days on record win
    assert parts(item(source="research_pack", price_cut=True))["dom"] == 0     # a cut on record is the screen's reason, scored as a cut


# -- price cuts and back on the market --------------------------------------------------------------------------------------------------
def test_one_cut_two_cuts_a_deep_cut_and_a_return_to_the_market():
    assert parts(item(price_cut=True))["cuts"] == 8
    assert parts(item(price_cuts=2))["cuts"] == 12
    assert parts(item(ask=88_000, original_list_price=100_000))["cuts"] == 12          # 12% off the original price
    assert parts(item(ask=95_000, original_list_price=100_000))["cuts"] == 8           # 5% off: one cut
    assert parts(details("Major Change Type: Price Reduced"))["cuts"] == 8
    assert parts(item(back_on_market=True))["cuts"] == 5
    assert parts(item(price_cuts=3, back_on_market=True))["cuts"] == 15                # 12 + 5, capped at 15
    assert parts(details("Major Change Type: Back On Market", price_cut=True))["cuts"] == 13
    assert "cuts" not in parts(item())


# -- seller signals ---------------------------------------------------------------------------------------------------------------------
def test_estate_and_probate_are_read_from_the_words_records_and_mls_lines_negation_aware():
    assert parts(item(description="Estate sale, sold by the heirs."))["estate"] == 8
    assert parts(details("Probate Listing: Yes"))["estate"] == 8
    assert parts(item(public_data={"boosts": ["estate"]}))["estate"] == 8
    for words in ("This is not an estate sale.", "Probate: No.", "Ask your real estate agent.", "A luxury estate home."):
        assert "estate" not in parts(item(description=words)), words
    assert "estate" not in parts(details("Probate Listing: No"))


def test_tax_delinquency_from_the_parcel_the_tax_sale_list_and_the_words():
    assert parts(item(public_data={"parcel": {"delinquent": True}}))["tax_delinquent"] == 8
    assert parts(item(public_data={"distress": [{"kind": "tax_sale", "open": True}]}))["tax_delinquent"] == 8
    assert "tax_delinquent" not in parts(item(public_data={"distress": [{"kind": "tax_sale", "open": False}]}))
    assert parts(item(description="Back taxes owed; seller wants out."))["tax_delinquent"] == 8
    assert "tax_delinquent" not in parts(item(description="No back taxes, clear title."))


def test_vacant_from_the_mls_the_city_list_and_the_words_but_never_a_denial_or_a_lot():
    assert parts(details("Occupant Type: Vacant"))["vacant"] == 6
    assert parts(item(public_data={"boosts": ["vacant"]}))["vacant"] == 6
    assert parts(item(description="Vacant and easy to show."))["vacant"] == 6
    for words in ("Not vacant, owner occupied.", "Vacant: No", "Includes the vacant lot next door."):
        assert "vacant" not in parts(item(description=words)), words


def test_a_tired_landlord_needs_both_a_tenant_and_an_owner_who_lives_elsewhere():
    tenant = "Tenant occupied, lease through June."
    both = parts(item(description=tenant, public_data={"parcel": {"absentee": True}}))
    assert both["tired_landlord"] == 7 and "absentee" not in both             # the absentee points are inside the landlord's
    assert "tired_landlord" not in parts(item(description=tenant))
    alone = parts(item(public_data={"parcel": {"absentee": True}}))
    assert alone["absentee"] == 4 and "tired_landlord" not in alone
    far = parts(item(description=tenant, public_data={"parcel": {"absentee": True, "out_of_state": True}}))
    assert far["tired_landlord"] == 7 and far["out_of_state"] == 5
    assert parts(item(description="Tired landlord, bring offers."))["tired_landlord"] == 7
    assert parts(details("Occupant Type: Tenant", public_data={"parcel": {"absentee": True}}))["tired_landlord"] == 7
    assert "absentee" not in parts(item(public_data={"parcel": {"absentee": True, "homestead": True}}))      # a homestead lives there


def test_open_code_violations_count_and_a_clean_record_does_not():
    assert parts(item(public_data={"boosts": ["code_violation_open"]}))["code_violation"] == 6
    assert parts(item(public_data={"distress": [{"kind": "condemnation", "open": True}]}))["code_violation"] == 6
    assert parts(item(description="Open city code violations on file."))["code_violation"] == 6
    assert "code_violation" not in parts(item(description="No code violations."))


def test_as_is_cash_only_and_investor_wording_negation_aware():
    for words in ("Sold as-is, cash only.", "Investor special! Needs work.", "Don't miss this handyman special.", "Property sold AS IS."):
        assert parts(item(description=words))["distress_wording"] == 6, words
    for words in ("Not sold as-is.", "Does not need work.", "No TLC needed here."):
        assert "distress_wording" not in parts(item(description=words)), words
    assert parts(details("Listing Terms: Cash"))["distress_wording"] == 6
    assert "distress_wording" not in parts(details("Listing Terms: Cash, Conventional"))
    assert parts(details("Special Listing Conditions: As Is"))["distress_wording"] == 6


def test_a_private_seller_scores_a_company_less_and_a_blocked_seller_category_sinks():
    assert parts(item(public_data={"parcel": {"owner_kind": "individual"}}))["private_seller"] == 4
    entity = parts(item(public_data={"parcel": {"owner_kind": "entity"}}))
    assert entity["entity_seller"] == 2 and "private_seller" not in entity
    assert parts(item(public_data={"parcel": {"owner_kind": "institutional"}}))["blocked"] == -30
    assert parts(details("Ownership Type: Government Owned,Short Sale - No"))["blocked"] == -30
    private = parts(details("Ownership Type: Short Sale - No,Private Owned"))
    assert private["private_seller"] == 4 and "blocked" not in private
    assert parts(item(public_data={"block_reason": "bank_reo_owner"}))["blocked"] == -30


def test_seller_signals_stop_at_their_cap():
    c = item(description="Estate sale, vacant, sold as-is. Back taxes owed. Code violations.",
             public_data={"parcel": {"owner_kind": "individual", "absentee": True, "out_of_state": True, "owner_years": 30}})
    got = parts(c)
    signals = ("estate", "tax_delinquent", "tired_landlord", "vacant", "code_violation", "distress_wording", "out_of_state", "absentee",
               "private_seller", "entity_seller", "long_held")
    assert sum(got.get(k, 0) for k in signals) == 25
    assert any("at their cap" in r for r in reasons(c))


# -- buyer density ----------------------------------------------------------------------------------------------------------------------
def registry_rows():
    return [
        {"name": "Example Homes Buyer LLC", "email": "buyer@example-buyers.com", "market": "Columbus, OH", "box": "as-is flips citywide",
         "role": "CashBuyer", "phone": ""},                                                   # market-wide: both Columbus ZIPs
        {"name": "Sample Capital Group", "email": "", "phone": "(614) 555-0101", "market": "Columbus, OH",
         "box": "exact box: 43207 and 45099 (outside every market), never $43205 or 43205+", "role": "CashBuyer / Wholesaler_JV"},
        {"name": "No Contact Holdings", "email": "", "phone": "", "market": "Columbus, OH", "box": "", "role": "CashBuyer"},
        {"name": "Fast Funding Partners", "email": "funds@example-funding.com", "market": "Columbus, OH", "box": "", "role": "Transactional Funder"},
    ]


def partner_rows():
    return [
        {"to": "buyer@example-buyers.com", "company": "Example Homes Buyer LLC", "market": "Columbus", "kind": "cash_buyer", "status": "queued"},
        {"to": "lender@example-lending.com", "company": "Example Lending", "market": "Columbus", "kind": "transactional_funder", "status": "queued"},
        {"to": "gone@example-gone.com", "company": "Gone Buyers", "market": "Columbus", "kind": "cash_buyer", "status": "dead"},
        {"to": "dayton@example-dayton.com", "company": "Dayton Example Flips", "market": "Dayton", "kind": "flipper_agent", "status": "queued"},
        {"to": "waco@example-waco.com", "company": "Far Away Flips", "market": "Waco", "kind": "cash_buyer", "status": "queued"},
    ]


def test_buyer_density_counts_each_verified_buyer_once_per_zip_it_covers():
    extra = [{"entity": "Repeat Example Holdings LLC", "market": "columbus", "state": "OH", "zips": ["43205"], "purchases": 4},
             {"entity": "EXAMPLE HOMES BUYER, L.L.C.", "market": "columbus", "zips": ["43205"], "purchases": 2}]      # the registry buyer again
    got = cp.buyer_density_by_zip(registry=registry_rows(), partner_items=partner_rows(), extra=extra, policy=POLICY)
    # 43205: the market-wide registry buyer (also a partner and a deed row: one buyer) + the repeat deed buyer = 2
    # 43207: the market-wide buyer + the buyer whose box names 43207 = 2; Dayton's ZIPs: the Dayton partner; Waco: no market, not counted
    assert got == {"43205": 2, "43207": 2, "45402": 1, "45405": 1}


def test_buyer_density_reads_the_registry_file_and_the_partner_queue_when_not_given(na, tmp_path, monkeypatch):
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "verified_buyers.json").write_text(json.dumps({"buyers": registry_rows()[:1]}))
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": partner_rows()[3:4], "skip": [], "hold": []})
    assert cp.buyer_density_by_zip(policy=POLICY) == {"43205": 1, "43207": 1, "45402": 1, "45405": 1}
    (tmp_path / "state" / "verified_buyers.json").write_text("{not json")
    assert cp.load_registry()[1] == "unreadable"


def test_a_buyer_row_may_list_its_zips_as_one_string_and_a_listed_zip_beats_the_market():
    rows = [{"name": "String Zips Holdings", "email": "s@example-buyers.com", "market": "Columbus, OH", "zips": "45402, 45405"}]
    assert cp.buyer_density_by_zip(registry=rows, partner_items=[], policy=POLICY) == {"45402": 1, "45405": 1}


@pytest.mark.parametrize("n,points", [(0, 0), (1, 2), (3, 4), (8, 7), (24, 10), (300, 10)])
def test_buyer_density_is_log_scaled(n, points):
    assert parts(item(), buyer_density={"43205": n})["buyers"] == points


def test_no_density_table_and_an_uncovered_zip_score_no_buyer_points():
    assert parts(item())["buyers"] == 0 and any("no buyer-density table" in r for r in reasons(item()))
    assert parts(item(zip="43299"), buyer_density={"43205": 9})["buyers"] == 0


# -- dual exit, contact, market ---------------------------------------------------------------------------------------------------------
def test_the_dual_exit_reach_is_strong_only_when_viable_and_weak_under_055():
    assert parts(item(underwriting={"reach": 0.80, "viable": True}))["exit"] == 12
    assert parts(item(underwriting={"reach": 0.70, "viable": True}))["exit"] == 12
    assert parts(item(underwriting={"reach": 0.80, "viable": False}))["exit"] == 0
    assert parts(item(underwriting={"reach": 0.60, "viable": False}))["exit"] == 0
    assert parts(item(underwriting={"reach": 0.54, "viable": False}))["exit"] == -10
    assert parts(item())["exit"] == 0


def test_a_safe_address_beats_sms_only_and_unverified_scores_nothing():
    assert parts(item(email_verdict=SAFE))["contact"] == 6
    assert parts(item(email_verdict=CATCH, phone="(614) 555-0199"))["contact"] == 2
    assert parts(item(email_verdict=CATCH))["contact"] == 0
    assert parts(item(email_verdict=FAIL))["contact"] == 0


def test_tier_one_markets_get_a_small_bonus_found_by_name_zip_or_county():
    assert parts(item())["market"] == 3
    assert parts(item(market="Norwood", city="Norwood", zip="43207"))["market"] == 3                 # by ZIP
    assert parts(item(market="Bexley", city="Bexley", zip="43209", county_fips="39049"))["market"] == 3   # by county
    dayton = cp.score(item(market="Dayton", city="Dayton", zip="45402"), policy=POLICY)
    assert dayton["parts"]["market"] == 0 and any("Tier-2 market (dayton)" in r for r in dayton["reasons"])
    assert "market" not in parts(item(state="IN", city="Columbus", market="Columbus", zip="47201"))     # Columbus, Indiana is not Columbus, OH
    assert cp.market_of(item(market="Indianapolis", state="IN", zip="46201"), {}) == ("indianapolis", 1)  # no policy: the built-in tiers


TIER3_POLICY = {**POLICY, "markets": {**POLICY["markets"],
                                      "memphis": {"state": "TN", "county": "Shelby", "fips": "47157", "zips": ["38106"], "tier": 3}}}


def memphis(**over):
    return item(**{"state": "TN", "city": "Memphis", "market": "Memphis", "zip": "38106", **over})


def test_a_tier_3_market_scores_its_own_weight_by_name_zip_or_county():
    """A tier N market scores the weight tier<N>_market (tier3_market 0 by default) with its reason line, found like any market."""
    res = cp.score(memphis(), policy=TIER3_POLICY)
    assert res["parts"]["market"] == 0 and any(r == "+0 market: a Tier-3 market (memphis)" for r in res["reasons"])
    assert parts(memphis(market="Orange Mound", city="Orange Mound"), policy=TIER3_POLICY)["market"] == 0       # by ZIP
    assert cp.market_of(memphis(market="", city="", zip="38999", county_fips="47157"), TIER3_POLICY) == ("memphis", 3)   # by county
    weighted = {**TIER3_POLICY, "ranker": {"weights": {"tier3_market": 5}}}
    assert parts(memphis(), policy=weighted)["market"] == 5 and cp.ranker_problems(weighted) == []
    assert cp.market_of(memphis(state="AL", zip="35299"), TIER3_POLICY) == (None, None)        # Memphis, AL is not Memphis, TN
    assert cp.market_of(item(market="Birmingham", city="Birmingham", state="AL", zip="35204"), {}) == ("birmingham", 3)  # no policy
    assert cp.market_of(memphis(state="AL", zip="35204"), {}) == (None, None)


def test_a_tier_with_no_weight_scores_zero_and_never_breaks_the_score():
    """A tier the settings have no weight for (a hand-made tier 4) scores 0 with its line; a tier<N>_market weight is never an unknown
    weight, and a tier outside 1-9 is no tier at all (the market keeps the built-in tier, or none)."""
    tier4 = {**POLICY, "markets": {"elsewhere": {"state": "TN", "zips": ["38106"], "tier": 4}}}
    four = cp.score(memphis(market="Elsewhere", city="Elsewhere"), policy=tier4)
    assert four["parts"]["market"] == 0 and any("Tier-4 market (elsewhere)" in r for r in four["reasons"])
    assert cp.ranker_problems({"ranker": {"weights": {"tier4_market": 2}}}) == []
    assert parts(memphis(market="Elsewhere", city="Elsewhere"), policy={**tier4, "ranker": {"weights": {"tier4_market": 2}}})["market"] == 2
    assert any("tier0_market" in p for p in cp.ranker_problems({"ranker": {"weights": {"tier0_market": 2}}}))
    assert any("tier10_market" in p for p in cp.ranker_problems({"ranker": {"weights": {"tier10_market": 2}}}))
    odd = {**POLICY, "markets": {"elsewhere": {"state": "TN", "zips": ["38106"], "tier": 12}, "memphis": {"state": "TN", "tier": True,
                                                                                                       "zips": ["38107"]}}}
    assert cp.market_of(memphis(market="Elsewhere", city="Elsewhere"), odd) == ("elsewhere", None)
    assert cp.market_of(memphis(zip="38107"), odd) == ("memphis", 3)                              # a bool is no tier: the built-in 3
    assert "market" not in parts(memphis(market="Elsewhere", city="Elsewhere"), policy=odd)


def test_the_tier_weights_cover_every_tier_the_policy_allows_and_the_live_markets():
    from engine import quant_pricing as qp
    assert {f"tier{t}_market" for t in qp.MARKET_TIERS} <= set(cp.DEFAULT_WEIGHTS)
    assert set(cp.DEFAULT_MARKET_TIERS.values()) == set(qp.MARKET_TIERS) and max(qp.MARKET_TIERS) <= cp.MAX_MARKET_TIER
    pol = qp.pilot_policy()
    for key, m in pol["markets"].items():                                    # the built-in tiers mirror the live policy's markets
        assert (cp.DEFAULT_MARKET_TIERS.get(key), cp.DEFAULT_MARKET_STATES.get(key)) == (m["tier"], m["state"]), key
    live = cp.score(memphis(ask=120_000, dom=70), policy=pol)
    assert live["parts"]["market"] == 0 and any("Tier-3 market (memphis)" in r for r in live["reasons"])
    assert cp.score(item(state="AL", city="Birmingham", market="Birmingham", zip="35204"), policy=pol)["parts"]["market"] == 0


# -- penalties --------------------------------------------------------------------------------------------------------------------------
def test_retail_wording_costs_points_only_without_a_distress_word():
    assert parts(item(description="Fully renovated and move-in ready."))["retail"] == -15
    assert parts(item(description="Don't miss this fully renovated home."))["retail"] == -15
    assert parts(item(raw={"flags": {"is_new_construction": True}}))["retail"] == -15
    assert parts(details("Property Condition: Updated/Remodeled"))["retail"] == -15
    for words in ("Fully renovated, sold as-is.", "Needs to be fully renovated.", "Not move-in ready.",
                  "Recently updated furnace and windows.", "The electrical system was completely updated in 2022.",
                  "Estate sale; the kitchen was fully renovated years ago."):
        assert "retail" not in parts(item(description=words)), words


def test_two_to_four_units_without_a_living_area_cost_points():
    assert parts(item(units=2))["multi_no_sqft"] == -8
    assert parts(details("Number of Units: 3"))["multi_no_sqft"] == -8
    assert parts(details("Property Subtype: Multi Fam 2-4 units"))["multi_no_sqft"] == -8
    assert parts(item(description="Up and down duplex, both rented."))["multi_no_sqft"] == -8
    assert "multi_no_sqft" not in parts(item(units=2, sqft=1_800))
    assert "multi_no_sqft" not in parts(details("Number of Units: 2", "Total Square Feet Living: 1900"))
    assert "multi_no_sqft" not in parts(item(units=2, underwriting={"sqft_assumed": False}))
    assert "multi_no_sqft" not in parts(item(units=1))


def test_no_wholesaler_wording_costs_points():
    assert parts(item(description="No wholesalers or assignments, please."))["no_wholesale"] == -10
    assert parts(item(description="Owner occupants only for the first 30 days."))["no_wholesale"] == -10
    assert "no_wholesale" not in parts(item(description="Wholesalers welcome."))


# -- the whole score --------------------------------------------------------------------------------------------------------------------
def best_item():
    return item(source="free_lead_sourcing", ask=120_000, dom=95, price_cuts=2, email_verdict=SAFE, back_on_market=True,
                description="Estate sale, vacant, sold as-is.",
                public_data={"parcel": {"owner_kind": "individual", "delinquent": True}},
                underwriting={"reach": 0.85, "viable": True})


def test_the_score_is_held_to_0_100_boost_equals_score_and_the_tier_is_a_band():
    best = cp.score(best_item(), buyer_density={"43205": 30}, policy=POLICY)
    assert best["score"] == 100 and best["boost"] == 100 and best["tier"] == "A"
    assert any(r.startswith("= 100 (the sum") for r in best["reasons"])
    worst = cp.score(item(ask=900_000, email_verdict=FAIL, underwriting={"reach": 0.2}, description="Fully renovated, move-in ready.",
                          public_data={"parcel": {"owner_kind": "bank"}}), policy=POLICY)
    assert worst["score"] == 0 and worst["boost"] == 0 and worst["tier"] == "D"
    mid = cp.score(item(ask=120_000, dom=50, email_verdict=SAFE), policy=POLICY)      # 20 + 8 + 6 + 3 = 37
    assert (mid["score"], mid["tier"]) == (37, "C")
    assert cp.score(item(ask=120_000, dom=70, email_verdict=SAFE, underwriting={"reach": 0.9, "viable": True}), policy=POLICY)["tier"] == "B"


def test_every_point_has_a_reason_line_and_the_parts_add_up():
    res = cp.score({**best_item(), "back_on_market": False}, buyer_density={"43205": 3}, policy=POLICY)
    # 20 price + 15 days + 12 cuts + 25 signals (capped) + 4 buyers + 12 exit + 6 contact + 3 market
    assert sum(res["parts"].values()) == res["score"] == 97 and not any(r.startswith("=") for r in res["reasons"])
    for code, pts in res["parts"].items():
        if pts:
            assert any(r.startswith(f"{pts:+d} {code}: ") for r in res["reasons"]), code
    assert all(len(r) < 300 for r in res["reasons"])


def test_the_policy_ranker_section_sets_the_weights_and_bad_values_keep_the_defaults():
    pol = {**POLICY, "ranker": {"weights": {"price_ideal": 30, "retail": "lots", "made_up": 3}, "ideal_price": [60_000, 150_000],
                                "dom_strong": 90, "bands": {"A": 80, "B": 60, "C": 40}, "surprise": 1}}
    assert parts(item(ask=120_000), policy=pol)["price"] == 30
    assert parts(item(ask=155_000), policy=pol)["price"] == 10                        # above the policy's 150K band, under the 230K top
    assert parts(item(dom=70), policy=pol)["dom"] == 8
    assert parts(item(description="Move-in ready."), policy=pol)["retail"] == -15       # "lots" is no number: the default stands
    problems = cp.ranker_problems(pol)
    assert any("weights.retail" in p for p in problems) and any("made_up" in p for p in problems) and any("surprise" in p for p in problems)
    assert cp.ranker_problems(POLICY) == []
    assert cp.ranker_settings({"ranker": {"reach_weak": 0.9}})["reach_weak"] == 0.55    # weak above strong: both reset


def test_the_documented_ranker_section_is_exactly_the_defaults():
    import yaml
    doc = cp.__doc__
    block = doc[doc.index("    ranker:"):]
    block = block[:block.index("\n\n")]
    shown = yaml.safe_load("\n".join(line[4:] for line in block.splitlines()))["ranker"]
    assert shown["weights"] == cp.DEFAULT_WEIGHTS and cp.ranker_problems({"ranker": shown}) == []
    assert cp.ranker_settings({"ranker": shown}) == cp.ranker_settings({})


def test_a_ranker_section_in_the_live_policy_is_used_in_full():
    from engine import quant_pricing as qp
    assert cp.ranker_problems(qp.pilot_policy()) == []          # a key the ranker would ignore (a misspelt weight) fails here


def test_score_reads_the_active_policy_when_none_is_given(monkeypatch):
    monkeypatch.setattr(cp, "_policy", lambda: {**POLICY, "ranker": {"weights": {"contact_safe": 9}}})
    assert cp.score(item(email_verdict=SAFE))["parts"]["contact"] == 9


def test_the_verdict_constants_match_the_verifier():
    from engine import email_verifier as ev
    assert (cp.SAFE, cp.CATCH_ALL, cp.INVALID, cp.FAIL_CLOSED) == (ev.SAFE, ev.CATCH_ALL, ev.INVALID, ev.FAIL_CLOSED)


# -- rerank_queue -----------------------------------------------------------------------------------------------------------------------
STREETS = ("10 Example St", "20 Sample Ave", "30 Test Rd", "40 Demo Ln", "50 Mock Ct", "60 Trial Way")


def queue_doc():
    return {
        "generated_at": "2026-12-03T12:00:00Z", "skip": ["skip-me"], "hold": ["RP-HELD", "pool@example.com"], "use_alternates": [],
        "items": [
            {"id": "RP-1", "source": "research_pack", "street": STREETS[0], "to": "one@example-realty.com", "subject": STREETS[0], "zip": "43205",
             "state": "OH", "city": "Columbus", "market": "Columbus", "ask": 120_000, "email_verdict": SAFE, "body": "Hi,\n\nStill available?",
             "boost": 55, "status": "queued", "added": "2026-12-01T15:00:00Z", "underwriting": {"reach": 0.8, "viable": True}},
            {"id": "FLS-1", "source": "free_lead_sourcing", "street": STREETS[1], "to": "two@example-realty.com", "subject": STREETS[1],
             "zip": "43207", "state": "OH", "city": "Columbus", "market": "Columbus", "ask": 210_000, "email_verdict": SAFE, "boost": 40,
             "status": "queued", "body": "Hi,\n\nStill available?", "audit": {"raw": {"details": [{"category": "x", "text": ["Days on Market: 80"]}]}}},
            {"id": "RP-HELD", "source": "research_pack", "street": STREETS[2], "to": "three@example-realty.com", "subject": STREETS[2],
             "zip": "43205", "state": "OH", "ask": 90_000, "email_verdict": SAFE, "boost": 45, "status": "queued", "body": "Hi"},
            {"id": "RP-SENT", "source": "research_pack", "street": STREETS[3], "to": "four@example-realty.com", "subject": STREETS[3],
             "zip": "43205", "state": "OH", "ask": 90_000, "email_verdict": SAFE, "boost": 45, "status": "queued", "body": "Hi"},
            {"id": "FLS-DEAD", "source": "free_lead_sourcing", "street": STREETS[4], "to": "five@example-realty.com", "subject": STREETS[4],
             "zip": "43205", "state": "OH", "ask": 90_000, "boost": 30, "status": "dead", "body": "Hi"},
            {"id": "SN-1", "source": "listing_sniper", "street": STREETS[5], "to": "six@example-realty.com", "subject": STREETS[5], "zip": "43205",
             "state": "OH", "ask": 90_000, "boost": 110, "status": "queued", "body": "Hi"},
            {"id": "7", "street": "70 Legacy Pl", "to": "seven@example-realty.com", "subject": "70 Legacy Pl", "state": "OH", "ask": 80_000,
             "body": "Hi"},
        ],
    }


def seed(na, tmp_path, monkeypatch):
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "ceo_state"))
    monkeypatch.setenv("BUYER_SOURCING_STATE_DIR", str(tmp_path / "buyer_sourcing"))   # queue_ops rerank reads the repeat company buyers:
    monkeypatch.setenv("BUYER_SOURCING_DATA_DIR", str(tmp_path / "data"))              # an empty scratch cache, never the real one
    from engine import free_lead_sourcing as fls
    monkeypatch.setattr(fls, "_REPEAT_ROWS", None)                  # ... and the process's own copy of them comes back after the test
    (tmp_path / "ceo_state").mkdir(exist_ok=True)
    (tmp_path / "ceo_state" / "verified_buyers.json").write_text(json.dumps({"buyers": registry_rows()}))
    na.atomic_write_json(na.QUEUE_PATH, queue_doc())
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": partner_rows(), "skip": [], "hold": []})
    na.atomic_write_json(na.STATE_PATH, {"sends": [{"item": "RP-SENT", "status": "sent", "to": "four@example-realty.com",
                                                    "subject": STREETS[3], "timestamp": "2026-12-02T15:00:00Z"}]})
    monkeypatch.setattr(cp, "_policy", lambda: POLICY)


RANK_FIELDS = ("boost", "close_score", "close_reasons")


def test_rerank_sets_only_the_three_fields_on_unsent_items_of_the_two_sources(na, tmp_path, monkeypatch):
    seed(na, tmp_path, monkeypatch)
    before = na.read_json(na.QUEUE_PATH, {})
    res = cp.rerank_queue(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    assert res["written"] is True and res["changed"] == 3 and res["scored"] == 3
    assert (res["skipped_sent"], res["skipped_done"], res["skipped_other_source"]) == (1, 1, 2)
    assert {k: v for k, v in after.items() if k != "items"} == {k: v for k, v in before.items() if k != "items"}     # hold, skip, the rest
    by_id = {i["id"]: i for i in after["items"]}
    for old in before["items"]:
        new = by_id[old["id"]]
        changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        if old["id"] in ("RP-1", "FLS-1", "RP-HELD"):
            assert changed <= set(RANK_FIELDS) and "close_score" in changed, old["id"]
            assert new["boost"] == new["close_score"] and new["close_reasons"]
        else:
            assert changed == set(), old["id"]                       # sent, dead, the sniper's and the legacy item: untouched
    assert [i["id"] for i in after["items"]] == [i["id"] for i in before["items"]]     # the order of the file never changes
    assert by_id["RP-1"]["close_score"] > by_id["FLS-1"]["close_score"]
    assert any("verified cash buyer" in r for r in by_id["RP-1"]["close_reasons"])
    assert res["buyer_zips"] == 4 and res["registry"] == "ok" and res["partners"] == "ok"      # Columbus' two and Dayton's two


def test_a_dry_rerank_writes_nothing_and_a_second_run_changes_nothing(na, tmp_path, monkeypatch):
    seed(na, tmp_path, monkeypatch)
    raw = na.QUEUE_PATH.read_bytes()
    dry = cp.rerank_queue(NOW, dry=True)
    assert dry["dry"] is True and dry["written"] is False and dry["changed"] == 3 and na.QUEUE_PATH.read_bytes() == raw
    cp.rerank_queue(NOW)
    once = na.QUEUE_PATH.read_bytes()
    again = cp.rerank_queue(NOW)
    assert again["written"] is False and again["changed"] == 0 and again["unchanged"] == 3 and na.QUEUE_PATH.read_bytes() == once


def test_rerank_rereads_the_queue_inside_the_queue_lock_and_writes_atomically(na, tmp_path, monkeypatch):
    seed(na, tmp_path, monkeypatch)
    took, wrote = [], []
    real_lock, real_write = na.file_lock, na.atomic_write_json

    @contextlib.contextmanager
    def spy(name, timeout=20.0):
        took.append(name)
        with real_lock(name, timeout):
            if name == "queue" and len(took) == 1:                    # another writer lands AFTER the lock was asked for, before the read
                doc = na.read_json(na.QUEUE_PATH, {})
                doc["hold"] = [*doc["hold"], "late-hold"]
                real_write(na.QUEUE_PATH, doc)
            yield
    monkeypatch.setattr(na, "file_lock", spy)
    monkeypatch.setattr(na, "atomic_write_json", lambda path, data: wrote.append(path) or real_write(path, data))
    cp.rerank_queue(NOW)
    assert took[0] == "queue" and wrote == [na.QUEUE_PATH]
    assert "late-hold" in na.read_json(na.QUEUE_PATH, {})["hold"]           # the other writer's hold survived


def test_rerank_counts_never_name_a_street_an_address_or_a_price(na, tmp_path, monkeypatch):
    seed(na, tmp_path, monkeypatch)
    shown = json.dumps(cp.rerank_queue(NOW, dry=True))
    for secret in (*STREETS, "example-realty.com", "120,000", "120000", "210000"):
        assert secret not in shown


def test_rerank_stops_without_writing_when_the_sender_state_is_damaged(na, tmp_path, monkeypatch):
    seed(na, tmp_path, monkeypatch)
    raw = na.QUEUE_PATH.read_bytes()
    monkeypatch.setattr(na, "load_state", lambda: (_ for _ in ()).throw(RuntimeError("state damaged")))
    with pytest.raises(RuntimeError):
        cp.rerank_queue(NOW)
    assert na.QUEUE_PATH.read_bytes() == raw


def test_rerank_with_no_queue_file_creates_nothing(na, tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "_policy", lambda: POLICY)
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "none"))
    res = cp.rerank_queue(NOW)
    assert res["items"] == 0 and res["written"] is False and not na.QUEUE_PATH.exists() and res["registry"] == "missing"


# -- queue_ops rerank -------------------------------------------------------------------------------------------------------------------
def _qops():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import queue_ops
        return importlib.reload(queue_ops)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_queue_ops_rerank_is_a_dry_run_unless_apply(na, tmp_path, monkeypatch, capsys):
    seed(na, tmp_path, monkeypatch)
    qo = _qops()
    raw = na.QUEUE_PATH.read_bytes()
    assert qo.main(["rerank"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("(dry run: nothing written) scored 3 of 7") and "changed 3" in out and na.QUEUE_PATH.read_bytes() == raw
    assert qo.main(["rerank", "--apply"]) == 0
    assert capsys.readouterr().out.startswith("written: scored 3 of 7") and na.QUEUE_PATH.read_bytes() != raw
    assert qo.main(["rerank", "--apply", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["changed"] == 0 and shown["unchanged"] == 3 and shown["tiers"]["A"] + shown["tiers"]["B"] + shown["tiers"]["C"] + shown["tiers"]["D"] == 3
    assert not any(s in json.dumps(shown) for s in STREETS)


def test_queue_ops_rerank_failures_are_one_plain_line(na, tmp_path, monkeypatch, capsys):
    seed(na, tmp_path, monkeypatch)
    qo = _qops()
    raw = na.QUEUE_PATH.read_bytes()
    monkeypatch.setattr(cp, "rerank_queue", lambda now, dry=False, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert qo.main(["rerank"]) == 2 and "RuntimeError" in capsys.readouterr().err
    monkeypatch.setattr(cp, "rerank_queue", lambda now, dry=False, **kw: (_ for _ in ()).throw(TimeoutError("the queue lock is held")))
    assert qo.main(["rerank", "--apply"]) == 2 and "the queue lock is held" in capsys.readouterr().err
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", None)        # the repeat company buyers can't be read: nothing is scored
    assert qo.main(["rerank", "--apply"]) == 2 and "repeat company buyers" in capsys.readouterr().err
    monkeypatch.setitem(sys.modules, "engine.close_probability", None)
    assert qo.main(["rerank"]) == 2 and "could not be loaded" in capsys.readouterr().err
    assert na.QUEUE_PATH.read_bytes() == raw


def test_queue_ops_rerank_scores_with_the_repeat_company_buyers_the_hooks_count(na, tmp_path, monkeypatch, capsys):
    """The refill and the hooks (engine/free_lead_sourcing.rerank) count the repeat company buyers in buyer density: so does this command,
    or each run would turn back the other's boosts."""
    seed(na, tmp_path, monkeypatch)
    from engine import free_lead_sourcing as fls
    rows = [{"entity": f"SAMPLE REPEAT {n} LLC", "market": "columbus", "state": "OH", "zips": ["43205"], "purchases": 3} for n in ("A", "B", "C")]
    monkeypatch.setattr(fls, "_repeat_buyer_rows", lambda refresh=False: [dict(r) for r in rows])
    qo = _qops()
    assert fls.rerank(NOW).get("reranked") == 3                            # the hook scores first ...
    res = qo.op_rerank(NOW, apply=True)
    assert res["changed"] == 0 and res["unchanged"] == 3 and res["repeat_buyers"] == 3    # ... and the command agrees with every boost
    by_id = {i["id"]: i for i in na.read_json(na.QUEUE_PATH, {})["items"]}
    assert any("4 verified cash buyer(s) cover ZIP 43205" in r for r in by_id["RP-1"]["close_reasons"])
    assert cp.rerank_queue(NOW, dry=True)["changed"] == 2                  # without those buyers RP-1 and RP-HELD (43205) would flip back
    monkeypatch.setattr(na, "now_et", lambda: NOW)
    assert qo.main(["rerank"]) == 0 and "repeat company buyers 3" in capsys.readouterr().out
