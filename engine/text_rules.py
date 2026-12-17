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
    r"see you (?:there|then|at the (?:house|property|showing))|grab (?:a )?coffee|"
    # v6.8 (2026-12-09 Tacoma: "Monday at 2 PM works for me. I understand an agent will accompany me"): we never accept a showing
    # time for ourselves and never say someone accompanies us
    r"accompan(?:y|ies|ied|ying) (?:me|us)|(?:I'?ll|I will|I can|we'?ll|we will) be (?:there|on site|onsite)|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day\b[^.?!\n]{0,40}\b(?:works?|is (?:fine|good|great|perfect)) for (?:me|us)|"
    r"\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)[^.?!\n]{0,25}\b(?:works?|is (?:fine|good|great|perfect)) for (?:me|us)|"
    r"(?:walk-?through|showing|tour)\b[^.?!\n]{0,40}\b(?:works?|is (?:fine|good|great|perfect)) for (?:me|us))\b", re.I)
# v6.8: an invented excuse for a time nobody was going to keep ("Something came up on my side for Thursday", "My buyer can't make it")
EXCUSE = re.compile(r"(?i)\bsomething (?:came|has come|just came) up\b|\b(?:I|we|my (?:buyer|partner))\s+(?:can'?t|cannot|won'?t be able to) make "
                    r"(?:it|that time|that slot)\b(?!\s+work)|\b(?:had|have) a (?:scheduling )?conflict\b|\bran into a conflict\b")
# v6.8: they turned the walkthrough / showing time down ("No sorry", "not available Thursday", "the seller declined showings")
WALK_DECLINE = re.compile(r"(?i)^\s*(?:no|nope|sorry)\b(?!\s+problem)|\bnot (?:available|possible|going to work)\b|\b(?:can'?t|cannot) "
                          r"(?:do|make|show|have|allow|accommodate)\b|\b(?:won'?t|doesn'?t|does not|will not) work\b|\bnot (?:a )?good (?:time|day)\b|"
                          r"\bno (?:showings?|walk-?throughs?|access|in-person)\b|\b(?:declined?|refused?)\b[^.?!\n]{0,30}\b(?:showing|walk|access|visit)|"
                          r"\b(?:showing|walk-?through|access)s?\b[^.?!\n]{0,30}\b(?:declined|refused|not allowed)\b")
# v7.2 (Dec 11, 2204 Gipsy: 'Liked "No rush, Chris..."' got our last text repeated; Dec 10, 8118 7th Ave S: 'Loved "Thanks, I have the
# seller's number..."' raised [APPROVE-CONTRACT]): an iMessage / RCS reaction forwarded as SMS quotes OUR words back. It is never a reply.
REACTION = re.compile(r"(?im)^\s*(?:liked|loved|disliked|laughed at|emphasi[sz]ed|questioned|reacted\s+\S{1,12}\s+to|"
                      r"removed (?:a )?(?:like|heart|reaction|\S{1,12}) from)\s+[\"“”'‘’].*$")


def strip_reactions(text: str) -> str:
    return REACTION.sub("", str(text or "")).strip()


# 2026-12-12 (4545 Greenwich Village: a bare "👍" after our polite step-back drew "I'll keep my $91,500 ... on file"): a message of
# nothing but emoji / punctuation is an acknowledgment like a tapback.
_NO_WORDS = re.compile(r"[\w$]", re.UNICODE)


def is_reaction(text: str) -> bool:
    """The whole message is one or more reactions ("Liked “…”", "Loved \"…\"", "Reacted 👍 to “…”") or only emoji / punctuation ("👍",
    "🙏🏽", "!!"): no reply, no alert, not unanswered."""
    raw = str(text or "").strip()
    if not raw:
        return False
    stripped = strip_reactions(raw)
    if bool(REACTION.search(raw)) and not stripped:
        return True
    if "?" not in raw and not _NO_WORDS.search(raw):
        return True
    return False


_NON_RE_SPAM = re.compile(
    r"(?i)\b(?:ppo(?:\s+(?:plan|health|network|option))?|health\s+(?:insurance|plan|coverage|benefits)|"
    r"open\s+enrollment|medicare(?:\s+advantage|\s+part\s+[a-d])?|medicaid|obamacare|\baca\b\s+(?:plan|enrollment)|"
    r"extended\s+(?:auto\s+)?warranty)\b"
)
_RE_CONTEXT = re.compile(r"(?i)\b(?:property|listing|mls|asking|sqft|beds?|baths?|duplex|seller|title\s+company|cash\s+offer|under\s+contract)\b")


def is_non_re_spam(text: str) -> bool:
    """v8.0: Ignore unsolicited insurance/PPO/open-enrollment/Medicare/warranty spam without replying."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_NON_RE_SPAM.search(raw)) and not bool(_RE_CONTEXT.search(raw))


STRICT_BOOKED = True            # v6.8: "booked" = a walker or a buyer booked it, or the agent's own confirmed text (fixtures before v6.8 pin it off)
BOOKED_CLAIM = re.compile(
    r"\b(?:walk[- ]?through|showing|walk)\b[^.?!\n]{0,30}\b(?:is |are |has been |was )?(?:booked|confirmed|scheduled|set(?: up)?|locked in|on the calendar)\b|"
    r"\b(?:booked|confirmed|scheduled|set up|locked in)\b[^.?!\n]{0,20}\b(?:the |a |your |our )?(?:walk[- ]?through|showing)\b", re.I)
_BARE_NO = re.compile(r"^(?:no|nope|nah|no thanks?|no thank you|no sir|no ma'?am)[\s.!]*$", re.I)


_NOT_INTERESTED = re.compile(r"\b(?:(?:she|he|they|seller|sellers|owner|owners|my client|client|we|i)(?:'s| is| are| am|'re)?\s+(?:not|no longer)\s+"
                             r"(?:interested|going to (?:take|accept|do) (?:it|that|this))|not interested|(?:will|we'll|they'll|she'll|he'll) pass|"
                             r"pass on (?:this|that|it|your offer))\b", re.I)


def not_interested(text: str) -> bool:
    """A short polite no ("She's not interested. Sorry!", "Seller will pass"): no question, no number, no counter."""
    t = " ".join(str(text or "").split())
    return (len(t) <= 160 and "?" not in t and not re.search(r"\$\s?\d|\d{2,3}\s?k\b|\d{2,3},\d{3}", t, re.I)
            and not re.search(r"\b(?:unless|but if|if you|counter|would take|would accept|at least|how about)\b", t, re.I)
            and bool(_NOT_INTERESTED.search(t)))


def polite_close(offer: float = 0) -> str:
    tail = f" I'm still a cash buyer at ${int(offer):,}." if offer else " I'm still a cash buyer if the seller reconsiders."
    return "Understood, thanks for letting me know. If anything changes," + tail


def bare_no(text: str) -> bool:
    """Only "No" (or "Nope", "No thanks"), nothing else: a pass. A "No" with anything after it is read like any reply."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    return len(lines) == 1 and bool(_BARE_NO.match(lines[0]))


POLITE_PASS = True        # v8.1: "No thank you" / "Not interested" / "Pass" = PASSED_THIS_DEAL, zero reply (pre-v8.1 fixtures pin it off)

_PASS_THANKS = r"(?:thanks?(?: so much| a lot| anyway| though)?|thank you(?: so much| though| anyway)?|thx|ty|appreciate (?:it|you|the offer)|sorry|good luck|best of luck|have a (?:good|great) (?:one|day|weekend))"
_PASS_CORE = (r"(?:(?:i|we|she|he|they|seller|sellers|my seller|the seller|owner|my client)(?:'ll|'m|'re|'s| will| am| are| is)?\s+(?:(?:have to|going to|gonna|gotta|got to|need to|must|would|will)\s+)?)?"
              r"(?:pass(?:ing)?|not interested|no longer interested|not for (?:me|us)|not a fit(?: for (?:me|us))?|not my (?:area|market|thing)|"
              r"i'?m good|we'?re good|no thank you|no thanks?|nope|no)"
              r"(?:\s+(?:on (?:this|that|it|this one|that one|the (?:property|house|deal)|this (?:property|house|deal)|that (?:property|house|deal))|"
              r"for now|at this time|right now|this time|at the moment|but thanks?|but thank you|anyway))*")
_POLITE_PASS = re.compile(r"^(?:(?:no|nope|nah)\s+)?(?:" + _PASS_THANKS + r"\s+)?" + _PASS_CORE
                          + r"(?:\s+" + _PASS_THANKS + r")*$", re.I)


def polite_pass(text: str) -> bool:
    """v8.1: a short polite pass on THIS deal ("No thank you", "Not interested", "Pass", "I'll pass on this one, thanks"): no question, no
    number, no condition, no stop words. It gets no reply, never [SMS-STUCK] / [UNANSWERED]; the deal (seller) or this buyer's row on it
    (buyer) is marked PASSED_THIS_DEAL. "Not interested in going lower" is a negotiating position, never a pass (core.opt_out.scrub)."""
    if not POLITE_PASS:
        return False
    raw = strip_reactions(str(text or "")) if REACTION.search(str(text or "")) else str(text or "")
    t = " ".join(raw.split())
    if not t or len(t) > 90 or "?" in t or re.search(r"\d", t):
        return False
    try:
        from core.opt_out import negotiation_ni
        if negotiation_ni(t):
            return False
    except Exception:                                                # noqa: BLE001 - the opt-out helper is pure; never block on it
        pass
    if re.search(r"\b(?:but if|unless|if you|counter|would take|would accept|at least|how about|what about|send|call|text me|email me|"
                 r"other|another|instead|lower|higher|price|offer|available|still|maybe|later|interested in)\b", t, re.I):
        return False
    norm = re.sub(r"[^a-z' ]+", " ", t.lower().replace("\u2019", "'"))
    norm = re.sub(r"\b(ill|im|were|well)\b", lambda m: {"ill": "i'll", "im": "i'm", "were": "we're", "well": "we'll"}[m[1]], " ".join(norm.split()))
    return bool(norm) and bool(_POLITE_PASS.match(norm))


CHECKBACK_ACK = True      # v8.2.5: a short yes to OUR "may I check back in a few weeks?" gets no reply (older fixtures pin it off)

# our own text asked to check back later (Dec 16, 702 Example Ct: "Would it be okay if I check back in a few weeks?")
_CHECKBACK_ASK = re.compile(
    r"\b(?:check (?:back|in)(?: with you)?|circle back|touch base|follow(?:ing)? up|reach (?:back )?out(?: again)?)\b"
    r"[^.?!]{0,60}\b(?:in (?:a )?(?:few|couple(?: of)?|two|three|\d+) (?:weeks?|months?)|next (?:week|month)|later|down the road|"
    r"after the (?:holidays|new year)|in the new year|in january|again)\b", re.I)
_ACK_VOCAB = frozenset("""sure ok okay k kk yes yeah yea yep yup sounds sound good great fine that that's thats no problem problems prob
    works work will do thanks thank you ty thx of course absolutely definitely please feel free perfect np alright all right cool sir maam
    ma'am appreciate it talk then soon gladly by means anytime any time i i'll ill we we'll well let know me us keep in touch reach out
    out reach happy to be glad would welcome sure, that'd thatd fantastic awesome""".split())


def checkback_ask(text: str) -> bool:
    """Our own text asked whether we may check back later."""
    return bool(_CHECKBACK_ASK.search(str(text or "")))


def checkback_ack(text: str, ours_last: str = "") -> bool:
    """v8.2.5 (Dec 16 training pack, failure 16): "Sure that's no problem" to our own "Would it be okay if I check back in a few weeks?"
    is an acknowledgment, not a message to answer: no reply, a follow-up 21 days out, never [SMS-STUCK] / [UNANSWERED] / a redraft.
    Only a short reply (12 words or fewer) made only of yes / courtesy words, with no question and no number, after our check-back ask."""
    if not CHECKBACK_ACK or not checkback_ask(ours_last):
        return False
    raw = strip_reactions(str(text or "")) if REACTION.search(str(text or "")) else str(text or "")
    t = " ".join(raw.split())
    if not t or "?" in t or re.search(r"\d", t):
        return False
    words = re.findall(r"[a-z']+", t.lower().replace("\u2019", "'"))
    if not words or len(words) > 12 or words == ["no"] or bare_no(t):
        return False
    return all(w in _ACK_VOCAB for w in words)


def _future(stamp: Any, now: datetime) -> bool:
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=now.tzinfo) if now.tzinfo else when
    try:
        return when > now
    except TypeError:
        return False


def walk_booked(deal: dict[str, Any] | None, now: datetime) -> bool:
    """A walkthrough is in state: a booked walker (engine/walkthroughs), a buyer's booked slot, or a confirmed SMS slot.

    v6.8 (STRICT_BOOKED): only a REAL record counts, and only a slot still ahead of us: a booked walker, a buyer's booked slot, or an
    agent-confirmed slot that carries its provenance (`sms_walkthrough_confirmed_by`, the agent's own message id: their day + time + a
    yes). A bare `sms_walkthrough_confirmed` flag with no provenance (2026-12-10: ~12 deals carried one from our own unanswered text and
    got "I have the walkthrough on the calendar") is never a booking."""
    deal = deal or {}
    if not STRICT_BOOKED:
        if deal.get("sms_walkthrough_confirmed") and deal.get("sms_walkthrough_slot"):
            return True
        if any(b.get("booked_slot") for b in (deal.get("buyers") or {}).values() if isinstance(b, dict)):
            return True
    else:
        if (deal.get("sms_walkthrough_confirmed") and deal.get("sms_walkthrough_confirmed_by") and deal.get("sms_walkthrough_slot")
                and _future(deal["sms_walkthrough_slot"], now)):
            return True
        if any(b.get("booked_slot") and _future(b["booked_slot"], now) for b in (deal.get("buyers") or {}).values() if isinstance(b, dict)):
            return True
    try:
        from engine import reply_brain
        return bool(reply_brain.booked_walker(deal, now))
    except Exception:                                                # noqa: BLE001 - unreadable = not booked
        return False


def deals_for_phone(phone: str) -> list[dict[str, Any]]:
    """Every ledger deal this number belongs to: the listing agent's phone or one of the deal's buyers. [] when unreadable."""
    try:
        from engine import deal_ledger
        want = deal_ledger.digits(phone)
        if not want:
            return []
        out = []
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if deal_ledger.digits(d.get("agent_phone")) == want or any(
                    deal_ledger.digits(k) == want or deal_ledger.digits((b or {}).get("contact")) == want
                    for k, b in (d.get("buyers") or {}).items() if isinstance(b, dict)):
                out.append(d)
        return out
    except Exception:                                                # noqa: BLE001 - unreadable = no deal (fail closed)
        return []


def booked_claim_problem(body: str, *, deal: dict[str, Any] | None = None, now: datetime | None = None, phone: str = "") -> str:
    """v6.8: a message that says a walkthrough is booked / confirmed / on the calendar, while no real record exists. '' = fine."""
    m = BOOKED_CLAIM.search(body or "")
    if not m:
        return ""
    from datetime import timezone
    now = now or datetime.now(timezone.utc)
    candidates = [deal] if deal else (deals_for_phone(phone) if phone else [])
    if any(walk_booked(d, now) for d in candidates if d):
        return ""
    return f"says a walkthrough is booked ({m.group(0)!r}) but no walker or confirmed slot is on record"


# 2026-12-11 (a Fort Wayne deal: "Yes, Monday at 2 PM works. I'm Maharsh, so it's just me at the walkthrough."): the operator
# named as the one at the walkthrough, or a bare yes to a showing time with no buyer / inspector named as the walker
SELF_WALK = re.compile(
    r"(?i)\b(?:just|only) (?:me|myself)\b[^.?!\n]{0,20}\b(?:walk-?through|showing|tour|property|house)\b|"
    r"\bit'?s (?:just )?me (?:at|for|on) the\b|\b(?:I'?m|I am) (?:coming|attending|going to be there|the one walking)\b|"
    r"\b(?:I'?ll|I will) (?:walk|see|tour) (?:it|the (?:house|property|home))\b|"
    r"^\s*(?:yes|yep|sure|great|perfect)[,!.]?\s+(?:mon|tues|wednes|thurs|fri|satur|sun)day\b[^.?!\n]{0,30}\bworks\b"
    r"(?![^.?!\n]{0,40}\b(?:buyer|partner|inspector|investor|contractor)\b)")


# v7.3 (Dec 12, Hamilton: the listing agent meets OUR BUYER on the lockbox): "meet you" with a third party as the subject ("my buyer will meet
# you", "Reveal can meet you Monday", "their contractor meets you") is the buyer attending, never the operator.
_THIRD_PARTY_MEETS = re.compile(
    r"(?i)\b(?:buyers?|partners?|investors?|contractors?|inspectors?|assignee|they|he|she|team|crew|"
    r"(?-i:[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}))(?:'s team)?,?\s+(?:will|can|could|would|should|is going to|are going to|plans? to|wants? to|"
    r"is able to)\s+(?:be able to\s+)?$|\b(?:buyers?|partners?|contractors?|inspectors?|they|he|she)'ll\s+$")
_FIRST_PERSON = re.compile(r"(?i)\b(?:I|I'll|I'd|I'm|we|we'll|we'd|me|us)\b[^.?!]*$")


def in_person_match(body: str):
    """IN_PERSON's first match that really puts the operator in person, or None. A "meet you" whose subject is a third party (our buyer, a
    named buyer, their contractor) is not the operator attending."""
    body = body or ""
    for m in IN_PERSON.finditer(body):
        if re.match(r"(?i)meet(?:ing)? you\b", m.group(0)):
            before = body[max(0, m.start() - 60):m.start()]
            clause = re.split(r"[.?!\n]", before)[-1]
            if _THIRD_PARTY_MEETS.search(clause) and not _FIRST_PERSON.search(clause):
                continue
        return m
    return None


def in_person_problem(body: str) -> str:
    """v6.8: the operator attending / accepting a showing time for himself, or an invented excuse. '' = fine."""
    if m := SELF_WALK.search(body or ""):
        return f"in-person wording: {m.group(0)!r} (the operator never attends: recorded video or our cash buyer only)"
    if m := in_person_match(body):
        return f"in-person wording: {m.group(0)!r} (the operator never attends: recorded video or our cash buyer only)"
    if m := EXCUSE.search(body or ""):
        return f"invented excuse: {m.group(0)!r} (say what is true: a recorded video instead)"
    return ""


SAFE_SUGGESTION = "Thanks for the update. What would the seller need to net on an as-is cash close?"

# -- v6.8: answer the question they asked, first ------------------------------------------------------------------------------------
NET_ASK = re.compile(r"(?i)\bneeds? to net\b|\bseller'?s? (?:bottom line|net|lowest number)\b|\bnet (?:on|from) an? (?:as-?is )?cash\b|"
                     r"\blowest (?:number|price) the seller\b")
NET_UNKNOWN = re.compile(r"(?i)\b(?:i |we |seller |they )?(?:don'?t|do not|doesn'?t|does not) know\b|\bnot sure\b|\bno idea\b|\bunsure\b|"
                         r"\bhasn'?t (?:said|decided|told me)\b|\bno (?:number|bottom line) yet\b|"
                         # v6.8 (Dec 10 audit): a deflection spends the net question too ("all you can do is present an offer",
                         # "not looking for a specific amount", "give me a number")
                         r"\b(?:present|make|submit|send)(?: me| us)? (?:an |your )?offer\b|\bgive me (?:a|your) number\b|"
                         r"\bnot looking for a specific\b|\bno specific (?:number|amount|price)\b|\bwhat(?:'s| is| would be) your (?:offer|number)\b")
CONTACT_Q = re.compile(r"(?i)\b(?:full|last|legal) name\b|\byour name\b|\bwho am i (?:speaking|texting) (?:to|with)\b|"
                       r"\b(?:your|an?) e-?mail(?: address)?\b(?![^.?!\n]{0,20}\b(?:sent|received|got)\b)|"
                       r"\b(?:llc|entity|company name|buying entity|purchasing entity)\b|\bwho(?:'s| is| will be) (?:the )?(?:buyer|purchaser)\b|"
                       r"\bwhose name\b|\bname on the (?:offer|contract)\b")
OWN_AGENT = re.compile(r"(?i)\b(?:are you|you) (?:working|work) with (?:an? |your own )?(?:agent|realtor)\b|"
                       r"\b(?:do you )?have (?:an? |your own )?(?:agent|realtor|buyer'?s? agent)\b|"
                       r"\bneed (?:your own|an?|to (?:get|have) an?) (?:agent|realtor|buyer'?s? agent)\b|\bare you represented\b|"
                       r"\bbuyer[- ]broker(?:age)? agreement\b|\bnot with me\b|\bwho(?:'s| is) your agent\b")
NUMBER_Q = re.compile(r"(?i)\bgive me (?:a|your) (?:number|price|offer)\b|\bwhat(?:'s| is| would be) your (?:offer|number|price|best)\b|"
                      r"\b(?:make|send|submit|write)(?: me| us)? (?:an |your |a )?(?:offer|number)\b|\bhow much (?:can|could|would|will|are) you\b|"
                      r"\bwhat (?:can|could|would|will) you (?:pay|offer|do)\b|\bwhere are you (?:at|on price)\b|\byour number\b")
DUAL_AGENT_SMS = ("I'm an unrepresented principal buyer, with no buyer's agent. You're welcome to act as a disclosed dual agent for this "
                  "property if your brokerage allows, paid solely by the seller.")
ENTITY_LINE = "I buy in my own name or a designated LLC named before closing."
# 2026-12-12 (a Fort Wayne deal, the agent: "So you are not the buyer?" got the seller-net fallback): who is buying is answered, never dodged
# v7.3 (Dec 12 [SMS-STUCK] audit): "will you keep the tenant?" / "honor the lease?" got "What would the seller need to net?". A lease question
# is answered directly: we buy with the tenant in place and the lease honored (the LOI's tenancy wording), never dodged.
LEASE_Q = re.compile(r"(?i)\b(?:keep|honou?r|assume|take over|respect|continue|leave)\w*\s+(?:the |their |current |existing |a )?"
                     r"(?:tenants?|lease|leases|renters?|occupants?)\b|"
                     r"\b(?:tenants?|renters?)\s+(?:can |could |would |will |gets? to )?(?:stay|remain)\b|"
                     r"\b(?:lease|tenants?)\s+(?:transfer|convey|stays?|carr(?:y|ies) over)\b|\btenant[- ]in[- ]place\b")
LEASE_LINE = ("Yes, I'm fine buying it with the tenant in place and honoring the existing lease as written; the rent and the security "
              "deposit would transfer to me at closing.")
IDENTITY_Q = re.compile(r"(?i)\b(?:are|aren'?t) you (?:not )?(?:the |a |actually the )?(?:buyer|purchaser|one buying)\b|"
                        r"\byou(?:'re| are) not (?:the |a )?(?:buyer|purchaser|one buying)\b|"
                        r"\bare you (?:actually |really )?(?:buying|purchasing) (?:it|this|the (?:house|property|home))\b|"
                        r"\bwho(?:'s| is| will be| would be) (?:actually )?(?:buying|purchasing)\b|"
                        r"\bwho(?:'s| is| will be) the (?:actual |real |end )?(?:buyer|purchaser)\b|\bis it you buying\b")


def _operator() -> dict[str, str]:
    try:
        from engine import human_copy
        op = human_copy.operator()
    except Exception:                                                # noqa: BLE001 - no settings = the defaults below
        op = {}
    return {"name": op.get("name") or "Maharsh Khatri", "email": op.get("email") or ""}


def _legal_name() -> str:
    """The contracting buyer's full name (the Indiana disclosure's "Expected purchaser"): never a bare first name."""
    try:
        from engine import contracts
        name = contracts.principal_name()
    except Exception:                                                # noqa: BLE001
        name = ""
    name = name if name and name != "Buyer" and " " in name else _operator()["name"]
    return name if " " in name else "Maharsh Khatri"


def asked_net(ours: list[str] | tuple[str, ...] = (), theirs: list[str] | tuple[str, ...] = ()) -> bool:
    """v6.8: the "what would the seller need to net?" question is spent: we asked it once, or they said they don't know."""
    return any(NET_ASK.search(t or "") for t in ours) or any(NET_UNKNOWN.search(t or "") for t in theirs)


def dual_agent_email() -> str:
    """The e-mail representation answer: unrepresented principal + agent_outreach.DUAL_AGENT_LINE (no dollar figure, so it stays price-free)."""
    try:
        from engine import agent_outreach
        line = agent_outreach.DUAL_AGENT_LINE
    except Exception:                                                # noqa: BLE001
        line = "You're welcome to act as a disclosed dual agent for this specific property, paid solely by the Seller."
    line = line.replace("with $0 brokerage fee owed by the Buyer", "with no brokerage fee owed by the Buyer")
    return "I'm an unrepresented principal buyer, with no buyer's agent. " + line


def direct_answers(inbound: str, *, email: bool = False) -> list[str]:
    """v6.8: the sentences that answer a direct question in their message, in the order a person would: who we are / e-mail /
    buying entity, then representation. A number request is NOT answered here (only the offer ladder states a number)."""
    text = inbound or ""
    out: list[str] = []
    if IDENTITY_Q.search(text):
        out.append(f"Yes, I'm the buyer: {_legal_name()}, signing the contract as principal, in my own name or a designated "
                   "LLC named before closing.")
        if not re.search(r"(?i)\b(?:full|last|legal) name\b|e-?mail|\bllc\b|\bentity\b|company name", text):
            return out + ([dual_agent_email() if email else DUAL_AGENT_SMS] if OWN_AGENT.search(text) else [])
    if CONTACT_Q.search(text):
        op = _operator()
        wants_entity = re.search(r"(?i)\b(?:llc|entity|company name|buyer|purchaser|whose name|name on the)\b", text)
        wants_mail = re.search(r"(?i)e-?mail", text)
        wants_name = re.search(r"(?i)\bname\b|\bspeaking|\btexting", text)
        parts = []
        if wants_name or not (wants_entity or wants_mail):
            parts.append(f"my full name is {op['name']}")
        if wants_mail and op["email"]:
            parts.append(f"my e-mail is {op['email']}")
        if parts:
            out.append(("Sure, " + " and ".join(parts) + ".").replace("Sure, my", "Sure, my"))
        if wants_entity:
            out.append(ENTITY_LINE)
    if OWN_AGENT.search(text):
        out.append(dual_agent_email() if email else DUAL_AGENT_SMS)
    if LEASE_Q.search(text) and "?" in text:
        out.append(LEASE_LINE)
    return out


def suggestion(deal: dict[str, Any] | None, inbound: str, *, ours: list[str] | tuple[str, ...] = (),
               theirs: list[str] | tuple[str, ...] = ()) -> str:
    """A safe text the operator can send by hand: no price, no meeting, no claim. v6.8: it answers their direct question first and
    never asks the seller's net again once it was asked or they said they don't know."""
    net_spent = asked_net(ours, [*theirs, inbound or ""])
    direct = direct_answers(inbound)
    if direct:
        return " ".join(direct)
    if NUMBER_Q.search(inbound or "") or re.search(r"\b(?:offer|number|price|how much)\b", inbound or "", re.I):
        return ("Thanks. I'm finishing my numbers on it now and will text you a number shortly." if net_spent else
                "Thanks. Before I put a number in writing, what does the seller need to net on an as-is cash close?")
    if re.search(r"\blicen[cs]ed?\b|\b(?:agent|realtor|broker)\?", inbound or "", re.I):
        return "I'm not a licensed agent; I'm buying for myself or an investment partner." + (
            "" if net_spent else " What would the seller need to net as-is?")
    if re.search(r"\b(?:proof of funds|pof)\b", inbound or "", re.I):
        return "Proof of funds comes with the signed purchase agreement; earnest money goes to title within 3 business days."
    return FALLBACK_TEXTS[0] if net_spent else SAFE_SUGGESTION


FALLBACK_TEXTS = (
    "Thanks for getting back to me. Is it vacant or occupied, and could the seller send a short recorded phone video of each room?",
    "Thanks. Could you send a few interior photos or a short recorded video, and the seller's timeline?",
)


FALLBACK_TEXTS_ONLINE = (                        # v6.7: the listing already shows photos: what the photos don't show instead
    "Thanks for getting back to me. Is it vacant or occupied, and what's the seller's timeline?",
    "Thanks. Anything the listing doesn't show, like roof, furnace or water heater age, or foundation issues?",
)


ACK_FALLBACK = True
ACK_TEXT = "Perfect, thank you. Talk soon."
_PROMISE = re.compile(r"(?i)\b(?:i'?ll|i will|we'?ll|we will|will (?:get|send|do|have|let)|going to|gonna|tomorrow|later today|"
                      r"this (?:afternoon|evening)|sounds good|ok(?:ay)?\b|thanks?\b|thank you|great\b|perfect\b|will do)")


def needs_only_ack(inbound: str) -> bool:
    """A short promise or thank-you with no question and no number: a two-line acknowledgement is the whole answer."""
    t = " ".join(str(inbound or "").split())
    return (0 < len(t) <= 220 and "?" not in t and not re.search(r"\$\s?\d|\d{2,3}\s?k\b|\d{2,3},\d{3}", t, re.I)
            and bool(_PROMISE.search(t)))


def fallback_texts(deal: dict[str, Any] | None, inbound: str, *, ours: list[str] | tuple[str, ...] = (),
                   theirs: list[str] | tuple[str, ...] = ()) -> list[str]:
    """v6.2c-4: price-free texts tried, in order, when every drafted answer was refused (the first one the gates pass is sent).
    v6.7: what the listing photos don't show when it has photos. v6.8: the answer to their direct question first; the net question
    only while it is not spent; nothing on a DEAD deal."""
    from engine import listing_media
    if (deal or {}).get("stage") == "DEAD":
        return []
    extra = FALLBACK_TEXTS_ONLINE if listing_media.listing_has_photos(deal) else FALLBACK_TEXTS
    net_spent = asked_net(ours, [*theirs, inbound or ""])
    out = [ACK_TEXT] if (ACK_FALLBACK and needs_only_ack(inbound)) else []      # v6.8 (Dec 10, Gipsy): "I'll get it to you tomorrow"
    out.append(suggestion(deal, inbound, ours=ours, theirs=theirs))
    if IDENTITY_Q.search(inbound or "") or (LEASE_Q.search(inbound or "") and "?" in (inbound or "")):
        return [t for t in dict.fromkeys(out) if t]      # a "who's buying?" / lease question gets its answer, never the net question
    if not net_spent:
        out.append(SAFE_SUGGESTION)
    out += list(extra)
    return [t for t in dict.fromkeys(out) if t and not (net_spent and NET_ASK.search(t))]


def sms_stuck(deal: dict[str, Any] | None, inbound: str, reasons: list[str], now: datetime) -> bool:
    deal = deal or {}
    if polite_pass(inbound or "") or is_reaction(inbound or ""):     # v8.1: a polite pass / tapback is never "stuck": nothing to answer
        return False
    label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or str(deal.get("id") or "a text thread")
    phone = str(deal.get("agent_phone") or deal.get("sms_seller_number") or "")
    text = ACK_TEXT if (ACK_FALLBACK and needs_only_ack(inbound)) else suggestion(deal, inbound)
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
