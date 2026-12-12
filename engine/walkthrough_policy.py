"""v6.2c-2 item 1 (operator 2026-12-10, directly): the operator never offers or agrees to a LIVE walkthrough, FaceTime and every
other live video call included. A listing agent who asks about seeing the house gets one of two things, and nothing else:

- a RECORDED phone video (each room plus the roof, furnace, water heater and basement) sent whenever it's ready; or
- our cash buyer walks it on the lockbox, offered ONLY when a cash buyer in that metro is on file (no claim of a buyer we don't have).

`problems(text)` is the gate: `human_copy.lint` (every e-mail path, the reply engine, the sender's copy checks) and the SMS reservation
point (`sms_gateway`) refuse a message that proposes or agrees to FaceTime, a video call, a live walkthrough or a "video walkthrough" that
is not explicitly recorded. Physical attendance by the operator is the older rule, `human_copy.attendance_words`.
"""
from __future__ import annotations

import re
from typing import Any

VIDEO_ONLY_LINE = ("Could you send a short recorded phone video of each room plus the roof, furnace, water heater and basement? "
                   "That's all I need.")
VIDEO_OR_BUYER_LINE = ("Could you send a short recorded phone video of each room plus the roof, furnace, water heater and basement, "
                       "or would it be easier for my cash buyer to walk it on the lockbox?")
# 2026-12-12 (operator, Detroit threads): Michigan listing agents balk at "my cash buyer" before a contract (wholesaler pushback). On a
# seller-side thread in a SOFT_WALKER_STATES state the person who walks it is "my local investment partner" (true: the investor we'd sell or
# assign to is a partner on the deal), never a contractor (that would misstate who they are) and never "my cash buyer".
SOFT_WALKER_STATES = {"MI"}
SOFT_WALKER = "my local investment partner"


def walker(deal: dict[str, Any] | None = None) -> str:
    state = str((deal or {}).get("state") or "").strip().upper()
    return SOFT_WALKER if state in SOFT_WALKER_STATES else "my cash buyer"


def soften(text: str, deal: dict[str, Any] | None = None) -> str:
    """The seller-facing walker phrase for the deal's state ("my cash buyer" / "my buyer" -> "my local investment partner" in Michigan)."""
    if walker(deal) == "my cash buyer" or not text:
        return text
    return re.sub(r"(?i)\bmy (?:cash )?buyer\b(?!'?s? (?:list|numbers))", SOFT_WALKER, text)


VIDEO_THANKS = "Great, thank you. A recorded phone video sent here whenever it's ready is perfect."

# Live video in any form. "a recorded video walkthrough" is fine: only an UNrecorded "video walk(through)" reads as live.
LIVE_RE = re.compile(
    r"(?i)\bface[\s-]?time\b"
    r"|\bvideo\s+(?:call|chat|meeting|conference|tour)\b"
    r"|\b(?:zoom|skype|whatsapp|duo|google meet|teams)\s+(?:call|video|meeting|walk(?:-?through)?|tour)\b"
    r"|\blive\s+(?:video|walk(?:-?through)?|tour|stream|showing|feed)\b"
    r"|(?<!recorded )(?<!pre-recorded )\bvideo\s+walk(?:-?through|-?thru|\s+through)?\b"
    r"|\bvirtual\s+(?:walk(?:-?through)?|showing)\b(?!\s+(?:link|video|recording))"
    r"|\bwalk\s+(?:me|us)\s+through\s+(?:it|the (?:house|property|home))\s+(?:on|over)\s+(?:video|the phone|camera)\b"
)

_RECORDED_BEFORE = re.compile(r"(?i)\b(?:send|sending|sent|record|recorded|recording|upload|film|shoot|take|text|e-?mail)\b[^.?!]*$")


def live_words(*texts: str | None) -> str | None:
    """The first phrase in the texts that proposes or agrees to a live walkthrough / video call, or None."""
    for t in texts:
        for m in LIVE_RE.finditer(t or ""):
            before = (t or "")[max(0, m.start() - 40):m.start()]
            hit = m.group(0).lower()
            if hit.startswith("video") and re.search(r"walk|tour", hit) and _RECORDED_BEFORE.search(before):
                continue                                        # "send a video walk-through" / "record a video tour" = recorded
            return m.group(0)
    return None


STRICT = True        # v6.8: also refuse in-person / excuse wording and an unbooked "walkthrough confirmed" (fixtures before v6.8 pin it off)


def problems(text: str, *, deal: dict[str, Any] | None = None, now: Any = None, phone: str = "") -> list[str]:
    """Live-walkthrough wording always; with STRICT (v6.8) also the operator attending / accepting a showing time for himself, an
    invented excuse, and a booked / confirmed / "on the calendar" walkthrough claim when no walker or agent-confirmed slot is on record
    (checked against `deal`, or the deals this `phone` belongs to; with neither, only the attendance wording is checked)."""
    out: list[str] = []
    hit = live_words(text)
    if hit:
        out.append(f"live-walkthrough wording: {hit!r} (recorded video, or our cash buyer on the lockbox, only)")
    if STRICT:
        from engine import text_rules
        if why := text_rules.in_person_problem(text):
            out.append(why)
        if (deal is not None or phone) and (why := text_rules.booked_claim_problem(text, deal=deal, now=now, phone=phone)):
            out.append(why)
    return out


def line(deal: dict[str, Any] | None = None, *, has_buyer: bool | None = None, photos_online: bool | None = None,
         known: Any = (), already: str = "", sms: bool = False) -> str:
    """What every reply, Touch 2 and call script says about seeing the house. v6.7: when the listing already shows photos
    (engine/listing_media) no photo or video is requested; one question the listing doesn't answer goes instead."""
    if has_buyer is None:
        has_buyer = False
        if deal:
            try:
                from engine import walkthroughs
                has_buyer = walkthroughs.has_metro_buyer(deal)
            except Exception:                                   # noqa: BLE001 - an unreadable registry never claims a buyer
                has_buyer = False
    from engine import listing_media
    if photos_online is None:
        photos_online = listing_media.listing_has_photos(deal) if deal else False
    if photos_online and listing_media.ENABLED:
        return soften(listing_media.online_line(known, has_buyer=bool(has_buyer), already=already, sms=sms), deal)
    return soften(VIDEO_OR_BUYER_LINE, deal) if has_buyer else VIDEO_ONLY_LINE
