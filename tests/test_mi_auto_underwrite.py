"""Michigan open-data + listing-text underwriter (scripts/mi_auto_underwrite.py): the comp filter, the demolition / retail kills, the ladder, the model-JSON checks, the queue write
(lock, protected fields), the automatic hold of kills, the agent-photo reader, the Google-free guarantees (no request to Google, no Google cache files, `streetview_url` is only a
link), the dry run's silence and the batch bookkeeping. Invented streets and numbers, fake feature servers, a fake Anthropic transport, a tmp queue and a tmp cache. No network."""
from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import socket
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 11, 28)
FAKE_ANTHROPIC = "sk-ant-api03-FAKEFAKEFAKEFAKE0123456789"


@pytest.fixture()
def uw(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import national_autopilot as na
        import queue_ops as qo  # noqa: F401
        import mi_auto_underwrite as mod
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    drops = tmp_path / "drops"
    drops.mkdir()
    monkeypatch.setattr(na, "DROPS", drops)
    monkeypatch.setattr(na, "QUEUE_PATH", drops / "national_send_queue.json")
    monkeypatch.setattr(na, "PARTNER_QUEUE_PATH", drops / "partner_outreach_queue.json")
    cache = tmp_path / "cache"
    monkeypatch.setattr(mod, "CACHE_DIR", cache)
    monkeypatch.setattr(mod, "ATTEMPTS_PATH", cache / "mi_uw_attempts.json")
    monkeypatch.setattr(mod, "BATCH_STATE_PATH", cache / "mi_uw_batch.json")
    monkeypatch.setattr(mod, "ATTACH_ROOT", tmp_path / "attachments")
    monkeypatch.setattr(mod, "TRANSPORT", None)
    monkeypatch.setattr(mod, "BATCH_SENDER", None)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    mod.na_for_tests = na
    return mod


# ---------------------------------------------------------------------------------------------------------------------------------
# builders (invented data)
# ---------------------------------------------------------------------------------------------------------------------------------
DESC = "Dated duplex sold as-is, needs updating. Call 313-555-0101 or agent@example.com."


def item(i="T1", *, city="Detroit", ask=100000, desc=DESC, **over):
    base = {"id": i, "state": "MI", "status": "queued", "tier": "S", "city": city, "zip": "48201", "street": "100 Example St", "address": f"100 Example St, {city}, MI 48201",
            "ask": ask, "to": "agent@example.com", "agent_name": "Pat Sample", "subject": "100 Example St", "body": "hello",
            "audit": {"raw": {"description": {"text": desc}, "details": [{"category": "Building", "text": ["Year Built: 1925", "Roof: Asphalt", "Directions: turn left at the bank"]},
                                                                      {"category": "Private Data", "text": ["Listing Agreement: Exclusive"]}]}}}
    base.update(over)
    return base


def write_queue(uw, items, **extra):
    doc = {"generated_at": "x", "items": items, "hold": ["A-1"], "holds_log": [], **extra}
    uw.na_for_tests.QUEUE_PATH.write_text(json.dumps(doc), encoding="utf-8")
    return doc


def read_queue(uw):
    return json.loads(uw.na_for_tests.QUEUE_PATH.read_text(encoding="utf-8"))


SUBJ = {"parcel_id": "P-1", "street_number": 100, "street_name": "EXAMPLE", "address": "100 EXAMPLE", "property_class": "401", "total_floor_area": 1100,
        "year_built": 1925, "_lat": 42.3500, "_lng": -83.1000}


def comp(pid, price, area=1100, dlat=0.002, days=90, cls="401", **over):
    d = (TODAY - timedelta(days=days)).isoformat()
    row = {"parcel_id": pid, "address": f"{pid} COMPTON AVE", "property_class": cls, "total_floor_area": area, "sale_date": d, "amt_sale_price": price,
           "_lat": 42.3500 + dlat, "_lng": -83.1000}
    row.update(over)
    return row


def three_comps():
    return [comp("C1", 110000), comp("C2", 121000, dlat=0.003), comp("C3", 132000, dlat=0.004)]


def six_comps():
    """Six valid comps, $100-$120 a sqft, median $110 -> ARV 121,000 on a 1,100 sqft subject (enough to VERIFY a single-family ARV)."""
    return [*three_comps(), comp("C4", 115500, dlat=0.005, days=100), comp("C5", 126500, dlat=0.006, days=110), comp("C6", 121000, dlat=0.007, days=120)]


def score(n, note="ok"):
    return {"score": n, "notes": note}


GOOD_VISION = {"roof": score(2, "worn shingles"), "windows": score(1), "siding": score(2, "faded"), "board_ups": score(0, "none"), "interior": score(2, "dated"),
               "systems": score(2, "older furnace"), "rehab_tier": "medium", "retail_condition": False, "confidence": "medium", "evidence_notes": "listing says as-is",
               "summary": "Dated but sound house."}


def vision(**over):
    v = json.loads(json.dumps(GOOD_VISION))
    v.update(over)
    return v


def fixture(uw, **over):
    entry = {"subject": dict(SUBJ), "comps": six_comps(), "demolition": None, "photos": 0, "vision": vision()}
    entry.update(over)
    return uw.FixtureBackend({"items": {"T1": entry}})


# ---------------------------------------------------------------------------------------------------------------------------------
# distance and the comp filter
# ---------------------------------------------------------------------------------------------------------------------------------
def test_haversine_one_degree_of_latitude_is_about_69_miles(uw):
    assert uw.haversine_miles(42.0, -83.0, 43.0, -83.0) == pytest.approx(69.1, abs=0.3)
    assert uw.haversine_miles(42.0, -83.0, 42.0, -83.0) == 0


SUBJECT = {"parcel_id": "P-1", "lat": 42.35, "lng": -83.10, "sqft": 1000}


def kept(uw, cands):
    comps, drops = uw.filter_comps(SUBJECT, cands, TODAY)
    return {c["address"].split()[0].upper() for c in comps}, drops


def test_nominal_deeds_are_dropped(uw):
    ids, drops = kept(uw, [comp("N1", 100, area=1000), comp("N2", 499, area=1000), comp("G1", 500, area=1000), comp("G2", 90000, area=1000)])
    assert ids == {"G2"}
    assert "N1" not in ids and "N2" not in ids and drops["nominal_deed"] == 2
    # $500 is the boundary: at 500 the price passes the nominal test and fails the renovated $/sqft floor instead
    assert "G1" not in ids and drops["not_renovated_ppsf"] == 1


def test_bulk_package_deeds_are_dropped_even_when_one_parcel_is_outside_the_size_band(uw):
    pkg_a = comp("B1", 90000, area=1000)
    pkg_b = comp("B2", 90000, area=3000)                                        # same price, same day, 2+ parcels: a package deed
    ok = comp("OK1", 95000, area=1000)
    ids, drops = kept(uw, [pkg_a, pkg_b, ok])
    assert ids == {"OK1"} and drops["bulk_deed"] == 2
    other_day = comp("B3", 90000, area=1000, days=200)                          # same price, different day: not a package
    ids2, _ = kept(uw, [pkg_a, other_day])
    assert ids2 == {"B1", "B3"}


def test_square_footage_band_is_plus_minus_twenty_five_percent(uw):
    cands = [comp("S1", 95000, area=750), comp("S2", 95100, area=1250, dlat=0.0021), comp("S3", 95200, area=749, dlat=0.0022), comp("S4", 95300, area=1251, dlat=0.0023),
             comp("S5", 96000, area=1000, dlat=0.0024)]
    ids, drops = kept(uw, cands)
    assert ids == {"S1", "S2", "S5"} and drops["sqft_band"] == 2


def test_radius_is_three_quarters_of_a_mile_and_widens_to_one_only_for_a_thin_pool(uw):
    near = comp("R1", 95000, area=1000, dlat=0.0105)                           # ~0.72 mi
    far = comp("R2", 95001, area=1000, dlat=0.0115)                            # ~0.79 mi
    ids, drops = kept(uw, [near, far])
    assert ids == {"R1", "R2"} and drops["radius_widened"] == 1                # fewer than 6 inside 0.75 mi: the ring out to 1.0 mi joins
    beyond = comp("R3", 95002, area=1000, dlat=0.0150)                         # ~1.04 mi: never
    ids2, drops2 = kept(uw, [near, far, beyond])
    assert ids2 == {"R1", "R2"} and drops2["radius"] == 1
    full = [comp(f"N{i}", 96000 + i * 10, area=1000, dlat=0.0005 * i) for i in range(1, 7)]       # six inside 0.75 mi: the ring is not used
    ids3, drops3 = kept(uw, full + [far])
    assert ids3 == {f"N{i}" for i in range(1, 7)} and "radius_widened" not in drops3


def test_lenders_land_banks_and_public_bodies_are_not_arms_length_comps(uw):
    base = [comp("A1", 95000, area=1000, dlat=0.001), comp("A2", 96000, area=1000, dlat=0.002)]
    owned = []
    for i, who in enumerate(["DETROIT LAND BANK AUTHORITY", "WELLS FARGO BANK NA", "WAYNE COUNTY TREASURER", "US BANK TRUST", "SECRETARY OF HOUSING AND URBAN DEV", "NATIONSTAR MORTGAGE LLC"]):
        row = comp(f"L{i}", 97000 + i * 100, area=1000, dlat=0.0031 + i * 0.0001)
        row["taxpayer_1"] = who
        owned.append(row)
    llc = comp("LLC", 98000, area=1000, dlat=0.0045)
    llc["taxpayer_1"] = "SMITH PROPERTY HOLDINGS LLC"
    ids, drops = kept(uw, base + owned + [llc])
    assert ids == {"A1", "A2", "LLC"} and drops["institutional_owner"] == 6


def test_recency_uses_the_whole_eighteen_month_window_and_never_more(uw):
    fresh = [comp(f"F{i}", 95000 + i * 1000, area=1000, dlat=0.001 * i, days=100) for i in range(1, 4)]
    older = comp("O1", 99000, area=1000, dlat=0.0005, days=14 * 30)            # 14 months
    ids, _ = kept(uw, fresh + [older])
    assert ids == {"F1", "F2", "F3", "O1"}                                     # no 12-month preference: a bigger pool fits the calibration deals better (5.8% vs 14.2%)
    too_old = comp("X1", 99000, area=1000, days=19 * 30)
    ids3, drops3 = kept(uw, fresh[:2] + [too_old])
    assert "X1" not in ids3 and drops3["recency"] == 1


def test_class_subject_and_renovated_floor_are_enforced(uw):
    cands = [comp("P-1", 95000, area=1000), comp("K1", 95000, area=1000, cls="402"), comp("K2", 40000, area=1000, dlat=0.0031), comp("K3", 95500, area=1000, dlat=0.0032)]
    ids, drops = kept(uw, cands)
    assert ids == {"K3"} and drops["subject"] == 1 and drops["class"] == 1 and drops["not_renovated_ppsf"] == 1


def test_a_pool_of_six_or_more_uses_the_configured_percentile_and_a_thin_pool_the_median(uw, monkeypatch):
    pool = [{"sold_price": 80000 + 10000 * i, "sqft": 1000} for i in range(6)]          # $80K .. $130K, 1,000 sqft each
    assert uw.arv_from_comps(pool, 1000) == 105000                                       # default ARV_PERCENTILE 0.50 = median
    monkeypatch.setattr(uw, "ARV_PERCENTILE", 0.75)
    assert uw.arv_from_comps(pool, 1000) == 117500                                       # linear 75th percentile of 80, 90 .. 130K
    assert uw.arv_from_comps(pool[:5], 1000) == 100000                                   # five comps: median, whatever the percentile


def test_arv_uses_the_whole_pool_but_the_queue_keeps_only_the_nearest_eight(uw):
    many = [comp(f"M{i}", 90000 + 1000 * i, area=1000, dlat=0.0005 * (i + 1)) for i in range(12)]
    comps, _ = uw.filter_comps(SUBJECT, many, TODAY)
    assert len(comps) == 12                                                              # the pool is whole; prepare() slices MAX_COMPS_KEPT for storage
    fx = uw.FixtureBackend({"items": {"T1": {"subject": {"parcel_id": "P-1", "_lat": 42.35, "_lng": -83.1, "property_class": "401", "total_floor_area": 1000, "year_built": 1925,
                                              "building_style": "Single Family"}, "comps": many, "demolition": None, "photos": 0, "vision": vision()}}})
    prep = uw.prepare({"id": "T1", "street": "1 Test St", "city": "Detroit", "zip": "48205", "ask": 80000, "description": "as-is investor special"}, fx, TODAY)
    assert prep.context["pool_n"] == 12 and len(prep.context["comps"]) == uw.MAX_COMPS_KEPT
    assert prep.context["pool_arv"] == uw.arv_from_comps(comps, 1000)


def test_arv_is_median_ppsf_times_sqft_capped_at_the_top_comp(uw):
    comps = [{"sold_price": 110000, "sqft": 1000}, {"sold_price": 121000, "sqft": 1000}, {"sold_price": 132000, "sqft": 1000}]
    assert uw.arv_from_comps(comps, 1000) == 121000
    assert uw.arv_from_comps(comps, 1200) == 132000                            # 145,200 capped at the highest comp price
    assert uw.arv_from_comps([], 1000) is None


# ---------------------------------------------------------------------------------------------------------------------------------
# the ladder
# ---------------------------------------------------------------------------------------------------------------------------------
def test_ladder_matches_the_worked_example(uw):
    assert uw.ladder(205000, 25000, 189900) == {"buyer_max": 118000, "opening": 103000, "ceiling": 110000, "lowball_guard": False}


def test_ladder_caps_and_guards(uw):
    assert uw.ladder(205000, 25000, 189900, cash_buyer_max=100000)["buyer_max"] == 100000
    assert uw.ladder(205000, 25000, 189900, cash_buyer_max=150000)["buyer_max"] == 118000     # the cap only ever lowers
    low = uw.ladder(205000, 25000, 300000)
    assert low["opening"] == 103000 and low["lowball_guard"] is True                           # 103,000 < 50% of 300,000
    cheap_ask = uw.ladder(205000, 25000, 100000)                                               # opening can never pass 90% of the ask; ceiling never the ask
    assert cheap_ask["opening"] == 90000 and cheap_ask["ceiling"] == 100000
    dead = uw.ladder(50000, 40000, 100000)
    assert dead["buyer_max"] == 0 and dead["opening"] is None and dead["ceiling"] is None


def test_a_boundary_lowball_ratio(uw):
    assert uw.ladder(205000, 25000, 230000)["lowball_guard"] is True       # opening 103,000 is 44.8% of the ask
    assert uw.ladder(205000, 25000, 200000)["lowball_guard"] is False      # 51.5%


def test_floor_helpers(uw):
    assert uw.floor_1000(118499.99) == 118000 and uw.floor_to(103499, 500) == 103000 and uw.ceil_to(38501, 500) == 39000 and uw.ceil_to(38500, 500) == 38500


# ---------------------------------------------------------------------------------------------------------------------------------
# rehab: the model chooses a scope, the code prices it
# ---------------------------------------------------------------------------------------------------------------------------------
def test_rehab_is_scope_psf_times_sqft_plus_fixed_items_for_light_and_medium_only(uw):
    zero = dict.fromkeys(uw.SCORE_KEYS, 0)
    assert uw.rehab_dollars("medium", 1100, zero) == 38500
    assert uw.rehab_dollars("medium", 1100, {**zero, "roof": 4}) == 38500 + 9000
    assert uw.rehab_dollars("light", 1000, {**zero, "roof": 4, "windows": 5, "siding": 4}) == 15000 + 9000 + 6000 + 5000
    assert uw.rehab_dollars("heavy", 1000, {**zero, "roof": 5}) == 60000
    assert uw.rehab_dollars("gut", 1000, zero) == 85000
    assert uw.rehab_dollars("light", 100, zero) == uw.MIN_REHAB


def test_the_code_can_raise_the_models_scope_never_lower_it(uw):
    zero = dict.fromkeys(uw.SCORE_KEYS, 0)
    kw = {"photos": 2, "confidence": "high"}
    assert uw.final_scope("light", zero, **kw) == "light"
    assert uw.final_scope("light", {**zero, "roof": 4}, **kw) == "medium"
    assert uw.final_scope("light", {**zero, "interior": 4}, **kw) == "medium"
    assert uw.final_scope("light", {**zero, "systems": 4}, **kw) == "medium"
    assert uw.final_scope("light", {**zero, "board_ups": 3}, **kw) == "medium"
    assert uw.final_scope("light", {**zero, "board_ups": 4}, **kw) == "heavy"
    assert uw.final_scope("light", {**zero, "interior": 5}, **kw) == "heavy" and uw.final_scope("light", {**zero, "systems": 5}, **kw) == "heavy"
    assert uw.final_scope("gut", zero, **kw) == "gut" and uw.final_scope("heavy", {**zero, "roof": 4}, **kw) == "heavy"


def test_text_alone_cannot_prove_a_light_scope(uw):
    zero = dict.fromkeys(uw.SCORE_KEYS, 0)
    assert uw.final_scope("light", zero, photos=0, confidence="medium") == "medium"
    assert uw.final_scope("light", zero, photos=0, confidence="low") == "medium"
    assert uw.final_scope("light", zero, photos=0, confidence="high") == "light"
    assert uw.final_scope("light", zero, photos=1, confidence="low") == "light"
    assert uw.final_scope("heavy", zero, photos=0, confidence="low") == "heavy"


# ---------------------------------------------------------------------------------------------------------------------------------
# the model's JSON
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mutate", [
    lambda v: v.pop("rehab_tier"),
    lambda v: v.update(rehab_tier="rebuild"),
    lambda v: v.update(roof={"score": 6, "notes": "x"}),
    lambda v: v.update(roof={"score": -1, "notes": "x"}),
    lambda v: v.update(roof={"score": True, "notes": "x"}),
    lambda v: v.update(roof={"score": "3", "notes": "x"}),
    lambda v: v.pop("interior"),
    lambda v: v.update(confidence="certain"),
    lambda v: v.update(retail_condition=1),
    lambda v: v.update(summary=None),
    lambda v: v.update(evidence_notes=5),
])
def test_invalid_model_json_is_refused(uw, mutate):
    v = vision()
    mutate(v)
    with pytest.raises(uw.UwError) as e:
        uw.validate_vision(v)
    assert e.value.code == "bad_model_json"
    with pytest.raises(uw.UwError):
        uw.validate_vision("not an object")


def test_retail_next_to_a_failing_element_is_inconsistent(uw):
    with pytest.raises(uw.UwError) as e:
        uw.validate_vision(vision(retail_condition=True, roof=score(4, "bad")))
    assert e.value.code == "inconsistent"
    with pytest.raises(uw.UwError):
        uw.validate_vision(vision(retail_condition=True, interior=score(3)))


def test_model_notes_are_scrubbed_before_they_reach_the_queue(uw):
    ok = uw.validate_vision(vision(summary="Call me at 3135551234 or a@b.com, $90,000 flip http://x.y", roof=score(1, "email x@y.org")))
    assert "313" not in ok["summary"] and "@" not in ok["summary"] and "$" not in ok["summary"] and "http" not in ok["summary"]
    assert "@" not in ok["notes"]["roof"]


# ---------------------------------------------------------------------------------------------------------------------------------
# prepare / finalize
# ---------------------------------------------------------------------------------------------------------------------------------
def test_a_clean_parcel_is_underwritten_and_verified(uw):
    be = fixture(uw, photos=1)
    it = item(ask=100000)
    prep = uw.prepare(it, be, TODAY)
    assert prep.final is None and prep.request["max_tokens"] == uw.MAX_TOKENS and prep.request["effort"] == "medium"
    assert prep.request["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    content = prep.request["messages"][0]["content"]
    assert [b["type"] for b in content].count("image") == 1
    assert "ask" not in prep.facts and "100000" not in json.dumps(prep.facts)                  # the model is never told the ask or any price
    oc = uw.finalize(it, prep, vision(rehab_tier="light", confidence="high"), TODAY)
    f = oc.fields
    assert oc.record_state == "underwritten" and f["arv"] == 121000 and f["rehab"] == 16500
    assert f["buyer_max"] == 68000 and f["opening"] == 53000 and f["ceiling"] == 60000 and f["lowball_guard"] is False
    assert f["arv_verified"] is True and "needs_review" not in f
    assert f["uw_source"] == "mi_auto_underwrite" and f["uw_date"] == "2026-11-28"
    assert len(f["comps"]) == 6 and set(f["comps"][0]) == {"address", "sold_price", "sold_date", "sqft", "distance_mi"}
    assert f["unit_branch"] == "sfh" and f["low_tier_caution"] is False and f["area_ppsf"] == 110.0      # the six sales are also the whole area picture: median $110 a sqft
    assert set(f) <= set(uw.ALLOWED_FIELDS)
    assert "1 agent photo" in f["uw_notes"]


def test_without_photos_the_scope_floor_is_medium_and_notes_say_text_only(uw):
    it = item(ask=100000)
    prep = uw.prepare(it, fixture(uw, photos=0), TODAY)
    assert [b["type"] for b in prep.request["messages"][0]["content"]].count("image") == 0
    f = uw.finalize(it, prep, vision(rehab_tier="light", confidence="high"), TODAY).fields
    assert f["rehab"] == 38500 and "no photos" in f["uw_notes"] and "confidence medium" in f["uw_notes"]
    assert f["arv_verified"] is True                                                          # verification never depends on photos


def test_the_listing_text_reaches_the_model_without_contact_details(uw):
    prep = uw.prepare(item(), fixture(uw), TODAY)
    text = prep.request["messages"][0]["content"][0]["text"]
    assert "sold as-is" in text and "Year Built: 1925" in text
    assert "555-0101" not in text and "agent@example.com" not in text and "turn left" not in text and "Exclusive" not in text


def test_arv_verified_needs_three_valid_comps_and_no_model_call_is_made_without_them(uw):
    be = fixture(uw, comps=three_comps()[:2])
    prep = uw.prepare(item(), be, TODAY)
    assert prep.request is None and prep.final.record_state == "needs_comps"
    f = prep.final.fields
    assert f["arv_verified"] is False and f["needs_review"] is True and "arv" not in f and "opening" not in f
    be2 = fixture(uw, comps=three_comps()[:2] + [comp("N1", 10, dlat=0.0012), comp("N2", 20, dlat=0.0013)])    # two good comps plus two nominal deeds is still two
    assert uw.prepare(item(), be2, TODAY).final.record_state == "needs_comps"


def test_arv_above_two_and_a_half_times_the_ask_is_not_verified_and_below_it_is(uw):
    it = item(ask=40000)
    f = uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields
    assert f["arv"] == 121000 and f["arv_verified"] is False and f["needs_review"] is True      # 121,000 > 2.5 x 40,000
    assert "ARV above 2.5x ask" in f["uw_notes"]
    it = item(ask=70000)                                                                         # 1.73x: the old 1.5x New Jersey gate rejected this; Detroit fixers sell at 2-3x
    assert uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields["arv_verified"] is True
    it = item(ask=48400)                                                                         # exactly 2.5x is still verified
    assert uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields["arv_verified"] is True
    it = item(ask=48000)
    assert uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields["arv_verified"] is False


def test_three_to_five_comps_give_a_number_but_never_verify_it(uw):
    for n in (3, 4, 5):
        it = item(ask=100000)
        oc = uw.finalize(it, uw.prepare(it, fixture(uw, comps=six_comps()[:n]), TODAY), vision(), TODAY)
        f = oc.fields
        assert oc.record_state == "underwritten" and f["arv"] and f["arv_verified"] is False and f["needs_review"] is True
        assert f"only {n} comps (need 6 to verify)" in f["uw_notes"]
    it = item(ask=100000)
    assert uw.finalize(it, uw.prepare(it, fixture(uw, comps=six_comps()), TODAY), vision(), TODAY).fields["arv_verified"] is True


def low_area_sales(n=8):
    """Arm's-length class-401 sales at about $30 a sqft nearby (the kind the $70 renovated floor drops from the comps but not from the area picture)."""
    return [comp(f"L{i}", 33000 + i * 100, dlat=0.0005 * (i + 1), days=40 + i) for i in range(n)]


def test_an_area_whose_median_sale_is_under_45_a_sqft_is_low_tier_caution(uw):
    raw = [*six_comps(), *low_area_sales(8)]                                  # 6 sales near $110 and 8 near $30: the median of all 14 is about $30
    subj = {"parcel_id": "P-1", "lat": 42.35, "lng": -83.1, "sqft": 1100}
    assert uw.area_median_ppsf(subj, raw, TODAY) < 45
    assert uw.area_median_ppsf(subj, six_comps(), TODAY) == pytest.approx(110.0)           # a healthy area is not flagged
    assert uw.area_median_ppsf(subj, six_comps()[:5], TODAY) is None                        # under six sales: too few to call an area
    it = item(ask=100000)
    be = fixture(uw)
    be.data["T1"]["comps"] = raw
    prep = uw.prepare(it, be, TODAY)
    assert prep.context["area_ppsf"] < 45 and prep.context["pool_n"] == 6                  # the $30 sales never became comps
    f = uw.finalize(it, prep, vision(), TODAY).fields
    assert f["low_tier_caution"] is True and f["area_ppsf"] < 45 and "LOW-TIER AREA" in f["uw_notes"] and set(f) <= set(uw.ALLOWED_FIELDS)
    assert f["arv"] == 121000                                                                # a tag, not a haircut
    be2 = fixture(uw)
    f2 = uw.finalize(it, uw.prepare(it, be2, TODAY), vision(), TODAY).fields
    assert f2["low_tier_caution"] is False


DUPLEX = {**SUBJ, "use_code_description": "TWO FAMILY", "building_style": "Two Family Flat"}


def multi(pid, price, area=1100, dlat=0.002, days=90, use="TWO FAMILY", **over):
    return comp(pid, price, area=area, dlat=dlat, days=days, use_code_description=use, building_style="Two Family Flat", **over)


def six_multi():
    return [multi("M1", 66000, dlat=0.004), multi("M2", 77000, dlat=0.005), multi("M3", 88000, dlat=0.006, use="THREE FAMILY"), multi("M4", 99000, dlat=0.007, use="INCOME BUNGALOW"),
            multi("M5", 110000, dlat=0.008), multi("M6", 121000, dlat=0.009)]


@pytest.mark.parametrize("row,expected", [
    ({"use_code_description": "TWO FAMILY"}, True), ({"use_code_description": "THREE FAMILY"}, True), ({"use_code_description": "FOUR FAMILY"}, True),
    ({"use_code_description": "INCOME BUNGALOW"}, True), ({"building_style": "Two Family Flat", "use_code_description": "SINGLE FAMILY"}, True), ({"building_style": "Large Flats"}, True),
    ({"use_code_description": "SINGLE FAMILY", "building_style": "Single Family"}, False), ({"use_code_description": "HALF DUPLEX", "building_style": "1/2 Duplex"}, False),
    ({}, False)])
def test_two_to_four_unit_parcels_are_recognised_by_use_code_or_building_style(uw, row, expected):
    assert uw.is_multi_family(row) is expected


def test_a_duplex_takes_the_multi_branch_80th_percentile_over_one_and_a_half_miles_and_is_never_verified(uw):
    be = fixture(uw, subject=dict(DUPLEX), comps=[], comps_multi=six_multi())
    it = item(ask=60000)
    prep = uw.prepare(it, be, TODAY)
    assert prep.final is None and prep.context["unit_branch"] == "multi" and prep.context["pool_n"] == 6
    ppsf = sorted([60.0, 70.0, 80.0, 90.0, 100.0, 110.0])
    assert prep.context["pool_arv"] == int(round(uw.percentile(ppsf, 0.80) * 1100 / 500.0) * 500) == 110000    # 80th percentile of $60-$110 = $100/sqft x 1,100, nearest $500
    oc = uw.finalize(it, prep, vision(), TODAY)
    f = oc.fields
    assert f["unit_branch"] == "multi" and f["arv_verified"] is False and f["needs_review"] is True and f["arv"] == 110000
    assert "low_tier_caution" not in f and "2-4 unit house" in f["uw_notes"]
    ok_ask = item(ask=39000)                                                                     # even an ARV far inside any ask multiple is never verified for a duplex
    assert uw.finalize(ok_ask, uw.prepare(ok_ask, be, TODAY), vision(), TODAY).fields["arv_verified"] is False


def test_the_multi_branch_filters_unit_type_radius_size_and_has_no_renovated_floor(uw):
    subj = {"parcel_id": "P-1", "lat": 42.35, "lng": -83.1, "sqft": 1100}
    far_ok = multi("F1", 70000, dlat=0.021)                                    # about 1.45 mi north: inside 1.5
    too_far = multi("F2", 70000, dlat=0.023, days=91)                          # about 1.6 mi: out
    sfh = comp("S1", 91000, dlat=0.004, use_code_description="SINGLE FAMILY", building_style="Single Family")
    big = multi("B1", 90000, area=1500, dlat=0.004)
    cheap = multi("K1", 55000, dlat=0.004, days=95)                            # $50 a sqft: below the single-family $70 floor, kept here
    old = multi("O1", 80000, dlat=0.004, days=700)
    nominal = multi("N1", 100, dlat=0.004)
    pool, drops = uw.filter_multi_comps(subj, [far_ok, too_far, sfh, big, cheap, old, nominal], TODAY)
    assert {c["address"].split()[0] for c in pool} == {"F1", "K1"}
    assert drops["radius"] == 1 and drops["not_multi"] == 1 and drops["sqft_band"] == 1 and drops["recency"] == 1 and drops["nominal_deed"] == 1
    sfh_pool, _ = uw.filter_comps(subj, [cheap], TODAY)
    assert sfh_pool == []                                                       # the single-family selector's $70 floor still drops it
    assert uw.MULTI_RADIUS_MILES == 1.5 and uw.MULTI_PERCENTILE == 0.80 and uw.MULTI_MIN_COMPS == 6


def test_a_duplex_with_fewer_than_six_multi_comps_needs_comps_and_makes_no_model_call(uw):
    be = fixture(uw, subject=dict(DUPLEX), comps=[], comps_multi=six_multi()[:5])
    prep = uw.prepare(item(), be, TODAY)
    assert prep.request is None and prep.final.record_state == "needs_comps" and "never auto-priced" in prep.final.notes
    assert prep.final.fields["arv_verified"] is False and prep.final.fields["needs_review"] is True and "arv" not in prep.final.fields


def test_the_live_backend_asks_the_server_for_multi_unit_parcels_within_one_and_a_half_miles(uw):
    be = live({"parcels": [multi("M1", 90000)]}, uw)
    rows = be.comps_multi({"lat": 42.35, "lng": -83.1}, date(2025, 6, 1))
    p = be.fx.calls[0][1]
    assert len(rows) == 1 and p["distance"] == 2414 and "use_code_description IN ('TWO FAMILY','THREE FAMILY','FOUR FAMILY','INCOME BUNGALOW')" in p["where"]
    assert "'Two Family Flat'" in p["where"] and "property_class='401'" in p["where"] and "DATE '2025-06-01'" in p["where"]
    assert "use_code_description" in be.PARCEL_FIELDS and "use_code" in be.PARCEL_FIELDS and "taxpayer_1" in be.PARCEL_FIELDS



def test_the_new_queue_fields_are_allowed_and_the_new_states_are_known(uw):
    assert {"low_tier_caution", "area_ppsf", "unit_branch"} <= set(uw.ALLOWED_FIELDS)
    assert {"under_contract", "off_market"} <= set(uw.RECORD_STATES) and set(uw.OPERATOR_STATES) == {"under_contract", "dead_retail", "off_market"}


def test_a_lowball_ladder_is_flagged_for_review(uw):
    it = item(ask=160000)
    f = uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields
    assert f["lowball_guard"] is True and f["needs_review"] is True and f["arv_verified"] is True


@pytest.mark.parametrize("kind", ["emergency", "pipeline_open", "contracted", "completed"])
def test_demolition_layers_kill_the_parcel(uw, kind):
    prep = uw.prepare(item(), fixture(uw, demolition=kind), TODAY)
    assert prep.request is None and prep.final.record_state == "demo_kill"
    f = prep.final.fields
    assert f["arv_verified"] is False and f["needs_review"] is True
    assert not ({"arv", "rehab", "buyer_max", "opening", "ceiling", "comps"} & set(f))


class NoCompsBackend(object):
    """A backend that fails the test if comps are requested (a kill decided from the text must not spend open-data requests)."""

    def __init__(self, inner):
        self.inner = inner

    def comps(self, *a, **k):
        raise AssertionError("comps requested for an item the listing text already killed")

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_retail_listing_wording_kills_before_any_comp_request(uw):
    it = item(desc="Fully renovated and move-in ready! New kitchen, new roof.")
    prep = uw.prepare(it, NoCompsBackend(fixture(uw)), TODAY)
    assert prep.final.record_state == "dead_retail" and prep.request is None
    assert prep.final.fields["arv_verified"] is False and prep.final.fields["needs_review"] is True and not ({"arv", "opening"} & set(prep.final.fields))


def test_distress_words_save_a_listing_that_also_says_renovated(uw):
    it = item(desc="Fully renovated kitchen but the rest is sold as-is, needs work.")
    prep = uw.prepare(it, fixture(uw), TODAY)
    assert prep.final is None and prep.request is not None


def test_weaker_wording_is_left_to_the_model(uw):
    assert uw.retail_wording("A well maintained, updated bungalow") is False
    assert uw.retail_wording("Turnkey rental, pristine inside") is True
    assert uw.retail_wording("turnkey, but sold as-is") is False
    assert uw.retail_wording("") is False


def test_a_retail_reading_by_the_model_is_dead_retail(uw):
    it = item()
    prep = uw.prepare(it, fixture(uw), TODAY)
    clean = vision(retail_condition=True, roof=score(0), windows=score(0), siding=score(1), interior=score(1), systems=score(1), rehab_tier="light", confidence="high")
    oc = uw.finalize(it, prep, clean, TODAY)
    assert oc.record_state == "dead_retail" and oc.fields["arv_verified"] is False and oc.fields["needs_review"] is True
    assert not ({"arv", "buyer_max", "opening", "ceiling"} & set(oc.fields))


def test_outside_detroit_is_needs_comps_with_no_lookup_at_all(uw):
    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"{name} must not be called for a suburb")
    prep = uw.prepare(item(city="Warren"), Boom(), TODAY)
    assert prep.final.record_state == "needs_comps" and prep.final.fields["arv_verified"] is False and "arv" not in prep.final.fields
    assert "streetview_url" not in prep.final.fields


def test_an_unmatched_subject_is_needs_data_without_a_link(uw):
    be = fixture(uw)
    be.data["T1"]["subject"] = None
    prep = uw.prepare(item(), be, TODAY)
    assert prep.final.record_state == "needs_data" and "streetview_url" not in prep.final.fields


def test_missing_area_falls_back_to_the_listing_or_stops(uw):
    no_area = {**SUBJ, "total_floor_area": None}
    assert uw.prepare(item(), fixture(uw, subject=no_area), TODAY).final.record_state == "needs_data"
    audit = {"raw": {"description": {"text": DESC}, "details": [{"text": ["Total Square Feet Living: 1,100"]}]}}
    prep = uw.prepare(item(audit=audit), fixture(uw, subject=no_area), TODAY)
    assert prep.request is not None and prep.context["sqft_source"] == "listing"


def test_non_residential_class_is_not_underwritten(uw):
    prep = uw.prepare(item(), fixture(uw, subject={**SUBJ, "property_class": "201"}), TODAY)
    assert prep.final.record_state == "needs_data" and prep.request is None


def test_address_matching(uw):
    assert uw.address_matches("100 Example St", {"street_number": 100, "street_name": "EXAMPLE"})
    assert not uw.address_matches("100 Example St", {"street_number": 102, "street_name": "EXAMPLE"})
    assert not uw.address_matches("100 Example St", {"street_number": 100, "street_name": "OTHER"})
    assert uw.street_name_word("4357 W Philadelphia St") == "PHILADELPHIA" and uw.street_name_word("16845-7 Dolphin St") == "DOLPHIN"
    assert uw.street_number("16845-7 Dolphin St") == "16845"


# ---------------------------------------------------------------------------------------------------------------------------------
# streetview_url: a link, never a request
# ---------------------------------------------------------------------------------------------------------------------------------
def test_streetview_url_is_the_plain_google_maps_pano_link_from_the_open_data_centroid(uw):
    assert uw.streetview_url(42.35, -83.1) == "https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=42.350000,-83.100000"
    assert uw.streetview_url(42.123456789, -83.987654321).endswith("viewpoint=42.123457,-83.987654")
    it = item(ask=100000)
    prep = uw.prepare(it, fixture(uw), TODAY)
    ok = uw.finalize(it, prep, vision(), TODAY).fields
    assert ok["streetview_url"] == "https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=42.350000,-83.100000"
    for kind in ("emergency", "contracted"):
        assert uw.prepare(item(), fixture(uw, demolition=kind), TODAY).final.fields["streetview_url"] == ok["streetview_url"]
    assert uw.prepare(item(), fixture(uw, comps=[]), TODAY).final.fields["streetview_url"] == ok["streetview_url"]
    assert uw.prepare(item(desc="Fully renovated, move-in ready"), fixture(uw), TODAY).final.fields["streetview_url"] == ok["streetview_url"]


# ---------------------------------------------------------------------------------------------------------------------------------
# agent-emailed photos: local files in data/attachments/<street>/ only
# ---------------------------------------------------------------------------------------------------------------------------------
def make_image(path: Path, size=(2000, 1500), fmt="JPEG"):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (120, 80, 60)).save(path, fmt)


def test_agent_photos_are_read_only_from_the_street_folder_resized_and_reencoded(uw, tmp_path):
    from PIL import Image
    root = tmp_path / "attachments"
    folder = root / "100-example-st"
    make_image(folder / "11_front.jpg")
    make_image(folder / "11_side.PNG", fmt="PNG")
    make_image(folder / "11_logo.jpg", size=(60, 60))                       # a signature logo
    (folder / "11_lease.pdf").write_bytes(b"%PDF-1.4")
    (folder / "11_broken.jpg").write_bytes(b"not an image")
    make_image(root / "102-example-st" / "12_other.jpg")                      # another house
    make_image(tmp_path / "elsewhere" / "100-example-st" / "x.jpg")            # not under data/attachments
    photos = uw.agent_photos("100 Example St")
    assert len(photos) == 2
    for blob in photos:
        im = Image.open(io.BytesIO(blob))
        assert im.format == "JPEG" and max(im.size) <= uw.PHOTO_SIDE
    assert uw.agent_photos("999 Nowhere Rd") == []                             # no folder: skipped silently
    assert uw.slug("100 Example St") == "100-example-st" and uw.slug("3807 Pine Breeze Dr") == "3807-pine-breeze-dr"


def test_at_most_four_photos_and_the_request_carries_them_as_base64_jpegs(uw, tmp_path):
    folder = tmp_path / "attachments" / "100-example-st"
    for i in range(6):
        make_image(folder / f"{i}_p.jpg", size=(800, 600))
    be = uw.LiveBackend(fetcher=object())
    assert len(be.photos(item())) == uw.PHOTO_MAX
    be.fx = None
    fx = fixture(uw, photos=4)
    prep = uw.prepare(item(), fx, TODAY)
    imgs = [b for b in prep.request["messages"][0]["content"] if b["type"] == "image"]
    assert len(imgs) == 4 and all(b["source"]["type"] == "base64" and b["source"]["media_type"] == "image/jpeg" for b in imgs)
    assert prep.context["photos"] == 4 and prep.facts["photos_attached"] == 4


def test_the_script_reads_photos_from_one_place_only_and_has_no_google_api_code(uw):
    src = (ROOT / "scripts" / "mi_auto_underwrite.py").read_text(encoding="utf-8")
    assert src.count('"data" / "attachments"') == 1
    assert "maps.googleapis.com" not in src and "GOOGLE_MAPS_API_KEY" not in src and "geocod" not in src.lower()
    assert "streetview" not in src.replace("streetview_url", "").replace("STREETVIEW_URL", "").lower()      # the only Google thing is the link builder
    assert src.count("https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=") == 1
    assert "requests.get" not in src and "urlopen(" in src and src.count("urlopen(") == 1                    # the one HTTPS call out is the Anthropic batch API


# ---------------------------------------------------------------------------------------------------------------------------------
# the queue write and the automatic hold of kills
# ---------------------------------------------------------------------------------------------------------------------------------
def test_write_goes_through_the_queue_lock_and_never_touches_protected_fields(uw, monkeypatch):
    write_queue(uw, [item("T1", attorney_cleared=True, hand_only="operator hand-handled"), item("T2")], hold=["T2"], other_key={"keep": 1})
    before = read_queue(uw)
    na = uw.na_for_tests
    names = []
    real = na.file_lock

    @contextlib.contextmanager
    def spy(name, timeout=20.0):
        names.append(name)
        with real(name, timeout):
            yield
    monkeypatch.setattr(na, "file_lock", spy)
    it = item("T1", ask=100000)
    oc = uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY)
    counts = uw.write_outcomes([oc])
    after = read_queue(uw)
    assert names == ["queue"] and counts["written"] == 1 and counts["ids"] == ["T1"]
    a1, b1 = after["items"][0], before["items"][0]
    for k in ("id", "state", "attorney_cleared", "hand_only", "to", "status", "subject", "body"):
        assert a1[k] == b1[k]
    assert a1["arv"] == 121000 and a1["uw_source"] == "mi_auto_underwrite" and a1["streetview_url"].startswith("https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=")
    assert after["items"][1] == before["items"][1]
    assert after["hold"] == ["T2"] and after["other_key"] == {"keep": 1}
    assert "held" not in a1


def test_a_protected_or_unknown_field_can_never_be_written(uw):
    write_queue(uw, [item("T1")])
    for bad in ("held", "id", "state", "attorney_cleared", "to", "status"):
        with pytest.raises(ValueError):
            uw.write_outcomes([uw.Outcome("T1", "underwritten", {bad: "x"})])
    assert read_queue(uw)["items"][0] == item("T1")


def test_failures_leave_the_item_untouched_and_operator_numbers_are_kept(uw):
    write_queue(uw, [item("T1"), item("T2", arv=250000, rehab_all_in=40000)])
    counts = uw.write_outcomes([uw.Outcome("T1", "failed", code="bad_model_json", touch=False),
                                uw.Outcome("T2", "underwritten", {"arv": 1, "uw_source": uw.SOURCE}),
                                uw.Outcome("T9", "underwritten", {"arv": 1})])
    q = read_queue(uw)
    assert (counts["written"], counts["untouched"], counts["missing"], counts["operator_kept"]) == (0, 1, 1, 1)
    assert q["items"][0] == item("T1") and q["items"][1]["arv"] == 250000 and "uw_source" not in q["items"][1]
    uw.write_outcomes([uw.Outcome("T2", "underwritten", {"arv": 1, "uw_source": uw.SOURCE})], overwrite_operator=True)
    assert read_queue(uw)["items"][1]["arv"] == 1


def test_queue_is_written_atomically_under_the_real_lock(uw):
    write_queue(uw, [item("T1")])
    with uw.na_for_tests.file_lock("queue"):
        assert uw.write_outcomes([uw.Outcome("T1", "needs_comps", {"needs_review": True, "record_state": "needs_comps"})])["written"] == 1
    assert not list(uw.na_for_tests.DROPS.glob("*.tmp"))


def kill(uw, iid, state):
    return uw.Outcome(iid, state, {"record_state": state, "needs_review": True, "arv_verified": False, "uw_source": uw.SOURCE, "uw_date": "2026-11-28", "uw_notes": "x"})


def test_kills_are_held_automatically_and_nothing_else_is(uw, monkeypatch):
    write_queue(uw, [item("T1"), item("T2"), item("T3"), item("T4")], hold=["A-1"])
    names = []
    real = uw.na_for_tests.file_lock

    @contextlib.contextmanager
    def spy(name, timeout=20.0):
        names.append(name)
        with real(name, timeout):
            yield
    monkeypatch.setattr(uw.na_for_tests, "file_lock", spy)
    ok = uw.Outcome("T3", "underwritten", {"record_state": "underwritten", "arv": 1, "uw_source": uw.SOURCE})
    nc = uw.Outcome("T4", "needs_comps", {"record_state": "needs_comps", "needs_review": True, "uw_source": uw.SOURCE})
    outcomes = [kill(uw, "T1", "demo_kill"), kill(uw, "T2", "dead_retail"), ok, nc]
    counts = uw.write_outcomes(outcomes)
    holds = uw.apply_kill_holds(counts["ids"], outcomes)
    assert holds == {"kills": 2, "newly_held": 2, "already_held": 0}
    q = read_queue(uw)
    assert q["hold"] == ["A-1", "T1", "T2"]                                    # the operator's hold survives; only the two kills were added
    assert all("held" not in i for i in q["items"])
    assert "queue" in names
    # a second run holds nothing new and counts the kills as already held
    again = uw.apply_kill_holds(["T1", "T2"], outcomes)
    assert again == {"kills": 2, "newly_held": 0, "already_held": 2}
    assert read_queue(uw)["hold"] == ["A-1", "T1", "T2"]


def test_a_kill_that_was_not_written_is_not_held(uw):
    write_queue(uw, [item("T1", arv=250000), item("T2")])
    outcomes = [kill(uw, "T1", "demo_kill"), kill(uw, "T2", "dead_retail"), uw.Outcome("T3", "demo_kill", {"record_state": "demo_kill"}, touch=False)]
    counts = uw.write_outcomes(outcomes)                                       # T1 has an operator ARV (kept), T3 is untouched
    holds = uw.apply_kill_holds(counts["ids"], outcomes)
    assert counts["ids"] == ["T2"] and holds["kills"] == 1 and read_queue(uw)["hold"] == ["A-1", "T2"]
    assert uw.apply_kill_holds(["T2"], outcomes, dry=True) == {"kills": 1, "newly_held": 0, "already_held": 0}


def test_the_held_item_is_not_sendable_through_the_senders_own_loader(uw):
    na = uw.na_for_tests
    write_queue(uw, [item("T1"), item("T2")])
    outcomes = [kill(uw, "T1", "demo_kill")]
    counts = uw.write_outcomes(outcomes)
    uw.apply_kill_holds(counts["ids"], outcomes)
    held = {str(i["id"]): bool(i.get("held")) for i in na.load_queue(queue_path=na.QUEUE_PATH, doc_path=na.DROPS / "none.md")}
    assert held.get("T1") is True and held.get("T2") in (False, None)


# ---------------------------------------------------------------------------------------------------------------------------------
# selection / idempotence
# ---------------------------------------------------------------------------------------------------------------------------------
def test_skip_rules(uw):
    s = lambda it, **k: uw.skip_reason(it, TODAY, **k)           # noqa: E731
    assert s(item()) is None
    assert s(item(state="NJ")) == "not_mi" and s(item(status="sent")) == "not_queued"
    assert s(item(arv=200000)) == "operator_numbers" and s(item(arv=200000), overwrite_operator=True) is None
    done = item(uw_source="mi_auto_underwrite", uw_date=(TODAY - timedelta(days=3)).isoformat())
    assert s(done) == "fresh" and s(done, force=True) is None
    stale = item(uw_source="mi_auto_underwrite", uw_date=(TODAY - timedelta(days=7)).isoformat())
    assert s(stale) is None
    assert s(item("Z"), attempts={"Z": {"date": TODAY.isoformat()}}) == "tried_today"
    assert s(item("Z"), attempts={"Z": {"date": (TODAY - timedelta(days=1)).isoformat()}}) is None


def test_an_operator_marked_item_is_never_repriced(uw):
    marked = item(operator_state="under_contract", uw_source="mi_auto_underwrite", uw_date=(TODAY - timedelta(days=30)).isoformat())
    assert uw.skip_reason(marked, TODAY) == "operator_state" and uw.skip_reason(marked, TODAY, force=True) == "operator_state"
    assert uw.skip_reason(marked, TODAY, overwrite_operator=True) is None
    write_queue(uw, [dict(marked, id="T1")])
    counts = uw.write_outcomes([uw.Outcome("T1", "underwritten", {"arv": 5, "uw_source": uw.SOURCE, "record_state": "underwritten"})])
    assert counts["written"] == 0 and counts["operator_kept"] == 1 and "arv" not in read_queue(uw)["items"][0]


def test_redo_selects_only_items_in_that_state_even_if_done_this_week(uw):
    done = (TODAY - timedelta(days=1)).isoformat()
    items = [item("A", record_state="needs_comps", uw_source=uw.SOURCE, uw_date=done), item("B", record_state="underwritten", uw_source=uw.SOURCE, uw_date=done),
             item("C", record_state="needs_comps", uw_source=uw.SOURCE, uw_date=done, operator_state="dead_retail")]
    todo, skipped = uw.select_items(items, TODAY, only=None, limit=None, force=False, overwrite_operator=False, attempts={}, redo="needs_comps")
    assert [i["id"] for i in todo] == ["A"] and skipped == {"operator_state": 1}
    todo2, skipped2 = uw.select_items(items, TODAY, only=None, limit=None, force=False, overwrite_operator=False, attempts={})
    assert todo2 == [] and skipped2 == {"fresh": 2, "operator_state": 1}


def test_mark_flags_holds_and_protects_one_unique_item(uw):
    write_queue(uw, [item("T1", street="3709 Haverhill St", address="3709 Haverhill St, Detroit, MI 48224", to="a1@example.com", arv_verified=True, needs_review=False),
                     item("T2", street="14859 Greenfield Rd", address="14859 Greenfield Rd, Detroit, MI 48227", to="a2@example.com"), item("T3", street="14860 Greenfield Rd", to="a3@example.com")],
                hold=["A-1"])
    r = uw.mark_item("3709 Haverhill", "under_contract", "went Pending Nov 18", TODAY)
    q = read_queue(uw)
    t1 = q["items"][0]
    assert r == {"id": "T1", "street": "3709 Haverhill St", "held": True}
    assert t1["record_state"] == "under_contract" and t1["operator_state"] == "under_contract" and t1["needs_review"] is True and t1["arv_verified"] is False
    assert t1["uw_notes"].startswith("OPERATOR MARK 2026-11-28 (under_contract)") and "Pending Nov 18" in t1["uw_notes"]
    assert q["hold"] == ["A-1", "T1"] and q["items"][1] == item("T2", street="14859 Greenfield Rd", address="14859 Greenfield Rd, Detroit, MI 48227", to="a2@example.com")
    for bad, state, why in (("Greenfield", "dead_retail", "remodeled listing"), ("zzz", "dead_retail", "no such street"), ("T2", "retired", "bad state"), ("T2", "dead_retail", "x")):
        with pytest.raises(ValueError):
            uw.mark_item(bad, state, why, TODAY)                                            # two matches / no match / unknown state / no reason
    assert read_queue(uw)["hold"] == ["A-1", "T1"]
    uw.mark_item("T2", "dead_retail", "remodeled 99,000 listing cut Nov 23", TODAY)
    assert read_queue(uw)["hold"] == ["A-1", "T1", "T2"] and read_queue(uw)["items"][1]["operator_state"] == "dead_retail"
    sendable = {str(i["id"]): bool(i.get("held")) for i in uw.na_for_tests.load_queue(queue_path=uw.na_for_tests.QUEUE_PATH, doc_path=uw.na_for_tests.DROPS / "none.md")}
    assert sendable["T1"] is True and sendable["T2"] is True


def test_the_mark_command_prints_one_line_and_a_dry_run_changes_nothing(uw, capsys):
    write_queue(uw, [item("T1", street="3709 Haverhill St")])
    args = argparse.Namespace(mark="Haverhill", state="under_contract", reason="went Pending Nov 18", dry_run=True)
    assert uw._run_mark(args, print, TODAY) == 0
    assert "(dry run) marked 3709 Haverhill St" in capsys.readouterr().out and "operator_state" not in read_queue(uw)["items"][0] and read_queue(uw)["hold"] == ["A-1"]
    args.dry_run = False
    assert uw._run_mark(args, print, TODAY) == 0 and read_queue(uw)["items"][0]["operator_state"] == "under_contract"
    args.reason = "x"
    assert uw._run_mark(args, print, TODAY) == 2 and "refused" in capsys.readouterr().out


def test_reprice_uses_the_saved_rehab_makes_no_model_call_and_applies_the_new_gate(uw, monkeypatch):
    monkeypatch.setattr(uw, "call_model", lambda *a, **k: (_ for _ in ()).throw(AssertionError("reprice must never call the model")))
    old = item("T1", ask=70000, record_state="underwritten", uw_source=uw.SOURCE, uw_date="2026-11-20", rehab=30000, arv=121000, arv_verified=False,
               uw_notes="ARV above 1.5x ask: not verified. medium scope, confidence medium; 3 comps. Dated but sound house.")
    oc = uw.reprice_item(old, fixture(uw), TODAY)
    f = oc.fields
    assert f["rehab"] == 30000 and f["arv"] == 121000 and f["arv_verified"] is True and f["unit_branch"] == "sfh"       # 1.73x ask now passes the 2.5x gate
    assert f["uw_notes"].startswith("REPRICED 2026-11-28 on the saved rehab (no model call)") and "ARV above 1.5x" not in f["uw_notes"] and "Dated but sound house." in f["uw_notes"]
    assert uw.reprice_item(item("T2", record_state="needs_comps"), fixture(uw), TODAY) is None          # nothing saved to re-price
    assert uw.reprice_item(item("T3", record_state="underwritten"), fixture(uw), TODAY) is None         # no rehab on file
    dup = item("T1", ask=60000, record_state="underwritten", uw_source=uw.SOURCE, rehab=30000, arv_verified=True)
    oc2 = uw.reprice_item(dup, fixture(uw, subject=dict(DUPLEX), comps=[], comps_multi=six_multi()), TODAY)
    assert oc2.fields["unit_branch"] == "multi" and oc2.fields["arv_verified"] is False and oc2.fields["needs_review"] is True


def test_the_reprice_run_writes_only_unmarked_underwritten_items_and_costs_nothing(uw, capsys, monkeypatch):
    be = fixture(uw)
    be.data["T1"] = be.data["T1"]
    be.data["T2"] = dict(be.data["T1"])
    be.data["T3"] = dict(be.data["T1"])
    be.current = {}
    class Back:
        def __getattr__(self, name):
            return getattr(be, name)

        def subject(self, it):
            be.begin(it)
            return be.subject(it)
    mk = lambda i, **k: item(i, record_state="underwritten", uw_source=uw.SOURCE, uw_date="2026-11-20", rehab=30000, arv=1, **k)       # noqa: E731
    write_queue(uw, [mk("T1", ask=70000), mk("T2", ask=70000, operator_state="under_contract"), mk("T3", ask=70000, status="sent")], hold=[])
    args = argparse.Namespace(only=None, limit=None, dry_run=False)
    assert uw._run_reprice(read_queue(uw)["items"], args, print, TODAY, Back()) == 0
    out = capsys.readouterr().out
    assert "reprice: 1 item(s)" in out and "cost $0" in out
    q = read_queue(uw)
    assert q["items"][0]["arv"] == 121000 and q["items"][0]["arv_verified"] is True and q["items"][1]["arv"] == 1 and q["items"][2]["arv"] == 1


def test_select_items_filters_only_and_limit(uw):
    items = [item("A", street="1 Alpha St"), item("B", street="2 Beta St"), item("C", street="3 Beta Ave"), item("N", state="NJ")]
    todo, skipped = uw.select_items(items, TODAY, only="beta", limit=None, force=False, overwrite_operator=False, attempts={})
    assert [i["id"] for i in todo] == ["B", "C"]
    todo2, _ = uw.select_items(items, TODAY, only=None, limit=2, force=False, overwrite_operator=False, attempts={})
    assert [i["id"] for i in todo2] == ["A", "B"]


# ---------------------------------------------------------------------------------------------------------------------------------
# CLI: dry run is silent, nothing ever goes to Google, keys never printed
# ---------------------------------------------------------------------------------------------------------------------------------
def args(**over):
    base = dict(dry_run=False, live=False, batch=False, wait=0.0, limit=None, only=None, force=False, overwrite_operator=False, offline_fixture=None)
    base.update(over)
    return argparse.Namespace(**base)


class NetSpy:
    """Records every host any socket, urllib or requests call tries to reach, and refuses them all."""

    def __init__(self, monkeypatch):
        self.hosts = []
        spy = self

        def refuse(*a, **k):
            spy.hosts.append(str(a[0] if a else ""))
            raise AssertionError("network used")
        monkeypatch.setattr(socket.socket, "connect", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: (spy.hosts.append(str(host)), (_ for _ in ()).throw(AssertionError("dns")))[1])
        monkeypatch.setattr(socket, "create_connection", refuse)


def test_dry_run_makes_no_network_call_and_writes_nothing(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1"), item("T2", city="Warren"), item("T3", arv=1000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    spy = NetSpy(monkeypatch)
    assert uw.main([]) == 0
    out = capsys.readouterr().out
    assert "Michigan items in the queue: 3 (2 in Detroit city)" in out and "model calls at most: 1" in out and "Google Maps Platform: no request is ever made" in out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before and spy.hosts == []
    assert not uw.CACHE_DIR.exists()


def test_dry_run_with_a_fixture_runs_the_whole_pipeline_offline(uw, monkeypatch, capsys, tmp_path):
    write_queue(uw, [item("T1", ask=100000)])
    fx = tmp_path / "fx.json"
    fx.write_text(json.dumps({"items": {"T1": {"subject": SUBJ, "comps": three_comps(), "photos": 1, "vision": vision(rehab_tier="light", confidence="high")}}}))
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    spy = NetSpy(monkeypatch)
    assert uw.main(["--dry-run", "--offline-fixture", str(fx)]) == 0
    out = capsys.readouterr().out
    assert "underwritten" in out and "ARV 121000" in out and "buyer_max 68000" in out and "nothing written" in out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before and spy.hosts == []


def test_live_run_refuses_without_the_anthropic_key(uw, capsys):
    write_queue(uw, [item("T1")])
    assert uw.main(["--live"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out


def fake_anthropic(replies):
    """A Messages API transport that answers with the next canned reply, recording what it was sent."""
    seen = []

    def transport(url, headers, body, timeout):
        seen.append({"url": url, "body": json.loads(body)})
        r = replies.pop(0) if len(replies) > 1 else replies[0]
        msg = {"type": "message", "model": "claude-sonnet-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": r if isinstance(r, str) else json.dumps(r)}],
               "usage": {"input_tokens": 2400, "output_tokens": 600, "cache_read_input_tokens": 1300}}
        return 200, {"request-id": "req_x"}, json.dumps(msg).encode()
    transport.seen = seen
    return transport


def test_standard_live_run_end_to_end_never_touches_google_or_creates_google_files(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=100000), item("T2", city="Warren")])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    tr = fake_anthropic([vision(rehab_tier="light", confidence="high")])
    monkeypatch.setattr(uw, "TRANSPORT", tr)
    spy = NetSpy(monkeypatch)
    rc = uw.run(args(live=True), backend=fixture(uw, photos=1))
    out = capsys.readouterr()
    assert rc == 0 and spy.hosts == []
    assert FAKE_ANTHROPIC not in out.out + out.err
    q = read_queue(uw)
    t1, t2 = q["items"]
    assert t1["arv"] == 121000 and t1["arv_verified"] is True and t1["record_state"] == "underwritten" and t1["streetview_url"].startswith("https://www.google.com/maps/@?api=1")
    assert t2["record_state"] == "needs_comps" and t2["arv_verified"] is False and "arv" not in t2 and "streetview_url" not in t2
    assert len(tr.seen) == 1 and tr.seen[0]["url"] == "https://api.anthropic.com/v1/messages"
    body = tr.seen[0]["body"]
    assert body["model"] == "claude-sonnet-5-5" and body["output_config"]["effort"] == "medium" and body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"]["ttl"] == "1h"
    assert json.dumps(body).count("maps.googleapis") == 0 and "google" not in json.dumps(body).lower()
    assert FAKE_ANTHROPIC not in json.dumps(q)
    ledger = json.loads(Path(os.environ["AI_LEDGER_PATH"]).read_text())
    assert ledger["events"] and ledger["events"][0]["group"] == "underwrite"
    cache = uw.CACHE_DIR
    leftovers = sorted(p.name for p in cache.rglob("*")) if cache.exists() else []
    assert not any("geocode" in n or "streetview" in n or n.endswith((".jpg", ".png")) for n in leftovers)
    assert not (ROOT / "data" / "cache" / "geocode.json").exists() and not (ROOT / "data" / "cache" / "streetview").exists()


def test_a_live_run_holds_its_kills(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1")], hold=["A-1"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    be = fixture(uw, demolition="emergency")
    assert uw.run(args(live=True), backend=be) == 0
    out = capsys.readouterr().out
    q = read_queue(uw)
    assert q["items"][0]["record_state"] == "demo_kill" and q["hold"] == ["A-1", "T1"]
    assert "1 kills (1 newly held, 0 already held)" in out


def test_invalid_model_json_leaves_the_queue_untouched_and_is_not_retried_today(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=100000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    monkeypatch.setattr(uw, "TRANSPORT", fake_anthropic([vision(rehab_tier="rebuild")]))
    uw.run(args(live=True), backend=fixture(uw))
    out = capsys.readouterr().out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before
    assert "bad_model_json" in out
    assert json.loads(uw.ATTEMPTS_PATH.read_text())["T1"]["code"] == "bad_model_json"
    todo, skipped = uw.select_items(uw.read_queue_items(), date.today(), only=None, limit=None, force=False, overwrite_operator=False, attempts=json.loads(uw.ATTEMPTS_PATH.read_text()))
    assert todo == [] and skipped == {"tried_today": 1}


def test_a_model_refusal_leaves_the_queue_untouched(uw, monkeypatch):
    write_queue(uw, [item("T1", ask=100000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)

    def refusing(url, headers, body, timeout):
        return 200, {}, json.dumps({"type": "message", "model": "claude-sonnet-5-5", "stop_reason": "refusal", "content": [], "usage": {"input_tokens": 100, "output_tokens": 1}}).encode()
    monkeypatch.setattr(uw, "TRANSPORT", refusing)
    uw.run(args(live=True), backend=fixture(uw))
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before


def test_live_run_stops_when_the_ledger_has_no_room(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=100000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    ac = uw.ac
    fill = round(ac.headroom("x") - 0.001, 3)                     # fill today's ledger up to what other work may use (the reply reserves stay held)
    rid = ac.reserve(ac.SONNET, "x", "y", fill)
    ac.settle(rid, fill)
    called = []
    monkeypatch.setattr(uw, "TRANSPORT", lambda *a: called.append(1))
    rc = uw.run(args(live=True), backend=fixture(uw))
    assert rc == 2 and not called and "ledger room" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------------------------------------------
# batch bookkeeping
# ---------------------------------------------------------------------------------------------------------------------------------
class FakeBatchApi:
    def __init__(self, results):
        self.results, self.created = results, None
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        if method == "POST":
            self.created = json.loads(body)
            return 200, json.dumps({"id": "msgbatch_test", "processing_status": "in_progress"}).encode()
        if url.endswith("/results"):
            lines = []
            for i, req in enumerate(self.created["requests"]):
                msg = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(self.results[i])}], "usage": {"input_tokens": 2400, "output_tokens": 600}}
                lines.append(json.dumps({"custom_id": req["custom_id"], "result": {"type": "succeeded", "message": msg}}))
            return 200, "\n".join(lines).encode()
        return 200, json.dumps({"id": "msgbatch_test", "processing_status": "ended"}).encode()


def test_batch_submit_ingest_books_real_batch_cost_writes_the_queue_and_holds_kills(uw, monkeypatch, capsys):
    kill_item = item("T9", street="9 Kill St", desc="Fully renovated and move-in ready.")
    write_queue(uw, [item("T1", ask=100000), kill_item])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    api = FakeBatchApi([vision()])
    monkeypatch.setattr(uw, "BATCH_SENDER", api)
    be = uw.FixtureBackend({"items": {"T1": {"subject": SUBJ, "comps": three_comps(), "photos": 0, "vision": vision()},
                                      "T9": {"subject": {**SUBJ, "parcel_id": "P-9"}, "comps": three_comps()}}})
    spy = NetSpy(monkeypatch)
    rc = uw.run(args(live=True, batch=True, wait=0.0), backend=be)
    assert rc == 0 and spy.hosts == []
    assert len(api.created["requests"]) == 1                                    # the retail kill needed no model call
    sub = api.created["requests"][0]["params"]
    assert sub["model"] == "claude-sonnet-5-5" and "fallbacks" not in sub and sub["output_config"]["effort"] == "medium"
    assert sub["system"][0]["cache_control"]["ttl"] == "1h"
    q = read_queue(uw)
    assert q["items"][0]["arv"] == 121000 and q["items"][1]["record_state"] == "dead_retail" and q["hold"] == ["A-1", "T9"]
    assert not uw.BATCH_STATE_PATH.exists()
    ledger = json.loads(Path(os.environ["AI_LEDGER_PATH"]).read_text())
    total = round(sum(e["cost"] for e in ledger["events"]), 6)
    assert total == pytest.approx(uw.batch_cost({"input_tokens": 2400, "output_tokens": 600}), abs=1e-6) and 0 < total < 0.02
    assert ledger["open"] == {}
    out = capsys.readouterr().out
    assert "msgbatch_test" in out and "1 kills (1 newly held" in out


def test_batch_that_cannot_be_created_releases_its_reservation(uw, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    prep = uw.prepare(item(), fixture(uw), TODAY)
    with pytest.raises(uw.UwError):
        uw.submit_batch([prep], sender=lambda *a: (400, b"{}"))
    ledger = json.loads(Path(os.environ["AI_LEDGER_PATH"]).read_text())
    assert round(sum(e["cost"] for e in ledger["events"]), 6) == 0
    assert not uw.BATCH_STATE_PATH.exists()


def test_batch_failure_rows_become_untouched_items_with_a_code(uw, monkeypatch):
    write_queue(uw, [item("T1", ask=100000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    prep = uw.prepare(item(ask=100000), fixture(uw), TODAY)
    state = uw.submit_batch([prep], sender=FakeBatchApi([vision()]))

    def sender(method, url, headers, body, timeout):
        row = {"custom_id": "uw-0000", "result": {"type": "errored", "error": {"type": "error", "error": {"type": "invalid_request_error"}}}}
        return 200, json.dumps(row).encode()
    res = uw.collect_batch(state, {"results_url": "https://example.invalid/r"}, sender=sender)
    assert res == {"T1": (None, "batch_errored_invalid_request_error")}


# ---------------------------------------------------------------------------------------------------------------------------------
# the live open-data backend against a fake feature server (field names and request shapes were checked live on 2026-11-28)
# ---------------------------------------------------------------------------------------------------------------------------------
class FakeFx:
    def __init__(self, by_layer):
        self.by_layer, self.calls = by_layer, []

    def _post(self, layer, params):
        self.calls.append((layer, dict(params)))
        rows = self.by_layer.get(layer, [])
        if callable(rows):
            rows = rows(params)
        return {"features": [{"attributes": {k: v for k, v in r.items() if not k.startswith("_")}, "centroid": {"x": r.get("_lng"), "y": r.get("_lat")}} for r in rows]}


def live(by_layer, uw):
    be = uw.LiveBackend(fetcher=FakeFx(by_layer), blight=True)
    return be


def test_subject_lookup_is_by_street_number_and_name_and_prefers_the_listing_zip(uw):
    wrong_zip = {**SUBJ, "parcel_id": "P-2", "zip_code": "48206"}
    right = {**SUBJ, "zip_code": "48201"}
    be = live({"parcels": [wrong_zip, right]}, uw)
    got = be.subject(item())
    assert got["parcel_id"] == "P-1" and got["_lat"] == 42.35
    layer, p = be.fx.calls[0]
    assert layer == "parcels" and p["where"] == "street_number=100 AND street_name LIKE 'EXAMPLE%'" and p["returnCentroid"] == "true" and p["outSR"] == "4326"
    assert "geometry" not in p                                                  # no coordinates are needed (or asked of anyone) to find the parcel
    other = {**SUBJ, "street_number": 102}
    assert live({"parcels": [other]}, uw).subject(item()) is None               # a different house number is never guessed
    assert live({"parcels": []}, uw).subject(item()) is None


def test_subject_lookup_handles_ranges_directions_and_injection(uw):
    be = live({"parcels": [{**SUBJ, "street_number": 4357, "street_name": "PHILADELPHIA"}]}, uw)
    assert be.subject(item(street="4357 W Philadelphia St")) is not None and "street_number=4357 AND street_name LIKE 'PHILADELPHIA%'" in be.fx.calls[0][1]["where"]
    be2 = live({"parcels": []}, uw)
    be2.subject(item(street="16845-7 Dolphin St"))
    assert "street_number=16845 AND" in be2.fx.calls[0][1]["where"]
    be3 = live({"parcels": []}, uw)
    be3.subject(item(street="1 O'Brien'; DROP TABLE x --"))
    assert "'" not in be3.fx.calls[0][1]["where"].split("LIKE")[1].replace("%'", "").replace("'", "", 1)


def test_comp_query_asks_for_class_401_priced_recent_sales_within_the_radius(uw):
    be = live({"parcels": [comp("C1", 100000)]}, uw)
    rows = be.comps({"lat": 42.35, "lng": -83.1}, date(2025, 6, 1))
    p = be.fx.calls[0][1]
    assert len(rows) == 1 and rows[0]["_lat"] == pytest.approx(42.352)
    assert "property_class='401'" in p["where"] and "DATE '2025-06-01'" in p["where"] and "amt_sale_price>=1" in p["where"]
    assert p["distance"] == 1609 and p["units"] == "esriSRUnit_Meter" and p["returnCentroid"] == "true"


def test_blight_and_demolition_lookups_read_the_small_layers_once(uw):
    layers = {"tickets": [{"amt_balance_due": 100.5}, {"amt_balance_due": 50}],
              "pipeline": [{"parcel_id": "P-1", "is_emergency_demolition": "No", "demolition_contract_group": "Residential 5"},
                           {"parcel_id": "P-1", "is_emergency_demolition": "Yes", "demolition_contract_group": "Emergency 9.1.2026"},
                           {"parcel_id": "P-7", "is_emergency_demolition": "No", "demolition_contract_group": "Residential 5"}],
              "contracted": [{"parcel_id": "P-8"}], "completed": lambda p: [{"parcel_id": "P-9"}] if "'P-9'" in p["where"] else []}
    be = live(layers, uw)
    assert be.blight("P-1") == {"unpaid_tickets": 2, "unpaid_balance": 150.5}
    assert be.demolition("P-1") == "emergency"
    assert be.demolition("P-7") == "pipeline_open" and be.demolition("P-8") == "contracted" and be.demolition("P-9") == "completed" and be.demolition("P-0") is None
    assert [c[0] for c in be.fx.calls].count("pipeline") == 1 and [c[0] for c in be.fx.calls].count("contracted") == 1       # read once, not per parcel


def test_the_slow_ticket_layer_is_off_unless_asked_for(uw):
    be = uw.LiveBackend(fetcher=FakeFx({"tickets": [{"amt_balance_due": 5}]}))
    assert be.blight("P-1") == {"unpaid_tickets": None, "unpaid_balance": None} and be.fx.calls == []


def test_a_failing_ticket_layer_is_skipped_for_the_rest_of_the_run_not_the_parcel(uw):
    class Flaky(FakeFx):
        def _post(self, layer, params):
            if layer == "tickets":
                self.calls.append((layer, params))
                raise TimeoutError("read timed out")
            return super()._post(layer, params)
    be = uw.LiveBackend(fetcher=Flaky({"parcels": [SUBJ]}), blight=True)
    assert be.blight("P-1") == {"unpaid_tickets": None, "unpaid_balance": None}
    assert be.blight("P-2") == {"unpaid_tickets": None, "unpaid_balance": None}
    assert [c[0] for c in be.fx.calls].count("tickets") == 1                    # one try, then the layer is left alone
    prep = uw.prepare(item(), uw.FixtureBackend({"items": {"T1": {"subject": SUBJ, "comps": three_comps(), "blight": {"unpaid_tickets": None, "unpaid_balance": None}, "vision": vision()}}}), TODAY)
    assert prep.request is not None and prep.facts["unpaid_blight_tickets"] is None


# ---------------------------------------------------------------------------------------------------------------------------------
# estimate, plan, source hygiene
# ---------------------------------------------------------------------------------------------------------------------------------
def test_estimate_is_cents_per_parcel_and_batch_is_about_half(uw):
    e = uw.estimate(132)
    assert 0.007 <= e["per_parcel_standard"] <= 0.02 and e["batch"] < e["standard"] and 0.4 * e["standard"] <= e["batch"] <= 0.6 * e["standard"]
    assert uw.estimate(0) == {"standard": 0.0, "batch": 0.0, "per_parcel_standard": 0.0}
    assert uw.estimate(10, photos_per_call=2)["standard"] > uw.estimate(10)["standard"]


def test_plan_counts(uw, tmp_path):
    make_image(tmp_path / "attachments" / "100-example-st" / "1_a.jpg", size=(600, 400))
    items = [item("A"), item("B", comps=[{}], street="2 Beta St"), item("C", city="Lansing"), item("D", arv=5), item("E", state="NJ")]
    todo, skipped = uw.select_items(items, TODAY, only=None, limit=None, force=False, overwrite_operator=False, attempts={})
    p = uw.plan(items, todo, skipped)
    assert p["mi_items"] == 4 and p["already_have_comps"] == 1 and p["operator_arv"] == 1 and p["to_process"] == 3 and p["model_calls_max"] == 2
    assert p["outside_detroit_flagged"] == 1 and p["with_agent_photos"] == 1 and p["with_listing_text"] == 2


def test_the_script_has_one_queue_writer_and_no_send_path():
    src = (ROOT / "scripts" / "mi_auto_underwrite.py").read_text(encoding="utf-8")
    assert src.count("atomic_write_json(na.QUEUE_PATH") == 1
    for banned in ("smtplib", "send_item", "op_release", "release=["):
        assert banned not in src
    assert "release=None" in src                                                 # the only hold call is a hold, never a release
    assert "data/cache/" in (ROOT / ".gitignore").read_text().splitlines()


def test_a_full_size_batch_reserves_less_than_the_daily_cap_and_more_than_it_will_cost(uw):
    long = "Sold as-is, needs work. " * 105                                         # about 2,500 characters of listing text
    it = item(desc=long)
    it["audit"]["raw"]["details"] = [{"category": "Building", "text": [f"Detail line number {i}: some value" for i in range(60)]}]
    prep = uw.prepare(it, fixture(uw), TODAY)
    one = uw.request_reserve(prep.request, batch=True)
    assert 132 * one < uw.ac.DAILY_CAP_USD                                         # 132 parcels can be reserved in one batch
    assert one > uw.batch_cost({"input_tokens": 3500, "output_tokens": 800, "cache_read_input_tokens": 1400})
    assert uw.request_reserve(prep.request, batch=False) > 2 * one * 0.5
    with_photos = uw.request_reserve(uw.prepare(it, fixture(uw, photos=4), TODAY).request, batch=True)
    assert with_photos - one == pytest.approx(4 * uw.IMAGE_RESERVE_TOKENS * uw.BATCH_PRICES["input"] / 1e6, abs=3e-4)
