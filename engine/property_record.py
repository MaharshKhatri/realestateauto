"""One approved property record per deal: private numbers kept apart from what a buyer may read (v8.2.11, 2026-12-18).

A buyer heard that a Hamilton house was "Vacant". The word came from a message that only mentioned it, so no one ever verified
it. This module is the single place buyer copy reads property facts from:

- every fact carries a source and a verified flag; an unverified fact is never rendered to a buyer;
- private fields (our contract price, the seller's floor, our ceiling, buyer max, fee, spread, EMD, the inspection deadline,
  seller / agent contacts, lockbox codes) never appear in the buyer view;
- dates that have passed (a walkthrough window, the closing cutoff, an offers deadline) drop out;
- `leaks(text, deal)` names any private number, deadline or contact that a draft would reveal;
- `stale_price(text, deal)` names a buyer-price figure that is not today's buyer price.

Records live under the desk state folder ("property_records/<hash>.json"). The operator's own entries are the approved ones;
nothing here sends anything.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from pathlib import Path

VERIFIED_OCCUPANCY_ONLY = True
OCCUPANCY_VALUES = ("vacant", "occupied", "tenant-occupied", "owner-occupied")

PRIVATE_FIELDS = frozenset({
    "contract_price", "accepted_price", "seller_floor", "price_floor", "ceiling", "operator_ceiling", "operator_max_offer",
    "buyer_max", "cash_buyer_max", "fee", "assignment_fee", "spread", "emd", "earnest_money", "inspection_end",
    "inspection_deadline", "seller_name", "seller_phone", "seller_email", "agent_name", "agent_phone", "agent_email",
    "listing_agent", "title_contact", "lockbox_code", "supra_code",
})
BUYER_FIELDS = ("city", "state", "beds", "baths", "sqft", "year_built", "occupancy", "condition", "disclosures", "arv_estimate",
                "hud_rent", "buyer_price", "closing_cutoff", "offers_deadline", "walkthrough_window", "street")
DATE_FIELDS = ("closing_cutoff", "offers_deadline", "walkthrough_window")
UNLOCK_STAGES = {"UNDER_CONTRACT", "ASSIGNED"}

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k|K)?\b")


def _amount(value) -> float:
    try:
        return float(str(value).replace("$", "").replace(",", "").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def money_figures(text: str) -> list[int]:
    out = []
    for m in _MONEY.finditer(str(text or "")):
        v = _amount(m.group(1)) * (1000 if m.group(2) else 1)
        if v >= 1000:
            out.append(int(round(v)))
    return out


def directory() -> Path:
    from engine import desk_state
    return desk_state.directory() / "property_records"


def _path(property_id: str) -> Path:
    return directory() / (hashlib.sha256(str(property_id).encode()).hexdigest()[:16] + ".json")


def load(property_id: str) -> dict:
    from engine import desk_state
    return desk_state.read(_path(property_id), {}) or {}


def set_fact(property_id: str, name: str, value, *, source: str, verified: bool, now: datetime) -> dict:
    """Record one fact. A private field may be stored (for the desk) but is never placed in the buyer view."""
    if not source:
        raise ValueError("a fact needs its source")
    from engine import desk_state
    with desk_state.edit(_path(property_id), {}) as doc:
        doc.setdefault("property_id", property_id)
        doc.setdefault("facts", {})[name] = {"value": value, "source": source, "verified": bool(verified),
                                            "at": now.isoformat(timespec="seconds")}
        doc["version"] = int(doc.get("version") or 0) + 1
        return dict(doc)


def _verified(record: dict, name: str):
    row = (record.get("facts") or {}).get(name) or {}
    return row.get("value") if row.get("verified") else None


def buyer_occupancy(deal: dict, record: dict | None = None) -> str:
    """Occupancy a buyer may read: the approved record's verified value, else a seller-side statement with its evidence."""
    record = record or {}
    if (value := _verified(record, "occupancy")) is not None:
        value = str(value).lower().replace(" ", "-")
        return value if value in OCCUPANCY_VALUES else ""
    facts = (deal or {}).get("facts") or {}
    value = str(facts.get("occupancy") or "").strip().lower().replace(" ", "-")
    if value == "rented":
        value = "tenant-occupied"
    if value not in OCCUPANCY_VALUES:
        return ""
    if VERIFIED_OCCUPANCY_ONLY and not (facts.get("occupancy_evidence") or (deal or {}).get("occupancy_verified")):
        return ""
    return value


def _day(value) -> date | None:
    text = str(value or "").strip()
    m = re.search(r"\d{4}-\d{2}-\d{2}", text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(0))
    except ValueError:
        return None


def buyer_view(deal: dict, *, now: datetime, record: dict | None = None) -> dict:
    """The buyer-visible fields: verified facts only, no private field, no past date, the street only once unlocked."""
    deal = deal or {}
    record = record or {}
    stored = record.get("facts") or {}
    view: dict = {}
    for name in BUYER_FIELDS:
        if name in PRIVATE_FIELDS:
            continue
        if name == "occupancy":
            value = buyer_occupancy(deal, record)
        elif name in stored:
            value = _verified(record, name)
        else:
            value = deal.get(name)
        if value in (None, "", [], {}):
            continue
        if name in DATE_FIELDS and (d := _day(value)) is not None and d < now.date():
            continue
        if name == "street" and not (deal.get("stage") in UNLOCK_STAGES and deal.get("buyer_unlocked")):
            continue
        view[name] = value
    view["version"] = int(record.get("version") or 0)
    return view


def private_numbers(deal: dict, record: dict | None = None) -> dict[str, int]:
    deal = deal or {}
    facts = deal.get("facts") or {}
    under = deal.get("underwriting") or {}
    out = {}
    for name in sorted(PRIVATE_FIELDS):
        for source in (deal, facts, under, {k: (v or {}).get("value") for k, v in ((record or {}).get("facts") or {}).items()}):
            v = _amount(source.get(name)) if isinstance(source, dict) else 0
            if v >= 1000:
                out[name] = int(round(v))
                break
    buyer_price = _amount(deal.get("buyer_price"))
    return {k: v for k, v in out.items() if v != int(round(buyer_price))}


def leaks(text: str, deal: dict, record: dict | None = None) -> list[str]:
    """Reasons a buyer draft would reveal something private. Empty = nothing found."""
    text = str(text or "")
    found = []
    figures = set(money_figures(text))
    for name, value in private_numbers(deal, record).items():
        if value in figures:
            found.append(f"private_number:{name}")
    for name in ("inspection_end", "inspection_deadline"):
        if (d := _day((deal or {}).get(name))) and (d.isoformat() in text or f"{d.month}/{d.day}" in text):
            found.append(f"private_date:{name}")
    lower = text.lower()
    for name in ("seller_email", "agent_email", "seller_phone", "agent_phone"):
        value = str((deal or {}).get(name) or "").strip().lower()
        digits = re.sub(r"\D", "", value)
        if value and ("@" in value and value in lower or len(digits) >= 10 and digits[-10:] in re.sub(r"\D", "", text)):
            found.append(f"private_contact:{name}")
    return found


def stale_price(text: str, deal: dict) -> list[int]:
    """Figures near today's buyer price (0.5x-1.3x) that are not it: an old price left in a draft."""
    current = int(round(_amount((deal or {}).get("buyer_price"))))
    if current < 1000:
        return []
    return [v for v in money_figures(text) if 0.5 * current <= v <= 1.3 * current and v != current]
