"""v6.7 (operator 2026-12-10): never ask a listing agent for photos or a video the listing already shows.

Agents complained ("the photos are already on Zillow / Realtor.com") that our automated e-mails and texts asked for interior photos or a
recorded video on houses whose listing already carries them. Every writer now asks `listing_has_photos(...)` first; when it is True no photo
or video request goes out and the reply asks something the listing does NOT answer instead (`meaningful_question`): the seller's motivation
and timeline, what the seller needs to net, condition items the photos don't show (roof / furnace / water heater age, foundation, plumbing,
electrical), occupancy or tenants, and any offers so far.

When does a listing "have photos"?
- an explicit `photos_online` / `photos_external` flag wins (True or False);
- a counted `photo_count` of PHOTO_MIN (3) or more = yes; 1-2 counted photos = no (a thin listing: asking is fair);
- `photo_count` 0 or missing is UNKNOWN (the sniper and the research-pack importer strip photo fields before anything counts them, RentCast
  rarely returns photos): an active MLS listing (an ask plus a listing agent, an MLS / listing id, a listing URL or a portal-sourced row) is
  PRESUMED to have photos online, because nearly every one does. Off-market houses (direct mail, inbound sellers, no ask) keep the ask.

`strip_media_asks(text, ...)` is the send-time net: it removes request sentences for photos / video and, when that leaves no question, appends
one meaningful question. Statements ("I've gone through the listing photos") and thanks ("thanks for sending the photos") are kept.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Iterable

LOGGER = logging.getLogger(__name__)

ENABLED = True                 # tests written before v6.7 pin this off (conftest `_pre_v67_defaults`): their fixtures expect the old photo asks
PHOTO_MIN = 3                  # this many counted listing photos = "the photos are online"
PRESUME_LISTED = True          # photo count unknown on an active MLS listing = presumed online

_PORTAL = re.compile(r"(?i)\b(?:zillow|realtor\.com|redfin|trulia|homes\.com|movoto|mls|homeharvest|rentcast|sniper)\b")
_LISTING_KEYS = ("mls_id", "mls_number", "listing_id", "listing_url", "url", "href", "sniper", "listing_status", "dom", "days_on_market",
                 "list_price", "price_history")
_AGENT_KEYS = ("agent_name", "agent_email", "agent_phone", "to", "brokerage", "broker", "office")

MEDIA = r"(?:photos?|pictures?|pics|images?|videos?|walk-?through videos?|video walk-?throughs?|footage)"
_ASK_VERB = (r"(?:send|share|forward|text|e-?mail|upload|post|provide|get|take|shoot|film|record|grab|snap|have|see|view|look at|"
             r"review|access|any)")
_REQUEST = re.compile(
    r"(?i)\b(?:could|can|would|will|might|may)\s+(?:you|the seller|they|your seller|the owner|someone|the tenant)\b[^.?!\n]{0,90}?\b" + MEDIA + r"\b"
    r"|\b(?:please|kindly)\b[^.?!\n]{0,60}?\b" + MEDIA + r"\b"
    r"|\b(?:is|are) there (?:any )?(?:interior |current |recent |more )?" + MEDIA + r"\b"
    r"|\b(?:do|does) (?:you|the seller|they) have (?:any )?(?:interior |current |recent |more )?" + MEDIA + r"\b"
    r"|\b(?:any|some|a few|more|current|recent|interior)\s+(?:interior |current |recent |more |additional |inside )?" + MEDIA + r"\b[^.!\n]{0,40}\?"
    r"|\b" + _ASK_VERB + r"\b[^.?!\n]{0,40}?\b" + MEDIA + r"\b[^.!\n]{0,80}\?"
    r"|\b(?:a|the) (?:short |quick )?(?:recorded )?(?:phone )?video\b[^.?!\n]{0,80}\b(?:is the easiest|would help|works|is all I need|helps)\b"
    r"|\b(?:photos?|pictures?|pics|video)\b[^.?!\n]{0,40}\b(?:would help|is all I need|are all I need|first)\b"
)
_THANKS = re.compile(r"(?i)\b(?:thanks?|thank you|appreciate)\b[^.?!\n]{0,40}\b(?:send|sending|sent|for (?:the|those))\b")
_LISTING_REF = re.compile(r"(?i)\b(?:listing|online|mls|zillow|realtor)\s+" + MEDIA + r"|\b" + MEDIA + r"\s+(?:online|on (?:the )?(?:listing|mls|zillow|realtor))")

# the questions the listing does NOT answer, in the order the operator asked for (slot name, question). No media words in any of them:
# zero_reask refuses a question naming photos once photos are known.
MEANINGFUL = (
    ("timeline", "What's driving the sale, and what timeline does the seller have in mind?"),
    ("price_floor", "What does the seller need to net on an as-is cash close?"),
    ("systems", "Is there anything the listing doesn't show, like the age of the roof, furnace or water heater, or any foundation, "
                "plumbing or electrical issues?"),
    ("occupancy", "Is it vacant, or are there tenants in place?"),
    ("offers", "Have there been any offers so far?"),
)
SMS_MEANINGFUL = {                       # the same questions, short enough for one text segment where it matters
    "timeline": "What's driving the sale, and what's the seller's timeline?",
    "price_floor": "What would the seller need to net on an as-is cash close?",
    "systems": "Anything the listing doesn't show, like roof, furnace or water heater age, or foundation issues?",
    "occupancy": "Is it vacant or tenant-occupied right now?",
    "offers": "Have there been any offers so far?",
}
# a slot is "covered" when one of these names is known (zero_reask / deal_ledger / conversation names all map here)
_SLOT_ALIASES = {
    "timeline": ("timeline", "motivation", "seller_timeline"),
    "price_floor": ("price_floor", "seller_net", "floor"),
    "systems": ("systems", "systems_condition", "media_condition", "condition", "repairs"),
    "occupancy": ("occupancy", "vacant", "tenant", "monthly_rent"),
    "offers": ("offers", "offer_status", "competing_offer"),
}
_SLOT_ASK = {                            # a question already in the text that covers the slot
    "timeline": re.compile(r"(?i)\b(?:timeline|timing|motivat|driving the sale|why (?:are they|is the seller) selling|how soon|close by)\b"),
    "price_floor": re.compile(r"(?i)\b(?:net|bottom[- ]line|lowest|seller(?:'s)? (?:number|price)|what (?:does|would|will) the seller (?:need|want|take|accept))\b"),
    "systems": re.compile(r"(?i)\b(?:roof|furnace|hvac|water heater|foundation|plumbing|electrical|mechanicals?|condition|repairs?)\b"),
    "occupancy": re.compile(r"(?i)\b(?:vacant|occupied|tenants?|occupancy|lease)\b"),
    "offers": re.compile(r"(?i)\b(?:any offers|offers so far|other offers|offers in)\b"),
}


# -- does the listing already show photos? --------------------------------------------------------------------------------------------------
def _flag(src: dict[str, Any]) -> bool | None:
    for key in ("photos_online", "photos_external"):
        if key in src and src[key] is not None and src[key] != "":
            return bool(src[key])
    facts = src.get("facts")
    if isinstance(facts, dict) and facts.get("photos_external"):
        return True
    return None


def _count(src: dict[str, Any]) -> int | None:
    for key in ("photo_count", "photos_count", "num_photos"):
        try:
            n = int(src.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    for key in ("photos", "alt_photos", "photo_urls"):
        v = src.get(key)
        if isinstance(v, list) and v:
            return len(v)
    under = src.get("underwriting")
    if isinstance(under, dict):
        return _count(under)
    return None


def _listed(src: dict[str, Any]) -> bool:
    if str(src.get("track") or "").lower() in ("partner", "buyer", "buyer_partner", "inbound", "direct_mail", "off_market"):
        return False
    if src.get("off_market") or str(src.get("listing_status") or "").lower() in ("off_market", "off market"):
        return False
    if any(src.get(k) for k in _LISTING_KEYS):
        return True
    if src.get("ask") and any(src.get(k) for k in _AGENT_KEYS):
        return True
    return bool(_PORTAL.search(" ".join(str(src.get(k) or "") for k in ("source", "primary_source", "uw_source", "provider", "origin"))))


def listing_has_photos(*sources: Any) -> bool:
    """True when the listing already shows photos (see the module note). Sources: queue items, deal-ledger records, DEAL_FACTS listing
    blocks, reply-template facts; None and non-dicts are skipped. An explicit flag wins, then a counted photo total, then the listed-house
    presumption."""
    if not ENABLED:
        return False
    srcs = [s for s in sources if isinstance(s, dict) and s]
    for s in srcs:
        if (f := _flag(s)) is not None:
            return f
    for s in srcs:
        if (n := _count(s)) is not None:
            return n >= PHOTO_MIN
    return PRESUME_LISTED and any(_listed(s) for s in srcs)


_CACHE: dict[str, Any] = {"at": 0.0, "queue": []}


def _queue() -> list[dict[str, Any]]:
    if time.monotonic() - _CACHE["at"] < 60:
        return _CACHE["queue"]
    try:
        from core.script_loader import load as _load
        na = _load("national_autopilot")
        queue = list(na.load_queue())
    except Exception:                                                  # noqa: BLE001 - no queue: only the deal record decides
        queue = []
    _CACHE.update(at=time.monotonic(), queue=queue)
    return queue


def _norm(street: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(street or "").lower()))


def for_street(street: str, state: str = "", *extra: Any) -> bool:
    """listing_has_photos for a property known only by its street (the send-time net): the queue item and the deal-ledger record."""
    if not ENABLED or not street:
        return listing_has_photos(*extra)
    key = _norm(street)
    srcs: list[Any] = list(extra)
    for it in _queue():
        if _norm(it.get("street")) == key and (not state or not it.get("state") or str(it.get("state")).upper() == str(state).upper()):
            srcs.append(it)
            break
    try:
        from engine import deal_ledger
        deal = deal_ledger.doc().get("deals", {}).get(deal_ledger.identifier(street, state or ""), {})
        srcs.append(deal)
    except Exception:                                                  # noqa: BLE001
        pass
    return listing_has_photos(*srcs)


# -- what to ask instead --------------------------------------------------------------------------------------------------------------------
def _covered(slot: str, known: Iterable[str]) -> bool:
    have = {str(k).lower() for k in known or ()}
    return any(a in have for a in _SLOT_ALIASES[slot])


def meaningful_question(known: Iterable[str] = (), *, already: str = "", sms: bool = False, skip: Iterable[str] = ()) -> str:
    """The first question the listing doesn't answer that is not known, not already asked in `already` (our earlier messages or the draft)
    and not in `skip`. "" when every one is covered."""
    known = list(known or ())
    for slot, question in MEANINGFUL:
        if slot in skip or _covered(slot, known) or (already and _SLOT_ASK[slot].search(already)):
            continue
        return SMS_MEANINGFUL[slot] if sms else question
    return ""


def asks_for_media(text: str) -> bool:
    """True when the text asks for photos or a video (a thanks for sent photos, or a reference to the listing's photos, is not an ask)."""
    return any(_is_media_ask(s) for s in _sentences(text))


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or "")) if s.strip()]


def _is_media_ask(sentence: str) -> bool:
    if not re.search(r"(?i)\b" + MEDIA + r"\b", sentence):
        return False
    if _THANKS.search(sentence) and "?" not in sentence:
        return False
    if _LISTING_REF.search(sentence) and not re.search(r"(?i)\b(?:send|share|more|additional|other than)\b", sentence):
        return False
    return bool(_REQUEST.search(sentence))


_ORPHAN = re.compile(r"(?i)^(?:that'?s all i need|that would help(?: a lot)?|that helps a lot|either works)[.!]?$")


def _drop_media_clause(sentence: str) -> str:
    """A question that asks two things ("Is it vacant, and could the seller send a video of each room?") keeps the non-media half."""
    if not sentence.rstrip().endswith("?"):
        return ""
    for part in re.split(r"(?i),?\s+(?:and|or)\s+(?=(?:could|can|would|any|a few|some|is|are|what|how|do|does)\b)", sentence.rstrip(" ?")):
        if not re.search(r"(?i)\b" + MEDIA + r"\b", part) and re.search(r"[a-z]", part, re.I) and len(part.split()) >= 3:
            keep = part.strip()
            if re.match(r"(?i)(?:thanks|thank you|great|perfect|ok|okay)\b", keep):
                continue
            return keep[:1].upper() + keep[1:] + "?"
    return ""


def strip_media_asks(text: str, *, known: Iterable[str] = (), already: str = "", sms: bool = False) -> str:
    """Remove every photo / video request sentence from `text` (greeting, signature and other lines untouched). When the result has no question
    left, add one meaningful question (unless every one is covered). Unchanged text is returned as is."""
    if not ENABLED or not text:
        return text
    lines = str(text).split("\n")
    changed = False
    out_lines: list[str] = []
    for line in lines:
        parts = re.split(r"(?<=[.!?])\s+", line)
        kept: list[str] = []
        for p in parts:
            if p.strip() and (_is_media_ask(p) or (changed and _ORPHAN.match(p.strip()))):
                changed = True
                half = _drop_media_clause(p)
                if half:
                    kept.append(half)
                continue
            kept.append(p)
        new = " ".join(k for k in kept if k is not None).rstrip()
        if line.strip() and not new.strip():
            out_lines.append("\u0000")                                 # a line that held only the ask: marks where the question goes
        else:
            out_lines.append(new)
    if not changed:
        return text
    body = "\n".join(out_lines)
    if "?" not in body.replace("\u0000", ""):
        q = meaningful_question(known, already=f"{already}\n{body}", sms=sms)
        if q:
            if "\u0000" in body:
                body = body.replace("\u0000", q, 1)
            else:
                body = _append_question(body, q)
    body = re.sub(r"\n?\u0000\n?", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    body = re.sub(r"[ \t]+\n", "\n", body)
    return body.strip("\n") if not str(text).endswith("\n") else body.rstrip("\n") + "\n"


def _append_question(body: str, q: str) -> str:
    """Put the question at the end of the first prose paragraph after the greeting (never after the signature)."""
    paras = body.split("\n\n")
    start = 1 if paras and re.match(r"(?i)^\s*(?:hi|hello|hey|dear)\b[^\n]{0,60},\s*$", paras[0]) else 0
    if start < len(paras):
        paras[start] = (paras[start].rstrip() + " " + q).strip()
    else:
        paras.append(q)
    return "\n\n".join(paras)


def online_line(known: Iterable[str] = (), *, has_buyer: bool = False, already: str = "", sms: bool = False) -> str:
    """What a reply says about seeing the house when the listing already shows photos: no request for photos or a video, the lockbox walk
    only when a cash buyer in that metro is on file (walkthrough_policy), then one question the listing doesn't answer."""
    lead = ("I've already gone through the listing photos, and my cash buyer can walk it on the lockbox if we agree on terms."
            if has_buyer else "I've already gone through the listing photos.")
    q = meaningful_question(known, already=already, sms=sms)
    return f"{lead} {q}".strip()
