"""Track 2 rental-yield valuation head: what a LANDLORD could pay for a house, as a second exit beside the flipper's buyer max.

Read-only arithmetic. It sends nothing, calls no network and never raises on missing data: every problem comes back as `rental_buyer_max: None`
with a `reason`. It is a HINT for the operator, not a price: scripts/mi_auto_underwrite.py records its output in extra queue fields and never lets it
change an opening, a ceiling, a buyer max or a verification.

    rental_buyer_max = min(arv_factor x ARV, NOI / cap_rate) - rehab - compliance_buffer_per_unit x units          (floored to $1,000)

    gross_rent_annual = 12 x market rent
    effective rent    = gross_rent_annual x (1 - vacancy_rate)
    post_sale_taxes   = millage x taxable value after the sale
    NOI               = effective rent - opex                       (opex defined below)

DOES THE 47% INCLUDE PROPERTY TAXES?  Decision (documented here, in code and in config/rental_yield.yaml): by default NO, which is the conservative
reading. `opex_includes_taxes: false` (default):  opex = opex_ratio x effective rent + post_sale_taxes.  `opex_includes_taxes: true`:  opex = opex_ratio x
effective rent, and the post-sale taxes are reported but not subtracted a second time. The result carries `assumptions.opex_includes_taxes` so a number is
never read under the wrong convention. The operator did not say which reading the 47% was meant to have; flip the flag in the YAML if it includes taxes.

TAXES AFTER THE SALE (Michigan): Proposal A caps the seller's taxable value, but the cap resets to the new owner's taxable value at a transfer of ownership, so
the landlord is taxed on the State Equalized Value (SEV), never on the seller's capped figure. The base is the item's stated SEV; when it is unknown the base
falls back to `sev_fallback_arv_fraction` x ARV (0.5) and the result carries the `sev_unknown` flag. A seller's capped taxable value is never an input here
(passing one changes nothing). The millage is a config value.

RENT: the HUD Small Area Fair Market Rent (SAFMR) by ZIP and bedroom count, from data/hud/safmr_fy2027.csv (git-ignored; another worker supplies the file).
HUD publishes a PAYMENT STANDARD, not a market rent comp, so the result records `rent_basis` saying so. With no table the head returns None with reason
`no_safmr_table`. Single family: the SAFMR for the stated bedroom count (default 3, flag `beds_assumed`, only when it is unknown); more than four bedrooms use
the 4BR figure (flag `beds_capped_4`). 2-4 units: the SAFMRs of the per-unit bedroom counts added together when the item lists them, else units x the 2BR figure
(flag `unit_beds_assumed`); the unit count itself comes from the item or the assessor use code, default 2 with `units_assumed`.

Every assumption is an operator-supplied, unverified value in config/rental_yield.yaml (each with a `source`). Entries whose source starts with PLACEHOLDER
(today the Detroit millage) are not the operator's: the result carries `placeholder:<key>` for each one it used.

HUD tables are plain CSV (or XLSX when openpyxl is installed): `load_safmr` validates them row by row and reports every problem instead of guessing.
"""
from __future__ import annotations

import csv
import math
import os
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "rental_yield.yaml"
DEFAULT_SAFMR_PATH = ROOT / "data" / "hud" / "safmr_fy2027.csv"
SAFMR_ENV = "WHOLESALING_SAFMR_PATH"          # lets a run (or a test) point at another table

RENT_BASIS = "HUD SAFMR (payment standard, not a market comp)"
BEDROOMS = (0, 1, 2, 3, 4)
MIN_RENT = 300                                # a monthly SAFMR below this is not a rent
MAX_RENT = 6_000                              # nor is one above this (a typo or a unit mix-up)
MULTI_USE_UNITS = (("four", 4), ("three", 3), ("two", 2))
EXIT_HINTS = ("flip", "rental", "both", "neither")

# Defaults for a config file that is missing a key. These mirror the YAML and are the operator's assumptions; the placeholder one is marked.
DEFAULTS: dict[str, tuple[Any, str]] = {
    "arv_factor": (0.78, "operator-supplied, unverified"),
    "cap_rate": (0.09, "operator-supplied, unverified"),
    "opex_ratio": (0.47, "operator-supplied, unverified"),
    "opex_includes_taxes": (False, "operator-supplied, unverified"),
    "compliance_buffer_per_unit": (3000, "operator-supplied, unverified"),
    "vacancy_rate": (0.0, "operator-supplied, unverified"),
    "millage": (0.080, "PLACEHOLDER (not supplied, not verified)"),
    "sev_fallback_arv_fraction": (0.5, "operator-supplied, unverified"),
    "assumed_beds": (3, "operator-supplied, unverified"),
    "assumed_unit_beds": (2, "operator-supplied, unverified"),
    "hint_margin": (5000, "operator-supplied, unverified"),
    "hint_min_buyer_max": (15000, "operator-supplied, unverified"),
}
RANGES: dict[str, tuple[float, float]] = {
    "arv_factor": (0.30, 1.0), "cap_rate": (0.03, 0.25), "opex_ratio": (0.0, 0.95), "compliance_buffer_per_unit": (0, 100_000),
    "vacancy_rate": (0.0, 0.6), "millage": (0.0, 0.25), "sev_fallback_arv_fraction": (0.1, 1.0), "assumed_beds": (0, 4), "assumed_unit_beds": (0, 4),
    "hint_margin": (0, 1_000_000), "hint_min_buyer_max": (0, 1_000_000),
}


class RentalConfigError(ValueError):
    """The YAML is unreadable or a value is outside its sane range."""


# ---------------------------------------------------------------------------------------------------------------------------------
# small pure helpers (the rounding conventions of scripts/mi_auto_underwrite.py: floor with a 1e-9 guard)
# ---------------------------------------------------------------------------------------------------------------------------------
def floor_to(x: float, step: int) -> int:
    return int(math.floor(x / step + 1e-9) * step)


def floor_1000(x: float) -> int:
    return floor_to(x, 1000)


def floor_dollar(x: float) -> int:
    return int(math.floor(x + 1e-9))


def _num(v: Any) -> float | None:
    """A number from a value that may be a string with $ and commas; None when it is not one (bool is not a number)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and not math.isfinite(v)) else float(v)
    s = re.sub(r"[\s$,]", "", str(v))
    if not s:
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


# ---------------------------------------------------------------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class RentalConfig:
    values: dict[str, Any]
    sources: dict[str, str]

    def __getitem__(self, key: str) -> Any:
        return self.values[key]

    @property
    def placeholders(self) -> list[str]:
        return sorted(k for k, s in self.sources.items() if str(s).strip().upper().startswith("PLACEHOLDER"))


def build_config(overrides: dict[str, Any] | None = None, *, raw: dict[str, Any] | None = None) -> RentalConfig:
    """Defaults, then the YAML mapping `raw` ({key: {value, source}} or {key: value}), then `overrides` ({key: value}; the source becomes "override"). Validates ranges."""
    values = {k: v for k, (v, _s) in DEFAULTS.items()}
    sources = {k: s for k, (_v, s) in DEFAULTS.items()}
    for key, entry in (raw or {}).items():
        if key not in DEFAULTS:
            continue
        if isinstance(entry, dict):
            if "value" not in entry:
                raise RentalConfigError(f"{key}: no value")
            values[key] = entry["value"]
            sources[key] = str(entry.get("source") or "")
        else:
            values[key] = entry
            sources[key] = ""
    for key, v in (overrides or {}).items():
        if key not in DEFAULTS:
            raise RentalConfigError(f"unknown rental_yield setting {key!r}")
        values[key] = v
        sources[key] = "override"
    for key, (lo, hi) in RANGES.items():
        n = _num(values[key])
        if n is None or not (lo <= n <= hi):
            raise RentalConfigError(f"{key}={values[key]!r} is outside {lo}..{hi}")
        values[key] = n
    if not isinstance(values["opex_includes_taxes"], bool):
        raise RentalConfigError("opex_includes_taxes must be true or false")
    for key in ("assumed_beds", "assumed_unit_beds"):
        values[key] = int(values[key])
    return RentalConfig(values, sources)


_CONFIG_CACHE: dict[tuple[str, float], RentalConfig] = {}


def load_config(path: Path | None = None, overrides: dict[str, Any] | None = None) -> RentalConfig:
    """config/rental_yield.yaml (or `path`) merged over the defaults. A missing file = the defaults; an unreadable or out-of-range one raises RentalConfigError."""
    p = Path(path) if path else CONFIG_PATH
    raw: dict[str, Any] = {}
    stamp = None
    if p.exists():
        stamp = (str(p), p.stat().st_mtime)
        if overrides is None and stamp in _CONFIG_CACHE:             # a run prices hundreds of houses: parse the YAML once per edit
            return _CONFIG_CACHE[stamp]
        try:
            import yaml
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as exc:                          # noqa: BLE001 - reported as a config error by name only
            raise RentalConfigError(f"{p.name} unreadable: {type(exc).__name__}") from exc
        if not isinstance(raw, dict):
            raise RentalConfigError(f"{p.name}: expected a mapping")
    cfg = build_config(overrides, raw=raw)
    if stamp is not None and overrides is None:
        _CONFIG_CACHE[stamp] = cfg
    return cfg


# ---------------------------------------------------------------------------------------------------------------------------------
# the HUD SAFMR table
# ---------------------------------------------------------------------------------------------------------------------------------
def _norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def _alias_map() -> dict[str, str]:
    m = {"zip": "zip", "zipcode": "zip", "zip5": "zip", "zcta": "zip", "zcta5": "zip", "safmrzip": "zip", "postalcode": "zip"}
    for n in BEDROOMS:
        for a in (f"{n}br", f"br{n}", f"safmr{n}br", f"safmrbr{n}", f"{n}bedroom", f"{n}bedrooms", f"safmr{n}bedroom", f"{n}bd", f"bd{n}", f"safmr{n}bd"):
            m[a] = f"{n}BR"
    return m


_ALIASES = _alias_map()


def _zip_text(v: Any) -> str | None:
    """A 5-digit ZIP from a cell, or None. Accepts a float from a spreadsheet ("48201.0"); never pads or truncates a ZIP+4."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    if re.fullmatch(r"\d{4}\.0", s):
        return None                                        # a spreadsheet that ate the leading zero: do not guess it back
    if re.fullmatch(r"\d{5}\.0", s):
        s = s[:5]
    return s if re.fullmatch(r"\d{5}", s) else None


def _read_rows(path: Path) -> tuple[list[str], list[list[Any]]]:
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as exc:
            raise RuntimeError("reading an XLSX SAFMR table needs openpyxl (not installed): save it as CSV or install openpyxl") from exc
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb.worksheets[0]
            it = ws.iter_rows(values_only=True)
            head = next(it, None)
            if head is None:
                return [], []
            return [str(c) if c is not None else "" for c in head], [list(r) for r in it]
        finally:
            wb.close()
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        head = next(reader, None)
        if head is None:
            return [], []
        return head, [r for r in reader]


def load_safmr(path: str | Path | None = None, problems: list[str] | None = None) -> dict[str, dict[int, int]]:
    """Validate and load a SAFMR table: {zip: {0: rent0, 1: rent1, ... 4: rent4}} in whole dollars a month.

    Columns: ZIP plus 0BR..4BR; headers are case-insensitive and tolerate spaces / punctuation ("SAFMR 2BR", "safmr_2br", "ZIP Code"); the HUD file's "... 90% Payment
    Standard" columns are NOT mistaken for them. Cells may hold "$1,234". A row is rejected (and reported) for a ZIP that is not 5 digits, a rent that is missing,
    non-numeric, under $300 or over $6,000. A ZIP that appears twice is rejected in every row (we cannot tell which is right) and reported. A file with a missing column
    is rejected whole. Returns {} when the file is absent (the rental head then says `no_safmr_table`), unreadable or has no good row. `problems` (a list) receives every
    problem as a sentence; with none given, problems are issued as a warning so they never pass silently."""
    caller_listens = problems is not None
    problems = problems if problems is not None else []
    out: dict[str, dict[int, int]] = {}
    p = Path(path) if path else Path(os.environ.get(SAFMR_ENV) or DEFAULT_SAFMR_PATH)
    mine: list[str] = []
    try:
        if not p.exists():
            return {}
        try:
            header, rows = _read_rows(p)
        except RuntimeError as exc:
            mine.append(str(exc))
            return {}
        except Exception as exc:                           # noqa: BLE001 - never raise on a bad file
            mine.append(f"{p.name}: unreadable ({type(exc).__name__})")
            return {}
        cols: dict[str, int] = {}
        for i, h in enumerate(header):
            key = _ALIASES.get(_norm_header(h))
            if key and key not in cols:
                cols[key] = i
        missing = [c for c in ["zip", *[f"{n}BR" for n in BEDROOMS]] if c not in cols]
        if missing:
            mine.append(f"{p.name}: missing column(s) {', '.join(missing)}; found {', '.join(h for h in header if h)[:200]}")
            return {}
        seen: dict[str, int] = {}
        good: dict[str, dict[int, int]] = {}
        for n, row in enumerate(rows, start=2):
            if not any(str(c).strip() for c in row if c is not None):
                continue
            def cell(key: str) -> Any:
                idx = cols[key]
                return row[idx] if idx < len(row) else None
            z = _zip_text(cell("zip"))
            if z is None:
                mine.append(f"row {n}: ZIP {str(cell('zip'))[:12]!r} is not 5 digits; row rejected")
                continue
            rents: dict[int, int] = {}
            bad = ""
            for b in BEDROOMS:
                v = _num(cell(f"{b}BR"))
                if v is None:
                    bad = f"{b}BR is missing or not a number"
                    break
                if v < MIN_RENT or v > MAX_RENT:
                    bad = f"{b}BR ${v:,.0f} is outside ${MIN_RENT:,}..${MAX_RENT:,}"
                    break
                rents[b] = int(round(v))
            if bad:
                mine.append(f"row {n}: ZIP {z}: {bad}; row rejected")
                continue
            seen[z] = seen.get(z, 0) + 1
            good[z] = rents
        dups = sorted(z for z, c in seen.items() if c > 1)
        for z in dups:
            mine.append(f"ZIP {z} appears {seen[z]} times: every row for it rejected")
            good.pop(z, None)
        out = good
        if not out:
            mine.append(f"{p.name}: no valid rows")
        return out
    finally:
        problems.extend(mine)
        if mine and not caller_listens:
            warnings.warn("; ".join(mine))


_SAFMR_CACHE: dict[str, tuple[float, dict[str, dict[int, int]], list[str]]] = {}


def cached_safmr(path: str | Path | None = None) -> tuple[dict[str, dict[int, int]], list[str]]:
    """load_safmr with a per-process cache keyed on path + mtime (a run reads the table once). Returns (table, problems)."""
    p = Path(path) if path else Path(os.environ.get(SAFMR_ENV) or DEFAULT_SAFMR_PATH)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}, []
    key = str(p)
    hit = _SAFMR_CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1], hit[2]
    probs: list[str] = []
    table = load_safmr(p, probs)
    _SAFMR_CACHE[key] = (mtime, table, probs)
    return table, probs


# ---------------------------------------------------------------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------------------------------------------------------------
def units_from_use_code(description: Any) -> int | None:
    """2 / 3 / 4 from an assessor use description ("TWO FAMILY"); an income bungalow reads as 2; anything else None."""
    s = str(description or "").lower()
    if "income bungalow" in s:
        return 2
    for word, n in MULTI_USE_UNITS:
        if re.search(rf"\b{word}[ -]?family\b", s):
            return n
    return None


_BEDS_TEXT = re.compile(r"(?i)\bbed(?:room)?s?(?:\s+total)?\s*[:=]\s*(\d{1,2})\b")


def beds_from_item(item: dict[str, Any]) -> int | None:
    """Bedrooms the queue item itself states: `beds` / `bedrooms`, the listing's own description block, or a "Bedrooms Total: 3" detail line."""
    for key in ("beds", "bedrooms"):
        n = _num(item.get(key))
        if n is not None and n >= 0:
            return int(n)
    raw = ((item.get("audit") or {}).get("raw") or {}) if isinstance(item.get("audit"), dict) else {}
    desc = raw.get("description") if isinstance(raw, dict) else None
    if isinstance(desc, dict):
        for key in ("beds", "bedrooms", "beds_max"):
            n = _num(desc.get(key))
            if n is not None and n >= 0:
                return int(n)
    details = raw.get("details") if isinstance(raw, dict) else None
    for block in details or []:
        for line in (block.get("text") if isinstance(block, dict) else None) or []:
            m = _BEDS_TEXT.search(str(line))
            if m:
                return int(m.group(1))
    return None


def sev_from_item(item: dict[str, Any]) -> float | None:
    """The stated State Equalized Value, never the seller's capped taxable value."""
    for key in ("sev", "state_equalized_value"):
        n = _num(item.get(key))
        if n is not None and n > 0:
            return n
    return None


def exit_track_hint(flip_buyer_max: Any, rental_buyer_max: Any, cfg: RentalConfig | None = None) -> str | None:
    """A hint, never a decision. None when there is no rental figure (nothing to compare).

    Viability first: when neither maximum reaches `hint_min_buyer_max` ($15,000) the hint is "neither". Otherwise: rental when the rental maximum beats the flip buyer max by
    at least `hint_margin` ($5,000); flip when the flip maximum beats the rental one by at least that; "both" when they are within it and both reach the minimum;
    the one track that reaches the minimum when only one does."""
    r = _num(rental_buyer_max)
    if r is None:
        return None
    f = _num(flip_buyer_max) or 0.0
    cfg = cfg or build_config()
    margin, floor = float(cfg["hint_margin"]), float(cfg["hint_min_buyer_max"])
    if max(f, r) < floor:
        return "neither"
    if r >= floor and f < floor:
        return "rental"
    if f >= floor and r < floor:
        return "flip"
    if r - f >= margin:
        return "rental"
    if f - r >= margin:
        return "flip"
    return "both"


# ---------------------------------------------------------------------------------------------------------------------------------
# the head
# ---------------------------------------------------------------------------------------------------------------------------------
def _none(reason: str, flags: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {"rental_buyer_max": None, "noi": None, "gross_rent_annual": None, "opex": None, "post_sale_taxes": None, "cap_value": None, "arv_cap_value": None,
            "binding": None, "rehab": extra.get("rehab"), "compliance_buffer": None, "assumptions": {"rent_basis": RENT_BASIS}, "flags": list(flags or []),
            "reason": reason}


def rental_yield(*, zip_code: Any, arv: Any, rehab: Any, beds: Any = None, units: Any = None, unit_beds: Any = None, sev: Any = None, multi_unit: bool = False,
                 safmr: dict[str, dict[int, int]] | None = None, safmr_path: str | Path | None = None, config: RentalConfig | None = None) -> dict[str, Any]:
    """The rental-yield buyer max for one house. Never raises: a problem is `rental_buyer_max: None` plus `reason`.

    zip_code      the listing's ZIP (5 digits); arv / rehab the underwriter's figures (dollars)
    beds          bedrooms when known (single family); units / unit_beds the unit count and the bedrooms of each unit (2-4 unit buildings)
    sev           the stated State Equalized Value; None = unknown (fallback to a share of ARV, flag `sev_unknown`)
    multi_unit    True for the 2-4 unit branch (adds `multi_unit_unverified`: the underwriter never verifies those ARVs)
    safmr         a loaded table ({zip: {bedrooms: rent}}); None = read `safmr_path` / the default file (cached per process)
    """
    flags: list[str] = []
    try:
        cfg = config or load_config()
    except RentalConfigError as exc:
        return _none(f"bad_config: {exc}")
    for key in cfg.placeholders:
        flags.append(f"placeholder:{key}")
    arv_n, rehab_n = _num(arv), _num(rehab)
    if arv_n is None or arv_n <= 0:
        return _none("no_arv", flags)
    if rehab_n is None or rehab_n < 0:
        return _none("no_rehab", flags)
    table = safmr
    if table is None:
        table, _probs = cached_safmr(safmr_path)
    if not table:
        return _none("no_safmr_table", flags, rehab=floor_dollar(rehab_n))
    z = _zip_text(zip_code)
    if z is None:
        return _none("bad_zip", flags, rehab=floor_dollar(rehab_n))
    rents = table.get(z)
    if not rents:
        return _none("zip_not_in_safmr", flags, rehab=floor_dollar(rehab_n))

    n_units = int(units) if _num(units) and _num(units) >= 1 else 1
    if multi_unit and n_units < 2:
        n_units = 2
        flags.append("units_assumed")
    ub_list = [int(b) for b in unit_beds if _num(b) is not None and _num(b) >= 0] if isinstance(unit_beds, (list, tuple)) else []
    if multi_unit or n_units > 1:
        flags.append("multi_unit_unverified")
        if ub_list and len(ub_list) >= 1:
            n_units = len(ub_list)
            monthly = 0
            for b in ub_list:
                if b > 4:
                    flags.append("beds_capped_4")
                monthly += rents[min(b, 4)]
            rent_desc = f"{n_units} units by bedrooms {'+'.join(str(b) for b in ub_list)}"
        else:
            flags.append("unit_beds_assumed")
            ab = int(cfg["assumed_unit_beds"])
            monthly = n_units * rents[ab]
            rent_desc = f"{n_units} units x {ab}BR"
    else:
        b = _num(beds)
        if b is None or b < 0:
            b_used = int(cfg["assumed_beds"])
            flags.append("beds_assumed")
        else:
            b_used = int(b)
            if b_used > 4:
                flags.append("beds_capped_4")
        monthly = rents[min(b_used, 4)]
        rent_desc = f"{min(b_used, 4)}BR"
    flags = list(dict.fromkeys(flags))

    gross = 12.0 * monthly
    effective = gross * (1.0 - float(cfg["vacancy_rate"]))
    sev_n = _num(sev)
    if sev_n is not None and sev_n > 0:
        taxable, taxable_src = sev_n, "stated SEV"
    else:
        taxable, taxable_src = float(cfg["sev_fallback_arv_fraction"]) * arv_n, "ARV x SEV fallback"
        flags.append("sev_unknown")
    taxes = float(cfg["millage"]) * taxable
    ratio_part = float(cfg["opex_ratio"]) * effective
    includes = bool(cfg["opex_includes_taxes"])
    opex = ratio_part if includes else ratio_part + taxes
    noi = effective - opex
    cap_rate = float(cfg["cap_rate"])
    cap_value = max(noi, 0.0) / cap_rate
    arv_cap = float(cfg["arv_factor"]) * arv_n
    binding = "cap" if cap_value < arv_cap else "arv"
    buffer = float(cfg["compliance_buffer_per_unit"]) * n_units
    if noi <= 0:
        flags.append("noi_non_positive")
    raw = min(cap_value, arv_cap) - rehab_n - buffer
    buyer_max = floor_1000(raw) if raw > 0 else 0
    if raw <= 0:
        flags.append("non_positive_buyer_max")
    return {
        "rental_buyer_max": buyer_max, "noi": floor_dollar(noi), "gross_rent_annual": floor_dollar(gross), "opex": floor_dollar(opex),
        "post_sale_taxes": floor_dollar(taxes), "cap_value": floor_dollar(cap_value), "arv_cap_value": floor_dollar(arv_cap), "binding": binding,
        "rehab": floor_dollar(rehab_n), "compliance_buffer": floor_dollar(buffer), "flags": flags, "reason": None,
        "assumptions": {"rent_basis": RENT_BASIS, "zip": z, "monthly_rent": int(monthly), "rent_desc": rent_desc, "units": n_units, "vacancy_rate": float(cfg["vacancy_rate"]),
                        "opex_ratio": float(cfg["opex_ratio"]), "opex_ratio_part": floor_dollar(ratio_part), "opex_includes_taxes": includes, "millage": float(cfg["millage"]),
                        "taxable_value_after_sale": floor_dollar(taxable), "taxable_value_source": taxable_src, "cap_rate": cap_rate, "arv_factor": float(cfg["arv_factor"]),
                        "config_sources": dict(cfg.sources)},
    }


def rental_notes(result: dict[str, Any], limit: int = 300) -> str:
    """One short line for the queue: the rent used, NOI, which cap binds, the flags. Dollars and codes only (no street, name or message text)."""
    if result.get("rental_buyer_max") is None:
        return f"rental head off: {result.get('reason') or 'unknown'}"[:limit]
    a = result["assumptions"]
    taxes = "taxes in the 47% ratio" if a["opex_includes_taxes"] else f"taxes ${result['post_sale_taxes']:,} ({a['taxable_value_source']})"
    s = (f"{a['rent_desc']} at ${a['monthly_rent']:,}/mo HUD SAFMR (payment standard, not a market comp); NOI ${result['noi']:,}; cap value ${result['cap_value']:,} vs "
         f"ARV x {a['arv_factor']:g} ${result['arv_cap_value']:,} ({result['binding']} binds); {taxes}; rehab ${result['rehab']:,}; buffer ${result['compliance_buffer']:,}")
    if result["flags"]:
        s += "; flags: " + ", ".join(result["flags"])
    return s[:limit]
