"""Spatial AVM training scaffold (scripts/train_spatial_avm.py). Pure-python parts run everywhere; anything that needs lightgbm / numpy / h3 is importorskip'd.
Every parcel, coordinate and price here is invented."""
from __future__ import annotations

import importlib.util
import json
import math
import socket
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import train_spatial_avm as avm  # noqa: E402

D0 = date(2026, 1, 1)
HEADER = "parcel_id,lat,lng,sale_date,sale_price,floor_area,year_built,use_code_description,building_style,sev,property_class"


def sale(pid, lat=42.0, lng=-83.0, days=0, price=100_000.0, sqft=1000.0, cls="sfh", yb=1925, sev=None):
    return avm.Sale(pid, lat, lng, D0 + timedelta(days=days), price, sqft, yb, cls, sev)


# ---------------------------------------------------------------------------------------------------------------------------------
# lazy imports: the module loads with none of the heavy packages
# ---------------------------------------------------------------------------------------------------------------------------------
def test_module_imports_without_loading_any_optional_package():
    code = ("import sys, importlib.util\n"
            "spec = importlib.util.spec_from_file_location('avm_probe', %r)\n"
            "m = importlib.util.module_from_spec(spec); sys.modules['avm_probe'] = m; spec.loader.exec_module(m)\n"
            "bad = [n for n in ('lightgbm', 'h3', 'numpy', 'pandas', 'sklearn', 'scipy') if n in sys.modules]\n"
            "print('LOADED:' + ','.join(bad))\n" % str(ROOT / "scripts" / "train_spatial_avm.py"))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr[-400:]
    assert out.stdout.strip() == "LOADED:"


def test_need_raises_a_clear_error_when_a_package_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "lightgbm", None)                 # makes `import lightgbm` raise ImportError
    with pytest.raises(avm.MissingDependency) as e:
        avm.need("lightgbm", "the quantile heads")
    assert "lightgbm is not installed" in str(e.value) and "deploy/requirements-avm.txt" in str(e.value)


def test_selftest_is_skipped_with_a_message_when_lightgbm_is_absent(monkeypatch):
    monkeypatch.setattr(avm, "have", lambda m: False)
    lines: list[str] = []
    assert avm.main(["--selftest"], out=lines.append) == 0
    assert len(lines) == 1 and lines[0].startswith("SELFTEST SKIPPED") and "lightgbm" in lines[0]


def test_train_without_lightgbm_exits_3_with_the_install_hint(tmp_path, monkeypatch):
    csv_path = write_csv(tmp_path / "s.csv", [(f"P{i}", 42.0 + i * 1e-4, -83.0, (D0 + timedelta(days=i)).isoformat(), 90_000 + i, 1000, 1925, "SINGLE FAMILY", "", "", "401")
                                              for i in range(400)])
    monkeypatch.setitem(sys.modules, "lightgbm", None)
    lines: list[str] = []
    assert avm.main(["--train", "--csv", str(csv_path)], out=lines.append) == 3
    assert "pip install -r deploy/requirements-avm.txt" in lines[-1]


def test_plan_needs_no_file_and_no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("--plan opened a socket")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    lines: list[str] = []
    assert avm.main(["--plan"], out=lines.append) == 0
    text = "\n".join(lines)
    assert "never mixed" in text and "conformal" in text and "never Google" in text and "deploy/requirements-avm.txt" in text


# ---------------------------------------------------------------------------------------------------------------------------------
# geometry, dates, cells
# ---------------------------------------------------------------------------------------------------------------------------------
def test_haversine_known_distances():
    assert avm.haversine_miles(42.0, -83.0, 42.0, -83.0) == 0.0
    assert avm.haversine_miles(42.0, -83.0, 43.0, -83.0) == pytest.approx(69.09, abs=0.05)         # one degree of latitude
    assert avm.haversine_miles(42.0, -83.0, 42.1, -83.2) == pytest.approx(avm.haversine_miles(42.1, -83.2, 42.0, -83.0))
    assert avm.haversine_miles(0.0, 0.0, 0.0, 180.0) == pytest.approx(math.pi * avm.EARTH_RADIUS_MILES)


@pytest.mark.parametrize("raw,expected", [("2026-03-05", date(2026, 3, 5)), ("2026-03-05T14:30:00Z", date(2026, 3, 5)), (date(2026, 3, 5), date(2026, 3, 5)),
                                          (1772668800000, date(2026, 3, 5)), ("1772668800000", date(2026, 3, 5)), ("2026-13-45", None), ("soon", None), (None, None), ("", None)])
def test_parse_day(raw, expected):
    assert avm.parse_day(raw) == expected


def test_grid_cell_fallback_is_deterministic_and_local():
    a = avm.grid_cell(42.3501, -83.1001)
    assert a == avm.grid_cell(42.3501, -83.1001) == avm.cell_id(42.3501, -83.1001, backend="grid")
    assert a == avm.grid_cell(42.3502, -83.1002) and a != avm.grid_cell(42.4501, -83.1001) and a.startswith("g")


def test_h3_cells_when_h3_is_installed():
    h3 = pytest.importorskip("h3")
    c = avm.cell_id(42.3501, -83.1001, backend="h3")
    assert c == avm.cell_id(42.3501, -83.1001, backend="h3") and h3.is_valid_cell(c) and h3.get_resolution(c) == avm.H3_RESOLUTION
    assert avm.cell_backend() == "h3"


# ---------------------------------------------------------------------------------------------------------------------------------
# unit class
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("use,style", [("TWO FAMILY", None), ("THREE FAMILY", ""), ("FOUR FAMILY", "x"), ("INCOME BUNGALOW", None), ("SINGLE FAMILY", "Two Family Flat"),
                                        ("SINGLE FAMILY", "Large Flats"), ("SINGLE FAMILY", "Single Family"), ("HALF DUPLEX", "1/2 Duplex"), (None, None), ("", "")])
def test_unit_class_agrees_with_the_underwriters_is_multi_family(use, style):
    spec = importlib.util.spec_from_file_location("mi_uw_for_avm_test", ROOT / "scripts" / "mi_auto_underwrite.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mi_uw_for_avm_test"] = mod
    spec.loader.exec_module(mod)
    row = {"use_code_description": use, "building_style": style}
    assert (avm.unit_class_of(use, style) == "multi") is mod.is_multi_family(row)


# ---------------------------------------------------------------------------------------------------------------------------------
# the csv schema validator
# ---------------------------------------------------------------------------------------------------------------------------------
def write_csv(path: Path, rows, header: str = HEADER) -> Path:
    lines = [header] + [",".join(str(v) for v in r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_validator_accepts_good_rows_and_derives_the_unit_class(tmp_path):
    p = write_csv(tmp_path / "ok.csv", [("A1", 42.35, -83.1, "2026-02-01", 90000, 1100, 1925, "SINGLE FAMILY", "Single Family", 31000, "401"),
                                        ("A2", 42.36, -83.1, "2026-02-02T10:00:00", '"$120,000"', 1500, "", "TWO FAMILY", "Two Family Flat", "", "401"),
                                        ("A3", 42.37, -83.1, "2026-02-03", 80000, 900, 1950, "SINGLE FAMILY", "", "", "401")])
    sales, problems = avm.validate_csv(p)
    assert problems == [] and [s.unit_class for s in sales] == ["sfh", "multi", "sfh"] and sales[1].price == 120000 and sales[1].year_built is None and sales[0].sev == 31000
    assert sales[1].day == date(2026, 2, 2) and sales[2].sev is None


def test_validator_rejects_bad_rows_with_one_line_reasons(tmp_path):
    good = ("G", 42.35, -83.1, "2026-02-01", 90000, 1100, 1925, "SINGLE FAMILY", "", "", "401")
    rows = [good,
            ("", 42.35, -83.1, "2026-02-01", 90000, 1100, 1925, "SINGLE FAMILY", "", "", "401"),                  # blank id
            ("B1", 95.0, -83.1, "2026-02-01", 90000, 1100, 1925, "SINGLE FAMILY", "", "", "401"),                  # latitude out of range
            ("B2", 0, 0, "2026-02-01", 90000, 1100, 1925, "SINGLE FAMILY", "", "", "401"),                         # null island
            ("B3", 42.35, -83.1, "someday", 90000, 1100, 1925, "SINGLE FAMILY", "", "", "401"),
            ("B4", 42.35, -83.1, "2026-02-01", 100, 1100, 1925, "SINGLE FAMILY", "", "", "401"),                   # nominal deed
            ("B5", 42.35, -83.1, "2026-02-01", 90000, 0, 1925, "SINGLE FAMILY", "", "", "401"),
            ("B6", 42.35, -83.1, "2026-02-01", 90000, 1100, 1492, "SINGLE FAMILY", "", "", "401"),
            ("B7", 42.35, -83.1, "2026-02-01", "n/a", 1100, 1925, "SINGLE FAMILY", "", "", "401")]
    sales, problems = avm.validate_csv(write_csv(tmp_path / "bad.csv", rows))
    assert [s.parcel_id for s in sales] == ["G"] and len(problems) == 8
    assert problems[0].startswith("row 3:") and "parcel_id is blank" in problems[0]
    text = "\n".join(problems)
    for needle in ("lat / lng", "sale_date", "nominal", "floor_area", "year_built", "sale_price"):
        assert needle in text
    assert "B7" not in text and "n/a" not in text               # a reason never repeats the row's contents


def test_validator_missing_columns_and_empty_files_raise_clear_errors(tmp_path):
    with pytest.raises(avm.AvmDataError, match="missing required column.*floor_area"):
        avm.validate_csv(write_csv(tmp_path / "m.csv", [("A", 42.0, -83.0, "2026-01-01", 90000, "x")], "parcel_id,lat,lng,sale_date,sale_price,notes"))
    with pytest.raises(avm.AvmDataError, match="unit_class"):
        avm.validate_csv(write_csv(tmp_path / "n.csv", [("A", 42.0, -83.0, "2026-01-01", 90000, 1000)], "parcel_id,lat,lng,sale_date,sale_price,floor_area"))
    with pytest.raises(avm.AvmDataError, match="no valid rows"):
        avm.validate_csv(write_csv(tmp_path / "e.csv", [("A", 42.0, -83.0, "2026-01-01", 5, 1000, 1925, "SINGLE FAMILY", "", "", "401")]))
    with pytest.raises(avm.AvmDataError, match="file not found"):
        avm.validate_csv(tmp_path / "absent.csv")


def test_validator_only_class_filter_and_explicit_unit_class(tmp_path):
    p = write_csv(tmp_path / "c.csv", [("A", 42.0, -83.0, "2026-01-01", 90000, 1000, 1925, "SINGLE FAMILY", "", "", "401"),
                                       ("B", 42.0, -83.0, "2026-01-02", 90000, 1000, 1925, "SINGLE FAMILY", "", "", "402")])
    sales, problems = avm.validate_csv(p, only_class="401")
    assert [s.parcel_id for s in sales] == ["A"] and "property_class is not 401" in problems[0]
    q = write_csv(tmp_path / "u.csv", [("A", 42.0, -83.0, "2026-01-01", 90000, 1000, "multi"), ("B", 42.0, -83.0, "2026-01-02", 90000, 1000, "triplex")],
                  "parcel_id,lat,lng,sale_date,sale_price,floor_area,unit_class")
    sales, problems = avm.validate_csv(q)
    assert [s.unit_class for s in sales] == ["multi"] and "neither sfh nor multi" in problems[0]


def test_open_data_adapter_maps_the_layer_columns():
    rows = [{"parcel_id": "X1", "_lat": 42.35, "_lng": -83.1, "sale_date": "2026-02-01", "amt_sale_price": 90000, "total_floor_area": 1100, "year_built": 1925,
             "use_code_description": "TWO FAMILY", "building_style": "Two Family Flat"},
            {"parcel_id": "X2", "_lat": None, "_lng": None, "sale_date": "2026-02-01", "amt_sale_price": 90000, "total_floor_area": 1100}]
    sales, problems = avm.sales_from_open_data(rows)
    assert len(sales) == 1 and sales[0].unit_class == "multi" and len(problems) == 1 and "lat / lng" in problems[0]


# ---------------------------------------------------------------------------------------------------------------------------------
# time split
# ---------------------------------------------------------------------------------------------------------------------------------
def test_time_split_cuts_by_time_in_proportion():
    days = [D0 + timedelta(days=i) for i in range(20)]
    tr, ca, te = avm.time_split(list(reversed(days)))                    # input order does not matter
    by = lambda idx: sorted(list(reversed(days))[i] for i in idx)         # noqa: E731
    assert (len(tr), len(ca), len(te)) == (12, 4, 4)
    assert max(by(tr)) < min(by(ca)) and max(by(ca)) < min(by(te))
    assert by(tr)[0] == days[0] and by(te)[-1] == days[-1]


def test_time_split_never_splits_one_day_across_folds():
    days = [D0] * 6 + [D0 + timedelta(days=1)] * 8 + [D0 + timedelta(days=2)] * 4 + [D0 + timedelta(days=3)] * 2
    tr, ca, te = avm.time_split(days)
    folds = {d: {k for k, f in enumerate((tr, ca, te)) if any(days[i] == d for i in f)} for d in set(days)}
    assert all(len(v) == 1 for v in folds.values())
    assert sorted(tr + ca + te) == list(range(len(days)))


def test_time_split_errors():
    with pytest.raises(avm.AvmDataError, match="too few"):
        avm.time_split([D0] * 5)
    with pytest.raises(avm.AvmDataError, match="too clustered"):
        avm.time_split([D0] * 30)
    with pytest.raises(avm.AvmDataError, match="fractions"):
        avm.time_split([D0 + timedelta(days=i) for i in range(30)], (0.5, 0.2, 0.2))


# ---------------------------------------------------------------------------------------------------------------------------------
# conformal arithmetic, by hand
# ---------------------------------------------------------------------------------------------------------------------------------
def test_conformity_scores_are_negative_inside_and_positive_outside():
    #           inside   below    above    on the edge
    y = [10.0, 7.0, 15.0, 12.0]
    assert avm.conformity_scores(y, [9.0] * 4, [12.0] * 4) == [-1.0, 2.0, 3.0, 0.0]


def test_conformal_quantile_worked_example():
    # n = 10, alpha = 0.2: rank = ceil(11 x 0.8) = ceil(8.8) = 9, so the 9th smallest score; (1 - alpha)(1 + 1/n) = 0.88
    scores = [0.5, -0.2, 0.1, 0.3, 0.05, 0.8, -0.1, 0.2, 0.4, 0.0]
    assert sorted(scores)[8] == 0.5 and avm.conformal_quantile(scores, 0.2) == 0.5
    # n = 9, alpha = 0.1: rank = ceil(10 x 0.9) = 9 -> the maximum (a float product like 9.000000000000002 must not push it to 10)
    assert avm.conformal_quantile(list(range(9)), 0.1) == 8
    # n = 4, alpha = 0.2: rank = ceil(5 x 0.8) = 4 -> the maximum;  n = 3: rank ceil(3.2) = 4 > n -> no finite guarantee
    assert avm.conformal_quantile([1.0, 2.0, 3.0, 4.0], 0.2) == 4.0 and avm.conformal_quantile([1.0, 2.0, 3.0], 0.2) == math.inf
    # n = 100, alpha = 0.2: rank ceil(101 x 0.8) = ceil(80.8) = 81
    assert avm.conformal_quantile(list(range(100)), 0.2) == 80


def test_conformal_quantile_rejects_nonsense():
    with pytest.raises(avm.AvmDataError):
        avm.conformal_quantile([], 0.2)
    with pytest.raises(avm.AvmDataError):
        avm.conformal_quantile([1.0], 1.5)


def test_widening_restores_coverage_in_a_worked_example():
    lo, hi = [0.0, 0.0, 0.0, 0.0, 0.0], [1.0, 1.0, 1.0, 1.0, 1.0]
    y_cal = [0.5, 1.2, -0.1, 0.9, 1.5]                      # scores -0.5, 0.2, 0.1, -0.1, 0.5
    qhat = avm.conformal_quantile(avm.conformity_scores(y_cal, lo, hi), 0.2)       # n = 5: rank ceil(6 x 0.8) = 5 -> 0.5
    assert qhat == 0.5
    w_lo, w_hi = avm.widen(lo, hi, qhat)
    assert (w_lo[0], w_hi[0]) == (-0.5, 1.5)
    y_test = [0.5, 1.4, -0.4, 1.9, 0.0]
    assert avm.coverage(y_test, lo, hi) == pytest.approx(2 / 5) and avm.coverage(y_test, w_lo, w_hi) == pytest.approx(4 / 5)
    assert math.isnan(avm.coverage([], [], []))


def test_rearrange_sorts_crossing_quantiles():
    lo, mid, hi = avm.rearrange([3.0, 1.0], [2.0, 2.0], [1.0, 3.0])
    assert (lo, mid, hi) == ([1.0, 1.0], [2.0, 2.0], [3.0, 3.0])


# ---------------------------------------------------------------------------------------------------------------------------------
# the kNN feature builder
# ---------------------------------------------------------------------------------------------------------------------------------
def line_sales(n=5, cls="sfh"):
    """n earlier sales north of the origin at 0.001-degree steps, $/sqft 10, 20, 30, ... (1,000 sqft each)."""
    return [sale(f"E{i}", lat=42.0 + 0.001 * (i + 1), days=i, price=10_000.0 * (i + 1), cls=cls) for i in range(n)]


def test_features_by_hand_median_weighted_mean_distance_and_age():
    sales = line_sales(5) + [sale("T", days=30, price=200_000)]
    ordered, feats = avm.build_features(sales, use_numpy=False)
    f = feats[ordered.index(next(s for s in ordered if s.parcel_id == "T"))]
    d = [avm.haversine_miles(42.0, -83.0, 42.0 + 0.001 * (i + 1), -83.0) for i in range(5)]
    assert f["nn_count"] == 5.0 and f["nn_med_ppsf_k5"] == 30.0 and f["nn_med_ppsf_k10"] == 30.0 and f["nn_med_ppsf_k20"] == 30.0
    w = [math.exp(-x / 0.35) for x in d]
    assert f["nn_wmean_ppsf_k10"] == pytest.approx(sum(wi * 10.0 * (i + 1) for i, wi in enumerate(w)) / sum(w))
    assert f["nn_dist_k10_mean"] == pytest.approx(sum(d) / 5)
    assert f["nn_age_months_k10_mean"] == pytest.approx(sum((30 - i) for i in range(5)) / 5 / avm.DAYS_PER_MONTH)
    assert f["sqft"] == 1000.0 and f["log_sqft"] == pytest.approx(math.log(1000)) and f["age_years"] == 2026 - 1925 and f["sev"] is None and f["sev_ppsf"] is None


def test_k_nearest_means_only_the_nearest_k_count():
    sales = line_sales(12) + [sale("T", days=40)]
    ordered, feats = avm.build_features(sales, use_numpy=False)
    f = feats[[s.parcel_id for s in ordered].index("T")]
    assert f["nn_count"] == 12.0 and f["nn_med_ppsf_k5"] == 30.0                 # nearest five: 10..50
    assert f["nn_med_ppsf_k10"] == 55.0 and f["nn_med_ppsf_k20"] == 65.0         # nearest ten: 10..100 -> 55; all twelve: 10..120 -> 65


def test_only_strictly_earlier_other_parcel_sales_are_neighbours():
    sales = line_sales(4) + [sale("T", days=10),
                             sale("SAMEDAY", lat=42.0005, days=10, price=900_000.0),          # same day: not a neighbour
                             sale("LATER", lat=42.0005, days=11, price=900_000.0),             # later: not a neighbour
                             sale("T", lat=42.0, days=2, price=900_000.0)]                     # the same parcel's own earlier sale: excluded
    ordered, feats = avm.build_features(sales, use_numpy=False)
    f = feats[[i for i, s in enumerate(ordered) if s.parcel_id == "T" and s.day == D0 + timedelta(days=10)][0]]
    assert f["nn_count"] == 4.0 and f["nn_med_ppsf_k5"] == 25.0                  # only E0..E3 (10, 20, 30, 40): the median is 25


def test_too_few_neighbours_gives_missing_features():
    sales = line_sales(2) + [sale("T", days=20)]
    ordered, feats = avm.build_features(sales, use_numpy=False)
    f = feats[[s.parcel_id for s in ordered].index("T")]
    assert f["nn_count"] == 2.0 and f["nn_med_ppsf_k5"] is None and f["nn_wmean_ppsf_k10"] is None and f["nn_age_months_k10_mean"] is None
    first = feats[0]
    assert first["nn_count"] == 0.0 and first["nn_med_ppsf_k5"] is None
    assert avm.build_features(sales, min_neighbors=2, use_numpy=False)[1][-1]["nn_med_ppsf_k5"] is not None


def test_unit_classes_never_mix_in_the_neighbour_pools():
    sfh = line_sales(6, "sfh") + [sale("TS", days=30, cls="sfh")]
    multi_target = sale("TM", days=30, cls="multi", price=300_000)
    mixed = sfh + [multi_target] + [sale(f"M{i}", lat=42.0003 * (1 + i * 1e-6), days=i, price=500_000.0 * (i + 1), cls="multi") for i in range(5)]
    o1, f1 = avm.build_features(mixed, use_numpy=False)
    by = {(s.parcel_id): f for s, f in zip(o1, f1)}
    assert by["TS"]["nn_count"] == 6.0 and by["TS"]["nn_med_ppsf_k5"] == 30.0           # untouched by the 5 multi sales sitting right on top of it
    assert by["TM"]["nn_count"] == 5.0 and by["TM"]["nn_med_ppsf_k5"] == 1500.0         # five multi neighbours (500..2,500 $/sqft), none of the sfh ones
    o2, f2 = avm.build_features(sfh, use_numpy=False)                                    # the sfh features are identical without any multi rows present
    assert {s.parcel_id: f for s, f in zip(o2, f2)}["TS"] == by["TS"]
    lone = [*line_sales(6, "sfh"), sale("TM", days=30, cls="multi")]
    o3, f3 = avm.build_features(lone, use_numpy=False)
    assert {s.parcel_id: f for s, f in zip(o3, f3)}["TM"]["nn_count"] == 0.0             # a multi house among only sfh sales has no neighbours at all


def test_python_and_numpy_neighbour_search_agree():
    pytest.importorskip("numpy")
    import random
    rng = random.Random(3)
    sales = [sale(f"P{i}", lat=42.3 + rng.uniform(-0.03, 0.03), lng=-83.1 + rng.uniform(-0.03, 0.03), days=rng.randrange(300), price=rng.uniform(30_000, 200_000),
                  sqft=rng.uniform(700, 2000), cls=rng.choice(("sfh", "multi"))) for i in range(160)]
    sales += [sale("P5", lat=42.3, lng=-83.1, days=290, price=77_000.0, cls="sfh")]            # a second sale of an existing parcel id
    o1, f1 = avm.build_features(sales, use_numpy=False)
    o2, f2 = avm.build_features(sales, use_numpy=True)
    assert [s.parcel_id for s in o1] == [s.parcel_id for s in o2]
    for a, b in zip(f1, f2):
        assert a.keys() == b.keys()
        for k in a:
            assert (a[k] is None and b[k] is None) or a[k] == pytest.approx(b[k], rel=1e-9, abs=1e-9), k


def test_features_are_sorted_by_day_and_the_ids_survive():
    sales = [sale("B", days=5), sale("A", days=5), sale("C", days=1)]
    ordered, feats = avm.build_features(sales, use_numpy=False)
    assert [s.parcel_id for s in ordered] == ["C", "A", "B"] and len(feats) == 3


def test_feature_matrix_uses_nan_for_missing_and_the_cell_code_last():
    f = {name: 1.0 for name in avm.FEATURE_NAMES[:-1]}
    f["sev"] = None
    codes = avm.fit_cell_codes(["a", "a", "a", "a", "a", "b"], min_count=5)
    assert codes == {"a": 0}
    m = avm.feature_matrix([f, f], ["a", "b"], codes)
    assert len(m[0]) == len(avm.FEATURE_NAMES) and avm.FEATURE_NAMES[-1] == avm.CATEGORICAL_FEATURE == "cell_code"
    assert m[0][-1] == 0.0 and math.isnan(m[1][-1]) and math.isnan(m[0][avm.FEATURE_NAMES.index("sev")])


def test_train_class_refuses_a_mixed_unit_class_list_before_anything_else():
    with pytest.raises(avm.AvmDataError, match="never mixed"):
        avm.train_class([sale("A", cls="sfh"), sale("B", cls="multi")], "sfh")


# ---------------------------------------------------------------------------------------------------------------------------------
# the model path (needs lightgbm, numpy and scikit-learn)
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def trained():
    pytest.importorskip("lightgbm")
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    sales = avm.synthetic_sales(n_sfh=900, n_multi=500, seed=11)
    return sales, avm.fit_all(sales, params={"n_estimators": 60})


def test_two_separate_heads_with_calibration_and_a_sane_coverage_report(trained):
    sales, res = trained
    assert set(res) == {"sfh", "multi"}
    for cls, r in res.items():
        rep = r["report"]
        assert r["status"] == "trained" and set(r["models"]) == {0.1, 0.5, 0.9} and rep["unit_class"] == cls
        assert rep["train_rows"] + rep["calibration_rows"] + rep["test_rows"] == rep["rows"] - rep["dropped_cold_start"]
        assert rep["folds"]["train_through"] < rep["folds"]["calibration_through"] < rep["folds"]["test_through"]
        assert 0.55 <= rep["coverage_after_conformal"] <= 0.97 and rep["coverage_after_conformal"] >= rep["coverage_before_conformal"] - 0.02
        assert math.isfinite(r["qhat"]) and rep["median_abs_pct_error_q50"] < 25 and rep["nominal_coverage"] == 0.8
    assert res["sfh"]["models"][0.5] is not res["multi"]["models"][0.5]


def test_each_class_head_only_ever_sees_its_own_rows(trained, monkeypatch):
    sales, _ = trained
    seen: list[set[str]] = []
    real = avm.build_features

    def spy(part, **kw):
        seen.append({s.unit_class for s in part})
        return real(part, **kw)

    monkeypatch.setattr(avm, "build_features", spy)
    avm.fit_all(sales[:700] + [s for s in sales if s.unit_class == "multi"][:300], params={"n_estimators": 10})
    assert seen and all(len(s) == 1 for s in seen)


def test_grid_fallback_trains_when_h3_is_missing(trained, monkeypatch):
    sales, _ = trained
    monkeypatch.setattr(avm, "cell_backend", lambda: "grid")
    res = avm.train_class([s for s in sales if s.unit_class == "sfh"], "sfh", params={"n_estimators": 30})
    assert res["status"] == "trained" and res["report"]["cell_backend"] == "grid"


def test_too_few_rows_skips_training(trained):
    sales, _ = trained
    res = avm.train_class([s for s in sales if s.unit_class == "multi"][:40], "multi")
    assert res["status"] == "insufficient_rows" and res["models"] == {}


def test_csv_round_trip_through_the_cli_and_saved_models(trained, tmp_path):
    sales, _ = trained
    rows = [(s.parcel_id, s.lat, s.lng, s.day.isoformat(), s.price, s.sqft, s.year_built or "", s.unit_class and ("TWO FAMILY" if s.unit_class == "multi" else "SINGLE FAMILY"),
             "", s.sev or "", "401") for s in sales]
    p = write_csv(tmp_path / "all.csv", rows)
    lines: list[str] = []
    out_dir = tmp_path / "models"
    assert avm.main(["--train", "--csv", str(p), "--estimators", "30", "--out-dir", str(out_dir)], out=lines.append) == 0
    text = "\n".join(lines)
    assert "[sfh]" in text and "[multi]" in text and "test coverage" in text
    meta = json.loads((out_dir / "report.json").read_text())
    assert set(meta) == {"sfh", "multi"} and meta["sfh"]["status"] == "trained"
    assert {x.name for x in out_dir.iterdir()} >= {"sfh_q10.txt", "sfh_q50.txt", "sfh_q90.txt", "multi_q10.txt", "report.json"}


def test_selftest_runs_end_to_end_and_prints_coverage():
    pytest.importorskip("lightgbm")
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    lines: list[str] = []
    assert avm.main(["--selftest", "--estimators", "40"], out=lines.append) == 0
    text = "\n".join(lines)
    assert "invented sales" in text and "[sfh]" in text and "[multi]" in text and "after" in text
