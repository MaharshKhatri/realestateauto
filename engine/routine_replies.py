"""Routine drafts leave the approval queue by themselves; everything else still waits for the operator.

A draft is routine only when EVERY sentence between the greeting and the sign-off is one of: a short thank-you, a question about media / occupancy /
repairs / comps, the fixed refundable-deposit or inspection-period terms, or a plain pass. No promise ("I'll come back today"), no number except the
deposit, no claim. It then goes through `auto_negotiator.send_reply(auto=True)`, so every send-time gate still applies. Also here: the e-mail-to-SMS
consent hook (someone who asks us to text them is marked SMS-permitted; a number that ever said STOP stays stopped)."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

MIN_AGE = timedelta(minutes=12)                  # never faster than a person would
MAX_AGE = timedelta(hours=36)
SAME_PERSON_GAP = timedelta(hours=4)
LIVE_FAST_LANE = True                              # v7.6: bypass 12m/4h cooldown when counterparty replied within 15m of our last reply

_DEPOSIT = re.compile(r"\$(?:500|1,000)(?=\s+(?:of\s+)?(?:refundable\s+)?(?:earnest|deposit|emd))", re.I)
_PROMISE = re.compile(r"(?i)\b(?:i will|i'll|i['’]ll|we will|we['’]ll|today|tonight|tomorrow|call you|cash buyer|partner|proof of funds|guarantee|assign\w*)\b")
_THANKS = re.compile(r"(?i)^(?:thanks|thank you)(?: so much)?(?: for (?:getting back to me|letting me know|the (?:details|reply|update|information)|your time))?"
                     r"(?: on [\w .'-]{3,40})?\.$|^understood\.$")
_ASK = re.compile(r"(?i)\b(?:video|photos?|pictures?|vacant|occupied|tenant|rent|lease|roof|furnace|hvac|plumbing|water heater|repairs?|condition|comps?|"
                  r"comparable sales|basement|foundation)\b")
_TERMS = re.compile(r"(?i)^(?:if (?:title and )?(?:the )?numbers (?:line up|work), )?(?:my terms (?:are|would be) )?(?:\$(?:500|1,000) )?refundable earnest money"
                    r"(?: to (?:the|a) title company)?,?(?: (?:and )?a 10[ -]business[ -]day inspection period)?\.$")
_PASS = re.compile(r"(?i)^(?:i['’]m going to pass|i am going to pass|i['’]m going to step back|i can['’]?t get to (?:that|the seller['’]s) (?:number|price))"
                   r"[^$\d]{0,80}\.$|^if (?:that changes|you get [^$\d?]{0,80}), (?:please keep me in mind|i['’]d be glad to look)\.$")
_THEIR_RISK = re.compile(r"(?i)\$|\b\d{2,3}\s?k\b|\b\d{1,3},\d{3}\b|\b(?:offer|price|net|accept\w*|agree\w*|contract|sign|attorney|lawyer|deposit|earnest|"
                         r"proof of funds|call me|text me|showing|walk ?through|schedule|assign\w*|wholesal\w*)\b")


def sentences(body: str) -> list[str]:
    lines = body.strip().splitlines()
    if lines and re.match(r"(?i)^(?:hi|hello)\b[^\n]{0,40},$", lines[0].strip()):
        lines = lines[1:]
    for i, line in enumerate(lines):
        if re.match(r"(?i)^(?:thanks|thank you|best|regards),?$", line.strip()):
            lines = lines[:i]
            break
    text = " ".join(x.strip() for x in lines if x.strip())
    return [s for s in re.split(r"(?<=[.?!])\s+", text) if s]


HUMAN_ONLY = True


def routine_problem(item: dict[str, Any]) -> str | None:
    """None when the queued draft may go by itself, else why not."""
    if item.get("status") != "pending" or item.get("kind") == "escalation" or item.get("mode") == "shadow":
        return "not a waiting draft"
    body = str(item.get("body") or "")
    if item.get("buy_box_reply") and item.get("folder") == "inbox":   # v6.0 item 12: the fixed, price-free first-look answer to a buy box
        from engine import anthropic_dispo_brain as brain
        return None if _first_look_only(body, brain) else "buy-box answer was edited"
    if item.get("track") == "partner" or item.get("folder") != "inbox" or not item.get("state"):
        return "partner thread, Spam folder or unknown state"
    parts = sentences(body)
    if not parts:
        return "no draft"
    useful = passing = False
    for s in parts:
        if _PASS.match(s):
            useful = passing = True
        elif _TERMS.match(s):
            useful = True
        elif s.endswith("?") and _ASK.search(s) and not re.search(r"[$\d]", s) and not _PROMISE.search(s):
            useful = True
        elif not _THANKS.match(s):
            return "a sentence outside the routine list"
    if not useful:
        return "nothing but thanks"
    theirs = str(item.get("their") or "")
    top = re.split(r"\n\s*(?:On .{0,160}wrote:|>|From: )", theirs)[0][:600]
    if not passing and (_THEIR_RISK.search(top) or "?" in top):
        return "their message needs a decision or asks something"
    return None


_FIRST_LOOK = ("I've saved your buy box and will give you first look at any match this week.", "What cell should I use for instant deal sheets?",
               "What email should I use for instant deal sheets?", "Reply with your preferred channel for deal sheets.")


def _first_look_only(body: str, brain: Any = None) -> bool:
    parts = sentences(body)
    return bool(parts) and all(p in _FIRST_LOOK for p in parts) and "$" not in body


def _sent_log(na: Any) -> list[dict[str, Any]]:
    try:
        raw = json.loads(Path(na.LOG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return raw if isinstance(raw, list) else list(raw.get("sends") or [])


def release(now: Any, *, io: Any, st: dict[str, Any], idx: Any, out: dict[str, int]) -> None:
    """Send at most one routine draft per pass."""
    from engine import auto_negotiator as an                                   # noqa: PLC0415 - auto_negotiator calls this module
    na = an._na()
    for item in an.load_approvals()["items"]:
        if routine_problem(item):
            continue
        created = na.parse_iso(item.get("created"))
        inb = an.inbound_from_approval(item)
        sent_to = [e for e in _sent_log(na) if str(e.get("to") or "").lower() == inb.sender and e.get("kind") == "reply"
                   and (when := na.parse_iso(e.get("timestamp"))) is not None]
        is_live_session = LIVE_FAST_LANE and any(0 <= (inb.date.astimezone(when.tzinfo) - when).total_seconds() <= 900 for e in sent_to if (when := na.parse_iso(e.get("timestamp"))))
        if created is None or (not is_live_session and not MIN_AGE <= now - created <= MAX_AGE) or (is_live_session and now - created > MAX_AGE):
            continue
        recent = [] if is_live_session else [e for e in sent_to if (when := na.parse_iso(e.get("timestamp"))) is not None and now - when < SAME_PERSON_GAP]
        if recent:
            continue
        if HUMAN_ONLY and st.get("ai_human_only"):              # v8.2.10: a manual takeover is never auto-sent, routine or not
            from engine import ai_negotiator                                        # noqa: PLC0415
            rec = idx.relate(inb)
            if ai_negotiator.human_only_hit(st, an.thread_key(rec, inb), rec, str(item.get("street") or "")):
                out["routine_human_only"] = out.get("routine_human_only", 0) + 1
                continue
        if any(m.human and m.sender == inb.sender and m.date > inb.date for m in io.fetch(inb.mailbox, "inbox", 3, relevant=lambda i: i["sender"] == inb.sender)):
            continue                                                            # they wrote again: the newer message decides
        res = an.send_reply(inb, item["body"], io=io, st=st, idx=idx, now=now, auto=True, scenario="ROUTINE", state=item.get("state"),
                            price_ok=bool(_DEPOSIT.search(item["body"])) and "$" not in _DEPOSIT.sub("", item["body"]))
        if res.ok:
            an.update_approval(item["id"], status="sent", decided=na.utc_iso(), sent_message_id=res.message_id, note="routine auto-send")
            out["routine_sent"] = out.get("routine_sent", 0) + 1
            return
        if res.ambiguous:
            an.update_approval(item["id"], status="unconfirmed", decided=na.utc_iso(), sent_message_id=res.message_id)
            return


# -- e-mail -> SMS consent ----------------------------------------------------------------------------------------------------------------
_ASKS_TEXT = re.compile(r"(?i)\b(?:(?:please |pls )?(?:text|sms) (?:me|us)|send (?:me|us) a text|(?:best|easiest|easier) to text(?: me)?|(?:reach|contact) me (?:by|via) text|i prefer texts?)\b")
_NEGATED = re.compile(r"(?i)\b(?:do not|don['’]?t|never|stop|no)\s+(?:\w+\s+){0,2}(?:text|sms)")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?(\d{3})[\s.\-]?(\d{4})(?!\d)")
_ZONES = {"TX": "America/Chicago", "TN": "America/Chicago", "AL": "America/Chicago", "WI": "America/Chicago", "IL": "America/Chicago", "MI": "America/Detroit",
          "IN": "America/Indiana/Indianapolis"}


def text_request_number(core: str, full: str) -> str | None:
    """The number to text, only when they plainly ask for a text: the one in their own words, else the one cell / only number in their signature."""
    asked = _ASKS_TEXT.search(core)
    if not asked or _NEGATED.search(core):
        return None
    near = {"".join(m.groups()) for m in _PHONE.finditer(core)}
    if len(near) == 1:
        return "+1" + near.pop()
    own = re.split(r"\n\s*(?:On .{0,160}wrote:|>|From: )", full)[0]
    cells = {"".join(m.groups()) for m in _PHONE.finditer(own) if re.search(r"(?i)\b(?:c|cell|mobile|m)\b\s*[:.\-]?\s*$", own[max(0, m.start() - 12):m.start()])}
    every = {"".join(m.groups()) for m in _PHONE.finditer(own)}
    pick = cells if len(cells) == 1 else every if len(every) == 1 else set()
    return "+1" + pick.pop() if pick else None


def record_sms_consent(core: str, full: str, *, state: str, message_id: str, ledger: Any = None) -> bool:
    phone = text_request_number(core, full)
    if not phone:
        return False
    from engine import sms_gateway as sms                                       # noqa: PLC0415
    ledger = ledger or sms.ComplianceLedger(Path(sms.SMSGatewayConfig.from_env().state_dir) / "sms_compliance.db")
    if ledger.is_suppressed(phone):
        return False
    ledger.upsert_contact(sms.SMSContact(phone=phone, timezone=_ZONES.get((state or "").upper(), "America/New_York"), sms_permitted=True,
                                         consent_source=f"email_request:{message_id}"[:200]))
    return True
