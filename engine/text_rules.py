"""v6.0 items 8 and 10: text rules shared by the SMS brain and the operator's own sms_send CLI.

    IN_PERSON      a draft that proposes or accepts an in-person meeting, or the operator attending (100% virtual: CLAUDE.md)
    BOOKED_CLAIM   a draft that says a walkthrough is booked / confirmed / scheduled; allowed only when state has one (walk_booked)
    bare_no        an inbound that is only "No" (a pass: log it, send nothing)
    sms_stuck      every drafted text was refused: one [SMS-STUCK] e-mail with the reasons and a suggested text
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from typing import Any

LOGGER = logging.getLogger(__name__)

IN_PERSON = re.compile(
    r"\b(?:meet(?:ing)? (?:you|up|in person|at (?:the )?(?:house|property|home|place))|in[- ]person|face[- ]to[- ]face|"
    r"(?:I|I'll|I will|I can|I could|I'd|we'll|we will|we can) (?:come|stop|swing|drop|head|drive) (?:by|over|out|to)|"
    r"(?:I|I'll|I will|I can|I'd) (?:be|meet you) (?:there|at the (?:house|property|showing))|"
    r"(?:I|I'll|I will|I can) (?:attend|walk (?:it|the (?:house|property)) myself|see (?:it|the (?:house|property)) myself)|"
    r"see you (?:there|at the (?:house|property|showing))|grab (?:a )?coffee)\b", re.I)
BOOKED_CLAIM = re.compile(
    r"\b(?:walk[- ]?through|showing|walk)\b[^.?!\n]{0,30}\b(?:is |are |has been |was )?(?:booked|confirmed|scheduled|set(?: up)?|locked in|on the calendar)\b|"
    r"\b(?:booked|confirmed|scheduled|set up|locked in)\b[^.?!\n]{0,20}\b(?:the |a |your |our )?(?:walk[- ]?through|showing)\b", re.I)
_BARE_NO = re.compile(r"^(?:no|nope|nah|no thanks?|no thank you|no sir|no ma'?am)[\s.!]*$", re.I)


def bare_no(text: str) -> bool:
    """Only "No" (or "Nope", "No thanks"), nothing else: a pass. A "No" with anything after it is read like any reply."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    return len(lines) == 1 and bool(_BARE_NO.match(lines[0]))


def walk_booked(deal: dict[str, Any] | None, now: datetime) -> bool:
    """A walkthrough is in state: a booked walker (engine/walkthroughs), a buyer's booked slot, or a confirmed SMS slot."""
    deal = deal or {}
    if deal.get("sms_walkthrough_confirmed") and deal.get("sms_walkthrough_slot"):
        return True
    if any(b.get("booked_slot") for b in (deal.get("buyers") or {}).values() if isinstance(b, dict)):
        return True
    try:
        from engine import reply_brain
        return bool(reply_brain.booked_walker(deal, now))
    except Exception:                                                # noqa: BLE001 - unreadable = not booked
        return False


SAFE_SUGGESTION = "Thanks for the update. What would the seller need to net on an as-is cash close?"


def suggestion(deal: dict[str, Any] | None, inbound: str) -> str:
    """A safe text the operator can send by hand: no price, no meeting, no claim."""
    if re.search(r"\b(?:offer|number|price|how much)\b", inbound or "", re.I):
        return "Thanks. Before I put a number in writing, what does the seller need to net on an as-is cash close?"
    if re.search(r"\blicen[cs]ed?\b|\b(?:agent|realtor|broker)\?", inbound or "", re.I):
        return "I'm not a licensed agent; I'm buying for myself or an investment partner. What would the seller need to net as-is?"
    if re.search(r"\b(?:proof of funds|pof)\b", inbound or "", re.I):
        return "Proof of funds comes with the signed purchase agreement; earnest money goes to title within 3 business days."
    return SAFE_SUGGESTION


FALLBACK_TEXTS = (
    "Thanks for getting back to me. Is it vacant or occupied, and could the seller send a short recorded phone video of each room?",
    "Thanks. Could you send a few interior photos or a short recorded video, and the seller's timeline?",
)


FALLBACK_TEXTS_ONLINE = (                        # v6.7: the listing already shows photos: what the photos don't show instead
    "Thanks for getting back to me. Is it vacant or occupied, and what's the seller's timeline?",
    "Thanks. Anything the listing doesn't show, like roof, furnace or water heater age, or foundation issues?",
)


def fallback_texts(deal: dict[str, Any] | None, inbound: str) -> list[str]:
    """v6.2c-4: price-free texts tried, in order, when every drafted answer was refused (the first one the gates pass is sent)."""
    from engine import listing_media
    extra = FALLBACK_TEXTS_ONLINE if listing_media.listing_has_photos(deal) else FALLBACK_TEXTS
    return list(dict.fromkeys([suggestion(deal, inbound), SAFE_SUGGESTION, *extra]))


def sms_stuck(deal: dict[str, Any] | None, inbound: str, reasons: list[str], now: datetime) -> bool:
    deal = deal or {}
    label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or str(deal.get("id") or "a text thread")
    phone = str(deal.get("agent_phone") or deal.get("sms_seller_number") or "")
    text = suggestion(deal, inbound)
    send = f'python scripts/sms_send.py --to {phone or "<their number>"} --body "{text}"' + (f" --deal {deal.get('id')}" if deal.get("id") else "")
    body = (f"{label}: every drafted text was refused, so nothing went out.\n\nTheir message:\n{(inbound or '')[:600]}\n\n"
            "Why each draft was refused:\n" + "\n".join(f"- {r}" for r in dict.fromkeys(reasons)) +
            f"\n\nSuggested text (no price, no meeting, no claim):\n{text}\n\nSend it with every gate applied:\n{send}")
    try:
        from engine import desk_alerts
        key = hashlib.sha256(f"{label}|{inbound}".encode()).hexdigest()[:10]
        return bool(desk_alerts.emit("SMS-STUCK", f"{label} ({key})", body))
    except Exception:                                                # noqa: BLE001 - an alert never stops the brain
        LOGGER.warning("SMS-STUCK alert failed for %s", label)
        return False
