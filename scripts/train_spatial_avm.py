#!/usr/bin/env python3
"""Spatial automated valuation model (AVM) TRAINING SCAFFOLD. It is wired to nothing, sends nothing, writes nothing unless `--out-dir` is given, and
makes no network request at import time or anywhere else (the loader reads a LOCAL csv; `--plan` and `--selftest` need no file and no network).

WHAT IT BUILDS: per unit class, a three-quantile LightGBM head (alpha 0.1 / 0.5 / 0.9) over spatial features, with SPLIT CONFORMAL calibration so the 10-90 interval
is empirically honest, and a coverage report on a LATER test fold. Single family ("sfh") and 2-4 unit ("multi") sales are NEVER mixed: separate neighbour pools,
separate feature tables, separate models, separate calibration.

GOOGLE MAPS PLATFORM: nothing here touches Google (no geocoding, no Street View, no imagery; Terms 3.2.3 forbid caching or storing Google content and using it
outside a Google map). Coordinates come ONLY from municipal ArcGIS open data: the City of Detroit parcel layer's centroid (the `returnCentroid` fields that
scripts/mi_auto_underwrite.py's LiveBackend already reads as `_lat` / `_lng`), joined with the Assessor fields on the same row (floor area, year built, class,
use code, SEV / assessed). To build the csv from that layer, page `LiveBackend._query("parcels", params)` yourself (the same helper the underwriter uses) and pass the
rows to `sales_from_open_data()`; this file never calls it.

THE CSV (`--train --csv <file>`; header row required; columns case-sensitive, extra columns ignored):
    parcel_id            text, required, unique per parcel (two sales of one parcel are two rows with the same id)
    lat, lng             decimal degrees, required, -90..90 / -180..180 (open-data centroid, never a geocoder)
    sale_date            required, YYYY-MM-DD or an ISO date-time (a date-time is cut to its day)
    sale_price           required, dollars, >= --min-price (default 500: a recorded price under it is a nominal-consideration deed and is rejected)
    floor_area           required, square feet, > 0
    year_built           optional integer 1700..2100 (blank allowed)
    unit_class           "sfh" or "multi"; optional when use_code_description / building_style is present (then derived exactly like the underwriter's
                         is_multi_family: use code TWO / THREE / FOUR FAMILY or INCOME BUNGALOW, or a FLAT building style = "multi", else "sfh")
    use_code_description optional text (Assessor use code)        building_style  optional text (Assessor building style)
    sev                  optional State Equalized Value in dollars (blank allowed)
    property_class       optional; with --only-class 401 any other class is rejected
A bad row is rejected with a one-line reason (the row number, never its contents beyond the failing cell); the run stops (exit 2) only when a required column is missing or
no valid row is left. NOT done here and to be done upstream: package-deed removal (one price on 2+ parcels the same day), arm's-length screening beyond the nominal price floor,
renovation filters. The model learns what the rows it is given say.

FEATURES (computed from sales strictly EARLIER than the target's sale day, same unit class only, never the same parcel, so no row ever sees its own future):
    nn_med_ppsf_k5 / _k10 / _k20   median $/sqft of the k nearest earlier sales (haversine miles); fewer than --min-neighbors available = missing
    nn_wmean_ppsf_k10              the k=10 mean $/sqft weighted by distance decay exp(-d / --decay-miles) (default 0.35 mi)
    nn_dist_k10_mean               mean distance to those 10 (miles)       nn_age_months_k10_mean   mean months since THEY sold (the months-since-sale feature)
    nn_count                       neighbours found (capped at the largest k)
    sqft, log_sqft, age_years (sale year - year built), sev, sev_ppsf
    cell_code                      the Uber H3 cell (res 8) of the centroid, as a categorical code learned on the TRAIN fold only (cells seen under --min-cell-count times,
                                   and unseen cells, are missing). If `h3` is not installed the cell is a plain grid key (0.005 degrees, about 0.4 x 0.55 km) and the report
                                   says "grid", not "h3".
The target is log(sale_price). Quantiles are invariant under a monotone transform, so the interval maps back to dollars with exp(); conformity is computed on the log scale.

SPLIT CONFORMAL (per head): the sales are cut BY TIME (oldest 60% train, next 20% calibration, newest 20% test; a day is never split across folds). On the calibration fold
the conformity score of a row is max(q_lo - y, y - q_hi); with n scores and miscoverage alpha (= 1 - (0.9 - 0.1) = 0.2) the correction is the ceil((n + 1)(1 - alpha))-th smallest
score, i.e. the (1 - alpha)(1 + 1/n) empirical quantile; the interval becomes [q_lo - qhat, q_hi + qhat]. The report gives empirical coverage on the test fold before and after the
correction. Time-ordered folds break exchangeability a little (prices drift), so coverage is measured, never assumed.

    python scripts/train_spatial_avm.py --plan                         # what it would do; no network, no file
    python scripts/train_spatial_avm.py --selftest                     # synthetic data in memory, tiny models, prints coverage (skipped if lightgbm is missing)
    python scripts/train_spatial_avm.py --train --csv sales.csv [--out-dir data/avm] [--only-class 401]

Dependencies are imported lazily inside the functions that need them (deploy/requirements-avm.txt); the module imports cleanly with none of them installed.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import heapq
import importlib.util
import json
import math
import random
import re
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

ROOT = Path(__file__).resolve().parent.parent

UNIT_CLASSES = ("sfh", "multi")
QUANTILES = (0.1, 0.5, 0.9)
KS = (5, 10, 20)
EARTH_RADIUS_MILES = 3958.8
DAYS_PER_MONTH = 30.4375
DECAY_MILES = 0.35
MIN_NEIGHBORS = 3
MIN_PRICE = 500.0
H3_RESOLUTION = 8
GRID_DEGREES = 0.005
MIN_CELL_COUNT = 5
FOLD_FRACTIONS = (0.6, 0.2, 0.2)
MIN_ROWS_PER_CLASS = 150

REQUIRED_COLUMNS = ("parcel_id", "lat", "lng", "sale_date", "sale_price", "floor_area")
OPTIONAL_COLUMNS = ("year_built", "unit_class", "use_code_description", "building_style", "sev", "property_class")
FEATURE_NAMES = ("nn_med_ppsf_k5", "nn_med_ppsf_k10", "nn_med_ppsf_k20", "nn_wmean_ppsf_k10", "nn_dist_k10_mean", "nn_age_months_k10_mean", "nn_count",
                 "sqft", "log_sqft", "age_years", "sev", "sev_ppsf", "cell_code")
CATEGORICAL_FEATURE = "cell_code"
LIGHTGBM_PARAMS = {"n_estimators": 300, "learning_rate": 0.05, "num_leaves": 15, "min_child_samples": 20, "subsample": 0.8, "subsample_freq": 1, "colsample_bytree": 0.9,
                   "reg_lambda": 1.0, "verbose": -1, "n_jobs": 1, "random_state": 17, "deterministic": True, "force_row_wise": True}

# mirrors scripts/mi_auto_underwrite.py (MULTI_USE / MULTI_STYLE); tests/test_train_spatial_avm.py checks the two classifiers agree
MULTI_USE = re.compile(r"(?i)\b(?:two|three|four)[ -]?family\b|income bungalow")
MULTI_STYLE = re.compile(r"(?i)flat")

REQUIREMENTS_FILE = "deploy/requirements-avm.txt"


class AvmDataError(Exception):
    """The csv (or a split of it) cannot be used; the message is a short sentence."""


class MissingDependency(RuntimeError):
    """An optional package is not installed; the message says which and how to install it."""


def need(module: str, purpose: str = "") -> Any:
    """Import `module` lazily, or raise MissingDependency with an actionable message."""
    try:
        return __import__(module)
    except ImportError as exc:
        raise MissingDependency(f"{module} is not installed{(' (' + purpose + ')') if purpose else ''}: pip install -r {REQUIREMENTS_FILE}") from exc


def have(module: str) -> bool:
    """True when `module` can be found, WITHOUT importing it (so --plan never loads a heavy package)."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


# ---------------------------------------------------------------------------------------------------------------------------------
# records, parsing and validation (pure python)
# ---------------------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Sale:
    parcel_id: str
    lat: float
    lng: float
    day: date
    price: float
    sqft: float
    year_built: int | None
    unit_class: str
    sev: float | None = None

    @property
    def ppsf(self) -> float:
        return self.price / self.sqft


def unit_class_of(use_code_description: Any = None, building_style: Any = None) -> str:
    """"multi" for a 2-4 unit parcel (use code TWO / THREE / FOUR FAMILY or INCOME BUNGALOW, or a FLAT building style), else "sfh"."""
    if MULTI_USE.search(str(use_code_description or "")) or MULTI_STYLE.search(str(building_style or "")):
        return "multi"
    return "sfh"


def parse_day(v: Any) -> date | None:
    """A date from YYYY-MM-DD, an ISO date-time, a date / datetime, or ArcGIS epoch milliseconds; None when it is not one."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)) and math.isfinite(v) and abs(v) > 1e11:          # epoch milliseconds (CLAUDE.md: the layer usually gives an ISO string instead)
        return (datetime(1970, 1, 1) + timedelta(milliseconds=float(v))).date()
    s = str(v).strip()
    if re.fullmatch(r"\d{10,13}", s):
        return parse_day(int(s) if len(s) > 10 else int(s) * 1000)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _float(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    s = re.sub(r"[\s$,]", "", str(v)) if not isinstance(v, (int, float)) else v
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_row(raw: dict[str, Any], *, min_price: float = MIN_PRICE, only_class: str | None = None) -> tuple[Sale | None, str | None]:
    """One csv row -> (Sale, None) or (None, reason). The reason names the failing column only."""
    pid = str(raw.get("parcel_id") or "").strip()
    if not pid:
        return None, "parcel_id is blank"
    lat, lng = _float(raw.get("lat")), _float(raw.get("lng"))
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180) or (lat == 0 and lng == 0):
        return None, "lat / lng missing or out of range"
    day = parse_day(raw.get("sale_date"))
    if day is None:
        return None, "sale_date is not a date"
    price = _float(raw.get("sale_price"))
    if price is None or price < min_price:
        return None, f"sale_price missing or under ${min_price:,.0f} (a nominal deed)"
    sqft = _float(raw.get("floor_area"))
    if sqft is None or sqft <= 0:
        return None, "floor_area missing or not positive"
    yb_raw = str(raw.get("year_built") or "").strip()
    yb: int | None = None
    if yb_raw:
        f = _float(yb_raw)
        if f is None or not (1700 <= f <= 2100) or int(f) != f:
            return None, "year_built is not a year"
        yb = int(f)
    if only_class and str(raw.get("property_class") or "").strip() != only_class:
        return None, f"property_class is not {only_class}"
    uc = str(raw.get("unit_class") or "").strip().lower()
    if uc:
        if uc not in UNIT_CLASSES:
            return None, "unit_class is neither sfh nor multi"
    elif raw.get("use_code_description") or raw.get("building_style"):
        uc = unit_class_of(raw.get("use_code_description"), raw.get("building_style"))
    else:
        return None, "unit_class missing and no use_code_description / building_style to derive it from"
    sev = _float(raw.get("sev"))
    return Sale(pid, lat, lng, day, price, sqft, yb, uc, sev if sev and sev > 0 else None), None


def validate_csv(path: str | Path, *, min_price: float = MIN_PRICE, only_class: str | None = None) -> tuple[list[Sale], list[str]]:
    """Read and validate a local csv. Returns (valid sales, problems). Raises AvmDataError when the file is missing, a required column is absent, or no row is valid."""
    p = Path(path)
    if not p.exists():
        raise AvmDataError(f"{p.name}: file not found")
    sales: list[Sale] = []
    problems: list[str] = []
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        header = [h.strip() for h in (reader.fieldnames or [])]
        missing = [c for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise AvmDataError(f"{p.name}: missing required column(s): {', '.join(missing)}")
        if "unit_class" not in header and "use_code_description" not in header and "building_style" not in header:
            raise AvmDataError(f"{p.name}: needs a unit_class column, or use_code_description / building_style to derive it from")
        if only_class and "property_class" not in header:
            raise AvmDataError(f"{p.name}: --only-class needs a property_class column")
        for n, row in enumerate(reader, start=2):
            row = {(k or "").strip(): v for k, v in row.items()}
            if not any(str(v or "").strip() for v in row.values()):
                continue
            sale, why = parse_row(row, min_price=min_price, only_class=only_class)
            if sale is None:
                problems.append(f"row {n}: {why}")
            else:
                sales.append(sale)
    if not sales:
        raise AvmDataError(f"{p.name}: no valid rows ({len(problems)} rejected)")
    return sales, problems


def sales_from_open_data(rows: Iterable[dict[str, Any]], *, min_price: float = MIN_PRICE) -> tuple[list[Sale], list[str]]:
    """Adapter for the City of Detroit parcel layer rows `LiveBackend._query` returns (attributes plus the centroid as `_lat` / `_lng`): keys parcel_id, _lat, _lng, sale_date,
    amt_sale_price, total_floor_area, year_built, use_code_description, building_style, optional sev. A row that fails validation is skipped and reported."""
    sales: list[Sale] = []
    problems: list[str] = []
    for n, r in enumerate(rows, start=1):
        raw = {"parcel_id": r.get("parcel_id"), "lat": r.get("_lat"), "lng": r.get("_lng"), "sale_date": r.get("sale_date"), "sale_price": r.get("amt_sale_price"),
               "floor_area": r.get("total_floor_area"), "year_built": r.get("year_built"), "use_code_description": r.get("use_code_description"),
               "building_style": r.get("building_style"), "sev": r.get("sev") or r.get("assessed_value")}
        sale, why = parse_row(raw, min_price=min_price)
        if sale is None:
            problems.append(f"row {n}: {why}")
        else:
            sales.append(sale)
    return sales, problems


# ---------------------------------------------------------------------------------------------------------------------------------
# geometry, cells and the time split (pure python)
# ---------------------------------------------------------------------------------------------------------------------------------
def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def grid_cell(lat: float, lng: float, size_deg: float = GRID_DEGREES) -> str:
    """The documented fallback cell key when `h3` is not installed: a plain lat / lng grid."""
    return f"g{math.floor(lat / size_deg)}_{math.floor(lng / size_deg)}"


def cell_backend() -> str:
    """"h3" when the h3 package can be found, else "grid" (checked without importing it)."""
    return "h3" if have("h3") else "grid"


def cell_id(lat: float, lng: float, *, resolution: int = H3_RESOLUTION, backend: str | None = None) -> str:
    """The Uber H3 cell of a point (h3 v4 `latlng_to_cell`, or v3 `geo_to_h3`), or the plain grid key when h3 is absent. `backend` forces "h3" / "grid"."""
    backend = backend or cell_backend()
    if backend == "h3":
        h3 = need("h3", "H3 cells")
        fn = getattr(h3, "latlng_to_cell", None) or getattr(h3, "geo_to_h3")
        return str(fn(lat, lng, resolution))
    return grid_cell(lat, lng)


def time_split(days: Sequence[date], fractions: tuple[float, float, float] = FOLD_FRACTIONS) -> tuple[list[int], list[int], list[int]]:
    """Positions (indices into `days`) of the train / calibration / test folds, cut BY TIME: the oldest `fractions[0]` train, the next calibration, the newest test. The cut falls on
    a day boundary, so one day is never split across folds (a fold may therefore be a little larger or smaller than its fraction). Raises AvmDataError when a fold would be empty."""
    if abs(sum(fractions) - 1.0) > 1e-9 or min(fractions) <= 0:
        raise AvmDataError("fold fractions must be positive and add up to 1")
    n = len(days)
    if n < 10:
        raise AvmDataError(f"{n} rows is too few to split by time")
    ordered = sorted(days)
    cut1 = ordered[max(0, int(n * fractions[0] + 1e-9) - 1)]
    cut2 = ordered[max(0, int(n * (fractions[0] + fractions[1]) + 1e-9) - 1)]
    train = [i for i, d in enumerate(days) if d <= cut1]
    cal = [i for i, d in enumerate(days) if cut1 < d <= cut2]
    test = [i for i, d in enumerate(days) if d > cut2]
    if not train or not cal or not test:
        raise AvmDataError("the sale dates are too clustered to cut into train / calibration / test folds")
    return train, cal, test


# ---------------------------------------------------------------------------------------------------------------------------------
# conformal arithmetic (pure python)
# ---------------------------------------------------------------------------------------------------------------------------------
def conformity_scores(y: Sequence[float], q_lo: Sequence[float], q_hi: Sequence[float]) -> list[float]:
    """max(q_lo - y, y - q_hi) per row: negative when y sits inside the interval, positive by how far outside it is."""
    return [max(lo - t, t - hi) for t, lo, hi in zip(y, q_lo, q_hi)]


def conformal_quantile(scores: Sequence[float], alpha: float) -> float:
    """The split-conformal correction: the ceil((n + 1)(1 - alpha))-th smallest score (the (1 - alpha)(1 + 1/n) empirical quantile). +inf when n is too small for that rank
    (a distribution-free guarantee at this alpha is impossible); 0-length input is an error."""
    n = len(scores)
    if n == 0:
        raise AvmDataError("no calibration scores")
    if not 0 < alpha < 1:
        raise AvmDataError("alpha must be between 0 and 1")
    k = math.ceil(round((n + 1) * (1 - alpha), 9))
    if k > n:
        return math.inf
    return sorted(scores)[max(k, 1) - 1]


def widen(q_lo: Sequence[float], q_hi: Sequence[float], qhat: float) -> tuple[list[float], list[float]]:
    return [lo - qhat for lo in q_lo], [hi + qhat for hi in q_hi]


def coverage(y: Sequence[float], lo: Sequence[float], hi: Sequence[float]) -> float:
    if not y:
        return float("nan")
    return sum(1 for t, a, b in zip(y, lo, hi) if a <= t <= b) / len(y)


def rearrange(q_lo: Sequence[float], q_mid: Sequence[float], q_hi: Sequence[float]) -> tuple[list[float], list[float], list[float]]:
    """Sort each row's three quantile predictions so lo <= mid <= hi (independent heads can cross)."""
    out = [sorted(t) for t in zip(q_lo, q_mid, q_hi)]
    return [t[0] for t in out], [t[1] for t in out], [t[2] for t in out]


# ---------------------------------------------------------------------------------------------------------------------------------
# the kNN feature builder (pure python, with a numpy fast path that gives the same numbers)
# ---------------------------------------------------------------------------------------------------------------------------------
def _top_python(lat: float, lng: float, lats: Sequence[float], lngs: Sequence[float], pids: Sequence[str], pid: str, end: int, kmax: int) -> list[tuple[float, int]]:
    cand = ((haversine_miles(lat, lng, lats[j], lngs[j]), j) for j in range(end) if pids[j] != pid)
    return heapq.nsmallest(kmax, cand)


def _top_numpy(np: Any, lat: float, lng: float, arrs: dict[str, Any], pid_code: int, end: int, kmax: int) -> list[tuple[float, int]]:
    if end <= 0:
        return []
    la, lo = arrs["lat"][:end], arrs["lng"][:end]
    p1 = math.radians(lat)
    dphi, dl = la - p1, lo - math.radians(lng)
    a = np.sin(dphi / 2) ** 2 + math.cos(p1) * np.cos(la) * np.sin(dl / 2) ** 2
    d = 2 * EARTH_RADIUS_MILES * np.arcsin(np.minimum(1.0, np.sqrt(a)))
    d[arrs["pid"][:end] == pid_code] = np.inf
    valid = int(np.isfinite(d).sum())
    if valid == 0:
        return []
    k = min(kmax, valid)
    idx = np.argpartition(d, k - 1)[:k] if valid > k else np.flatnonzero(np.isfinite(d))
    order = np.lexsort((idx, d[idx]))
    return [(float(d[idx[o]]), int(idx[o])) for o in order]


def build_features(sales: Sequence[Sale], *, ks: Sequence[int] = KS, decay_miles: float = DECAY_MILES, min_neighbors: int = MIN_NEIGHBORS, use_numpy: bool | None = None
                   ) -> tuple[list[Sale], list[dict[str, float | None]]]:
    """Neighbour features for every sale. Returns (sales sorted by sale day then parcel id, one feature dict per sale in that order).

    A sale's neighbours are the sales of the SAME unit class on strictly EARLIER days at another parcel; sfh and multi pools never meet. A feature that needs more neighbours than
    exist is None (`min_neighbors` is the floor). `use_numpy` None = use numpy when it is installed; the pure-python path gives the same numbers."""
    ks = tuple(sorted(ks))
    if 10 not in ks:
        raise AvmDataError("the k=10 neighbour features need 10 in ks")
    kmax = max(ks)
    ordered = sorted(sales, key=lambda s: (s.day, s.parcel_id))
    np = None
    if use_numpy is not False:
        try:
            np = need("numpy", "fast neighbour search")
        except MissingDependency:
            if use_numpy:
                raise
    pools: dict[str, dict[str, Any]] = {c: {"pos": [], "ord": [], "lat": [], "lng": [], "ppsf": [], "pid": []} for c in UNIT_CLASSES}
    for i, s in enumerate(ordered):
        if s.unit_class not in pools:
            raise AvmDataError("unit_class must be sfh or multi")
        pl = pools[s.unit_class]
        pl["pos"].append(i)
        pl["ord"].append(s.day.toordinal())
        pl["lat"].append(s.lat)
        pl["lng"].append(s.lng)
        pl["ppsf"].append(s.ppsf)
        pl["pid"].append(s.parcel_id)
    if np is not None:
        for pl in pools.values():
            codes: dict[str, int] = {}
            pl["pid_codes"] = [codes.setdefault(p, len(codes)) for p in pl["pid"]]
            pl["arrs"] = {"lat": np.radians(np.array(pl["lat"], dtype=float)), "lng": np.radians(np.array(pl["lng"], dtype=float)), "pid": np.array(pl["pid_codes"], dtype=np.int64)}
            pl["codes"] = codes
    feats: list[dict[str, float | None]] = [dict() for _ in ordered]
    for cls, pl in pools.items():
        for p, i in enumerate(pl["pos"]):
            s = ordered[i]
            end = bisect.bisect_left(pl["ord"], s.day.toordinal())               # strictly earlier days only
            if np is not None:
                top = _top_numpy(np, s.lat, s.lng, pl["arrs"], pl["codes"][s.parcel_id], end, kmax)
            else:
                top = _top_python(s.lat, s.lng, pl["lat"], pl["lng"], pl["pid"], s.parcel_id, end, kmax)
            feats[i] = _features_of(s, top, pl, ks, decay_miles, min_neighbors)
    return ordered, feats


def _features_of(s: Sale, top: list[tuple[float, int]], pl: dict[str, Any], ks: Sequence[int], decay: float, min_neighbors: int) -> dict[str, float | None]:
    f: dict[str, float | None] = {}
    m = len(top)
    ppsf = [pl["ppsf"][j] for _d, j in top]
    for k in ks:
        f[f"nn_med_ppsf_k{k}"] = statistics.median(ppsf[:k]) if m >= min_neighbors else None
    if m >= min_neighbors:
        sub = top[:10]
        w = [math.exp(-d / decay) for d, _j in sub]
        tot = sum(w)
        vals = [pl["ppsf"][j] for _d, j in sub]
        f["nn_wmean_ppsf_k10"] = (sum(a * b for a, b in zip(w, vals)) / tot) if tot > 0 else sum(vals) / len(vals)
        f["nn_dist_k10_mean"] = sum(d for d, _j in sub) / len(sub)
        f["nn_age_months_k10_mean"] = sum((s.day.toordinal() - pl["ord"][j]) / DAYS_PER_MONTH for _d, j in sub) / len(sub)
    else:
        f["nn_wmean_ppsf_k10"] = f["nn_dist_k10_mean"] = f["nn_age_months_k10_mean"] = None
    f["nn_count"] = float(m)
    f["sqft"] = s.sqft
    f["log_sqft"] = math.log(s.sqft)
    f["age_years"] = float(s.day.year - s.year_built) if s.year_built else None
    f["sev"] = s.sev
    f["sev_ppsf"] = (s.sev / s.sqft) if s.sev else None
    return f


# ---------------------------------------------------------------------------------------------------------------------------------
# matrices and models (need numpy / lightgbm)
# ---------------------------------------------------------------------------------------------------------------------------------
def fit_cell_codes(cells: Iterable[str], min_count: int = MIN_CELL_COUNT) -> dict[str, int]:
    """Categorical codes for the cells seen at least `min_count` times in the TRAIN fold (sorted for a stable numbering); everything else is missing."""
    counts: dict[str, int] = {}
    for c in cells:
        counts[c] = counts.get(c, 0) + 1
    return {c: i for i, c in enumerate(sorted(c for c, n in counts.items() if n >= min_count))}


def feature_matrix(feats: Sequence[dict[str, float | None]], cells: Sequence[str], codes: dict[str, int]) -> list[list[float]]:
    """Rows of FEATURE_NAMES values, NaN for a missing one (LightGBM's missing value); the last column is the cell code."""
    nan = float("nan")
    rows = []
    for f, c in zip(feats, cells):
        row = [(nan if f.get(name) is None else float(f[name])) for name in FEATURE_NAMES[:-1]]
        row.append(float(codes[c]) if c in codes else nan)
        rows.append(row)
    return rows


def _fit_head(lgb: Any, np: Any, X: Any, y: Any, alpha: float, params: dict[str, Any]) -> Any:
    model = lgb.LGBMRegressor(objective="quantile", alpha=alpha, **params)
    model.fit(X, y, categorical_feature=[len(FEATURE_NAMES) - 1])
    return model


def train_class(sales: Sequence[Sale], unit_class: str, *, params: dict[str, Any] | None = None, fractions: tuple[float, float, float] = FOLD_FRACTIONS,
                min_cell_count: int = MIN_CELL_COUNT, decay_miles: float = DECAY_MILES, min_rows: int = MIN_ROWS_PER_CLASS, cell_res: int = H3_RESOLUTION) -> dict[str, Any]:
    """Train the three quantile heads for ONE unit class and calibrate them. Every sale passed in must be of that class (a mixed list raises AvmDataError). Returns
    {"unit_class", "status", "report", "models": {alpha: LGBMRegressor}, "qhat", "cell_codes", ...}; status "insufficient_rows" skips training."""
    if any(s.unit_class != unit_class for s in sales):
        raise AvmDataError(f"train_class({unit_class!r}) was given sales of another unit class: sfh and multi are never mixed")
    lgb = need("lightgbm", "the quantile heads")
    np = need("numpy", "matrices")
    params = {**LIGHTGBM_PARAMS, **(params or {})}
    backend = cell_backend()
    ordered, feats = build_features(sales, decay_miles=decay_miles)
    keep = [i for i, f in enumerate(feats) if f["nn_med_ppsf_k5"] is not None]
    report: dict[str, Any] = {"unit_class": unit_class, "rows": len(sales), "dropped_cold_start": len(sales) - len(keep), "cell_backend": backend, "alphas": list(QUANTILES)}
    if len(keep) < min_rows:
        report["status"] = "insufficient_rows"
        return {"unit_class": unit_class, "status": "insufficient_rows", "report": report, "models": {}}
    rows = [ordered[i] for i in keep]
    fr = [feats[i] for i in keep]
    cells = [cell_id(s.lat, s.lng, resolution=cell_res, backend=backend) for s in rows]
    train_i, cal_i, test_i = time_split([s.day for s in rows], fractions)
    codes = fit_cell_codes((cells[i] for i in train_i), min_cell_count)
    X = np.array(feature_matrix(fr, cells, codes), dtype=float)
    y = np.array([math.log(s.price) for s in rows], dtype=float)
    models = {a: _fit_head(lgb, np, X[train_i], y[train_i], a, params) for a in QUANTILES}

    def predict(idx: list[int]) -> tuple[list[float], list[float], list[float]]:
        return rearrange(*[list(models[a].predict(X[idx])) for a in QUANTILES])

    cal_lo, _cal_mid, cal_hi = predict(cal_i)
    y_cal = [float(v) for v in y[cal_i]]
    alpha_miss = 1.0 - (QUANTILES[2] - QUANTILES[0])
    qhat = conformal_quantile(conformity_scores(y_cal, cal_lo, cal_hi), alpha_miss)
    t_lo, t_mid, t_hi = predict(test_i)
    y_test = [float(v) for v in y[test_i]]
    w_lo, w_hi = widen(t_lo, t_hi, qhat) if math.isfinite(qhat) else (t_lo, t_hi)
    rel_width = [(math.exp(h) - math.exp(l)) / math.exp(m) for l, m, h in zip(w_lo, t_mid, w_hi)]
    ape = [abs(math.exp(m) - math.exp(t)) / math.exp(t) for m, t in zip(t_mid, y_test)]
    report.update({
        "status": "trained", "train_rows": len(train_i), "calibration_rows": len(cal_i), "test_rows": len(test_i), "nominal_coverage": round(QUANTILES[2] - QUANTILES[0], 3),
        "qhat_log": None if not math.isfinite(qhat) else round(qhat, 5), "coverage_before_conformal": round(coverage(y_test, t_lo, t_hi), 4),
        "coverage_after_conformal": round(coverage(y_test, w_lo, w_hi), 4), "median_interval_width_pct": round(100 * statistics.median(rel_width), 1),
        "median_abs_pct_error_q50": round(100 * statistics.median(ape), 1), "cells_coded": len(codes),
        "folds": {"train_through": rows[train_i[-1]].day.isoformat(), "calibration_through": rows[cal_i[-1]].day.isoformat(), "test_through": rows[test_i[-1]].day.isoformat()},
        "features": list(FEATURE_NAMES)})
    return {"unit_class": unit_class, "status": "trained", "report": report, "models": models, "qhat": qhat, "cell_codes": codes}


def fit_all(sales: Sequence[Sale], **kw: Any) -> dict[str, dict[str, Any]]:
    """One separate head set per unit class present in `sales`."""
    out: dict[str, dict[str, Any]] = {}
    for cls in UNIT_CLASSES:
        part = [s for s in sales if s.unit_class == cls]
        if part:
            out[cls] = train_class(part, cls, **kw)
    return out


def save_models(results: dict[str, dict[str, Any]], out_dir: Path) -> list[Path]:
    """Write each trained head as LightGBM text plus report.json (qhat, cell codes, features). Only called when --out-dir is given."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    meta: dict[str, Any] = {}
    for cls, res in results.items():
        meta[cls] = {**res["report"], "qhat": None if res.get("qhat") in (None, math.inf) else res["qhat"], "cell_codes": res.get("cell_codes", {})}
        for a, model in (res.get("models") or {}).items():
            p = out_dir / f"{cls}_q{int(round(a * 100)):02d}.txt"
            model.booster_.save_model(str(p))
            written.append(p)
    p = out_dir / "report.json"
    p.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    return written + [p]


# ---------------------------------------------------------------------------------------------------------------------------------
# synthetic data, plan, CLI
# ---------------------------------------------------------------------------------------------------------------------------------
def synthetic_sales(n_sfh: int = 1500, n_multi: int = 700, seed: int = 7, start: date = date(2025, 1, 1), months: int = 22) -> list[Sale]:
    """Invented sales around an invented centre: price per sqft = a spatial surface (two bumps) x a mild upward drift x lognormal noise; the two unit classes have different
    levels. Pure python (no numpy), deterministic for a seed."""
    rng = random.Random(seed)
    sales: list[Sale] = []
    bumps = [(42.33, -83.07, 0.020), (42.37, -83.13, 0.015)]
    span = int(months * DAYS_PER_MONTH)
    for cls, n, base in (("sfh", n_sfh, 55.0), ("multi", n_multi, 40.0)):
        for i in range(n):
            lat, lng = 42.35 + rng.uniform(-0.06, 0.06), -83.10 + rng.uniform(-0.06, 0.06)
            day = start + timedelta(days=rng.randrange(span))
            level = base * (1 + sum(1.2 * math.exp(-((lat - a) ** 2 + (lng - b) ** 2) / (2 * s * s)) for a, b, s in bumps))
            drift = 1 + 0.006 * ((day - start).days / DAYS_PER_MONTH)
            sqft = rng.uniform(800, 2200)
            price = level * drift * sqft * math.exp(rng.gauss(0, 0.18))
            sales.append(Sale(f"{cls[0].upper()}{i:05d}", lat, lng, day, round(price, 2), round(sqft), rng.choice((None, 1920, 1935, 1950, 1968)), cls,
                              round(0.5 * price * rng.uniform(0.9, 1.1), 2) if rng.random() < 0.8 else None))
    return sales


def plan_lines(csv_path: str | None = None) -> list[str]:
    deps = {m: ("installed" if have(m) else "NOT installed") for m in ("lightgbm", "numpy", "pandas", "sklearn", "h3")}
    lines = [
        "train_spatial_avm plan (nothing is read, trained, sent or fetched by --plan)",
        f"  input: a LOCAL csv ({'--csv ' + csv_path if csv_path else 'give --csv <file>'}) with {', '.join(REQUIRED_COLUMNS)} (+ unit_class or use_code_description / building_style); "
        "coordinates from municipal open data only, never Google",
        f"  validate: reject bad rows with a one-line reason; nominal prices under ${MIN_PRICE:,.0f} dropped",
        f"  unit classes: {', '.join(UNIT_CLASSES)} are modelled separately and never mixed (own neighbour pools, own heads, own calibration)",
        f"  features ({len(FEATURE_NAMES)}): {', '.join(FEATURE_NAMES)}",
        f"  neighbours: k = {', '.join(map(str, KS))}, haversine miles, distance decay exp(-d/{DECAY_MILES} mi), earlier sales only, same class, never the same parcel",
        f"  cells: {'Uber H3 res ' + str(H3_RESOLUTION) if have('h3') else 'plain grid (' + str(GRID_DEGREES) + ' degrees) because h3 is not installed'}",
        f"  split by time: oldest {int(FOLD_FRACTIONS[0] * 100)}% train, next {int(FOLD_FRACTIONS[1] * 100)}% calibration, newest {int(FOLD_FRACTIONS[2] * 100)}% test",
        f"  heads per class: LightGBM quantile regression, alpha {', '.join(map(str, QUANTILES))}, target log(price)",
        "  conformal: score = max(q_lo - y, y - q_hi) on the calibration fold; widen by the ceil((n+1)(1-alpha))-th smallest score; report test coverage before / after",
        "  output: a printed report; models and report.json only when --out-dir is given",
        "  dependencies: " + ", ".join(f"{m} {s}" for m, s in deps.items()) + f"  (pins: {REQUIREMENTS_FILE})",
    ]
    return lines


def print_report(results: dict[str, dict[str, Any]], out: Callable[[str], None] = print) -> None:
    for cls, res in results.items():
        r = res["report"]
        if res["status"] != "trained":
            out(f"[{cls}] {r['rows']} rows, {r.get('dropped_cold_start', 0)} without neighbours: {res['status']} (need {MIN_ROWS_PER_CLASS})")
            continue
        out(f"[{cls}] rows {r['rows']} (train {r['train_rows']} / calibration {r['calibration_rows']} / test {r['test_rows']}; {r['dropped_cold_start']} cold-start rows dropped), cells: {r['cell_backend']}")
        out(f"[{cls}] nominal coverage {r['nominal_coverage']:.0%}; test coverage before conformal {r['coverage_before_conformal']:.1%}, after {r['coverage_after_conformal']:.1%} "
            f"(qhat {r['qhat_log']} on the log scale); median interval width {r['median_interval_width_pct']}% of the median prediction; median abs error of the q50 head "
            f"{r['median_abs_pct_error_q50']}%")


def main(argv: list[str] | None = None, *, out: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description="Spatial AVM training scaffold (local csv only; no network).")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="print what a training run would do (no file, no network)")
    mode.add_argument("--train", action="store_true", help="train from --csv")
    mode.add_argument("--selftest", action="store_true", help="synthetic data in memory, tiny models, prints coverage")
    ap.add_argument("--csv", help="local csv (see the module docstring for the columns)")
    ap.add_argument("--out-dir", help="write models and report.json here (default: print only)")
    ap.add_argument("--only-class", help="keep only rows whose property_class equals this (e.g. 401)")
    ap.add_argument("--min-price", type=float, default=MIN_PRICE)
    ap.add_argument("--estimators", type=int, default=None, help="LightGBM trees per head (default 300; the selftest uses 120)")
    ap.add_argument("--seed", type=int, default=7, help="selftest data seed")
    args = ap.parse_args(argv)
    if args.plan:
        for line in plan_lines(args.csv):
            out(line)
        return 0
    if args.selftest:
        if not have("lightgbm") or not have("numpy"):
            out(f"SELFTEST SKIPPED: lightgbm and numpy are required (pip install -r {REQUIREMENTS_FILE}); nothing was trained")
            return 0
        sales = synthetic_sales(seed=args.seed)
        out(f"selftest: {len(sales)} invented sales (sfh {sum(s.unit_class == 'sfh' for s in sales)}, multi {sum(s.unit_class == 'multi' for s in sales)}); tiny models")
        results = fit_all(sales, params={"n_estimators": args.estimators or 120})
        print_report(results, out)
        return 0
    if not args.csv:
        out("--train needs --csv <file>")
        return 2
    try:
        sales, problems = validate_csv(args.csv, min_price=args.min_price, only_class=args.only_class)
    except AvmDataError as exc:
        out(f"data error: {exc}")
        return 2
    out(f"read {len(sales)} valid rows; {len(problems)} rejected")
    for p in problems[:10]:
        out(f"  {p}")
    if len(problems) > 10:
        out(f"  ... and {len(problems) - 10} more")
    try:
        results = fit_all(sales, params={"n_estimators": args.estimators} if args.estimators else None)
    except MissingDependency as exc:
        out(str(exc))
        return 3
    except AvmDataError as exc:
        out(f"data error: {exc}")
        return 2
    print_report(results, out)
    if args.out_dir:
        for p in save_models(results, Path(args.out_dir)):
            out(f"wrote {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
