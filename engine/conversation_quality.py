"""v8.2.17 (2026-12-19): conversation-quality checks for every automated reply.

Written after an agent replied that he was uneasy about our AI communications and asked for a call. These checks run on the WHOLE
thread (our sent messages and theirs) before anything goes out by itself. A reply that fails any check is not sent: it waits for the
operator. The checks are:

 1. the complete conversation was read (the caller says so; a missing or partial history fails closed);
 2. no question the thread already asked or answered (`zero_reask` facts + the question topics we already sent);
 3. no request for property information while they are waiting for our price or decision;
 4. promises we made ("I'll send ... Monday") are tracked with their deadline (`promises`);
 5. no promise of an offer or an update the workflow can't deliver ("I'll get back to you today", "offer will follow");
 6. one concise message: at most 3 questions and 110 words;
 7. a person who asks for a human or a call, objects to automation or sounds frustrated is human-only from then on (`human_required`);
 8. never a claim that we personally inspected, reviewed, called, visited or verified something;
 9. their tentative statements stay tentative: no "you confirmed" unless they confirmed it;
10. no reply whose only content is an acknowledgment;
11. a business purpose (a question or a concrete next step), and no third automated reply in a row with nothing new from them;
12. suppression, operator-only and approval gates are not here: they stay in `auto_negotiator.check_reply` / `send_smtp`, which still run.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

ENABLED = os.environ.get("CONVERSATION_QUALITY", "on").strip().lower() not in ("0", "off", "false", "no")
HUMAN_STOP = os.environ.get("CQ_HUMAN_STOP", "on").strip().lower() not in ("0", "off", "false", "no")
MAX_QUESTIONS = 3
MAX_WORDS = 110
MAX_UNANSWERED_AUTOMATED = 2

# -- 7. a human, a call, an objection to automation, frustration ---------------------------------------------------------------------
_AUTOMATION = re.compile(
    r"(?i)\b(?:(?:your|ur|the|these|this|an?)\s+)?(?:ai|a\.i\.|artificial intelligence|chat\s*gpt|chat\s*bot|bot|robot|auto(?:mated|mation)|"
    r"computer[- ]generated|form (?:e-?mails?|letters?)|canned (?:responses?|e-?mails?)|template(?:d)? (?:responses?|e-?mails?))\b"
    r"(?=[^.?!\n]{0,80}\b(?:communicat\w*|e-?mails?|messages?|responses?|replies|repl(?:y|ying)|texts?|writing|sending|generated|written|"
    r"concern\w*|uncomfortable|bother\w*|not (?:ok|okay|comfortable)|don'?t (?:like|appreciate)|stop|weird|off[- ]putting|impersonal)\b)"
    r"|(?i:\b(?:concern\w*|uncomfortable|not comfortable|bother\w*|don'?t (?:like|appreciate)|unprofessional)\b[^.?!\n]{0,80}\b(?:ai|a\.i\.|automat\w*|bot|robot|"
    r"chat\s*gpt|computer[- ]generated)\b)")
_CALL = re.compile(r"(?i)\b(?:(?:please|pls|can you|could you|would you|just)\s+)?(?:give me a (?:call|ring)|call me|phone me|ring me)\b(?!\s*[:|\-]\s*\(?\+?\d)"
                   r"|\b(?:can|could|should) we (?:talk|speak|chat|get on (?:a|the) (?:call|phone))\b|\b(?:hop|jump|get) on (?:a|the) (?:call|phone)\b"
                   r"|\b(?:prefer|rather|like) (?:to )?(?:a )?(?:call|talk(?:ing)? (?:on the phone|live|directly)|speak(?:ing)? (?:on the phone|directly))\b"
                   r"|\bphone call\b|\b(?:call|talk) (?:me|us)? ?(?:directly|live)\b|\bwhat(?:'s| is) (?:a )?good (?:number|time) to (?:call|reach)\b")
_FRUSTRATION = re.compile(r"(?i)\b(?:frustrat\w*|annoy\w*|irritat\w*|ridiculous|waste of (?:my )?time|wasting (?:my )?time|(?:i|we) (?:already|just) "
                          r"(?:told|answered|said|sent|explained)|as i (?:said|mentioned|told you)|asked (?:and answered|this already)|same question|"
                          r"read (?:my|the) (?:e-?mail|message)|did you (?:even )?read|not (?:reading|listening)|enough with|stop asking)\b|\bagain\?")


def human_required(text: str) -> str:
    """Why this message needs a person from now on ("" when it doesn't): a human / call request, an objection to automation, frustration."""
    body = str(text or "")
    if not body.strip():
        return ""
    from engine import sms_handoff                                         # noqa: PLC0415 - "transfer me to a human", "are you a bot"
    if (hit := sms_handoff.trigger(body)):
        return f"asked for a person: {hit[:60]}"
    if (m := _AUTOMATION.search(body)):
        return f"objected to automated messages: {m.group(0)[:60]}"
    if (m := _CALL.search(body)):
        return f"asked for a call: {m.group(0)[:60]}"
    if (m := _FRUSTRATION.search(body)):
        return f"sounded frustrated: {m.group(0)[:60]}"
    return ""


# -- the draft checks ------------------------------------------------------------------------------------------------------------------
_WAITING_ON_US = re.compile(r"(?i)\b(?:what(?:'s| is| are)\s+(?:your|ur)\s+(?:best\s+|highest\s+)?(?:offer|number|price|decision)|(?:make|send|submit|write)\s+"
                            r"(?:me |us )?(?:an|your|a written)\s+offer|waiting (?:on|for) (?:your|an?) (?:offer|number|price|decision|answer|response)|"
                            r"let (?:me|us) know (?:your|what you) (?:offer|number|think|decide|decision)|(?:are|r) you (?:interested|in|going to (?:offer|move))|"
                            r"(?:do|did) you (?:want|still want) (?:it|to (?:move forward|offer|proceed))|ready to (?:move forward|proceed)|"
                            r"what do you (?:think|want to do)|your (?:decision|thoughts)\??|put (?:in )?an offer|any (?:offer|interest)\b)")
_INFO_ASK = re.compile(r"(?i)\b(?:photos?|pictures?|video|vacant|occupied|tenant|lease|rent|roof|furnace|hvac|plumbing|electrical|water heater|foundation|"
                       r"condition|repairs?|basement|taxes|water bills?|blight|square (?:feet|footage)|sq\.? ?ft|beds?|baths?|timeline|net|motivat\w*|"
                       r"driving the sale|other offers|offers so far|disclosures?)\b")
_PROMISE_UNDELIVERABLE = re.compile(
    r"(?i)\b(?:i(?:'ll| will| am going to|'m going to)|we(?:'ll| will| are going to)|let me)\s+(?:\w+\s+){0,3}?(?:get back to you|come back to you|"
    r"circle back|follow up with (?:an? )?(?:offer|number|update)|send (?:you )?(?:an? |the |my )?(?:offer|number|loi|written offer|update|proof|contract)|"
    r"have (?:an? |the |my )?(?:offer|number|answer|update)|update you|run (?:the|it|my) (?:numbers|comps)|read it carefully)"
    r"|\b(?:offer|number|loi|update|written offer|proof of funds)\s+(?:will|is going to)\s+(?:follow|come|be (?:sent|coming|on its way))\b"
    r"|\b(?:by|before|later) (?:today|tonight|tomorrow|end of (?:the )?day|eod|monday|tuesday|wednesday|thursday|friday|this week)\b")
_PERSONAL_CLAIM = re.compile(
    r"(?i)\b(?:i|we)(?:'ve| have|'d| had)?\s+(?:just\s+|already\s+|personally\s+|carefully\s+)?(?:inspected|reviewed|looked (?:at|over|through)|gone (?:through|over)|"
    r"went (?:through|over)|walked|toured|visited|drove (?:by|past)|been (?:to|by|inside)|called|spoke (?:to|with)|talked (?:to|with)|verified|checked|"
    r"confirmed|ran (?:the )?(?:numbers|comps)|pulled (?:the )?comps|analy[sz]ed|studied|seen (?:the|it|inside))\b"
    r"|\b(?:after|from) (?:reviewing|looking (?:at|over|through)|going (?:through|over)|inspecting|visiting|walking|my (?:review|inspection|visit|walkthrough|call))\b")
_CONFIRM_CLAIM = re.compile(r"(?i)\b(?:(?:you|the seller|seller|the owner|owner|they|he|she) (?:confirmed|verified|agreed)|as (?:you )?confirmed|confirmed that|since (?:it(?:'s| is)|you said it(?:'s| is))|"
                            r"given that (?:it(?:'s| is)|the (?:roof|furnace|house|property)))\b")
_TENTATIVE = re.compile(r"(?i)\b(?:i think|i believe|probably|maybe|might|may be|should be|not sure|i'?m not certain|i guess|possibly|could be|"
                        r"i'?ll (?:check|ask|find out)|let me (?:check|ask|find out)|tbd|to be confirmed|unconfirmed|approximately|around|about|roughly)\b")
_THEIR_CONFIRM = re.compile(r"(?i)\b(?:confirm(?:ed)?|verified|yes,? (?:it is|it's|they are)|definitely|for sure)\b")
_ACK_ONLY = re.compile(r"(?i)^\W*(?:(?:thanks|thank you)(?: so much| very much| again)?(?: for [^.?!]{0,60})?|got it|understood|noted|sounds good|"
                       r"appreciate (?:it|you|the update)|will do|great|perfect|ok(?:ay)?)\W*$")


def _body(draft: str) -> str:
    lines = [x for x in str(draft or "").strip().splitlines()]
    if lines and re.match(r"(?i)^\s*(?:hi|hello|hey|dear)\b[^\n]{0,40},\s*$", lines[0]):
        lines = lines[1:]
    for i, line in enumerate(lines):
        if re.match(r"(?i)^\s*(?:thanks|thank you|best|regards|sincerely|cheers),?\s*$", line):
            lines = lines[:i]
            break
    return " ".join(x.strip() for x in lines if x.strip())


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.?!])\s+", text) if s.strip()]


@dataclass
class Msg:
    """One message in the thread, oldest first. `ours` = we sent it; `automated` = the desk (not the operator) wrote it."""
    text: str
    ours: bool
    at: datetime | None = None
    automated: bool = False


@dataclass
class Review:
    ok: bool
    problems: list[str] = field(default_factory=list)
    human: str = ""
    promises: list[dict[str, str]] = field(default_factory=list)


def review(draft: str, thread: Iterable[Msg] | None, *, history_complete: bool, facts: dict | None = None, listing: str = "",
           workflow_can_deliver: bool = False, now: datetime | None = None) -> Review:
    """All the checks above for one automated draft. `thread` is the WHOLE conversation, oldest first, and must end with their latest message.
    `history_complete` False (a partial or failed read) always fails: we never answer on half a conversation."""
    problems: list[str] = []
    msgs = list(thread or [])
    body = _body(draft)
    if not history_complete or not msgs:
        problems.append("conversation_not_fully_read")
    theirs = [m for m in msgs if not m.ours]
    latest = theirs[-1].text if theirs else ""
    why_human = human_required(latest)
    if not why_human:
        for m in theirs[:-1]:                                              # an earlier request for a person still stands
            if (why_human := human_required(m.text)):
                break
    if why_human:
        problems.append("human_required")
    if not body:
        problems.append("empty_reply")
        return Review(False, problems, why_human)
    if _ACK_ONLY.match(body) or all(_ACK_ONLY.match(s) for s in _sentences(body)):
        problems.append("acknowledgment_only")
    questions = [s for s in _sentences(body) if s.endswith("?")]
    if not questions and not re.search(r"(?i)\b(?:attached|here is|here are|the (?:address|answer) is)\b", body):
        problems.append("no_business_purpose")
    if len(questions) > MAX_QUESTIONS or len(body.split()) > MAX_WORDS:
        problems.append("not_concise")
    if _PERSONAL_CLAIM.search(body):
        problems.append("claims_personal_review")
    if _PROMISE_UNDELIVERABLE.search(body) and not workflow_can_deliver:
        problems.append("undeliverable_promise")
    if _CONFIRM_CLAIM.search(body) and theirs and not _THEIR_CONFIRM.search(" ".join(m.text for m in theirs)):
        problems.append("tentative_made_fact")
    elif _CONFIRM_CLAIM.search(body) and _TENTATIVE.search(latest):
        problems.append("tentative_made_fact")
    # 2. never re-ask: facts they gave (any channel the caller passed) and topics we already asked
    from engine import zero_reask                                           # noqa: PLC0415
    if zero_reask.reask(body, (m.text for m in theirs), facts, listing):
        problems.append("reasks_answered_question")
    ours_before = [m for m in msgs if m.ours]
    asked_before = _topics(" ".join(m.text for m in ours_before))
    if asked_before & _topics(" ".join(questions)):
        problems.append("repeats_our_question")
    # 3. they wait for our price / decision: no more property questions
    if _WAITING_ON_US.search(latest) and any(_INFO_ASK.search(q) for q in questions):
        problems.append("asks_info_while_they_wait_on_us")
    # 11. progress: two automated messages since their last word and nothing new from them
    tail = 0
    for m in reversed(msgs):
        if not m.ours:
            break
        tail += 1 if m.automated else 0
    if tail >= MAX_UNANSWERED_AUTOMATED:
        problems.append("no_progress")
    return Review(not problems, list(dict.fromkeys(problems)), why_human, promises_in(body, now))


_TOPIC_WORDS = {
    "occupancy": r"vacant|occupied|tenant|lease|anyone living",
    "systems": r"roof|furnace|hvac|water heater|plumbing|electrical|foundation|mechanicals",
    "media": r"photos?|pictures?|video",
    "net": r"\bnet\b|bottom line|lowest|seller (?:need|want|take)",
    "timeline": r"timeline|how soon|closing date|close by",
    "motivation": r"driving the sale|motivat|why (?:are|is) (?:they|the seller) selling",
    "offers": r"other offers|offers so far|any offers",
    "status": r"still available|still active|current status|under contract",
    "inventory": r"other (?:listings|properties|houses|deals)|anything else",
    "liens": r"water bills?|taxes|blight|liens?",
}


def _topics(text: str) -> set[str]:
    return {t for t, rx in _TOPIC_WORDS.items() if re.search(rx, text or "", re.I)}


# -- 4. promises and their deadlines ---------------------------------------------------------------------------------------------------
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_PROMISE_SENTENCE = re.compile(r"(?i)\b(?:i(?:'ll| will)|we(?:'ll| will)|i am going to|i'm going to)\b[^.?!]{3,140}[.?!]?")


def promises_in(text: str, now: datetime | None = None) -> list[dict[str, str]]:
    """Every promise in our text with its deadline (an ISO date when the text names a day, else "")."""
    out = []
    for m in _PROMISE_SENTENCE.finditer(str(text or "")):
        phrase = m.group(0).strip()
        out.append({"promise": phrase[:160], "due": _due(phrase, now)})
    return out


def _due(phrase: str, now: datetime | None) -> str:
    if now is None:
        return ""
    low = phrase.lower()
    if re.search(r"\b(?:today|tonight|end of (?:the )?day|eod)\b", low):
        return now.date().isoformat()
    if "tomorrow" in low:
        return (now + timedelta(days=1)).date().isoformat()
    for i, day in enumerate(_DAYS):
        if day in low:
            ahead = (i - now.weekday()) % 7 or 7
            return (now + timedelta(days=ahead)).date().isoformat()
    if "this week" in low:
        return (now + timedelta(days=(4 - now.weekday()) % 7)).date().isoformat()
    return ""


def record_promises(st: dict, key: str, text: str, now: datetime) -> int:
    """Keep each promise we sent on a thread (state key `promises`), so the operator's digest can show what is owed and when."""
    found = promises_in(text, now)
    if not found:
        return 0
    rows = st.setdefault("promises", {}).setdefault(key, [])
    for p in found:
        rows.append({**p, "made": now.isoformat(), "kept": False})
    del rows[:-20]
    return len(found)


def open_promises(st: dict, now: datetime) -> list[dict[str, str]]:
    """Promises not marked kept, oldest due first; `overdue` when the deadline passed."""
    out = []
    for key, rows in (st.get("promises") or {}).items():
        for p in rows:
            if p.get("kept"):
                continue
            due = p.get("due") or ""
            out.append({"thread": key, **p, "overdue": bool(due and due < now.date().isoformat())})
    return sorted(out, key=lambda p: p.get("due") or "9999")
