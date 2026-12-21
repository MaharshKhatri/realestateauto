"""Grounded replies to signed Telnyx messages, using the shared deal desk."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

from engine import send_lockdown
from engine import fact_ledger, walkthrough_policy
from engine import text_rules
from engine import (
    ai_negotiator, anthropic_client as ac, anthropic_dispo_brain as brain, deal_ledger as ledger, deal_signals,
    deal_underwriting, desk_alerts, desk_state, media_analyzer, offer_letter, outreach_policy, photo_packer, seller_net, sms_copy, walkthroughs, zero_reask,
    sms_transport as transport,
)
from engine.sms_gateway import InboundMessage, classify_inbound_text

LOGGER = logging.getLogger(__name__)
CREATIVE_NOVATION_PIVOT_V78 = True

PRINCIPAL_LINE = "I'm an investor buying as a principal and I close through a local title company."
LICENSE_LINE = "I'm not a licensed agent; I'm buying for myself or an investment partner."
SELLER_NET_ASK = ("Understood, the seller is firm on price. What's the lowest number the seller needs to net on an as-is cash close, "
                  "so I only come back with a price that works?")
NO_DEAL = re.compile(r"\b(?:don'?t|do not|doesn'?t) have (?:a|any|anything|one)\b[^.?!\n]{0,30}\b(?:deal|deals|today|right now|now|that fits)\b|"
                     r"\bno deals? (?:today|right now|at the moment|available)\b|\bnothing (?:today|right now|available)\b", re.I)
SMS_TERMS = ("Reply Confirmed if you'll work through Khatri Acquisitions on this deal and won't contact "
             "the seller or listing agent directly.")
EMAIL = re.compile(r"\b[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
UNAVAILABLE = re.compile(
    r"\b(?:already |currently )?(?:under contract|in escrow)\b|\b(?:is|went) (?:pending|under contract)\b", re.I
)
PHOTOS = re.compile(r"\b(?:photos?|pics?|pictures?|packets?|deal sheets?|comps)\b", re.I)
ADDRESS_REQUEST = re.compile(
    r"\b(?:(?:send|text|share|give|what(?:'s| is))\s+(?:me\s+)?(?:the\s+)?(?:street\s+)?address|street\s+address|exact\s+address|"
    r"where\s+is\s+(?:the\s+)?(?:property|house|home|it)|details\s+on\s+\d{5})\b",
    re.I,
)
PRICE = re.compile(r"\$\s*[\d,.]+(?:k|m)?", re.I)


@dataclass
class Reply:
    options: tuple[str, ...]
    deal_id: str = ""
    terms: bool = False
    packet_email: str = ""
    counter: int | None = None
    request_booking: bool = False
    confirm_booking: bool = False
    walkthrough_confirmed: bool = False
    offer_email: str = ""
    offer_price: int | None = None
    emailed: bool = False
    packet_first: bool = False          # v7.4: e-mail the packet before the text, then confirm it in the text
    nudge: bool = False                 # v7.4: the one "reply Confirmed" ask after a casual yes
    disclosed: bool = False             # v7.7.1: confirmed-buyer street address release skips model hallucination
    buy_box_ack: bool = False           # v7.7.1: clean bow-out acknowledging buy-box exclusion pass


# v7.4 (Dec 12, 21:07Z [UNANSWERED]): a confirmed buyer who texts an e-mail address gets the packet by e-mail and a confirming text; a buyer
# who answers the non-circumvention ask casually ("Sure thing") gets ONE "reply Confirmed" ask; the conversation gate is checked while the
# text is chosen (it used to refuse only at the reservation point, after every fallback had been passed over, and the thread went silent).
PACKET_ON_EMAIL = True
CONFIRM_NUDGE = True
CONVERSATION_PRECHECK = True
CASUAL_YES = re.compile(r"^\W*(?:sure(?: thing)?|yes|yeah|yea|yep|yup|ok(?:ay)?|k|sounds good|absolutely|definitely|of course|for sure|"
                        r"will do|i'?m in|interested|deal|agreed?|i agree|no problem|np|got it|perfect|great)\b[\s!.,\w']{0,40}$", re.I)
CONFIRM_NUDGE_TEXT = "Great. Please reply with the single word Confirmed and I'll text you the address right away."
CONFIRM_NUDGE_ALT = "Thanks. Just reply Confirmed and I'll send you the address right away."
PACKET_SENT_TEXT = "Got it, the property details are in your inbox now. Let me know what you think once you've had a look."
PACKET_PENDING_TEXT = "Got it, thanks. I'm putting the property details together and will email them to you shortly."

STUCK_TEMPLATE_SEND = True                                       # v6.2c-4: a stuck thread gets a template text, never only an alert
SAFE_CONTEXT_FALLBACK = True                                     # v7.6: context-aware fallback options when model draft fails
STUCK_BUYER_FALLBACK = True                                      # v7.6: safe redacted fallback for buyer threads too
CONTRACT_COPY_V78 = True                                         # v7.8: UC buyer copy states contract price/ARV/rehab/HUD (no 'early lead' or $25K band)
BUYER_OPTIN_V78 = True                                           # v7.8: never ask 'Reply YES' opt-in hoops after buyer requests deals
WALKTHROUGH_NO_GHOST_V78 = True                                  # v7.8: never ghost walkthrough agents even on DEAD/booked deals
MLS_ANTI_CIRC_V78 = True                                         # v7.8: omit reverse-searchable sqft+ZIP+beds combo before UNDER_CONTRACT
ANSWER_FIRST = True                                              # v6.8: answer their direct question first (fixtures before v6.8 pin it off)
REDRAFT = True                                                   # v6.8: a refused AI text is redrafted by the model before any template
ANCHOR_AFTER_CONFIRM = True                                      # v8.1.1: a buyer's "Confirmed" + follow-ups stay on the deal we pitched
HONEST_BUYER_PRICE = True                                        # v8.1.1: buyer texts carry our real target price, never a fake spread
ANCHOR_DAYS = 14
CONFIRM_ROUTES_BUYER = True   # v8.2.2: a "Confirmed" answering our Confirmed ask always takes the buyer path
_UNDER_CONTRACT_CLAIM = re.compile(r"(?<!not )(?<!not yet )\bunder\s+contract\b", re.I)
_DONT_KNOW_PRICE = re.compile(
    r"\b(?:don'?t|do\s+not|not\s+sure|unsure)\b[^.?!]{0,25}\b(?:what|how\s+much)\b[^.?!]{0,25}\b(?:asking|charging|want(?:ing)?)\b",
    re.I)
_NO_NUMBER = re.compile(r"\b(?:don'?t|do\s+not)\s+have\s+(?:a\s+|an\s+)?(?:confirmed\s+|firm\s+|set\s+)?(?:number|price)\b", re.I)


def _deals_for_phone(phone) -> list[dict]:
    """Live deals that hold this number (listing agent or buyer row): for the human-handoff alert."""
    digits = ledger.digits(phone)
    out = []
    for deal in (ledger.doc().get("deals") or {}).values():
        if not isinstance(deal, dict) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            continue
        rows = deal.get("buyers") or {}
        if ledger.digits(deal.get("agent_phone")) == digits or any(
                digits in {ledger.digits(k), ledger.digits((v or {}).get("phone") if isinstance(v, dict) else "")} for k, v in rows.items()):
            out.append(deal)
    return out


def buyer_price_context(deal: dict) -> dict:
    """v8.1.1: what a buyer text may say about our price. status = "under contract" only for a signed seller contract; target = the
    deal's one buyer price; with none, the ladder's seller ceiling + $5K-$10K ("negotiating with the seller, targeting ~$X-$Y");
    with no ceiling either, "my number isn't set yet". Never the ask, never a spread from the ask."""
    deal = deal if isinstance(deal, dict) else {}
    from engine import buyer_targets
    signed = buyer_targets.signed(deal)
    status = "under contract" if signed else "negotiating with the seller"
    target = transport.canonical_buyer_price(deal)
    if target:
        low = int(target // 5000 * 5000)
        high = low + 5000
        line = (f"Under contract; my price to you is around ${low // 1000}k-${high // 1000}k" if signed
                else f"Still negotiating with the seller; I'm targeting around ${low // 1000}k-${high // 1000}k to you")
        return {"status": status, "target_buyer_price": target, "low": low, "high": high, "line": line}
    ceiling = 0
    try:
        from engine import offer_ladder
        ceiling = int(offer_ladder.compute(deal).ceiling or 0)
    except Exception:                                                # noqa: BLE001 - no ladder = no number, never a guess
        ceiling = 0
    if ceiling > 0:
        low = int((ceiling + 5000) // 1000 * 1000)
        high = int((ceiling + 10000) // 1000 * 1000)
        return {"status": status, "target_buyer_price": 0, "low": low, "high": high,
                "line": f"Still negotiating with the seller; I'm targeting around ${low // 1000}k-${high // 1000}k to you"}
    return {"status": status, "target_buyer_price": 0, "low": 0, "high": 0,
            "line": "Still negotiating with the seller, so my number to you isn't set yet; I'll text it the moment it is"}


def honest_buyer_problem(body: str, deal: dict) -> str:
    """v8.1.1: a buyer text that implies a contract we don't have, says we don't know our own price, or quotes a spread with no price."""
    if not HONEST_BUYER_PRICE or not body:
        return ""
    from engine import buyer_targets
    ctx = buyer_price_context(deal)
    if _UNDER_CONTRACT_CLAIM.search(body) and not buyer_targets.signed(deal):
        return "implies the deal is under contract when no seller contract is signed"
    if _DONT_KNOW_PRICE.search(body) or (ctx["low"] and _NO_NUMBER.search(body)):
        return "says we don't know our own price (use the target price)"
    if re.search(r"\bspread\b", body, re.I) and not ctx["target_buyer_price"]:
        return "quotes a spread with no target buyer price"
    return ""


def _anchor_deals(phone, to_phone, history, deals, linked, received_at) -> list[dict]:
    """v8.1.1 (Dec 16: a buyer texted "Confirmed" to our 2-deal Detroit note and every later text read "no deal matched"): the live
    deals our latest "Confirmed" ask on this number was about. Our latest outbound asking for "Confirmed" (14 days) names the market
    or the street; the candidates are the live deals that hold this buyer (a buyer row, a link or a pitch to the number). Signed /
    buyer-hunt deals first, then the newest pitch. [] = nothing to anchor to."""
    if not ANCHOR_AFTER_CONFIRM:
        return []
    cutoff = received_at - timedelta(days=ANCHOR_DAYS)
    ask = ""
    for row in reversed(list(history or ())):
        if row.get("direction") != "out":
            continue
        at = row.get("at")
        try:
            when = at if isinstance(at, datetime) else datetime.fromisoformat(str(at)) if at else None
        except ValueError:
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when is not None and when < cutoff:
            break
        if re.search(r"\bconfirm", str(row.get("body") or ""), re.I):
            ask = str(row.get("body") or "")
            break
    if not ask:
        return []
    digits = ledger.digits(phone)
    live = []
    for key, deal in deals.items():
        if not isinstance(deal, dict) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            continue
        row = (deal.get("buyers") or {}).get(phone) or {}
        if isinstance(row, dict) and (row.get("withdrawn") or row.get("passed")):
            continue
        pitched = [a for a in (deal.get("actions") or {}).values()
                   if isinstance(a, dict) and ledger.digits(a.get("to") or "") == digits and a.get("kind") in transport.DESK_PITCH_KINDS]
        if key in linked or row or pitched:
            live.append((deal, max((str(a.get("sent_at") or a.get("at") or "") for a in pitched), default="")))
    if not live:
        return []
    lowered = ask.casefold()
    named = [(d, t) for d, t in live if (str(d.get("street") or "").strip() and str(d["street"]).casefold() in lowered)
             or (_market(d) and _market(d).casefold() in lowered)]
    pool = named or (live if len(live) == 1 else [])
    from engine import buyer_targets
    hot = [dt for dt in pool if buyer_targets.signed(dt[0]) or dt[0].get("stage") == "BUYER_HUNT"]
    rest = sorted((dt for dt in pool if dt not in hot), key=lambda dt: dt[1], reverse=True)
    return [d for d, _ in sorted(hot, key=lambda dt: dt[1], reverse=True) + rest]


SHOWING_LINES = True   # v8.2.2: a pinned deal's showing disclosure goes in buyer text replies (once, and whenever they ask about access)
_SHOWING = re.compile(r"\b(?:supra|showings?|walk(?:through|[- ]?thru| it)?|lockbox|access|tour|see (?:it|the (?:house|property|inside)))\b", re.I)


def showing_line(deal, phone, inbound=""):
    """The deal's showing disclosure (set with scripts/pin_buyer_price.py --disclosure) for a buyer text reply, or "". It goes the first
    time we answer this buyer on the deal and again whenever their text asks how to get in. Never a line that has the operator attending."""
    if not SHOWING_LINES or not isinstance(deal, dict):
        return ""
    line = next((x for x in ledger.buyer_disclosures(deal) if re.search(r"(?i)\bsupra\b|\bshowings?\b|walkthrough", x)), "")
    if not line or text_rules.in_person_problem(line) or walkthrough_policy.problems(line):
        return ""
    row = (deal.get("buyers") or {}).get(phone) or {}
    if row.get("showing_line_at") and not _SHOWING.search(inbound or ""):
        return ""
    try:
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            d = doc["deals"].get(deal.get("id") or "")
            if d is not None:
                d.setdefault("buyers", {}).setdefault(phone, {"contact": phone})["showing_line_at"] = datetime.now(timezone.utc).isoformat()
    except Exception:                                                # noqa: BLE001 - the line still goes
        pass
    return line


def _unanswered_direct(inbound, body):
    """v6.8: a direct question in their text (name / e-mail / LLC, "do you have an agent?", "give me a number") that the draft ignores."""
    if text_rules.CONTACT_Q.search(inbound or "") and not re.search(r"(?i)maharsh|khatri|@|\bLLC\b|my own name|full name", body):
        return "name / e-mail / buying entity"
    if text_rules.OWN_AGENT.search(inbound or "") and not re.search(r"(?i)unrepresented|dual agent|principal|no buyer'?s agent", body):
        return "agent / representation"
    if text_rules.NUMBER_Q.search(inbound or "") and not re.search(r"\$\s?\d|\bnumbers?\b|\bnet\b", body):
        return "their request for a number"
    return ""


def key_for(message):
    return "sms-reply-" + hashlib.sha256(f"{message.provider}|{message.event_id}".encode()).hexdigest()[:24]


_OFFER_REQUEST = re.compile(r"\b(?:offer|what (?:can|could|would) you pay|how much)\b", re.I)
_SHOWINGTIME = re.compile(r"\bshowing\s*time\b", re.I)
_REPRESENTATION = re.compile(r"\b(?:work(?:ing)? with (?:an?|your) agent|(?:are you|who is) represent\w*|have (?:an?|your) agent|buyer.agent)\b", re.I)
_LICENSE = re.compile(r"\b(?:licensed (?:real estate )?(?:agent|broker|realtor)|(?:real estate|agent|broker|realtor) licen[cs]e|is (?:he|she|your partner) licensed)\b", re.I)
_ID = re.compile(r"\b(?:driver'?s? licen[cs]e|photo ID|government[- ]issued ID|copy of (?:your|the) ID)\b", re.I)
_OFF_MARKET = re.compile(r"\b(?:tak(?:e|ing)|pull(?:ing)?|came|coming|went|going|go)\b[^.!?]{0,27}\boff (?:the )?market\b|\boff[- ]market\b", re.I)
_INVITATION = re.compile(r"\b(?:what (?:is|was|would be) your offer|what (?:can|could|would) you (?:pay|offer)|(?:make|send|submit|give)(?:\W+\w+){0,3}\W+(?:offer|a number)|how much (?:can|could|would)|your best offer)\b", re.I)
_FIRM = re.compile(r"\b(?:firm|full (?:list |asking )?price|close to (?:the )?ask|no less|too low|list price)\b", re.I)
_WALKISH = re.compile(r"\b(?:walk-?through|walk(?:ing)?(?:\s+(?:it|through|this|today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday))?|showing|show it|tour|visit|access|appointment|see (?:it|the (?:house|property)))\b", re.I)
_IDENTITY = re.compile(r"\b(?:who are you(?: with)?|who do you work for|what company|are you (?:an? )?(?:investor|cash buyer))\b", re.I)
_LOCATION = re.compile(r"\b(?:are you (?:located|based|local)|where are you (?:located|based|from))\b", re.I)
_PARTNER = re.compile(r"\b(?:connect|introduce|put you in touch|loop you in)\b[^.!?]{0,60}\b(?:business )?partner\b", re.I)
_CALL_REQUEST = re.compile(r"\b(?:call me|give me a call|have (?:him|her|them|your partner) call|can you call|(?:plan|schedule|set up|hop on) a (?:quick )?(?:phone )?call|phone call)\b", re.I)


ONE_VOICE = True                     # v5.7: never the same sentence twice to one number (tests before v5.7 pin it off)


def _norm(text):
    return " ".join(re.findall(r"[a-z0-9]+", str(text).casefold().replace("reply stop to opt out", "")))


def _sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", str(text).strip()) if s]


def _sent_sentences(history):
    return {n for row in history if row["direction"] == "out" for s in _sentences(row["body"]) if len((n := _norm(s)).split()) >= 3}


def strip_repeats(body, history):
    """v5.7: drop every sentence (3+ words) this number already got from us; what is left may go, or nothing."""
    if not ONE_VOICE:
        return body
    sent = _sent_sentences(history)
    return " ".join(s for s in _sentences(body) if _norm(s) not in sent or len(_norm(s).split()) < 3).strip()


def _repeated(body, history):
    current = _norm(body)
    if ONE_VOICE and any(_norm(s) in _sent_sentences(history) for s in _sentences(body) if len(_norm(s).split()) >= 3):
        return True
    return any(current == previous or SequenceMatcher(None, current, previous, autojunk=False).ratio() >= .83
               for row in history if row["direction"] == "out" and (previous := _norm(row["body"])))


REWRITE_PASS = True     # v8.1: a draft every gate refused is rewritten (repeats / repeated numbers stripped, then a fresh short line);
                        # pre-v8.1 fixtures pin it off (tests/conftest.py `_pre_v81_defaults`)
_DOLLAR = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s?[kK]?|\b\d{2,3}(?:,\d{3}|\s?[kK])\b")
FRESH_SELLER = (
    "Thanks for the update. What timeline is the seller hoping for on closing?",
    "Got it. Is the seller open to a quick as-is cash close this month?",
    "Appreciate it. Are there any other offers in hand right now?",
    "Understood. Is anything about the condition I should know before I firm up?",
    "Thanks. What matters most to the seller besides price, speed or no repairs?",
    "Noted, thank you. Is the house vacant or still occupied right now?",
)
FRESH_BUYER = (
    "Thanks. Which ZIP codes are you buying in right now?",
    "Got it. What price range should I keep you posted on?",
    "Understood. What rehab level do you prefer, light or heavy?",
    "Appreciate it. How fast can you usually close on a cash deal?",
)


def _numbers(text):
    return {re.sub(r"[^\d]", "", m) for m in _DOLLAR.findall(text or "")} - {""}


def rewrite_candidates(options, history, *, buyer=False):
    """v8.1 item 2 (stuck rate 20.6%, `repeat` the top refusal): every refused draft gets a rewrite. 1) drop each sentence we already sent
    to this number and each sentence naming a dollar figure we already sent; 2) then short price-free lines with a concrete next step that
    this number never got from us (their own similarity is checked again by the caller with the full gates)."""
    ours = [row["body"] for row in history if row["direction"] == "out"]
    sent_numbers = set().union(*(_numbers(b) for b in ours)) if ours else set()
    out: list[str] = []
    for body in options:
        kept = [x for x in _sentences(strip_repeats(body, history) if ONE_VOICE else body)
                if not (_numbers(x) & sent_numbers)]
        text = " ".join(kept).strip()
        if text and len(text.split()) >= 4 and text not in out:
            out.append(text)
    for line in (FRESH_BUYER if buyer else FRESH_SELLER):
        if all(SequenceMatcher(None, _norm(line), _norm(b), autojunk=False).ratio() < .83 for b in ours):
            out.append(line)
    return out


def send_seller_net_alert(deal_id):
    """The [CALL-NOW] for a seller net inside our ceiling, sent after the ledger edit (never under its lock). Cleared once sent."""
    deal = ledger.doc()["deals"].get(deal_id) or {}
    if not deal.get("seller_net_alert_pending"):
        return False
    floor, ceiling = int(ledger._amount(deal.get("seller_floor"))), int(ledger.ceiling(deal) or 0)
    try:
        seller_net.alert(deal, {"kind": "call_now", "script": seller_net.call_script(deal, floor, ceiling)})
    except Exception:                                          # noqa: BLE001 - kept pending: the next message retries it
        return False
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        doc["deals"].get(deal_id, {}).pop("seller_net_alert_pending", None)
    return True


def mark_buyers_first(deal_id, now):
    """v5.6: the seller wants a number we can't back with a confirmed buyer: the dispo tick pitches this deal's buyers first."""
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        if deal_id in doc["deals"]:
            doc["deals"][deal_id].setdefault("buyers_first_at", now.isoformat())


_RENT_AMOUNT = re.compile(
    r"\$\s*([\d,]+(?:\.\d+)?)\s*(?:/\s*mo(?:nth)?\b|per\s+month\b|a\s+month\b|monthly\b|(?:in\s+)?(?:monthly\s+)?rent\b)"
    r"|\brent(?:s|al)?\s+(?:of|at|is|are|for)?\s*\$\s*([\d,]+(?:\.\d+)?)", re.I)


def rent_echo(body: str, evidence) -> set[float]:
    """v7.2 (Dec 11, 227 Indiana Ave: "will you honor the tenants' $850/mo lease?" got every draft refused as "unsupported claim
    or price"): a monthly rent / lease figure we only REPEAT from their own words is a fact, not a price we offer. Only amounts
    written as rent in our draft AND present in the evidence count; a purchase price still has to come from the code's ladder."""
    seen = " ".join(str(e) for e in evidence)
    out: set[float] = set()
    for m in _RENT_AMOUNT.finditer(body or ""):
        raw = (m.group(1) or m.group(2) or "").replace(",", "")
        try:
            value = float(raw)
        except ValueError:
            continue
        if value < 10000 and re.search(r"\$?\s*" + re.escape(m.group(1) or m.group(2)) + r"(?![\d,])", seen):
            out.add(value)
    return out


FIXED_SKIPS_MODEL = True


def _answers_direct(body: str, inbound: str) -> bool:
    """The draft answers a direct question their message asked: who's buying, the lease / tenants, representation, our name / e-mail."""
    inbound, body = inbound or "", body or ""
    checks = (
        (text_rules.IDENTITY_Q, r"\b(?:I'?m|I am) the buyer\b|\bprincipal\b|\bbuying (?:it )?(?:myself|in my own name)\b"),
        (text_rules.LEASE_Q, r"\b(?:tenants?|lease)\b[^.?!]{0,80}\b(?:in place|honou?r|stay|carr(?:y|ies) over|transfer)"
                             r"|\b(?:honou?r|keep)\w*[^.?!]{0,30}\b(?:tenants?|lease)\b"),
        (text_rules.OWN_AGENT, r"\b(?:unrepresented|dual agent|not represented|no (?:buyer'?s? )?agent)\b"),
        (text_rules.CONTACT_Q, r"\bfull name\b|\bMaharsh\b|\be-?mail is\b|\bLLC\b"),
    )
    return any(q.search(inbound) and re.search(a, body, re.I) for q, a in checks)


_CALLING_NOW_SMS = re.compile(r"(?i)\b(?:(?:i(?:'m| am)?\s+)?calling you (?:right )?now|giv(?:e|ing) you a call right now)\b")
_RETAIL_TURNKEY_SMS = re.compile(r"(?i)\b(?:move[- ]?in ready|turn[- ]?key|fully renovated|completely remodeled|newly renovated|retail ready)\b")
_BUYER_POF_DEMAND = re.compile(r"(?i)\b(?:send|share|provide|need|before (?:i|we) send|require).{0,40}\b(?:proof of funds|pof|bank statement)\b")


def _is_live_sms(history: list[dict[str, Any]], received_at: datetime, *, window_minutes: int = 15) -> bool:
    outs = [row for row in history if row.get("direction") == "out" and row.get("at")]
    if not outs:
        return False
    try:
        raw_at = outs[-1]["at"]
        last_out = datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
        if last_out.tzinfo is None:
            last_out = last_out.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return False
    delta = (received_at.astimezone(timezone.utc) - last_out.astimezone(timezone.utc)).total_seconds()
    return 0 <= delta <= window_minutes * 60


def _buyer_fact_snippet(deal: dict[str, Any], text: str) -> str:
    """Concise non-identifying Sentence 1 answering buyer Repairs / ARV / Rent / Price questions before Confirmed."""
    if not deal or not text:
        return ""
    under = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
    parts: list[str] = []
    if re.search(r"(?i)\b(?:repairs?|rehab|work|condition|roof|hvac|furnace|renovat\w*)\b", text):
        rehab = deal_underwriting.amount(deal.get("rehab") or under.get("rehab") or facts.get("media_rehab"))
        cond = str(facts.get("systems_condition") or "").strip().rstrip(".")
        if rehab:
            parts.append(f"Estimated rehab is around ${int(rehab):,}")
        elif cond and len(cond) <= 65 and not re.search(r"\d{3,}", cond):
            parts.append(f"Condition notes: {cond}")
        else:
            parts.append("Full rehab scope & photos are ready")
    if re.search(r"(?i)\b(?:arv|after repair|comps?|value)\b", text):
        arv = deal_underwriting.amount(under.get("arv") or deal.get("arv") or facts.get("media_arv"))
        if arv:
            parts.append(f"ARV sits around ${int(arv):,}")
    if re.search(r"(?i)\b(?:rent|rental|tenant|lease|occupied|vacant)\b", text):
        rent = deal_underwriting.amount(facts.get("monthly_rent"))
        from engine import property_record                                # v8.2.11: verified occupancy only
        occ = property_record.buyer_occupancy(deal)
        if rent:
            parts.append(f"rent around ${int(rent):,}/mo")
        elif occ:
            parts.append(f"currently {occ}")
    if re.search(r"(?i)\b(?:price|ask|cost|how much|contract)\b", text) or (
            HONEST_BUYER_PRICE and re.search(r"(?i)\b(?:asking|what (?:do )?you want|\d+\s*k\b)", text)):
        p = deal_underwriting.amount(deal.get("buyer_price"))
        if p:
            lo = int(p // 5000 * 5000)
            parts.append(f"target price is in the ${lo // 1000}k-${(lo + 5000) // 1000}k range")
        elif HONEST_BUYER_PRICE:                                     # v8.1.1: never "I don't know what I'm asking"
            line = buyer_price_context(deal)["line"]
            parts.append(line[0].lower() + line[1:])
    if not parts:
        return ""
    ans = "; ".join(parts)
    return ans[0].upper() + ans[1:] + "."


def _safe_context_fallback(deal: dict[str, Any], full_deal: dict[str, Any], inbound: str,
                           history: list[dict[str, Any]], facts: dict[str, Any], buyer: bool, now: datetime) -> list[str]:
    """Deterministic contextual fallback candidates so active threads never stay stuck on read (target < 3%)."""
    low = str(inbound or "").lower()
    if buyer:
        ans = _buyer_fact_snippet(full_deal or deal, inbound)
        short = _teaser(full_deal or deal)
        loc = f" in {short}" if short else ""
        out = []
        if ans:
            out.append(f"{ans} Reply 'Confirmed' not to go around us and I'll send the address and photos.")
            out.append(f"{ans} Does that range fit your buy box? Reply 'Confirmed' for the address and details.")
        if CONTRACT_COPY_V78 and (full_deal or deal).get("stage") == "UNDER_CONTRACT":
            out.append(under_contract_buyer_pitch(full_deal or deal, terms=True))
        out.append(f"Still open{loc}. Reply 'Confirmed' not to contact the seller/agent directly for the full packet.")
        return [o for o in out if len(o) <= 300]
    ack = "Got it, thanks for the update."
    if re.search(r"\b(?:empty|vacant)\b", low):
        ack = "Got it, thanks for confirming it's empty now."
    elif re.search(r"\b(?:occupied|tenant|rent)\b", low):
        ack = "Thanks for letting me know the occupancy details."
    elif "$" in inbound or re.search(r"\b\d{2,3}\s?k\b", low):
        ack = "Thanks for sharing that number."
    questions = []
    if not (facts or {}).get("price_floor"):
        questions.append("What would the seller need to net for an as-is cash close?")
    questions.extend([
        "What closing timeline would work best for the seller as-is?",
        "Are there any major roof, furnace, plumbing, or foundation items we should factor in?",
        "Is the property accessible on a lockbox if we align on cash terms?",
    ])
    return [f"{ack} {q}" for q in questions if len(f"{ack} {q}") <= 300]


def _choose(reply, history, facts, now, *, inbound="", deal=None, buyer=False, full_deal=None, phone=""):
    deal = deal or {}
    full_deal = full_deal or deal                                      # v5.9: the ledger record (money fields) for the self-audit only
    evidence = [*(row["body"] for row in history if row["direction"] == "in"), inbound, str(facts), str(deal)]
    thread = [{"from": "operator" if row["direction"] == "out" else "them", "text": row["body"]} for row in history]
    def prices(text):
        return {brain._number(number, suffix) for number, suffix in re.findall(r"\$\s*([\d,]+(?:\.\d+)?)([km]?)", text, re.I)}
    allowed = set().union(*(prices(option) for option in reply.options))
    allowed.update(value for value in (reply.counter, reply.offer_price) if value)
    fixed = (reply.terms or reply.packet_email or reply.confirm_booking or reply.request_booking or reply.walkthrough_confirmed
             or reply.emailed or getattr(reply, "nudge", False) or getattr(reply, "disclosed", False)
             or getattr(reply, "buy_box_ack", False))

    def rejection(body, *, local=False):
        if CONVERSATION_PRECHECK and phone and body:               # v7.4: the reservation point's conversation gate, read early
            from engine import conversation
            if convo := conversation.refused(conversation.may_send(phone, "sms", "reply", body, now=now, record_refusal=False)):
                return "conversation: " + convo
        length = sms_copy.gsm_length(body)
        if length is None or not 0 < length <= 300 or sms_copy.segments(body) > 2:
            return "outside the 300-character, two-segment GSM-7 limit"
        if ai_negotiator.sentences_above_signoff(body) > 3 or body.count("?") > 1 or "\n" in body:
            return "more than three sentences or one closing question"
        if sms_copy.BOILERPLATE.search(body) or outreach_policy.copy_error(body):
            return "boilerplate or prohibited copy"
        if re.search(r"\b(?:reply|text)\s+keep\b.{0,50}\bremove\b|\bkeep\b.{0,30}\bor\s+remove\b", body, re.I):
            return "KEEP/REMOVE opt-out confirmation prompt is prohibited"
        if BUYER_OPTIN_V78 and buyer and re.search(
            r"(?i)\breply\s+yes\b[^.?!]{0,55}\b(?:ok|okay|confirm|getting\s+deal|deal\s+details|by\s+text)\b",
            body,
        ):
            return "unnecessary YES opt-in hoop for buyer deal alerts"
        from engine import human_copy
        if human_copy.contains_raw_json(body):
            return "raw JSON text in SMS draft"
        if _CALLING_NOW_SMS.search(body):
            return "falsely claims calling right now"
        if buyer and _BUYER_POF_DEMAND.search(body):
            return "demands POF before sending promised deal details"
        if re.search(r"(?i)\boff[- ]market\b", body) and (
                full_deal.get("mls_id") or full_deal.get("mls_number")
                or _RETAIL_TURNKEY_SMS.search(str(full_deal.get("description") or "") + " " + str((full_deal.get("facts") or {}).get("systems_condition") or ""))):
            return "pitches MLS/retail property as off-market"
        if not ai_negotiator.grounding(body, evidence)[0] or prices(body) - allowed - rent_echo(body, evidence):
            return "unsupported claim or price"
        if ledger.binding_request(body) or re.search(r"\b(?:access code|lockbox|combo)\s*(?:is|:|#)?\s*\d{3,8}", body, re.I):
            return "binding action or private access code"
        if _repeated(body, history):
            return "repeats an earlier outbound"
        if re.search(r"\blocal partners\b|\bpartners? and title\b|licen[cs]e status|verify (?:my |our |his |her |their )?(?:partner'?s? )?licen[cs]e|"
                     r"\b(?:my|our) (?:partner|buyer) is (?:a )?licensed\b", body, re.I):
            return "claims local partners or a license we can't verify"
        if re.search(r"\b(?:my|our) local (?:investment )?partner\b|\bmy buyer\b", body, re.I) and not walkthroughs.has_metro_buyer(deal):
            return "claims a local partner or buyer with none on file for this metro"
        if (not buyer and offer_letter.WRITTEN_OFFER_OUT and offer_letter.NOT_SENT_CLAIM.search(body)
                and offer_letter.written_offer_out(full_deal, now=now)):
            return "says the written offer is not sent or still coming, but it is already in their inbox"   # v8.1b
        if (fl := fact_ledger.problems(body, full_deal)):            # v8.2: never "proof of funds will follow" once it went out
            return fl[0]
        if text_rules.in_person_match(body):                       # v6.0 item 8: never a meeting or the operator attending
            return "proposes or accepts an in-person meeting"
        if text_rules.STRICT_BOOKED and text_rules.EXCUSE.search(body):     # v6.8: never an invented excuse ("something came up")
            return "invented excuse"
        bypass = reply.confirm_booking or (not text_rules.STRICT_BOOKED and reply.walkthrough_confirmed)   # v6.8: the record, not the flag
        if text_rules.BOOKED_CLAIM.search(body) and not bypass and not text_rules.walk_booked(full_deal, now):
            return "claims a booked walkthrough that is not in state"
        if (ANSWER_FIRST and not buyer and text_rules.NET_ASK.search(body)
                and text_rules.asked_net([row["body"] for row in history if row["direction"] == "out"],
                                         [*(row["body"] for row in history if row["direction"] == "in"), inbound])):
            return "re-asks the seller's net (asked once already, or they said they don't know)"
        if ANSWER_FIRST and not buyer and (missing := _unanswered_direct(inbound, body)):
            return "unanswered " + missing
        from engine import offer_ladder                             # v5.9: ceiling, rejected numbers, re-asks, funds claims, dead deals
        if audit := offer_ladder.self_audit(body, deal=full_deal, ours=[row["body"] for row in history if row["direction"] == "out"],
                                            theirs=[*(row["body"] for row in history if row["direction"] == "in"), inbound],
                                            price_check=not buyer, ack_check=False):
            return "self-audit: " + audit[0]
        if buyer and (b_audit := offer_ladder.buyer_audit(body, deal=full_deal)):      # v7.3: a buyer price never under contract + fee floor
            return "buyer audit: " + b_audit[0]
        if buyer and (honest := honest_buyer_problem(body, full_deal)):    # v8.1.1
            return "honest price: " + honest
        if buyer and NO_DEAL.search(body):
            return "tells a buyer we have no deal (v5.6: pitch the matches or save the buy box)"
        if not buyer and zero_reask.reask(body, [row["body"] for row in history if row["direction"] == "in"] + [inbound], facts,
                                          zero_reask.listing_text(full_deal)):
            return "asks for a fact the thread already gave"
        from engine import listing_media                           # v6.7: never photos / a video the listing already shows
        if not buyer and listing_media.asks_for_media(body) and listing_media.listing_has_photos(full_deal, deal):
            return "asks for photos or a video the listing already shows"
        from engine import reply_brain as rb                       # v5.8: the reply-brain gates on every SMS draft
        if rb.ENABLED and not buyer and not fixed:
            if rb.offers_walk_time(body) and not rb.booked_walker(deal, now):
                return "walkthrough time with no booked walker"
            if rb.asks_walkthrough(body) and rb.needs_an_answer(inbound):
                return "walkthrough ask instead of answering their number or condition"
        if local:
            return ""
        confirmed_buyer = bool(buyer and photo_packer.confirmed(full_deal, phone))
        signed_buyer = bool(confirmed_buyer and full_deal.get("buyers", {}).get(phone, {}).get("signed_agreement_id"))
        if buyer and not fixed and (
                (not signed_buyer and (EMAIL.search(body) or media_analyzer.URL.search(body) or ai_negotiator.an._PHONE.search(body)))
                or (not confirmed_buyer and outreach_policy.GENERIC_ADDRESS.search(body))):
            return "buyer disclosure without confirmed terms"
        if ai_negotiator.distinct_questions(body, thread, facts) != body:
            return "asks an answered question"
        # v7.3 ([SELF-HEAL] no_closing_action): a text that answers their direct question (who's buying, the lease, representation) IS
        # the next step; only a draft that neither answers nor moves the deal needs a closing action
        if not ai_negotiator.closer_step(body) and not fixed and not _answers_direct(body, inbound):
            return "missing a closing action"
        if reply.counter and (not re.search(r"\bnon.binding\b", body, re.I) or reply.counter not in prices(body)):
            return "missing approved non-binding offer"
        for pattern, expected, label in (
            (_SHOWINGTIME, r"showing\s*time", "ShowingTime"),
            (_REPRESENTATION, r"principal|unrepresented|my own behalf", "representation"),
            (_LICENSE, r"not a licensed|buying for myself|principal", "real-estate license"),
            (_ID, r"\bID\b|driver'?s? license", "photo ID"),
            (_CALL_REQUEST, r"call|phone", "callback"),
            (_IDENTITY, r"maharsh|khatri|investor|principal", "identity"),
            (_LOCATION, r"local|based|market|work in|buy in", "location"),
            (_PARTNER, r"partner|introduc|loop|connect", "partner introduction"),
            (_FIRM, r"firm|ask|full price|number|price|cash backup", "firm price"),
        ):
            if pattern.search(inbound) and not re.search(expected, body, re.I):
                return "unanswered " + label
        if re.search(r"\b(?:I am|I'm|he is|she is) (?:a )?licensed (?:agent|broker)|already called|"
                     r"can guarantee|will sign|(?:just|already) (?:sent|emailed)|(?:will|I'll) email (?:the |our |my )?(?:offer|LOI)",
                     body, re.I) and not reply.emailed:
            return "claims an unverified action or license"
        return ""

    from engine import redraft                                     # v6.8: the AI redraft loop + reply outcomes (codes only)
    outcome_key = "sms:" + hashlib.sha256((str(full_deal.get("id") or "") + "|" + str(inbound)).encode()).hexdigest()[:16]

    def done(text, source, *, attempts=0, reasons=()):
        redraft.record("sms", source, attempts=attempts, reasons=reasons, deal_id=full_deal.get("id"), key=outcome_key + ":" + source, now=now)
        return text

    options = [strip_repeats(body, history) for body in reply.options]            # v5.7: no sentence twice to one number
    refused = {body: rejection(body, local=True) for body in dict.fromkeys(o for o in options if o)}
    fallback = [body for body, why in refused.items() if not why]
    best = fallback[0] if fallback else None

    ai_failure: list[BaseException] = []

    def stuck(extra=()):
        """v6.0 item 10: every drafted text was refused: one [SMS-STUCK] with the reasons and a suggested text, never silence.
        v6.2c-4: first the price-free template texts (text_rules.fallback_texts) go through the same gates; the first that passes is
        the reply, so a stuck thread is answered, not only alerted."""
        if ANSWER_FIRST and full_deal.get("stage") == "DEAD":   # v6.8: a dead deal gets no new draft and no [SMS-STUCK]
            return None
        if STUCK_TEMPLATE_SEND and (not buyer or STUCK_BUYER_FALLBACK):
            from engine import sms_safe                               # v6.6 Part C: then the person-aware rungs (never left undrafted)
            candidates: list[str] = []
            if not buyer:
                ours = [row["body"] for row in history if row["direction"] == "out"]
                theirs = [row["body"] for row in history if row["direction"] == "in"]
                fallbacks = (text_rules.fallback_texts(full_deal, inbound, ours=ours, theirs=theirs) if ANSWER_FIRST
                             else text_rules.fallback_texts(full_deal, inbound))
                candidates.extend([*fallbacks, *sms_safe.ladder(full_deal, inbound, now)])
            if SAFE_CONTEXT_FALLBACK:
                candidates.extend(_safe_context_fallback(deal, full_deal, inbound, history, facts, buyer, now))
            for text in candidates:
                if buyer:
                    try:
                        outreach_policy.anti_circumvention_guard(text, full_deal, full_deal.get("buyers", {}).get(phone, {}))
                    except ValueError:
                        continue
                body = strip_repeats(text, history)
                if body and not _repeated(body, history) and not rejection(body):    # the FULL gates: it must answer their question
                    LOGGER.info("SMS stuck: sending the template text instead of only alerting")
                    return done(body, "template", reasons=[*(w for w in refused.values() if w), *extra])
        if REWRITE_PASS and full_deal.get("stage") != "DEAD":     # v8.1 item 2: strip what tripped the copy check, then a fresh short line
            for body in rewrite_candidates(list(reply.options), history, buyer=buyer):
                if buyer:
                    try:
                        outreach_policy.anti_circumvention_guard(body, full_deal, full_deal.get("buyers", {}).get(phone, {}))
                    except ValueError:
                        continue
                if body and not _repeated(body, history) and not rejection(body):
                    LOGGER.info("SMS stuck: the rewrite pass found a clean short reply")
                    return done(body, "template", reasons=[*(w for w in refused.values() if w), *extra, "rewrite_pass"])
        reasons = [why for why in refused.values() if why] + list(extra)
        if ai_failure:                                            # v6.2 step 1: the AI couldn't write it: say so once
            from engine import ai_budget_alert
            reasons.append(ai_budget_alert.reason_of(ai_failure[-1]))
            ai_budget_alert.held(str(full_deal.get("street") or full_deal.get("address") or ""), channel="text",
                                 sender=str(full_deal.get("agent_phone") or ""), message_id="sms:" + __import__("hashlib").sha256(inbound.encode()).hexdigest()[:16],
                                 exc=ai_failure[-1])
        if reasons:
            text_rules.sms_stuck(full_deal, inbound, reasons, now)
        return done(None, "human" if reasons else "none", reasons=reasons)

    def template_or_stuck(extra=(), *, attempts=0):
        if best is not None:
            return done(best, "template", attempts=attempts, reasons=list(extra))
        return stuck(extra)

    if fixed and FIXED_SKIPS_MODEL:
        # v7.3/v7.6 ([SELF-HEAL] model_draft_booking): never send a recorded booking/consent/email-receipt to the LLM only to reject its rewrite.
        if best is not None:
            return done(best, "template")
        return template_or_stuck()
    if not ac.api_key() or not ac.ai_window(now):                                     # v6.2 step 7: after the credit cutoff the vetted options are the reply
        return template_or_stuck()
    price_context = buyer_price_context(full_deal) if buyer and HONEST_BUYER_PRICE else None
    if price_context:
        allowed.update(v for v in (price_context["low"], price_context["high"]) if v)
    payload = json.dumps({
        "history": history, "latest_inbound": inbound, "facts": facts, "deal": deal,
        **({"price_context": {k: price_context[k] for k in ("status", "target_buyer_price", "line")}} if price_context else {}),
        "counter_offer_range": [reply.counter or reply.offer_price] * 2 if reply.counter or reply.offer_price else None,
        "allowed_prices": sorted(allowed), "buyer": buyer, "verified_email_sent": reply.emailed,
        "walkthrough_confirmed": reply.walkthrough_confirmed, "non_circumvention_requested": reply.terms,
        **({"fact_ledger": fact_ledger.build(full_deal, buyer=buyer)} if fact_ledger.ENABLED else {}),
    }, default=str)
    instructions = (
        ac.SANDBOX_RULE + "\nWrite only the next SMS from Maharsh Khatri, Khatri Acquisitions, an unrepresented "
        "direct cash investor. Answer their direct question in Sentence 1 before ONE easy 5-second question to keep the thread moving. "
        "Keep it to 2-3 crisp human sentences (1-2 SMS segments, under 300 GSM-7 chars), no emojis, no raw JSON, no footer. Answer location honestly: "
        "say \"I'm an investor buying as a principal and I close through a local title company.\" without claiming to be "
        "physically based there or to have local partners. For a license question say \"I'm not a licensed agent; I'm buying "
        "for myself or an investment partner.\" Never say 'calling you now'. Never ask a buyer for POF before sending promised deal details. "
        "Never pitch a retail/MLS listing as 'off-market'. Never reply with 'Reply KEEP' or 'REMOVE' prompts when someone asks to opt out or remove their number. "
        "Never ask 'Reply YES' to confirm texting deal alerts when a buyer already asked you to send deals. "
        "Welcome introductions and route photo ID to the verified listing contact or partner; do not conflate it with licensing. "
        "When an offer is explicitly invited and a computed offer exists, present the non-binding cash-as-is offer instead of stalling on seller net; "
        "acknowledge a firm ask first. Cite a verified walkthrough without re-asking. Never invent repairs, licensing, funding, a sent email or a booking. "
        "Do not disclose a street, contact, link or access code to a buyer before recorded consent. Do not re-ask known facts. "
        "If they ask whether you'll keep tenants or honor a lease, answer it directly: yes, you can buy with the tenants in place "
        "and the existing lease carries over at closing; repeat their rent figure only as they wrote it."
        + (" " + fact_ledger.RULES if fact_ledger.ENABLED else "")
        + (" To a buyer, price_context is the truth: say the deal is under contract only when its status says so, answer any price "
           "question with price_context.line, never say you don't know what you're asking, and never quote a spread."
           if price_context else "")
    )
    from engine import llm_router                                  # v6.4/v7.6: route LIVE_SESSION / UNDER_CONTRACT / priced to Opus before cutoff
    is_live = _is_live_sms(history, now)
    is_uc = str(full_deal.get("stage") or "").upper() == "UNDER_CONTRACT"
    is_priced = bool(reply.counter or reply.offer_price)
    legacy_chain = (
        (ac.OPUS, ac.SONNET, ac.HAIKU)
        if ac.model_policy() == "normal" and now.astimezone(ac.ET) < ac.CREDITS_EXPIRE and (is_live or is_uc or is_priced)
        else (ac.SONNET, ac.HAIKU)
    )
    try:
        result = llm_router.call(job=ac.SMS_REPLY_JOB, group=ac.SMS_REPLY_GROUP, system=llm_router.system_block(instructions),
                                 messages=[{"role": "user", "content": ac.untrusted("SMS briefing", payload, cap=len(payload))}],
                                 max_tokens=max(llm_router.tokens("reply", 600), REDRAFT_MAX_TOKENS), timeout=18, retries=0, now=now, allow_provider_fallbacks=False,
                                 deal=full_deal, priced=is_priced or is_live or is_uc, legacy=legacy_chain)
    except ac.BudgetExceeded as exc:
        LOGGER.warning("SMS model unavailable: %s", exc.kind)
        ai_failure.append(exc)
        return template_or_stuck(["budget"])
    except (ac.ApiError, ValueError, OSError) as exc:
        LOGGER.warning("SMS model unavailable: %s", getattr(exc, "kind", type(exc).__name__))
        ai_failure.append(exc)
        return template_or_stuck(["api error"])
    model = getattr(result, "model", "")
    body = strip_repeats(result.text.strip(), history)
    reason = rejection(body, local=body in fallback) if body else "empty draft"
    if body and fixed and body not in fallback:
        reason = reason or "booking, consent or email receipt must match the recorded action"
    if not reason:
        return done(body, "ai")
    LOGGER.warning("SMS model %s draft rejected: %s", model, reason)
    if fixed or not REDRAFT:                       # a recorded booking / consent / e-mail receipt has its one vetted wording
        return template_or_stuck(["model draft: " + reason])

    def check(text):                               # v6.8: the SAME gates as the first draft, plus the reservation point's own checks
        text = strip_repeats(str(text or "").strip(), history)
        if not text:
            return ["empty draft"]
        why = [w for w in (rejection(text),) if w]
        from engine import human_copy, walkthrough_policy
        if greet := human_copy.greeting_problem(text):
            why.append(greet)
        why += list(walkthrough_policy.problems(text, deal=full_deal, now=now))
        return why

    def attempt(model_id, notes, _i):
        res = redraft.call(system=llm_router.system_block(instructions), group=ac.SMS_REPLY_GROUP, model=model_id, now=now, timeout=18,
                           max_tokens=max(llm_router.tokens("reply", 600), REDRAFT_MAX_TOKENS),
                           user=ac.untrusted("SMS briefing", payload, cap=len(payload)) + "\n\n" + notes)
        return strip_repeats(str(getattr(res, "text", "") or "").strip(), history)

    out = redraft.run(first_reasons=[reason], attempt=attempt, check=check, now=now)
    if out.ok:
        LOGGER.info("SMS redraft %d passed every gate", out.attempts)
        return done(out.text, "ai_redraft", attempts=out.attempts, reasons=out.reasons)
    extra = ["model draft: " + reason] + (["redraft " + out.error] if out.error and out.error != "disabled" else [])
    return template_or_stuck(extra, attempts=out.attempts)


def _market(deal):
    return str(deal.get("city") or deal.get("market") or "").split(",")[0].strip()


def _matches(buyer, text, deals, *, phone=""):
    eligible = [deal for deal in deals if deal.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
                and deal.get("state") not in transport.sourcing.SMS_BARRED_STATES
                and not deal.get("sms_suppressed_at")]
    return brain.matching_buyer_deals(eligible, buyer, text, contact=phone)


def under_contract_buyer_pitch(deal, *, urgent: str = "", terms: bool = True) -> str:
    """Explicit UNDER_CONTRACT buyer SMS stating status, exact assignment price, ARV, rehab tier, and verified HUD rent."""
    deal = ledger.apply_canonical_deal_facts(dict(deal or {}))
    market = _market(deal) or str(deal.get("state") or "Local")
    st_code = str(deal.get("state") or "").strip().upper()
    loc = f"{market}, {st_code}" if market and st_code and st_code not in market.upper() else (market or st_code)
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
    price = deal_underwriting.amount(deal.get("buyer_price") or uw.get("buyer_price") or uw.get("flex_buyer_max") or deal.get("ask"))
    arv = deal_underwriting.amount(uw.get("arv") or deal.get("arv") or facts.get("media_arv"))
    rehab = deal_underwriting.amount(deal.get("rehab") or uw.get("rehab") or facts.get("media_rehab"))
    rehab_tier = str(uw.get("rehab_tier") or facts.get("rehab_tier") or "").strip().lower()
    if not rehab_tier and isinstance(facts.get("rehab_estimate_band"), (list, tuple)) and len(facts["rehab_estimate_band"]) == 2:
        rehab_tier = f"${int(facts['rehab_estimate_band'][0] // 1000)}k-${int(facts['rehab_estimate_band'][1] // 1000)}k rehab"
    elif rehab_tier and rehab:
        rehab_tier = f"{rehab_tier} (${int(rehab // 1000)}k)"
    elif rehab:
        rehab_tier = f"${int(rehab // 1000)}k rehab"
    elif not ledger.figures_unverified(deal):
        rehab_tier = rehab_tier or "light-med rehab"            # v8.2.13: an unverified deal states no rehab claim at all
    hud = uw.get("hud") if isinstance(uw.get("hud"), dict) else {}
    rents = hud.get("rents") if isinstance(hud.get("rents"), dict) else {}
    br_key = str(int(float(deal["beds"]))) if str(deal.get("beds") or "").replace(".", "", 1).isdigit() else "3"
    safmr = uw.get("hud_safmr_by_br") if isinstance(uw.get("hud_safmr_by_br"), dict) else {}
    hud_rent = deal_underwriting.amount(
        rents.get(br_key) or rents.get("3") or rents.get("2")
        or safmr.get(f"{br_key}br") or safmr.get("3br")
        or uw.get("hud_fmr") or deal.get("hud_fmr") or facts.get("monthly_rent")
    )

    bits = []
    if price > 0:
        bits.append(f"asking ${int(round(price)):,}")
    if arv > 0:
        bits.append(f"ARV ${int(round(arv // 1000))}k")
    if rehab_tier:
        bits.append(rehab_tier)
    if hud_rent > 0:
        bits.append(f"HUD rent ${int(round(hud_rent)):,}/mo")
    core = f"{loc} under contract: {', '.join(bits) or 'as-is cash assignment'}."
    msg = core + (f" {urgent.strip()}" if urgent and urgent.strip() else "")
    tail = f" {SMS_TERMS}" if terms else ""
    if len(msg + tail) > 300 and urgent:
        msg = core
    if len(msg + tail) > 300 and terms:
        tail = " Reply Confirmed not to go around us for the address & packet."
    return (msg + tail).strip()


def _teaser(deal):
    market = _market(deal)                                  # v5.6: no ZIP before "Confirmed"
    is_uc = deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("contract_executed"))
    if MLS_ANTI_CIRC_V78 and not is_uc:
        uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
        facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
        strategy = "rental / value-add" if facts.get("monthly_rent") else "value-add flip"
        details = [market, strategy]
        value = deal_underwriting.amount(deal.get("buyer_price")) or deal_underwriting.amount(deal.get("ask"))
        arv = deal_underwriting.amount(uw.get("arv") or deal.get("arv"))
        if HONEST_BUYER_PRICE:
            # v8.1.1: the spread is ARV - OUR buyer price - rehab, only when all three are on record; never from the ask
            price = transport.canonical_buyer_price(deal)
            rehab = deal_underwriting.amount(deal.get("rehab") or uw.get("rehab"))
            if arv and price and rehab and arv - price - rehab >= 5000:
                details.append(f"~${int((arv - price - rehab) // 5000 * 5000):,} spread after rehab")
            elif price > 5000:
                details.append(f"around {brain.price_band(price)}")
            elif (ctx := buyer_price_context(deal))["low"]:
                details.append(f"targeting ~${ctx['low'] // 1000}k-${ctx['high'] // 1000}k")
            return ", ".join(details)
        if arv and value and arv > value:
            details.append(f"~${int((arv - value) // 5000 * 5000):,} spread")
        elif value > 5000:
            details.append(f"around {brain.price_band(value)}")
        return ", ".join(details)
    beds = str(deal.get("beds") or "")
    from engine import property_record                                    # v8.2.11: verified occupancy only
    condition = property_record.buyer_occupancy(deal)
    details = [market]
    if beds.isdigit() and 0 < int(beds) <= 20:
        details.append(f"{beds} beds")
    if condition in {"vacant", "rented", "occupied", "tenant occupied", "tenant-occupied"}:
        details.append(condition)
    value = deal_underwriting.amount(deal.get("buyer_price")) or deal_underwriting.amount(deal.get("ask"))
    if value > 5000:
        if CONTRACT_COPY_V78 and is_uc:
            details.append(f"asking ${int(round(value)):,}")
        else:
            details.append(f"around {brain.price_band(value)}")    # v5.6: a $25K band, never the exact price before "Confirmed"
    return ", ".join(details)


def _contract_alert(message):
    def deliver(_kind, body, mid):
        from engine.auto_negotiator import _na
        na = _na()
        msg, _ = na.build_message("khatrimaharsh@gmail.com", "[APPROVE-CONTRACT] Incoming SMS", body, cold=False)
        msg.replace_header("Message-ID", mid)
        na.send_smtp(msg)
    desk_alerts.emit("MONEY_OR_CONTRACT_REQUIRED", key_for(message),
                     f"SMS from {message.from_phone} requests a final signature or deposit.\n{message.text[:1500]}",
                     deliver=deliver)


def _media(deal_id, message):
    urls = media_analyzer.property_links(message.text)[:4]
    paths = media_analyzer.download_links(deal_id, message.media_urls[:6], gallery=True, seconds=10) if message.media_urls else []
    if urls:
        paths.extend(media_analyzer.download_links(deal_id, urls, seconds=8))
    def analyze(path):
        try:
            return media_analyzer.analyze(path, message.received_at)
        except (ac.ApiError, OSError, ImportError, ValueError):
            return {"file": path.name, "type": path.suffix}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(analyze, list(dict.fromkeys(paths))[:8]))


def _counter(deal, text, now):
    facts = deal.get("facts") or {}
    stated = ledger.seller_number(text) or deal_underwriting.amount(facts.get("price_floor"))
    ask = deal_underwriting.amount(deal.get("ask")) or stated
    if not (ask or deal.get("underwriting")):
        return None
    under = deal.get("underwriting") or {}
    rehab = deal.get("rehab", under.get("rehab"))
    if rehab is None:
        rehab = facts.get("media_rehab")
    if rehab is None and facts.get("monthly_rent"):
        rehab = max(15_000, ask * .15)
    arv = deal_underwriting.amount(under.get("arv") or deal.get("arv") or facts.get("media_arv"))
    media_flip = max(0, ai_negotiator.BUYER_MAX_ARV_RATIO * arv - deal_underwriting.amount(rehab)) if arv and rehab is not None else 0
    computed = deal_underwriting.underwrite({**deal, "ask": ask, "rehab": rehab}, [], under.get("hud"), now)
    exits = [deal_underwriting.amount(v) for v in (under.get("flip_max"), under.get("rental_max"),
                                                    computed.get("rental_max"), media_flip) if v is not None]
    buyer_max = max(exits) if any(exits) else deal_underwriting.amount(computed.get("flex_buyer_max"))
    if named := deal_underwriting.amount(deal.get("cash_buyer_max")):
        buyer_max = min(buyer_max, named)
    from engine import offer_ladder
    if buyer_max > 0:
        buyer_max = offer_ladder.remember(str(deal.get("id") or ""), buyer_max, deal)   # v6.2 step 3d: never raised after a number went out
        deal["buyer_max"] = int(buyer_max)                                         # v5.9: the self-audit's ceiling comes from this same number
    fee = min(15_000, max(5000, deal_underwriting.amount(deal.get("assignment_target") or ai_negotiator.CEIL_GAP)))
    limits = [v for v in (stated, ask, deal_underwriting.amount(deal.get("operator_ceiling"))) if v]
    if offer_ladder.NEXT_RUNG_CHECK:                                               # v6.2 step 3d: the counter is the next rung, never past it
        rung = offer_ladder.next_rung(deal, key=str(deal.get("id") or ""))
        if rung is None:
            return None
        limits.append(rung)
    offer = ai_negotiator.floor_to(min([buyer_max - fee, *limits]), ai_negotiator.ROUND_TO)
    previous = list((deal.get("sms_counters") or {}).values())
    return offer if offer >= 5000 and (not previous or offer >= max(previous)) and len(previous) < ai_negotiator.MAX_NUMBERS_PER_THREAD else None


def _seller(message, deal_id, history=()):
    from engine import hot_reply_alerts                              # v6.2 step 3f: the same legal-footer stripper as the e-mail path
    now, phone, text = message.received_at, message.from_phone, hot_reply_alerts.strip_boilerplate(message.text)
    event = message.event_id
    media = _media(deal_id, message)
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][deal_id]
        prior = deal.get("seller_thread") or {}
        if (deal.get("stage") == "DEAD" and _INVITATION.search(text) and not ledger.HOSTILE.search(text)
                and not ledger.DEAD.search(text) and not ai_negotiator.each_statement(text, UNAVAILABLE)
                and not deal.get("no_wholesalers") and not deal.get("cancelled_at")):
            deal.update(stage="FLOOR_CONFIRMED", priority=0, status="offer_engaged", offer_engaged=True)
        elif deal.get("stage") == "DEAD" and not ai_negotiator.each_statement(text, UNAVAILABLE):
            ledger.revive(deal, text, now)                         # v6.1 item 4: "See if we can get the $54k" reopens a dead thread
        if text_rules.bare_no(text) and deal.get("stage") != "DEAD":   # v6.0 item 8: a bare "No" is a pass: log it, send nothing
            ledger.apply_message(deal, who=phone, role="seller", text=text, message_id=event, now=now,
                                 thread={"channel": "sms", "sender": phone, "message_id": event})
            deal.update(sms_pass_at=now.isoformat(), last_said="No")
            deal.setdefault("passes", {})[event] = now.isoformat()
            return None, deal.get("facts") or {}
        if POLITE_CLOSE and text_rules.not_interested(text) and deal.get("stage") != "DEAD" and not deal.get("polite_close_at"):
            ledger.apply_message(deal, who=phone, role="seller", text=text, message_id=event, now=now,
                                 thread={"channel": "sms", "sender": phone, "message_id": event})
            ours = max(ledger.offers_made(deal), default=0)          # v6.8 (Dec 10, 7th Ave): one gracious close, then nothing
            deal.update(polite_close_at=now.isoformat(), stage="DEAD", priority=9, dead_reason="seller not interested (polite close)")
            return Reply((text_rules.polite_close(ours),), deal_id), deal.get("facts") or {}
        was_closed = deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}
        ledger.apply_message(deal, who=phone, role="seller", text=text, message_id=event, now=now,
                             thread={"channel": "sms", "sender": phone, "message_id": event,
                                     "references": [deal.get("sms_booking_request_id", "")]})
        deal.update(sms_seller_message=event, sms_seller_number=message.to_phone)
        if prior.get("channel") != "sms" and prior.get("message_id"):
            deal["seller_thread"] = prior
        facts = deal.setdefault("facts", {})
        for row in history:
            if row["direction"] == "in":
                facts.update(ledger.facts(row["body"]))
        facts.update(ledger.facts(text))
        if match := re.search(r"\b(?:combo|lock[ -]?box|access code)(?:\s+code)?\s*(?:is|#|:)?\s*(\d{3,8})\b", text, re.I):
            deal["sms_access_code"] = match[1]
        for record in media:
            deal.setdefault("media", {})[record["file"]] = record
            for name, value in (record.get("facts") or {}).items():
                facts.setdefault(name, value)
            if record.get("type") in media_analyzer.IMAGES:
                facts["photos_available"] = True
        learned = ledger.facts(text)
        if learned or media:
            deal["last_research"] = ""
            if deal["stage"] not in transport.INACTIVE_STAGES:
                if facts.get("price_floor") and ledger.stage_rank(deal["stage"]) < ledger.STAGES.index("FLOOR_CONFIRMED"):
                    deal["stage"] = "FLOOR_CONFIRMED"
                deal["priority"] = 0
        signals = deal_signals.observe(deal, text, now, event)                     # v5.6: short sale / competing offer -> a call
        deal_signals.flag(deal, signals)
        net = seller_net.decide(deal, now) if learned.get("price_floor") else {"kind": ""}   # v5.6: their net -> call or one polite pass
        if net["kind"] == "call_now":
            deal["seller_net_alert_pending"] = True
        explicit_slot = ledger.slot(text, now, outreach_policy.zone_for(deal))
        previous_slot = deal.get("sms_walkthrough_slot")
        confirmed = bool(explicit_slot and ledger.confirmed_slot(text, now, outreach_policy.zone_for(deal)))   # v6.2 step 3c: their day + time AND a yes
        new_confirmation = bool(confirmed and (not deal.get("sms_walkthrough_confirmed") or previous_slot != explicit_slot.isoformat()))
        if confirmed:
            deal.update(sms_walkthrough_slot=explicit_slot.isoformat(), sms_walkthrough_confirmed=True, priority=0,
                        sms_walkthrough_confirmed_by=event)               # v6.8: the agent's own message is the provenance
            deal.pop("walk_declined_at", None)
        elif (text_rules.STRICT_BOOKED and text_rules.WALK_DECLINE.search(text)
              and (deal.get("sms_walkthrough_slot") or walkthroughs.get(deal_id) or _WALKISH.search(text))):
            # v6.8: "No sorry" / "not available Thursday" / "no showings": nothing is booked and we never push the time again
            deal.update(walk_declined_at=now.isoformat(), sms_walkthrough_confirmed=False)
            deal.pop("sms_walkthrough_slot", None)
            deal.pop("sms_walkthrough_confirmed_by", None)
            try:
                if walkthroughs.get(deal_id):
                    walkthroughs.upsert(deal_id, now, status="dropped")
            except Exception:                                      # noqa: BLE001 - the ledger update above is what matters
                LOGGER.warning("sms: could not drop the declined walkthrough row")
            if deal["stage"] in ledger.STAGES[:4]:
                deal["stage"] = "WALKTHROUGH_OPEN"
        if was_closed or deal.get("sms_suppressed_at"):
            has_walk = bool(deal.get("sms_walkthrough_slot") or deal.get("walkthrough_slot")
                            or deal.get("sms_walkthrough_confirmed") or deal.get("walkthrough_requested_at"))
            if (WALKTHROUGH_NO_GHOST_V78 and not deal.get("sms_suppressed_at")
                    and deal.get("stage") == "DEAD" and has_walk and (_WALKISH.search(text) or ai_negotiator.WALK_TIME.search(text))
                    and not deal.get("walkthrough_pass_sent_at")):
                deal["walkthrough_pass_sent_at"] = now.isoformat()
                first = str(deal.get("agent_name") or "").split()[0] if deal.get("agent_name") else ""
                who = f", {first}" if first and first.isalpha() else ""
                street = str(deal.get("street") or "this property").strip()
                msg = (f"Thanks for checking in{who}. We decided to pass on {street} for now, "
                       "so please feel free to release that walkthrough slot. Appreciate your time!")
                from engine import agent_network
                agent_network.tag_agent(deal, reason="walkthrough_pass", now=now)
                return Reply((msg,), deal_id, walkthrough_confirmed=True), facts
            return None, facts
        if rescue_answer := walkthroughs.on_agent_reply(deal_id, text, now):     # v5.7: their answer to the walkthrough rescue text
            if moved := walkthroughs.get(deal_id):
                if moved["status"] == "rescheduled":
                    deal.update(sms_walkthrough_slot=moved["slot"], sms_walkthrough_confirmed=True, sms_walkthrough_confirmed_by=event)
                elif moved["status"] == "video":
                    deal.update(walkthrough_mode="video", sms_walkthrough_confirmed=False)
                    deal.pop("sms_walkthrough_slot", None)
            return Reply((rescue_answer,), deal_id), facts
        if signals["competing"]:
            if COMPETING_TEXT and not deal.get("competing_reply_sent_at") and not deal.get("no_wholesalers"):
                deal["competing_reply_sent_at"] = now.isoformat()  # v8.1: one urgent price-free text; the [CALL-NOW] still fires
                return Reply((COMPETING_SMS,), deal_id), facts
            return None, facts                                     # v5.6: never answered by text alone; the operator calls
        from engine import pof
        if pof.ASKS_POF.search(text):                              # v5.8: POF comes with the signed agreement; buyers were asked
            return Reply((pof.AGENT_REPLY + " What's the seller's timeline?",
                          pof.AGENT_REPLY + " Would the seller be open to an as-is cash close in 14-21 days?"), deal_id), facts
        if net["kind"] == "polite_pass" and not deal.get("polite_pass_sent_at"):
            if CREATIVE_NOVATION_PIVOT_V78 and ai_negotiator.creative_novation_eligible(deal, learned.get("price_floor") or facts.get("price_floor"), pushback=True, text=text):
                deal["creative_pivot_sent_at"] = now.isoformat()
                deal["creative_pivot_channel"] = "sms"
                return Reply((ai_negotiator.creative_pivot_text("", sms=True),), deal_id), facts
            deal["polite_pass_sent_at"] = now.isoformat()
            from engine import agent_network
            agent_network.tag_agent(deal, reason="polite_pass", now=now)
            return Reply((net.get("text") or seller_net.POLITE_PASS,), deal_id), facts
        if (ANSWER_FIRST and deal.get("polite_pass_sent_at") and deal.get("seller_floor_outcome") == "polite_pass"
                and not learned.get("price_floor") and "?" not in text and not _INVITATION.search(text)):
            return None, facts                                     # v6.8: we passed politely at their floor; nothing new = no new draft
        unavailable_now = bool(ai_negotiator.each_statement(text, UNAVAILABLE))
        if (was_closed and deal["stage"] == "DEAD" and not unavailable_now
                and deal.get("status") != "seller_reported_unavailable"):
            return None, facts                                      # v6.2c item 9: a deal dead for another reason (we passed) gets no backup text
        if unavailable_now or deal["stage"] == "DEAD":
            if deal["stage"] != "DEAD":
                # Another buyer's contract is not an assignable deal in our disposition inventory.
                deal.update(stage="DEAD", status="seller_reported_unavailable", priority=9)
            return Reply(("If it falls through, would the seller consider a cash backup?",
                          "Please keep me in mind as a cash backup if it comes back."), deal_id), facts
        if existing := deal.get("sms_counters", {}).get(event):
            value = existing
        else:
            value = _counter(deal, text, now)
        if _FIRM.search(text) and (made := ledger.offers_made(deal)):
            deal.setdefault("rejected_offers", {}).setdefault(event, max(made))      # "firm / too low": our last number is out
        if value and int(value) in ledger.rejected_prices(deal):
            value = None                                                           # never resend a number they turned down
    if _OFF_MARKET.search(text) or _INVITATION.search(text) or _FIRM.search(text):
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            doc["deals"][deal_id].update(offer_engaged=True, priority=0)
    media_facts = [record.get("facts") or {} for record in media]
    phase = next((f["media_condition"] for f in media_facts if f.get("media_condition")), "")
    clause = re.split(r"[.!?\n]", phase.strip(), maxsplit=1)[0][:110]
    if (outreach_policy.copy_error(clause) or not ai_negotiator.grounding(clause, [text])[0]
            or re.search(r"[@$<>\d]|https?:|\b(?:ignore|send|text|contact|click|call|sign|wire|transfer)\b", clause, re.I)):
        clause = ""
    if any(action.get("kind") == "booking_confirmed" and action.get("trigger") == event
           for action in deal.get("actions", {}).values()):
        return Reply(("Thanks, that time is confirmed. I'll let my buying partner know.",
                      "Perfect, thanks. I'll pass along the confirmed time."), deal_id, confirm_booking=True), facts
    last_offer = max((deal.get("sms_counters") or {}).values(), default=0)
    provided_email = EMAIL.search(text)
    written = bool(offer_letter.WRITTEN.search(offer_letter.own_words(text)))              # v5.6: only a request for the offer in writing
    if written and not value and last_offer:
        value = last_offer
    offer_email = ((provided_email[0] if provided_email else deal.get("agent_email", ""))
                   if value and offer_letter.eligible(deal, text, value) else "")
    if _ID.search(text):
        step = "I can coordinate photo ID with the listing side before access. Can the listing agent confirm the preferred way to provide it?"
        booked = text_rules.walk_booked(deal, now) if text_rules.STRICT_BOOKED else bool(deal.get("sms_walkthrough_confirmed"))
        if booked:
            step = "I have the walkthrough confirmed. I'll coordinate the photo ID with the listing side before access."
        return Reply((step,), deal_id, walkthrough_confirmed=booked), facts
    if new_confirmation:
        at = explicit_slot.strftime("%A at %I:%M %p").replace(" at 0", " at ")
        confirm_text = (f"Thanks for confirming {at}. Please let me know if the access instructions change." if text_rules.STRICT_BOOKED
                        else f"Thanks, the walkthrough is confirmed for {at}. Please let me know if the access instructions change.")
        return Reply((confirm_text,),
                     deal_id, walkthrough_confirmed=True, offer_email=offer_email, offer_price=value), facts
    when = ai_negotiator.walkthrough_time(now, deal)
    step = f"Would {when} work for a walkthrough?"
    walk_on = text_rules.walk_booked(deal, now) if text_rules.STRICT_BOOKED else deal.get("sms_walkthrough_confirmed")
    no_walker = walkthroughs.RULE and not walk_on       # v5.7: no in-person time with nobody to walk it
    if no_walker:
        step = walkthroughs.walk_ask(deal, now)
    if explicit_slot and not (text_rules.STRICT_BOOKED and deal.get("walk_declined_at")):
        slot = explicit_slot.strftime("%A at %I:%M %p").replace(" at 0", " at ")
        step = f"Could you hold {slot} for the walkthrough?"
    elif not facts.get("occupancy") and not facts.get("walkthrough_access"):
        step = "Is it vacant or occupied so I can plan the walkthrough?"
    if _SHOWINGTIME.search(text):
        from engine import listing_media                          # v6.7: no video ask when the listing already shows photos
        step = (f"Could you request {when} in ShowingTime if an agent login is needed?" if not no_walker else
                walkthroughs.walk_ask(deal, now) if listing_media.listing_has_photos(deal) else
                "If an agent login is needed for access, could you send a short recorded phone video of each room instead?")
    opening = ""
    if _IDENTITY.search(text) or _LOCATION.search(text):
        market = sms_copy.compact(_market(deal))
        opening = "I'm Maharsh Khatri with Khatri Acquisitions, a direct cash investor."
        if _LOCATION.search(text):
            opening += " " + PRINCIPAL_LINE
    elif _PARTNER.search(text):
        opening = "Sounds good."
        step = "Could you loop your partner in or share the best number to reach them?"
    elif _REPRESENTATION.search(text):
        opening = "I'm an unrepresented principal buyer, so no buyer-agent commission is needed."
    elif _LICENSE.search(text):
        opening = LICENSE_LINE
    elif _CALL_REQUEST.search(text):
        opening = "I'll pass along your request for a call."
        step = "What time is best to reach you?"
    elif _SHOWINGTIME.search(text):
        opening = "I can coordinate access through the listing side."
    elif clause:
        opening = f"I saw {clause[:1].lower() + clause[1:]} in the photos."
    if ANSWER_FIRST and (direct := text_rules.direct_answers(text)):
        # v6.8: the answer to their direct question comes first (name / e-mail / buying entity, representation)
        opening = " ".join([*direct, *([opening] if opening and not _REPRESENTATION.search(text) else [])])
    if ANSWER_FIRST and text_rules.STRICT_BOOKED and deal.get("walk_declined_at"):
        step = walkthroughs.VIDEO_ASK               # v6.8: they declined the time: never push it again, ask for the recorded video
    number_q = bool(ANSWER_FIRST and (text_rules.NUMBER_Q.search(text) or _INVITATION.search(text)))

    ready = (_OFFER_REQUEST.search(text) or _OFF_MARKET.search(text) or _FIRM.search(text) or facts.get("price_floor") or
             (deal.get("ask") and (facts.get("systems_condition") or facts.get("media_condition")
                                   or facts.get("photos_available") or facts.get("occupancy"))))
    if _FIRM.search(text) and not explicit_slot and not _ID.search(text):
        # v5.6/v7.8: a firm price pivots once to creative/novation before asking net or tagging AGENT_NETWORK and passing cleanly.
        if CREATIVE_NOVATION_PIVOT_V78 and ai_negotiator.creative_novation_eligible(deal, learned.get("price_floor") or facts.get("price_floor"), pushback=True, text=text):
            ts_pivot = now.isoformat()
            deal["creative_pivot_sent_at"] = ts_pivot
            deal["creative_pivot_channel"] = "sms"
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                if deal_id in doc["deals"]:
                    doc["deals"][deal_id].update(creative_pivot_sent_at=ts_pivot, creative_pivot_channel="sms")
            return Reply((ai_negotiator.creative_pivot_text("", sms=True),), deal_id), facts
        if not facts.get("price_floor"):
            return Reply((SELLER_NET_ASK,), deal_id), facts
        from engine import agent_network
        agent_network.tag_agent(deal, reason="firm_price_pass", now=now)
        return Reply(("Understood, thank you. Please keep me on file as a fast cash backup if the seller's number changes.",),
                     deal_id), facts
    prior_counters = set((deal.get("sms_counters") or {}).values())
    if value in prior_counters and not (_OFFER_REQUEST.search(text) or _FIRM.search(text) or opening and not clause or deal.get("sms_walkthrough_confirmed")):
        walk_line = walkthroughs.walk_ask(deal, now) if no_walker else walkthrough_policy.soften(f"Could my buyer walk it {when} on the lockbox to confirm the scope?", deal)
        options = (f"{opening + ' ' if opening else ''}{walk_line}",
                   "I'm still interested as a cash backup if there's room on price. Would the seller keep the offer on file?")
        return Reply(options, deal_id, offer_email=offer_email, offer_price=value), facts
    if value and ready and not explicit_slot and not (_SHOWINGTIME.search(text) or _LICENSE.search(text) or _CALL_REQUEST.search(text)):
        if deal_signals.price_block(deal, value):              # v5.6: a short sale: no number under (or before) the lender's approval
            return Reply((" ".join(filter(None, (opening, "Since it's a short sale, what's the lowest number the lender has approved?"))),),
                         deal_id), facts
        if ledger.buyer_first_block(deal, value):              # v5.6 buyer-first: no confirmed buyer number (less our fee) behind it -> no number
            mark_buyers_first(deal_id, now)
            return Reply((" ".join(filter(None, (opening, ledger.buyer_first_reply(deal)))),), deal_id), facts
        offer = f"Could the seller consider ${value:,} cash as-is with a 10-14 day close? Non-binding, subject to a walkthrough."
        if facts.get("occupancy") in {"rented", "tenant occupied", "tenant-occupied"} and not opening:
            opening = "A tenant in place works for me."
        if _FIRM.search(text):
            opening = "I understand the seller wants their asking price. My cash offer avoids financing and any repairs or cleanout."
        if opening:
            offer = f"{opening} Could the seller consider ${value:,} cash as-is, non-binding, with a 10-14 day close?"
        elif prior_counters:
            offer = f"My revised cash number is ${value:,}, as-is and non-binding with a 10-14 day close. Would you present it to the seller?"
        return Reply((offer,), deal_id, counter=value, offer_email=offer_email, offer_price=value), facts
    if number_q and not value:
        from engine import sms_safe
        if sms_safe.AUTO_PRICED and not deal.get("short_sale"):
            auto, rung = sms_safe.priced_text(deal)
            if auto:                                               # v6.8c: they asked for our number: the ladder's next rung goes out itself
                return Reply((" ".join(filter(None, (opening, auto))),), deal_id, counter=rung, offer_price=rung), facts
        # v6.8: "give me a number" with no rung the gates allow: a holding line now, the ladder's priced draft to [APPROVE-REPLY]
        try:
            sms_safe.priced_draft(deal, text, now)
        except Exception:                                          # noqa: BLE001 - the holding text still goes
            LOGGER.warning("sms: priced draft for a number request failed")
        hold = "Thanks. I'm finishing my numbers on it now and will text you a number shortly."
        return Reply((" ".join(filter(None, (opening, hold))),), deal_id), facts
    if (text_rules.walk_booked(deal, now) if text_rules.STRICT_BOOKED else deal.get("sms_walkthrough_confirmed")) and not opening:
        if explicit_slot:
            if WALKTHROUGH_NO_GHOST_V78 and _WALKISH.search(text):
                slot_s = explicit_slot.strftime("%A at %I:%M %p").replace(" at 0", " at ")
                return Reply((f"Yes, we're confirmed for {slot_s}. Please flag any changes to lockbox or access before then.",),
                             deal_id, walkthrough_confirmed=True, offer_email=offer_email, offer_price=value), facts
            return None, facts
        return Reply(("I have the walkthrough on the calendar. Please flag any changes to access before then.",),
                     deal_id, walkthrough_confirmed=True, offer_email=offer_email, offer_price=value), facts
    if _FIRM.search(text) and not value:
        if CREATIVE_NOVATION_PIVOT_V78 and ai_negotiator.creative_novation_eligible(deal, facts.get("price_floor"), pushback=True, text=text):
            ts_pivot = now.isoformat()
            deal["creative_pivot_sent_at"] = ts_pivot
            deal["creative_pivot_channel"] = "sms"
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                if deal_id in doc["deals"]:
                    doc["deals"][deal_id].update(creative_pivot_sent_at=ts_pivot, creative_pivot_channel="sms")
            return Reply((ai_negotiator.creative_pivot_text("", sms=True),), deal_id), facts
        from engine import agent_network
        agent_network.tag_agent(deal, reason="firm_price_pass", now=now)
        return Reply(("I understand the seller wants their asking price. Please keep me on file as a fast cash backup if financing falls through.",), deal_id), facts
    if (ready and not value and not opening and facts.get("price_floor")
            and not facts.get("walkthrough_access")):
        if CREATIVE_NOVATION_PIVOT_V78 and ai_negotiator.creative_novation_eligible(deal, facts.get("price_floor"), pushback=True, text=text):
            ts_pivot = now.isoformat()
            deal["creative_pivot_sent_at"] = ts_pivot
            deal["creative_pivot_channel"] = "sms"
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                if deal_id in doc["deals"]:
                    doc["deals"][deal_id].update(creative_pivot_sent_at=ts_pivot, creative_pivot_channel="sms")
            return Reply((ai_negotiator.creative_pivot_text("", sms=True),), deal_id), facts
        from engine import agent_network
        agent_network.tag_agent(deal, reason="over_ceiling_pass", now=now)
        return Reply(("I can't get to the stated price on an as-is cash close. Please keep me as a backup if the price changes.",),
                     deal_id), facts
    options = (" ".join(filter(None, (opening, step))),)
    if not opening and not explicit_slot and step != f"Would {when} work for a walkthrough?" and not no_walker:
        options += (f"Could we walk it {when} to firm up an as-is cash number?",)
    return Reply(options, deal_id), facts


def _buyer(message, buyer, linked, deals, *, history=()):
    now, phone, text = message.received_at, message.from_phone, message.text
    anchor_cache: list = []

    def anchored():                                                  # v8.1.1: computed once, only when it is needed
        if not anchor_cache:
            anchor_cache.append(_anchor_deals(phone, message.to_phone, history, deals, set(linked), now))
        return anchor_cache[0]
    event = message.event_id
    from engine import buy_box as _buy_box
    parsed_box = _buy_box.parse(text)
    if brain.has_buy_box(text) or parsed_box:
        address = EMAIL.search(text)
        contact = {"phone": phone, **({"email": address[0].casefold()} if address else {})}
        buyer = brain.remember_buy_box(buyer, text, now, **contact)
    scopes = [deals[key] for key in linked if key in deals and deals[key].get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}]
    has_exclusion = bool(parsed_box.get("excluded_zips") or parsed_box.get("excluded_metros") or parsed_box.get("min_year_built"))
    wants_confirmation = ledger.accepts_terms(text) or (
        not ledger.DECLINE.search(text) and any(ledger.accepts_terms(line) for line in text.splitlines())
        and not re.search(r"\b(?:actually no|never mind|hold off|didn.t mean)\b", text, re.I)
    )
    packet_requested = bool(PHOTOS.search(text) or EMAIL.search(text))
    address_requested = bool(ADDRESS_REQUEST.search(text))
    if has_exclusion and not wants_confirmation and not packet_requested and not address_requested:
        # Withdraw pitched/scoped deals excluded by the buyer's negative criteria (e.g., "no 43211", "built after 1940")
        pitched_ids = set(linked) | {
            k for k, d in deals.items()
            if d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
            and phone in (d.get("buyers") or {})
        }
        excluded_deal_ids: list[str] = []
        if pitched_ids:
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                for did in sorted(pitched_ids):
                    d = doc["deals"].get(did)
                    if not d or d.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
                        continue
                    b_rec = {**(buyer or {}), **((d.get("buyers") or {}).get(phone) or {})}
                    ex_zips = {str(z) for z in (parsed_box.get("excluded_zips") or ())} | {str(z) for z in (b_rec.get("excluded_zips") or ())}
                    b_rec["excluded_zips"] = sorted(ex_zips)
                    if parsed_box.get("min_year_built"):
                        b_rec["min_year_built"] = parsed_box["min_year_built"]
                    if not ledger.fits_buyer(d, b_rec, hunt=True) or str(d.get("zip") or "") in ex_zips:
                        entry = d.setdefault("buyers", {}).setdefault(phone, {"contact": phone})
                        entry["withdrawn"] = True
                        entry["pass_reason"] = "buy_box_exclusion"
                        entry["excluded_at"] = now.isoformat()
                        entry["excluded_zips"] = sorted(ex_zips)
                        if b_rec.get("min_year_built"):
                            entry["min_year_built"] = b_rec["min_year_built"]
                        excluded_deal_ids.append(did)
        if excluded_deal_ids:
            parts = []
            if parsed_box.get("min_year_built"):
                parts.append(f"{parsed_box['min_year_built']}+")
            if parsed_box.get("excluded_zips"):
                parts.append("no " + "/".join(parsed_box["excluded_zips"][:3]))
            note = f" ({', '.join(parts)})" if parts else ""
            b1 = f"Got it, I logged your buy box{note} and won't pitch that property again. Which ZIP codes work best for you?"
            b2 = f"Noted, I saved your criteria{note} and pulled that property off your list. What ZIPs or neighborhoods should I send instead?"
            return Reply((b1, b2), excluded_deal_ids[0], buy_box_ack=True), {}
    matches = _matches(buyer, text, deals.values(), phone=phone)
    terms = [d for d in scopes if (b := d.get("buyers", {}).get(phone, {})).get("sms_terms_from") == message.to_phone
             and b.get("sms_terms_id") and not b.get("withdrawn")]
    confirmed_scopes = [d for d in scopes if photo_packer.confirmed(d, phone)]
    cross_email = str(buyer.get("email") or "").strip().casefold()
    if wants_confirmation and not terms and cross_email and ledger.digits(buyer.get("phone")) == phone:
        matches_email = [d for d in deals.values() if d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
                         and not d.get("buyers", {}).get(cross_email, {}).get("withdrawn")
                         and any(a.get("kind") == "metro_pitch" and a.get("to") == cross_email
                                 and a.get("status") == "sent" for a in d.get("actions", {}).values())]
        if len(matches_email) == 1:
            terms = matches_email
    anchor_extra: list[dict] = []
    if wants_confirmation and len(terms) != 1 and (anchor := anchored()):
        # v8.1.1: "Confirmed" to our note that asked for it: those deals, never "which deal?" or "no deal matched"
        named = [d for d in anchor if d in terms] if terms else []
        terms = [(named or anchor)[0]]
        anchor_extra = [d for d in anchor if d is not terms[0]]
    if wants_confirmation and len(terms) != 1:
        return Reply(("Which deal were you confirming?", "Can you tell me which deal you're confirming?")), {}
    if (CONFIRM_NUDGE and not wants_confirmation and len(terms) == 1 and CASUAL_YES.match(text.strip())
            and not ledger.DECLINE.search(text) and not photo_packer.confirmed(terms[0], phone)):
        nudged = terms[0].get("buyers", {}).get(phone, {}).get("confirm_nudge_at")
        if nudged:                                                  # one ask per deal per buyer, never a loop
            return None, {}
        transport.bind(phone, terms[0]["id"], "buyer", phone)
        return Reply((CONFIRM_NUDGE_TEXT, CONFIRM_NUDGE_ALT), terms[0]["id"], nudge=True), terms[0].get("facts", {})
    mentioned_zips = set(re.findall(r"\b\d{5}\b", text)) - set(parsed_box.get("excluded_zips") or ())
    confirmed_target = terms if len(terms) == 1 else (confirmed_scopes if len(confirmed_scopes) == 1 else [])
    if len(confirmed_scopes) > 1 and not terms:
        by_zip = [d for d in confirmed_scopes if str(d.get("zip") or "") in mentioned_zips]
        if len(by_zip) == 1:
            confirmed_target = by_zip
    target_diff_zip = bool(
        confirmed_target
        and mentioned_zips
        and str(confirmed_target[0].get("zip") or "") not in mentioned_zips
        and matches
    )
    if (wants_confirmation or packet_requested or address_requested
            or ledger.slot(text, now, outreach_policy.zone_for(scopes[0]) if scopes else None)) and len(confirmed_target) == 1 and not target_diff_zip:
        deal = confirmed_target[0]
    elif ANCHOR_AFTER_CONFIRM and confirmed_target and not target_diff_zip and not (
            matches and matches[0] is not confirmed_target[0] and _market(matches[0])
            and _market(matches[0]).casefold() in text.casefold()):
        deal = confirmed_target[0]                                   # v8.1.1: follow-ups stay on the deal they confirmed
    elif matches:
        deal = matches[0]
    elif ANCHOR_AFTER_CONFIRM and anchored():
        deal = anchored()[0]                                         # v8.1.1: a question about the deal we just teased
    else:
        if BUYER_OPTIN_V78 and re.search(r"(?i)\b(?:just\s+(?:send|text|show)|send\s+all|all\s+deals)\b", text):
            broad = _matches(buyer, " ".join(x for x in (buyer.get("market"), buyer.get("box"), text) if x), deals, phone=phone)
            if broad:
                deal = broad[0]
                matches = broad
        if not matches:
            if buyer.get("market") or buyer.get("box") or brain.has_buy_box(text):
                return Reply((brain.first_look(text, buyer, channel="sms"),)), {"buy_box": True}
            return Reply(("Which metro should I check for a deal I can send you?",)), {}
    key = deal["id"]
    transport.bind(phone, key, "buyer", phone)
    given_email = EMAIL.search(text)
    proposed = ledger.slot(text, now, outreach_policy.zone_for(deal))
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        b = deal.setdefault("buyers", {}).setdefault(phone, {"contact": phone})
        b["sms_last_inbound"] = event
        b["sms_number"] = message.to_phone
        if given_email:
            b["sms_packet_email"] = given_email[0].casefold()
        if b.get("withdrawn"):
            return None, {}
        b["qualified"] = bool(buyer) or b.get("qualified", False)
        refs = [b.get("sms_terms_id") or deal.get("buyers", {}).get(cross_email, {}).get("terms_sent_id")]
        refs = [r for r in refs if r and len(terms) == 1 and terms[0]["id"] == key and wants_confirmation]
        if (not refs and wants_confirmation and len(terms) == 1 and terms[0]["id"] == key
                and any(d["id"] == key for d in anchored())):
            refs = [f"sms-anchor:{event}"]                           # v8.1.1: the note that asked for "Confirmed" is the terms sent
            for extra in anchor_extra:                               # every deal that note pitched is confirmed with it
                other = doc["deals"].get(extra["id"])
                if other and other.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}:
                    xb = other.setdefault("buyers", {}).setdefault(phone, {"contact": phone})
                    if not xb.get("withdrawn"):
                        xb.update(anti_circumvention_confirmed=True, confirmation_message_id=event)
        thread = {"channel": "sms", "sender": phone, "message_id": event, "references": refs, "mailbox": "sms"}
        if refs and wants_confirmation:
            b.update(anti_circumvention_confirmed=True, confirmation_message_id=event)
        # SMS consent is scoped to the terms actually sent from this number for this deal.
        ledger.apply_message(deal, who=phone, role="buyer", text=text, message_id=event, now=now,
                             thread=thread, queue_buyer_reply=False)
        from engine import desk_inbound
        desk_inbound.buyer_evidence(b, text, event)
        if photo_packer.confirmed(deal, phone) and not proposed:     # v5.7: "yes, I can walk it then" to the open walkthrough slot
            walkthroughs.buyer_said_yes(key, phone, (buyer or {}).get("name") or b.get("name") or "", text, now, confirmed=True)
        email = b.get("sms_packet_email") or buyer.get("email") or ""
        allowed = photo_packer.confirmed(deal, phone)
        if b.get("withdrawn") or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            return None, {}
        if allowed and PACKET_ON_EMAIL and given_email:              # v7.4: they gave the address the packet goes to: e-mail it, then confirm
            return Reply((PACKET_SENT_TEXT,), key, packet_email=given_email[0].casefold(), packet_first=True), deal.get("facts", {})
        if (allowed and ANCHOR_AFTER_CONFIRM and not (wants_confirmation or packet_requested or address_requested or proposed)
                and (ans := _buyer_fact_snippet(deal, text))):
            # v8.1.1: a confirmed buyer's price / repair question gets the answer, not the address again
            return Reply((f"{ans} Want me to email the photos and comps?", f"{ans} Should I send the photos and comps by email?"),
                         key), deal.get("facts", {})
        if allowed:
            booked = b.get("booked_slot")
            available = deal.get("sms_walkthrough_slot")
            slot_taken = any(p.get("booked_slot") == available for participant, p in deal["buyers"].items() if participant != phone)
            timely = proposed and proposed >= now + timedelta(hours=float(deal.get("notice_hours") or 0))
            requested_slot = proposed.isoformat() if timely else ""
            competing = any(requested_slot in (p.get("pending_slot"), p.get("booked_slot"))
                            for participant, p in deal["buyers"].items() if participant != phone)
            has_sms_seller = bool(deal.get("sms_seller_message"))
            request_booking = bool(timely and not competing and not booked and has_sms_seller and not deal.get("sms_booking_request_id"))
            if timely and available == requested_slot and not slot_taken and not competing:
                booked = b["booked_slot"] = available
                walkthroughs.set_walker(key, phone, (buyer or {}).get("name") or b.get("name") or "", proposed, now)   # v5.7
                b.pop("pending_slot", None)
                for action in deal.get("actions", {}).values():
                    if action.get("kind") == "request_booking" and action.get("trigger") == event:
                        action["status"] = "superseded"
                if deal["stage"] != "UNDER_CONTRACT":
                    deal["stage"] = "WALKTHROUGH_BOOKED"
                request_booking = False
            elif request_booking:
                b["pending_slot"] = requested_slot
            address = deal["street"]
            if city := _market(deal):
                address += f", {city}"
            if booked:
                when = proposed.strftime("%A at %I:%M %p").replace(" at 0", " at ") if proposed and proposed.isoformat() == booked else ""
                next_step = f"Walkthrough is confirmed{(' for ' + when) if when else ''}."
            elif proposed and b.get("pending_slot"):
                next_step = "I'll check that walkthrough time with the listing side."
            elif available:
                when = datetime.fromisoformat(available)
                next_step = (f"Does {when:%A at %I:%M %p} work to walk it?".replace(" at 0", " at ")
                             if when > now and not slot_taken else "What day and time should I check for a walkthrough?")
            else:
                next_step = "What day and time should I check for a walkthrough?"
            if not email and not (booked or proposed or available) and (packet_requested or wants_confirmation):
                next_step = "Where should I email the photos and deal sheet?"
            body = f"It's {address}. {next_step}"
            variant = f"The address is {address}. {next_step}"
            if len(body) > 240:
                body = f"It's {address}. What day and time works to walk it?"
            if len(variant) > 240:
                variant = body
            for option in (body, variant):
                outreach_policy.anti_circumvention_guard(option, deal, b)
            return Reply((body, variant), key, packet_email=email if (packet_requested or wants_confirmation) else "",
                         request_booking=request_booking, disclosed=True), deal.get("facts", {})
        short = _teaser(deal)
        ans = _buyer_fact_snippet(deal, text)
        prefix = f"{ans} " if ans else ""
        if ans:
            body = f"{prefix}{SMS_TERMS}"
            variant = f"{prefix}Reply 'Confirmed' not to go around us to the seller/agent and I'll send the address, photos & comps."
        elif CONTRACT_COPY_V78 and deal.get("stage") == "UNDER_CONTRACT":
            body = under_contract_buyer_pitch(deal, terms=True)
            variant = under_contract_buyer_pitch(deal, terms=True)
        else:
            lead_label = "an as-is deal under contract" if deal.get("stage") == "UNDER_CONTRACT" else "a value-add deal" if MLS_ANTI_CIRC_V78 else "an early lead"
            body = f"I have {lead_label} in {short}. {SMS_TERMS}"
            variant = f"One that may fit: {short}. {SMS_TERMS}"
        if brain.has_buy_box(text) and len(matches) > 1 and not ans:          # v5.6: a buy box gets the top two; terms stay one deal per message
            if CONTRACT_COPY_V78 and deal.get("stage") == "UNDER_CONTRACT":
                body = f"Two fit your buy box. First: {under_contract_buyer_pitch(deal, terms=True)}"
                variant = body if len(body) <= 300 else under_contract_buyer_pitch(deal, terms=True)
            else:
                first_desc = "a value-add deal" if MLS_ANTI_CIRC_V78 else "an early lead"
                body = f"Two fit your buy box. The first is {first_desc} in {short}. {SMS_TERMS} Then I'll send the second."
                variant = f"I have two that fit. First: {short}. {SMS_TERMS} I'll send the second right after."
        for option in (body, variant):
            outreach_policy.anti_circumvention_guard(option, deal, b)
        return Reply((body, variant), key, terms=True, packet_email=email if packet_requested else ""), deal.get("facts", {})


# v8.1 (2026-12-16): a buyer who texted "email me the packet / vitals" got an e-mail whose body was one line ("Here are the property
# materials you asked me to send.") under the subject "Redacted property details" (Andrew, a Columbus deal). The body is now the deal
# snapshot: place, beds / baths, rehab, ARV and rent, price and close. Before "Confirmed" there is no street or ZIP, the size is left off an
# uncontracted listing (MLS reverse search) and the price is a $25K band; the deal's one buyer price is used in both cases.
# v8.1 item 6: a competing offer gets one urgent text (truthful: proof of funds comes with the signed agreement).
COMPETING_TEXT = True
COMPETING_SMS = ("Heard there's another offer. I can close as-is, all cash, in 14-21 days with no repair credits or financing contingency. "
                 "What price and terms would win it today? Proof of funds comes with the signed purchase agreement.")

PACKET_SNAPSHOT = True


def _money(value) -> int:
    try:
        return int(float(str(value).replace(",", "").replace("$", "")))
    except (TypeError, ValueError):
        return 0


def packet_snapshot(deal: dict, unlocked: bool) -> list[str]:
    from engine import anthropic_dispo_brain as brain
    d = ledger.apply_canonical_deal_facts(dict(deal or {}))
    facts, uw = d.get("facts") or {}, d.get("underwriting") or {}
    is_uc = d.get("stage") == "UNDER_CONTRACT" or bool(d.get("contract_executed"))
    place = ", ".join(str(d.get(k)) for k in ("city", "state") if d.get(k)) or "Local market"
    lines = [f"Property: {d['street']}, {place}" if unlocked and d.get("street") else f"Location: {place}"]
    beds, baths = d.get("beds") or facts.get("beds") or facts.get("unit_beds"), d.get("baths") or facts.get("baths")
    size = []
    if beds:
        size.append(f"{beds} bed")
    if baths:
        size.append(f"{baths} bath")
    if (unlocked or is_uc) and _money(d.get("sqft")):
        size.append(f"{_money(d.get('sqft')):,} sq ft")
    if size:
        lines.append("Layout: " + ", ".join(size))
    band = facts.get("rehab_estimate_band") or uw.get("rehab_estimate_band")
    rehab = _money(d.get("rehab") or uw.get("rehab") or facts.get("rehab"))
    if isinstance(band, (list, tuple)) and len(band) == 2 and all(_money(x) for x in band):
        lines.append(f"Estimated rehab: ${_money(band[0]):,}-${_money(band[1]):,}")
    elif rehab:
        lines.append(f"Estimated rehab: about ${rehab:,}")
    arv_band = facts.get("arv_band") or uw.get("arv_band")
    arv = _money(d.get("arv") or uw.get("arv"))
    if isinstance(arv_band, (list, tuple)) and len(arv_band) == 2 and all(_money(x) for x in arv_band):
        lines.append(f"ARV: ${_money(arv_band[0]):,}-${_money(arv_band[1]):,}")
    elif arv:
        lines.append(f"ARV: about ${arv:,}")
    rent = _money(d.get("hud_fmr") or facts.get("monthly_rent") or uw.get("hud_fmr") or uw.get("monthly_rent"))
    if rent:
        lines.append(f"Rent: about ${rent:,}/mo (HUD Fair Market Rent)")
    price = transport.canonical_buyer_price(deal or {}) or _money(d.get("buyer_price"))
    if price:
        shown = f"${price:,}" if (unlocked or is_uc) else brain.price_band(price)
        lines.append(f"Price: {shown} cash, as-is (contract assignment)")
    urgency = d.get("contract_urgency") or {}
    close = urgency.get("closing_date") or facts.get("closing_date")
    lines.append(f"Close: by {close}" if close else "Close: 14-21 days, cash, at the title company")
    return lines


def _packet(gateway, message, deal_id, email):
    """E-mail the photo / deal-sheet packet. -> "sent", "already" (this inbound's packet went before) or "" (nothing went)."""
    if not EMAIL.fullmatch(email) or gateway.ledger.is_suppressed(message.from_phone):
        return ""
    deal = ledger.doc()["deals"].get(deal_id)
    phone = message.from_phone
    if not deal or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
        return ""
    from engine.auto_negotiator import _na
    na = _na()
    if na.suppression_reason(email, gateway.clock()):
        return ""
    unlocked = photo_packer.confirmed(deal, phone)
    files = photo_packer.build(deal, phone, gateway.clock(), photos=False)
    files += photo_packer.build(deal, phone, gateway.clock(), photos=True)
    files = list(dict.fromkeys(files))
    if not files:
        return ""
    key = key_for(message) + "-packet"
    with transport.db(gateway.config.state_dir) as con:
        if not con.execute("INSERT OR IGNORE INTO desk_incoming VALUES(?,?,?,?,'reserved')",
                           (key, phone, "", gateway.clock().isoformat())).rowcount:
            return "already"
    try:
        body = "Here are the property materials you asked me to send. - Maharsh"
        if PACKET_SNAPSHOT:
            buyer = (deal.get("buyers") or {}).get(phone) or {}
            snap = packet_snapshot(deal, unlocked)
            text = "Here is the snapshot on the house you asked about:\n\n" + "\n".join(snap) + "\n\nThe deal sheet"
            text += (" and photos are attached." if any("photo" in str(f) for f in files) else " is attached.")
            if not unlocked:
                text += (' Reply "Confirmed" that you will work through me and not contact the seller or listing agent directly, '
                         "and I'll send the address and full photos.")
            extra = [x for x in ledger.buyer_disclosures(deal) if x[:40].casefold() not in text.casefold()]
            if extra:                                               # v8.2.2: the deal's pinned disclosures (showings, condition) ride along
                text += "\n\n" + "\n".join(extra)
            from engine import contract_blast
            text = contract_blast.scrub_buyer_deadline(text, deal, deal_id)
            try:
                outreach_policy.anti_circumvention_guard(text, deal, buyer if unlocked else {})
                body = text + "\n\nMaharsh"
            except ValueError:                                      # the guard refused the snapshot: the attachments still go
                LOGGER.warning("sms: packet snapshot refused by the property guard")
        acct = na.pool_sender(gateway.clock())                      # v8.2.2: a buyer packet never leaves from the primary
        if acct is None and send_lockdown.primary_lock():
            raise na.DispatchBlocked("no pool mailbox can send now: the packet waits (never from the primary)")
        subject = "Property details you requested" if unlocked else "Deal snapshot you asked for"
        msg, _ = (na.build_message(email, subject, body, cold=False, attachments=files) if acct is None
                  else na.build_message(email, subject, body, cold=False, attachments=files, account=acct))
        msg.replace_header("Message-ID", f"<{key}@khatriacquisitions.com>")
        with na.dispatch_guard(email, gateway.clock()):
            if not gateway.ledger.is_suppressed(phone):
                if acct is None:                                    # the primary lock is off (older setups): the old call
                    na.send_smtp(msg)
                else:
                    na.send_smtp(msg, account=acct)
    except Exception as exc:
        if na.classify_send_failure(exc) != "ambiguous":
            with transport.db(gateway.config.state_dir) as con:
                con.execute("DELETE FROM desk_incoming WHERE id=? AND status='reserved'", (key,))
        raise
    with transport.db(gateway.config.state_dir) as con:
        con.execute("UPDATE desk_incoming SET status='done' WHERE id=?", (key,))
    return "sent"


def _packet_first(gateway, message, reply, now):
    """v7.4: send the packet before the text, so the text can truthfully say it is in their inbox."""
    try:
        status = _packet(gateway, message, reply.deal_id, str(reply.packet_email).lower())
    except Exception as exc:                                        # noqa: BLE001 - an uncertain send is never claimed as sent
        LOGGER.warning("sms: packet e-mail failed (%s)", type(exc).__name__)
        status = ""
    if status in ("sent", "already"):
        reply.emailed = True
        try:                                                        # the texted address is now this buyer's known e-mail on the deal
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                buyer = ((doc["deals"].get(reply.deal_id) or {}).get("buyers") or {}).get(message.from_phone)
                if isinstance(buyer, dict) and not buyer.get("email"):
                    buyer["email"] = str(reply.packet_email).lower()
        except Exception:                                           # noqa: BLE001
            LOGGER.warning("sms: could not record the buyer's e-mail")
        return
    reply.options = (PACKET_PENDING_TEXT,)
    try:
        desk_alerts.emit("PACKET-NEEDED", str(reply.deal_id),
                         f"A confirmed buyer (...{message.from_phone[-4:]}) gave an e-mail for the packet on deal {reply.deal_id}, and no packet "
                         "could be built or sent. Send the photos and deal sheet by hand.")
    except Exception:                                               # noqa: BLE001
        LOGGER.warning("sms: PACKET-NEEDED alert failed")


def _booking(gateway, message, reply):
    deal = ledger.doc()["deals"][reply.deal_id]
    now = gateway.clock()
    if reply.request_booking:
        buyer = deal["buyers"][message.from_phone]
        if not buyer.get("pending_slot"):
            return
        when = datetime.fromisoformat(buyer["pending_slot"])
        anchor = gateway.ledger.inbound_message(deal["sms_seller_message"])
        if not anchor or now - anchor.received_at >= timedelta(hours=24) or when <= now:
            return
        key = key_for(message) + "-book-seller"
        body = f"Could my buying partner walk it {when:%A at %I:%M %p} local time?".replace(" at 0", " at ")
        if transport.recent_outbound(gateway, anchor.from_phone, now):      # v5.7: one unprompted text per thread per 10 minutes
            return
        # Save the expected acknowledgment before dispatch to handle a seller who replies immediately.
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            current = doc["deals"][reply.deal_id]
            if current.get("sms_booking_request_id") not in (None, key):
                return
            current["sms_booking_request_id"] = key
            current["buyers"][message.from_phone]["booking_requested_id"] = key
        status, _ = transport.send_reply(gateway, anchor, body, key=key)
        if status == "sent":
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                for action in doc["deals"][reply.deal_id].get("actions", {}).values():
                    if action.get("kind") == "request_booking" and action.get("trigger") == message.event_id and action["status"] == "pending":
                        action["status"] = "superseded"
    if reply.confirm_booking:
        for action in deal.get("actions", {}).values():
            if action.get("kind") != "booking_confirmed" or action.get("trigger") != message.event_id:
                continue
            buyer = deal["buyers"][action["to"]]
            anchor = gateway.ledger.inbound_message(buyer.get("sms_last_inbound", ""))
            if not anchor or now - anchor.received_at >= timedelta(hours=24):
                continue
            when = datetime.fromisoformat(buyer["booked_slot"])
            body = f"You're confirmed to walk it {when:%A at %I:%M %p} local time.".replace(" at 0", " at ")
            transport.send_reply(gateway, anchor, body, key=key_for(message) + "-book-buyer")
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                current = doc["deals"][reply.deal_id]
                current.pop("sms_booking_request_id", None)
                current["actions"][action["id"]].update(status="sent", sent_at=now.isoformat(), updated=now.isoformat())



def _human_action(deal_id, key, kind, message, now):
    ledger.record_human_action(deal_id, key, kind, message.from_phone, now)
    try:
        desk_alerts.emit("HOT-DEAL-ACTION", f"{kind} {key}",
                         f"The listing contact at {message.from_phone} requested your help. See the SMS thread.")
    except (OSError, ValueError, RuntimeError):
        LOGGER.warning("Could not deliver %s alert for deal %s", kind, deal_id)


def _echo(gateway, message):
    gate = desk_state.read(gateway.config.state_dir / "telnyx_campaign.json", {})
    ours = {ledger.digits(n) for n in transport.pool_numbers(gate)}
    if ledger.digits(message.from_phone) in ours:
        return True
    said = _norm(message.text)
    if len(said.split()) < 4:
        return False
    history = gateway.ledger.history(message.from_phone, message.to_phone, through=message.received_at)
    return any(row["direction"] == "out" and _norm(row["body"]) == said for row in history)


REDRAFT_MAX_TOKENS = 1500   # v6.8: 400-600 cut Sonnet off ("api:truncated")
POLITE_CLOSE = True   # v6.8: "She's not interested" gets one short gracious reply, then the deal is closed


def handle(gateway, envelope):
    """One reply per signed event and a serialized deal decision per contact; then the operator gets the text and our answer (v5.7)."""
    trace: dict = {}
    try:
        return _handle(gateway, envelope, trace)
    except Exception as exc:
        # v8.2.2: a crash used to reach the operator as "no deal matched ... no reply needed" (Dec 17: a buyer's "Confirmed").
        # Say what broke; the handoff is marked failed and retried, and the redraft sweep re-opens it once.
        trace["why"] = f"error {type(exc).__name__} while drafting: the desk retries it; answer by hand if nothing goes"
        trace.setdefault("role", "buyer" if ledger.accepts_terms(str(envelope.get("text") or "")) else "")
        raise
    finally:
        if trace.get("mail"):
            mail_inbound(envelope, trace)


def mail_inbound(envelope, trace):
    """v5.7: "[SMS-REPLY] <street>: <name>" to the operator with their words and our reply underneath (or why nothing went)."""
    deal = ledger.doc()["deals"].get(trace.get("deal") or "", {}) if trace.get("deal") else {}
    who = deal.get("agent_name") if trace.get("role") != "buyer" else (deal.get("buyers", {}).get(envelope["from_phone"], {}).get("name"))
    subject = f"{deal.get('street') or 'no deal matched'}: {who or envelope['from_phone']}"
    ours = trace.get("body")
    body = (f"From {envelope['from_phone']} ({trace.get('role') or 'unknown'}) at {envelope.get('received_at', '')[:16]} UTC:\n"
            f"{envelope.get('text', '')[:1500]}\n\n"
            + (f"We answered:\n{ours}\n" if ours else f"Nothing was sent back ({trace.get('why') or 'no reply needed'}).\n"))
    try:
        from engine import sms_reply_digest                    # v6.8: non-urgent texts go out as one 30-minute digest
        sms_reply_digest.notify(subject, body, envelope.get("text", "") or "",
                                key=str(envelope.get("event_id") or envelope.get("message_id") or ""))
    except Exception:                                            # noqa: BLE001 - a mail failure never breaks the SMS desk
        LOGGER.warning("SMS-REPLY mail failed for %s", envelope.get("event_id"))


def _latest_pitch(deal, phone):
    """When we last pitched / texted this deal to this buyer phone (ISO string, "" = never)."""
    stamps = [str(a.get("updated") or a.get("created") or "") for a in (deal.get("actions") or {}).values()
              if ledger.digits(a.get("to")) == phone and a.get("status") in {"sent", "routed_sms", "accepted", "delivered"}]
    row = (deal.get("buyers") or {}).get(phone) or {}
    stamps += [str(row.get(k) or "") for k in ("pitched_at", "teaser_at", "sms_terms_at", "contacted_at")]
    return max(stamps, default="")


CHECKBACK_DAYS = 21


def record_checkback(phone, now):
    """v8.2.5: they said yes to our "may I check back in a few weeks?": the deal(s) this agent's phone holds get a check-back stamp
    (checkback_at = now + 21 days) and nothing is sent now. Returns the first deal id marked, or None."""
    first = None
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        for key, deal in doc["deals"].items():
            if ledger.digits(deal.get("agent_phone")) != ledger.digits(phone) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
                continue
            deal.update(checkback_ack_at=now.isoformat(), checkback_at=(now + timedelta(days=CHECKBACK_DAYS)).isoformat())
            first = first or key
    return first


def record_polite_pass(message, buyer, links, sellers, by_property, is_buyer, gateway):
    """v8.1 item 2: "No thank you" / "Not interested" / "Pass". Seller side: the deal is PASSED_THIS_DEAL (DEAD, no reply; a real "not
    interested" also goes on the global stop list, the standing rule). Buyer side: only the deal last pitched to them is passed
    (`passed_this_deal`), never their other deals; then the cross-deal router may pitch the metro's contracted deal (engine.deal_routing).
    Returns the deal id marked, or None."""
    from engine import text_rules
    from core import opt_out
    now, phone, text = message.received_at, message.from_phone, message.text
    if not is_buyer and (len(by_property) == 1 or len(sellers) == 1):
        deal_id = (by_property or sellers)[0]["id"]
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            deal = doc["deals"].get(deal_id)
            if deal is None:
                return None
            ledger.apply_message(deal, who=phone, role="seller", text=text, message_id=message.event_id, now=now,
                                 thread={"channel": "sms", "sender": phone, "message_id": message.event_id})
            deal.setdefault("passes", {})[message.event_id] = now.isoformat()
            deal.update(sms_pass_at=now.isoformat(), last_said=text[:40])
            if not text_rules.bare_no(text) and deal.get("stage") not in {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"}:
                deal.update(stage="DEAD", priority=9, dead_reason="passed_this_deal", passed_this_deal_at=now.isoformat())
        if opt_out.real_not_interested(text) and not text_rules.bare_no(text):
            try:
                gateway.ledger.suppress(phone, reason="not_interested", source="polite_pass", now=gateway.clock())
            except Exception:                                      # noqa: BLE001 - the pass is recorded either way
                LOGGER.warning("SMS polite pass: suppression failed for ...%s", phone[-4:])
        return deal_id
    if not is_buyer:
        return None
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        live = {k: d for k, d in doc["deals"].items() if d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
                and (k in {x["deal"] for x in links if x["role"] == "buyer"} or phone in (d.get("buyers") or {}))}
        if not live:
            return None
        deal_id = max(live, key=lambda k: _latest_pitch(live[k], phone))
        row = live[deal_id].setdefault("buyers", {}).setdefault(phone, {"contact": phone})
        row.update(withdrawn=True, passed=True, pass_reason="passed_this_deal", passed_at=now.isoformat(), replied_at=now.isoformat())
        metro = live[deal_id].get("market") or live[deal_id].get("city") or ""
    try:
        from engine import deal_routing
        deal_routing.cross_pitch(phone, buyer or {}, metro, now, exclude=deal_id, reason="buyer_pass")
    except Exception as exc:                                       # noqa: BLE001 - routing never breaks the SMS desk
        LOGGER.info("cross-pitch after a pass failed (%s)", type(exc).__name__)
    return deal_id


def _handle(gateway, envelope, trace):
    message = InboundMessage(
        envelope["provider"], envelope["event_id"], envelope["message_id"], envelope["from_phone"],
        envelope["to_phone"], envelope["text"], datetime.fromisoformat(envelope["received_at"]),
        tuple(envelope.get("media_urls") or ()),
    )
    phone = message.from_phone
    if gateway.ledger.is_suppressed(phone) or classify_inbound_text(message.text) == "stop":
        return
    if gateway.clock() - message.received_at >= timedelta(hours=24):
        return
    path = gateway.config.state_dir / ".sms-threads" / (hashlib.sha256(phone.encode()).hexdigest()[:24] + ".lock")
    with desk_state.lock(path):
        if gateway.ledger.is_suppressed(phone):
            return
        if _echo(gateway, message):                                # v5.7: never answer our own number or our own words bounced back
            return
        from engine import text_rules
        if text_rules.is_reaction(message.text):                   # v7.2: a tapback is never a reply: no text, no alert, no mail
            LOGGER.info("SMS reaction from ...%s: no reply", phone[-4:])
            return
        if text_rules.is_non_re_spam(message.text):                # v8.0: unsolicited PPO / health / Medicare spam -> ignore & block silently
            LOGGER.info("SMS non-RE spam from ...%s: suppressed, no reply", phone[-4:])
            gateway.ledger.suppress(phone, reason="non_re_spam", source="spam_filter", now=gateway.clock())
            return
        if text_rules.REACTION.search(message.text):               # a reaction line plus their own words: answer the words only
            import dataclasses
            message = dataclasses.replace(message, text=text_rules.strip_reactions(message.text))
        from engine import sms_handoff
        if sms_handoff.ENABLED and (sms_handoff.halted(phone) or sms_handoff.trigger(message.text)):
            # v8.1.1: "transfer me to a human" / "are you AI" / "train your AI" halts every automated text to this number at once
            trace["mail"] = True                                   # later texts on a halted thread reach the operator as [SMS-REPLY]
            if not sms_handoff.halted(phone):
                why = sms_handoff.trigger(message.text)
                if sms_handoff.halt(phone, why, gateway.clock()):
                    held = _deals_for_phone(phone)
                    label = next((str(d.get("street") or "") for d in held if d.get("street")), "") or ("..." + phone[-4:])
                    desk_alerts.emit("HUMAN-HANDOFF", f"{label}: asked for a person",
                                     sms_handoff.alert_body(phone, message.text, held, why))
                    trace["mail"] = False                          # the [CEO-ACTION] alert already carries this text
            trace["why"] = "human handoff: automated texts to this number are halted; answer them yourself"
            return
        if ledger.binding_request(message.text):
            parties = [d for d in ledger.doc()["deals"].values() if phone == ledger.digits(d.get("agent_phone"))]
            if len(parties) == 1:
                ledger.record_human_action(parties[0]["id"], key_for(message), "APPROVE-CONTRACT", phone, gateway.clock())
            _contract_alert(message)
            return
        trace["mail"] = True                                       # v5.7: anything else reaches the operator as [SMS-REPLY]
        from engine import number_screen
        if number_screen.SCREEN and (screened := number_screen.check(gateway, phone, gateway.clock(), reply=True)):
            # v8.1.1: a number Telnyx can't text (landline / VoIP / toll-free) gets no SMS draft: answer it by e-mail
            trace["why"] = f"this number can't receive our texts ({screened}): answer by e-mail or phone"
            return
        history = gateway.ledger.history(phone, message.to_phone, through=message.received_at,
                                         outbound_through=gateway.clock())
        deals = ledger.doc()["deals"]
        with transport.db(gateway.config.state_dir) as con:
            links = [dict(row) for row in con.execute("SELECT deal,role FROM phone_entities WHERE phone=?", (phone,))]
        sellers = [d for key, d in deals.items() if key in {x["deal"] for x in links if x["role"] == "seller"}
                   or ledger.digits(d.get("agent_phone")) == phone]
        by_property = [d for d in sellers if str(d.get("street") or "").strip()
                       and str(d["street"]).casefold() in message.text.casefold()]
        if not by_property and len(sellers) > 1:
            with transport.db(gateway.config.state_dir) as con:
                recent = con.execute(
                    "SELECT id FROM desk_sms WHERE phone=? AND from_number=? AND at<=? "
                    "AND status IN ('sent','delivered','accepted','queued','sending') ORDER BY at DESC LIMIT 12",
                    (phone, message.to_phone, message.received_at.timestamp()),
                ).fetchall()
            by_key = {transport.pool_id(phone, d["id"]): d for d in sellers}
            for row in recent:
                if selected := by_key.get(row["id"].removesuffix("-bump")):
                    by_property = [selected]
                    break
        chosen = None
        buyer = next((row for row in brain.registry() if ledger.digits(row.get("phone")) == phone), None)
        is_buyer = buyer is not None or any(x["role"] == "buyer" for x in links)
        if (CONFIRM_ROUTES_BUYER and not is_buyer and not by_property and ledger.accepts_terms(message.text)
                and _anchor_deals(phone, message.to_phone, history, deals, {x["deal"] for x in links}, message.received_at)):
            # v8.2.2: "Confirmed" to our own note that asked for it is a buyer's answer, even when the registry / links miss the
            # number or it is also an agent's phone on another deal: never the seller branch, never "which property?"
            is_buyer = True
        if text_rules.polite_pass(message.text):                   # v8.1: a polite pass = PASSED_THIS_DEAL, zero reply, no alert
            passed = record_polite_pass(message, buyer, links, sellers, by_property, is_buyer, gateway)
            trace.update(mail=False, deal=passed or "", role="buyer" if is_buyer else "seller",
                         why="polite pass: PASSED_THIS_DEAL, no reply")
            return
        ours_last = next((str(r.get("body") or "") for r in reversed(history) if r.get("direction") == "out"), "")
        if text_rules.checkback_ack(message.text, ours_last):      # v8.2.5: "Sure that's no problem" to our check-back ask = no reply
            marked = record_checkback(phone, message.received_at)
            trace.update(mail=False, deal=marked or "", why=f"check-back acknowledged: no reply, follow-up in {CHECKBACK_DAYS} days")
            return
        if len(by_property) == 1 or len(sellers) == 1 and not is_buyer:
            selected = chosen = (by_property or sellers)[0]
            if selected.get("state") in transport.sourcing.SMS_BARRED_STATES:
                trace.update(deal=selected["id"], role="seller", why=f"{selected.get('state')} is a no-text state: answer by e-mail")
                return
            reply, facts = _seller(message, selected["id"], history)
            send_seller_net_alert(selected["id"])               # v5.6: outside the ledger lock
            deal_signals.send_pending(selected["id"])
        elif is_buyer or not sellers and (brain.has_buy_box(message.text) or re.search(
            r"\b(?:deals|investor)\b", message.text, re.I
        )):
            is_buyer = True
            reply, facts = _buyer(message, buyer or {}, {x["deal"] for x in links if x["role"] == "buyer"}, deals, history=history)
            try:                                                   # v8.1 item 3: "buying in Columbus" / "send everything" -> metro's contract
                from engine import deal_routing
                deal_routing.on_buyer_reply(phone, buyer or {}, message.text, deals.get((reply.deal_id if reply else "") or ""), message.received_at)
            except Exception as exc:                               # noqa: BLE001 - routing never breaks the SMS desk
                LOGGER.info("buyer routing failed (%s)", type(exc).__name__)
        elif sellers:
            reply, facts = Reply(("Which property is this about?", "Can you send me the street you're referring to?")), {}
        else:
            reply, facts = Reply(("Hey, Maharsh here. Which property or market are you asking about?",
                                  "Hi, this is Maharsh. What property or city are you reaching out about?")), {}
        trace.update(deal=(reply.deal_id if reply else "") or (chosen["id"] if chosen else ""),
                     role="buyer" if is_buyer else "seller")
        if reply is None:
            trace["why"] = "the desk decided not to answer by text (a call, a pass already sent, or a closed deal)"
            return
        key = key_for(message)
        if reply.deal_id and not is_buyer:
            if _ID.search(message.text):
                _human_action(reply.deal_id, key, "Photo ID requested", message, gateway.clock())
            written_out = offer_letter.written_offer_out(ledger.doc()["deals"].get(reply.deal_id, {}),
                                                         emails=offer_letter.EMAIL.findall(message.text), now=gateway.clock())
            if written_out and (offer_letter.FORMAL.search(offer_letter.own_words(message.text))
                                or offer_letter.WRITTEN.search(offer_letter.own_words(message.text))
                                or (reply.offer_email and reply.offer_price and reply.offer_price <= (written_out.get("price") or 0))):
                # v8.1b: the written offer is already in their inbox (ledger, desk letter or Gmail Sent): say so, never "it will follow"
                reply.options = (offer_letter.already_out_sms(written_out),)
                reply.emailed = True
                reply.offer_email = ""
                trace["written_offer_out"] = written_out.get("source", "")
            if reply.offer_email and reply.offer_price:
                ident = offer_letter.enqueue(reply.deal_id, reply.offer_email, reply.offer_price, gateway.clock())
                if ident and offer_letter.dispatch(reply.deal_id, ident, gateway.clock()) in {"sent", "already_sent"}:
                    reply.options = (f"I just emailed the non-binding ${reply.offer_price:,} cash offer to {reply.offer_email}. Please let me know what the seller thinks.",)
                    reply.emailed = True
            if offer_letter.FORMAL.search(offer_letter.own_words(message.text)) and not reply.emailed:   # v6.0 item 9: LOI path or the operator, never a fact question
                routed = offer_letter.route_written(ledger.doc()["deals"].get(reply.deal_id, {}), message.text, reply.offer_price, gateway.clock())
                if routed == "underwriting":                              # v6.2c-3 (b): comps-only underwriting started; say the offer follows
                    from engine import listing_media, written_offer
                    online = listing_media.listing_has_photos(ledger.doc()["deals"].get(reply.deal_id, {}), deals.get(reply.deal_id, {}))
                    reply.options = (written_offer.sms_body(photos_online=online),)
                elif ledger.BUYER_FIRST_HOLD not in reply.options:        # the buyer-first hold is not a fact question: it still goes
                    trace["why"] = "written offer requested: no letter went by itself, [APPROVE-CONTRACT] sent to the operator"
                    return
        context = deals.get(reply.deal_id, {})
        disclose = not is_buyer or photo_packer.confirmed(context, phone)
        context = ledger.doc()["deals"].get(reply.deal_id, context)
        full_deal = dict(context)
        allowed_fields = ("city", "market", "zip", "state", "stage", "ask", "beds", "baths", "sqft",
                          "street", "agent_email", "sms_walkthrough_slot", "sms_walkthrough_confirmed",
                          "rehab", "arv", "buyer_price", "underwriting", "mls_id", "mls_number")
        private = {"agent_email"} if disclose else {"street", "agent_email", "sms_walkthrough_slot"}
        safe_facts = {k: v for k, v in (context.get("facts") or {}).items()
                      if k in {"occupancy", "monthly_rent", "systems_condition", "media_rehab", "media_arv", "price_floor"}}
        context = {k: context[k] for k in allowed_fields if k in context and (not is_buyer or k not in private)}
        if not is_buyer and (written_out := offer_letter.written_offer_out(full_deal, now=gateway.clock())):
            # v8.1b: the drafts know the written offer already went (never "it will follow" / "none was sent")
            context["written_offer_sent"] = offer_letter.already_out_sms(written_out)
        if safe_facts:
            context["facts"] = safe_facts if is_buyer else (full_deal.get("facts") or {})
        body = gateway.ledger.sent_body(key) or gateway.ledger.sent_body(key + "-retry")
        if not body and getattr(reply, "packet_first", False) and reply.packet_email:
            _packet_first(gateway, message, reply, gateway.clock())
        if not body:
            body = _choose(reply, history, facts if disclose else {}, gateway.clock(), inbound=message.text,
                           deal=context, buyer=is_buyer, full_deal=full_deal, phone=phone if CONVERSATION_PRECHECK else "")
        if not body:
            trace["why"] = "every drafted answer was refused by the copy checks"
            return
        if is_buyer and reply.deal_id and (line := showing_line(ledger.doc()["deals"].get(reply.deal_id, {}), phone, message.text)):
            body = f"{body.rstrip()} {line}"                       # v8.2.2: how buyers get in (never the operator attending)
        if is_buyer and reply.deal_id:
            from engine import contract_blast
            body = contract_blast.scrub_buyer_deadline(body, ledger.doc()["deals"].get(reply.deal_id, {}), reply.deal_id)
            if not body.strip():
                trace["why"] = "the only drafted text named the inspection deadline (never in buyer copy): answer by hand"
                return
        from engine.sms_gateway import SMSDuplicate, SMSUnverifiedCopy
        try:
            status, provider_id = transport.send_reply(gateway, message, body, key=key, deal=full_deal)
        except SMSUnverifiedCopy as exc:                           # v8.3.0: an unverified draft is refused, never retried as a crash
            trace["why"] = f"the drafted text was refused by the copy checks ({str(exc)[:120]}); nothing sent"
            return
        except SMSDuplicate as exc:                                # v7.4: a refusal at the reservation point is an answer, never a crash
            if not CONVERSATION_PRECHECK:
                raise
            from engine import text_rules
            text_rules.sms_stuck(full_deal, message.text, [f"reservation refused the text: {exc}"], gateway.clock())
            trace["why"] = f"the text was refused at send time ({str(exc)[:80]}); [SMS-STUCK] sent to the operator"
            return
        trace.update(body=body if status in {"sent", "queued", "accepted", "delivered", "sending"} else "", why=f"send {status}")
        if status == "held_approval":                              # v8.2.14: approval-only texts
            trace.update(body=body, why=f"draft held for your approval (python -m engine.sms_approval --send {provider_id or ''}): "
                                       "nothing was sent")
            return
        if status != "sent" or not reply.deal_id:
            return
        if getattr(reply, "nudge", False):
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                b = doc["deals"].get(reply.deal_id, {}).setdefault("buyers", {}).setdefault(phone, {"contact": phone})
                b["confirm_nudge_at"] = gateway.clock().isoformat()
        if reply.terms or reply.counter:
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                current = doc["deals"][reply.deal_id]
                if reply.terms and SMS_TERMS in body:
                    b = current["buyers"][phone]
                    b.update(sms_terms_id=provider_id or key, sms_terms_from=message.to_phone)
                    # Bare confirmation must refer to a single live set of SMS terms on this number.
                    for d in doc["deals"].values():
                        other = d.get("buyers", {}).get(phone, {})
                        if d["id"] != current["id"] and other.get("sms_terms_from") == message.to_phone:
                            other.pop("sms_terms_id", None)
                if reply.counter and PRICE.search(body):
                    current.setdefault("sms_counters", {})[message.event_id] = reply.counter
        if not is_buyer and _CALL_REQUEST.search(message.text):
            _human_action(reply.deal_id, key, "Seller callback", message, gateway.clock())
        if reply.request_booking or reply.confirm_booking:
            _booking(gateway, message, reply)
        if reply.packet_email and not getattr(reply, "packet_first", False):
            try:                                                    # v8.2.2: a packet that can't go never drops the text
                _packet(gateway, message, reply.deal_id, str(reply.packet_email).lower())
            except Exception as exc:                                # noqa: BLE001
                LOGGER.warning("sms: packet e-mail failed (%s)", type(exc).__name__)
                try:
                    desk_alerts.emit("PACKET-NEEDED", str(reply.deal_id),
                                     f"The packet for a buyer (...{message.from_phone[-4:]}) on deal {reply.deal_id} could not be sent "
                                     f"({type(exc).__name__}). Send the photos and deal sheet by hand.")
                except Exception:                                   # noqa: BLE001
                    LOGGER.warning("sms: PACKET-NEEDED alert failed")
        if is_buyer:
            brain.handoff_contract(reply.deal_id, phone, gateway.clock())
