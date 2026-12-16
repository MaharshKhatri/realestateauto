"""Compose short SMS from known listing and buyer facts."""
from __future__ import annotations

import hashlib
import re
import unicodedata

from engine import outreach_policy

GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./"
    "0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM_EXT = set("\f^{}\\[~]|€")
BOILERPLATE = re.compile(r"\[.+?\]|\b(?:automated message|msg\s*(?:&|and)\s*data rates|reply stop)\b", re.I)


def gsm_length(text):
    return sum(1 + (c in GSM_EXT) for c in text) if all(c in GSM_BASIC or c in GSM_EXT for c in text) else None


def segments(text):
    length = gsm_length(text)
    if length is not None:
        return 1 if length <= 160 else (length + 152) // 153
    length = len(text.encode("utf-16-le")) // 2
    return 1 if length <= 70 else (length + 66) // 67


def compact(value):
    cleaned = outreach_policy.clean(value)
    return " ".join(unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode().split())


def first_name(row):
    from engine import human_copy
    name = compact(row.get("first_name") or row.get("agent_name") or row.get("name"))
    token = name.split()[0].rstrip(",.") if name else ""
    if len(token) <= 1 or token.lower() in human_copy.JUNK_GREETING_TOKENS:
        return ""
    return token.title() if token.isupper() else token


def buyer_market(row):
    raw_zips = row.get("allowed_zips") or row.get("zips") or re.findall(r"\b\d{5}\b", str(row.get("box") or ""))
    if isinstance(raw_zips, str):
        raw_zips = re.findall(r"\b\d{5}\b", raw_zips)
    zips = list(dict.fromkeys(str(z).strip() for z in (raw_zips or ()) if str(z).strip()))
    market = compact(row.get("market") or row.get("city")).split(",")[0]
    if not market and not zips:
        return ""
    return " ".join(filter(None, (market, "/".join(zips[:2]))))


def listing_hooks(row):
    description = str(row.get("description") or "").casefold()
    occupancy = str((row.get("facts") or {}).get("occupancy") or "").casefold()
    if occupancy == "vacant" or re.search(r"\bvacant\b", description) and not re.search(r"\b(?:not vacant|will be vacant|vacant at closing)\b", description):
        return ("Is it still vacant?", "Still vacant?", "Is it open to walk while vacant?")
    if row.get("price_cut") or row.get("price_drop"):
        return ("Saw the price drop. Any room for a cash offer?", "Did the new price bring any offers?", "Any flexibility after the price drop?")
    if str(row.get("dom") or "").isdigit() and int(row["dom"]) >= 30:
        days = int(row["dom"])
        return (f"At {days} days listed, is the seller open to cash?", f"Saw it's been listed {days} days. Still available?", f"After {days} days listed, any room on price?")
    if re.search(r"\bduplex\b", description):
        return ("Is either side of the duplex vacant?", "How's the duplex occupied?", "Is the seller open to cash for the duplex?")
    if re.search(r"\b(?:as[- ]is|fixer|needs work|needs rehab)\b", description):
        return ("Could an as-is cash offer work?", "Any room for cash as-is?", "What's the main work it needs?")
    return ()


_SUFFIXES = {"avenue": "Ave", "ave": "Ave", "street": "St", "st": "St", "road": "Rd", "rd": "Rd",
             "drive": "Dr", "dr": "Dr", "lane": "Ln", "ln": "Ln", "boulevard": "Blvd", "blvd": "Blvd",
             "court": "Ct", "ct": "Ct", "place": "Pl", "pl": "Pl", "way": "Way", "terrace": "Ter", "ter": "Ter"}
_DIRECTIONS = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west"}


def street(value):
    tokens = compact(value).split(",", 1)[0].split()
    for i, token in enumerate(tokens[1:], 1):
        suffix = _SUFFIXES.get(token.lower().rstrip("."))
        if not suffix:
            continue
        tail = tokens[i + 1:]
        direction = tail.pop(0) if tail and tail[0].lower().rstrip(".") in _DIRECTIONS else ""
        name = [x.casefold().rstrip(".") for x in tokens[1:i]]
        repeated = len(tail) > len(name) and [x.casefold().rstrip(".") for x in tail[:len(name)]] == name
        if repeated and _SUFFIXES.get(tail[len(name)].lower().rstrip(".")) == suffix:
            tail = tail[len(name) + 1:]
        while tail and _SUFFIXES.get(tail[0].lower().rstrip(".")) == suffix:
            tail.pop(0)
        if direction and tail and tail[0].casefold() == direction.casefold():
            tail.pop(0)
        return " ".join([*tokens[:i], suffix, *([direction] if direction else []), *tail])
    return " ".join(tokens)


def compose(row, *, bump=False, limit=154):
    name = first_name(row) or compact(row.get("company"))
    buyer = row.get("kind") in {"buyer", "partner"}
    target = buyer_market(row) if buyer else street(row.get("street"))
    if not target or not name:
        return ""
    forms = []
    if bump:
        questions = ("Still open to seeing a deal there?", "Want me to send anything there?") if buyer else ("Still available?", "Is the seller still open to cash?", "Any update on it?")
        forms = [f"{name}, quick follow-up on {target}. {q}" for q in questions]
    elif buyer:
        box = compact(row.get("box"))
        asset = next((word for word in ("duplexes", "rentals", "fixers", "multifamily", "single-family") if word in box.lower()), "")
        buy_box = f"{asset} in {target}" if asset else target
        forms = [
            f"Hey {name}, are you still buying {buy_box}? Want me to text you specs when I have a fit?",
            f"{name}, I saw you buy in {target}. Want a heads-up when a deal fits?",
            f"Hi {name}, checking your buy box for {target}. Okay if I text you a deal that fits?",
        ]
    else:
        market = compact(row.get("city") or row.get("market")).split(",")[0] or compact(row.get("zip"))
        if not market:
            return ""
        hooks = listing_hooks(row)
        short = hooks or ("Is it still available?", "Is the seller open to cash?", "Could a quick cash close work?")
        for q in short:
            forms.extend((f"Hey {name}, Maharsh here. Looking at {target} in {market}. {q}",
                          f"Hi {name}, Maharsh here about {target}, {market}. {q}",
                          f"{name}, question on {target} in {market}. {q} - Maharsh"))
    seed = str(row.get("phone") or row.get("phone10") or "") + "|" + target
    rotation = (int.from_bytes(hashlib.sha256(seed.encode()).digest()[:4], "big") + int(row.get("copy_variant") or 0)) % len(forms)
    for body in forms[rotation:] + forms[:rotation]:
        length = gsm_length(body)
        if length is not None and length <= limit and not BOILERPLATE.search(body) and not outreach_policy.copy_error(body):
            return body
    return ""
