"""Verified-facts-only copy for a deal whose marketing must say nothing the record can't back (v8.2.14).

Operator directive 2026-12-18: "Remove unsupported ARV, rehab, occupancy, rental income, yield, Section 8, bedroom, access and deposit
assumptions from future generation." v8.2.16 adds first-come-first-served wording (never authorized). A deal is guarded when its ledger row says `verified_copy_only` (set on the VM), when its figures were
flagged unverified (v8.2.13), or when it has a locked canonical spec. Every automated e-mail (`send_lockdown.smtp_block`), text
(`SMSGateway.send_sms`) and buyer pitch (`desk_dispatch`) that names a guarded deal is checked here and refused when it still carries one of
those claims. Approved copy comes from the deal itself: its buyer price and its own `verified_lines`. The operator's own sends are not
checked (he answers for what he types). VERIFIED_COPY=off turns the check off.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

ENABLED = str(os.environ.get("VERIFIED_COPY", "on")).strip().lower() not in {"0", "off", "false", "no"}

BANNED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("arv", re.compile(r"\bARV\b|\bafter[- ]repair", re.I)),
    ("rehab", re.compile(r"\b(?:rehab|cosmetic|light[- ]prep|turn[- ]?key|move[- ]in[- ]ready)\b|"
                         r"\$\s?\d[\d,.]*\s*[kK]?\s*(?:-\s*\$?\s?\d[\d,.]*\s*[kK]?\s*)?(?:in |of )?(?:rehab|repairs?|prep|work)\b", re.I)),
    ("occupancy", re.compile(r"\b(?:vacant|occupied|occupancy|tenants?|tenanted|leased|squatters?)\b", re.I)),
    ("rent", re.compile(r"\b(?:rents?|rental|rented)\b|\bper month\b|/\s?mo\b|\bmonthly income\b", re.I)),
    ("yield", re.compile(r"\b(?:yield|cap rate|cash[- ]?flow(?:s|ing)?|ROI)\b|\breturn on\b", re.I)),
    ("section8", re.compile(r"\bsection\s*8\b|\bHUD\b|\bSAFMR\b|\bFMR\b|\bvouchers?\b", re.I)),
    ("bedrooms", re.compile(r"\b\d+\s*(?:bed(?:room)?s?|br|bd|bath(?:room)?s?|ba)\b|\b(?:bed|bath)rooms?\b|\bsq\.?\s?ft\b|\bsquare (?:feet|foot)\b",
                            re.I)),
    ("access", re.compile(r"\block ?box\b|\bsupra\b|\bself[- ]show|\b(?:walk|see|show|access)\w*\s+(?:it\s+)?any ?time\b|\bopen access\b", re.I)),
    ("deposit", re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s*[kK]?\s*(?:refundable\s+)?(?:deposit|EMD|earnest)\b|"
                           r"\b(?:deposit|EMD|earnest money)\s*(?:of|is|:)?\s*\$\s?\d", re.I)),
    # v8.2.16: no first-come-first-served commitment ("the first signed assignment takes it", "first buyer ... wins", "whoever signs first")
    ("first_come", re.compile(r"\bfirst[- ]come\b|\bfirst (?:signed )?assignment\b|"
                              r"\bfirst (?:buyer|one|person|investor|cash buyer)\b[^.\n]{0,80}\b(?:takes|wins|gets|locks|secures)\b|"
                              r"\bwhoever\b[^.\n]{0,60}\bfirst\b|\b(?:takes|wins|gets|locks) it\b[^.\n]{0,30}\bfirst\b", re.I)),
)

DEFAULT_LINES = ("Sold as-is.", "Buyers verify every fact independently before committing.", "Showings by confirmed appointment only.")
_CACHE: dict[str, Any] = {"at": 0.0, "deals": []}


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def guarded(deal: Any) -> bool:
    if not ENABLED or not isinstance(deal, dict):
        return False
    from engine import deal_ledger
    if deal_ledger.verified_copy_only(deal) or deal_ledger.figures_unverified(deal):
        return True
    return bool(deal_ledger.VERIFIED_FACTS_OUT and deal_ledger.canonical_lock_spec(deal.get("street"), deal.get("state")))


def problems(body: Any, deal: Any = None) -> list[str]:
    """The unsupported-claim codes in this text ([] when clean). With a deal, only a guarded deal is checked."""
    if not ENABLED or (deal is not None and not guarded(deal)):
        return []
    text = str(body or "")
    out = [code for code, rx in BANNED if rx.search(text)]
    if deal is not None and price_problem(text, deal):
        out.append("price")
    return out


_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*([kKmM])?\b")
_RANGE = re.compile(r"\$\s?\d[\d,.]*\s*[kKmM]?\s*(?:-|to|–)\s*\$?\s?\d", re.I)


def _dollars(text: str) -> list[int]:
    out = []
    for num, unit in _MONEY.findall(text):
        try:
            value = float(num.replace(",", ""))
        except ValueError:
            continue
        value *= {"k": 1_000, "m": 1_000_000}.get(unit.lower(), 1) if unit else 1
        out.append(int(round(value)))
    return out


def price_problem(text: Any, deal: dict[str, Any]) -> bool:
    """A guarded deal states one buyer price: a range, or any other dollar figure (an old band, a comp, a fee), is unsupported."""
    from engine import deal_ledger
    price = deal_ledger.pinned_buyer_price(deal) or int(deal_ledger._amount(deal.get("buyer_price")))
    text = str(text or "")
    if price <= 0 or not _MONEY.search(text):
        return False
    if _RANGE.search(text):
        return True
    return any(amount != price for amount in _dollars(text))


def _street_hit(text_norm: str, street: Any) -> bool:
    words = _norm(street).split()
    if len(words) < 2 or not words[0].isdigit():
        return False
    return f" {words[0]} {words[1]}" in f" {text_norm}"


def names_deal(text: Any, deal: dict[str, Any]) -> bool:
    """The text is about this deal: its street (house number + street name), or its buyer price beside its ZIP or city."""
    norm = _norm(text)
    if _street_hit(norm, deal.get("street")):
        return True
    from engine import deal_ledger
    price = deal_ledger.pinned_buyer_price(deal) or int(deal_ledger._amount(deal.get("buyer_price")))
    if price <= 0 or not (f"{price:,}" in str(text) or f" {price} " in f" {norm} "):
        return False
    zip_code, city = _norm(deal.get("zip")), _norm(deal.get("city"))
    return bool((zip_code and f" {zip_code} " in f" {norm} ") or (city and f" {city} " in f" {norm} "))


def guarded_deals(*, max_age: float = 60.0) -> list[dict[str, Any]]:
    now = time.monotonic()
    if now - _CACHE["at"] < max_age:
        return _CACHE["deals"]
    from engine import deal_ledger
    rows = (deal_ledger.doc().get("deals") or {}).values()
    _CACHE.update(at=now, deals=[dict(d) for d in rows if isinstance(d, dict) and guarded(d)])
    return _CACHE["deals"]


def reset_cache() -> None:
    _CACHE.update(at=0.0, deals=[])


def text_block(text: Any, *, deal: dict[str, Any] | None = None) -> str:
    """Why an automated message with this text may not go ("" = it may). Only text naming a guarded deal is checked."""
    from engine.deal_controls import text_hold
    if reason := text_hold(str(text or ""), deal=deal):
        return reason
    if not ENABLED or not str(text or "").strip():
        return ""
    try:
        deals = guarded_deals()
    except Exception as exc:                                                       # noqa: BLE001 - a broken ledger can't name a deal
        return f"deal ledger unreadable ({type(exc).__name__}): verified-copy check refuses (fail closed)" if _canonical_hit(text) else ""
    for deal in deals:
        if names_deal(text, deal) and (codes := problems(text, deal)):
            return f"verified-facts-only deal: unsupported claim(s) {', '.join(codes)}: not sent"
    return ""


def _canonical_hit(text: Any) -> bool:
    """Without the ledger, the text still names a locked-spec street."""
    from engine import deal_ledger
    words = _norm(text).split()
    for i in range(len(words) - 1):
        if words[i].isdigit() and deal_ledger.canonical_lock_spec(f"{words[i]} {words[i + 1]}"):
            return True
    return False


def marketing_lines(deal: dict[str, Any]) -> list[str]:
    """The only facts buyer copy may state for a guarded deal: the buyer price and the deal's own `verified_lines`."""
    from engine import deal_ledger
    lines: list[str] = []
    price = deal_ledger.pinned_buyer_price(deal) or int(deal_ledger._amount(deal.get("buyer_price")))
    if price > 0:
        lines.append(f"${price:,} total cash, as-is.")
    own = deal.get("verified_lines") or []
    if isinstance(own, str):
        own = [own]
    own = [str(x).strip() for x in own if str(x or "").strip() and not problems(x)]
    lines.extend(own or DEFAULT_LINES)
    return lines
