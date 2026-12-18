"""The reply-category policy table (v8.2.11, 2026-12-18; master directive, section 8).

Each inbound message falls into one of 22 categories. Each category says what a reply may state as fact, the evidence it needs, whether
an automatic answer is ever allowed, when it goes to the operator, what suppresses it, the next action and the most follow-ups it may get.
`categorize(text, ...)` is deterministic (no model) and reads a stop request first, so nothing a stop says can be read as anything else.
Financial and binding categories (price, funding, proof of funds, low offers, commissions, assignment, closing dates, title) always escalate:
the decision stays with the operator. Nothing here sends anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from core import opt_out as _opt_out


@dataclass(frozen=True)
class Policy:
    name: str
    allowed: str            # the factual response a reply may give
    evidence: str           # what must be on record before that response
    auto_ok: bool           # may an automatic reply ever answer it
    escalate: str           # when it goes to the operator
    suppress: str           # what stops any reply
    next_action: str
    max_followups: int      # unprompted follow-ups after our answer


_STOPPED = "the contact is on the stop list, hand-handled, withdrawn or operator-only"

POLICIES: dict[str, Policy] = {p.name: p for p in (
    Policy("stop_dnc", "nothing", "the message itself", False, "never (silent suppression)", "always", "suppress globally", 0),
    Policy("wrong_number", "one short apology, only by text", "the message itself", True, "never", _STOPPED, "suppress the number", 0),
    Policy("price_request", "the approved buyer price or 'my number isn't set yet'", "an approved buyer price in the property record",
           False, "always: price is the operator's", _STOPPED, "approval queue", 1),
    Policy("address_request", "the street only after 'Confirmed' and a signed seller contract", "non-circumvention confirmation on record",
           True, "when the contract is not signed", _STOPPED, "ask for 'Confirmed'", 1),
    Policy("photo_request", "the photo packet or the listing link", "photos on file or online", True, "when no photos are on file",
           _STOPPED, "send packet", 1),
    Policy("condition_question", "verified condition facts only", "a sourced, verified fact in the property record", True,
           "when the fact is not verified", _STOPPED, "answer or ask the agent once", 1),
    Policy("prior_damage", "verified disclosures only", "the seller's disclosure or an inspection report", False,
           "always: liability wording", _STOPPED, "approval queue", 1),
    Policy("rental_question", "verified rent and occupancy, HUD FMR as a public figure", "a sourced rent or lease on record", True,
           "when occupancy or rent is not verified", _STOPPED, "answer from the record", 1),
    Policy("walkthrough_scheduling", "the agent-confirmed window or lockbox access; never the operator attending", "an agent-confirmed slot",
           True, "when no slot is confirmed", _STOPPED, "offer the confirmed window", 2),
    Policy("funding_question", "nothing about our funds", "none", False, "always: financial", _STOPPED, "approval queue", 1),
    Policy("proof_of_funds", "proof of funds comes with the signed purchase agreement", "none", False, "always: financial", _STOPPED,
           "approval queue", 1),
    Policy("low_offer", "nothing", "none", False, "always: a price decision", _STOPPED, "approval queue", 0),
    Policy("objection", "a short factual answer from the record", "the fact the objection disputes", True,
           "when it disputes price, terms or legality", _STOPPED, "answer once", 1),
    Policy("jv_introduction", "nothing beyond 'send the buyer's written terms and proof of funds'", "none", False,
           "always: compensation", _STOPPED, "approval queue", 1),
    Policy("commission_request", "nothing", "none", False, "always: compensation", _STOPPED, "approval queue", 0),
    Policy("assignment_question", "nothing", "none", False, "always: binding terms", _STOPPED, "approval queue", 0),
    Policy("closing_date", "the closing cutoff on record", "the signed contract's closing date", False,
           "always: a binding date", _STOPPED, "approval queue", 1),
    Policy("seller_inquiry", "the price-free acquisition questions", "none", True, "when they name a number or terms", _STOPPED,
           "reply engine", 2),
    Policy("title_inquiry", "nothing", "none", False, "always: title and closing", _STOPPED, "approval queue", 0),
    Policy("passed_buyer", "nothing on this deal", "the pass itself", False, "never", "a pass on this deal", "mark passed, route to other deals", 0),
    Policy("ambiguous", "nothing automatic", "none", False, "always", _STOPPED, "approval queue", 0),
    Policy("previously_answered", "nothing new", "our earlier answer in the thread", False, "when they repeat with new facts", _STOPPED,
           "no reply", 0),
)}

FINANCIAL_OR_BINDING = frozenset({"price_request", "funding_question", "proof_of_funds", "low_offer", "jv_introduction",
                                  "commission_request", "assignment_question", "closing_date", "title_inquiry", "prior_damage"})

_RULES: tuple[tuple[str, re.Pattern], ...] = tuple((name, re.compile(rx, re.I)) for name, rx in (
    ("wrong_number", r"\bwrong (?:number|person)\b|\bwho is this\b|\bdon'?t know (?:you|who)\b"),
    ("passed_buyer", r"^\W*(?:i'?ll |we'?ll |going to |gonna )?pass\b|\bnot for (?:me|us)\b|\bno thank(?:s| you)\b"),
    ("commission_request", r"\bcommission\b|\bbuyer'?s? (?:agent )?fee\b|\bco-?broke\b|\b(?:my|a|our) fee\b"),
    ("jv_introduction", r"\bjoint venture\b|\bjv\b|\bintroduc(?:e|tion) (?:fee|arrangement)\b|\bfinder'?s fee\b|\bi have (?:a |\d+ )?buyers?\b"),
    ("proof_of_funds", r"\bproof of funds\b|\bpof\b|\bbank statement\b"),
    ("funding_question", r"\bhow (?:are|will) you (?:paying|funding|financ)|\bhard money\b|\b(?:cash|financ\w*) or\b|\blender\b"),
    ("assignment_question", r"\bassign(?:ment|able|ing)?\b|\bwholesal\w*\b|\bdouble close\b"),
    ("title_inquiry", r"\btitle (?:company|work|search|commitment)\b|\bescrow\b|\bclosing (?:docs|documents|statement)\b"),
    ("closing_date", r"\bclos(?:e|ing) (?:date|by|on)\b|\bwhen (?:can|do) (?:we|you) close\b"),
    ("low_offer", r"\b(?:i'?d|we'?d|i can|we can|i could|we could) (?:do|offer|pay|go)\s*\$?\d|\boffer(?:ing)?\s*\$?\d"),
    ("price_request", r"\bhow much\b|\bwhat'?s (?:the|your) (?:price|number|ask)\b|\basking\b|\bprice\b|\bbottom line\b"),
    ("address_request", r"\baddress\b|\bwhat street\b|\bexact location\b|\bwhere is (?:it|the (?:house|property))\b"),
    ("photo_request", r"\bphotos?\b|\bpictures?\b|\bpics?\b|\bvideo\b"),
    ("prior_damage", r"\b(?:fire|flood|water|foundation|mold|termite|storm) damage\b|\bdamaged?\b|\bleak(?:s|ed|ing)?\b"),
    ("walkthrough_scheduling", r"\bwalk ?through\b|\bshowing\b|\btour\b|\bsee (?:it|the (?:house|property))\b|\blockbox\b|\bsupra\b"),
    ("rental_question", r"\brent(?:ed|al|s)?\b|\btenants?\b|\blease\b|\boccupied\b|\bvacant\b|\bsection 8\b"),
    ("condition_question", r"\broof\b|\bhvac\b|\bfurnace\b|\bwater heater\b|\bcondition\b|\brehab\b|\brepairs?\b|\bbasement\b"),
    ("seller_inquiry", r"\b(?:my|our) (?:house|home|property)\b|\bwant to sell\b|\binterested in selling\b|\bstill available\b"),
    ("objection", r"\btoo (?:high|much|low|far)\b|\bnot worth\b|\boverpriced\b|\bscam\b|\bwhy (?:should|would)\b"),
))


def categorize(text: str, *, answered_before: bool = False, stopped: bool = False) -> str:
    """One category name. A stop request is read first, then the contact's own state, then the wording."""
    body = str(text or "").strip()
    if stopped or _is_stop(body):
        return "stop_dnc"
    if not body:
        return "ambiguous"
    for name, rx in _RULES:
        if rx.search(body):
            if answered_before and name not in FINANCIAL_OR_BINDING and name not in {"passed_buyer", "wrong_number"}:
                return "previously_answered"
            return name
    return "ambiguous"


def _is_stop(body: str) -> bool:
    try:
        cleaned = _opt_out.scrub(body)
    except Exception:  # noqa: BLE001 - a broken helper must not hide a stop
        cleaned = body
    return bool(re.search(r"^\s*(?:stop|unsubscribe|cancel|quit|end)\s*\W*$", cleaned, re.I)
                or re.search(r"\b(?:remove me|do not (?:contact|text|email)|don'?t (?:text|email|contact) me|"
                             r"stop (?:texting|emailing|contacting)|not interested|no more)\b", cleaned, re.I))


def may_auto_answer(category: str) -> bool:
    policy = POLICIES.get(category)
    return bool(policy and policy.auto_ok and category not in FINANCIAL_OR_BINDING)


def policy(category: str) -> Policy:
    return POLICIES.get(category) or POLICIES["ambiguous"]
