"""v8.1 item 3: cross-deal buyer routing and the one-pitch-per-(buyer, property) lock.

Dec 16: an active Columbus buyer passed on one deal and was never shown the contracted Columbus deal, while another buyer got the same
property pitched twice from two buyer rows (one LLC under two spellings). Three rules:

* `cross_pitch(contact, buyer, metro, now, exclude=deal)`: when an active buyer replies ("buying in Columbus", "send everything") or passes
  on a deal that is not under contract, every UNDER_CONTRACT / ASSIGNED deal in that buyer's metro is staged for them through the contract
  blast's own staging (`contract_blast.stage_for`): the same copy checks, the "Confirmed" gate, no street before it, buy-box fit, stop list.
  Never a deal they passed on or were withdrawn from, never one they were already pitched, never a listing agent.
* `buyer_key(row)`: one identity per buyer: the normalized company name ("Sample Home Buyers, LLC" == "sample homebuyers llc"), else the
  e-mail (Gmail dots / +tags folded), else the 10-digit phone. `dedupe(rows)` merges registry rows that share a key or a phone / e-mail.
* `already_pitched(deal, row)`: a deal's actions already hold a live or sent pitch to ANY contact of that buyer identity (`send_lock`): a
  second staging for the same (buyer, property) is refused in `deal_ledger.enqueue`.
Sends nothing itself: desk_dispatch and the SMS worker send under every gate.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Iterable

LOGGER = logging.getLogger(__name__)
ENABLED = True              # tests written before v8.1 pin it off (tests/conftest.py `_pre_v81_defaults`)
SEND_LOCK = True
PITCH_KINDS = {"pitch", "metro_pitch"}
LIVE = {"pending", "reserved", "sent", "unknown", "held", "routed_sms", "accepted", "delivered", "sending", "queued"}
_SUFFIX = re.compile(r"\b(?:l\.?l\.?c|inc|corp(?:oration)?|co|company|ltd|lp|llp|pllc|group|holdings?|the)\b")
INTEREST = re.compile(r"(?i)\b(?:buying in|i(?:'m| am) buying|we(?:'re| are) buying|send (?:me )?(?:everything|all|anything|more|whatever)|"
                      r"what else (?:do you )?have|anything else|other deals?|any(?:thing)? (?:else )?in|looking (?:for|in)|keep me (?:posted|in mind)|"
                      r"interested in (?:anything|more|other))\b")


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())[-10:]


def _email(value: Any) -> str:
    e = str(value or "").strip().lower()
    if "@" not in e:
        return ""
    local, _, domain = e.partition("@")
    local = local.split("+", 1)[0]
    if domain in {"gmail.com", "googlemail.com"}:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def company_key(name: Any) -> str:
    n = re.sub(r"[^a-z0-9 ]+", " ", str(name or "").lower().replace(".", ""))
    n = _SUFFIX.sub(" ", n)
    return re.sub(r"\s+", "", n)


def contacts(row: dict[str, Any]) -> set[str]:
    out = {_email(row.get("email")), _digits(row.get("phone")), _email(row.get("id")), _digits(row.get("contact")), _email(row.get("contact"))}
    for extra in row.get("emails") or ():
        out.add(_email(extra))
    for extra in row.get("phones") or ():
        out.add(_digits(extra))
    return {c for c in out if c and (len(c) == 10 or "@" in c)}


_BUSINESS = re.compile(r"(?i)\b(?:llc|inc|corp|homes?|properties|property|investments?|capital|buyers?|restoration|realty|group|holdings?|"
                       r"partners|ventures?|management|enterprises?|solutions)\b")


def buyer_key(row: dict[str, Any]) -> str:
    """co:<company> for a business, else em:<e-mail> / ph:<phone>."""
    for field in ("company", "entity", "llc", "name"):
        value = row.get(field)
        if field == "name" and not _BUSINESS.search(str(value or "").replace(".", "")):
            continue
        if len(key := company_key(value)) >= 6:
            return "co:" + key
    for c in sorted(contacts(row)):
        return ("em:" if "@" in c else "ph:") + c
    return ""


def dedupe(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Registry rows merged by identity: same company key, or any shared e-mail / phone. The first row wins each field; contacts union."""
    groups: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        keys = {buyer_key(row)} | contacts(row)
        keys.discard("")
        hit = next((index[k] for k in keys if k in index), None)
        if hit is None:
            groups.append({**row, "emails": sorted({c for c in contacts(row) if "@" in c}),
                           "phones": sorted({c for c in contacts(row) if "@" not in c})})
            hit = len(groups) - 1
        else:
            merged = groups[hit]
            for k, v in row.items():
                if merged.get(k) in (None, "", [], {}) and v not in (None, "", [], {}):
                    merged[k] = v
            merged["emails"] = sorted(set(merged["emails"]) | {c for c in contacts(row) if "@" in c})
            merged["phones"] = sorted(set(merged["phones"]) | {c for c in contacts(row) if "@" not in c})
            merged["merged_rows"] = int(merged.get("merged_rows") or 1) + 1
            for flag in ("suppressed", "do_not_contact", "withdrawn", "signed_deals_only"):   # a stop on any row stops the identity
                if row.get(flag):
                    merged[flag] = row[flag]
        for k in keys | {buyer_key(groups[hit])}:
            if k:
                index[k] = hit
    return groups


def _identity(deal: dict[str, Any], contact: str) -> set[str]:
    """Every contact the deal's buyer rows tie to `contact` (one person / company under several rows)."""
    c = _email(contact) or _digits(contact)
    out = {c} - {""}
    rows = [r for r in (deal.get("buyers") or {}).values() if isinstance(r, dict)]
    for _ in range(2):
        for r in rows:
            cs = contacts(r)
            if cs & out or (buyer_key(r) and any(buyer_key(o) == buyer_key(r) for o in rows if contacts(o) & out)):
                out |= cs
    return out


def already_pitched(deal: dict[str, Any], contact: str, *, kinds: set[str] = PITCH_KINDS) -> bool:
    """`send_lock`: the deal already holds a live or sent pitch to this buyer identity (any of its e-mails / phones)."""
    if not (ENABLED and SEND_LOCK):
        return False
    email_channel = "@" in str(contact)
    ids = {c for c in _identity(deal, contact) if ("@" in c) == email_channel}   # per channel: the 24-hour text follow-up still goes
    if not ids:
        return False
    for a in (deal.get("actions") or {}).values():
        if a.get("kind") in kinds and a.get("status") in LIVE:
            to = str(a.get("to") or "")
            if (_email(to) or _digits(to)) in ids:
                return True
    return False


def passed(deal: dict[str, Any], contact: str) -> bool:
    for c in _identity(deal, contact):
        for key, row in (deal.get("buyers") or {}).items():
            if isinstance(row, dict) and (_email(key) or _digits(key)) == c and (row.get("passed") or row.get("withdrawn")):
                return True
    return False


def _metro(deal: dict[str, Any]) -> str:
    try:
        from engine import buyer_targets
        label = buyer_targets.market_label(deal.get("zip"), deal.get("city"), deal.get("state"))
    except Exception:                                                # noqa: BLE001
        label = ""
    return (label or str(deal.get("market") or deal.get("city") or "")).split(",")[0].strip().lower()


def contract_deals_in(metro: str, deals: dict[str, Any]) -> list[str]:
    from engine import contract_blast
    m = str(metro or "").split(",")[0].strip().lower()
    return [k for k, d in deals.items() if m and contract_blast.contract_deal(d) and _metro(d) == m]


def cross_pitch(contact: str, buyer: dict[str, Any] | None, metro: str, now: datetime, *, exclude: str = "",
                reason: str = "buyer_reply") -> list[str]:
    """Stage the metro's contracted deals for an active buyer (never one they passed on). -> deal ids staged."""
    if not ENABLED or not contact:
        return []
    from engine import contract_blast, deal_ledger
    deals = deal_ledger.doc()["deals"]
    staged: list[str] = []
    for key in contract_deals_in(metro, deals):
        if key == exclude:
            continue
        deal = deals[key]
        if passed(deal, contact) or already_pitched(deal, contact):
            continue
        cand = {**(buyer or {}), "id": _email(contact) or _digits(contact)}
        if "@" in contact:
            cand["email"] = _email(contact)
        elif not cand.get("phone"):
            cand["phone"] = _digits(contact)
        try:
            counts = contract_blast.stage_for(key, [(1000, cand)], now)
        except Exception as exc:                                     # noqa: BLE001 - one deal never stops the others
            LOGGER.info("cross-pitch on %s failed (%s)", key, type(exc).__name__)
            continue
        if counts.get("email_staged") or counts.get("sms_staged"):
            staged.append(key)
            with __import__("engine.desk_state", fromlist=["edit"]).edit(deal_ledger.path(), {"deals": {}}) as doc:
                row = doc["deals"].get(key)
                if row is not None:
                    row.setdefault("cross_pitches", {})[cand["id"]] = {"at": now.isoformat(), "reason": reason}
    return staged


def on_buyer_reply(contact: str, buyer: dict[str, Any] | None, text: str, deal: dict[str, Any] | None, now: datetime) -> list[str]:
    """A buyer reply that shows they're active in a metro ("buying in Columbus", "send everything") routes the metro's contracted deals."""
    if not ENABLED or not INTEREST.search(text or ""):
        return []
    metro = ""
    if m := re.search(r"(?i)\bbuying in ([a-z .]+?)(?:[,.!?]|\s+(?:and|but|right|now|too)\b|$)", text or ""):
        metro = m[1]
    metro = metro or (_metro(deal) if deal else "") or str((buyer or {}).get("market") or "")
    return cross_pitch(contact, buyer, metro, now, exclude=str((deal or {}).get("id") or ""), reason="buyer_active")
