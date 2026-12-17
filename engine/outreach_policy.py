"""Final-copy and recipient-local policy used by email, SMS and the deal desk."""
from __future__ import annotations

import re
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from engine.desk_state import ROOT

HEADER = ("This solicitation is not from a licensed real estate professional.\n"
          "Solicitor: Maharsh Khatri. Expected purchaser of any house offered to me: Maharsh Khatri.")
INDIANA_BELOW_SIGNATURE = True   # v7.8: move HEA 1068 disclosure below signature and above CAN-SPAM line
MLS_SPEC_GUARD_V78 = True        # v7.8: block sqft + ZIP + beds/baths combo on uncontracted BUYER_HUNT deals
TRANSLATE = str.maketrans({"—": "-", "–": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "\u00a0": " "})
HARD_BLOCK = {"PA", "MO", "SC", "IL", "OK", "IA", "KY", "NE", "VA"}
ZONE = {"CA": "Los_Angeles", "OR": "Los_Angeles", "WA": "Los_Angeles", "NV": "Los_Angeles",
        "AZ": "Phoenix", "CO": "Denver", "UT": "Denver", "NM": "Denver", "MT": "Denver",
        "TX": "Chicago", "AL": "Chicago", "TN": "Chicago", "WI": "Chicago", "LA": "Chicago",
        "IL": "Chicago", "MO": "Chicago", "IA": "Chicago", "NE": "Chicago", "OK": "Chicago",
        "ND": "Chicago", "MN": "Chicago", "KS": "Chicago", "AR": "Chicago", "MS": "Chicago",
        "HI": "Honolulu", "AK": "Anchorage", "ID": "Boise", "WY": "Denver",
        "SD": "Chicago"}
EAST = set("ME NH VT MA CT RI NY PA NJ OH MI IN KY VA WV NC SC GA FL DC MD DE".split())
EMPTY_FIELD = re.compile(r"\b(?:hi|hello|dear)\s*[,!]|{{|}}|\[\s*(?:name|agent|street|address|phone|insert|buyer|seller|zip)[^\]]*\]", re.I)
FORBIDDEN = re.compile(r"\b(?:student|my classes|my class|my exams?|after class|college exams?)\b|<img\b|https?://(?:bit\.ly|tinyurl\.com|t\.co)/", re.I)
FINANCIAL = re.compile(r"\b(?:I|we) (?:will|can|shall|agree to|promise to|have|hereby) (?:sign|wire|fund|waive|pay|deposit|provide (?:a |the )?(?:pof|proof of funds))\b|"
                       r"\b(?:our|my|with) non[- ]?refundable (?:earnest|emd|deposit)|\b(?:waiv(?:e|ing)|without) (?:the |any )?inspection|"
                       r"\b(?:proof of funds|pof) (?:is |will be )?(?:attached|provided|sent)|\bI accept (?:your|the) (?:offer|price)", re.I)
# v5.8: the operator's own approved answer to a proof-of-funds ask (engine/pof.AGENT_REPLY); only this exact sentence is exempt.
APPROVED_POF_LINE = ("Proof of funds is provided with the signed purchase agreement, and the earnest money goes to the title company within "
                     "3 business days.")
GENERIC_ADDRESS = re.compile(r"\b\d{1,6}\s+(?:(?:[A-Za-z][\w'.-]*)\s+){1,5}(?:st(?:reet)?|ave(?:nue)?|r(?:oa)?d|blvd|drive|dr|lane|ln|ct|court|place|pl|way|terrace|ter|circle|cir)\b", re.I)


ESTATE_LISTING = re.compile(r"\b(?:probate|estate (?:sale|property)|sold by (?:an? |the )?estate)\b", re.I)


def listing_copy(body, description=""):
    """Repair legacy generic discovery copy using the listing's own description."""
    if ESTATE_LISTING.search(str(description or "")):
        return body
    body = re.sub(r",?\s+or (?:an? )?estate\s*(?:[/–-]\s*|\s+or\s+)?probate(?: sale)?(?=\W|$)",
                  "", body, flags=re.I)
    return re.sub(r"\b(?:is it |is (?:this|the property) )?(?:an? )?estate\s*/\s*probate(?: sale)?\?",
                  "Is it vacant or occupied?", body, flags=re.I)


@lru_cache(maxsize=1)
def matrix():
    return yaml.safe_load((ROOT / "config/state_compliance.yaml").read_text())


def seller_allowed(state, when=None, *, attorney_cleared=False):
    state = str(state or "").upper()
    policy = matrix()
    effective = policy["effective_blocks"].get(state)
    if isinstance(when, datetime):
        day = when.astimezone(zone_for({"state": state}) or ZoneInfo("America/New_York")).date()
    else:
        day = when or datetime.now(ZoneInfo("America/New_York")).date()
    listed = state in policy["seller_allow"] or (state in policy["seller_item_clearance"] and attorney_cleared is True)
    return (listed and state not in HARD_BLOCK and state not in policy["seller_block"]
            and (not effective or day < date.fromisoformat(str(effective))))


def clean(text):
    return str(text or "").translate(TRANSLATE)


def place_disclosure_below_signature(body: str, block: str) -> str:
    """Insert a statutory disclosure cleanly below the signature and directly above the CAN-SPAM / footer block."""
    text = str(body or "").strip()
    if not text:
        return block
    lines = text.splitlines()
    # Look for CAN-SPAM postal / opt-out / divider tail where statutory notice belongs just above
    tail_idx = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if (re.match(r"^(?:Mail:|E-?mail:|If you'd rather I not e-?mail|A business solicitation|---\s*(?:Offer Summary|Details)\s*---)", s, re.I)
                or ("," in s and re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", s) and i >= max(1, len(lines) - 6))):
            tail_idx = i
            break
    if tail_idx is not None:
        head = "\n".join(lines[:tail_idx]).rstrip()
        tail = "\n".join(lines[tail_idx:]).lstrip()
        return "\n\n".join(p for p in (head, block, tail) if p)
    return text + "\n\n" + block


def seller_copy(body, state, *, touch_one=False):
    body = clean(body)
    notice = matrix().get("written_disclosures",{}).get(state)
    if touch_one:
        # Previously staged openers may contain the old fourth question and the precontract notice.
        from engine.free_lead_sourcing import OHIO_NOTE
        body = "\n".join(line for line in body.splitlines() if line.strip() != OHIO_NOTE
                         and not re.search(r"\b(?:double[- ]clos(?:e|ing)|wholesal(?:e|er|ing))\b", line, re.I))
        body = body.replace(" I can sign quickly: 10-business-day inspection, 14-21 day close.", "")
    if notice and not touch_one and notice not in body:
        body=body.rstrip()+"\n\n"+notice
    if state == "IN":
        pattern = r"\s+".join(map(re.escape, HEADER.split()))
        cleaned = re.sub(r"\n{3,}", "\n\n", re.sub(pattern, "", body, flags=re.I).strip())
        if INDIANA_BELOW_SIGNATURE:
            body = place_disclosure_below_signature(cleaned, HEADER)
        else:
            body = HEADER + "\n\n" + cleaned
    return body


def copy_error(text):
    if EMPTY_FIELD.search(text) or FORBIDDEN.search(text):
        return "unfilled field, tracking or prohibited copy"
    if FINANCIAL.search(text.replace(APPROVED_POF_LINE, " ")):
        return "money or contract commitment requires signature review"
    return ""


def cold_error(subject, body):
    problem=copy_error(clean(subject)+"\n"+clean(body))
    if problem:
        return problem
    if re.search(r"https?://|\bwww\.|<\s*/?\s*(?:a|p|div|img|html|table|body|br)\b",subject+"\n"+body,re.I):
        return "cold email must be plain text without links"
    if not re.search(r"opt[- ]out|unsubscribe|no more|not (?:e-?mail|hear|contact)|stop (?:writing|emailing)",body,re.I):
        return "natural opt-out line missing"
    return ""


def zone_for(row):
    value = row.get("timezone") or row.get("tz")
    if not value:
        state = str(row.get("state") or "").upper()
        city = str(row.get("city") or row.get("market") or "").lower()
        z = str(row.get("zip") or "")
        if state == "IN" and (z.startswith(("463", "464", "477")) or any(x in city for x in ("gary", "hammond", "evansville"))):
            value = "America/Chicago"
        elif state == "TX" and (z.startswith(("798", "799")) or "el paso" in city):
            value = "America/Denver"
        elif state in EAST:
            value = "America/New_York"
        elif state in ZONE:
            value = ("Pacific/" if state == "HI" else "America/") + ZONE[state]
    try:
        return ZoneInfo(value) if value else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def open_now(row, now):
    zone = zone_for(row)
    return bool(zone and 8 <= now.astimezone(zone).hour < 20)


def buyer_cma(deal):
    """Render comp economics from an untrusted excerpt without passing through MLS or contact metadata."""
    summary = clean(deal.get("cma_summary"))
    for key in ("agent_name", "broker_name", "brokerage", "agent_email", "agent_phone", "mls_number", "mls_id", "listing_id"):
        if value := str(deal.get(key) or "").strip():
            summary = re.sub(re.escape(value), "", summary, flags=re.I)
    summary = re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)(?:\+?1[-. (]*)?\(?\d{3}\)?[. -]*\d{3}[. -]*\d{4}\b", "", summary)
    summary = re.sub(r"\b(?:MLS|listing)\s*(?:number|no\.?|id|#)?\s*[:#-]?\s*(?=[\w-]*\d)[\w-]+", "", summary, flags=re.I)
    vocabulary = set("a an the of was were is are at in six month months recent nearby closed sold sale sales comp comps comparable comparables one two three four five median average averaged price prices range from to per square foot sqft active asking listed same street operator supplied local market".split())
    safe = []
    money = r"\$[\d,]+(?:\.\d{2})?(?:[kKmM])?\b"
    for clause in re.split(r"[\n|;]+|(?<=[.!?])\s+", summary):
        clause = clause.strip(" :-")
        words = set(re.findall(r"[a-z]+", re.sub(money, "", clause), re.I))
        residual = re.sub(money, "", clause)
        if words and {w.lower() for w in words} <= vocabulary and not re.search(r"\d{5,}|[@#/]", residual):
            safe.append(clause)
        else:
            for match in re.finditer(r"\b(median|averaged?|sold(?: for)?|asking)\s*(?:price|was|is|at|of|:|\s)*\s*("+money+")", clause, re.I):
                safe.append(f"{match[1].capitalize()} {match[2]}.")
    if not safe and isinstance(deal.get("underwriting", {}).get("arv"), (float, int)) and deal["underwriting"]["arv"] > 0:
        safe.append(f"Estimated ARV from sold comparables: ${deal['underwriting']['arv']:,.0f}.")
    return " ".join(safe)


def buyer_release(deal, *, booking):
    next_step = ("I will confirm your proposed time with the listing side." if booking else
                 "What day and exact local time would work for you to walk?")
    return " ".join(filter(None, (f"The property is {deal['street']}, {deal.get('market', '')}.", buyer_cma(deal), next_step)))


# v8.2.3 (operator 2026-12-17, Hamilton): a per-deal operator flag lets the FIRST buyer touch name the property's street on that one deal.
# Set only by scripts/pin_buyer_price.py --reveal-address on (ledger `reveal_address_pre_confirm` is True, the boolean, plus who/when);
# nothing in the desk writes it. It never applies in a buy-box-only state (MI, AL, any state whose gate entry has no_property_marketing),
# an inquiry-only / not-cleared state, a blocked state, a deal with no real state, or when the state rules can't be read. The listing
# agent's contacts stay protected until a signed agreement whatever the flag says. Off: the v8.2.2 rule (no street before "Confirmed").
REVEAL_ADDRESS_FLAG = True
REVEAL_NEVER_STATES = frozenset({"MI", "AL"})


def reveal_address_ok(deal) -> bool:
    """True only when the operator set `reveal_address_pre_confirm` on this deal AND its state lets buyer e-mail name a property."""
    if not REVEAL_ADDRESS_FLAG or not isinstance(deal, dict) or deal.get("reveal_address_pre_confirm") is not True:
        return False
    st = str(deal.get("state") or "").strip().upper()
    if len(st) != 2 or st in REVEAL_NEVER_STATES or st in HARD_BLOCK:
        return False
    try:
        from engine import send_state_gate as ssg
        rules = ssg.load_rules()
        if not rules.readable or st in rules.blocked or st in rules.not_cleared:
            return False
        entry = rules.entries.get(st)
        if entry is None or entry.status != "allowed" or entry.no_property_marketing or entry.problems():
            return False
        from engine import buyer_shortlist
        return buyer_shortlist.marketing(deal) == "allowed"
    except Exception:                                                 # noqa: BLE001 - an unreadable rule never reveals an address
        return False


def anti_circumvention_guard(text, deal, buyer=None):
    """An acknowledgement is scoped to this deal, buyer and inbound message."""
    buyer = buyer or {}
    confirmed = bool(buyer.get("anti_circumvention_confirmed") and buyer.get("confirmation_message_id")) or reveal_address_ok(deal)
    body = clean(text).casefold()
    digits = re.sub(r"\D", "", body)
    if not buyer.get("signed_agreement_id"):
        for key in ("agent_email", "agent_phone", "brokerage", "agent_name"):
            val = str(deal.get(key) or "").strip().casefold()
            if val and (re.search(r"(?<!\w)" + re.escape(val) + r"(?!\w)", body) or
                        (key == "agent_phone" and len(num := re.sub(r"\D", "", val)[-10:]) == 10 and num in digits)):
                raise ValueError("listing contact is protected")
    if not confirmed:
        street = str(deal.get("street") or "").strip()
        tokens = re.findall(r"[\w']+", street.casefold().split(",")[0])
        if len(tokens) > 2 and tokens[-1] in ("st", "street", "ave", "avenue", "rd", "road", "sw", "nw", "ne", "se"):
            tokens = tokens[:-1]
        pattern = r"\W+".join(map(re.escape, tokens))
        parcel = str(deal.get("parcel_id") or "").lower()
        if GENERIC_ADDRESS.search(body) or (pattern and re.search(r"\b" + pattern + r"\b", body)) or (parcel and parcel in body):
            raise ValueError("property identity is protected")
        is_uc = deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("contract_executed"))
        if MLS_SPEC_GUARD_V78 and not is_uc:
            has_zip = bool(re.search(r"\b\d{5}\b", body))
            has_beds_baths = bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:bd|br|beds?|bedrooms?|ba|baths?|bathrooms?)\b", body, re.I))
            has_sqft = bool(re.search(r"\b[\d,]{3,6}\s*(?:sq\.?\s*ft\.?|sqft|sf|square feet)\b", body, re.I))
            if has_zip and has_beds_baths and has_sqft:
                raise ValueError("uncontracted MLS reverse-search specs are protected")
    return True
