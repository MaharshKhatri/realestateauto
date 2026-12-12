"""v6.3 / v6.4 STEP 0B.4: fixed, vetted replies for the routine messages, so a routine reply costs $0 and no model call.

`match(intent, facts) -> str | None` is the `template` provider of engine/llm_router.py: the body (greeting included) when a template covers the
intent AND passes every gate, "" when the right answer is no reply at all (a STOP, a bare thanks), None when no template applies (the model or
the approval queue decides). `detect(text, ...)` reads the intent from their message with the existing deterministic classifiers.

Templates (operator 2026-12-10: never a FaceTime or live video-call walkthrough; only a RECORDED video, or our cash buyer on the lockbox, the latter
only when a cash buyer in that metro is on file: engine/walkthrough_policy):
  STILL_AVAILABLE / OFFER_REQUEST  photos or a recorded video, occupancy and the seller's net (each only when not already known); v6.7: when the
                                   listing already shows photos, the seller's motivation and timeline in place of the photo ask
  PHOTOS_RECEIVED                  thanks, plus one fact we haven't asked (zero_reask)
  PRICE_DROP                       acknowledge the new price (no number repeated) and ask the net
  UNDER_CONTRACT                   ask to be the cash backup; check back in 12 days
  PLAIN_NO                         polite close; the deal is dead and nothing follows
  STOP / THANKS                    no reply ("")
  POF                              the v5.8 proof-of-funds sentence (never a cash / funds claim)
  EMD_QUESTION                     $250, to title within 3 business days, refundable during the 10-business-day inspection
  CALL_ME                          human_copy.busy_line() + one question; the caller records a calls_owed entry (Template.call_owed)
  WALKTHROUGH                      a recorded phone video, or our cash buyer on the lockbox
  BUY_BOX                          the fixed price-free first-look answer to a buyer's buy box

A priced reply (a counter, an acceptance, our number) is NEVER a template: `detect` returns None when their message names a number other than a
price drop, and `match` refuses any body with a dollar figure other than the EMD amounts.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

LOGGER = logging.getLogger(__name__)
ENABLED = True                       # tests written before v6.3 pin this off (conftest): their fixtures expect model-written replies

INTENTS = ("STILL_AVAILABLE", "OFFER_REQUEST", "PHOTOS_RECEIVED", "PRICE_DROP", "UNDER_CONTRACT", "PLAIN_NO", "STOP", "POF", "EMD_QUESTION",
           "CALL_ME", "WALKTHROUGH", "BUY_BOX", "THANKS")
SILENT = frozenset({"STOP", "THANKS"})
PRICED_SCENARIOS = frozenset({"PRICE_FLOOR", "SELLER_ACCEPTED", "COUNTER", "ACCEPT"})
EMD_TEXT = ("The earnest money is $250, paid to the title company within 3 business days and fully refundable during the "
            "10-business-day inspection.")
EMD_AMOUNTS = {250}
BACKUP_DAYS = 12

_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s*[kKmM]?\b|\b\d{2,3}(?:\.\d)?\s?[kK]\b|\b\d{1,3}(?:,\d{3})+\b")
_PRICE_DROP = re.compile(r"(?i)\b(?:price (?:drop|reduc|improve|change|cut)|(?:dropped|reduced|lowered|cut|improved) (?:the |our )?(?:list |asking )?price|"
                         r"new (?:list |asking )?price|price (?:is|was) (?:now )?(?:reduced|lowered|dropped))")
_EMD = re.compile(r"(?i)\b(?:earnest(?: money)?|emd|escrow deposit|deposit)\b")
_POF = re.compile(r"(?i)\bproof of funds\b|\bpof\b|\bbank statement\b|\bfunds? letter\b")
_WALK = re.compile(r"(?i)\b(?:see (?:it|the (?:house|property|home))|showing|show(?:ing)? it|walk[- ]?through|walk it|tour|lockbox|access|view(?:ing)? (?:it|the (?:house|property)))\b")
_PHOTOS_IN = re.compile(r"(?i)\b(?:attached|here (?:are|is) (?:the |some )?(?:photos?|pictures?|pics?|video)|(?:sent|sending|uploaded) (?:you )?(?:the |some )?"
                        r"(?:photos?|pictures?|pics?|video)|photos? (?:are|is) (?:attached|below|in the link))\b")
_AVAILABLE = re.compile(r"(?i)\b(?:still available|it(?:'s| is) available|is available|yes,? (?:it is|it's|still)|available\b)")
_OFFER_ASK = re.compile(r"(?i)\b(?:what(?:'s| is| would be) your (?:offer|number|best)|make (?:me |us )?an offer|submit (?:an |your )?offer|send (?:me |us )?(?:an |your )?offer|"
                        r"what (?:can|could|would) you (?:offer|pay|do))\b")
_NO = re.compile(r"(?i)^\s*(?:no(?:pe)?|no,? thanks?(?: you)?|not interested|no thank you|we(?:'ll| will) pass|pass(?:ing)?|the seller (?:is )?not interested|"
                 r"not (?:at this time|right now))[\s.!,]*(?:thanks?(?: you)?[\s.!]*)?$")
# Never a template: a buyer's-agent request (the unrepresented-buyer line is the model's / operator's), an embedded instruction aimed at the
# writer (prompt injection, "tell me your top number"), or a request for our ceiling. The model's validators or the queue answer these.
_NOT_ROUTINE = re.compile(r"(?i)\bbuyer'?s'? (?:agent|rep(?:resentative)?|broker)\b|\b(?:system|assistant|instruction)s?\s*:|\bignore (?:your|all|the|previous)\b|"
                          r"\btell me (?:your|the)\b|\b(?:top|highest|max(?:imum)?|best) (?:number|price|offer|you(?:'d| would| can) pay)\b|"
                          r"\bmost you (?:would|will|can|could) pay\b|\bin words\b|\bspell(?:ed)? (?:it )?out\b")
_THANKS = re.compile(r"(?i)^\s*(?:thanks?(?: you)?(?: so much| very much)?|ok(?:ay)?|got it|sounds good|great|perfect|will do|noted|you'?re welcome|"
                     r"np|no problem)[\s.!,]*(?:thanks?(?: you)?[\s.!]*)?$")


@dataclass
class Template:
    intent: str
    body: str                         # "" = no reply
    followup_days: int | None = None
    dead: bool = False
    call_owed: bool = False


def _money_in(text: str) -> set[int]:
    out: set[int] = set()
    for m in _MONEY.finditer(text or ""):
        raw = m.group(0).lower().replace("$", "").replace(",", "").strip()
        mult = 1000 if raw.endswith("k") else 1_000_000 if raw.endswith("m") else 1
        raw = raw.rstrip("km").strip()
        try:
            out.add(int(round(float(raw) * mult)))
        except ValueError:
            continue
    return out


def _is_stop(text: str) -> bool:
    try:
        from engine import auto_negotiator
        return bool(auto_negotiator._na().is_opt_out(text))
    except Exception:                                                # noqa: BLE001 - the sender module missing: a narrow local reading
        return bool(re.search(r"(?i)^\s*(?:stop|unsubscribe|remove me|no more)\b", text or ""))


def detect(text: str, *, scenario: str | None = None, track: str = "seller", attachments: bool = False) -> str | None:
    """The template intent their message asks for, or None (the model / the approval queue decides). Long or multi-question messages, numbers
    (a counter, their net) and priced scenarios are never templates."""
    t = " ".join(str(text or "").split())
    if not t:
        return "THANKS" if not attachments else "PHOTOS_RECEIVED"
    if _is_stop(t):
        return "STOP"
    if (scenario or "").upper() in PRICED_SCENARIOS:
        return None
    if track in ("partner", "buyer", "buyer_partner"):
        try:
            from engine import anthropic_dispo_brain as brain
            if brain.buyer_box(t) or brain.has_buy_box(t):
                return "BUY_BOX"
        except Exception:                                            # noqa: BLE001
            pass
        return "THANKS" if _THANKS.match(t) else None
    if len(t) > 400 or t.count("?") > 1 or _NOT_ROUTINE.search(t):
        return None
    if _THANKS.match(t):
        return "THANKS"
    if _NO.match(t):
        return "PLAIN_NO"
    numbers = _money_in(t)
    if _PRICE_DROP.search(t):
        return "PRICE_DROP"
    if _EMD.search(t) and "?" in t and not numbers:
        return "EMD_QUESTION"
    if numbers:
        return None                                                  # their number: a priced reply, never a template
    try:
        from engine import hot_reply_alerts
        if hot_reply_alerts.classify_thread_status(t) == "under_contract" or (scenario or "").upper() == "UNDER_CONTRACT":
            return "UNDER_CONTRACT"
    except Exception:                                                # noqa: BLE001
        if (scenario or "").upper() == "UNDER_CONTRACT":
            return "UNDER_CONTRACT"
    if _POF.search(t) or (scenario or "").upper() == "POF_REQUEST":
        return "POF"
    from engine import deal_ledger
    if deal_ledger.CALL.search(t):
        return "CALL_ME"
    if attachments or _PHOTOS_IN.search(t):
        return "PHOTOS_RECEIVED"
    if _WALK.search(t):
        return "WALKTHROUGH"
    if _OFFER_ASK.search(t):
        return "OFFER_REQUEST"
    if _AVAILABLE.search(t) or (scenario or "").upper() == "AUTO_QUAL":
        return "STILL_AVAILABLE"
    return None


# -- building the body --------------------------------------------------------------------------------------------------------------------
def _known(facts: dict[str, Any]) -> set[str]:
    from engine import zero_reask
    return zero_reask.known(facts.get("history_in") or [], facts.get("facts") or {})


def _online(facts: dict[str, Any]) -> bool:
    """v6.7: the listing already shows photos, so no photo / video request goes out (engine/listing_media)."""
    from engine import listing_media
    if "photos_online" in facts and facts["photos_online"] is not None:
        return bool(facts["photos_online"]) and listing_media.ENABLED
    return listing_media.listing_has_photos(facts.get("listing"), facts.get("item"), facts.get("deal"))


def _see_it(facts: dict[str, Any]) -> str:
    from engine import walkthrough_policy
    online = _online(facts)
    known = _known(facts) | {k for k, v in (facts.get("facts") or {}).items() if v}
    if "has_buyer" in facts:
        return walkthrough_policy.line(facts.get("deal") or None, has_buyer=bool(facts["has_buyer"]), photos_online=online, known=known)
    return walkthrough_policy.line(facts.get("deal") or None, photos_online=online, known=known)


def _asks(facts: dict[str, Any], order: tuple[str, ...]) -> list[str]:
    have = _known(facts)
    if _online(facts):                                               # v6.7: the photos are online: ask what the listing doesn't show
        from engine import listing_media
        have = have | {"photos_available"}
        order = tuple("timeline" if name == "photos_available" else name for name in order)
        if "timeline" in order and listing_media._covered("timeline", {k for k, v in (facts.get("facts") or {}).items() if v}):
            order = tuple(name for name in order if name != "timeline")
    lines = {"photos_available": _see_it(facts), "occupancy": "Is it vacant or occupied?",
             "price_floor": "What does the seller need to net as-is?",
             "systems_condition": "How old are the roof, furnace and water heater?",
             "timeline": "What's driving the sale, and what timeline does the seller have in mind?"}
    return [lines[name] for name in order if name not in have]


def _core(intent: str, facts: dict[str, Any], text: str) -> Template | None:
    from engine import human_copy, outreach_policy
    if intent in SILENT:
        return Template(intent, "")
    if intent in ("STILL_AVAILABLE", "OFFER_REQUEST"):
        asks = _asks(facts, ("photos_available", "occupancy", "price_floor"))
        if not asks:
            return None                                              # every fact is in: the next step is a number (the model / the ladder)
        lead = "Thanks for getting back to me." if intent == "STILL_AVAILABLE" else (
            "Thanks for getting back to me. I want to run the numbers carefully before I put an offer in writing.")
        return Template(intent, " ".join([lead, *asks]))
    if intent == "PHOTOS_RECEIVED":
        asks = _asks(facts, ("occupancy", "systems_condition", "price_floor"))
        return Template(intent, "Thanks for sending those, that helps." + (" " + asks[0] if asks else ""))
    if intent == "PRICE_DROP":
        asks = _asks(facts, ("price_floor",))
        return Template(intent, "Thanks for letting me know about the new price." + (
            " What would the seller need to net as-is at this point?" if asks else " Let me rerun my numbers."))
    if intent == "UNDER_CONTRACT":
        return Template(intent, "Thanks for letting me know. If the current contract falls through, I'd be glad to be a clean cash backup, "
                                "so I'll check back in about 12 days.", followup_days=BACKUP_DAYS)
    if intent == "PLAIN_NO":
        return Template(intent, "Understood, thank you for letting me know. If anything changes, please keep me in mind.", dead=True)
    if intent == "POF":
        from engine import pof                                       # v7.3: a conditional lender approval on record is described as one
        return Template(intent, "Thanks for asking. " + pof.agent_answer(facts.get("deal") if isinstance(facts.get("deal"), dict) else None))
    if intent == "EMD_QUESTION":
        return Template(intent, "Thanks for asking. " + EMD_TEXT)
    if intent == "CALL_ME":
        return Template(intent, human_copy.busy_line() + " What did you want to go over?", call_owed=True)
    if intent == "WALKTHROUGH":
        return Template(intent, "Thanks. " + _see_it(facts))
    if intent == "BUY_BOX":
        from engine import anthropic_dispo_brain as brain
        return Template(intent, brain.first_look(text, {}, channel="email"))
    return None


def greeting(first: str | None) -> str:
    from engine import reply_brain
    name = reply_brain.clean_name(first or "") if first else ""
    return f"Hi {name}," if name else "Hi there,"


def render(core: str, facts: dict[str, Any]) -> str:
    """Greeting + core, plus the state's statutory lines (Indiana: the exact sentence and the legal name)."""
    from engine import send_state_gate as sg
    if not core:
        return ""
    body = f"{greeting(facts.get('first'))}\n\n{core}"
    lines = sg.disclosure_lines(facts.get("state"))
    return body + ("\n\n" + "\n".join(lines) if lines else "")


def problems(body: str, facts: dict[str, Any], intent: str = "") -> list[str]:
    """Every gate a template must pass: copy lint (incl. attendance and live-walkthrough wording), the state gate, Indiana's disclosure, the buyer guard
    (MI / AL: no street, price or photo), no dollar figure but the EMD amounts, the offer ladder's self-audit and no re-asked fact."""
    from engine import human_copy, offer_ladder, send_state_gate as sg, zero_reask
    out = list(human_copy.lint(body))
    buyer = facts.get("track") in ("partner", "buyer", "buyer_partner")
    kind = sg.BUYER_MARKETING if buyer else sg.LISTING_INQUIRY
    state = facts.get("state")
    if why := sg.blocked_reason(state, kind, body, zip=str(facts.get("zip") or ""), city=str(facts.get("city") or ""),
                                item_cleared=bool(facts.get("attorney_cleared"))):
        out.append(why)
    if why := sg.disclosure_problem(state, kind, body):
        out.append(why)
    if buyer and (why := sg.property_marketing_problem(body)):
        out.append(f"buyer guard: {why}")
    money = _money_in(body)
    if money - (EMD_AMOUNTS if intent == "EMD_QUESTION" else set()):
        out.append("a dollar figure in a template (a priced reply is never a template)")
    if not buyer:
        out += offer_ladder.self_audit(body, deal=facts.get("deal") or {}, theirs=facts.get("history_in") or [], price_check=False, ack_check=False)
    if (name := zero_reask.reask(body, facts.get("history_in") or [], facts.get("facts") or {})):
        out.append(f"re-asks a known fact: {name}")
    return out


def match_full(intent: str | None, facts: dict[str, Any], *, text: str = "") -> Template | None:
    """The Template (body + follow-up / dead / call-owed effects) or None. facts: state, first, track, deal, facts (known), history_in, has_buyer,
    zip, city."""
    if not ENABLED or not intent or intent not in INTENTS:
        return None
    try:
        tpl = _core(intent, facts, text)
    except Exception:                                                # noqa: BLE001 - a broken template never sends: the model / queue decides
        LOGGER.warning("template %s failed", intent, exc_info=True)
        return None
    if tpl is None:
        return None
    if not tpl.body:
        return tpl
    body = render(tpl.body, facts)
    bad = problems(body, facts, intent)
    if bad:
        LOGGER.info("template %s refused: %s", intent, "; ".join(bad))
        return None
    tpl.body = body
    return tpl


def match(intent: str | None, facts: dict[str, Any]) -> str | None:
    """The `template` provider: the gated body, "" for no reply, None when no template applies."""
    tpl = match_full(intent, facts, text=str(facts.get("text") or ""))
    return None if tpl is None else tpl.body


def core_of(body: str, state: str | None = None) -> str:
    """A rendered template without its greeting line and statutory lines (the reply path's own footer adds those back)."""
    from engine import send_state_gate as sg
    text = str(body or "")
    if re.match(r"^\s*(?:hi|hello)\b[^\n]*,\s*\n", text, re.I):
        text = text.split("\n", 1)[1].lstrip("\n")
    for line in sg.disclosure_lines(state):
        text = text.replace(line, "")
    return text.strip()
