"""v8.2.2 cold buyer texts that carriers read as a person, not a blast (Dec 17: Telnyx 40002 "blocked as spam" three times in 25 sends).

A first text to a buyer who never texted us is short and plain: one GSM segment, at most 155 characters, no dollar figure, no link or domain,
none of the words carriers score as spam ("cash", "discount", "deal", "urgent"), no blank-line paragraphs, and one of six wordings picked by
the phone number (so a batch never repeats one body). The full numbers go out by e-mail and in the second text, after they answer.

    cold_sms(deal, first_name, phone)  -> the text, or "" when there is nothing truthful to say (no area on record: the text is held)
    problems(body)                      -> what makes a body unsafe as a cold text ([] = safe)

Area words come from the deal: `cold_area` (set by `scripts/pin_buyer_price.py --cold-area "North Linden (43211)"`), else the city.
Michigan and Alabama buyer marketing is buy-box only: the city alone, never a ZIP. "Vacant" only when the facts say vacant; "closing <date>"
only on a signed deal with a closing date on record. Never a street, never a price.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from typing import Any

MAX_CHARS = 155
BUY_BOX_ONLY = {"MI", "AL"}

_URL = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|io|co|us|info|biz|ly|me|app)\b", re.I)
_TRIGGER = re.compile(r"\b(?:cash|discount(?:ed|s)?|deals?|urgent(?:ly)?)\b", re.I)
_GREETING = re.compile(r"^\s*(?:hi|hey|hello)\s+([A-Za-z][A-Za-z'-]{0,24})\s*[,!.]", re.I)
_NOT_NAMES = {"there", "team", "all", "partner", "buyer", "agent", "investor", "friend", "sir", "maam", "folks"}

VARIANTS = (
    "Hi {first}, Maharsh here. We have {desc}{when}. Buying rentals in {where} right now?",
    "Hi {first}, it's Maharsh. I have {desc}{when}. Are you still picking up properties in {where}?",
    "Hi {first}, Maharsh here. Quick question: is {where} in your buy box? I have {desc}{when}.",
    "Hi {first}, Maharsh here. Are you buying in {where} this month? I have {desc}{when}.",
    "Hi {first}, it's Maharsh. Got {desc}{when}. Want the details, or is {where} outside your area?",
    "Hi {first}, Maharsh here. Still adding rentals in {where}? I have {desc}{when}.",
)
MINIMAL = "Hi {first}, Maharsh here. Are you buying houses in {where} right now?"


def segments(text: str) -> int:
    from engine import sms_copy
    return sms_copy.segments(text)


def problems(body: str) -> list[str]:
    b = str(body or "")
    out = []
    if "$" in b:
        out.append("dollar figure")
    if _URL.search(b):
        out.append("link or domain")
    if m := _TRIGGER.search(b):
        out.append(f"spam word '{m.group(0).lower()}'")
    if "\n\n" in b:
        out.append("multi-paragraph")
    if "\u2014" in b or "\u2013" in b:
        out.append("dash")
    if len(b) > MAX_CHARS:
        out.append(f"{len(b)} characters (max {MAX_CHARS})")
    elif segments(b) > 1:
        out.append("more than one segment")
    return out


def first_name(body: str = "", name: str = "") -> str:
    """The greeting's first name ("Hi Pat," -> "Pat"), else the first word of a person's name; "" for "there" / a role / a company."""
    if m := _GREETING.match(str(body or "")):
        cand = m.group(1)
    else:
        cand = str(name or "").strip().split(" ")[0] if name else ""
    cand = re.sub(r"[^A-Za-z'-]", "", cand)
    if not cand or cand.lower() in _NOT_NAMES or len(cand) < 2 or cand.isupper() and len(cand) > 3:
        return ""
    return cand[:1].upper() + cand[1:]


def _vacant(deal: dict[str, Any]) -> bool:
    facts = deal.get("facts") or {}
    words = " ".join(str(v) for v in (deal.get("occupancy"), facts.get("occupancy"), deal.get("possession"), facts.get("possession")) if v)
    return bool(deal.get("vacant") is True or facts.get("vacant") is True or re.search(r"\bvacant\b", words, re.I)) and \
        not re.search(r"\b(?:tenant|occupied|leased)\b", words, re.I)


def _beds(deal: dict[str, Any]) -> str:
    facts = deal.get("facts") or {}
    v = deal.get("beds") or facts.get("beds") or facts.get("unit_beds")
    try:
        n = int(float(str(v)))
    except (TypeError, ValueError):
        return ""
    return str(n) if 0 < n < 10 else ""


def _closing(deal: dict[str, Any]) -> str:
    from engine import send_lockdown
    if not send_lockdown.signed_deal(deal):
        return ""
    raw = (deal.get("contract_urgency") or {}).get("closing_date") or deal.get("closing_date") or (deal.get("facts") or {}).get("closing_date")
    try:
        d = raw if isinstance(raw, date) else datetime.fromisoformat(str(raw)[:10]).date()
    except (TypeError, ValueError):
        return ""
    return f" closing {d:%b} {d.day}"


def _area(deal: dict[str, Any]) -> tuple[str, str]:
    """(area words for the description, short place for the question)."""
    state = str(deal.get("state") or "").upper()
    city = re.sub(r"[^A-Za-z .'-]", "", str(deal.get("city") or deal.get("market") or "")).strip()
    area = str(deal.get("cold_area") or "").strip()
    if state in BUY_BOX_ONLY or not area:
        area = city
    area = re.sub(r"\s+", " ", area)
    short = re.sub(r"\s*\(\d{5}\)", "", area).strip() or city
    if state in BUY_BOX_ONLY:
        short = city
    return area, short


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace(" .", ".").strip()


def cold_sms(deal: dict[str, Any], first: str, phone: str, *, offset: int = 0) -> str:
    area, where = _area(deal or {})
    if not where:
        return ""
    who = first or "there"
    kind = str((deal or {}).get("cold_kind") or "").strip() or "house"
    kind = re.sub(r"[^A-Za-z0-9 -]", "", kind)[:20] or "house"
    beds = _beds(deal or {})
    vac = "vacant " if _vacant(deal or {}) else ""
    size = f"{beds}-bed " if beds else ""
    def an(words: str) -> str:
        return ("an " if words[:1].lower() in "aeiou8" else "a ") + words
    descs = [an(f"{vac}{size}{kind} in {area}"), an(f"{vac}{size}{kind}"), an(kind)]
    whens = [_closing(deal or {}), ""]
    idx = (int(hashlib.sha256(str(phone or "").encode()).hexdigest(), 16) + offset) % len(VARIANTS)
    for tmpl in (VARIANTS[idx], *VARIANTS):
        for desc in descs:
            for when in whens:
                text = _clean(tmpl.format(first=who, desc=desc, when=when, where=where))
                if not problems(text):
                    return text
    text = _clean(MINIMAL.format(first=who, where=where))
    return "" if problems(text) else text
