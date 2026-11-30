"""Track 2 rental-yield head (engine/rental_yield.py) and its non-binding wiring into scripts/mi_auto_underwrite.py. Every house, ZIP and rent here is invented."""
from __future__ import annotations

import importlib.util
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import rental_yield as ry  # noqa: E402

TODAY = date(2026, 11, 28)
TABLE = {"48999": {0: 700, 1: 800, 2: 1000, 3: 1200, 4: 1400}, "48998": {0: 650, 1: 750, 2: 900, 3: 1100, 4: 1300}}


def cfg(**over):
    return ry.build_config({"vacancy_rate": 0.0, "millage": 0.08, **over})


def head(**over):
    kw = dict(zip_code="48999", arv=100_000, rehab=20_000, beds=3, sev=30_000, safmr=TABLE, config=cfg())
    kw.update(over)
    return ry.rental_yield(**kw)


# ---------------------------------------------------------------------------------------------------------------------------------
# the formula, by hand
# ---------------------------------------------------------------------------------------------------------------------------------
def test_worked_example_cap_binds_with_taxes_on_top_of_the_47_percent():
    # 3BR $1,200 x 12 = 14,400; opex = 47% x 14,400 = 6,768 + taxes 8% x SEV 30,000 = 2,400 -> 9,168; NOI = 5,232; cap value = 5,232 / 0.09 = 58,133;
    # ARV side = 0.78 x 100,000 = 78,000; cap binds; 58,133 - rehab 20,000 - buffer 3,000 = 35,133 -> floored to 35,000
    r = head()
    assert r["gross_rent_annual"] == 14_400 and r["post_sale_taxes"] == 2_400 and r["opex"] == 9_168 and r["noi"] == 5_232
    assert r["cap_value"] == 58_133 and r["arv_cap_value"] == 78_000 and r["binding"] == "cap"
    assert r["compliance_buffer"] == 3_000 and r["rehab"] == 20_000 and r["rental_buyer_max"] == 35_000 and r["reason"] is None
    assert r["flags"] == []
    assert r["assumptions"]["rent_basis"] == "HUD SAFMR (payment standard, not a market comp)"
    assert r["assumptions"]["opex_includes_taxes"] is False and r["assumptions"]["taxable_value_source"] == "stated SEV"


def test_arv_binds_when_the_rent_is_strong_relative_to_the_value():
    # same 4BR rent but a low ARV: 0.78 x 60,000 = 46,800 < cap value; 46,800 - 10,000 - 3,000 = 33,800 -> 33,000
    r = head(arv=60_000, rehab=10_000, beds=4, sev=10_000)
    assert r["binding"] == "arv" and r["arv_cap_value"] == 46_800 and r["cap_value"] > r["arv_cap_value"] and r["rental_buyer_max"] == 33_000


def test_opex_ratio_flag_both_ways():
    excl = head(config=cfg(opex_includes_taxes=False))
    incl = head(config=cfg(opex_includes_taxes=True))
    # included: opex = 6,768 only, NOI = 7,632, cap value 84,800; ARV side 78,000 binds; 78,000 - 20,000 - 3,000 = 55,000
    assert incl["opex"] == 6_768 and incl["noi"] == 7_632 and incl["cap_value"] == 84_800 and incl["binding"] == "arv" and incl["rental_buyer_max"] == 55_000
    assert incl["post_sale_taxes"] == 2_400                       # still reported, not subtracted twice
    assert incl["assumptions"]["opex_includes_taxes"] is True
    assert excl["noi"] == incl["noi"] - 2_400 and excl["rental_buyer_max"] < incl["rental_buyer_max"]


def test_post_sale_taxes_are_uncapped_stated_sev_and_ignore_the_sellers_capped_value():
    low = head(sev=30_000)
    high = head(sev=60_000)
    assert low["post_sale_taxes"] == 2_400 and high["post_sale_taxes"] == 4_800
    assert high["noi"] == low["noi"] - 2_400
    # a seller's capped taxable value is not an input at all: there is no parameter for it, and an item's `taxable_value` is never read
    with pytest.raises(TypeError):
        ry.rental_yield(zip_code="48999", arv=1, rehab=1, safmr=TABLE, taxable_value=5_000)       # the seller's capped figure has no parameter to enter by


def test_sev_unknown_falls_back_to_half_the_arv_and_is_flagged():
    r = head(sev=None)                                            # taxable = 0.5 x 100,000 = 50,000 -> taxes 4,000
    assert r["post_sale_taxes"] == 4_000 and "sev_unknown" in r["flags"] and r["assumptions"]["taxable_value_source"] == "ARV x SEV fallback"
    assert r["noi"] == 14_400 - 6_768 - 4_000


def test_vacancy_and_millage_and_cap_rate_come_from_the_config():
    r = head(config=cfg(vacancy_rate=0.1, millage=0.05, cap_rate=0.10, arv_factor=0.9, compliance_buffer_per_unit=1_000))
    eff = 14_400 * 0.9                                           # 12,960
    noi = eff - 0.47 * eff - 0.05 * 30_000
    assert r["noi"] == int(noi) and r["cap_value"] == int(noi / 0.10) and r["arv_cap_value"] == 90_000 and r["compliance_buffer"] == 1_000


def test_non_positive_results_are_zero_not_negative():
    r = head(rehab=200_000)
    assert r["rental_buyer_max"] == 0 and "non_positive_buyer_max" in r["flags"]
    poor = head(sev=400_000)                                      # taxes 32,000 swamp the rent: NOI < 0
    assert poor["noi"] < 0 and poor["cap_value"] == 0 and "noi_non_positive" in poor["flags"] and poor["rental_buyer_max"] == 0


# ---------------------------------------------------------------------------------------------------------------------------------
# bedrooms and units
# ---------------------------------------------------------------------------------------------------------------------------------
def test_unknown_beds_default_to_three_and_are_flagged():
    r = head(beds=None)
    assert r["assumptions"]["monthly_rent"] == 1_200 and "beds_assumed" in r["flags"]
    assert "beds_assumed" not in head(beds=3)["flags"]
    assert "beds_assumed" not in head(beds=0)["flags"] and head(beds=0)["assumptions"]["monthly_rent"] == 700


def test_more_than_four_bedrooms_use_the_4br_rent_and_say_so():
    r = head(beds=6)
    assert r["assumptions"]["monthly_rent"] == 1_400 and "beds_capped_4" in r["flags"]


def test_multi_unit_sums_the_per_unit_bedrooms_when_known():
    r = head(multi_unit=True, units=3, unit_beds=[2, 1, 3], arv=200_000, rehab=30_000)
    assert r["assumptions"]["monthly_rent"] == 1_000 + 800 + 1_200 and r["assumptions"]["units"] == 3
    assert r["compliance_buffer"] == 9_000 and "multi_unit_unverified" in r["flags"] and "unit_beds_assumed" not in r["flags"]


def test_multi_unit_without_a_unit_mix_is_units_times_2br_and_flagged():
    r = head(multi_unit=True, units=2, unit_beds=None, arv=200_000, rehab=30_000)
    assert r["assumptions"]["monthly_rent"] == 2_000 and "unit_beds_assumed" in r["flags"] and "multi_unit_unverified" in r["flags"]
    unknown_units = head(multi_unit=True, units=None, arv=200_000, rehab=30_000)
    assert unknown_units["assumptions"]["units"] == 2 and "units_assumed" in unknown_units["flags"]


def test_units_come_from_the_assessor_use_code_text():
    assert ry.units_from_use_code("TWO FAMILY") == 2 and ry.units_from_use_code("Three-Family flat") == 3 and ry.units_from_use_code("FOUR FAMILY") == 4
    assert ry.units_from_use_code("INCOME BUNGALOW") == 2 and ry.units_from_use_code("SINGLE FAMILY") is None and ry.units_from_use_code(None) is None


def test_beds_and_sev_are_read_only_from_what_the_item_states():
    assert ry.beds_from_item({"beds": "4"}) == 4 and ry.beds_from_item({"bedrooms": 2}) == 2
    assert ry.beds_from_item({"audit": {"raw": {"description": {"beds": 3}}}}) == 3
    assert ry.beds_from_item({"audit": {"raw": {"details": [{"category": "Interior", "text": ["Bedrooms Total: 5"]}]}}}) == 5
    assert ry.beds_from_item({"audit": {"raw": {"details": [{"category": "Building", "text": ["Year Built: 1925"]}]}}}) is None
    assert ry.beds_from_item({}) is None
    assert ry.sev_from_item({"sev": "$31,500"}) == 31_500 and ry.sev_from_item({"state_equalized_value": 20_000}) == 20_000
    assert ry.sev_from_item({"taxable_value": 9_000}) is None and ry.sev_from_item({"sev": 0}) is None


# ---------------------------------------------------------------------------------------------------------------------------------
# missing data never raises
# ---------------------------------------------------------------------------------------------------------------------------------
def test_missing_safmr_table_returns_none_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.setenv(ry.SAFMR_ENV, str(tmp_path / "does_not_exist.csv"))
    r = ry.rental_yield(zip_code="48999", arv=100_000, rehab=20_000, beds=3, config=cfg())
    assert r["rental_buyer_max"] is None and r["reason"] == "no_safmr_table" and r["assumptions"]["rent_basis"] == ry.RENT_BASIS
    assert ry.load_safmr(tmp_path / "does_not_exist.csv") == {}
    assert ry.rental_notes(r) == "rental head off: no_safmr_table"


@pytest.mark.parametrize("kw,reason", [({"arv": None}, "no_arv"), ({"arv": 0}, "no_arv"), ({"rehab": None}, "no_rehab"), ({"zip_code": "4899"}, "bad_zip"),
                                       ({"zip_code": "48000"}, "zip_not_in_safmr"), ({"zip_code": None}, "bad_zip")])
def test_other_missing_inputs_return_a_reason(kw, reason):
    r = head(**kw)
    assert r["rental_buyer_max"] is None and r["reason"] == reason


def test_a_bad_config_value_is_a_reason_not_an_exception(tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("cap_rate:\n  value: 0.9\n  source: x\n", encoding="utf-8")
    with pytest.raises(ry.RentalConfigError):
        ry.load_config(bad)
    assert ry.build_config(overrides=None).values["cap_rate"] == 0.09


# ---------------------------------------------------------------------------------------------------------------------------------
# the SAFMR loader
# ---------------------------------------------------------------------------------------------------------------------------------
def write_csv(path: Path, header: str, *rows: str) -> Path:
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return path


def test_loader_accepts_alias_headers_dollars_and_commas(tmp_path):
    p = write_csv(tmp_path / "a.csv", "ZIP Code,SAFMR 0BR,safmr_1br,SAFMR 2BR,3 BR,4br",
                  '48999,"$700","$1,000.00",1100,"$1,200",1400', "48998,650,750,900,1100,1300")
    probs: list[str] = []
    t = ry.load_safmr(p, probs)
    assert probs == [] and t["48999"] == {0: 700, 1: 1000, 2: 1100, 3: 1200, 4: 1400} and set(t) == {"48999", "48998"}


def test_loader_does_not_mistake_hud_payment_standard_columns_for_the_rents(tmp_path):
    p = write_csv(tmp_path / "h.csv", "ZIP Code,SAFMR 0BR,SAFMR 0BR - 90% Payment Standard,SAFMR 1BR,SAFMR 1BR - 90% Payment Standard,SAFMR 2BR,SAFMR 3BR,SAFMR 4BR",
                  "48999,700,630,800,720,1000,1200,1400")
    assert ry.load_safmr(p)["48999"] == {0: 700, 1: 800, 2: 1000, 3: 1200, 4: 1400}


def test_loader_rejects_bad_rows_and_reports_each(tmp_path):
    p = write_csv(tmp_path / "b.csv", "ZIP,0BR,1BR,2BR,3BR,4BR",
                  "48999,700,800,1000,1200,1400",
                  "4899,700,800,1000,1200,1400",                   # 4-digit ZIP
                  "48201-1234,700,800,1000,1200,1400",             # ZIP+4
                  "48998,200,800,1000,1200,1400",                  # under $300
                  "48997,700,800,1000,1200,9000",                  # over $6,000
                  "48996,700,800,0,1200,1400",                     # non-positive
                  "48995,700,800,abc,1200,1400",                   # not a number
                  "48994,700,800,,1200,1400")                      # missing
    probs: list[str] = []
    t = ry.load_safmr(p, probs)
    assert set(t) == {"48999"}
    text = "\n".join(probs)
    assert len(probs) == 7 and "not 5 digits" in text and "outside $300..$6,000" in text and "missing or not a number" in text
    assert all("row rejected" in x for x in probs)


def test_loader_rejects_duplicate_zips_in_every_row(tmp_path):
    p = write_csv(tmp_path / "d.csv", "ZIP,0BR,1BR,2BR,3BR,4BR", "48999,700,800,1000,1200,1400", "48999,710,810,1010,1210,1410", "48998,650,750,900,1100,1300")
    probs: list[str] = []
    t = ry.load_safmr(p, probs)
    assert set(t) == {"48998"} and any("ZIP 48999 appears 2 times" in x for x in probs)


def test_loader_rejects_a_file_with_a_missing_column(tmp_path):
    p = write_csv(tmp_path / "m.csv", "ZIP,0BR,1BR,2BR,3BR", "48999,700,800,1000,1200")
    probs: list[str] = []
    assert ry.load_safmr(p, probs) == {} and "missing column(s) 4BR" in probs[0]


def test_loader_without_a_problems_list_warns_instead_of_staying_silent(tmp_path):
    p = write_csv(tmp_path / "w.csv", "ZIP,0BR,1BR,2BR,3BR,4BR", "1234,700,800,1000,1200,1400")
    with pytest.warns(UserWarning):
        assert ry.load_safmr(p) == {}


def test_loader_reads_a_bom_and_blank_lines_and_leaves_the_file_alone(tmp_path):
    p = tmp_path / "bom.csv"
    p.write_bytes("﻿ZIP,0BR,1BR,2BR,3BR,4BR\n\n48999,700,800,1000,1200,1400\n,,,,,\n".encode("utf-8"))
    before = p.read_bytes()
    assert set(ry.load_safmr(p)) == {"48999"} and p.read_bytes() == before


def test_loader_default_path_is_the_git_ignored_hud_file():
    assert ry.DEFAULT_SAFMR_PATH == ROOT / "data" / "hud" / "safmr_fy2027.csv"


def test_loader_reads_an_xlsx_when_openpyxl_is_installed(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["ZIP", "SAFMR 0BR", "SAFMR 1BR", "SAFMR 2BR", "SAFMR 3BR", "SAFMR 4BR"])
    ws.append([48999, 700, 800, 1000, 1200, 1400])
    p = tmp_path / "t.xlsx"
    wb.save(p)
    assert ry.load_safmr(p)["48999"][3] == 1200


# ---------------------------------------------------------------------------------------------------------------------------------
# the YAML and the hint
# ---------------------------------------------------------------------------------------------------------------------------------
def test_every_yaml_assumption_has_a_source_and_the_operators_values():
    raw = yaml.safe_load((ROOT / "config" / "rental_yield.yaml").read_text(encoding="utf-8"))
    assert set(raw) == set(ry.DEFAULTS)
    for key, entry in raw.items():
        assert isinstance(entry, dict) and "value" in entry and str(entry.get("source") or "").strip(), key
    c = ry.load_config()
    assert (c["cap_rate"], c["arv_factor"], c["opex_ratio"], c["compliance_buffer_per_unit"], c["opex_includes_taxes"]) == (0.09, 0.78, 0.47, 3000, False)
    for key in ("cap_rate", "arv_factor", "opex_ratio", "opex_includes_taxes", "compliance_buffer_per_unit", "vacancy_rate"):
        assert raw[key]["source"] == "operator-supplied, unverified"
    assert c.placeholders == ["millage"] and str(raw["millage"]["source"]).startswith("PLACEHOLDER")
    assert "placeholder:millage" in ry.rental_yield(zip_code="48999", arv=100_000, rehab=20_000, beds=3, sev=30_000, safmr=TABLE, config=c)["flags"]


@pytest.mark.parametrize("flip,rental,hint", [
    (40_000, 45_000, "rental"),        # exactly +5,000
    (40_000, 44_999, "both"),          # just inside the margin
    (40_000, 36_000, "both"),
    (40_000, 35_000, "flip"),          # exactly -5,000
    (15_000, 15_000, "both"),          # both at the floor
    (14_999, 14_999, "neither"),
    (0, 0, "neither"),
    (0, 20_000, "rental"),
    (30_000, 0, "flip"),
    (14_000, 16_000, "rental"),        # only the rental clears the floor, margin not reached
    (16_000, 14_000, "flip"),
    (10_000, 14_000, "neither"),       # 4,000 apart but neither reaches 15,000
    (None, 30_000, "rental"),
])
def test_exit_track_hint_thresholds(flip, rental, hint):
    assert ry.exit_track_hint(flip, rental) == hint


def test_exit_track_hint_is_none_without_a_rental_figure():
    assert ry.exit_track_hint(50_000, None) is None


# ---------------------------------------------------------------------------------------------------------------------------------
# the wiring into mi_auto_underwrite: additional, never binding
# ---------------------------------------------------------------------------------------------------------------------------------
def _load_uw(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mi_uw_rental_test", ROOT / "scripts" / "mi_auto_underwrite.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mi_uw_rental_test"] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    return mod


def _comp(pid, price, dlat, days=90, **over):
    """A comp sold `days` ago (distinct dates: the same price on two parcels the same day is a package deed and is dropped)."""
    return {"parcel_id": pid, "address": f"{pid} COMPTON AVE", "property_class": "401", "total_floor_area": 1100, "sale_date": (TODAY - timedelta(days=days)).isoformat(),
            "amt_sale_price": price, "_lat": 42.35 + dlat, "_lng": -83.1, **over}


SUBJ = {"parcel_id": "P-1", "street_number": 100, "street_name": "EXAMPLE", "address": "100 EXAMPLE", "property_class": "401", "total_floor_area": 1100, "year_built": 1925,
        "_lat": 42.35, "_lng": -83.1}
COMPS = [_comp("C1", 110000, .002), _comp("C2", 121000, .003), _comp("C3", 132000, .004), _comp("C4", 115500, .005, 100), _comp("C5", 126500, .006, 110), _comp("C6", 121000, .007, 120)]
MULTI_COMPS = [_comp(f"M{i}", price, .004 + .001 * i, 90 + 5 * i, use_code_description="TWO FAMILY", building_style="Two Family Flat")
               for i, price in enumerate((66000, 77000, 88000, 99000, 110000, 121000))]


def _vision():
    sc = {"score": 2, "notes": "ok"}
    return {"roof": sc, "windows": sc, "siding": sc, "board_ups": {"score": 0, "notes": "none"}, "interior": sc, "systems": sc, "rehab_tier": "medium", "retail_condition": False,
            "confidence": "medium", "evidence_notes": "listing", "summary": "Dated but sound."}


def _item(**over):
    base = {"id": "T1", "state": "MI", "status": "queued", "city": "Detroit", "zip": "48999", "street": "100 Example St", "ask": 100000,
            "audit": {"raw": {"description": {"text": "Dated house sold as-is, needs updating."}}}}
    base.update(over)
    return base


def _price(uw, item, subj=None, monkeypatch=None):
    be = uw.FixtureBackend({"items": {"T1": {"subject": dict(subj or SUBJ), "comps": [dict(c) for c in COMPS], "demolition": None, "photos": 0, "vision": _vision()}}})
    prep = uw.prepare(item, be, TODAY)
    return uw.finalize(item, prep, _vision(), TODAY)


def test_allowed_fields_gain_exactly_the_three_rental_fields(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    old = ("comps", "arv", "rehab", "buyer_max", "opening", "ceiling", "lowball_guard", "arv_verified", "record_state", "needs_review", "streetview_url", "low_tier_caution",
           "area_ppsf", "unit_branch", "operator_state", "uw_source", "uw_date", "uw_notes")
    assert set(uw.ALLOWED_FIELDS) - set(old) == {"rental_buyer_max", "rental_notes", "exit_track_hint"} and set(old) <= set(uw.ALLOWED_FIELDS)
    assert len(uw.ALLOWED_FIELDS) == len(set(uw.ALLOWED_FIELDS)) == len(old) + 3


def test_without_a_safmr_table_the_flip_numbers_are_unchanged_and_the_rental_fields_say_why(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    monkeypatch.setenv(ry.SAFMR_ENV, str(tmp_path / "none.csv"))
    f = _price(uw, _item()).fields
    assert f["rental_buyer_max"] is None and f["exit_track_hint"] is None and f["rental_notes"] == "rental head off: no_safmr_table"
    assert set(f) <= set(uw.ALLOWED_FIELDS)
    assert (f["arv"], f["rehab"], f["buyer_max"], f["opening"], f["ceiling"], f["lowball_guard"], f["arv_verified"]) == (121000, 38500, 46000, 31000, 38000, True, True)
    monkeypatch.setattr(uw, "rental_fields", lambda *a, **k: {})            # the same item with the rental head switched off entirely
    off = _price(uw, _item()).fields
    assert {k: v for k, v in f.items() if not k.startswith(("rental_", "exit_"))} == off


def test_with_a_table_the_rental_fields_are_added_and_no_flip_field_moves(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    real = uw.rental_fields
    monkeypatch.setattr(uw, "rental_fields", lambda *a, **k: {})
    base = _price(uw, _item()).fields
    monkeypatch.setattr(uw, "rental_fields", real)
    p = write_csv(tmp_path / "safmr.csv", "ZIP,0BR,1BR,2BR,3BR,4BR", "48999,700,800,1000,1200,1400")
    monkeypatch.setenv(ry.SAFMR_ENV, str(p))
    ry._SAFMR_CACHE.clear()
    f = _price(uw, _item(beds=3, sev=30000)).fields
    assert {k: v for k, v in f.items() if not k.startswith(("rental_", "exit_"))} == base      # every flip field, needs_review and the notes included
    assert set(f) <= set(uw.ALLOWED_FIELDS)
    # ARV 121,000, rehab 38,500: cap value (14,400 - 6,768 - 2,400) / 0.09 = 58,133 < 0.78 x 121,000 = 94,380; 58,133 - 38,500 - 3,000 = 16,633 -> 16,000
    assert f["rental_buyer_max"] == 16_000 and "cap binds" in f["rental_notes"] and "payment standard" in f["rental_notes"]
    assert f["buyer_max"] == 46_000 and f["exit_track_hint"] == "flip"                    # 46,000 beats 16,000 by far


def test_a_multi_unit_house_still_gets_a_rental_figure_but_stays_unverified(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    p = write_csv(tmp_path / "safmr.csv", "ZIP,0BR,1BR,2BR,3BR,4BR", "48999,700,800,1000,1200,1400")
    monkeypatch.setenv(ry.SAFMR_ENV, str(p))
    ry._SAFMR_CACHE.clear()
    subj = {**SUBJ, "use_code_description": "TWO FAMILY"}
    be = uw.FixtureBackend({"items": {"T1": {"subject": subj, "comps_multi": [dict(c) for c in MULTI_COMPS], "demolition": None, "photos": 0, "vision": _vision()}}})
    item = _item(sev=25000)
    prep = uw.prepare(item, be, TODAY)
    f = uw.finalize(item, prep, _vision(), TODAY).fields
    assert f["unit_branch"] == "multi" and f["arv_verified"] is False and f["needs_review"] is True
    assert f["rental_buyer_max"] is not None and "multi_unit_unverified" in f["rental_notes"] and "2 units x 2BR" in f["rental_notes"]


def test_a_rental_head_crash_never_breaks_the_underwrite(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    def boom(**kw):
        raise ZeroDivisionError("x")
    monkeypatch.setattr(uw.ry, "rental_yield", boom)
    f = _price(uw, _item()).fields
    assert f["rental_buyer_max"] is None and f["rental_notes"] == "rental head error: ZeroDivisionError" and f["buyer_max"] == 46_000


def test_rental_fields_pass_the_queue_writers_own_validation(tmp_path, monkeypatch):
    uw = _load_uw(tmp_path, monkeypatch)
    qo = uw._qo()
    for k, v in (("rental_buyer_max", 16000), ("rental_buyer_max", None), ("rental_notes", "x"), ("exit_track_hint", "both")):
        assert qo.validate_set(k, v) is None


def test_the_new_files_carry_no_contact_details_or_walk_away_figures():
    for rel in ("config/rental_yield.yaml", "engine/rental_yield.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(r"\w@\w", text)
        assert "walk-away" not in text.lower() and "walkaway" not in text.lower()
