"""Live agent-reply negotiator: paste what the listing agent (or seller) wrote back, get the math and the next line.

The operator pastes the reply into the deal card. We read it (amounts, intent, the things that change the price:
an oil tank, tenants, a certificate of occupancy, a bidding war, a proof-of-funds request), run the seller's number
against the lead's buyer-implied pricing (engine/quant_pricing.py: buyer_max, mao_walkaway, mao_target) and answer
with a traffic light and a three-sentence reply a person would send:

  GREEN   accept and lock it up (their number is at or under our walk-away: the fee is buyer_max minus their price)
  YELLOW  counter at buyer_max minus a $12,000 fee when that is within 8% of their number, and say why with the
          repair / tax / carry numbers
  RED     hold at the walk-away and come back in 14 days
  INFO    no price to give: they asked for proof of funds, the house went under contract, the agent opted out,
          or a gate (FRFPA floor, PASS / referral verdicts) says no number yet

Every reply that states a price carries the Offer Summary block (unrepresented buyer, investor / may-assign
disclosure, postal address, opt-out) and passes engine.human_copy.lint. Nothing here promises to stop or postpone a
foreclosure, implies paying the agent, or claims we are cash buyers when we assign. record() writes one
"AGENT_REPLIED" interaction, the counter on the lead, the stage (NEGOTIATING once a number is on the table) and the
follow-up date the verdict calls for; analyze() never writes.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core import states as cs
from core.config import settings
from core.states import property_state
from db.models import Contact, Interaction, Lead, LeadStage
from engine import agent_outreach as ao
from engine import human_copy as hc
from engine import quant_pricing as qp
from engine.scripts import lead_facts

REPLY_OUTCOME = ao.REPLY_OUTCOME
NO_PRICE_VERDICTS = {"PASS", "FRFPA_BLOCKED", "EQUITY_RESCUE_REFERRAL", "SHORT_SALE_ONLY"}
INTENTS = ("COUNTER", "ACCEPT", "REJECT", "AVAILABLE", "UNDER_CONTRACT", "POF_REQUEST", "HIGHEST_AND_BEST", "OIL_TANK",
           "TENANTS", "CO", "SHORT_SALE", "ESTATE", "OPT_OUT", "QUESTION",
           # what an agent adds to "it's available" (2026-11-02 live replies); Touch 2 answers each in its first line
           "ASKS_ROLE", "ASKS_SHOWING", "CALL_ME", "BACKUP", "EXPIRED",
           # "Price is firm. but might have some other things for you" (2026-11-11, 58 W Example St): a source of more houses
           "OTHER_LISTINGS",
           # "Also client not interested in assignment of contract" (2026-11-14, 27 Demo Ave): the seller won't sell
           # to an assignable buyer; the deal is human-only from here (engine/deal_locks.py)
           "NO_ASSIGNMENT",
           # "Not interested ... wish you the best in your home search" / "call other agents with nonsense" (2026-11-17):
           # no reply, the lead is dead and human-only (it wins over every other intent)
           "HARD_PASS",
           # 2026-11-18: "so I could be your buyer's agent" (3.3d), "how much is the deposit / what name and address?"
           # (3.4d), and a terminal courtesy ("Please check back", "keep in touch"; 3.5): no e-mail, a timer only
           "OFFERS_REP", "DEPOSIT_Q", "COURTESY_CLOSE")
TOUCH2_FLAGS = ("ASKS_ROLE", "ASKS_SHOWING", "CALL_ME", "BACKUP")

# -- amounts ------------------------------------------------------------------------------------------
_PHONE = re.compile(r"\(?\b\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")
# A signature's "License #: 0897105" / "Lic# 1234567" / "MLS # 3901234" / "NMLS 12345" is an ID, not a price
# (2026-11-03: a Redfin agent's license number was read as an $897K counter on 8 Dummy Ave).
_ID_NUMBER = re.compile(r"\b(?:licen[cs]e|lic|mls|nmls|id|ref(?:erence)?|listing|file|account|acct|order|case|docket)"
                        r"\.?\s*(?:no\.?|number|num|#)?\s*[#:]?\s*[A-Z]{0,3}\d[\d-]{3,}", re.I)
_MONEY = re.compile(r"(?<![\w.])(\$)?\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k\b|m\b|mm\b|thousand\b|million\b)?", re.I)
_BAND = re.compile(r"\b(?:(low|lower|mid|middle|high|upper)[\s-]*)?(\d)(\d{2})\s?'?s\b", re.I)
_UNIT_AFTER = re.compile(r"^\s*(sq\.?\s?ft|square|sqft|/\s?mo\b|a month|per month|monthly|%|percent|days?\b|business day|"
                         r"bedroom|bath|\bbr\b|\bba\b|years?\b|acres?\b|units?\b|families|family)", re.I)
# "the superintendent who lives in the basement pays $450 per\nmonth" (2026-11-16, 9 N Example Ave): a tenant paying rent
_RENT_CONTEXT = re.compile(r"(?i)\b(?:tenants?|superintendent|super|unit\s*\d*|apartment|apt|studio|basement|lease|"
                           r"rents?|rental income)\b[^$]{0,40}\b(?:pays?|paying|at|is|of|:|-)\s*$")
_LABEL_BEFORE = re.compile(r"(tax(es)?|rent|hoa|deposit|emd|earnest|commission|fee|mortgage|balance|owed|payoff|"
                           r"lien|arrears|repairs?|rehab|estimate)\W{0,6}(?:(?:is|are|of|was|were|runs?|about|around|"
                           r"approx\.?|roughly)\W{0,6})?$", re.I)
# "I don't agree with the amount you believe the property will be worth once you've fixed it up. I believe it would be
# more like $645,000 give or take vs $670,000" (2026-11-09, 63 Fixture Ave): a value opinion (theirs vs our ARV), not the
# seller's number. An amount whose sentence, or the one before it, talks about value / fixed-up worth / comps, with no
# ask word right before it, is skipped.
_VALUE_CUE = re.compile(r"\b(?:worth|valued?|values?|arv|after[- ]repair|fixed[- ]up|fix(?:ed)? it up|once (?:it'?s|you'?ve)\s+"
                        r"(?:fixed|renovated|rehabbed|done)|renovated value|resale|resell|re-sell|comps?|comparables?|"
                        r"appraise[ds]?|appraisal)\b", re.I)
_SELLER_WORDS = re.compile(r"\b(?:sellers?|owners?|they|he|she|negotiat\w*|willing|accept\w*|take|lower|less|below|"
                           r"under|go|net|needs?|wants?)\b", re.I)
_ASK_WORDS = re.compile(r"(wants?|needs?|is at|would take|will take|would accept|'d take|take less than|counter(ed|offer)?|"
                        r"came back|come back|looking for|looking at|won't go|will not go|not go below|lowest|bottom line|"
                        r"minimum|firm at|has to be|needs to be|no less than|at least|asking|is firm|their number|"
                        r"the number is|can do|could do|would do|would sell|will sell|sell for|let it go for|"
                        # "We are at 470.00" (the price they're under contract at), "sitting at", "accepted at"
                        r"are at|we'?re at|sitting at|(?:contract|accepted|deal|offers?) (?:at|for))", re.I)
# "Prob 550" / "around 480" / "maybe 425" in answer to "what would the seller need to net?" (2026-11-04: Juliet's
# "Prob 550" on a $575K ask was dropped as $550): thousands, but a guess, so never "stated plainly".
_HEDGE_BEFORE = re.compile(r"(?:^|\s)(prob(?:ably)?|maybe|around|about|roughly|approx(?:imately)?|likely|ballpark|~)\s*$",
                           re.I)
_NEG = re.compile(r"\b(not|no|isn't|aren't|haven't|hasn't|never|nope|without|nor)\b", re.I)
# "The asking price is $549k" / "The listing price is 525,000" / "asking is 395, make an offer" (2026-11-06, three
# agents): the list price quoted back, not the seller's number. "Asking is 395 firm" still counts.
_LIST_BEFORE = re.compile(r"(?:\b(?:list(?:ing)?|asking|sale|sales)(?:\s+price)?|\bthe price|\bprice)\s*(?:is|was|of|=|:)?"
                          r"\s*(?:now|currently|still|at)?\s*$|\blisted(?:\s+on\s+(?:the\s+)?[\w .-]{1,30}?)?\s+(?:at|for)\s*$|\bpriced\s+at\s*$", re.I)
# "We dropped the price to $590k" (2026-11-16, 1481 Endicott Terr): the new list price, never their number (Rule 3).
_PRICE_DROP_BEFORE = re.compile(r"\b(?:dropped|reduced|lowered|cut|brought|adjusted|dropping|reducing|lowering)\s+"
                                r"(?:the\s+|our\s+)?(?:asking\s+|list(?:ing)?\s+|sale\s+)?(?:price\s+)?(?:down\s+)?to\s*$"
                                r"|\b(?:price|asking)\s+(?:was|has been|is now|now)\s+(?:dropped|reduced|lowered|cut)\s+to\s*$"
                                r"|\bnew\s+(?:asking\s+|list(?:ing)?\s+)?price(?:\s+is)?\s*(?:now\s*)?:?\s*$", re.I)
_FIRM_AFTER = re.compile(r"^\W{0,3}(?:and\s+)?(?:firm|net|bottom|no less|not a penny)", re.I)
# "Full price" / "they want asking": their number is the list price (2026-11-05: Edison on 114 Example Ave answered
# "what would the seller need to net?" with "Full price", read as a question). Not after "below" / "under" / "less than"
# / "not" (those offer room under the ask) and never a question ("what's the asking price?").
# "They would want at least asking $375,000" (2026-11-07, 8 Specimen Dr): "at least" / "nothing less than" before the ask is
# their number too, and a bare "asking" is the asking price.
_ASK_WORD = r"(?:the\s+)?(?:full\s+)?(?:asking(?:\s+price)?|list(?:ing)?\s+price)\b"
_FULL_PRICE = re.compile(r"(?<!below )(?<!under )(?<!than )(?<!not )\bfull (?:price|ask(?:ing)?(?: price)?)\b"
                         r"|\b(?:wants?|needs?|looking for|expects?|holding (?:at|for)|firm (?:at|on)|accepts?|take)\s+"
                         r"(?:at\s+least\s+|nothing\s+(?:less|below|under)(?:\s+than)?\s+|no\s+less\s+than\s+)?" + _ASK_WORD +
                         r"|\b(?:at\s+least|nothing\s+(?:less|below|under)(?:\s+than)?|no\s+less\s+than)\s+" + _ASK_WORD, re.I)


def full_price_asked(text: str) -> bool:
    t = text or ""
    return bool(_FULL_PRICE.search(t)) and not re.search(r"\bwhat(?:'s| is)? the (?:asking|list) price\b", t, re.I)


# "It is near asking price" (2026-11-07, 5 Demo Rd, the answer to "what would the seller need to net?"): their number is
# about the ask. Approximate, so never "stated plainly" (no priced answer goes out by itself on it). Not "nowhere near" /
# "not near" / "not close to" (those say the offers are far under the ask) and never a question.
_NEAR_ASK = re.compile(r"(?<!nowhere )(?<!not )(?<!isn't )\b(?:near|close to|around|about|approximately|approx\.?|right at|"
                       r"at or near|somewhere near|pretty close to|very close to|just under|a little under|slightly under)"
                       r"\s+(?:the\s+)?(?:full\s+)?(?:asking|list(?:ing)?|full)(?:\s+price)?\b", re.I)


def near_ask_asked(text: str) -> bool:
    t = text or ""
    if not _NEAR_ASK.search(t):
        return False
    m = _NEAR_ASK.search(t)
    sentence = re.split(r"[.!\n]", t[m.start():], maxsplit=1)[0]
    return "?" not in sentence


_ASKS_MAX = re.compile(r"what(?:'s| is|s)? (?:your|ur|the) (?:max(?:imum)?|best|highest|top|ceiling)\b|how high (?:can|could|will|would) "
                       r"you go|best you can do", re.I)

# "I did pass on your offer. Prior to responding my client requests proof of funds." (2026-11-12, 27 Demo Ave): the
# agent forwarded the offer; the bare "pass" read it as a no and the desk sent "my ceiling is $X" instead of the proof-of-
# funds answer. "pass ... along", "pass it on to", or an agent's "I did / have / just pass(ed) on" next to the client or
# seller responding / requesting is forwarding; "the seller will pass", "we'll pass on this one" stay a no.
_PASSED_ALONG = re.compile(r"\bpass(?:ed)?\s+(?:it\s+|this\s+|that\s+|(?:your|the|my)\s+offer\s+)?along\b|"
                           r"\bpass(?:ed)?\s+(?:it|this|that|(?:your|the)\s+offer)\s+on\s+to\b|"
                           r"\bpass(?:ed)?\s+on\s+(?:your|the)\s+offer\s+to\b", re.I)
_PASSED_ON_BY_AGENT = re.compile(r"\b(?:i|we)\s+(?:did|have|had|just|already)\s+pass(?:ed)?\s+on\b|"
                                 r"\b(?:i|we)'?ve\s+(?:already\s+|just\s+)?passed\s+on\b", re.I)
_CLIENT_NEXT = re.compile(r"\b(?:client|seller|owner|they|he|she)s?\b[^.!?\n]{0,40}\b(?:request|want|ask|need|respond|"
                          r"review|consider|get(?:ting)? back|look(?:ing)? at)|prior to respond", re.I)


def forwarded_offer(text: str) -> bool:
    """The agent says they passed the offer on to the seller (not "we pass")."""
    return bool(_PASSED_ALONG.search(text) or (_PASSED_ON_BY_AGENT.search(text) and _CLIENT_NEXT.search(text)))


# -- the hard pass (2026-11-17) -------------------------------------------------------------------------------------
# 27 Demo Ave: "Not interested. Thank you for your time and wish you the best in your home search. Also client not
# interested in assignment of contract." got the $515,000 ceiling e-mail and PDF again two minutes later; 9 N Example Ave:
# "Please call other agents with nonsense"; another: "Hi we went thru this already". A door closed in writing gets no
# reply at all: the lead goes DEAD and human-only (reply_negotiator.record -> deal_locks.mark_dead), and nothing
# automatic goes to that agent about that house again. It wins over every other intent ("not interested ... still
# available" is still a hard pass), never a question ("are you still interested?", "if you're not interested in X, ...").
_HARD_PASS_PHRASES = (
    re.compile(r"\b(?:wish(?:ing)?\s+you|best\s+of\s+luck|good\s+luck)\b[^.!?\n]{0,40}?\bsearch\b", re.I),
    re.compile(r"\bhome\s+search\b", re.I),
    re.compile(r"\b(?:call|contact|e-?mail|bother|try|pester)\s+(?:some\s+)?other\s+agents?\b", re.I),
    re.compile(r"\bnonsense\b", re.I),
    re.compile(r"\b(?:we|i)\s+(?:already\s+)?went\s+(?:thru|through)\s+(?:this|that|it)\b|"
               r"\b(?:we|i)(?:'ve|\s+have)\s+(?:already\s+)?(?:gone|been)\s+(?:thru|through)\s+(?:this|that|it)\b", re.I),
    re.compile(r"\b(?:stop|quit)\s+wasting\s+(?:my|our)\s+time\b|\bwaste\s+of\s+(?:my|our)\s+time\b", re.I),
)
# the subset that tells us to go away altogether: the agent's address is held too, on every lead
_HARD_PASS_ABUSIVE = re.compile(r"\bnonsense\b|\bother\s+agents?\b|\bwast(?:e|ing)\s+(?:of\s+)?(?:my|our)\s+time\b", re.I)
_NOT_INTERESTED = re.compile(r"\bnot\s+(?:at\s+all\s+)?interested\b", re.I)
# what may follow "not interested" in the same sentence and keep it a hard pass ("Not interested." / "not interested at
# this time, thanks"); anything else ("not interested, way too low", "... in assignment of contract", "... at that
# price") is the ordinary REJECT / NO_ASSIGNMENT reading
_NI_TAIL = re.compile(r"^\W*(?:(?:at\s+(?:this|the)\s+(?:time|moment)|right\s+now|anymore|any\s+longer|"
                      r"in\s+(?:selling\s+to\s+)?(?:an?\s+)?(?:investors?|wholesalers?|flippers?)|in\s+(?:your|this|that|the|an)\s+offer|"
                      r"in\s+(?:it|this|that))\W*)?(?:(?:thanks?|thank\s+you)\b[^.!?\n]*)?$", re.I)
_NI_CONDITION = re.compile(r"\b(?:if|unless|whether|in\s+case|are\s+you|aren'?t\s+you|you'?re|you\s+are)\b", re.I)


def _sentence(text: str, start: int, end: int) -> tuple[str, str, str]:
    """(the sentence before the match, after it, the character that ends the sentence)."""
    a = max(text.rfind(c, 0, start) for c in ".!?\n") + 1
    stops = [i for i in (text.find(c, end) for c in ".!?\n") if i >= 0]
    z = min(stops) if stops else len(text)
    return text[a:start], text[end:z], text[z] if z < len(text) else ""


def hard_pass_on() -> bool:
    return bool(_ncfg().get("hard_pass", True))


def hard_pass(text: str) -> bool:
    """The agent closed the door in writing (see _HARD_PASS_PHRASES). Never a question or a condition."""
    t = text or ""
    for rx in _HARD_PASS_PHRASES:
        for m in rx.finditer(t):
            if _sentence(t, m.start(), m.end())[2] != "?":
                return True
    for m in _NOT_INTERESTED.finditer(t):
        before, after, stop = _sentence(t, m.start(), m.end())
        if stop == "?" or _NI_CONDITION.search(before):
            continue
        if _NI_TAIL.match(after):
            return True
    return False


def hard_pass_abusive(text: str) -> bool:
    """A hard pass that tells us to go away altogether ("call other agents with nonsense"): their address is held too."""
    return hard_pass(text) and bool(_HARD_PASS_ABUSIVE.search(text or ""))


PHRASES: dict[str, list[str]] = {
    "NO_ASSIGNMENT": [r"not interested in (?:an |any |the )?assign", r"\bno assignments?\b",
                      r"(?:won'?t|will not|does not|doesn'?t|do not|don'?t) (?:accept|allow|do|want|take) (?:an |any )?assign",
                      r"assignments? (?:are |is )?not (?:allowed|accepted|permitted)", r"\bnon[- ]?assignable\b",
                      r"\bnot assignable\b"],
    "ACCEPT": [r"accept(s|ed)? (your|the|that) (offer|number|price)", r"we have a deal", r"let'?s do it", r"deal\b.*\bworks",
               r"send (over )?(the|a|your) (contract|paperwork|agreement|psa)", r"seller (has )?agreed", r"they'?ll take (it|that)",
               r"he'?ll take (it|that)", r"she'?ll take (it|that)", r"that works for (us|them|the seller|me)", r"works for the seller",
               r"you got a deal", r"we'?re good at", r"go ahead and (send|write) (it|the offer)",
               r"(?<!the )(?<!an )accepted\b(?! an)(?! offer)"],
    "OFFERS_REP": [r"\b(?:could|can|would|happy to|glad to|i'?ll|will)\s+(?:be|act as|represent)\s+(?:you|your)"
                   r"(?:\s+(?:as\s+)?(?:your\s+)?(?:buyer'?s?\s+)?(?:agent|realtor|rep))?",
                   r"\bbe your (?:buyer'?s?\s+)?(?:agent|realtor)\b", r"\brepresent you\b", r"\bdual agen"],
    "DEPOSIT_Q": [r"(?:how much|what(?:'s| is| would be)?)\s+(?:is\s+)?(?:the\s+|your\s+)?(?:deposit|escrow|emd|earnest)",
                  r"\bdeposit after\b", r"\bescrow should be\b", r"\bbuyer'?s?\s+(?:full\s+|legal\s+)?(?:name|address|info)",
                  r"\bwho (?:is|will be|would be) (?:the )?(?:buyer|purchaser)\b", r"\bname (?:and|&) address\b",
                  r"\bwhat name\b[^.?!]{0,30}\b(?:contract|offer)\b"],
    "REJECT": [r"not interested", r"no thanks", r"too low",
               # "He will not be accepting your offer." (2026-11-18, 88 Pond Test Rd: read as a question, it got a
               # beds / baths / sqft note after our written offer)
               r"(?:will not|won'?t|is not|isn'?t|not)\s+(?:be\s+)?accept(?:ing)?\s+(?:your|the|this|that)\s+offer",
               r"\bdeclin(?:e|ed|es|ing)\s+(?:your|the|this)\s+offer", r"\b(?:rejected|turned down)\s+(?:your|the)\s+offer", r"won'?t work", r"will not work", r"wouldn'?t work",
               # 2026-11-14 audit: four noes the reader missed ("no, this will not work", "He feel it is not offer he is
               # looking", "not looking for a sale to a flipper", "He would not go much below that")
               r"not (?:the |an? )?offer (?:he|she|they|the sellers?)(?:'?s| is| are| was)? ?looking",
               r"not looking for a sale to", r"not (?:a )?suitable (?:property )?for a flipper",
               r"would(?:n'?t| not) go (?:much |any )?(?:below|lower)",
               r"\bpass\b", r"insult", r"not even close",
               r"no way", r"declined", r"rejected", r"lowball", r"way off", r"not going to work", r"isn'?t going to work",
               r"nowhere near", r"never (?:going to |gonna |would |will )?happen", r"not happening", r"won'?t happen",
               r"no chance", r"not a chance", r"seller (?:won'?t|will not|would never|isn'?t going to) (?:go|take|accept|do)",
               # "No where close to what the seller needs. Best of luck" (Nov 4): a polite no, never a fresh fact-check
               r"no ?where close", r"(?:best|good) (?:of|if) luck|good luck",
               # "We had 2 offers over 5 so no." (Juliet, Nov 4, to our max): a closing "so no" / "that's a no"
               r"\bso,? no\s*(?:[.!]|$)", r"\bthat'?s a no\b",
               # "I anticipate it not being anyhting the seller would consider" (Nov 6, 73 Dummy Ave): a no
               r"\bnot\s+(?:being\s+)?any\w*\s+(?:the\s+|my\s+)?(?:sellers?|owners?|clients?)\s+(?:would|will)\s+"
               r"(?:ever\s+)?(?:consider|entertain|accept)",
               r"(?:wouldn'?t|won'?t|would\s+not|will\s+not)\s+(?:even\s+)?(?:consider|entertain)"],
    "AVAILABLE": [r"\A\W*(?:hello|hi|hey)?\b[^.!?\n]{0,30}?\b(yes|yep|yup|yeah|absolutely)\b(?![^.!?\n]*\b(but|however|under contract|"
                  r"attorney|pending|sold)\b)",          # "Yes it is." answers our "is it still available?"
                  r"still available", r"\b(it'?s|it is|yes,? it'?s|yes it is|yes,? still) available", r"\bavailable\b",
                  # typos: "It is still aviilable" (2026-11-06, 49 Mock Ct), "availble", "avaliable"
                  r"\b(?:still|is|it'?s) av(?!oid)[a-z]{2,6}ble\b",
                  r"still (on the market|active|listed|for sale)", r"no offers (yet|so far)", r"haven'?t (had|gotten|received) any offers",
                  # "currently back on the market. Last buyer fell thru" (2026-11-10, 64 Specimen St) with no contract word
                  r"\bback\s+on\s+(?:the\s+)?market\b", r"\bback\s+(?:to\s+)?active\b",
                  r"\b(?:buyer|deal|contract|offer)s? (?:fell|has fallen|fallen) (?:through|thru|apart)\b",
                  r"not (yet )?under contract", r"no accepted offer", r"what'?s your (offer|number|price)", r"how much",
                  # "I can't reach out to you if I don't know a number you're looking to come in at" (2026-11-10, 56 N Mock St)
                  r"\b(?:a|the|your) (?:number|price|offer) (?:you'?re|you are|you'?d be|you would be) "
                  r"(?:looking|willing|able|comfortable|thinking)\b",
                  r"what number", r"send (me )?(your|the|an) (offer|numbers?|details)", r"make an offer", r"submit (an|your) offer",
                  r"open to offers", r"bring (me |us )?an offer"],
    "UNDER_CONTRACT": [r"under contract", r"in attorney review", r"attorney review (now|already|period)", r"accepted an offer",
                       r"has an accepted offer", r"\bpending\b", r"already sold",
                       # "The ACCEPTED offer is ABOVE ASKING AND STARTS WITH A 7" (2026-11-17, 88 W Specimen Ave): another
                       # buyer's accepted offer, never our number accepted
                       r"\b(?:the|an) accepted offer\b",
                       # "it is sold as is" (2026-11-06, 28 Example Ave) is the condition, not a sale: the desk
                       # had answered "congratulations on getting it under contract"
                       # "Recent Sold 5 Comps" (2026-11-17, 21 N Dummy Ave) is comp data, not this house
                       r"(?<!being )(?<!\bbe )(?<!recent )(?<!recently )\bsold\b(?![\s-]+(?:in\s+)?(?:as[\s-]*is|where[\s-]*is|strictly as))"
                       r"(?!\s+(?:\d+\s+)?(?:comps?|comparables?|homes|houses|properties|duplexes)\b)", r"no longer available",
                       r"went under contract", r"off the market", r"\bclosed\b", r"in contract", r"contract signed",
                       # New York (2026-11-15, 91 Fixture Ave: "contracts went out"): an accepted offer whose contract the
                       # seller's attorney has sent for signing; "contracts signed" / "out for signature" the same
                       r"\bcontracts?\s+(?:went|are|is|have\s+gone|has\s+gone|were\s+sent|got\s+sent)\s+out\b",
                       r"\bout for (?:signature|signing)\b", r"\bcontracts?\s+(?:are\s+|were\s+)?signed\b",
                       # "We're actually in a Rental Lease or the people are gonna be buying them ... it's already been
                       # discussed and accepted" (2026-11-15, 75 Example Hwy): a lease / lease-purchase with someone else
                       r"\b(?:in|into|signed) a (?:rental )?lease\b", r"\b(?:gonna|going to|will) be buying (?:it|them|the (?:house|property))\b",
                       r"\b(?:already )?(?:been )?discussed and accepted\b",
                       # "we just arip'd it" (2026-11-06): ARIP = attorney review in progress
                       r"\barip(?:'?d|'?ed|ped)?\b", r"attorney review in progress",
                       # "Just started review" (Nov 6, 23 Demo Dr) answers our "or already in attorney review?"
                       r"\b(?:started|starting|began|begun|entered|went into|going into) (?:attorney )?review\b",
                       r"\b(?:it'?s|it is|house is|property is|now|currently|already) in review\b(?!\s+(?:of|with|by))",
                       # "Right now we have a signed offer ... so that we can complete attorney review" (2026-11-10,
                       # 90-92 Demo Ave)
                       r"\b(?:we|seller|sellers|owner|they) (?:have|has|got|accepted|received) a signed (?:offer|contract)\b",
                       r"\b(?:complete|finish|finishing|completing|get through|wrap up) (?:the )?attorney review\b"],
    "POF_REQUEST": [r"proof of funds", r"\bpof\b", r"bank statement", r"verif(y|ication of) (your )?funds", r"show (me |us )?(the )?funds",
                    r"funds letter", r"pre-?qual", r"pre-?approval", r"where('s| is) the money coming from", r"source of funds"],
    "HIGHEST_AND_BEST": [r"highest and best", r"best and final", r"multiple offers", r"other offers?", r"bidding war",
                         r"several offers", r"competing offer", r"another offer", r"a few offers", r"offers? on the table",
                         r"offer deadline"],
    "OIL_TANK": [r"oil tank", r"\bust\b", r"underground (storage )?tank", r"tank sweep", r"oil heat", r"heating oil",
                 r"tank (was|is|got) (removed|decommissioned|abandoned|filled)", r"buried tank"],
    "TENANTS": [r"\btenants?\b", r"tenant[- ]occupied", r"\brenters?\b", r"\blease\b", r"month[- ]to[- ]month", r"section 8",
                r"occupied by", r"\brented\b", r"rent roll", r"\bsubsidy\b"],
    "CO": [r"certificate of occupancy", r"\bc\.?\s?of\s?o\.?\b", r"\bcco\b", r"fire cert", r"smoke cert", r"smoke detector cert",
           r"(?-i:\bCO\b)(?! ?-? ?owner)", r"co inspection", r"continued certificate"],
    "SHORT_SALE": [r"short sale", r"bank approval", r"lender approval", r"\bunderwater\b", r"owes? more than", r"third[- ]party approval"],
    "ESTATE": [r"(?<!real )\bestate\b(?! (agent|broker|office|team|group|company|professional))", r"\bprobate\b", r"surrogate", r"executor", r"executrix", r"administrat(or|rix)", r"passed away",
               r"\bdeceased\b", r"\bheirs?\b", r"letters testamentary"],
    "OPT_OUT": [r"remove me", r"^\s*stop\b", r"^\W*(?:cancel|quit|stopall|revoke)\W*$", r"rather you (?:not|didn'?t) (?:e-?mail|contact|text)",
                r"(?:do not|don'?t) (?:e-?mail|text) (?:me|us)\b", r"please stop", r"\bno more\b", r"unsubscribe", r"do not contact", r"don'?t contact",
                r"take me off", r"don'?t e-?mail", r"stop e-?mailing", r"stop contacting", r"not interested in (any|other|more)"],
    "ASKS_ROLE": [r"are you (a |an )?(buyer|investor|realtor|agent|broker)", r"(buyer|investor) or (a |an )?(realtor|agent|broker)",
                  r"(realtor|agent|broker) or (a |an )?(buyer|investor)", r"do you have a (buyer|client)",
                  r"(looking to )?show it to (someone|a client|your client|a buyer)", r"who (do you|are you) represent",
                  r"are you (working with|representing) (a|the) buyer"],
    "ASKS_SHOWING": [r"(interested in|want to|like to|care to) (see|seeing|view|viewing|tour|touring) (it|the (house|home|property))",
                     r"schedule (a )?(showing|tour|walk-?through|viewing)", r"come (see|look at) it", r"want a showing",
                     r"when (can|would) you (like to )?(see|view|tour) it",
                     # "Are you interested in a tour?" (2026-11-06, 28 Example Avenue)
                     r"(interested in|want|like|care for) (a |taking a |to take a )?(tour|showing|viewing|walk-?through)\b"],
    "CALL_ME": [r"(please |pls |kindly )?(call|phone|ring) me", r"give me a (call|ring|buzz)", r"call (to|and) discuss",
                r"let'?s (talk|chat|speak)", r"(call|reach) me (at|on)", r"best to call", r"easier to (talk|call)"],
    "BACKUP": [r"(have|has|got) a contract,? but", r"not sure (it'?s|it is|if it'?s|if it is|it will|it'?ll) (going|go) through",
               r"(might|may|could) fall (through|apart)", r"back-?up offer", r"second position", r"in case (it|the deal) falls",
               # "Feel free to show for backup" (2026-11-06): under contract, backup offers welcome
               r"(show|showing|offers?|submit)( it)? (for|as) (a )?back-?up", r"\bas (a )?back-?up\b"],
    "EXPIRED": [r"listing (has )?expired", r"\bexpired\b", r"no longer (listed|on the market|with (me|us|our office))",
                r"(i|we) (no longer|don'?t) (have|represent) (it|the listing|that listing)", r"listing (was )?cancell?ed",
                # "The house was withdrawn" (Asher, Nov 5): pulled off the market, not sold (it was read as under
                # contract and got "congratulations")
                r"\bwithdr[ae]wn?\b", r"taken off the market", r"took it off the market"],
    "OTHER_LISTINGS": [r"\b(?:have|has|got|get) (?:some |a few |a couple(?: of)? |several |more |any )?other "
                       r"(?:things|listings?|propert(?:y|ies)|houses?|homes?|deals?|ones|options)\b",
                       r"\b(?:something|anything) (?:else )?(?:coming up )?for you\b", r"\bothers? for you\b",
                       r"\bkeep you in mind\b", r"\bpocket listings?\b",
                       r"\b(?:send|pass along|forward|shoot) you (?:others|other (?:listings?|propert(?:y|ies)|deals|ones)|"
                       r"anything (?:else|that comes))"],
    "QUESTION": [r"\?", r"who are you", r"are you (an |a )?(agent|realtor|broker|investor|wholesaler)", r"how (do|does) (this|that) work",
                 r"what('s| is) your (company|name)", r"tell me more"],
}
_COMPILED = {k: [re.compile(p, re.I) for p in v] for k, v in PHRASES.items()}
# "the escrow amount is too low" (2026-11-11, 14 Example Ave) is about the deposit, not our price: a terms point, never a no
_NOT_PRICE_LOW = re.compile(r"\b(?:escrow|deposit|earnest|emd|good[\s-]+faith|down\s+payment|binder)\b(?:(?!\b(?:price|offer|number|but)\b)[^.!?\n]){0,30}$", re.I)
# "not enough to get the property sold" / "trying to get it sold": the word sold as a goal, never a sale
_GOAL_SOLD = re.compile(r"\b(?:get|getting|got|have|having|want|need)\s+(?:it|this|that|the\s+(?:property|house|home|place))\s+$",
                        re.I)
_AVAIL_NOT_HOUSE = re.compile(r"\b(?:credits?|repairs?|concessions?|funds?|financing|parking|incentives?|rebates?|"
                              r"discounts?|warrant(?:y|ies)|inspections?|appointments?|times?|slots?)\b[^.!?\n]{0,25}$",
                              re.I)
_HYPOTHETICAL = re.compile(r"\b(?:ability to|able to|willing to|afford to|want(?:s)? to|to take|to pull|to keep|to go|"
                           r"before (?:going|we go|she goes|he goes|they go)|unless|if|until)\b[^.!?\n]*$", re.I)
_TENANTS_OUT = re.compile(r"\b(?:tenants?|renters?|occupants?)\b[^.!?\n]{0,25}\b(?:will be|are|is|to be|be)\s+"
                          r"(?:out|gone|moving out|moved out|vacat\w*|leaving)\b[^.!?\n]{0,30}"
                          r"\b(?:before|by|at|prior to|ahead of)\s+(?:the\s+)?(?:closing|close|settlement)"
                          r"|\b(?:delivered|deliver(?:ed)?)\s+vacant\b|\bvacant (?:at|by|before) (?:the\s+)?clos(?:ing|e)\b",
                          re.I)
_DEADLINE = re.compile(r"\bby\s+((?:this\s+|next\s+)?(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?"
                       r"(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|noon)?)?|tomorrow(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?|"
                       r"end of (?:the )?day|eod|noon|\d{1,2}(?::\d{2})?\s*(?:am|pm))\b", re.I)


@dataclass
class ParsedReply:
    amounts: list[float] = field(default_factory=list)
    counter_amount: float | None = None
    intents: set[str] = field(default_factory=set)
    deadline: str | None = None
    notes: list[str] = field(default_factory=list)
    counter_explicit: bool = False      # the number sits right after "wants" / "is at" / "would take" ... (not a guess)
    new_ask: float | None = None        # "we dropped the price to $590k": the listing's new price (Rule 3)

    def to_json(self) -> dict[str, Any]:
        return {"amounts": self.amounts, "counter_amount": self.counter_amount, "intents": sorted(self.intents),
                "deadline": self.deadline, "notes": self.notes, "new_ask": self.new_ask}


def _negated(text: str, start: int) -> bool:
    # "No, sorry it sold" / "Nope - pending": a leading "no" answers our question, it doesn't negate what follows.
    window = re.sub(r"\b(no|nope|sorry)\s*[,.!;:\-]+", " ", text[max(0, start - 14):start], flags=re.I)
    if _NEG.search(window):
        return True
    # "not officially under contract yet" (2026-11-16, 33 Fixture Ln): an adverb between the "not" and the words
    wide = re.split(r"[.;!?\n]", text[max(0, start - 40):start])[-1]
    return bool(re.search(r"\b(?:not|isn't|aren't|never)\s+(?:(?:officially|technically|actually|currently|really|"
                          r"yet|quite|fully|formally)\s+){1,2}$", wide, re.I))


def _amount_value(dollar: str | None, number: str, suffix: str | None, ask_before: bool = False) -> float | None:
    raw = number.replace(",", "")
    try:
        n = float(raw)
    except ValueError:
        return None
    sfx = (suffix or "").lower()
    if sfx == "k" or sfx == "thousand":
        return n * 1000
    if sfx in ("m", "mm", "million"):
        return n * 1_000_000
    if "," not in number and 100 <= n < 1000 and (ask_before or (dollar and "." not in number)):
        return n * 1000           # "$355" / "seller wants 310" / "we are at 470.00" / "wants 469.9" mean thousands
    return n


# "I have another one 9 Placeholder Ave, Franklin Twp $500,000" (2026-11-10, 910-912 Example Ave): the price of another
# listing the agent mentions, never their number for this house. Needs both the "another one / other listing" words and a
# street address after them in the same sentence, so "we have another offer at 520" still counts as a competing offer.
_OTHER_HOUSE = re.compile(r"\b(?:another (?:one|listing|property|house|home)|(?:i|we) (?:also|now) have (?:a|one|another)|"
                          r"other (?:listings?|propert(?:y|ies)|houses?|homes?))\b", re.I)
_STREET_ADDR = re.compile(r"\b\d{1,5}\s+[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2}\s*"
                          r"(?:Ave|Avenue|St|Street|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|Pl|Place|Blvd|Boulevard|Way|Ter|"
                          r"Terrace|Pkwy|Parkway|Hwy|Cir|Circle)(?![a-z])")


# "She has had two offers under $640,000 that she did not accept" (2026-11-16, 81 Mock Ln): an offer the seller turned
# down, never their number (the seller wants more than it). Needs "offer(s) ... <amount>" in the sentence and a refusal
# right after the amount.
_OFFER_BEFORE = re.compile(r"\boffers?\b[^.;!?\n]{0,25}$", re.I)
_TURNED_DOWN_AFTER = re.compile(r"^[^.;!?\n]{0,30}\b(?:(?:she|he|they|the sellers?|sellers?|owners?|we)\s+(?:did\s*n[o']?t|did not|"
                                r"has\s*n[o']?t|have\s*n[o']?t|would\s*n[o']?t|wo\s*n[o']?t|refused to)\s+(?:accept|take)|"
                                r"(?:were|was|got|been)\s+(?:rejected|declined|turned down|refused)|rejected|turned down|declined)",
                                re.I)


def _other_house_price(scrubbed: str, start: int) -> bool:
    sentence = re.split(r"[.!?;]", scrubbed[max(0, start - 200):start])[-1]
    other = _OTHER_HOUSE.search(sentence)
    return bool(other and _STREET_ADDR.search(sentence, other.end()))


def parse_reply(text: str) -> ParsedReply:
    """Amounts, the seller's counter and what the message is doing (intents), from plain agent-speak."""
    out = ParsedReply()
    raw = text or ""
    scrubbed = _ID_NUMBER.sub(" ", _PHONE.sub(" ", raw))
    scored: list[tuple[float, float, int]] = []          # (value, phrase-score, position)
    band_spans = [(b.start(), b.end()) for b in _BAND.finditer(scrubbed)]
    for m in _MONEY.finditer(scrubbed):
        if any(a <= m.start() < z for a, z in band_spans):
            continue                                   # "mid 300s" is read as a band below, not as 300
        dollar, number, suffix = m.group(1), m.group(2), m.group(3)
        window_before = re.split(r"[.;!?\n]", scrubbed[max(0, m.start() - 45):m.start()])[-1]   # same sentence only
        window_after = re.split(r"[.;!?\n]", scrubbed[m.end():m.end() + 25], maxsplit=1)[0]
        ask_before = bool(_ASK_WORDS.search(window_before))
        bare = scrubbed.strip(" \t\n.!,~") == m.group(0).strip()           # the whole reply is "550"
        hedged = not ask_before and (bare or bool(_HEDGE_BEFORE.search(window_before)))
        value = _amount_value(dollar, number, suffix, ask_before or hedged)
        if value is None:
            continue
        if not suffix and not dollar and "," not in number and 1900 <= value <= 2100 and "." not in number:
            continue                                   # a year
        flowed_after = re.split(r"[.;!?]", scrubbed[m.end():m.end() + 25].replace("\n", " "), maxsplit=1)[0]
        flowed_before = re.split(r"[.;!?]", scrubbed[max(0, m.start() - 45):m.start()])[-1].replace("\n", " ")
        if _UNIT_AFTER.search(window_after) or _LABEL_BEFORE.search(window_before) or \
                _UNIT_AFTER.search(flowed_after) or _LABEL_BEFORE.search(flowed_before) or _RENT_CONTEXT.search(flowed_before):
            continue                                   # 1,400 sqft / 30 days / taxes are $9,800 / rent $2,100 a month
        context = "".join(re.split(r"([.;!?\n])", scrubbed[max(0, m.start() - 220):m.start()])[-4:])  # this + prior sentence
        cues = list(_VALUE_CUE.finditer(context))
        # ...unless the words between the value cue and the amount are about the seller ("Given the comps, they are
        # willing to negotiate no lower than 510,000" is their floor)
        between = re.sub(r"give or take", " ", context[cues[-1].end():], flags=re.I) if cues else ""
        if not ask_before and cues and not _SELLER_WORDS.search(between):
            out.notes.append(f"'{m.group(0).strip()}' is a value opinion (worth / fixed-up / comps), not their number")
            continue
        flowed = re.split(r"[.;!?]", scrubbed[max(0, m.start() - 60):m.start()])[-1].replace("\n", " ")  # wrapped lines
        if _PRICE_DROP_BEFORE.search(flowed) and not _FIRM_AFTER.search(window_after):
            out.new_ask = value
            out.intents.add("PRICE_DROP")
            out.notes.append(f"'{m.group(0).strip()}' is the new list price (a price drop), not their number")
            continue
        if _LIST_BEFORE.search(window_before) and not _FIRM_AFTER.search(window_after):
            out.notes.append(f"'{m.group(0).strip()}' is the list price quoted back, not their number")
            continue
        if _OFFER_BEFORE.search(window_before) and _TURNED_DOWN_AFTER.search(scrubbed[m.end():m.end() + 60]):
            out.notes.append(f"'{m.group(0).strip()}' is an offer the seller turned down, not their number")
            continue
        if _other_house_price(scrubbed, m.start()):
            out.notes.append(f"'{m.group(0).strip()}' is the price of another listing they mentioned, not their number")
            continue
        if value < 20000 and not suffix:
            continue
        if value > 50_000_000:
            continue
        score = 1.0 if ask_before else 0.8 if hedged and value >= 20000 else 0.0
        if re.search(r"(your|my|our) (offer|number)", window_before, re.I):
            score -= 0.5                               # they are quoting us, not countering
        scored.append((round(value, 2), score, m.start()))
    for m in _BAND.finditer(scrubbed):
        mod, h, rest = (m.group(1) or "").lower(), m.group(2), m.group(3)
        if rest.endswith("0") and len(rest) == 2:          # "300s", "mid 300s": hundreds of thousands
            base = int(h) * 100000 + int(rest) * 1000
            value = base + {"low": 25000, "lower": 25000, "high": 75000, "upper": 75000}.get(mod, 50000)
            if rest != "00":                               # "350s": that decade
                value = base + 5000
            scored.append((float(value), 0.8, m.start()))
            out.notes.append(f"range phrase '{m.group(0).strip()}' read as {hc.money(value)}")
    seen: set[float] = set()
    for value, _, _ in sorted(scored, key=lambda t: t[2]):
        if value not in seen:
            seen.add(value)
            out.amounts.append(value)
    if scored:
        best = max(scored, key=lambda t: (t[1], t[0]))
        out.counter_amount = best[0]
        out.counter_explicit = best[1] >= 1.0
    from core import opt_out as _oo                                       # v6.7: "not interested in discounting" is a negotiating
    scrubbed = _oo.scrub(scrubbed)                                        # position, never REJECT / OPT_OUT / a hard pass
    low = scrubbed.lower()
    for intent, pats in _COMPILED.items():
        for p in pats:
            m = p.search(scrubbed)
            if m and intent == "AVAILABLE" and "availab" in m.group(0).lower():
                # "no repairs or credits available for the buyer" (2026-11-09, 63 Fixture Ave) is about credits, not
                # the house: skip "available" when its own words are about money, repairs or terms
                m = next((x for x in p.finditer(scrubbed)
                          if not _AVAIL_NOT_HOUSE.search(scrubbed[max(0, x.start() - 40):x.start()])), None)
            if m and intent == "REJECT" and re.search(r"too low", m.group(0), re.I):
                m = next((x for x in p.finditer(scrubbed)
                          if not _NOT_PRICE_LOW.search(scrubbed[max(0, x.start() - 50):x.start()])), None)
                if m is None:
                    out.notes.append("'too low' is about the deposit / escrow, not the price")
            if not m:
                continue
            if intent == "REJECT" and m.group(0).strip().lower() == "pass" and forwarded_offer(scrubbed):
                out.notes.append("'pass on your offer' means they forwarded it to the seller, not a no")
                continue
            if intent == "AVAILABLE" and re.search(r"back|fell|fallen", m.group(0), re.I) and re.search(
                    r"\b(?:if|when|should|in case|once|unless)\b[^.!?\n]*$",
                    re.split(r"[.;!?\n]", scrubbed[max(0, m.start() - 80):m.start()])[-1], re.I):
                continue                                   # "if it comes back on the market": it is under contract now
            if intent == "UNDER_CONTRACT" and m.group(0).strip().lower() == "sold":
                # "we have had offers, just not enough to get the property sold" (2026-11-16, 41 Example Pkwy S): a goal,
                # not a sale; keep looking for a real "sold" later in the text
                m = next((x for x in p.finditer(scrubbed)
                          if not _GOAL_SOLD.search(scrubbed[max(0, x.start() - 40):x.start()])), None)
                if m is None:
                    out.notes.append("'get it sold' is the goal, not a sale")
                    continue
            if intent == "UNDER_CONTRACT" and _HYPOTHETICAL.search(
                    re.split(r"[.;!?\n]", scrubbed[max(0, m.start() - 80):m.start()])[-1]):
                # "The Seller doesn't have the ability to take her house off the market by going into contract if ..."
                # (2026-11-09, 63 Fixture Ave): a condition, not a contract
                out.notes.append(f"'{m.group(0).strip()}' is hypothetical, not a contract")
                continue
            if intent == "TENANTS" and _TENANTS_OUT.search(scrubbed):
                # "Tenants will be out before closing" (2026-11-09, 14 Example Ave): delivered vacant, no tenant risk
                out.notes.append("tenants out before closing: delivered vacant")
                break
            if intent in ("AVAILABLE", "UNDER_CONTRACT", "ACCEPT") and _negated(scrubbed, m.start()):
                if intent == "UNDER_CONTRACT":
                    out.intents.add("AVAILABLE")           # "not under contract" / "no accepted offer"
                    out.notes.append(f"'{m.group(0)}' is negated: reading it as still available")
                continue
            out.intents.add(intent)
            out.notes.append(f"{intent}: '{m.group(0).strip()}'")
            break
    if {"ACCEPT", "UNDER_CONTRACT"} <= out.intents and not re.search(r"\byour (offer|number|price)\b", low):
        # "The seller accepted the offer of $481,600 and we are under contract" (2026-11-13, 86-88 N Demo St): another
        # buyer's offer, never ours (the desk had headlined "THEY ACCEPTED $481,600: LOCK UP NOW")
        out.intents.discard("ACCEPT")
        out.notes.append("'accepted the offer' next to under contract: another buyer's offer")
    if out.counter_amount and ("ACCEPT" not in out.intents or _ASK_WORDS.search(low)):
        out.intents.add("COUNTER")
    # "I was under contract a little over a month ago, but it's back on the market" (2026-11-06, 37 Specimen Ave): the
    # contract is past; the desk had congratulated the agent. Back on the market = available.
    if "UNDER_CONTRACT" in out.intents and re.search(
            r"back on (?:the )?market|back (?:to )?active|active again|relisted|(?:fell|fallen) (?:through|apart)|"
            r"\b(?:was|were) under contract", low) and not re.search(
            r"(?:is|it'?s|now|currently) (?:back )?(?:under contract|pending|in attorney review)", low):
        out.intents.discard("UNDER_CONTRACT")
        out.intents.add("AVAILABLE")
        out.notes.append("back on the market: the contract is past")
    # "It's not under contract - contracts are out" (2026-11-16, 88 W Specimen Ave): the contract was sent for signing
    # but nobody has signed; the desk had congratulated the agent. Not signed = we can be the clean backup.
    if "UNDER_CONTRACT" in out.intents and re.search(r"\b(?:not|isn'?t|is not)\s+(?:yet\s+)?under contract", low) and \
            re.search(r"\bcontracts?\s+(?:went|are|is|have\s+gone|has\s+gone|were\s+sent|got\s+sent)\s+out\b|"
                      r"\bout for (?:signature|signing)\b", low):
        out.intents.discard("UNDER_CONTRACT")
        out.intents.discard("AVAILABLE")
        out.intents.add("BACKUP")
        out.notes.append("contracts are out but not signed: a backup offer, never congratulations")
    if "UNDER_CONTRACT" in out.intents and "AVAILABLE" in out.intents and not re.search(r"not (yet )?under contract|no accepted",
                                                                                        low):
        out.intents.discard("AVAILABLE")                   # "no longer available" style replies
    if "QUESTION" in out.intents and len(out.intents) > 1 and "?" in raw and not re.search(
            r"who are you|are you (an |a )?(agent|realtor|broker|investor|wholesaler)|how (do|does) (this|that) work", low):
        out.intents.discard("QUESTION")
    if "OPT_OUT" in out.intents and re.search(r"not interested in (any|other|more)", low):
        out.intents.discard("REJECT")
    # Our opener asks "still available, or already in attorney review?". A short answer that names the attorney
    # ("Yes. Attorney", "attorney review", "in attorney") most likely means it is in attorney review: treat it as
    # under contract, but ask them to confirm rather than congratulate.
    words = re.findall(r"[a-z']+", low)
    if "attorney" in words and len(words) <= 8 and "UNDER_CONTRACT" not in out.intents and not out.counter_amount \
            and not re.search(r"still available|not (yet )?(in|under)|no attorney|send|offer|forward|e-?mail|number|"
                              r"price|contract|call|my attorney|your attorney|seller'?s attorney", low):
        out.intents.discard("AVAILABLE")
        out.intents.add("BACKUP")
        out.notes.append("attorney_ambiguous: a short reply naming the attorney, probably in attorney review: the offer "
                         "goes as a backup")
    if "BACKUP" in out.intents:
        # "We have a contract but not sure it's going through, did you want to submit an offer": a backup offer is
        # exactly what they asked for, so the under-contract reading must not stop it.
        out.intents.discard("UNDER_CONTRACT")
    if "EXPIRED" in out.intents:
        out.intents.discard("AVAILABLE")
    if out.intents & set(TOUCH2_FLAGS) and "QUESTION" in out.intents:
        out.intents.discard("QUESTION")                   # the question is one Touch 2 answers
    if hard_pass_on() and hard_pass(scrubbed):
        out.intents.add("HARD_PASS")
        out.notes.append("HARD_PASS: the agent closed the door in writing; no reply, the lead is dead")
    dl = _DEADLINE.search(scrubbed)
    out.deadline = dl.group(0) if dl else None
    return out


# -- the deal's numbers ----------------------------------------------------------------------------------------
def operator_ceiling(lead: Lead | None) -> float | None:
    """`operator_max_offer` (a scouted house's verified contract price, engine/lead_seed.py): a HARD ceiling on every price
    and walk-away the negotiator drafts (audit 2026-11-19: the desk opened and accepted far above the figure the operator's
    own spread check was built on). None when the operator set none."""
    raw = ((lead.property.raw_json or {}) if lead is not None and lead.property is not None else {})
    try:
        cap = float(raw.get("operator_max_offer") or 0)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def deal_numbers(lead: Lead) -> dict[str, Any] | None:
    v = lead.property.current_valuation
    if v is None or not v.arv_estimate:
        return None
    a = v.assumptions_json or {}
    q = a.get("quant") or {}
    buyer = q.get("buyer") or {}
    buyer_max = q.get("buyer_max") or a.get("buyer_purchase_price") or ((v.mao_aggressive or 0) + (v.target_assignment_fee or 0))
    # The same final / offer every other surface states (engine/offer_math.py), locked to what already went out: no
    # re-trade below a written offer, nothing above the final (2026-11-03).
    from sqlalchemy.orm import object_session

    from engine.offer_math import firm_offer, locked
    firm = locked(lead, firm_offer(lead, object_session(lead), check_certainty=False))
    walk = float(firm.final or q.get("mao_walkaway") or v.mao_aggressive or 0)
    opening = float(firm.offer or lead.offer_amount or q.get("opening_offer") or v.anchor_offer or 0)
    cap = operator_ceiling(lead)
    target = float(firm.offer or q.get("mao_target") or v.mao_conservative or 0)
    if cap:
        walk, opening, target = (min(x, cap) if x else x for x in (walk, opening, target))
    return {
        "arv": v.arv_estimate, "repairs": v.est_repair_cost or 0.0, "annual_taxes": lead.property.annual_taxes,
        "buyer_max": float(buyer_max), "mao_walkaway": walk,
        "mao_target": target, "operator_max_offer": cap,
        "opening_offer": opening, "fee_target": q.get("fee_target") or v.target_assignment_fee,
        "verdict": v.verdict, "frfpa_floor": a.get("frfpa_floor") if a.get("frfpa_applies") else None,
        "compliant_offer": a.get("compliant_offer"), "quant": bool(q),
        "rehab_total": (buyer.get("rehab") or v.est_repair_cost or 0) + (buyer.get("rehab_contingency") or 0),
        "taxes_held": buyer.get("taxes_held"), "carry": buyer.get("carry"), "capital_cost": buyer.get("capital_cost"),
        "holding_months": buyer.get("holding_months") or int(qp.costs()["end_buyer"]["holding_months"]),
        "last_offer": lead.offer_amount, "ask": firm.ask,
    }


def _ncfg() -> dict[str, Any]:
    return qp.costs().get("negotiation") or {}


# -- the below-floor ballpark (operator 2026-11-17) -------------------------------------------------------------------
# An ask-first house (or one whose first number would sit under the 75% floor) used to get a no-number note when the
# agent asked for our number. Now, when the numbers are sound, the answer is an informal three-line ballpark built from
# the stored valuation: renovated sales nearby, the updates, the taxes / carrying / closing costs, and the as-is number
# they lead to (the lead's best and final). It is NOT a written offer: no LOI, lead.offer_amount untouched, once per
# lead, never after a ceiling went out. `negotiation.ballpark_math` (reverses the 2026-11-14 "no repair math" rule for
# this one case only).
BALLPARK_RE = re.compile(r"my as-is cash number around", re.I)


def _round_to(v: float, step: float) -> float:
    return float(int(round(float(v) / step)) * step)


def ballpark_sent(session: Session, lead_id: int | None) -> bool:
    """A ballpark already went to this lead's agent (an auto-sent Touch 2, an approved draft, a note)."""
    if lead_id is None:
        return False
    from db.models import InboundReply
    for d in session.scalars(select(Interaction.debrief_json).where(Interaction.lead_id == int(lead_id),
                                                                    Interaction.debrief_json.is_not(None))):
        if ((d or {}).get("packet") or {}).get("ballpark"):
            return True
    return any(BALLPARK_RE.search(str((a or {}).get("reply_text") or "")) for a in session.scalars(
        select(InboundReply.analysis_json).where(InboundReply.lead_id == int(lead_id),
                                                 InboundReply.status.in_(("auto_sent", "approved")))))


def ballpark_numbers(session: Session | None, lead: Lead) -> dict[str, float] | None:
    """{arv, rehab, carry, final} for the ballpark sentence, or None when it may not go out: the setting is off, no
    quant breakdown, ARV confidence under 50, a no-price verdict, pre-flight HOLD, a retail listing, a possible FRFPA
    lead, a skip tier, no final, a ballpark already sent, or a ceiling already in writing."""
    if not _ncfg().get("ballpark_math", True) or lead is None or lead.property is None:
        return None
    v = lead.property.current_valuation
    if v is None or not v.arv_estimate or float(v.confidence_score or 0) < 50 or v.verdict in NO_PRICE_VERDICTS:
        return None
    a = v.assumptions_json or {}
    buyer = (a.get("quant") or {}).get("buyer") or {}
    if not buyer:
        return None
    if a.get("frfpa_applies") or str(lead.frfpa_track or a.get("frfpa_track") or "") in (
            "OWNER_OCCUPIED", "ESTATE_UNKNOWN_OCCUPANCY"):
        return None
    from engine import deal_locks as dl
    from engine import offer_math as om
    from engine import preflight
    if preflight.check(lead).status == "HOLD" or om.condition(session, lead) == "retail":
        return None
    firm = om.locked(lead, om.firm_offer(lead, session))
    if not firm.final:
        return None                       # 3.3c (2026-11-18): a reach-only skip (under 65% of the ask) still gets it
    if session is not None and lead.id is not None and (dl.ceiling_sent(session, lead.id)
                                                        or ballpark_sent(session, lead.id)):
        return None
    arv = float(v.arv_estimate)
    rehab = float(buyer.get("rehab") or v.est_repair_cost or 0) + float(buyer.get("rehab_contingency") or 0)
    resale_costs = max(0.0, arv - float(buyer["resale_net"])) if buyer.get("resale_net") else 0.0
    carry = sum(float(buyer.get(k) or 0) for k in ("taxes_held", "carry", "capital_cost", "buyer_closing")) + resale_costs
    if rehab <= 0 or carry <= 0:
        return None
    return {"arv": _round_to(arv, 5000), "rehab": _round_to(rehab, 5000), "carry": _round_to(carry, 5000),
            "final": _round_to(float(firm.final), 1000)}


def ballpark_sentence(n: dict[str, float]) -> str:
    """The informal three-line math, in the agent's words (a ballpark, not an offer). The investor's margin is named, so
    the figures never claim to add up to more than they do."""
    return (f"Nearby renovated sales run about {hc.money(n['arv'])}; less roughly {hc.money(n['rehab'])} in updates and "
            f"about {hc.money(n['carry'])} in taxes, carrying and closing costs (plus a margin for the risk), that puts "
            f"my as-is cash number around {hc.money(n['final'])}. Would the seller consider a written offer near that?")


def risk_buffer(intents: set[str]) -> tuple[float, list[str]]:
    cfg = _ncfg()
    total, why = 0.0, []
    if "OIL_TANK" in intents:
        total += float(cfg.get("oil_tank_buffer", 12000))
        why.append(f"oil tank: {hc.money(cfg.get('oil_tank_buffer', 12000))} reserve for the sweep and removal / closure")
    if "TENANTS" in intents:
        total += float(cfg.get("tenant_buffer", 9000))
        why.append(f"tenants: {hc.money(cfg.get('tenant_buffer', 9000))} holdover and turnover reserve")
    if "CO" in intents:
        total += float(cfg.get("co_buffer", 2500))
        why.append(f"certificate of occupancy: {hc.money(cfg.get('co_buffer', 2500))} for the certificate and typical repairs")
    return total, why


def _floor100(v: float) -> float:
    return float(int(v // 100) * 100)


# -- the analysis -------------------------------------------------------------------------------------------
@dataclass
class Analysis:
    verdict: str                      # GREEN / YELLOW / RED / INFO
    headline: str
    parsed: ParsedReply
    numbers: dict[str, Any]
    reply_subject: str = ""
    reply_text: str = ""
    sms_text: str = ""
    actions: list[str] = field(default_factory=list)
    followup_at: datetime | None = None
    partner: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    style: list[str] = field(default_factory=list)
    stage_to: str | None = None
    kind: str = ""                    # "touch2" (the priced offer), "fact_check" (a no-price question), "" otherwise

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["parsed"] = self.parsed.to_json()
        d["followup_at"] = self.followup_at.isoformat() if self.followup_at else None
        return d


def _followup(now: datetime | None, days: int) -> datetime:
    day = (ao._eastern(now) + timedelta(days=days)).date()
    if day.weekday() == 6:
        day += timedelta(days=1)
    return datetime.combine(day, time(10))


def _call_slot(now: datetime | None) -> datetime:
    """"Please call me": the next sensible calling time (in 3 hours, inside 9am-8pm Eastern, never on Sunday)."""
    t = ao._eastern(now) + timedelta(hours=3)
    if t.hour >= 20 or t.hour < 9:
        day = t.date() + timedelta(days=1) if t.hour >= 20 else t.date()
        t = datetime.combine(day, time(10))
    if t.weekday() == 6:
        t = datetime.combine(t.date() + timedelta(days=1), time(10))
    return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)


def _who(session: Any, lead_id: int | None, op: dict[str, str]) -> str:
    """The "Who's buying" line: the direct buyer (no assignment) when the deal has one (engine/deal_locks.py)."""
    from engine import deal_locks as dl
    return dl.disclosure(session, lead_id, op["company"]) if session is not None else hc.investor_disclosure(op["company"])


def _state(session: Any, lead_id: int | None) -> str:
    from core.states import lead_state
    if session is None or lead_id is None:
        return "NJ"
    from db.models import Lead
    return lead_state(session.get(Lead, lead_id))


def _contract_line(session: Any, lead_id: int | None) -> str:
    """How the contract works in the house's state (NJ attorney review; PA due diligence; NY attorney-drafted)."""
    from core.states import contract_terms_line
    return contract_terms_line(_state(session, lead_id))


def _terms(price: float, f: dict[str, Any], op: dict[str, str], extra: list[str], session: Any = None,
           lead_id: int | None = None) -> list[str]:
    if hc.conversational():
        # a live thread (operator 2026-11-14): the price is in the sentences, the LOI carries the terms; under the
        # signature only what the seller must choose (tenant options, risk terms) and one who's-buying line
        from engine import deal_locks as dl
        net = [hc.net_to_seller_line()] if hc.net_to_seller_on() else []
        return [*extra, *net, dl.short_disclosure(session, lead_id, op["company"])]
    ocfg = settings().get("outreach", {}) or {}
    fast, std = int(ocfg.get("fast_close_days", 21)), int(ocfg.get("standard_close_days", 45))
    vacant_hint = "" if f.get("units") and f["units"] > 1 else f" (about {fast} days if the house is vacant)"
    price_lines = ([f"Price: {hc.money(price)} cash, as-is.", hc.net_to_seller_line()] if hc.net_to_seller_on() else
                   [f"Price: {hc.money(price)} cash, as-is, no mortgage or appraisal contingency, close in about {std} "
                    f"days{vacant_hint}.", "No repairs, cleanout or credits requested; the seller picks the closing date."])
    lines = [f"Property: {f['address']}", *price_lines,
             _contract_line(session, lead_id),
             *extra, ao.agent_terms_line(_state(session, lead_id)), _who(session, lead_id, op),
             *hc.footer_lines(op)]
    return lines


def tenant_in_place_price(price: float) -> float:
    """Option B on a tenant-occupied house (2026-11-14, the operator's 14 Example Ave answer: $470,000 delivered vacant
    or $445,000 with the lease in place): the price less the larger of `tenant_in_place_pct` and `tenant_in_place_min`
    (holding the lease delays the rehab), rounded down to $1,000. Always below the vacant price, so always inside our
    numbers."""
    n = _ncfg()
    cut = max(float(n.get("tenant_in_place_min", 15000)), float(n.get("tenant_in_place_pct", 0.06)) * float(price))
    return float(int((float(price) - cut) // 1000) * 1000)


def tenant_option_line(price: float) -> str:
    """The Offer Summary line that gives the seller both structures. "Vacant" is the seller's to deliver (a lease
    ending, the tenant moving out on their own): NJ's Anti-Eviction Act protects the tenant, so nothing here asks for
    more than that."""
    return (f"Two options: {hc.money(price)} with the property delivered vacant at closing, or "
            f"{hc.money(tenant_in_place_price(price))} if the seller would rather close with the current lease(s) in "
            "place (the buyer takes over the lease and the security deposits).")


def tenants_in_place(session: Session | None, lead: Lead, intents: set[str]) -> bool:
    """The agent said so, or the listing says tenant-occupied / states rents."""
    if "TENANTS" in intents:
        return True
    try:
        from engine import listing_facts
        from engine import offer_math as om
        from engine.lead_scoring import TENANTS
        lst = om.listing_for(session, lead)
        return bool(TENANTS.search(om.listing_text(session, lead) or "")) or bool(
            listing_facts.parsed(lst).get("rent_total"))
    except Exception:                                      # noqa: BLE001 - no listing text: no second option
        return False


def _risk_lines(intents: set[str], state: str = "NJ") -> list[str]:
    if state != "NJ":
        # 2026-11-16 (9 N Example Ave, Mount Vernon NY): NJ statutes and NJDEP never go on a PA / NY house
        lines = []
        who = "the attorneys" if cs.attorney_review_applies(state) else "the buyer and seller"     # no attorney step in FL / TX / PA ...
        if "OIL_TANK" in intents:
            lines.append("Oil tank: the offer is subject to a tank sweep during the inspection period; if an underground "
                         "tank is found, the seller removes or closes it under the state's rules before closing, or "
                         f"{who} agree an escrow holdback at closing.")
        if "TENANTS" in intents:
            lines.append("Tenants: copies of the leases, a rent roll and tenant estoppels before the end of the inspection "
                         "period; security deposits transfer at closing as state law requires.")
        if "CO" in intents:
            lines.append("Certificate of occupancy: any municipal certificate or repairs required for the transfer are "
                         f"the seller's, unless {who} agree otherwise.")
        return lines
    lines = []
    if "OIL_TANK" in intents:
        lines.append("Oil tank: the offer is subject to a tank sweep during the inspection period; if an underground tank "
                     "is found, the seller removes or decommissions it with NJDEP closure paperwork before closing, or the "
                     "attorneys agree an escrow holdback at closing.")
    if "TENANTS" in intents:
        lines.append("Tenants: copies of the leases, a rent roll and tenant estoppels before the end of the inspection "
                     "period; security deposits transfer at closing with the interest statement (N.J.S.A. 46:8-19 to -21.1).")
    if "CO" in intents:
        lines.append("Certificate of occupancy: the smoke / carbon monoxide / fire-extinguisher certificate (N.J.A.C. "
                     "5:70-2.3) is the seller's; any municipal CCO repairs are priced into the offer.")
    return lines


def _compose(subject: str, first: str, sentences: list[str], summary: list[str], op: dict[str, str],
             summary_title: str = hc.DIVIDER) -> tuple[str, list[str]]:
    if hc.conversational():
        # every negotiator answer goes to an agent who wrote back: no "--- Details ---" / "--- Offer Summary ---" block,
        # no postal or opt-out line (cold first touches keep them); a priced one keeps its short lines (_terms)
        summary = [] if summary_title == hc.DETAILS else summary
        summary_title = ""
    email = hc.compose(subject, f"Hi {first},", [" ".join(sentences)], summary, op=op, summary_title=summary_title)
    problems = hc.lint(email.text, max_words=90)
    head, _ = hc.split_signature(email.text)
    if len(re.findall(r"[.!?](\s|$)", head.split("\n\n", 1)[1] if "\n\n" in head else head)) > 3:
        problems.append("more than three sentences")
    return email.text, problems


# Pre-flight findings one fact from the agent settles (2026-11-02: a 1-bedroom condo priced off other units' sales, a
# 3-family priced off 1- and 2-family sales, a listing linked to a house 10 miles away). Until the fact is in, the answer
# to "it's available" asks for it instead of quoting a number built on the wrong unit, unit count or house.
FACT_CHECKS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"condo / townhouse unit", re.I), "condo"),
    (re.compile(r"unit count", re.I), "units"),
    (re.compile(r"wrong parcel|above every comp|outlier|confidence [0-4]\d/100|not a 1-4|non-residential", re.I), "basics"),
)
_FACT_ASK = {
    "condo": ["Before I put a number in writing on {st}, what have same-size units in the building sold for lately?",
              "And what's the monthly HOA, and is any special assessment coming?"],
    "units": ["Before I put a number in writing on {st}, could you send the rent roll: current rents, lease end dates and "
              "which units would be vacant at closing?"],
    "basics": ["Before I put a number in writing on {st}, could you confirm the bedrooms, baths and square footage?",
               "And roughly what condition is it in, and what does the seller need to net?"],
}
_FACT_SMS = {"condo": "what same-size units sold for and the HOA", "units": "the rent roll (rents, leases, vacancies)",
             "basics": "beds, baths, sqft and condition"}


_ACK = re.compile(r"^(?:(?:ok(?:ay)?|sounds good|sounds great|great|perfect|wonderful|awesome|will do|noted|got it|"
                  r"thanks?(?: again)?(?: you)?(?: so much| very much| a lot)?|thank you(?: so much| very much)?(?: again)?|ty|"
                  r"appreciate (?:it|you|that)|you too|same to you|cheers|have a (?:good|great|nice) "
                  # "I will definitely keep you in mind." (2026-11-16, 42 S Mock Ave, after our polite close)
                  r"(?:day|one|night|weekend|evening)|(?:i(?:'ll| will)|will)(?: definitely| certainly| surely| for sure)? "
                  r"(?:keep|have) you in mind|sure will|sure thing|"
                  r"best|regards|\U0001F44D|\U0001F64F)[\s!.,]*)+$", re.I)


_KEEP_IN_MIND = re.compile(r"\b(?:i(?:'ll| will)|will)(?: definitely| certainly| surely| for sure)? (?:keep|have) "
                           r"you in mind\b", re.I)


def is_keep_in_mind(text: str) -> bool:
    """A short "I'll keep you in mind" (after our polite close): never an acceptance, nothing to answer."""
    return is_ack(text) and bool(_KEEP_IN_MIND.search(text or ""))


def is_ack(text: str) -> bool:
    """A plain thank-you / "sounds good" with nothing else (no question, number, or other topic), e.g. Jennifer's
    "Sounds good! Thank you!" after our backup note (2026-11-04). Only "nothing to answer" when our last e-mail named
    no price: after a priced offer "sounds good" may be an acceptance, which always waits for the operator."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    lines = [x for x in lines if not re.match(r"(sent from|get outlook|sent via|-{2,})", x, re.I)]
    if not lines or len(lines) > 3:
        return False
    if len(lines) > 1 and re.fullmatch(r"[A-Za-z.'-]+(?: [A-Za-z.'-]+)?", lines[-1]) and not _ACK.match(lines[-1]):
        lines = lines[:-1]                         # a first name under the thank-you
    body = " ".join(lines)
    return len(body) <= 80 and "?" not in body and not re.search(r"\d", body) and bool(_ACK.match(body))


_CHECKIN_OK = re.compile(r"^(?:(?:sure(?: thing)?|yes|yeah|yep|absolutely|of course|definitely|certainly|ok(?:ay)?|"
                         r"fine|that'?s fine|that works|no problem|np|please do|feel free|you can|you may|go ahead|"
                         r"by all means|will do|sounds good|sounds great|great|perfect|thanks?(?: you)?|thank you|"
                         # "Sure. Talk to you soon." (Geri, 2026-11-11, 25 Specimen Blvd Ave)
                         r"(?:talk|speak|chat)(?: to| with)?(?: you)?(?: soon| then| later| in a few weeks)|"
                         r"sounds like a plan|no worries|"
                         r"appreciate it|(?:please )?(?:do )?(?:check|reach out|follow up)(?: back)?(?: with me)?"
                         r"(?: then| anytime| any time)?)[\s!.,]*)+$", re.I)


def is_checkin_ok(text: str) -> bool:
    """A short yes to OUR "mind if I check back in about 30 days?" (Geri, 2026-11-04: "Sure, you can absolutely" was
    read as "still available" and got a second "what would the seller need to net?" right after she gave a number).
    Only meaningful when our last answer asked to check back: after an opener, "Sure" means available."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    lines = [x for x in lines if not re.match(r"(sent from|get outlook|sent via|-{2,})", x, re.I)]
    if not lines or len(lines) > 3:
        return False
    if len(lines) > 1 and re.fullmatch(r"[A-Za-z.'-]+(?: [A-Za-z.'-]+)?", lines[-1]) and not _CHECKIN_OK.match(lines[-1]):
        lines = lines[:-1]                         # a first name under the yes
    body = " ".join(lines)
    return len(body) <= 100 and "?" not in body and not re.search(r"\d", body) and bool(_CHECKIN_OK.match(body))


# "I'll send you a response on Monday" (Joy, 2026-11-14, 31 Fixture Pl: read as "answer them, then ask for a number"):
# a promise to get back to us, nothing else in it, is answered with NO e-mail. The promised day is kept and the
# follow-up is the next business morning after it (`wait_promise`).
_WAIT = re.compile(
    r"(?i)(?:\b(?:i|we|she|he|they|seller|sellers|the sellers?|owner|my client)(?:'ll| will| would| should| am going to| are "
    r"going to| is going to| plan to| hope to)\s+(?:be able to\s+|try to\s+|definitely\s+|do (?:my|our|his|her) best to\s+)?"
    r"(?:send (?:you |over )?(?:a |an |"
    r"my |our |the )?(?:response|answer|reply|update|decision|feedback|info(?:rmation)?)|respond|reply|get back (?:to|with) "
    r"you|circle back|follow up(?: with you)?|reach (?:back )?out|update you|let you know|be in touch|touch base|"
    # "ill keep you posted :)" (2026-11-16, 123 Mock Dr E)
    r"keep you (?:posted|updated|informed|in the loop)|"
    # "My client is traveling so I will do my best to get in touch. Standby." (2026-11-15, 14 Example Ave)
    r"get in touch(?: with (?:him|her|them|the sellers?|my client|the owners?))?|"
    r"have (?:an|a|more|the) (?:answer|info(?:rmation)?|update|decision|response))\b"
    r"|\bwill (?:get back to you|let you know|be in touch|respond|circle back|update you|send (?:you )?a response)\b"
    r"|\b(?:i'?ll|ill|i will|will) keep you (?:posted|updated|informed|in the loop)\b"
    # "Thank u for the offer . We will forward the email to seller ." (2026-11-17, 4 Placeholder Ter): it went to the seller
    r"|\b(?:(?:i|we)(?:'ll| will| am| are| am going to| are going to| have| just)?\s*|will\s+)(?:forward(?:ed|ing)?|"
    r"present(?:ed|ing)?|pass(?:ed)?|share(?:d)?|run)\s+(?:(?:it|this|that|the (?:e-?mail|offer|number|info)|your "
    r"(?:e-?mail|offer|number))\s+)?"
    r"(?:along\s+|over\s+|on\s+|by\s+)?(?:to|with)\s+(?:the |my |our )?(?:seller|owner|client)s?\b"
    r"|\b(?:waiting|still waiting|wait|waiting back) (?:to hear|on|for|until i hear) (?:back )?(?:from )?(?:the |my |our )?"
    r"(?:seller|owner|client|family|estate|attorney|lawyer|bank|lender|heir)s?\b"
    r"|\b(?:let me|i need to|i have to|i'?ll have to|need to) (?:check|speak|talk|confer|touch base|run it by) "
    r"(?:with )?(?:the |my )?(?:seller|owner|client|family|estate)s?\b[^.?!]{0,40}\b(?:and|then) (?:i'?ll |will )?"
    r"(?:get back|let you know|respond|circle back))"
    r"|^\W*(?:thank(?:s| you)\W+)?(?:please\s+)?stand\s?by\W*$|\.\s*(?:please\s+)?stand\s?by\W*$")
_WAIT_NOT = re.compile(r"(?i)(under contract|in contract|attorney review|\baccepted\b|\bsold\b|\bpending\b|not interested|"
                       r"no thank|we'?ll pass|\bpass on\b|\bcounter|\$\s?\d|\b\d{3}(?:,\d{3})+\b|\b\d{3}k\b|tenant|"
                       r"oil tank|proof of funds|\bpof\b|\bbackup\b|highest and best|best and final|multiple offers|"
                       r"too low|lowball|off the market|withdrawn|expired|no longer|remove me|unsubscribe|stop e-?mailing|"
                       # anything that asks us for something, or says it's available, is answered as before
                       r"\bavailable\b|\bavailab|\b(?:send|submit|make|put in|write|email|e-mail)\b[^.!]{0,25}\boffer\b|"
                       r"\bcall me\b|give me a (?:call|ring)|\bshowings?\b|\btour\b|\bwalk ?through\b)")
_WAIT_DAY = re.compile(r"(?i)\b(today|tonight|end of (?:the )?day|eod|tomorrow|monday|tuesday|wednesday|thursday|friday|"
                       r"saturday|sunday|mon|tues?|wed|thur?s?|fri|this week|end of (?:the )?week|eow|early next week|"
                       r"after the weekend|over the weekend|next week)\b")
# A bare "I will Thank You! Have a great Day!" (2026-11-16, 75 Example Hwy) / "Will do": the agent will do what we asked,
# nothing to answer. Read as a wait with no day named (follow up in 3 business days), so no hold and no e-mail.
_COURTESY = (r"(?:thanks?(?: you)?(?: so much| very much)?|thank you(?: so much| very much)?|ty|appreciate it|"
             r"(?:have|enjoy) a (?:great|good|nice|wonderful|blessed) (?:day|week|weekend|evening|night|one)|"
             r"you too|best|regards)")
_SIGNOFF = re.compile(r"(?i)(?:(?:ok(?:ay)?|sure|yes|yep|absolutely|of course|sounds good)[,.!]?\s*)?"
                      r"(?:i will|i'll do (?:that|so|it)|will do(?: so)?|i will do (?:that|so|it)|i sure will|"
                      r"i definitely will|i certainly will|will try|i will try)[.!]*"
                      r"(?:[\s,.!-]*" + _COURTESY + r"[.!]*)*\s*")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_SHORT = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3, "fri": 4}


@dataclass
class WaitPromise:
    """An agent's "I'll get back to you on Monday": the day they named, the date it means and our follow-up."""
    day: str                          # the words they used ("Monday", "next week", "soon")
    promised: date
    followup: datetime                # the next business morning after the promised day, 9:30 Eastern (naive)


# 3.5: quoted history never reaches the classifier (a reply that quotes our own offer must not read as theirs)
_HISTORY = re.compile(r"(?:^|\s)(?:>\s*)?On\s+\w{3}[^\n]{0,160}?\bwrote:|-{3,}\s*Original Message\s*-{3,}|"
                      r"\bFrom:\s[^\n]{1,120}?\bSent:\s|^\s*>", re.I | re.M)


def strip_history(text: str | None) -> str:
    """The agent's own words only: everything before "On ... wrote:", "-----Original Message-----", an Outlook
    "From: ... Sent:" block or the first quoted (">") line."""
    t = text or ""
    m = _HISTORY.search(t)
    return t[:m.start()].rstrip() if m else t


# 3.5 (operator 2026-11-18): terminal courtesy replies, nothing to answer: "I will definitely contact you should anything
# change(s)", "Please check back", "keep in touch", "best of luck with your search". No e-mail and no [njw-hold]; the
# check-in is 12 days after a contract / backup conversation (in case it falls through), else 21 (the price gap).
_COURTESY_CLOSE = re.compile(
    r"(?i)\b(?:i|we)(?:'ll|\s+will|\s+would)?\s+(?:definitely\s+|certainly\s+|surely\s+|be\s+sure\s+to\s+)?"
    r"(?:contact|reach\s+out\s+to|let|call|e-?mail|get\s+back\s+to)\s+you\b[^.?!]{0,40}?\b(?:should|if|when|in\s+case)\b"
    r"[^.?!]{0,40}?\bchang|\bplease\s+(?:do\s+)?check\s+back\b|\b(?:let'?s\s+|we'?ll\s+|please\s+)?keep\s+in\s+touch\b|"
    r"\b(?:best\s+of\s+luck|good\s+luck)\s+(?:with|in|on)\s+your\s+(?:home\s+)?search\b")
_COURTESY_NOT = re.compile(r"(?i)not\s+(?:at\s+all\s+)?interested|nonsense|other\s+agents?|wast(?:e|ing)\s+(?:of\s+)?(?:my|our)\s+time|"
                           r"went\s+(?:thru|through)|\$\s?\d|\b\d{3}(?:,\d{3})+\b|\b\d{3}k\b|\bavailable\b|"
                           r"\b(?:send|submit|make)\b[^.!]{0,25}\boffer\b|\bcall me\b|\bremove me\b|unsubscribe|"
                           r"stop e-?mailing|\bno more\b")


def courtesy_close(text: str) -> bool:
    """A short reply that only closes the conversation politely (see _COURTESY_CLOSE): no question, number, price talk,
    availability, stop request or hard-pass words."""
    body = " ".join(x.strip() for x in (text or "").splitlines() if x.strip())
    if not body or len(body) > 300 or "?" in body or _COURTESY_NOT.search(body):
        return False
    return bool(_COURTESY_CLOSE.search(body))


# "we will forward to the seller" (3.5): the agent passed it on; the follow-up is the 4th business day
_FORWARDING = re.compile(r"(?i)\b(?:forward(?:ed|ing)?|present(?:ed|ing)?|pass(?:ed|ing)?\s+(?:it\s+)?along|"
                         r"pass(?:ed|ing)?|share(?:d)?|send(?:ing)?)\s+(?:it|this|that|the\s+(?:e-?mail|offer|number|info)|"
                         r"your\s+(?:e-?mail|offer|number))?\s*(?:along\s+|over\s+|on\s+)?(?:to|with)\s+(?:the\s+|my\s+|our\s+)?"
                         r"(?:seller|owner|client)s?\b")


def deposit_line(lead: Lead | None, price: float | None = None) -> str:
    """3.4d (operator 2026-11-18): who the buyer is and the deposit, when the agent asks. The principal's name and postal
    address from My Setup, the tiered deposit (contracts.deposit_for) paid after attorney review."""
    from engine.contracts import deposit_for
    op = hc.operator()
    amount = price or (float(lead.offer_amount) if lead is not None and lead.offer_amount else 0) or (
        float((deal_numbers(lead) or {}).get("opening_offer") or 0) if lead is not None else 0)
    who = ", ".join(x for x in (op["name"], op["postal"]) if x) or "me"
    dep = hc.money(deposit_for(amount)) if amount else "$2,500 / $5,000 / $10,000 by price"
    state = cs.lead_state(lead)
    entity = ("a joint-venture entity I'm a member of" if not cs.assignable(state) else "my designated purchasing entity")
    return (f"The buyer is {who} (or {entity}, named {cs.named_before_words(state)}), and the deposit "
            f"is {dep}, {cs.deposit_terms(state)}.")


def counter_inquiry_sent(session: Session | None, lead_id: int | None) -> bool:
    """We already asked for their counter after a no to our written offer (once per lead, 3.3c)."""
    if session is None or lead_id is None:
        return False
    from db.models import InboundReply
    return any(str((a or {}).get("kind") or "") == "counter_inquiry" or "leave my" in str((a or {}).get("reply_text") or "")
               and "on the table" in str((a or {}).get("reply_text") or "") for a in session.scalars(
        select(InboundReply.analysis_json).where(InboundReply.lead_id == int(lead_id),
                                                 InboundReply.status.in_(("auto_sent", "approved")))))


def _business_days(d: date, n: int) -> date:
    for _ in range(n):
        d = _next_business(d)
    return d


def _next_business(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def wait_promise(text: str, now: datetime | None = None) -> WaitPromise | None:
    """A short reply that only promises an answer later ("I'll send you a response on Monday", "I'll get back to you
    tomorrow", "waiting to hear from the seller"), with no question, number, price talk, contract news or stop request.
    None for anything else, so the reader handles it as before."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    lines = [x for x in lines if not re.match(r"(sent from|get outlook|sent via|-{2,})", x, re.I)]
    body = " ".join(lines)
    if not body or len(body) > 400 or len(lines) > 6 or "?" in body:
        return None
    if _WAIT_NOT.search(body):
        return None
    if not _WAIT.search(body) and not (_SIGNOFF.fullmatch(lines[0].strip())
                                       and all(len(x) <= 70 for x in lines[1:])):
        return None
    today = (now or datetime.now()).date()
    m = _WAIT_DAY.search(body)
    word = (m.group(1) if m else "").lower()
    if word in ("today", "tonight", "end of day", "end of the day", "eod"):
        promised, label = today, "today"
    elif word == "tomorrow":
        promised, label = today + timedelta(days=1), "tomorrow"
    elif word in _DAYS or word in _DAY_SHORT:
        idx = _DAYS.index(word) if word in _DAYS else _DAY_SHORT[word]
        ahead = (idx - today.weekday()) % 7 or 7          # "Monday" said on a Monday = next Monday
        promised, label = today + timedelta(days=ahead), _DAYS[idx].title()
    elif word in ("this week", "end of week", "end of the week", "eow"):
        ahead = (4 - today.weekday()) % 7 if today.weekday() <= 4 else 4 - today.weekday() + 7
        promised, label = today + timedelta(days=ahead), "the end of the week"
    elif word in ("early next week", "after the weekend", "over the weekend"):
        promised, label = today + timedelta(days=(7 - today.weekday()) or 7), "early next week"
    elif word == "next week":
        promised, label = today + timedelta(days=(7 - today.weekday()) + 2), "next week"
    elif _FORWARDING.search(body):                           # 3.5: passed to the seller: the 4th business day
        promised, label = _business_days(today, 3), "after the seller sees it"
    else:                                                    # no day named: give them three business days
        promised, label = today, "soon"
        for _ in range(2):
            promised = _next_business(promised)
    follow = _next_business(promised)
    return WaitPromise(day=label, promised=promised, followup=datetime.combine(follow, datetime.min.time()).replace(
        hour=9, minute=30))


# Rule 1 (2026-11-16): showing / tenant-notice logistics on a deal that already has our offer.
_WALKTHROUGH = re.compile(r"(?i)\b\d+\s*(?:hours?|hrs?)'?\s*(?:of\s+)?notice\b|\bnotice (?:for|to) (?:the )?tenants?\b|"
                          r"\blet (?:us|you|them|everyone) in\b|\b(?:appts?|appointments?|showings?) on my calendar\b|"
                          r"\bschedule (?:a|the) (?:showing|walk ?through|visit|time to see)\b|"
                          r"\bwhen (?:do|would) you (?:want|like) to (?:see|walk|come|view)\b")
# "Any time this week" (2026-11-16, 63 Fixture Ave: the answer to our "what days and times work to see it?"): a short
# reply that only names when the house can be seen. Read on a live deal only, like _WALKTHROUGH.
_AVAILABILITY = re.compile(r"(?i)^\W*(?:hello|hi)?\W*(?:(?:it'?s |the house is |property is )?"
                           r"(?:available |open )?(?:any ?time|any day|whenever)(?: you(?:'d)? like| works)?"
                           r"(?: this| next)? ?(?:week(?:end)?|today|tomorrow|after \d|before \d)?)\b")


def _live_deal(session: Session, lead: Lead) -> bool:
    """An offer is on the table: our written number, an offer stage, or a human-only lock (engine/deal_locks.py)."""
    if lead.offer_amount or (lead.status_stage or "") in ("OFFER_SENT_TO_AGENT", "OFFER_MADE", "NEGOTIATING",
                                                           "UNDER_CONTRACT"):
        return True
    try:
        from engine import deal_locks as dl
        return bool(dl.warm(session, lead.id) or dl.locked(session, lead_id=lead.id))
    except Exception:                       # noqa: BLE001 - no lock state: treat as no deal
        return False


def _contract_status_discussed(session: Session, lead: Lead) -> bool:
    """An earlier agent reply on this lead was already read as under contract or a backup position."""
    if not lead.id:
        return False
    rows = session.scalars(select(Interaction.debrief_json).where(Interaction.lead_id == lead.id,
                                                                 Interaction.outcome == REPLY_OUTCOME))
    return any({"UNDER_CONTRACT", "BACKUP"} & set(((d or {}).get("intents")) or []) for d in rows)


# Rule 4 (2026-11-16, 47 Dummy St: "Seller can only take $485k with paying off the mtg"): a floor tied to the payoff.
_PAYOFF_FLOOR = re.compile(r"(?i)\bpay(?:ing|s)?\s*(?:off|of)\s+(?:the\s+|her\s+|his\s+|their\s+)?(?:mtg|mortgage|loan|"
                           r"liens?|bank)\b|\bwhat (?:she|he|they|the sellers?) owes?\b|"
                           r"\bcan only (?:take|accept|do|go (?:to|down to))\b|\b(?:rock )?bottom line\b|"
                           r"\bneeds? to (?:net|clear|walk away with)\b|\bcan'?t (?:go|take) (?:any )?(?:lower|less)\b")

_NO_EMAIL_NEGOTIATION = re.compile(r"\b(don'?t|do not|won'?t|will not|never)\s+(negotiate|discuss (offers|price|numbers))"
                                   r"\s+(via|by|over|through|on)\s+e-?mail\b", re.I)


def fact_check_issue(pf: Any) -> tuple[str, str] | None:
    """(kind, the pre-flight issue) when a fact from the agent must come before a price; a HOLD always needs one."""
    for issue in pf.issues:
        for rx, kind in FACT_CHECKS:
            if rx.search(issue):
                return kind, issue
    if pf.status == "HOLD":
        return "basics", (pf.issues[0] if pf.issues else "re-underwrite first")
    return None


def _doubt_ask(doubt: str) -> str:
    """The one fact that settles a certainty doubt, in the agent's words."""
    d = doubt.lower()
    if "living area" in d:
        return "the square footage (and the rent roll, if it's rented)"
    if "comparable" in d or "comps" in d or "after-repair" in d:
        return "the condition (roof, heating, kitchen, baths) and anything that sold nearby lately"
    if "unit" in d or "condo" in d:
        return "the unit count, the rents and recent sales of similar units"
    return "the square footage, the condition and the rents if it's rented"


def _fact_note(an: Analysis, kind: str, intents: set[str], st: str, first: str, op: dict[str, str], me: str,
               now: datetime | None) -> None:
    """A no-price answer: it answers what they asked (role, showing, call, backup), then asks for the one fact."""
    lead_in = []
    if "CALL_ME" in intents:
        lead_in.append("Thanks, I'll give you a call.")
    if "ASKS_ROLE" in intents:
        lead_in.append("I'm the buyer: an investor buying for myself or a partner investor, not a realtor, and I'm not "
                       "working with a buyer's agent.")
    if "BACKUP" in intents and len(lead_in) < 2:
        lead_in.append("Thanks, and yes, I'd be glad to be the backup.")
    if "ASKS_SHOWING" in intents and len(lead_in) < 2:
        lead_in.append("Yes, I'm interested; a few photos or a short video would help first, and "
                       + hc.walk_clause(video=False) + ".")
    if not lead_in:
        lead_in.append(f"Thanks for getting back to me on {st}.")
    ask = [x.format(st=st) for x in _FACT_ASK[kind]]
    close = ["I'll get you the written offer the same day."] if len(lead_in) + len(ask) < 3 else []
    an.reply_text, an.style = _compose(an.reply_subject, first, lead_in + ask + close, hc.footer_lines(op), op,
                                       hc.DETAILS)
    an.sms_text = f"Hi {first}, it's {me}. Thanks on {st}; before I send numbers, can you share {_FACT_SMS[kind]}?"
    an.followup_at = _call_slot(now) if "CALL_ME" in intents else _followup(now, 2)
    an.kind = "fact_check"


def _backup_context(session: Session, lead: Lead, intents: set[str]) -> bool:
    """They're under contract with someone else and we're the backup (said now, or in an earlier reply)."""
    if {"BACKUP", "UNDER_CONTRACT"} & intents:
        return True
    from db.models import InboundReply
    return any("BACKUP" in (r or []) for r in session.scalars(
        select(InboundReply.intents_json).where(InboundReply.lead_id == lead.id)))


def _when_words(w: WaitPromise) -> str:
    return w.day if w.day in ("today", "tomorrow", "soon", "next week", "early next week", "the end of the week") \
        else f"on {w.day}"


def analyze(session: Session, lead: Lead, text: str, *, now: datetime | None = None,
            agent: Contact | None = None) -> Analysis:
    """Read the reply, run the math, write the answer. Pure: nothing is written (record() does that). `agent` is the
    person who wrote (a colleague the listing agent handed the thread to), greeted by name; default the card's agent."""
    text = strip_history(text)                       # 3.5: only their words are classified
    parsed = parse_reply(text)
    f = lead_facts(lead)
    op = hc.operator()
    agent = agent or ao.agent_contact(lead)
    first = hc.first_name(agent.name) if agent and agent.name else "there"
    st = hc.street(f["address"])
    lstate = property_state(lead.property) if lead.property is not None else "NJ"      # the house's state: never NJ words elsewhere
    ncfg = _ncfg()
    nums = deal_numbers(lead) or {}
    me = " ".join(x for x in (op["first"], "with " + op["company"] if op["company"] else "") if x) or "an investor"
    an = Analysis(verdict="INFO", headline="", parsed=parsed, numbers=dict(nums), reply_subject=f"re: {st}")
    intents = parsed.intents
    sms_tail = ""

    if courtesy_close(text) and "OPT_OUT" not in intents:
        # 3.5 (operator 2026-11-18): "Please check back" / "keep in touch" / "best of luck with your search" / "I will
        # definitely contact you should anything change": no e-mail and no hold; a check-in only. Before the hard pass:
        # a polite good-luck with nothing else in it isn't a door slammed.
        intents.discard("HARD_PASS")
        intents.update({"ACK_WAIT", "COURTESY_CLOSE"})
        days = int(ncfg.get("courtesy_backup_days", 12)) if (_contract_status_discussed(session, lead) or {
            "UNDER_CONTRACT", "BACKUP"} & intents) else int(ncfg.get("courtesy_gap_days", 21))
        an.kind, an.verdict = "courtesy_close", "INFO"
        an.headline = f"COURTESY CLOSE: no e-mail; check back in {days} days"
        an.reply_text, an.sms_text = "", ""
        an.followup_at = _followup(now, days)
        an.actions = [f"No e-mail: a polite close. Check back {an.followup_at:%A %b %-d}."]
        an.stage_to = None
        return an

    if "HARD_PASS" in intents:
        # 2026-11-17 (27 Demo Ave, 9 N Example Ave): the door is closed in writing. No reply, no LOI, no follow-up;
        # record() marks the lead DEAD and human-only, and gmail_autopilot dismisses the row ("hard_pass").
        an.kind, an.verdict = "hard_pass_no_reply", "RED"
        an.headline = "HARD PASS: NO REPLY, LEAD MARKED DEAD"
        an.reply_text, an.sms_text, an.followup_at = "", "", None
        an.stage_to = LeadStage.DEAD
        an.actions = ["No reply: the agent closed the door. The lead is dead and human-only: nothing more goes to this "
                      "agent about this house, by itself or from a draft."]
        return an

    wait = wait_promise(text, ao._eastern(now))
    if wait is not None and "OPT_OUT" not in intents:
        # ack_wait_quietly (2026-11-15, Joy at 31 Fixture Pl): they promised an answer; nothing to send until then
        parsed.intents.add("ACK_WAIT")
        an.kind = "ack_wait"
        an.headline = f"WAITING: they'll get back to you {_when_words(wait)}; no e-mail"
        an.reply_text, an.sms_text = "", ""
        an.followup_at = wait.followup
        an.actions = [f"No e-mail: they promised an answer {_when_words(wait)}. If nothing arrives, follow up "
                      f"{wait.followup:%A %b %-d} at {wait.followup:%-I:%M %p}."]
        an.stage_to = None
        return an

    if "OPT_OUT" in intents:
        an.headline = "OPTED OUT"
        an.actions = ["No further messages to this agent; the number and e-mail go on the internal stop list when you save."]
        an.stage_to = None
        return an

    avail = bool(_AVAILABILITY.search(re.sub(r"\s+", " ", text or "").strip())) and len((text or "").strip()) < 220
    if (_WALKTHROUGH.search(text or "") or avail) and not parsed.counter_amount and not (
            intents & {"REJECT", "UNDER_CONTRACT", "SOLD", "NO_ASSIGNMENT", "PROOF_OF_FUNDS"}) and _live_deal(session, lead):
        # Rule 1 (operator 2026-11-16, 14 Example Ave: "I just need 24 hours notice for the tenants to let us in"): on a
        # live deal, showing / tenant-notice logistics get a scheduling answer, never a number or another LOI.
        parsed.intents.add("WALKTHROUGH_LOGISTICS")
        an.kind = "walkthrough_logistics"
        an.headline = "WALKTHROUGH LOGISTICS: CONFIRM A DAY, NO NUMBER"
        hours = re.search(r"\b(\d+)\s*(?:hours?|hrs?)'?\s*notice", text or "", re.I)
        notice = f"{hours.group(1)} hours notice for the tenant" if hours else "Giving notice for the walkthrough"
        from engine import virtual_inspector as vi       # the operator never attends: a partner / field inspector walks it
        walker = hc.VERIFIED_WALKER if vi.verified_walker(session, lead) else hc.WALKER
        sentences = ([f"Sounds great, {notice} works completely fine for us." if hours else
                      f"Sounds great, thank you. {notice} works completely fine for us.",
                      f"I'll confirm which day this week works best for the walkthrough, which {walker} will handle "
                      "on-site, so you have plenty of notice."]
                     if _WALKTHROUGH.search(text or "") else
                     ["Thanks, no problem at all.",
                      f"I'll confirm a day and time for the walkthrough, which {walker} will handle on-site, so you "
                      "have plenty of notice."])
        if "DEPOSIT_Q" in intents:
            sentences = sentences[:1] + [deposit_line(lead)] + sentences[1:2]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, [], op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Sounds good on the notice for {st}; I'll confirm a day this week." + sms_tail
        an.actions = ["Pick the walkthrough day with your buyer / partner, then tell Claude the day and time to send."]
        an.followup_at = _followup(now, 1)
        an.stage_to = None
        return an

    # risk buffers and the numbers they move
    buffer, why = risk_buffer(intents)
    if nums:
        nums["risk_buffer"], nums["risk_reasons"] = buffer, why
        # A risk found after our written offer doesn't lower it (no re-trading): the offer's own terms cover a found
        # tank or open permits (removed by the seller or escrowed); the buffer only trims a final not yet stated.
        nums["adjusted_walkaway"] = min(nums["mao_walkaway"], max(_floor100(nums["mao_walkaway"] - buffer),
                                                                 float(nums.get("last_offer") or 0)))
        nums["adjusted_buyer_max"] = _floor100(nums["buyer_max"] - buffer)
        an.numbers = nums
    risk_lines = _risk_lines(intents, lstate)
    if "TENANTS" in intents:
        an.actions.append("Record the occupancy as TENANT on the lead (occupancy control) so the FRFPA track and the "
                          "walkthrough notice follow the facts.")
    if "ESTATE" in intents:
        an.actions.append("Estate sale: ask which attorney holds the Letters from the Surrogate; the executor signs.")

    # proof of funds
    partner_summary = None
    if "POF_REQUEST" in intents:
        from engine import jv_partner_vault as vault
        partner_summary = vault.deal_partner_summary(session, lead)
        an.partner = partner_summary
        p = partner_summary.get("partner")
        if p and p.get("pof_verified") and p.get("pof_share_ok"):
            an.actions.append(f"Attach the proof of funds on file for {p['name']} (Vault, partner #{p['id']}).")
        elif p and p.get("pof_verified"):
            an.actions.append(f"Ask {p['name']} to send a fresh proof of funds letter for this address (they are verified "
                              "but have not cleared sharing the document).")
        else:
            calls = ", ".join(x["name"] for x in (partner_summary.get("call_now") or [])[:3]) or "the Vault's top targets"
            an.actions.append(f"No verified capital partner covers this deal yet: call your top matched buyers now "
                              f"({calls}) and open the JV Partner Vault (#/partners) to lock one in.")

    counter = parsed.counter_amount
    ref = max(float(ao.listing_gap(lead).get("list_price") or 0), float(nums.get("arv") or 0))
    if counter and ref and not 0.2 * ref <= counter <= 2.5 * ref:
        # "Over 20 Million Dollar Sales Volume" in a signature, a lot size, an MLS number: not a price for this house.
        an.warnings.append(f"Ignored {hc.money(counter)}: it isn't a price for this house (likely from a signature "
                           "or another listing). Check their message.")
        parsed.counter_amount, counter = None, None
        parsed.intents.discard("COUNTER")
    ask_now = float(ao.listing_gap(lead).get("list_price") or 0)
    if not counter and ask_now and full_price_asked(text):
        # "Full price": the seller's number is the asking price, stated plainly.
        counter = parsed.counter_amount = ask_now
        parsed.counter_explicit = True
        intents.add("COUNTER")
    elif not counter and ask_now and near_ask_asked(text):
        # "Near asking price": their number is about the ask, approximate (never stated plainly).
        counter = parsed.counter_amount = ask_now
        parsed.counter_explicit = False
        intents.add("COUNTER")
    frfpa_floor = nums.get("frfpa_floor")
    priced = bool(nums) and nums.get("verdict") not in NO_PRICE_VERDICTS and nums.get("mao_walkaway", 0) > 0

    # -- gates: no number we can give --------------------------------------------------------------------------
    written = float(lead.offer_amount or 0) or float(nums.get("last_offer") or 0)
    if "REJECT" in intents and written and not counter and not ({
            "UNDER_CONTRACT", "BACKUP", "COUNTER", "ACCEPT", "POF_REQUEST", "QUESTION", "OPT_OUT", "NO_ASSIGNMENT",
            "SOLD", "EXPIRED"} & intents) and _ncfg().get("counter_inquiry", True) and \
            not counter_inquiry_sent(session, lead.id):
        # 3.3c (operator 2026-11-18, 88 Pond Test Rd: "He will not be accepting your offer" after our written $203,000
        # got a beds / baths / sqft question): a no to a written offer never asks for facts. Once per lead: ask for their
        # counter and leave the written offer on the table; no new number, no LOI.
        days = int(ncfg.get("courtesy_gap_days", 21))
        an.kind, an.verdict = "counter_inquiry", "RED"
        an.headline = f"NO TO OUR {hc.money(written)}: ASK FOR THEIR COUNTER, LEAVE THE OFFER ON THE TABLE"
        nums.update({"our_counter": None, "fee_at_our_counter": None})
        sentences = ["Thanks for letting me know.",
                     "Is there a counter number the seller would consider for a clean, as-is cash close with no "
                     "inspection credits, or are they holding near asking?",
                     f"If we're too far apart right now, I'll leave my {hc.money(written)} cash offer on the table for "
                     "them in case anything changes."]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; is there a counter the seller would consider?" + sms_tail
        an.actions = [f"No new number: asked for their counter; {hc.money(written)} stays on the table. Check-in in "
                      f"{days} days."]
        an.followup_at = _followup(now, days)
        an.numbers = nums
        return an

    if ("DEPOSIT_Q" in intents or ("OFFERS_REP" in intents and not {"AVAILABLE", "BACKUP"} & intents)) and \
            not counter and not ({"REJECT", "UNDER_CONTRACT", "SOLD", "OPT_OUT", "EXPIRED"} & intents):
        # 3.4d / 3.3d (operator 2026-11-18): the buyer's name / address and the tiered deposit; a disclosed dual agent
        # paid solely by the seller, $0 from the buyer
        from engine.agent_outreach import DUAL_AGENT_LINE
        sentences = [f"Thanks for getting back to me on {st}."]
        if "OFFERS_REP" in intents:
            sentences.append(DUAL_AGENT_LINE)
        if "DEPOSIT_Q" in intents:
            sentences.append(deposit_line(lead))
        if len(sentences) < 3:
            sentences.append("What would the seller need to net for a clean, as-is cash close?" if not written else
                             "Let me know what else you need from me to keep it moving.")
        an.headline = ("BUYER INFO + DEPOSIT ANSWERED" if "DEPOSIT_Q" in intents else
                       "DUAL AGENCY: PAID BY THE SELLER ONLY, $0 FROM US")
        an.kind = "deposit_answer" if "DEPOSIT_Q" in intents else "dual_agent"
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences[:3], hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Answered your question on {st} by e-mail." + sms_tail
        an.actions = ["Answered in writing (buyer / deposit / representation)."] + an.actions
        an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
        return an
    from engine import preflight
    pf = preflight.check(lead)
    if nums and pf.status == "HOLD" and not ({"OPT_OUT", "UNDER_CONTRACT", "EXPIRED", "REJECT"} & intents):
        # The numbers can't be defended yet (wrong parcel match, failed comps, ...): no price goes out, ask instead.
        an.headline = "NUMBERS ON HOLD: " + (pf.issues[0] if pf.issues else "re-underwrite first")
        an.actions.insert(0, "Don't quote a price yet: " + "; ".join(pf.issues[:2]) + ". Call them or use this no-price note.")
        kind = (fact_check_issue(pf) or ("basics", ""))[0]
        _fact_note(an, kind, intents, st, first, op, me, now)
        return an
    if not nums:
        an.headline = "UNDERWRITE FIRST"
        an.actions.insert(0, "This lead has no valuation: run the underwriter before answering with a number.")
        sentences = ["Thanks for getting back to me on " + st + ".",
                     "I'm finishing my numbers on it and will have something in writing for you shortly.",
                     "Is the seller living there, or is it vacant or rented?"]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Thanks for the reply on {st}; numbers to follow shortly. Is it vacant or occupied?" + sms_tail
        return an
    if not priced or (frfpa_floor and counter and counter < frfpa_floor and nums.get("verdict") != "WORKABLE_82_PCT_FLOOR"):
        v = nums.get("verdict")
        if frfpa_floor and counter and counter < frfpa_floor:
            an.headline = f"BELOW THE FRFPA FLOOR: no offer under {hc.money(frfpa_floor)} on an owner-occupied foreclosure"
            an.actions.insert(0, "Owner-occupied foreclosure (FRFPA): the law sets the minimum at 82% of fair market value; "
                                 "confirm occupancy, then offer at the floor or refer the seller to a listing agent.")
        else:
            an.headline = {"SHORT_SALE_ONLY": "SHORT SALE ONLY: the payoff is above any investor price",
                           "EQUITY_RESCUE_REFERRAL": "REFER: a market sale nets this owner more than any investor offer",
                           "FRFPA_BLOCKED": "FRFPA: no compliant wholesale offer on this one",
                           "PASS": "PASS: the numbers do not leave room for a fee"}.get(v, f"NO PRICE ({v})")
            an.actions.insert(0, f"Valuation verdict {v}: do not quote a number; see the lead page for the track.")
        sentences = [f"Thanks for coming back to me on {st}.",
                     "I can't put a number on this one the way it sits, so I'd rather not waste the seller's time with a lowball.",
                     "If the situation changes, or if the seller would consider a short sale with the lender, I'm glad to take another look."]
        if "SHORT_SALE" in intents or v == "SHORT_SALE_ONLY":
            sentences[2] = ("If the lender is open to a short sale I'll put a cash offer in writing for you to submit; the "
                            "negotiation with the bank stays with you and the seller's attorney.")
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Thanks for the reply on {st}; I can't make a number work on this one as it sits." + sms_tail
        an.followup_at = _followup(now, int(ncfg.get("drip_days", 14)))
        return an

    adj_walk, adj_max = nums["adjusted_walkaway"], nums["adjusted_buyer_max"]
    ceiling = operator_ceiling(lead)
    if ceiling:
        adj_walk = min(adj_walk, ceiling)             # the operator's verified contract price is a hard ceiling (audit 2026-11-19)
        nums["adjusted_walkaway"] = adj_walk
    last_offer = nums.get("last_offer") or nums.get("opening_offer")
    rehab, taxes, carry = nums.get("rehab_total") or nums["repairs"], nums.get("taxes_held") or 0, (nums.get("carry") or 0) + (nums.get("capital_cost") or 0)
    months = nums.get("holding_months", 6)
    cost_line = (f"about {hc.money(rehab)} of work, {hc.money(taxes)} in taxes and {hc.money(carry)} to carry and finance it "
                 f"for {months} months" if taxes else f"about {hc.money(rehab)} of work plus carrying costs for {months} months")

    tenant_lines = tenants_in_place(session, lead, intents)

    def priced_reply(price: float, sentences: list[str], extra: list[str]) -> None:
        two = [tenant_option_line(price)] if tenant_lines else []
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences,
                                           _terms(price, f, op, extra + two + risk_lines, session, lead.id), op)

    # -- a number from them -------------------------------------------------------------------------------------
    if counter:
        c = float(counter)
        if frfpa_floor and c < frfpa_floor:
            c = float(frfpa_floor)
            an.warnings.append(f"their {hc.money(counter)} is below the FRFPA floor; the law makes {hc.money(frfpa_floor)} the minimum")
        an.stage_to = LeadStage.NEGOTIATING
        fee_at_counter = _floor100(adj_max - c)
        nums.update({"counter": c, "fee_at_counter": fee_at_counter})
        econ = qp.counter_economics(c, arv=nums["arv"], repairs=nums["repairs"], annual_taxes=nums.get("annual_taxes"),
                                    buyer_max=adj_max)
        nums.update({k: econ[k] for k in ("buyer_profit_at_max", "buyer_roi_at_max", "buyer_profit_if_paid_counter",
                                          "buyer_roi_if_paid_counter")})
        if c <= adj_walk:
            an.verdict, an.headline = "GREEN", f"ACCEPT & LOCK UP NOW: {hc.money(c)} leaves a {hc.money(fee_at_counter)} fee"
            # An accepted number is final (2026-11-03): say what the valuation couldn't verify before it goes in writing.
            from engine.offer_math import certainty_issues
            for issue in certainty_issues(lead, session):
                an.warnings.append(f"Before you accept, confirm: {issue}")
            an.actions = [f"Send the written offer at {hc.money(c)} today (Interested button: the LOI runs through the gates).",
                          cs.contract_paper_action(lstate),
                          f"Line up the matched buyer or JV partner for the walkthrough {cs.walk_after_words(lstate)}."] + an.actions
            sentences = [f"{hc.money(c)} works.",
                         f"I'll send the written offer at that number today, {cs.contract_paper_words(lstate)}.",
                         f"We'll need one walkthrough during the inspection period, which {hc.WALKER} can do, and that's it."]
            priced_reply(c, sentences, [])
            an.sms_text = f"Hi {first}, it's {me}. {hc.money(c)} works on {st}; written offer coming today." + sms_tail
            an.followup_at = ao._eastern(now)
        else:
            # One move only (2026-11-03: offers are final and on the record): our counter IS the best and final.
            x = adj_walk
            final_said = bool(last_offer and float(last_offer) >= adj_walk and nums.get("last_offer"))
            from engine.offer_math import _cfg as _firm_cfg, certainty_issues
            doubts = [] if nums.get("last_offer") or _backup_context(session, lead, intents) \
                or not _firm_cfg().get("enforce", True) else certainty_issues(lead, session)
            from engine import deal_locks as _dl
            ask_v = float(nums.get("ask") or 0)
            firm_at_ask = bool(ask_v) and c >= 0.99 * ask_v and _ncfg().get("polite_close_at_ask", True)
            repeat = _dl.ceiling_sent(session, lead.id) and _ncfg().get("polite_close_at_ask", True)
            payoff_floor = bool(_PAYOFF_FLOOR.search(text or "")) and _ncfg().get("polite_close_at_ask", True) and \
                adj_walk < float(ncfg.get("counter_within_pct", 0.92)) * c
            bp = ballpark_numbers(session, lead) if (payoff_floor or firm_at_ask) and not repeat and \
                not nums.get("last_offer") and not _backup_context(session, lead, intents) else None
            if bp:
                # 3.3c (operator 2026-11-18): a seller floor above our reach gets the one 3-line ballpark, never a
                # zero-number refusal (once per lead; no LOI, no written offer)
                days = int(ncfg.get("courtesy_gap_days", 21))
                an.kind, an.verdict = "ballpark", "RED"
                an.headline = f"SELLER AT {hc.money(c)}: ONE BALLPARK AROUND {hc.money(bp['final'])}"
                nums.update({"our_counter": None, "fee_at_our_counter": None, "ballpark": bp["final"]})
                sentences = [f"Thanks for letting me know where the seller needs to be on {st}.", ballpark_sentence(bp)]
                an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
                an.sms_text = (f"Hi {first}, it's {me}. My as-is cash number on {st} lands around "
                               f"{hc.money(bp['final'])}." + sms_tail)
                an.actions = [f"One ballpark sent (not an offer); check-in in {days} days."] + an.actions
                an.followup_at = _followup(now, days)
                an.numbers = nums
                return an
            if payoff_floor and not (firm_at_ask or repeat):
                firm_at_ask = True                  # Rule 4: a hard seller floor above our reach = the polite close
            if (firm_at_ask or repeat) and not _backup_context(session, lead, intents):
                # Firm at the ask, or our ceiling is already in writing (operator 2026-11-14): the short polite close,
                # no number and no repair math; never the ceiling a second time (Rule C).
                days = int(ncfg.get("far_apart_days", 30))
                an.verdict, an.headline = "RED", (f"FIRM AT {hc.money(c)}: POLITE CLOSE, NO NUMBER" if firm_at_ask else
                                                  f"OUR CEILING IS ALREADY IN WRITING: POLITE CLOSE AT {hc.money(c)}")
                nums.update({"our_counter": None, "fee_at_our_counter": None})
                sentences = ["Understood, thank you for letting me know!",
                             f"My as-is cash numbers don't reach {hc.money(c)} right now, but if the seller's plans "
                             "change down the road, please keep me in mind."]
                an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
                an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; if the seller's plans change, please keep me in mind." + sms_tail
                an.actions = [f"No number sent: they're at {hc.money(c)}, your final is {hc.money(adj_walk)}. "
                              f"Check-in set for {days} days."] + an.actions
                an.followup_at = _followup(now, days)
            elif doubts and adj_walk >= float(ncfg.get("state_ceiling_min_pct", 0.80)) * c:
                # Their number is above our final, and our own number still needs a check (no living area on record, old
                # comps): a best-and-final or ceiling in writing could be wrong either way (2026-11-05: 114 Example Ave,
                # "Full price" drafted as "hold at $499K" on a house the call sheet said to agree nothing on). Facts first.
                ask = _doubt_ask(doubts[0])
                an.verdict, an.headline = "RED", f"THEIR {hc.money(c)} IS ABOVE YOUR FINAL: FACTS FIRST, NO NUMBER ({doubts[0][:60]})"
                nums.update({"our_counter": None, "fee_at_our_counter": None})
                sentences = [f"Thanks for the number on {st}.",
                             f"Before I put anything in writing I want to get it right: could you send me {ask}?",
                             "With that I'll tell you honestly where I can be."]
                an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
                an.sms_text = f"Hi {first}, it's {me}. Thanks on {st}; could you send {ask} so I can firm up my number?" + sms_tail
                an.actions = [f"No number in writing yet: {doubts[0]}. Their {hc.money(c)} is above your final "
                              f"({hc.money(adj_walk)})."] + an.actions
                an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
            elif x > 0 and not final_said and x >= float(ncfg.get("counter_within_pct", 0.92)) * c:
                an.verdict, an.headline = "YELLOW", f"BEST AND FINAL AT {hc.money(x)} (keeps a {hc.money(_floor100(adj_max - x))} fee)"
                nums.update({"our_counter": x, "fee_at_our_counter": _floor100(adj_max - x)})
                sentences = [f"I've gone back over my numbers carefully, and {hc.money(c)} is more than I can pay as-is.",
                             f"My best and final is {hc.money(x)} cash, as-is, with a quick close.",
                             "If that works for the seller I'll send the written offer today."]
                priced_reply(x, sentences, [])
                an.sms_text = f"Hi {first}, it's {me}. My best and final on {st} is {hc.money(x)} cash, as-is; details by e-mail." + sms_tail
                an.actions = [f"Best and final at {hc.money(x)}: nothing above it, ever."] + an.actions
                an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
            elif adj_walk < float(ncfg.get("state_ceiling_min_pct", 0.80)) * c and not nums.get("last_offer"):
                # Far apart and we never put a number in writing: naming a ceiling this far under theirs reads as a
                # lowball and ends the thread (2026-11-03). No number; keep the door open and check back in a month.
                # (Once an offer is on the record, restating the ceiling is consistent, not an insult.)
                days = int(ncfg.get("far_apart_days", 30))
                an.verdict, an.headline = "RED", f"TOO FAR APART AT {hc.money(c)} (our final {hc.money(adj_walk)}): NO NUMBER, CHECK BACK IN {days} DAYS"
                nums.update({"our_counter": None, "fee_at_our_counter": None})
                sentences = ["Understood, thank you for letting me know!",
                             f"My as-is cash numbers don't reach {hc.money(c)} right now, but if the seller's plans change "
                             "down the road, please keep me in mind."]
                if _backup_context(session, lead, intents):
                    sentences = ["Understood, thanks for letting me know where it stands.",
                                 "If the current deal falls through, let me know and I'll put a clean cash offer together "
                                 "the same day."]
                    an.headline = f"TOO FAR APART (UNDER CONTRACT AT {hc.money(c)}): NO NUMBER, CHECK BACK LATER"
                an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
                an.sms_text = f"Hi {first}, it's {me}. Thanks on {st}; I'm too far from {hc.money(c)} as-is. OK if I check back in a few weeks?" + sms_tail
                an.actions = [f"No number sent (our final {hc.money(adj_walk)} is under {float(ncfg.get('state_ceiling_min_pct', 0.80)):.0%} "
                              f"of their {hc.money(c)}). Check-in set for {days} days."] + an.actions
                an.followup_at = _followup(now, days)
            else:
                an.verdict, an.headline = "RED", f"HOLD FIRM AT {hc.money(adj_walk)} / SET {int(ncfg.get('drip_days', 14))}-DAY DRIP"
                nums.update({"our_counter": adj_walk, "fee_at_our_counter": _floor100(adj_max - adj_walk)})
                sentences = [f"Thanks for the number; {hc.money(c)} is more than my as-is cash numbers allow.",
                             f"My ceiling is {hc.money(adj_walk)} cash, as-is, and I'll leave that on the table for the seller.",
                             "If anything changes in the next couple of weeks I'm one e-mail away."]
                if _backup_context(session, lead, intents):
                    # They're under contract at that number with someone else: stay the clean backup, no chasing.
                    sentences = ["Understood, thanks for letting me know where it stands.",
                                 f"{hc.money(c)} is past what I can pay as-is, so I'll stay in the backup "
                                 f"spot: my ceiling is {hc.money(adj_walk)} cash, as-is, with no financing or appraisal "
                                 "contingency.",
                                 "If the current deal falls through, I can move fast."]
                    an.headline = f"BACKUP AT {hc.money(adj_walk)}: they're under contract at {hc.money(c)}"
                priced_reply(adj_walk, sentences, [])
                an.sms_text = f"Hi {first}, it's {me}. {hc.money(c)} is past me on {st}; my ceiling is {hc.money(adj_walk)} cash, as-is." + sms_tail
                an.actions = [f"Hold at {hc.money(adj_walk)}; the drip follow-up is scheduled."] + an.actions
                an.followup_at = _followup(now, int(ncfg.get("drip_days", 14)))
        if "HIGHEST_AND_BEST" in intents:
            an.warnings.append("Bidding war: never above the walk-away, whatever the other offers are.")
        return an

    # -- no number from them ------------------------------------------------------------------------------------
    if "HIGHEST_AND_BEST" in intents and not nums.get("last_offer") and not _backup_context(session, lead, intents):
        # "We have a few offers" with nothing of ours in writing yet (2026-11-06, 4 Placeholder Ter): a written best and
        # final is only for a firm number. An ask-first house, or one whose own number still needs a check (no living
        # area, old comps), gets the fact or the seller's number first, never a guess in writing.
        from engine.offer_math import _cfg as _firm_cfg, certainty_issues, firm_offer
        if _firm_cfg().get("enforce", True):
            doubts = certainty_issues(lead, session)
            if doubts or firm_offer(lead, session).tier != "firm":
                why = doubts[0] if doubts else "an ask-first house"
                an.verdict, an.headline = "INFO", f"MULTIPLE OFFERS: FACTS FIRST, NO NUMBER ({why[:60]})"
                nums.update({"our_counter": None, "fee_at_our_counter": None})
                need = (f"could you send me {_doubt_ask(doubts[0])}?" if doubts else
                        "what would the seller need to net to pick a clean cash, as-is offer?")
                sentences = [f"Thanks for the heads-up on the other offers on {st}.",
                             f"Before I put a number in writing I want to get it right: {need}",
                             "With that I can send a written cash, as-is offer quickly."]
                try:
                    from engine.gmail_autopilot import asked_net_before
                    asked = bool(lead.id) and asked_net_before(session, lead.id)
                except Exception:                  # noqa: BLE001 - no history: ask as before
                    asked = False
                if asked and not doubts:
                    # Rule 2 (2026-11-16, 4 Placeholder Ter: "provide your best offer ... we hv several offers" right after
                    # our net question): never the net question twice; no number, and the door left open.
                    an.headline = "MULTIPLE OFFERS: STEP ASIDE, NO NUMBER (we already asked the seller's net)"
                    need = "if the offers you have fall through, I can put a clean cash offer in writing quickly."
                    sentences = [f"Thanks for the update on {st}.",
                                 "With several offers in, I don't want to send a number that can't compete with them.",
                                 "If those fall through, or the seller wants a clean cash backup, I can put an as-is "
                                 "offer in writing quickly."]
                an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
                an.sms_text = f"Hi {first}, it's {me}. Thanks on {st}; {need}" + sms_tail
                an.actions = [f"No number in writing yet ({why}); several offers are in. Never above the walk-away "
                              f"({hc.money(adj_walk)})."] + an.actions
                an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
                return an
    if "HIGHEST_AND_BEST" in intents:
        price = adj_walk if not (last_offer and last_offer >= adj_walk) else float(last_offer)
        an.verdict, an.headline = "YELLOW", f"BEST AND FINAL AT {hc.money(price)}"
        an.stage_to = LeadStage.NEGOTIATING
        nums.update({"our_counter": price, "fee_at_our_counter": _floor100(adj_max - price)})
        sentences = [f"My best and final is {hc.money(price)} cash, as-is, no mortgage or appraisal contingency, closing in "
                     f"about {int((settings().get('outreach', {}) or {}).get('fast_close_days', 21))} days.",
                     "You may have bigger numbers; mine comes with no financing risk and no repair requests.",
                     "Either way, thanks for running it by the seller."]
        priced_reply(price, sentences, [])
        an.sms_text = f"Hi {first}, it's {me}. Best and final on {st}: {hc.money(price)} cash, as-is, quick close." + sms_tail
        an.actions = [f"Best and final sent at {hc.money(price)}; nothing above the walk-away."] + an.actions
        an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
        return an
    if "ACCEPT" in intents and not nums.get("last_offer"):
        # Nothing of ours is in writing, so "accepted" can't be our number (2026-11-15, 75 Example Hwy: "it's already been
        # discussed and accepted" was the agent's deal with a tenant-buyer; the desk had headlined "THEY ACCEPTED
        # $370,000: LOCK UP NOW" from an opening offer it never sent). It waits for a person instead.
        intents.discard("ACCEPT")
        an.warnings.append("'accepted' with no offer of ours in writing: not an acceptance of our number")
    if "ACCEPT" in intents:
        price = float(last_offer)
        an.verdict, an.headline = "GREEN", f"THEY ACCEPTED {hc.money(price)}: LOCK UP NOW"
        an.stage_to = LeadStage.NEGOTIATING
        nums.update({"counter": price, "fee_at_counter": _floor100(adj_max - price)})
        an.actions = [f"Send the written offer at {hc.money(price)} today and ask for the seller's contract"
                      + (" with the attorney-review rider." if lstate == "NJ" else f" ({cs.contract_paper_words(lstate)}).")
                      , "Open the closing file once the contract is signed"
                      + (" (attorney review starts)." if lstate == "NJ" else ".")] + an.actions
        sentences = ["Great, let's get it signed.",
                     (f"I'll send the written offer at {hc.money(price)} today on your contract with a short attorney-review "
                      "rider so attorney review can start." if lstate == "NJ" else
                      f"I'll send the written offer at {hc.money(price)} today {cs.contract_paper_words(lstate)}."),
                     cs.coordinate_question(lstate)]
        priced_reply(price, sentences, [])
        an.sms_text = f"Hi {first}, it's {me}. Great news on {st}; the written offer at {hc.money(price)} comes today." + sms_tail
        an.followup_at = ao._eastern(now)
        return an
    if "EXPIRED" in intents:
        an.headline = "LISTING EXPIRED: the owner may still sell"
        an.actions = ["The agent no longer has it listed. If the owner's mailing address is on the lead, a letter goes "
                      "out from Inspector & Mail; check back in 30 days in case it relists."] + an.actions
        sentences = ["Thanks for letting me know.",
                     "If the owner still wants to sell, I'm glad to put an as-is cash offer in writing, so feel free to "
                     "pass along my number.",
                     "And if it comes back on the market, I'd appreciate a heads-up."]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Thanks on {st}; if the owner still wants to sell I'm glad to make an offer." + sms_tail
        an.followup_at = _followup(now, 30)
        return an
    if "UNDER_CONTRACT" in intents:
        an.headline = "OFF THE TABLE FOR NOW: under contract"
        an.actions = [f"Check back in {int(ncfg.get('under_contract_days', 45))} days; deals fall out of {cs.fall_out_actions_words(lstate)}."] + an.actions
        # "my number is still good" only when a number went out (2026-11-10, 29 W Example St: no offer had been sent)
        sentences = ["Understood, and congratulations on getting it under contract.",
                     f"If it falls out in {cs.fall_out_words(lstate)} I'd appreciate the first call; my number is still good."
                     if lead.offer_amount else
                     f"If it falls out in {cs.fall_out_words(lstate)} I'd appreciate the first call, and I can put an as-is "
                     "cash offer in writing the same day.",
                     "Thanks for letting me know."]
        if _contract_status_discussed(session, lead):
            # 2026-11-16 (88 W Specimen Ave): the contract status was already covered in this thread; a second
            # "congratulations" (after the agent had corrected us) reads as a bot. Never twice.
            an.headline = "CONTRACT STATUS ALREADY COVERED: NO CONGRATULATIONS"
            sentences = ["Thanks for clarifying.",
                         "If it doesn't end up signed, or the seller would like a clean backup, I can put an as-is cash "
                         "offer in writing the same day."]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; if it falls out of contract I'd love the first call." + sms_tail
        an.followup_at = _followup(now, int(ncfg.get("under_contract_days", 45)))
        return an
    if "POF_REQUEST" in intents and "AVAILABLE" not in intents and not (
            ((partner_summary or {}).get("partner") or {}).get("pof_verified")):
        # 2026-11-09: no verified capital partner, so no letter is coming. The old draft promised one ("I'm getting the
        # proof of funds letter together now"): untrue (Consumer Fraud Act). The honest answer goes out by itself and
        # asks for the facts a number needs, so the thread keeps moving in writing.
        # 2026-11-10: and no volunteered weakness either ("I don't have a proof-of-funds letter today" read as "can't
        # close"). The process is stated, which is true: proof of funds comes with the signed contract (ours or the
        # disclosed assignee's) and the seller's attorney confirms it during attorney review.
        on_table = float(lead.offer_amount or 0) or float(nums.get("last_offer") or 0)   # written, never the opening
        if on_table or ballpark_sent(session, lead.id):
            # 2.3 (2026-11-18, 14 Example Ave: "Please send proof of funds" after the seller accepted $470,000 got "confirm
            # the square footage ... so I can put a number in writing"): with an offer already on the table the POF ask
            # is acknowledged for that offer / contract, never a facts question
            an.headline = "PROOF OF FUNDS FOR THE OFFER ON THE TABLE"
            sentences = ["Thanks, understood.",
                         f"Proof of funds comes with the signed contract, and {cs.pof_confirm_words(lstate)}"
                         + (f"; the {hc.money(on_table)} cash offer stands as written." if on_table else "."),
                         "Send the draft contract over whenever it's ready."]
            an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
            an.sms_text = f"Hi {first}, it's {me}. Proof of funds comes with the signed contract on {st}." + sms_tail
            an.actions = ["They asked for proof of funds on an offer already on the table: answered without new "
                          "questions. Send a real letter only when one is on file (the Vault)."] + an.actions
            an.followup_at = _followup(now, 2)
            return an
        an.headline = "PROOF OF FUNDS AT CONTRACT: FACTS FIRST"
        sentences = ["Fair question.",
                     "I'm buying as a principal: proof of funds comes with the signed contract, from me or my investment "
                     f"partner, and {cs.pof_confirm_words(lstate)}.",
                     f"Could you confirm the square footage and the main condition items on {st} (roof, heating, kitchen, "
                     "baths, any oil tank) so I can put a number in writing?"]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = (f"Hi {first}, it's {me}. Proof of funds comes with the signed contract; could you send the sqft "
                       f"and condition on {st}?" + sms_tail)
        an.actions = ["Answered in writing: proof of funds at contract (ours or the assignee's), confirmed in attorney "
                      "review; no fund or partner is claimed. When a capital partner's letter is on file (the Vault), "
                      "the offer can say so."] + an.actions
        an.followup_at = _followup(now, 3)
        return an
    if "POF_REQUEST" in intents and "AVAILABLE" not in intents:
        an.headline = "SEND PROOF OF FUNDS"
        p = (partner_summary or {}).get("partner")
        have = bool(p and p.get("pof_verified"))
        price = float(last_offer) if last_offer else None
        sentences = ["Happy to.",
                     ("Proof of funds from my capital partner is attached." if have and p.get("pof_share_ok") else
                      f"Proof of funds comes with the signed contract, and {cs.pof_confirm_words(lstate)}."),
                     (f"The offer stands at {hc.money(price)} cash, as-is, with a quick close." if price else
                      "The written offer can go over with it the same day.")]
        if price:
            priced_reply(price, sentences, [])
        else:
            an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Proof of funds for {st} is on its way by e-mail." + sms_tail
        an.followup_at = _followup(now, 1)
        return an
    if "AVAILABLE" in intents or "BACKUP" in intents:
        an.verdict = "GREEN"
        an.headline = ("SEND A BACKUP OFFER NOW (Touch 2)" if "BACKUP" in intents else "SEND THE OFFER NOW (Touch 2)")
        an.stage_to = LeadStage.CONTACTED
        packet = ao.build_packet(lead, agent=agent, generate_loi=False, session=session,
                                 reply_flags=set(intents) | {"ANSWERED"}) if agent else None
        fact = fact_check_issue(pf)
        if packet is not None and packet.kind == "offer" and fact:
            kind, issue = fact
            an.verdict, an.headline = "INFO", f"CONFIRM THE FACTS FIRST: {issue}"
            an.actions = [f"No price yet ({issue}). This no-price note answers them and asks for exactly that; when they "
                          f"answer, check the numbers, then send the offer (`gmail --send-offer {lead.id}`)."] + an.actions
            if "CALL_ME" in intents:
                an.actions.insert(0, "They asked for a call: call at the follow-up time (it's on your calendar).")
            _fact_note(an, kind, intents, st, first, op, me, now)
            an.numbers = dict(nums, fact_check=kind)
            return an
        an.kind = "touch2" if packet is not None and packet.kind == "offer" else ""
        if packet is not None:
            an.reply_subject, an.reply_text, an.sms_text = packet.subject, packet.email_body, packet.sms_text
            an.style = hc.lint(packet.email_body)
            an.actions = [("They answered: the priced note is ready on the deal card; send it today." if packet.kind == "offer"
                           else "They answered: ask who lives there first (the occupancy decides the FRFPA rules); the "
                                "no-price inquiry is ready on the deal card.")] + an.actions
            if packet.warnings:
                an.warnings.extend(packet.warnings)
        an.followup_at = (_call_slot(now) if "CALL_ME" in intents else ao._eastern(now))
        if "CALL_ME" in intents:
            an.actions.insert(0, "They asked for a call: the written numbers go first, then call them at the follow-up time "
                                 "(it is on your calendar).")
        return an
    others = (["And yes, please send me the others: I buy houses that need work, as-is, and with the address and price "
               "I'll get back to you the same day."] if "OTHER_LISTINGS" in intents else [])
    if others:
        an.actions.insert(0, "They offered other listings: mark them as a VIP agent (sealed note {\"vip_agent\": "
                             "<their e-mail>}) so the addresses they send are priced.")
    ask = nums.get("ask")
    if "REJECT" in intents and not nums.get("last_offer") and ask and \
            adj_walk < float(ncfg.get("state_ceiling_min_pct", 0.80)) * float(ask):
        # We never named a price (ask-first) and our final is far under the ask: a number now would read as a lowball.
        days = int(ncfg.get("far_apart_days", 30))
        an.verdict, an.headline = "RED", f"NOT NOW: NO NUMBER, CHECK BACK IN {days} DAYS"
        sentences = ["Understood, and thanks for the quick answer.",
                     f"If the seller's thinking changes I can close cash, as-is, with no financing contingency; mind if I "
                     f"check back in about {days} days?"] + others
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; OK if I check back in a few weeks?" + sms_tail
        an.actions = [f"No number sent; check-in set for {days} days."] + an.actions
        an.followup_at = _followup(now, days)
        return an
    from engine import deal_locks as _dl
    if "REJECT" in intents and ask and _ncfg().get("polite_close_at_ask", True) and not _backup_context(
            session, lead, intents) and (nums.get("last_offer") or _dl.ceiling_sent(session, lead.id)):
        # A no after our number is already in writing (operator 2026-11-14, Rule C): the short polite close, never the
        # ceiling again. (A plain no after a written offer is usually parked with no reply at all: gmail_autopilot.)
        days = int(ncfg.get("far_apart_days", 30))
        an.verdict, an.headline = "RED", f"NOT NOW: OUR NUMBER IS ALREADY IN WRITING, NO REPEAT (check back in {days} days)"
        nums.update({"our_counter": None, "fee_at_our_counter": None})
        sentences = ["Understood, thank you for letting me know!",
                     f"My as-is cash numbers don't reach {hc.money(ask)} right now, but if the seller's plans change "
                     "down the road, please keep me in mind."] + others
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; if the seller's plans change, please keep me in mind." + sms_tail
        an.actions = [f"No number repeated; check-in set for {days} days."] + an.actions
        an.followup_at = _followup(now, days)
        return an
    if "REJECT" in intents:
        an.verdict, an.headline = "RED", f"HOLD AT {hc.money(adj_walk)} / SET {int(ncfg.get('drip_days', 14))}-DAY DRIP"
        nums.update({"our_counter": adj_walk, "fee_at_our_counter": _floor100(adj_max - adj_walk)})
        sentences = ["Understood, thank you for letting me know!",
                     f"The most my as-is cash numbers allow is {hc.money(adj_walk)}, with no financing contingency.",
                     "If the seller's plans change down the road, please keep me in mind."]
        if others:
            sentences[-1:] = others
        if _backup_context(session, lead, intents):
            sentences = ["Understood, thanks for letting me know.",
                         f"If the current deal falls through, my ceiling is {hc.money(adj_walk)} cash, as-is, with no "
                         "financing or appraisal contingency, and I can move fast."] + others
            an.headline = f"BACKUP AT {hc.money(adj_walk)}: they turned it down for now"
        priced_reply(adj_walk, sentences, [])
        an.sms_text = f"Hi {first}, it's {me}. Understood on {st}; my ceiling stays {hc.money(adj_walk)} cash, as-is, if anything changes." + sms_tail
        an.actions = ["Hold; the drip follow-up is scheduled."] + an.actions
        an.followup_at = _followup(now, int(ncfg.get("drip_days", 14)))
        return an
    if _ASKS_MAX.search(text or "") and adj_walk:
        # "What is your max?" (Juliet, 2026-11-04, after our "too far apart"): the honest answer is the best and final,
        # once; asking for their number again would ignore the question. Priced, so it waits for the operator.
        an.verdict, an.headline = "YELLOW", f"THEY ASKED YOUR MAX: BEST AND FINAL {hc.money(adj_walk)}"
        nums.update({"our_counter": adj_walk, "fee_at_our_counter": _floor100(adj_max - adj_walk)})
        sentences = ["Fair question.",
                     f"As-is, my max on {st} is {hc.money(adj_walk)} cash, with no financing or appraisal contingency "
                     "and a quick close.",
                     "If the seller can work with that, I'll send the written offer the same day."]
        priced_reply(adj_walk, sentences, [])
        an.sms_text = f"Hi {first}, it's {me}. My max on {st} is {hc.money(adj_walk)} cash, as-is." + sms_tail
        an.actions = [f"Their question was your max: {hc.money(adj_walk)} is the best and final, nothing above it."] + an.actions
        an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
        return an
    if "CALL_ME" in intents and not counter:
        # 2026-11-09 (the operator: "do not leave leads stalled waiting for me to make phone calls"): a call request is
        # answered in writing by itself. An agent who won't negotiate by e-mail gets a request for a call window.
        no_email = bool(_NO_EMAIL_NEGOTIATION.search(text or ""))
        an.headline = "CALL REQUEST: ANSWERED IN WRITING"
        if no_email:
            sentences = ["Understood, and thanks for being direct about how you work.",
                         "I'm tied up in meetings and property reviews most of the day, so I'd like to set up a short "
                         "call at a time that suits you: what's a good window this week?",
                         "If it's easier, the seller's as-is bottom line and any big repair items would help me come "
                         "prepared, but I'm glad to cover it all by phone."]
        elif hc.email_only():
            # email-first week: no call promised, no text; the questions the call would have asked, by e-mail
            sentences = [f"Thanks for getting back to me on {st}.", hc.EMAIL_ONLY_LINE,
                         "What did you want to go over, and where does the seller need to be for a clean as-is cash "
                         "close?"]
        else:
            sentences = [f"Thanks for getting back to me on {st}.",
                         "I'm tied up in meetings and property reviews most of the day, so e-mail or text is the fastest "
                         "way to reach me.",
                         "What's the seller's realistic as-is bottom line, and are there any big items I should know about "
                         "(roof, heating or AC, an oil tank, tenants)? If it's a number I can do, I'll put my written "
                         "offer in front of you the same day."]
        an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
        an.sms_text = f"Hi {first}, it's {me}. I'm tied up in meetings most of the day; e-mail or text is fastest. What's the seller's bottom line on {st}?" + sms_tail
        an.actions = ["They asked for a call: answered in writing (you're busy most of the day). Call if you want to; the "
                      "thread keeps moving by e-mail either way."] + an.actions
        an.followup_at = _followup(now, 2)
        return an
    # a question, or nothing we could classify
    an.headline = "ANSWER THEM, THEN ASK FOR A NUMBER"
    sentences = ["I'm an investor buying for myself or a partner investor, and I'm not working with a buyer's agent.",
                 f"Happy to answer anything about how I work; the written offer on {st} can go over today if the seller wants "
                 "to see a number.",
                 "What would help most?"]
    an.reply_text, an.style = _compose(an.reply_subject, first, sentences, hc.footer_lines(op), op, hc.DETAILS)
    an.sms_text = f"Hi {first}, it's {me}. Happy to answer anything on {st}; want me to send the written offer today?" + sms_tail
    an.actions = ["Answer their question; when they say it's available, Touch 2 (the offer) is ready on the card."] + an.actions
    an.followup_at = _followup(now, int(ncfg.get("yellow_followup_days", 2)))
    return an


# -- persistence --------------------------------------------------------------------------------------------
def record(session: Session, lead: Lead, analysis: Analysis, raw_text: str, *, now: datetime | None = None) -> Interaction:
    """One AGENT_REPLIED interaction, the counter on the lead, the stage and the follow-up the verdict calls for."""
    from engine import crm
    agent = ao.agent_contact(lead)
    when = ao._eastern(now)
    parsed = analysis.parsed
    inter = Interaction(lead_id=lead.id, contact_id=agent.id if agent else None, channel="email_in", outcome=REPLY_OUTCOME,
                        notes=f"{analysis.headline}: {(raw_text or '').strip()[:400]}", next_followup_at=analysis.followup_at,
                        debrief_json={"verdict": analysis.verdict, "headline": analysis.headline,
                                      "counter": parsed.counter_amount, "intents": sorted(parsed.intents),
                                      "numbers": {k: v for k, v in analysis.numbers.items()
                                                  if isinstance(v, (int, float, str, type(None)))}},
                        occurred_at=when)
    session.add(inter)
    if parsed.counter_amount:
        lead.last_counter_amount = parsed.counter_amount
    if analysis.followup_at is not None:
        lead.next_followup_at = analysis.followup_at
    if analysis.stage_to:
        lead.status_stage = crm.advance_stage(lead.status_stage, analysis.stage_to)
    if "OPT_OUT" in parsed.intents and agent is not None:
        ao.opt_out(session, agent, notes=f"agent asked to stop (reply on lead #{lead.id})")
    if "UNDER_CONTRACT" in parsed.intents:
        lead.notes = "\n".join(x for x in (lead.notes, f"{when:%Y-%m-%d}: agent says under contract; check back") if x)
    if parsed.new_ask:
        apply_price_drop(session, lead, parsed.new_ask, when)
    if "HARD_PASS" in parsed.intents:
        from engine import deal_locks as dl
        dl.mark_dead(session, lead, "hard_pass", now=when, lock_email=hard_pass_abusive(raw_text))
    session.flush()
    return inter


def apply_price_drop(session: Session, lead: Lead, new_ask: float, when: datetime | None = None) -> bool:
    """Rule 3 (2026-11-16, 1481 Endicott Terr): the agent's "we dropped the price to $590k" becomes the listing's ask
    now (the live listing signal and the listing row), so the next offer, reach and floor use it. Only a cut that stays
    within 50-100% of the old ask counts (a typo or another house never moves it)."""
    from engine.underwriter import asking_price
    prop = lead.property
    old = asking_price(prop) if prop is not None else None
    if prop is None or not new_ask or (old and not (0.5 * old <= new_ask < old)):
        return False
    from db.models import Listing, SignalType
    for sig in prop.active_signals:
        if sig.signal_type in (SignalType.STALE_LISTING, SignalType.ACTIVE_LISTING):
            meta = dict(sig.raw_metadata_json or {})
            meta.update({"list_price": float(new_ask), "price_drop_from_agent": f"{when or datetime.now():%Y-%m-%d}",
                         "price_reduced": True, **({"previous_list_price": old} if old else {})})
            sig.raw_metadata_json = meta
    for row in session.scalars(select(Listing).where(Listing.property_id == prop.id)):
        if (row.status or "for_sale") in ("for_sale", "active", None) or row.status == "for_sale":
            row.list_price = float(new_ask)
    lead.notes = "\n".join(x for x in (lead.notes, f"{when or datetime.now():%Y-%m-%d}: agent says the price is now "
                                       f"{hc.money(new_ask)}" + (f" (was {hc.money(old)})" if old else "")) if x)
    return True


def analyze_and_record(session: Session, lead: Lead, text: str, *, now: datetime | None = None
                       ) -> tuple[Analysis, Interaction]:
    analysis = analyze(session, lead, text, now=now)
    return analysis, record(session, lead, analysis, text, now=now)
