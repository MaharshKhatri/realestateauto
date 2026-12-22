"""Structured buy boxes for reverse wholesaling (v7.1, 2026-12-11).

A buy box is what one cash buyer buys: where (metros, ZIPs), what (product, beds, baths), how bad (condition), for how much (a price band
or a share of ARV), tenant OK, how fast they close, proof of funds, funding and exit. Reverse wholesaling starts here: a LOCKED box (the
buyer stated or confirmed it in their own words recently, and it names a place, a price and a product) is a buyer lined up before we look
for the house (engine/reverse_wholesale.py).

Storage: state/buy_boxes.json ({"boxes": {buyer_id: box}}), written under its own lock, atomically, mode 600. buyer_id = the lower-case
e-mail, else the 10-digit phone (engine.buyer_shortlist.buyer_id). Each field remembers where it came from (`sources`), and a weaker source
never overwrites a stronger one: the buyer's own words (buyer) > the operator (operator) > recorded deeds (deed) > research (research:
Duet, scouts, AI). Only buyer / operator fields count toward a lock.

parse(text) is deterministic (no model, no API spend). It reads a reply such as "We buy in 43211 43219 and Linden, SFH and duplexes, 3+ bed,
under $120k or 65% of ARV, heavy rehab fine, tenants OK, close in 10 days cash, POF attached".

Nothing here sends anything. sync_registry() copies the structured fields onto the buyer registry (state/verified_buyers.json) so the
existing matcher, shortlist and metro blast use them: `zips` (soft), `price_min` / `max_price`, `beds_min`, `tenant_ok`, `close_days`, and a
plain `box` line. It never writes `allowed_zips` (a hard filter) unless the buyer said ONLY those ZIPs.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import desk_state

SOURCE_RANK = {"buyer": 4, "operator": 3, "deed": 2, "research": 1}
STATED_SOURCES = {"buyer", "operator"}
LOCK_DAYS = 60                 # a box the buyer stated / confirmed within this many days can be locked
STALE_DAYS = 45                # older than this: the cadence asks them to re-confirm
FIELDS = ("metros", "zips", "only_zips", "excluded_zips", "excluded_metros", "min_year_built",
          "price_min", "price_max", "max_pct_arv", "beds_min", "baths_min", "products", "units_max",
          "condition", "exclusions", "tenant_ok", "close_days", "pof", "funding", "exit", "monthly_capacity")
REQUIRED = ("location", "price", "product", "condition")
QUESTION_ORDER = ("location", "price", "product", "condition", "tenant_ok", "close_days", "beds_min", "pof")

_ZIP = re.compile(r"(?<![\d$.,])\b(\d{5})\b(?!\d|,\d|\s*[kK]\b|\.\d)")
_MONEY = r"\$?\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kKmM]\b)?"
_RANGE = re.compile(_MONEY + r"\s*(?:-|–|—|to|and)\s*" + _MONEY)
_CAP = re.compile(r"\b(?:under|below|up to|upto|max(?:imum)?|no more than|less than|at most|budget(?: of| is)?|cap(?: of| is)?|<)\s*(?:of\s+)?"
                  + _MONEY, re.I)
_FLOOR = re.compile(r"\b(?:over|above|at least|min(?:imum)?|from|starting at|>)\s*" + _MONEY, re.I)
_PCT_ARV = re.compile(r"(\d{2})(?:\s*(?:-|–|to)\s*(\d{2}))?\s*%\s*(?:of\s+)?(?:the\s+)?(?:arv|after[- ]repair)", re.I)
_BEDS = re.compile(r"(\d)\s*\+?\s*(?:bed(?:room)?s?|bd|br)\b|(?:min(?:imum)?|at least)\s*(\d)\s*(?:bed|bd|br)", re.I)
_BATHS = re.compile(r"(\d(?:\.5)?)\s*\+?\s*(?:bath(?:room)?s?|ba)\b", re.I)
_CLOSE = re.compile(r"\bclose\w*\s+(?:in|within|inside(?: of)?)?\s*(?:as (?:fast|quick(?:ly)?) as\s*)?(\d{1,2})(?:\s*(?:-|–|to)\s*(\d{1,2}))?"
                    r"\s*(day|week)s?", re.I)
_CAPACITY = re.compile(r"(\d{1,2})(?:\s*(?:-|–|to)\s*(\d{1,2}))?\s*(?:deals|houses|homes|properties|doors)?\s*(?:a|per|/)\s*month", re.I)
_UNITS_MAX = re.compile(r"\bup to\s*(\d)\s*units?\b|\b([2-4])\s*-\s*([2-4])\s*units?\b", re.I)
_TENANT_OK = re.compile(r"\b(?:tenants?|occupied|tenant[- ]occupied|section 8|leased)\b[^.;\n]{0,25}\b(?:ok|okay|fine|good|welcome|preferred|"
                        r"no problem|accepted|great)\b|\b(?:will|can|do|happy to) (?:buy|take) (?:it )?(?:with )?(?:tenants?|occupied)"
                        r"|\b(?:ok|okay|fine) with (?:tenants?|occupied)", re.I)
_TENANT_NO = re.compile(r"\bvacant only\b|\bno tenants?\b|\bmust be vacant\b|\b(?:won'?t|will not|don'?t|do not) (?:buy|take) (?:tenant|occupied)"
                        r"|\bnot? (?:tenant[- ])?occupied\b", re.I)
_ONLY_ZIPS = re.compile(r"\bonly\b[^.\n]{0,20}\b\d{5}\b|\b\d{5}\b[^.\n]{0,40}\bonly\b", re.I)
_PRODUCT = {
    "sfh": re.compile(r"\b(?:single[- ]family|sfh|sfr|houses?|homes?|bungalows?|ranch(?:es)?)\b", re.I),
    "multi": re.compile(r"\b(?:duplex(?:es)?|triplex(?:es)?|fourplex(?:es)?|quadplex(?:es)?|2-4|two[- ]family|multi[- ]?family|"
                        r"multi[- ]?unit|small multi)\b", re.I),
    "land": re.compile(r"\b(?:land|lots?|vacant lots?)\b", re.I),
    "condo": re.compile(r"\b(?:condos?|townho(?:mes?|uses?))\b", re.I),
}
_COND_HEAVY = re.compile(r"\b(?:heavy|full gut|gut(?: jobs?)?|major rehab|full rehab|fixer(?:[- ]uppers?)?|distress(?:ed)?|any condition|"
                         r"as[- ]is|teardowns?|burn(?:ed|t)? out|fire damage)\b", re.I)
_COND_MEDIUM = re.compile(r"\b(?:medium|moderate|mid[- ]level|some work|rehab)\b", re.I)
_COND_LIGHT = re.compile(r"\b(?:light|cosmetic|turn[- ]?key|move[- ]in|lipstick)\b", re.I)
_EXCLUDE = re.compile(r"\bno\s+(foundation|fire(?: damage)?|structural|flood(?: zone)?|mold|hoa|condos?|land|commercial|section 8)\b", re.I)
_POF_ON_FILE = re.compile(r"\b(?:pof|proof of funds)\b[^.\n]{0,20}\b(?:attached|enclosed|here|included|sent)\b|\battached\b[^.\n]{0,20}"
                          r"\b(?:pof|proof of funds)\b", re.I)
_POF_CLAIM = re.compile(r"\b(?:pof|proof of funds)\b[^.\n]{0,30}\b(?:available|upon request|on request|can send|ready|yes)\b", re.I)
_FUNDING = {"cash": re.compile(r"\b(?:all[- ]cash|cash buyer|pay cash|cash)\b", re.I),
            "hard_money": re.compile(r"\b(?:hard money|hml|private money|private lender)\b", re.I),
            "dscr": re.compile(r"\b(?:dscr|conventional|bank financ\w*)\b", re.I)}
_EXIT = {"flip": re.compile(r"\b(?:flip(?:s|ping)?|fix (?:and|&|n) flip|retail resale)\b", re.I),
         "rental": re.compile(r"\b(?:rentals?|buy[- ](?:and|&|n)[- ]hold|brrrr?|landlord|hold(?:ing)? long[- ]term|cash flow)\b", re.I)}
_CITY_STATE = re.compile(r"\b([A-Z][a-zA-Z.]+(?:\s[A-Z][a-zA-Z.]+){0,2}),\s*(AL|FL|GA|IN|KS|MI|MO|MS|NC|NY|OH|PA|TN|TX|WI|NJ|KY|SC|IL)\b")
_ARV_WORD = re.compile(r"\barv\b|after[- ]repair", re.I)


# -- numbers ----------------------------------------------------------------------------------------------------------------------------
def _dollars(num: str, unit: str | None) -> int:
    n = float(num.replace(",", ""))
    u = (unit or "").lower()
    n *= 1000 if u == "k" else 1_000_000 if u == "m" else 1
    if n < 1000:                                                     # "40-90" or "under 120" with no unit = thousands
        n *= 1000
    return int(n)


def _plausible(n: int) -> bool:
    return 5_000 <= n <= 5_000_000


def _price(text: str) -> tuple[int | None, int | None, str]:
    """(min, max, the text with the price phrases removed). Ranges first, then caps / floors."""
    lo = hi = None
    rest = text
    for m in _RANGE.finditer(text):
        tail = text[m.end():m.end() + 12]
        if re.match(r"\s*(?:%|units?|beds?|days?|weeks?)", tail, re.I):
            continue
        a, b = _dollars(m.group(1), m.group(2) or m.group(4)), _dollars(m.group(3), m.group(4))
        if _plausible(a) and _plausible(b) and ("$" in m.group(0) or m.group(2) or m.group(4) or "," in m.group(0)):
            lo, hi = min(a, b), max(a, b)
            rest = rest.replace(m.group(0), " ")
            break
    if hi is None:
        for m in _CAP.finditer(text):
            if re.match(r"\s*(?:%|units?|beds?|days?)", text[m.end():m.end() + 8], re.I):
                continue
            n = _dollars(m.group(1), m.group(2))
            if _plausible(n):
                hi = n
                rest = rest.replace(m.group(0), " ")
                break
    if lo is None:
        for m in _FLOOR.finditer(rest):
            if re.match(r"\s*(?:%|units?|beds?|days?)", rest[m.end():m.end() + 8], re.I):
                continue
            token = m.group(1)
            unit = m.group(2)
            # A bare 5-digit number without $, commas, k/m, or trailing "00" (e.g. "from 48228") is a ZIP code, not a price floor.
            if not unit and "$" not in m.group(0) and "," not in token and len(token) == 5 and not token.endswith("00"):
                continue
            n = _dollars(token, unit)
            if _plausible(n) and (not hi or n < hi):
                lo = n
                rest = rest.replace(m.group(0), " ")
                break
    if hi is None and lo is None:                                    # a lone "$85k" / "$85,000": their top
        m = re.search(r"\$\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kKmM]\b)?|\b(\d+(?:\.\d+)?)\s*([kK])\b", text)
        if m:
            n = _dollars(m.group(1) or m.group(3), m.group(2) or m.group(4))
            if _plausible(n):
                hi = n
                rest = rest.replace(m.group(0), " ")
    return lo, hi, rest


_NOT_BEFORE = r"(?:no|not|never|except|excluding|exclude|avoid|skip|nothing in|stay out of|(?:i|we) (?:don'?t|do not|won'?t) (?:buy|want|do)(?: in)?)"


def excluded_places(text: Any, names: Any) -> set[str]:
    """v7.3: the places a buyer rules out ("No Cleveland", "Akron only, not Cleveland", "Cleveland is out"). A place named only to be
    excluded is never a match: the 2026-12-12 Akron buyer wrote "No Cleveland" and the name alone matched two Cleveland deals."""
    raw = " ".join(str(text or "").split())
    out = set()
    for name in names or ():
        city = str(name).split(",")[0].strip()
        if not city:
            continue
        esc = re.escape(city)
        if (re.search(r"\b" + _NOT_BEFORE + r"\s+(?:in\s+|the\s+)?" + esc + r"(?!\w)", raw, re.I)
                or re.search(r"(?<!\w)" + esc + r"\s+(?:is|are)\s+(?:out|a no|off the table|not for (?:me|us))\b", raw, re.I)):
            out.add(str(name))
    return out


_NEG_ZIP_SPAN = re.compile(
    r"\b" + _NOT_BEFORE + r"(?:\s+(?:in|zip(?:\s*codes?)?))?\s+((?:\d{5})(?:\s*(?:,|/|or|and|&)\s*\d{5})*)",
    re.I,
)
_ZIP_IS_OUT = re.compile(r"\b(\d{5})\s+(?:is|are)\s+(?:out|a no|off the table|not for (?:me|us))\b", re.I)
_YEAR_BUILT_AFTER = re.compile(r"\b(?:built\s+(?:after|since)|newer\s+than)\s*(19\d\d|20[0-2]\d)\b", re.I)
_YEAR_BUILT_MIN = re.compile(
    r"\b(?:nothing\s+(?:built\s+)?before|no\s+pre[- ]?|built\s+in\s+or\s+after|min(?:imum)?\s+year(?:\s+built)?\s*[:=]?\s*)(19\d\d|20[0-2]\d)\b",
    re.I,
)


def excluded_zips(text: Any) -> list[str]:
    """ZIP codes explicitly rejected by a buyer (e.g. 'no 43211', 'not 43211 or 43207', '43211 is out')."""
    raw = " ".join(str(text or "").split())
    out: list[str] = []
    for m in _NEG_ZIP_SPAN.finditer(raw):
        for z in _ZIP.findall(m.group(1)):
            if z not in out:
                out.append(z)
    for m in _ZIP_IS_OUT.finditer(raw):
        z = m.group(1)
        if z not in out:
            out.append(z)
    return out


def parse(text: Any, *, known_metros: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """The buy-box fields a message states (only the ones it states). Pure."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return {}
    out: dict[str, Any] = {}
    no_pct = _PCT_ARV.sub(" ", raw)
    lo, hi, rest = _price(no_pct)
    if m := _PCT_ARV.search(raw):
        pct = int(m.group(2) or m.group(1))
        if 40 <= pct <= 95:
            out["max_pct_arv"] = round(pct / 100, 2)
    if hi:
        out["price_max"] = hi
    if lo:
        out["price_min"] = lo
    ex_zips = excluded_zips(raw)
    if ex_zips:
        out["excluded_zips"] = ex_zips[:60]
    ex_zip_set = set(ex_zips)
    zips = [z for z in dict.fromkeys(z for z in _ZIP.findall(rest) if not z.startswith("0") or z >= "01000")
            if z not in ex_zip_set]
    zip_set_raw = set(zips) | ex_zip_set
    if lo and str(lo) in zip_set_raw:
        lo = None
    if hi and str(hi) in zip_set_raw:
        hi = None
    if zips:
        out["zips"] = zips[:60]
        if _ONLY_ZIPS.search(raw):
            out["only_zips"] = True
    if m := _YEAR_BUILT_AFTER.search(raw):
        out["min_year_built"] = int(m.group(1)) + 1
    elif m := _YEAR_BUILT_MIN.search(raw):
        out["min_year_built"] = int(m.group(1))
    metros = []
    for city, st in _CITY_STATE.findall(raw):
        metros.append(f"{city.strip().title()}, {st}")
    for label in known_metros:
        city = str(label).split(",")[0].strip()
        if city and re.search(r"\b" + re.escape(city) + r"\b", raw, re.I):
            metros.append(str(label))
    if excluded := excluded_places(raw, list(dict.fromkeys(metros)) + [m.split(",")[0] for m in known_metros]):
        cities = {e.split(",")[0].strip().lower() for e in excluded}
        out["excluded_metros"] = sorted({e.split(",")[0].strip().title() for e in excluded})
        metros = [m for m in metros if m.split(",")[0].strip().lower() not in cities]
    if metros:
        out["metros"] = list(dict.fromkeys(metros))
    if m := _BEDS.search(raw):
        out["beds_min"] = int(m.group(1) or m.group(2))
    if m := _BATHS.search(raw):
        out["baths_min"] = float(m.group(1))
    products = [k for k, rx in _PRODUCT.items() if rx.search(raw)]
    if "land" in products and re.search(r"\bno\s+(?:land|lots?)\b", raw, re.I):
        products.remove("land")
    if "condo" in products and re.search(r"\bno\s+condos?\b", raw, re.I):
        products.remove("condo")
    if products:
        out["products"] = products
    if m := _UNITS_MAX.search(raw):
        out["units_max"] = int(m.group(1) or m.group(3))
    if _COND_HEAVY.search(raw):
        out["condition"] = ["light", "medium", "heavy"]
    elif _COND_MEDIUM.search(raw):
        out["condition"] = ["light", "medium"]
    elif _COND_LIGHT.search(raw):
        out["condition"] = ["light"]
    if ex := sorted({e.lower().split()[0] for e in _EXCLUDE.findall(raw)}):
        out["exclusions"] = ex
    if _TENANT_NO.search(raw):
        out["tenant_ok"] = False
    elif _TENANT_OK.search(raw):
        out["tenant_ok"] = True
    if m := _CLOSE.search(raw):
        n = int(m.group(2) or m.group(1))
        out["close_days"] = n * 7 if m.group(3).lower().startswith("week") else n
    if _POF_ON_FILE.search(raw):
        out["pof"] = "on_file"
    elif _POF_CLAIM.search(raw):
        out["pof"] = "claimed"
    funding = [k for k, rx in _FUNDING.items() if rx.search(raw)]
    if funding:
        out["funding"] = funding
    exits = [k for k, rx in _EXIT.items() if rx.search(raw)]
    if exits:
        out["exit"] = "both" if len(exits) == 2 else exits[0]
    if m := _CAPACITY.search(raw):
        out["monthly_capacity"] = int(m.group(2) or m.group(1))
    return out


# -- the store ----------------------------------------------------------------------------------------------------------------------
def path() -> Path:
    return Path(os.environ.get("WHOLESALE_BUY_BOXES") or desk_state.directory() / "buy_boxes.json")


def load() -> dict[str, dict[str, Any]]:
    try:
        doc = desk_state.read(path(), {"boxes": {}})
    except (OSError, ValueError):
        return {}
    boxes = doc.get("boxes") if isinstance(doc, dict) else None
    return boxes if isinstance(boxes, dict) else {}


def get(buyer_id: str) -> dict[str, Any]:
    return dict(load().get(str(buyer_id or "").strip().lower()) or {})


def _iso(now: datetime) -> str:
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _when(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def merge(box: dict[str, Any], fields: dict[str, Any], source: str, now: datetime) -> dict[str, Any]:
    """box + fields, field by field: a stronger or equal source replaces, a weaker one fills only what is empty. Lists from the same
    source replace; ZIPs and metros from a stronger source replace a weaker source's. Pure (returns a new dict)."""
    if source not in SOURCE_RANK:
        raise ValueError(f"unknown buy-box source {source!r}")
    out = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) for k, v in (box or {}).items()}
    sources = dict(out.get("sources") or {})
    rank = SOURCE_RANK[source]
    changed = False
    for key, value in fields.items():
        if key not in FIELDS or value in (None, "", [], {}):
            continue
        have = SOURCE_RANK.get(str(sources.get(key) or ""), 0)
        if key in ("excluded_zips", "excluded_metros") and isinstance(value, list) and rank >= have:
            merged_val = sorted({str(x) for x in (out.get(key) or [])} | {str(x) for x in value})
            if out.get(key) != merged_val:
                changed = True
            out[key] = merged_val
            sources[key] = source
            continue
        if key == "min_year_built" and rank >= have and out.get(key):
            value = max(int(out[key]), int(value))
        if out.get(key) in (None, "", [], {}) or rank >= have:
            if out.get(key) != value:
                changed = True
            out[key] = value
            sources[key] = source
    if out.get("excluded_zips") and out.get("zips"):
        ex_set = {str(z) for z in out["excluded_zips"]}
        out["zips"] = [z for z in out["zips"] if str(z) not in ex_set]
    out["sources"] = sources
    out.setdefault("created_at", _iso(now))
    if changed or source in STATED_SOURCES:
        out["updated_at"] = _iso(now)
    if source in STATED_SOURCES and fields:
        out["confirmed_at"] = _iso(now)
        out["confirmed_by"] = source
    return out


def record(buyer_id: str, fields: dict[str, Any], *, source: str, now: datetime, market: str = "", state: str = "") -> dict[str, Any]:
    """Merge `fields` into this buyer's stored box under the store's lock. Returns the new box ({} for an empty id)."""
    bid = str(buyer_id or "").strip().lower()
    if not bid:
        return {}
    with desk_state.edit(path(), {"boxes": {}}) as doc:
        boxes = doc.setdefault("boxes", {})
        box = merge(boxes.get(bid) or {}, fields, source, now)
        if market and not box.get("market"):
            box["market"] = market
        if state and not box.get("state"):
            box["state"] = str(state).upper()
        box["buyer_id"] = bid
        boxes[bid] = box
    try:
        os.chmod(path(), 0o600)
    except OSError:
        pass
    return box


def record_reply(buyer_id: str, text: Any, now: datetime, *, market: str = "", state: str = "",
                 known_metros: tuple[str, ...] = ()) -> dict[str, Any]:
    """A buyer's own message: parse it and store what it states as source "buyer". {} when it states nothing."""
    fields = parse(text, known_metros=known_metros)
    if not fields:
        return {}
    return record(buyer_id, fields, source="buyer", now=now, market=market, state=state)


# -- completeness and lock ----------------------------------------------------------------------------------------------------------
def _stated(box: dict[str, Any], key: str) -> bool:
    return str((box.get("sources") or {}).get(key) or "") in STATED_SOURCES and box.get(key) not in (None, "", [], {})


def have(box: dict[str, Any], need: str, *, stated_only: bool = False) -> bool:
    ok = _stated if stated_only else (lambda b, k: b.get(k) not in (None, "", [], {}))
    if need == "location":
        return ok(box, "zips") or ok(box, "metros")
    if need == "price":
        return ok(box, "price_max") or ok(box, "max_pct_arv")
    if need == "product":
        return ok(box, "products")
    if need == "condition":
        return ok(box, "condition")
    if need == "tenant_ok":
        return box.get("tenant_ok") is not None and (not stated_only or _stated(box, "tenant_ok") or box.get("tenant_ok") is False)
    return ok(box, need)


def missing(box: dict[str, Any], *, stated_only: bool = True) -> list[str]:
    """The fields still missing, in the order we ask for them (the four REQUIRED first)."""
    return [k for k in QUESTION_ORDER if not have(box or {}, k, stated_only=stated_only)]


def completeness(box: dict[str, Any]) -> int:
    """0-100: 15 per required field the buyer stated, 10 each for tenant OK, close speed, beds, proof of funds."""
    box = box or {}
    score = sum(15 for k in REQUIRED if have(box, k, stated_only=True))
    score += sum(10 for k in ("tenant_ok", "close_days", "beds_min", "pof") if have(box, k, stated_only=True))
    return min(100, score)


def locked(box: dict[str, Any], now: datetime | None = None) -> bool:
    """A LOCKED box: the buyer (or the operator on their behalf) stated location, price, product and condition, confirmed within
    LOCK_DAYS. Research or deed data alone never locks a box."""
    if not box or box.get("retired"):
        return False
    when = _when(box.get("confirmed_at"))
    if not when:
        return False
    now = now or datetime.now(timezone.utc)
    if now - when > timedelta(days=LOCK_DAYS):
        return False
    return all(have(box, k, stated_only=True) for k in REQUIRED)


def stale(box: dict[str, Any], now: datetime | None = None) -> bool:
    when = _when((box or {}).get("confirmed_at"))
    now = now or datetime.now(timezone.utc)
    return bool(when) and now - when > timedelta(days=STALE_DAYS)


_ASK = {
    "location": "which ZIP codes or neighborhoods you buy in",
    "price": "your max price (or what % of ARV you pay)",
    "product": "single-family, 2-4 units, or both",
    "condition": "the rehab level you take (light, medium or full gut)",
    "tenant_ok": "whether tenant-occupied is OK",
    "close_days": "how many days you need to close",
    "beds_min": "your minimum bedrooms",
    "pof": "whether you can send proof of funds when we have a match",
}


def next_question(box: dict[str, Any], *, limit: int = 2) -> str:
    """One plain question about the next missing fields ("" when nothing is missing). No price, no street, no property."""
    gaps = missing(box)[:max(1, limit)]
    if not gaps:
        return ""
    parts = [_ASK[g] for g in gaps]
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"So I only send you what fits, could you tell me {joined}?"


def summary(box: dict[str, Any], *, prices: bool = True) -> str:
    """A short plain line for the registry's `box` field and the operator ("43211 43219 | SFH, 2-4 | $40K-$120K | heavy OK | tenants OK |
    close 10 days | 3+ bed | POF on file")."""
    box = box or {}
    parts = []
    if box.get("zips"):
        parts.append(" ".join(box["zips"][:12]) + (" (only)" if box.get("only_zips") else ""))
    elif box.get("metros"):
        parts.append(", ".join(box["metros"][:4]))
    if box.get("products"):
        parts.append(", ".join({"sfh": "SFH", "multi": "2-4 units", "land": "land", "condo": "condo"}.get(p, p) for p in box["products"]))
    lo, hi = box.get("price_min"), box.get("price_max")
    if hi and prices:
        parts.append(f"${int(lo) // 1000}K-${int(hi) // 1000}K" if lo else f"under ${int(hi) // 1000}K")
    if box.get("max_pct_arv") and prices:
        parts.append(f"{int(round(float(box['max_pct_arv']) * 100))}% of ARV")
    if box.get("condition"):
        parts.append(f"{box['condition'][-1]} rehab OK")
    if box.get("tenant_ok") is True:
        parts.append("tenants OK")
    elif box.get("tenant_ok") is False:
        parts.append("vacant only")
    if box.get("close_days"):
        parts.append(f"close {box['close_days']} days")
    if box.get("beds_min"):
        parts.append(f"{box['beds_min']}+ bed")
    if box.get("pof") == "on_file":
        parts.append("POF on file")
    if box.get("min_year_built"):
        parts.append(f"built {box['min_year_built']}+")
    if box.get("excluded_zips"):
        parts.append("no " + " ".join(box["excluded_zips"][:8]))
    return " | ".join(parts)


# -- the registry ---------------------------------------------------------------------------------------------------------------------
def _buyer_id(row: dict[str, Any]) -> str:
    email = str(row.get("email") or row.get("to") or "").strip().lower()
    if "@" in email:
        return email
    d = re.sub(r"\D", "", str(row.get("phone") or ""))
    return d[-10:] if len(d) >= 10 else ""


def seed_fields(row: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """(fields, source) a registry row already carries: stated buy boxes (buy_box_received_at / box_source buyer) are "buyer", deed
    evidence (purchases) is "deed", everything else "research"."""
    text = " ".join(str(row.get(k) or "") for k in ("box", "buy_box", "tag", "notes"))
    fields = parse(text)
    for src, dst in (("zips", "zips"), ("allowed_zips", "zips")):
        vals = row.get(src)
        if isinstance(vals, (list, tuple)) and vals:
            fields.setdefault(dst, [str(z)[:5] for z in vals if re.fullmatch(r"\d{5}", str(z)[:5])])
    if row.get("allowed_zips"):
        fields["only_zips"] = True
    for src, dst in (("price_min", "price_min"), ("min_price", "price_min"), ("max_price", "price_max"), ("price_max", "price_max")):
        try:
            v = int(float(row.get(src) or 0))
        except (TypeError, ValueError):
            v = 0
        if _plausible(v):
            fields[dst] = v
    if row.get("multifamily_only"):
        fields["products"] = ["multi"]
    if row.get("market"):
        fields.setdefault("metros", [str(row["market"])])
    if row.get("pof_on_file"):
        fields["pof"] = "on_file"
    stated = bool(row.get("buy_box_received_at") or str(row.get("box_source") or "").lower() == "buyer")
    try:
        deeds = int(float(row.get("purchases") or row.get("closings") or 0))
    except (TypeError, ValueError):
        deeds = 0
    return fields, ("buyer" if stated else "deed" if deeds else "research")


_NON_BUYER_ROLES = {"jv_wholesaler", "wholesaler_inbound", "auto_responder", "property_manager", "buyer_agent", "investor_agent", "not_a_buyer"}


def _row_protected(row: dict[str, Any]) -> bool:
    """Rows manually reconciled or flagged as non-buyer/curated must never be re-parsed from stale raw box text."""
    return bool(
        (row.get("active_requirement") and row.get("requirements"))
        or row.get("reconciled_at")
        or row.get("not_buying_in_market")
        or row.get("retired")
        or str(row.get("role") or "").strip().lower() in _NON_BUYER_ROLES
    )


def seed_from_registry(rows: list[dict[str, Any]], now: datetime) -> dict[str, int]:
    """Create / fill a box for every registry row with an id. A stated box keeps its own confirmation time (buy_box_received_at)."""
    counts = {"rows": len(rows), "seeded": 0, "no_id": 0, "skipped_protected": 0}
    with desk_state.edit(path(), {"boxes": {}}) as doc:
        boxes = doc.setdefault("boxes", {})
        for row in rows:
            bid = _buyer_id(row)
            if not bid:
                counts["no_id"] += 1
                continue
            if _row_protected(row):
                counts["skipped_protected"] += 1
                continue
            fields, source = seed_fields(row)
            if not fields:
                continue
            when = _when(row.get("buy_box_received_at")) if source == "buyer" else None
            box = merge(boxes.get(bid) or {}, fields, source, when or now)
            if when and _when((boxes.get(bid) or {}).get("confirmed_at") or "") and \
                    _when(boxes[bid]["confirmed_at"]) > when:          # never move a newer confirmation back
                box["confirmed_at"] = boxes[bid]["confirmed_at"]
            box["buyer_id"] = bid
            if row.get("market") and not box.get("market"):
                box["market"] = str(row["market"])
            st = str(row.get("state") or "").upper() or (str(row.get("market") or "").rpartition(",")[2].strip().upper())
            if len(st) == 2 and not box.get("state"):
                box["state"] = st
            boxes[bid] = box
            counts["seeded"] += 1
    try:
        os.chmod(path(), 0o600)
    except OSError:
        pass
    return counts


def registry_fields(box: dict[str, Any]) -> dict[str, Any]:
    """What sync_registry writes onto the buyer's registry row: only fields the existing matcher reads."""
    out: dict[str, Any] = {}
    zip_set = {str(z) for z in (box.get("zips") or ())} | {str(z) for z in (box.get("excluded_zips") or ())}
    if box.get("zips"):
        out["zips"] = list(box["zips"])
        if box.get("only_zips") and str((box.get("sources") or {}).get("only_zips")) in STATED_SOURCES:
            out["allowed_zips"] = list(box["zips"])
    if box.get("price_min") and str(int(box["price_min"])) not in zip_set:
        out["price_min"] = int(box["price_min"])
    if box.get("price_max"):
        out["max_price"] = int(box["price_max"])
    if box.get("products") == ["multi"]:
        out["multifamily_only"] = True
    for k in ("beds_min", "tenant_ok", "close_days", "max_pct_arv", "min_year_built"):
        if box.get(k) is not None:
            out[k] = box[k]
    for k in ("excluded_zips", "excluded_metros"):
        if box.get(k):
            out[k] = list(box[k])
    line = summary(box)
    if line:
        out["box_structured"] = line
    out["buy_box_locked"] = locked(box)
    if box.get("confirmed_at") and str(box.get("confirmed_by")) in STATED_SOURCES:
        out["buy_box_confirmed_at"] = box["confirmed_at"]
    return out


_PROTECTED_REQ_FIELDS = (
    "box_structured", "price_min", "price_max", "max_price",
    "property_type", "units", "multifamily_only", "all_in", "min_dscr_post_refi",
)


def sync_registry(now: datetime) -> dict[str, int]:
    """Write registry_fields() onto every registry row that has a box (under the registry's own lock). Never touches a stop / verdict
    field, never removes anything, and preserves curated active_requirement rows (e.g. BJ Everson duplex/DSCR)."""
    from engine import priority_directives as pd
    from scripts import import_research_pack as packs
    boxes = load()
    counts = {"rows": 0, "updated": 0, "locked": 0}
    with packs.registry_file_lock():
        data = packs.load_registry(pd.registry_path())
        for row in data.get("buyers", []):
            counts["rows"] += 1
            box = boxes.get(_buyer_id(row))
            if not box:
                continue
            fields = registry_fields(box)
            # Never propagate a ZIP-code-as-price_min artifact into the registry.
            row_zips = {str(z) for z in (row.get("zips") or ())} | {str(z) for z in (fields.get("zips") or ())}
            if "price_min" in fields and str(fields["price_min"]) in row_zips:
                fields.pop("price_min")
            # Preserve explicitly curated structured requirements (e.g. BJ Everson duplex / all-in / DSCR)
            # and manually reconciled / non-buyer rows so stale buy_boxes entries never overwrite them.
            if _row_protected(row):
                counts["locked"] += int(bool(row.get("buy_box_locked")))
                continue
            # a stated max price never rises above what the registry already says from the buyer's own words
            if "max_price" in fields and row.get("max_price") and row.get("buy_box_received_at") and \
                    str((box.get("sources") or {}).get("price_max")) not in STATED_SOURCES:
                fields.pop("max_price")
            if any(row.get(k) != v for k, v in fields.items()):
                row.update(fields)
                counts["updated"] += 1
            counts["locked"] += int(bool(fields.get("buy_box_locked")))
        packs.write_private_json(pd.registry_path(), data)
    return counts


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Structured buy boxes (reverse wholesaling)")
    ap.add_argument("--parse", help="parse a buy-box message and print the fields")
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args(argv)
    if a.parse:
        fields = parse(a.parse)
        print(json.dumps({"fields": fields, "missing": missing(merge({}, fields, "buyer", datetime.now(timezone.utc))),
                          "summary": summary(fields)}, indent=1))
        return 0
    boxes = load()
    now = datetime.now(timezone.utc)
    print(json.dumps({"boxes": len(boxes), "locked": sum(locked(b, now) for b in boxes.values()),
                      "stated": sum(bool(b.get("confirmed_at")) for b in boxes.values()),
                      "stale": sum(stale(b, now) for b in boxes.values())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
