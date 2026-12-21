#!/usr/bin/env python3
"""v8.2.19: deterministic offline CSV -> ROUTINE-LEADS / ROUTINE-BUYERS converter for external research.

Gemini, Qwen and Manus return research as CSV with whatever headers their prompt produced. This script turns those files into the
existing scout-drop JSON that ``engine/routine_ingest.py`` already consumes (``{"deals": [...]}`` / ``{"buyers": [...]}``, at most
200 records), and puts everything it cannot stand behind in an evidence staging file with a fixed reason, so a later pass can
complete it. Nothing here is sent, fetched, verified or priced: no network, no model call, no credit.

What it never does:

* never invents an ARV, a rehab estimate, a maximum offer, a fee, a county, an e-mail address or a listing status;
* never carries ``status`` / ``verified`` / ``gate_status`` / ``email_verdict`` / eligibility claims (a CSV cannot assert them);
* never marks an imported record eligible -- ``routine_ingest`` appends every item HELD and the sender's own gates still run.

What it does detect, with fixed reason text: missing required fields, invalid identifiers (address/city/state/ZIP/county/e-mail/
phone/URL), conflicting listing URLs for one property or one URL claimed by two properties, duplicate recipients and duplicate
properties, a row whose own source disagrees with the file's source, evidence older than the queue's own 72-hour freshness window (``--max-age-days``), and unsupported
underwriting (numbers that cannot both be true, or a high ARV with no comps on record).

    python scripts/research_csv_import.py --input gemini.csv --source gemini --out-dir data/research_import --now 2026-12-19T15:00:00Z
    python scripts/research_csv_import.py --input buyers_qwen.csv --kind buyers --dry-run

Running twice with the same inputs and the same ``--now`` writes byte-identical files (sorted JSON, no wall clock in the output).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import contact_evidence as ce   # noqa: E402  (classification only: no network, no verification, no send)

MAX_RECORDS = 200                       # engine/routine_ingest.MAX_ITEMS: one message never adds more than this
SOURCES = ("gemini", "qwen", "manus")
# The queue's own freshness window is engine/national_autopilot.FRESHNESS_MAX_AGE_HOURS (72h): research older than that cannot be
# called fresh, so the same three days is the default here rather than a looser research-specific number.
DEFAULT_MAX_AGE_DAYS = 3.0
DEFAULT_MAX_RECORDS = MAX_RECORDS

DEAL_KEYS = ("address", "city", "state", "zip", "county", "ask", "mls_number", "arv", "rehab", "max_offer", "offer", "fee",
             "sqft", "beds", "baths", "year_built", "taxes", "units", "vacant", "dom", "flood", "agent_name", "agent_email",
             "agent_phone", "risk_flags", "source_url", "notes", "human_only", "comps")
BUYER_KEYS = ("name", "org", "email", "phone", "state", "county", "counties", "kind", "price_band", "source_url", "notes")
BUYER_KINDS = ("flipper", "investor_agent", "investor_friendly_broker")
KIND_MAP = {"we_buy_houses": "flipper", "builder": "flipper", "spec_builder": "flipper"}
DEAL_REQUIRED = ("address", "city", "state", "zip", "county", "ask", "arv", "rehab")
_RESERVED = {"status", "listing_status", "mls_status", "verified", "gate_status", "email_verdict", "eligible", "eligibility",
             "active", "is_active"}

# Header aliases: the common names the three research models use, mapped onto the scout-drop schema this repo already reads.
_SHARED_ALIASES = {
    "source": "source", "source_name": "source", "research_source": "source", "model": "source",
    "observed_at": "observed_at", "as_of": "observed_at", "as_of_date": "observed_at", "evidence_date": "observed_at",
    "date": "observed_at", "timestamp": "observed_at", "retrieved_at": "observed_at", "last_checked": "observed_at",
}
_DEAL_ALIASES = {
    **_SHARED_ALIASES,
    "published_business_email": "agent_email", "business_email": "agent_email", "listing_agent": "agent_name",
    "status_source_url": "source_url", "listing_id": "mls_number",
    "status_observed_at_utc": "observed_at", "status_checked_utc": "observed_at",
    "property_address": "address", "street_address": "address", "street": "address", "address_line_1": "address",
    "property_city": "city", "city_name": "city", "property_state": "state", "state_code": "state",
    "property_zip": "zip", "zip_code": "zip", "postal_code": "zip", "zipcode": "zip",
    "county_name": "county", "list_price": "ask", "asking_price": "ask", "price": "ask", "sale_price": "ask",
    "estimated_rehab": "rehab", "rehab_estimate": "rehab", "repair_estimate": "rehab", "est_rehab": "rehab",
    "estimated_repairs": "rehab", "after_repair_value": "arv", "after_repair": "arv", "estimated_arv": "arv",
    "max_seller_offer": "max_offer", "maximum_offer": "max_offer", "max_offer_price": "max_offer",
    "target_wholesale_fee": "fee", "wholesale_fee": "fee", "assignment_fee": "fee",
    "annual_tax": "taxes", "annual_taxes": "taxes", "property_taxes": "taxes",
    "listing_url": "source_url", "listing_link": "source_url", "listing": "source_url", "url": "source_url",
    "source_link": "source_url", "reference_url": "source_url",
    "agent_email_address": "agent_email", "listing_agent_email": "agent_email", "contact_email": "agent_email",
    "email": "agent_email", "agent_phone_number": "agent_phone", "listing_agent_phone": "agent_phone",
    "contact_phone": "agent_phone", "phone": "agent_phone",
    "square_feet": "sqft", "sq_ft": "sqft", "living_area": "sqft", "year": "year_built", "built": "year_built",
    "days_on_market": "dom", "mls": "mls_number", "mls_id": "mls_number", "mls_number_id": "mls_number",
    "bedrooms": "beds", "bathrooms": "baths", "risk_flags": "risk_flags", "flags": "risk_flags",
    "description": "notes", "comments": "notes", "human_only": "human_only", "comparable_sales": "comps",
    "comps_count": "comps", "comp_count": "comps", "property_type": "notes", "occupancy": "notes",
}
_BUYER_ALIASES = {
    **_SHARED_ALIASES,
    "published_acquisition_email": "email", "legal_entity": "org", "operating_brand": "name",
    "exact_email_source_url": "source_url",
    "buyer_name": "name", "full_name": "name", "contact_name": "name", "person": "name",
    "company": "org", "company_name": "org", "organization": "org", "business": "org", "entity": "org",
    "email_address": "email", "e_mail": "email", "buyer_email": "email", "contact_email": "email",
    "phone_number": "phone", "buyer_phone": "phone", "contact_phone": "phone", "mobile": "phone", "cell": "phone",
    "state_code": "state", "county_name": "county", "counties_served": "counties", "target_counties": "counties",
    "buyer_type": "kind", "type": "kind", "investor_type": "kind", "price_range": "price_band", "buy_box": "price_band",
    "website": "source_url", "profile_url": "source_url", "url": "source_url", "source_link": "source_url",
    "notes": "notes", "comments": "notes", "description": "notes",
}
_NUM = re.compile(r"^\$?\s*(-?\d[\d,]*(?:\.\d+)?)\s*([km])?$", re.IGNORECASE)
_URL_KEYS = ("source_url",)


@dataclass
class StagedRecord:
    """One record this pass could not promote, with the canonical data it did carry and every fixed reason."""
    kind: str
    row: int
    source: str
    data: dict[str, Any]
    reasons: list[str] = field(default_factory=list)
    evidence: dict[str, Any] | None = None          # contact_evidence classification, when the record carried a contact

    def as_dict(self) -> dict[str, Any]:
        out = {"kind": self.kind, "row": self.row, "source": self.source, "reasons": list(self.reasons), "data": self.data}
        if self.evidence is not None:
            out["evidence"] = self.evidence
        return out


@dataclass
class ImportResult:
    leads: list[dict[str, Any]] = field(default_factory=list)
    buyers: list[dict[str, Any]] = field(default_factory=list)
    staging: list[StagedRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    per_source: dict[str, dict[str, int]] = field(default_factory=dict)
    evidence_counts: dict[str, int] = field(default_factory=dict)

    def payloads(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.leads:
            out["ROUTINE-LEADS.json"] = {"deals": self.leads}
        if self.buyers:
            out["ROUTINE-BUYERS.json"] = {"buyers": self.buyers}
        out["evidence_staging.json"] = {"staging": [s.as_dict() for s in self.staging]}
        out["import_report.json"] = self.report()
        return out

    def report(self) -> dict[str, Any]:
        reasons: dict[str, int] = {}
        for s in self.staging:
            for r in s.reasons:
                reasons[r] = reasons.get(r, 0) + 1
        return {"counts": dict(sorted(self.counts.items())), "per_source": {k: dict(sorted(v.items()))
                                                                          for k, v in sorted(self.per_source.items())},
                "contact_evidence": dict(sorted(self.evidence_counts.items())),
                "staged_reasons": dict(sorted(reasons.items())), "warnings": list(self.warnings)}


def _norm_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")


def _mapping(fieldnames: Sequence[str], kind: str) -> tuple[dict[str, str], list[str]]:
    """{csv header: canonical key} plus the headers this import does not read (named in a warning, never silently used)."""
    aliases = _DEAL_ALIASES if kind == "deal" else _BUYER_ALIASES
    allowed = set(DEAL_KEYS if kind == "deal" else BUYER_KEYS) | {"source", "observed_at"}
    mapping: dict[str, str] = {}
    unknown: list[str] = []
    for raw in fieldnames:
        key = _norm_header(raw)
        canonical = aliases.get(key) or (key if key in allowed else "")
        if not canonical:
            unknown.append(str(raw))
            continue
        mapping[raw] = canonical
    return mapping, unknown


def detect_kind(fieldnames: Sequence[str]) -> str:
    """'deal' or 'buyer' from the headers alone: two deal-only keys beat two buyer-only keys, and an address decides a tie."""
    keys = {_norm_header(h) for h in fieldnames}
    if "property_or_portfolio" in keys:
        return "deal"
    deal = len(keys & {"address", "property_address", "street_address", "ask", "list_price", "arv", "after_repair_value",
                       "rehab", "est_rehab", "max_offer", "max_seller_offer", "mls_number"})
    buyer = len(keys & {"name", "buyer_name", "full_name", "email", "email_address", "phone", "phone_number", "org",
                        "company", "company_name"})
    if deal != buyer:
        return "deal" if deal > buyer else "buyer"
    return "deal" if keys & {"address", "property_address", "street_address"} else "buyer"


def _num(value: Any) -> float | int | None:
    """A number the CSV really carries: $, thousands separators and a k/m suffix are presentation, never an estimate."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if float(value).is_integer() else float(value)
    m = _NUM.match(str(value).strip())
    if not m:
        return None
    n = float(m.group(1).replace(",", ""))
    if m.group(2):
        n *= {"k": 1_000, "m": 1_000_000}[m.group(2).lower()]
    return int(n) if n.is_integer() else n


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    v = str(value or "").strip().lower()
    if v in ("true", "yes", "y", "1"):
        return True
    if v in ("false", "no", "n", "0"):
        return False
    return None


def _date(value: Any) -> datetime | None:
    """An ISO date/datetime or MM/DD/YYYY; anything else is not guessed at."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%m/%d/%Y", "%m/%d/%y"):
            try:
                parsed = datetime.strptime(s, fmt)
                break
            except ValueError:
                parsed = None
        if parsed is None:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _url_problem(value: Any) -> str | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        p = urlparse(s)
    except ValueError:
        return "a listing URL cannot be parsed"
    if p.scheme not in ("http", "https") or not p.netloc or "." not in p.netloc:
        return "a listing URL is not an http(s) address with a host"
    return None


def _zip5(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[:5] if len(digits) >= 5 else ""


def _phone_digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _email_check(value: Any) -> tuple[str | None, dict[str, Any]]:
    """(fixed problem, contact_evidence classification). Syntax and domain only: no source is supplied, so this never claims delivery."""
    assessment = ce.classify(value)
    problem = ce.syntax_problem(value) or ce.domain_problem(ce.domain_of(value))
    return problem, assessment.as_dict()


def _clean(value: Any) -> str:
    return str(value or "").strip()


def canonical_row(row: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    """The CSV row under canonical names. Blank cells stay out; nothing is filled in."""
    out: dict[str, Any] = {}
    for raw, key in mapping.items():
        value = row.get(raw)
        if isinstance(value, str):
            value = value.strip()
        if value in (None, ""):
            continue
        out[key] = value
    return out


def _deal(rec: dict[str, Any], *, row: int, source: str, now: datetime) -> tuple[dict[str, Any] | None, StagedRecord | None, list[str]]:
    reasons: list[str] = []
    warnings: list[str] = []
    item: dict[str, Any] = {}
    for key in DEAL_REQUIRED:
        if _clean(rec.get(key)) == "":
            reasons.append(f"missing required field: {key}")
    address = _clean(rec.get("address"))
    if "address" not in [r.split(": ")[-1] for r in reasons]:
        if not re.search(r"\d", address) or not re.search(r"[A-Za-z]", address):
            reasons.append("invalid identifier: address is not a street address")
    item["address"] = address
    item["city"] = _clean(rec.get("city"))
    state = _clean(rec.get("state")).upper()
    item["state"] = state
    if state and (len(state) != 2 or not state.isalpha()):
        reasons.append("invalid identifier: state is not a two-letter US state code")
    zip5 = _zip5(rec.get("zip"))
    item["zip"] = zip5
    if _clean(rec.get("zip")) and not zip5:
        reasons.append("invalid identifier: ZIP has fewer than five digits")
    item["county"] = _clean(rec.get("county"))
    if item["county"] and not re.search(r"[A-Za-z]", item["county"]):
        reasons.append("invalid identifier: county is not a name")
    for key in ("mls_number", "agent_name", "agent_phone", "notes", "price_band"):
        if _clean(rec.get(key)):
            item[key] = _clean(rec[key])
    evidence: dict[str, Any] | None = None
    if _clean(rec.get("agent_email")):
        email = str(rec["agent_email"]).strip().lower()
        problem, assessment = _email_check(email)
        evidence = assessment
        if problem:
            reasons.append(f"invalid identifier: agent e-mail ({problem})")
        else:
            item["agent_email"] = email
    for key in ("ask", "arv", "rehab", "max_offer", "offer", "fee", "sqft", "beds", "baths", "year_built", "taxes",
                "units", "dom", "flood", "comps"):
        if _clean(rec.get(key)) == "":
            continue
        n = _num(rec[key])
        if n is None:
            if key in ("ask", "arv", "rehab", "max_offer", "offer"):
                reasons.append(f"invalid identifier: {key} is not a number")
            else:
                warnings.append(f"row {row}: {key} is not a number and was not carried")
            continue
        item[key] = n
    if _clean(rec.get("max_offer")) == "" and _clean(rec.get("offer")) == "":
        reasons.append("missing required field: max_offer or offer")
    for key in ("ask", "arv", "rehab"):
        if key in item and item[key] <= 0:
            reasons.append(f"invalid identifier: {key} must be above zero")
    if "rehab" in item and item["rehab"] <= 0:
        reasons.append("unsupported underwriting: a rehab estimate above zero is required")
    if "max_offer" in item and "arv" in item and "rehab" in item:
        if item["max_offer"] + item["rehab"] >= item["arv"]:
            reasons.append("unsupported underwriting: the maximum offer plus rehab leaves no room under ARV")
    if "offer" in item and "arv" in item and item["offer"] > item["arv"]:
        reasons.append("unsupported underwriting: the all-in offer is above ARV")
    if "comps" in item and (not isinstance(item["comps"], int) or item["comps"] < 0):
        warnings.append(f"row {row}: comps is not a whole count and was not carried")
        item.pop("comps", None)
    if "arv" in item and "ask" in item and item["ask"] > 0 and item["arv"] > 1.6 * item["ask"] and "comps" not in item:
        reasons.append("unsupported underwriting: ARV is more than 1.6x ask and no comps are on record")
    if "vacant" in rec:
        b = _bool(rec["vacant"])
        if b is None:
            warnings.append(f"row {row}: vacant is not a yes/no value and was not carried")
        else:
            item["vacant"] = b
    if "human_only" in rec:
        b = _bool(rec["human_only"])
        if b is not None:
            item["human_only"] = b
    if _clean(rec.get("risk_flags")):
        flags = rec["risk_flags"]
        item["risk_flags"] = [str(f).strip() for f in (flags if isinstance(flags, list) else re.split(r"[;,|]", str(flags)))
                              if str(f).strip()]
    if _clean(rec.get("source_url")):
        problem = _url_problem(rec["source_url"])
        if problem:
            reasons.append(f"invalid identifier: {problem}")
        else:
            item["source_url"] = _clean(rec["source_url"])
    for key in sorted(set(rec) & _RESERVED):
        warnings.append(f"row {row}: dropped {key}: this import never asserts listing status, verification or eligibility")
        rec.pop(key, None)
    if reasons:
        return None, StagedRecord("deal", row, source, item, reasons, evidence), warnings
    return item, None, warnings


def _buyer(rec: dict[str, Any], *, row: int, source: str) -> tuple[dict[str, Any] | None, StagedRecord | None, list[str]]:
    reasons: list[str] = []
    warnings: list[str] = []
    item: dict[str, Any] = {"name": _clean(rec.get("name"))}
    if not item["name"]:
        reasons.append("missing required field: name")
    elif len(item["name"]) < 2:
        reasons.append("invalid identifier: name is too short to be a person or company")
    if _clean(rec.get("org")):
        item["org"] = _clean(rec["org"])
    email = str(rec.get("email") or "").strip().lower()
    evidence: dict[str, Any] | None = None
    if email:
        problem, assessment = _email_check(email)
        evidence = assessment
        if problem:
            reasons.append(f"invalid identifier: e-mail ({problem})")
        else:
            item["email"] = email
    phone = _clean(rec.get("phone"))
    digits = _phone_digits(phone)
    if phone:
        if len(digits) < 10 or len(digits) > 15:
            reasons.append("invalid identifier: phone is not a 10-15 digit number")
        else:
            item["phone"] = phone
    if "email" not in item and "phone" not in item:
        reasons.append("missing required field: an e-mail or a phone")
    if "email" not in item and "org" not in item:
        reasons.append("missing required field: a buyer with no usable e-mail needs an org")
    state = _clean(rec.get("state")).upper()
    if state:
        if len(state) != 2 or not state.isalpha():
            reasons.append("invalid identifier: state is not a two-letter US state code")
        else:
            item["state"] = state
    for key in ("county", "price_band", "notes", "org"):
        if _clean(rec.get(key)) and key not in item:
            item[key] = _clean(rec[key])
    if _clean(rec.get("counties")):
        raw_counties = rec["counties"]
        counties = raw_counties if isinstance(raw_counties, list) else re.split(r"[;,|]", str(raw_counties))
        kept = [str(c).strip() for c in counties if str(c).strip()]
        if kept:
            item["counties"] = kept
    if _clean(rec.get("kind")):
        kind = _clean(rec["kind"]).lower().replace(" ", "_").replace("-", "_")
        kind = KIND_MAP.get(kind, kind)
        if kind not in BUYER_KINDS:
            reasons.append("invalid identifier: buyer kind is not one the desk supports")
        else:
            item["kind"] = kind
    if _clean(rec.get("source_url")):
        problem = _url_problem(rec["source_url"])
        if problem:
            reasons.append(f"invalid identifier: {problem}")
        else:
            item["source_url"] = _clean(rec["source_url"])
    for key in sorted(set(rec) & _RESERVED):
        warnings.append(f"row {row}: dropped {key}: this import never asserts listing status, verification or eligibility")
        rec.pop(key, None)
    if reasons:
        return None, StagedRecord("buyer", row, source, item, reasons, evidence), warnings
    return item, None, warnings


def _property_key(item: dict[str, Any]) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(item.get("address") or "").lower()) + "|" + str(item.get("zip") or "")


def _cross_record(items: list[tuple[int, str, dict[str, Any]]], kind: str) -> tuple[list[tuple[int, str, dict[str, Any]]],
                                                                                    list[StagedRecord]]:
    """Duplicate and conflict detection across the records that passed their own checks. First occurrence wins, later ones are staged."""
    staged: list[StagedRecord] = []
    by_property: dict[str, set[str]] = {}
    if kind == "deal":
        for _row, _source, item in items:
            url = str(item.get("source_url") or "")
            if url:
                by_property.setdefault(_property_key(item), set()).add(url)
    conflicting = {k for k, urls in by_property.items() if len(urls) > 1}
    kept: list[tuple[int, str, dict[str, Any]]] = []
    seen_recipient: dict[str, int] = {}
    seen_property: dict[str, int] = {}
    seen_url: dict[str, str] = {}
    for row, source, item in items:
        key = _property_key(item) if kind == "deal" else ""
        if kind == "deal":
            if key in conflicting:
                staged.append(StagedRecord(kind, row, source, item, ["conflicting listing URLs for the same property"]))
                continue
            if key in seen_property:
                staged.append(StagedRecord(kind, row, source, item, ["duplicate property record"]))
                continue
            seen_property[key] = row
        recipient = (str(item.get("agent_email") or "") if kind == "deal"
                     else str(item.get("email") or "") or _phone_digits(item.get("phone")))
        if recipient and recipient in seen_recipient:
            staged.append(StagedRecord(kind, row, source, item, ["duplicate recipient"]))
            continue
        if recipient:
            seen_recipient[recipient] = row
        url = str(item.get("source_url") or "")
        if url and url in seen_url and (kind != "deal" or key != seen_url[url]):
            staged.append(StagedRecord(kind, row, source, item, ["the same listing URL is claimed by different properties"]))
            continue
        if url:
            seen_url[url] = key
        kept.append((row, source, item))
    return kept, staged


def _check_evidence(dates: list[tuple[int, str, dict[str, Any], datetime | None, str]], now: datetime,
                    max_age_days: float) -> list[StagedRecord]:
    """Stale or unreadable evidence dates: staged, never silently treated as fresh."""
    out: list[StagedRecord] = []
    for row, source, item, seen, raw in dates:
        if seen is None and raw:
            out.append(StagedRecord("deal" if "address" in item else "buyer", row, source, item,
                                    ["evidence date cannot be parsed"]))
        elif seen is not None and max_age_days > 0 and now - seen > timedelta(days=max_age_days):
            out.append(StagedRecord("deal" if "address" in item else "buyer", row, source, item,
                                    [f"stale evidence: older than {int(max_age_days)} days"]))
    return out


def convert(rows: Iterable[tuple[int, dict[str, Any]]], *, kind: str = "auto", source: str = "", now: datetime,
            max_records: int = DEFAULT_MAX_RECORDS, max_age_days: float = DEFAULT_MAX_AGE_DAYS) -> ImportResult:
    """One deterministic pass over already-read CSV rows: (1-based row number, {header: cell})."""
    result = ImportResult()
    candidates: list[tuple[int, str, dict[str, Any], datetime | None, str, str]] = []   # row, source, item, date, raw date, kind
    row_kind = ""
    for row_no, raw in rows:
        row_kind = detect_kind(list(raw)) if kind == "auto" else ("deal" if kind in ("deal", "deals") else "buyer")
        mapping, unknown = _mapping(list(raw), row_kind)
        rec = canonical_row(raw, mapping)
        if unknown:
            result.warnings.append(f"row {row_no}: ignored headers this import does not read: {', '.join(sorted(unknown))}")
        row_source = _clean(rec.pop("source", "")).lower()
        if row_source and source and row_source != source:
            result.staging.append(StagedRecord(row_kind, row_no, source or row_source, rec,
                                                [f"source mismatch: row says {row_source}, file is {source}"]))
            continue
        item, staged, warns = (_deal(rec, row=row_no, source=source or row_source, now=now) if row_kind == "deal"
                               else _buyer(rec, row=row_no, source=source or row_source))
        result.warnings.extend(warns)
        # Keep source restrictions independent of underwriting completeness. Never turn a
        # composite portfolio description into a single property or a combined contact into a recipient.
        fields = {_norm_header(k): _clean(v) for k, v in raw.items() if _clean(v)}
        blockers = []
        for field in ("status_conflict", "status_conflicts"):
            if fields.get(field, "").casefold() not in {"", "none", "none observed", "no", "false", "0"}:
                blockers.append("manual review: listing evidence conflict")
        if any(fields.get(k, "").casefold() not in {"", "active"} for k in ("listing_status", "mls_status")):
            blockers.append("manual review: listing not explicitly active")
        if fields.get("outreach_status"):
            blockers.append("manual review: explicit outreach disposition")
        if fields.get("gmail_address_history", "").casefold() == "prior match":
            blockers.append("manual review: prior contact match")
        if "property_or_portfolio" in fields:
            blockers.append("manual review: property or portfolio description")
        dates = {_clean(raw.get(h)) for h, k in mapping.items() if k == "observed_at" and _clean(raw.get(h))}
        for target in ("agent_email", "email", "source_url"):
            supplied = {_clean(raw.get(h)) for h, k in mapping.items() if k == target and _clean(raw.get(h))}
            if len(supplied) > 1:
                blockers.append(f"conflicting {target} fields")
        if len(dates) > 1:
            blockers.append("conflicting evidence dates")
        raw_when = _clean(rec.get("observed_at"))
        seen = _date(raw_when)
        if seen is not None and seen > now:
            blockers.append("future evidence date")
        if staged is not None or blockers:
            if staged is None:
                staged = StagedRecord(row_kind, row_no, source or row_source, item or {}, [])
                email = staged.data.get("agent_email" if row_kind == "deal" else "email")
                if email:
                    staged.evidence = ce.classify(email).as_dict()
            staged.reasons.extend(blockers)
            # Preserve review context only in staging. Never pass these source claims to the sender.
            context = {k: fields[k] for k in ("market", "property_or_portfolio", "price", "agent", "contact",
                       "risks", "details", "email_source_url", "email_observed_at_utc", "email_checked_utc",
                       "gmail_address_history", "status_conflict", "status_conflicts", "outreach_status")
                       if k in fields}
            if dates:
                context["observation_dates"] = sorted(dates)
            if context:
                staged.data["review_context"] = context
            result.staging.append(staged)
            continue
        if not raw_when:
            result.warnings.append(f"row {row_no}: no evidence date; freshness cannot be established from this file")
        elif seen is not None and item is not None:
            item["source_observed_at"] = seen.isoformat()   # the research date rides along; the queue holds anything it cannot date
        candidates.append((row_no, source or row_source, item or {}, seen, raw_when, row_kind))
    stale = _check_evidence([(r, s, i, d, raw) for r, s, i, d, raw, _k in candidates], now, max_age_days)
    stale_rows = {(s.row, s.kind) for s in stale}
    result.staging.extend(stale)
    candidates = [c for c in candidates if (c[0], c[5]) not in stale_rows]
    for target in ("deal", "buyer"):
        group = [(r, s, i) for r, s, i, _d, _raw, k in candidates if k == target]
        kept, cross = _cross_record(group, target)
        result.staging.extend(cross)
        for row, src, item in kept[:max(0, max_records)]:
            (result.leads if target == "deal" else result.buyers).append(item)
            bucket = result.per_source.setdefault(src or "unknown", {"deals": 0, "buyers": 0, "staged": 0})
            bucket["deals" if target == "deal" else "buyers"] += 1
        for row, src, item in kept[max(0, max_records):]:
            result.staging.append(StagedRecord(target, row, src, item, [f"over the {max_records}-record ROUTINE limit"]))
    for kind, rows in (("deal", result.leads), ("buyer", result.buyers)):
        for row in rows:
            address = row.get("agent_email") if kind == "deal" else row.get("email")
            if address:
                category = ce.classify(address).category
                result.evidence_counts[category] = result.evidence_counts.get(category, 0) + 1
    for s in result.staging:
        bucket = result.per_source.setdefault(s.source or "unknown", {"deals": 0, "buyers": 0, "staged": 0})
        bucket["staged"] += 1
        if s.evidence:
            category = str(s.evidence.get("category") or "")
            if category:
                result.evidence_counts[category] = result.evidence_counts.get(category, 0) + 1
    result.counts = {"accepted": len(result.leads) + len(result.buyers), "leads": len(result.leads),
                     "buyers": len(result.buyers), "staged": len(result.staging), "warnings": len(result.warnings)}
    return result


def read_csv(path: Path) -> tuple[list[str], list[tuple[int, dict[str, Any]]]]:
    """Headers and (1-based data row number, cells). A UTF-8 BOM is tolerated; a missing file raises."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        rows = [dict(r) for r in reader]
        return list(reader.fieldnames or []), [(i, r) for i, r in enumerate(rows, start=1)]


def infer_source(path: Path) -> str:
    name = path.name.lower()
    for s in SOURCES:
        if s in name:
            return s
    return ""


def write_outputs(result: ImportResult, out_dir: Path) -> list[Path]:
    """Sorted, newline-terminated JSON: the same input and --now give byte-identical files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, payload in result.payloads().items():
        path = out_dir / name
        path.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append(path)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic offline CSV -> ROUTINE-LEADS / ROUTINE-BUYERS converter (never eligible).")
    ap.add_argument("--input", action="append", required=True, help="CSV file (repeatable)")
    ap.add_argument("--source", choices=SOURCES, default="", help="research source for every input (default: from the file name)")
    ap.add_argument("--kind", choices=("auto", "deals", "buyers"), default="auto")
    ap.add_argument("--out-dir", default=str(ROOT / "data" / "research_import"))
    ap.add_argument("--now", default="", help="ISO timestamp the freshness check uses (default: current time)")
    ap.add_argument("--max-records", type=int, default=DEFAULT_MAX_RECORDS)
    ap.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS)
    ap.add_argument("--dry-run", action="store_true", help="print the report and write nothing")
    args = ap.parse_args(argv)
    now = _date(args.now) or datetime.now(timezone.utc)
    kind = {"deals": "deal", "buyers": "buyer"}.get(args.kind, "auto")
    rows: list[tuple[int, dict[str, Any]]] = []
    for name in args.input:
        path = Path(name)
        try:
            _headers, got = read_csv(path)
        except OSError as exc:
            print(f"cannot read {path}: {exc}", file=sys.stderr)
            return 2
        rows.extend(got)
    source = args.source or (infer_source(Path(args.input[0])) if len(args.input) == 1 else "")
    result = convert(rows, kind=kind, source=source, now=now, max_records=max(0, args.max_records),
                     max_age_days=args.max_age_days)
    if args.dry_run:
        print(json.dumps(result.report(), indent=2, sort_keys=True))
        return 0
    written = write_outputs(result, Path(args.out_dir))
    print(json.dumps({"written": [str(p) for p in written], **result.report()}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
