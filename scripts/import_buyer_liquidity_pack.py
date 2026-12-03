#!/usr/bin/env python3
"""Import Markdown buyer-liquidity packs into one deduplicated JSON state file.

The parser accepts the three pipe-delimited pack layouts used by the December
research drops.  It deliberately treats ``UNVERIFIED`` as missing data, keeps
marketing channels separate, and fails closed when the authoritative DNC state
file is absent or malformed.

The production CLI uses only the Python standard library::

    python3 scripts/import_buyer_liquidity_pack.py \
        --packs dec2_buyer_liquidity_pack.md dec2_wave2_pack.md \
                dec2_buyer_enrichment_jv_pack.md \
        --out state/verified_buyers.json \
        --dnc data/overnight_drops/national_send_state.json

Run the embedded synthetic suite with::

    pytest -q scripts/import_buyer_liquidity_pack.py
"""

from __future__ import annotations

import argparse
import fcntl
import html
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

FUNNEL_KEYS = ("total", "email_ready", "phone_only", "jv_desks", "dnc_skipped")
CHANNEL_EMAIL_READY = "email_ready"
CHANNEL_PHONE_ONLY = "phone_only"
CHANNEL_NEEDS_ENRICHMENT = "needs_enrichment"

_EMAIL_RE = re.compile(
    r"(?<![A-Z0-9.!#$%&'*+/=?^_`{|}~-])"
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?"
    r"(?:\.[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?)+",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?(?:\(\d{3}\)|\d{3})"
    r"[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)"
)
_ZIP_RE = re.compile(r"(?<!\d)(\d{5})(?:-\d{4})?(?!\d)")
_UNVERIFIED_EXACT = frozenset(
    {
        "",
        "-",
        "--",
        "—",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "unverified",
        "not verified",
        "not found",
        "tbd",
        "tba",
    }
)
_MARKET_ALIASES = {
    "cincinnati": "Cincinnati",
    "cincy": "Cincinnati",
    "cincinnati oh": "Cincinnati",
    "cincinnati ohio": "Cincinnati",
    "indianapolis": "Indianapolis",
    "indy": "Indianapolis",
    "indianapolis in": "Indianapolis",
    "indianapolis indiana": "Indianapolis",
    "columbus": "Columbus",
    "columbus oh": "Columbus",
    "columbus ohio": "Columbus",
}
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "market": (
        "market",
        "market_name",
        "market_metro",
        "metro",
        "metro_area",
        "metro_market",
    ),
    "company": (
        "contact_or_company",
        "company_or_contact",
        "contact_company",
        "company",
        "company_name",
        "contact",
        "contact_name",
        "buyer",
        "buyer_name",
        "buyer_company",
        "llc",
        "llc_name",
        "entity",
        "entity_name",
        "jv_desk",
        "jv_desk_or_company",
        "jv_partner",
        "jv_partner_or_company",
        "partner",
        "fund",
        "name",
    ),
    "role": (
        "role",
        "contact_role",
        "buyer_role",
        "type",
        "record_type",
        "desk_type",
        "role_type",
    ),
    "target": (
        "target_zips_or_box",
        "target_zips_box",
        "target_zips",
        "target_zip_codes",
        "target_zip",
        "zips",
        "zip_codes",
        "zip",
        "buy_box",
        "target_buy_box",
        "target_market",
        "target_area",
        "coverage",
        "coverage_area",
    ),
    "rehab": (
        "rehab_tier_preference",
        "rehab_tier",
        "rehab_preference",
        "rehab_level",
        "rehab",
        "renovation_tier",
    ),
    "email": (
        "verified_email",
        "email",
        "email_address",
        "contact_email",
        "buyer_email",
        "work_email",
    ),
    "phone": (
        "phone",
        "phone_number",
        "verified_phone",
        "contact_phone",
        "mobile",
        "mobile_phone",
        "direct",
        "direct_phone",
        "cell",
        "cell_phone",
    ),
    "evidence": (
        "recent_2026_flip_or_evidence_url",
        "recent_flip_or_evidence_url",
        "recent_2026_flip",
        "recent_flip",
        "evidence_url",
        "evidence",
        "proof_url",
        "source_url",
        "verification_url",
        "flip_evidence",
    ),
    "verification": (
        "verification_status",
        "verification",
        "verified",
        "status",
        "confidence",
    ),
    "notes": ("notes", "note", "comments", "evidence_notes"),
}
_GLOBAL_SUPPRESSION_KEYS = frozenset({"globalsuppressions", "globalsuppression", "globaldnc"})
_FALLBACK_SUPPRESSION_KEYS = frozenset({"suppressions", "dnc", "donotcontact", "donotcall"})


@dataclass(slots=True)
class BuyerRecord:
    """One normalized row before cross-file identity resolution."""

    market: str
    company: str
    role: str
    target_zips: list[str]
    rehab_tier: str
    email: str | None
    phone: str | None
    evidence_url: str | None
    is_jv: bool
    source: str


@dataclass(frozen=True, slots=True)
class MarkdownTable:
    """A parsed Markdown table and its nearest caption/heading."""

    ordinal: int
    headers: tuple[str, ...]
    rows: tuple[dict[str, str], ...]
    context: str
    source: str


@dataclass(frozen=True, slots=True)
class DNCSuppressions:
    """Normalized global email and phone suppression sets."""

    emails: frozenset[str] = frozenset()
    phones: frozenset[str] = frozenset()

    def matches(self, *, emails: Iterable[str] = (), phones: Iterable[str] = ()) -> bool:
        return bool(self.emails.intersection(emails) or self.phones.intersection(phones))


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, item: int) -> int:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root == right_root:
            return
        if self.rank[left_root] < self.rank[right_root]:
            left_root, right_root = right_root, left_root
        self.parent[right_root] = left_root
        if self.rank[left_root] == self.rank[right_root]:
            self.rank[left_root] += 1


def _plain_text(value: object) -> str:
    """Strip HTML/Markdown presentation without changing business meaning."""

    text = html.unescape(str(value or ""))
    text = re.sub(r"!\[([^]]*)]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^]]+)]\([^)]*\)", r"\1", text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    return re.sub(r"\s+", " ", text).strip()


def is_unverified(value: object) -> bool:
    """Return true for blank values and explicit UNVERIFIED/placeholder fields."""

    text = _plain_text(value).strip().lower()
    if text in _UNVERIFIED_EXACT:
        return True
    return bool(
        re.fullmatch(
            r"(?:unverified|not verified|not found|unknown|n/?a|none|tbd|tba)"
            r"(?:\s*[:|/\-–—].*)?",
            text,
            re.IGNORECASE,
        )
    )


def normalize_market(value: object) -> str:
    text = _plain_text(value)
    if not text or is_unverified(text):
        return ""
    key = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return _MARKET_ALIASES.get(key, text)


def _clean_field(value: object, *, max_length: int = 500) -> str:
    if is_unverified(value):
        return ""
    text = _plain_text(value)
    if re.match(r"^unverified\b", text, re.IGNORECASE):
        return ""
    return text[:max_length].strip()


def normalize_email(value: object) -> str | None:
    """Extract and lowercase one valid-looking email, or return ``None``."""

    text = _plain_text(value)
    if not text or is_unverified(text) or re.search(r"\bunverified\b", text, re.IGNORECASE):
        return None
    match = _EMAIL_RE.search(text)
    if match is None:
        return None
    email = match.group(0).strip(".").lower()
    if len(email) > 254 or ".." in email:
        return None
    return email


def normalize_phone(value: object) -> str | None:
    """Normalize a 10-digit NANP number or leading-1 number to E.164."""

    text = _plain_text(value)
    if not text or is_unverified(text) or re.search(r"\bunverified\b", text, re.IGNORECASE):
        return None
    for match in _PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) == 10:
            return f"+1{digits}"
        if len(digits) == 11 and digits.startswith("1"):
            return f"+{digits}"
    return None


def extract_zips(value: object) -> list[str]:
    """Extract unique five-digit ZIPs in source order."""

    if is_unverified(value):
        return []
    text = _plain_text(value)
    if re.search(r"\bunverified\b", text, re.IGNORECASE):
        return []
    return list(dict.fromkeys(match.group(1) for match in _ZIP_RE.finditer(text)))


def extract_evidence_url(value: object) -> str | None:
    """Return the first clean HTTP(S) URL from a plain or Markdown-link field."""

    raw = html.unescape(str(value or "")).strip()
    if not raw or is_unverified(raw):
        return None
    if re.search(r"\bunverified\b", raw, re.IGNORECASE):
        return None
    candidates = re.findall(r"https?://[^\s<>\]]+", raw, re.IGNORECASE)
    if not candidates:
        www_match = re.search(r"\bwww\.[^\s<>\]]+", raw, re.IGNORECASE)
        if www_match:
            candidates = [f"https://{www_match.group(0)}"]
    for candidate in candidates:
        cleaned = candidate.rstrip(".,;!\"'")
        while cleaned.endswith(")") and cleaned.count("(") < cleaned.count(")"):
            cleaned = cleaned[:-1]
        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            continue
        if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
            return cleaned
    return None


def split_markdown_row(line: str) -> list[str]:
    """Split one pipe-table row while honoring escaped pipes."""

    text = line.strip()
    if "|" not in text:
        return []
    text = text.removeprefix("|")
    if text.endswith("|") and not text.endswith(r"\|"):
        text = text[:-1]
    cells: list[str] = []
    buffer: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] == "|":
            buffer.append("|")
            index += 2
            continue
        if char == "|":
            cells.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
        index += 1
    cells.append("".join(buffer).strip())
    return cells


def _is_separator(cells: Sequence[str]) -> bool:
    if not cells:
        return False
    return all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) is not None for cell in cells)


def _normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def canonical_field(header: str) -> str | None:
    """Map a source table header to a canonical field name."""

    normalized = _normalize_header(header)
    if not normalized:
        return None
    for field_name, aliases in _FIELD_ALIASES.items():
        if normalized in aliases:
            return field_name
    # Long research headers often append a parenthetical or year.
    for field_name, aliases in _FIELD_ALIASES.items():
        if any(
            normalized.startswith(f"{alias}_") or normalized.endswith(f"_{alias}")
            for alias in aliases
        ):
            return field_name
    return None


def iter_markdown_tables(text: str, *, source: str = "") -> list[MarkdownTable]:
    """Parse every pipe-delimited table, retaining its nearest caption."""

    lines = text.splitlines()
    tables: list[MarkdownTable] = []
    context = ""
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            index += 1
            continue
        header_cells = split_markdown_row(lines[index])
        separator_cells = split_markdown_row(lines[index + 1]) if index + 1 < len(lines) else []
        if (
            len(header_cells) >= 2
            and len(separator_cells) == len(header_cells)
            and _is_separator(separator_cells)
        ):
            row_dicts: list[dict[str, str]] = []
            cursor = index + 2
            while cursor < len(lines) and "|" in lines[cursor]:
                cells = split_markdown_row(lines[cursor])
                if not cells or _is_separator(cells):
                    cursor += 1
                    continue
                if len(cells) < len(header_cells):
                    cells.extend([""] * (len(header_cells) - len(cells)))
                elif len(cells) > len(header_cells):
                    cells = cells[: len(header_cells) - 1] + [
                        " | ".join(cells[len(header_cells) - 1 :])
                    ]
                row_dicts.append(dict(zip(header_cells, cells, strict=True)))
                cursor += 1
            tables.append(
                MarkdownTable(
                    ordinal=len(tables) + 1,
                    headers=tuple(header_cells),
                    rows=tuple(row_dicts),
                    context=context,
                    source=source,
                )
            )
            index = cursor
            continue
        if not stripped.startswith("|"):
            context = _plain_text(stripped.lstrip("#").strip("* ")) or context
        index += 1
    return tables


def _infer_market(context: str) -> str:
    lowered = context.lower()
    for needle, market in (
        ("cincinnati", "Cincinnati"),
        ("indianapolis", "Indianapolis"),
        ("columbus", "Columbus"),
    ):
        if needle in lowered:
            return market
    return "Unknown"


def _is_jv_record(
    *,
    company: str,
    role: str,
    context: str,
    headers: Sequence[str],
    source: str,
    table_ordinal: int,
) -> bool:
    if "buyer_liquidity" in source.lower() and table_ordinal == 2:
        return True
    marker_text = " ".join((company, role, context, " ".join(headers))).lower()
    marker_text = re.sub(r"[_/\-]+", " ", marker_text)
    return bool(
        re.search(r"\bjv\b", marker_text)
        or "joint venture" in marker_text
        or "jv desk" in marker_text
        or "jv partner" in marker_text
    )


def parse_pack(path: str | Path) -> list[BuyerRecord]:
    """Parse one Markdown pack into normalized buyer rows."""

    pack_path = Path(path)
    text = pack_path.read_text(encoding="utf-8-sig")
    records: list[BuyerRecord] = []
    for table in iter_markdown_tables(text, source=pack_path.name):
        mapped_headers = [canonical_field(header) for header in table.headers]
        fields = {field_name for field_name in mapped_headers if field_name}
        if "company" not in fields and not {"email", "phone"}.intersection(fields):
            continue
        for row in table.rows:
            values: dict[str, str] = {}
            for header, field_name in zip(table.headers, mapped_headers, strict=True):
                if field_name and field_name not in values:
                    values[field_name] = row.get(header, "")
            company = _clean_field(values.get("company", ""), max_length=240)
            role = _clean_field(values.get("role", ""), max_length=120)
            market = normalize_market(values.get("market", "")) or _infer_market(table.context)
            email = normalize_email(values.get("email", ""))
            phone = normalize_phone(values.get("phone", ""))
            evidence_url = extract_evidence_url(values.get("evidence", ""))
            target_zips = extract_zips(values.get("target", ""))
            rehab_tier = _clean_field(values.get("rehab", ""), max_length=160)
            is_jv = _is_jv_record(
                company=company,
                role=role,
                context=table.context,
                headers=table.headers,
                source=table.source,
                table_ordinal=table.ordinal,
            )
            if not any((company, email, phone, evidence_url, target_zips)):
                continue
            records.append(
                BuyerRecord(
                    market=market or "Unknown",
                    company=company,
                    role=role or ("JV Desk" if is_jv else "Buyer"),
                    target_zips=target_zips,
                    rehab_tier=rehab_tier,
                    email=email,
                    phone=phone,
                    evidence_url=evidence_url,
                    is_jv=is_jv,
                    source=pack_path.name,
                )
            )
    return records


def parse_pack_files(paths: Iterable[str | Path]) -> list[BuyerRecord]:
    records: list[BuyerRecord] = []
    for path in paths:
        records.extend(parse_pack(path))
    return records


def canonical_company(value: object) -> str:
    """Canonicalize a company name for conservative cross-file matching."""

    text = _clean_field(value, max_length=240).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens = [
        token
        for token in text.split()
        if token
        not in {
            "the",
            "llc",
            "l l c",
            "inc",
            "incorporated",
            "corp",
            "corporation",
            "co",
            "company",
            "ltd",
            "limited",
            "lp",
            "llp",
            "pllc",
            "pc",
        }
    ]
    return " ".join(tokens)


def canonical_company_market(record: BuyerRecord) -> str | None:
    company = canonical_company(record.company)
    if not company:
        return None
    market = re.sub(r"[^a-z0-9]+", " ", record.market.lower()).strip() or "unknown"
    return f"company:{company}|market:{market}"


def _load_json(path: Path) -> Any:
    with path.open(encoding="utf-8-sig") as handle:
        return json.load(handle)


def _collect_suppression_values(
    node: object,
    emails: set[str],
    phones: set[str],
) -> None:
    if isinstance(node, str):
        if "@" in node:
            email = normalize_email(node)
            if email:
                emails.add(email)
        phone = normalize_phone(node)
        if phone:
            phones.add(phone)
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            if isinstance(key, str):
                if "@" in key:
                    email = normalize_email(key)
                    if email:
                        emails.add(email)
                elif len(re.sub(r"\D", "", key)) in {10, 11}:
                    phone = normalize_phone(key)
                    if phone:
                        phones.add(phone)
            _collect_suppression_values(value, emails, phones)
        return
    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for item in node:
            _collect_suppression_values(item, emails, phones)


def load_dnc_suppressions(path: str | Path) -> DNCSuppressions:
    """Load global suppressions, failing closed if the state file is unusable."""

    dnc_path = Path(path)
    if not dnc_path.is_file():
        raise FileNotFoundError(f"DNC state file does not exist: {dnc_path}")
    payload = _load_json(dnc_path)
    emails: set[str] = set()
    phones: set[str] = set()
    if isinstance(payload, Mapping):
        primary_nodes: list[object] = []
        fallback_nodes: list[object] = []
        for key, value in payload.items():
            normalized_key = re.sub(r"[^a-z0-9]+", "", str(key).lower())
            if normalized_key in _GLOBAL_SUPPRESSION_KEYS:
                primary_nodes.append(value)
            elif normalized_key in _FALLBACK_SUPPRESSION_KEYS:
                fallback_nodes.append(value)
        selected_nodes = primary_nodes or fallback_nodes
        if not selected_nodes:
            global_node = payload.get("global")
            if isinstance(global_node, Mapping):
                for key, value in global_node.items():
                    normalized_key = re.sub(r"[^a-z0-9]+", "", str(key).lower())
                    if normalized_key in _FALLBACK_SUPPRESSION_KEYS:
                        selected_nodes.append(value)
        for node in selected_nodes:
            _collect_suppression_values(node, emails, phones)
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        _collect_suppression_values(payload, emails, phones)
    else:
        raise TypeError("DNC state must be a JSON object or array")
    return DNCSuppressions(emails=frozenset(emails), phones=frozenset(phones))


def merge_records(records: Sequence[BuyerRecord]) -> list[dict[str, Any]]:
    """Deduplicate by email OR phone OR canonical company+market.

    Shared identifiers are unioned, so a row carrying only a company can merge
    with an earlier row that supplied the email, while a later phone-only row
    still joins the same contact.
    """

    if not records:
        return []
    union_find = _UnionFind(len(records))
    identifier_owner: dict[str, int] = {}
    for index, record in enumerate(records):
        identifiers: list[str] = []
        if record.email:
            identifiers.append(f"email:{record.email}")
        if record.phone:
            identifiers.append(f"phone:{record.phone}")
        company_key = canonical_company_market(record)
        if company_key:
            identifiers.append(company_key)
        for identifier in identifiers:
            owner = identifier_owner.setdefault(identifier, index)
            union_find.union(index, owner)
    groups: dict[int, list[BuyerRecord]] = {}
    for index, record in enumerate(records):
        groups.setdefault(union_find.find(index), []).append(record)

    merged: list[dict[str, Any]] = []
    for group in groups.values():
        emails = sorted({record.email for record in group if record.email})
        phones = sorted({record.phone for record in group if record.phone})
        company_counts = Counter(record.company for record in group if record.company)
        company = (
            min(
                company_counts,
                key=lambda value: (-company_counts[value], len(value), value.lower()),
            )
            if company_counts
            else ""
        )
        market_counts = Counter(record.market or "Unknown" for record in group)
        market = min(market_counts, key=lambda value: (-market_counts[value], value))
        markets = sorted(market_counts)
        target_zips = list(
            dict.fromkeys(zip_code for record in group for zip_code in record.target_zips)
        )
        rehab_tier = next((record.rehab_tier for record in group if record.rehab_tier), "")
        evidence_urls = list(
            dict.fromkeys(record.evidence_url for record in group if record.evidence_url)
        )
        is_jv = any(record.is_jv for record in group)
        role = next(
            (record.role for record in group if record.is_jv and record.role),
            "",
        )
        if not role:
            role = next((record.role for record in group if record.role), "")
        if not role:
            role = "JV Desk" if is_jv else "Buyer"
        email = emails[0] if emails else None
        phone = phones[0] if phones else None
        if email:
            channel_status = CHANNEL_EMAIL_READY
        elif phone:
            channel_status = CHANNEL_PHONE_ONLY
        else:
            channel_status = CHANNEL_NEEDS_ENRICHMENT
        if email:
            dedupe_key = f"email:{email}"
        elif phone:
            dedupe_key = f"phone:{phone}"
        else:
            dedupe_key = (
                canonical_company_market(
                    BuyerRecord(
                        market=market,
                        company=company,
                        role=role,
                        target_zips=[],
                        rehab_tier="",
                        email=None,
                        phone=None,
                        evidence_url=None,
                        is_jv=is_jv,
                        source="",
                    )
                )
                or f"company:unknown|market:{market.lower()}"
            )
        merged.append(
            {
                "dedupe_key": dedupe_key,
                "market": market,
                "markets": markets,
                "company": company,
                "role": role,
                "is_jv": is_jv,
                "target_zips": target_zips,
                "rehab_tier": rehab_tier or None,
                "email": email,
                "phone": phone,
                "emails": emails,
                "phones": phones,
                "evidence_url": evidence_urls[0] if evidence_urls else None,
                "evidence_urls": evidence_urls,
                "channel_status": channel_status,
                "sources": sorted({record.source for record in group}),
            }
        )
    return sorted(
        merged,
        key=lambda record: (
            str(record["market"]).lower(),
            str(record["company"]).lower(),
            str(record["dedupe_key"]),
        ),
    )


def _empty_funnel() -> dict[str, int]:
    return {key: 0 for key in FUNNEL_KEYS}


def build_funnel_summary(
    records: Sequence[Mapping[str, Any]],
    skipped: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    by_market: dict[str, dict[str, int]] = {}
    for record in records:
        market = str(record.get("market") or "Unknown")
        counter = by_market.setdefault(market, _empty_funnel())
        counter["total"] += 1
        status = record.get("channel_status")
        if status == CHANNEL_EMAIL_READY:
            counter["email_ready"] += 1
        elif status == CHANNEL_PHONE_ONLY:
            counter["phone_only"] += 1
        if record.get("is_jv"):
            counter["jv_desks"] += 1
    for record in skipped:
        market = str(record.get("market") or "Unknown")
        by_market.setdefault(market, _empty_funnel())["dnc_skipped"] += 1
    ordered = {market: by_market[market] for market in sorted(by_market)}
    totals = _empty_funnel()
    for counter in ordered.values():
        for key in FUNNEL_KEYS:
            totals[key] += counter[key]
    return totals, ordered


def atomic_write_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    """Write JSON with flock, a same-directory temp file, fsync, and replace."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(f"{destination.name}.lock")
    descriptor: int | None = None
    temporary_name: str | None = None
    try:
        with lock_path.open("a+b") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            descriptor, temporary_name = tempfile.mkstemp(
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None
                json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, destination)
            temporary_name = None
            try:
                directory_fd = os.open(destination.parent, os.O_RDONLY)
            except OSError:
                directory_fd = None
            if directory_fd is not None:
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def import_buyer_liquidity_pack(
    pack_paths: Sequence[str | Path],
    *,
    out_path: str | Path = "state/verified_buyers.json",
    dnc_path: str | Path = "data/overnight_drops/national_send_state.json",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Import, suppress, merge, summarize, and atomically persist all packs."""

    if not pack_paths:
        raise ValueError("At least one Markdown pack is required")
    generated_at = now or datetime.now(UTC)
    if generated_at.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    suppressions = load_dnc_suppressions(dnc_path)
    parsed = parse_pack_files(pack_paths)
    merged = merge_records(parsed)
    included: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for record in merged:
        if suppressions.matches(
            emails=record.get("emails", ()),
            phones=record.get("phones", ()),
        ):
            skipped.append(record)
        else:
            included.append(record)
    totals, by_market = build_funnel_summary(included, skipped)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": generated_at.astimezone(UTC).isoformat(),
        "sources": [Path(path).name for path in pack_paths],
        "dnc_loaded": True,
        "totals": totals,
        "by_market": by_market,
        "buyers": included,
    }
    atomic_write_json(out_path, payload)
    return payload


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import buyer/agent/JV Markdown tables into verified_buyers.json."
    )
    parser.add_argument("--packs", nargs="+", required=True, help="Markdown pack paths")
    parser.add_argument(
        "--out",
        default="state/verified_buyers.json",
        help="Destination JSON path (default: state/verified_buyers.json)",
    )
    parser.add_argument(
        "--dnc",
        default="data/overnight_drops/national_send_state.json",
        help="National send-state JSON containing global suppressions",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        payload = import_buyer_liquidity_pack(
            args.packs,
            out_path=args.out,
            dnc_path=args.dnc,
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"import_buyer_liquidity_pack: {exc}", file=sys.stderr)
        return 1
    summary = {"totals": payload["totals"], "by_market": payload["by_market"]}
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


# Friendly aliases for small integration hooks.
import_packs = import_buyer_liquidity_pack
parse_packs = parse_pack_files
write_json_atomic = atomic_write_json


# ---------------------------------------------------------------------------
# Embedded synthetic pytest suite.  All people, companies, addresses, domains,
# telephone numbers, and evidence URLs below are fictional/reserved fixtures.
# ---------------------------------------------------------------------------


def _write_synthetic_packs(directory: Path) -> list[Path]:
    liquidity = directory / "dec2_buyer_liquidity_pack.md"
    liquidity.write_text(
        "# Synthetic buyer liquidity\n\nTable 1: Buyer and agent table\n\n| Market | Contact_or_Company | Role | Target_ZIPs_or_Box | Rehab_Tier_Preference | Verified_Email | Phone | Recent_2026_Flip_or_Evidence_URL |\n|---|---|---|---|---|---|---|---|\n| Cincinnati | [Synthetic Maple LLC](https://company.example) | Cash Buyer | 45202, 45203; 45202-1234 | Light/Medium | Buyer@Example.test | (202) 555-0101 | [County flip](https://evidence.example/flip/1) |\n| Indianapolis | Synthetic Circle Buyer | Cash Buyer | 46204 | Heavy | UNVERIFIED | 317-555-0102 | UNVERIFIED |\n\nTable 2: JV desks\n\n| Market | JV_Desk_or_Company | Role | Target_ZIPs_or_Box | Verified_Email | Phone | Evidence_URL |\n|---|---|---|---|---|---|---|\n| Columbus | Synthetic Buckeye JV | JV Desk | 43215 | jv@example.test | UNVERIFIED | https://evidence.example/jv/1 |"
        + "\n",
        encoding="utf-8",
    )
    wave2 = directory / "dec2_wave2_pack.md"
    wave2.write_text(
        "# Synthetic wave two\n\nTable 1: Enrichment notes\n\n| Market | LLC | Evidence_URL |\n|---|---|---|\n| Cincinnati | Synthetic Maple LLC | https://evidence.example/llc/1 |\n\nTable 2: Additional verified buyers\n\n| Market | Contact_or_Company | Role | Target_ZIPs_or_Box | Verified_Email | Phone | Recent_2026_Flip_or_Evidence_URL |\n|---|---|---|---|---|---|---|\n| Cincinnati | Synthetic Maple, LLC | Buyer | 45204 | buyer@example.test | UNVERIFIED | UNVERIFIED |\n| Indianapolis | Synthetic Phone Only Buyer | Cash Buyer | 46201 | UNVERIFIED | +1 (317) 555-0103 | UNVERIFIED |"
        + "\n",
        encoding="utf-8",
    )
    enrichment = directory / "dec2_buyer_enrichment_jv_pack.md"
    enrichment.write_text(
        "# Synthetic enrichment\n\nLLC enrichment\n\n| Market | LLC_Name | Role | Target_ZIPs | Verified_Email | Phone | Rehab_Tier | Evidence_URL |\n|---|---|---|---|---|---|---|---|\n| Cincinnati | Synthetic Maple LLC | Cash Buyer | 45205 | UNVERIFIED | UNVERIFIED | Medium | https://evidence.example/llc/2 |\n| Columbus | Synthetic Needs Enrichment LLC | Cash Buyer | 43201 | UNVERIFIED | UNVERIFIED | UNVERIFIED | UNVERIFIED |\n\nJV desks\n\n| Market | JV_Partner | Target_ZIPs | Verified_Email | Phone |\n|---|---|---|---|---|\n| Indianapolis | Synthetic Indy JV | 46202 | indy-jv@example.test | UNVERIFIED |"
        + "\n",
        encoding="utf-8",
    )
    return [liquidity, wave2, enrichment]


def _write_dnc(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_all_pack_formats_merge_and_classify(tmp_path):
    packs = _write_synthetic_packs(tmp_path)
    records = merge_records(parse_pack_files(packs))
    by_company = {record["company"]: record for record in records}

    maple = by_company["Synthetic Maple LLC"]
    assert maple["email"] == "buyer@example.test"
    assert maple["phone"] == "+12025550101"
    assert maple["target_zips"] == ["45202", "45203", "45204", "45205"]
    assert maple["evidence_url"] == "https://evidence.example/flip/1"
    assert maple["channel_status"] == CHANNEL_EMAIL_READY
    assert set(maple["sources"]) == {path.name for path in packs}

    phone_only = by_company["Synthetic Phone Only Buyer"]
    assert phone_only["phone"] == "+13175550103"
    assert phone_only["channel_status"] == CHANNEL_PHONE_ONLY

    needs_enrichment = by_company["Synthetic Needs Enrichment LLC"]
    assert needs_enrichment["channel_status"] == CHANNEL_NEEDS_ENRICHMENT
    assert needs_enrichment["email"] is None
    assert needs_enrichment["phone"] is None

    jv_records = [record for record in records if record["is_jv"]]
    assert {record["company"] for record in jv_records} == {
        "Synthetic Buckeye JV",
        "Synthetic Indy JV",
    }
    assert all(record["email"] for record in jv_records)


def test_unverified_fields_are_removed_not_promoted(tmp_path):
    pack = tmp_path / "dec2_wave2_pack.md"
    pack.write_text(
        "| Market | Contact_or_Company | Role | Target_ZIPs_or_Box | "
        "Verified_Email | Phone | Recent_2026_Flip_or_Evidence_URL |\n"
        "|---|---|---|---|---|---|---|\n"
        "| Cincinnati | Synthetic Placeholder Co | Cash Buyer | UNVERIFIED | "
        "UNVERIFIED | UNVERIFIED | UNVERIFIED |\n",
        encoding="utf-8",
    )
    record = parse_pack(pack)[0]
    assert record.email is None
    assert record.phone is None
    assert record.target_zips == []
    assert record.evidence_url is None
    assert record.role == "Cash Buyer"


def test_dnc_suppression_and_atomic_output(tmp_path):
    packs = _write_synthetic_packs(tmp_path)
    dnc = _write_dnc(
        tmp_path / "national_send_state.json",
        {
            "global_suppressions": [
                "BUYER@example.test",
                {"phone": "+1 (317) 555-0103"},
            ],
            "states": {"ohio": {"suppressions": ["not-global@example.test"]}},
        },
    )
    out = tmp_path / "state" / "verified_buyers.json"
    payload = import_buyer_liquidity_pack(
        packs,
        out_path=out,
        dnc_path=dnc,
        now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
    )
    companies = {record["company"] for record in payload["buyers"]}
    assert "Synthetic Maple LLC" not in companies
    assert "Synthetic Phone Only Buyer" not in companies
    assert "not-global@example.test" not in {record["email"] for record in payload["buyers"]}
    assert payload["totals"]["dnc_skipped"] == 2
    assert payload["by_market"]["Cincinnati"]["dnc_skipped"] == 1
    assert out.is_file()
    assert out.with_name(out.name + ".lock").is_file()
    assert not list(out.parent.glob("*.tmp"))


def test_cli_prints_clean_market_funnel(tmp_path, capsys):
    packs = _write_synthetic_packs(tmp_path)
    dnc = _write_dnc(tmp_path / "national_send_state.json", {"global_suppressions": []})
    out = tmp_path / "verified_buyers.json"
    exit_code = main(
        [
            "--packs",
            *(str(path) for path in packs),
            "--out",
            str(out),
            "--dnc",
            str(dnc),
        ]
    )
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert exit_code == 0
    assert captured.err == ""
    assert summary["totals"]["total"] == 6
    assert summary["totals"]["email_ready"] == 3
    assert summary["totals"]["phone_only"] == 2
    assert summary["totals"]["jv_desks"] == 2
    assert set(summary["by_market"]) == {"Cincinnati", "Indianapolis", "Columbus"}


def test_missing_dnc_fails_closed(tmp_path):
    packs = _write_synthetic_packs(tmp_path)
    try:
        import_buyer_liquidity_pack(
            packs,
            out_path=tmp_path / "verified_buyers.json",
            dnc_path=tmp_path / "missing.json",
        )
    except FileNotFoundError:
        pass
    else:  # pragma: no cover - explicit failure is the safe behavior
        raise AssertionError("A missing authoritative DNC file must stop the import")


if __name__ == "__main__":
    raise SystemExit(main())
