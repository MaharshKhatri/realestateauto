"""Real opt-out intent vs. "not interested in <a negotiation term>" (v6.7, 2026-12-10).

An agent wrote "my seller will consider your offer ... motivated ... a little flexible ... not interested in discounting too much" and the
thread was marked an opt-out / dead because every classifier matched the bare words "not interested". "Not interested in discounting /
going much lower / a lowball / covering repairs" is a negotiating position, not a stop: it never means "stop writing to me".

`negotiation_ni(text)` finds those phrases and `scrub(text)` replaces them with a neutral phrase, so every opt-out / hard-stop / dead
regex reads the message without them. A real opt-out ("not interested", "not interested in selling", "not interested in your offers",
"stop", "remove me", "do not contact") is untouched. Pure and dependency-free: the standalone sender imports it.
"""
from __future__ import annotations

import re

# what can follow "not interested in" and keep the message a negotiation (the seller won't move much on price / terms)
NEGOTIATION_TERMS = (
    r"discount\w*|lower\w*|reduc\w*|drop\w*|negotiat\w*|haggl\w*|counter\w*|concession\w*|credits?|repairs?|fix\w*|"
    r"go(?:ing)?\s+(?:much\s+|any\s+|too\s+|a\s+lot\s+|far\s+|way\s+)?(?:lower|below|under|down|less)|"
    r"com(?:e|ing)\s+(?:much\s+|too\s+|way\s+|far\s+)?down|"
    r"tak(?:e|ing)\s+(?:a\s+|much\s+|any\s+|too\s+)?(?:less|lower|lowball\w*|hit|haircut|loss)|"
    r"less\b|lowball\w*|cut(?:ting)?\s+(?:the\s+)?(?:price|ask\w*)|price\s+cuts?|"
    r"(?:a\s+)?(?:big|steep|deep|huge|large|major|significant)\s+(?:discount|cut|reduction|drop)|"
    r"pay(?:ing)?\s+(?:for\s+)?(?:repairs?|closing|costs|commission)|cover(?:ing)?\s+\w+|"
    r"seller\s+financ\w*|owner\s+financ\w*|financ\w*|split\w*|budg\w*|moving\s+(?:much|far|a\s+lot|on\s+(?:the\s+)?price)|"
    r"(?:anything|offers?)\s+(?:much\s+|too\s+|way\s+|far\s+)?(?:lower|less|below|under)|"
    r"(?:a\s+)?(?:low|lower)\s+(?:offer|number|price)"
)

# "not interested in [up to two filler words] <negotiation term>"; "not too / that / really interested in" too
_NEGOTIATION_NI = re.compile(
    r"\b(?:not|n['’]?t)\s+(?:(?:really|that|too|very|at\s+all)\s+)?interested\s+in\s+(?:(?!selling\b|your\b|you\b|any\s+offers?\b)[\w'’-]+\s+){0,2}?"
    r"(?:" + NEGOTIATION_TERMS + r")",
    re.I,
)

NEUTRAL = "unwilling to move much on price"


def negotiation_ni(text: str) -> bool:
    """True when the message says it isn't interested in a negotiation move (discounting, going lower, repairs ...)."""
    return bool(_NEGOTIATION_NI.search(text or ""))


def scrub(text: str) -> str:
    """The message with every "not interested in <negotiation term>" replaced by a neutral phrase (no opt-out words left in it)."""
    return _NEGOTIATION_NI.sub(NEUTRAL, text or "")


_REAL_NI = re.compile(r"\bnot\s+(?:really\s+|at\s+all\s+)?interested\b", re.I)


def real_not_interested(text: str) -> bool:
    """A "not interested" that is not about a negotiation term."""
    return bool(_REAL_NI.search(scrub(text)))
