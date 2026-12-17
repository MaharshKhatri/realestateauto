"""v6.6 Part A/B: one conversation memory per PERSON across all 11 mailboxes, Telnyx texts and Google Voice, and the one gate every automated
send asks first.

Why (2026-12-09 audit): a reply that landed in pool3 was invisible to the pool7 sequence on the same agent, follow-ups never read an SMS reply,
we asked "what does the seller need to net?" two days after the agent gave $55K, sent "keep me in mind as a cash backup" on open threads, sent
the same $79,500 six times after "too far apart", greeted known agents "Hi there", and ran four Touch-2 sequences on one agent's four listings.

    identity    contact keys ("e:<e-mail>" with Gmail dots / +tags folded, "p:<last 10 digits>") joined into one person by union-find: a phone in an
                agent's own signature, the deal ledger's agent e-mail + phone, the queue's to + agent_phone, the Google Voice book. Never on a shared
                brokerage domain; a phone already tied to two other people is an office line (table `shared`) and never merges anyone.
    events      append-only (triggers refuse UPDATE / DELETE): ts, contact, channel (email / sms / gv), mailbox, direction, kind, property, message_id,
                body hash, question slots we asked, facts they gave, their question topics, our dollar amounts, an annoyed flag. Never message text,
                never a name in the event (the person row keeps the best first name only).
    state       person_state(): owner mailbox (the first mailbox that wrote to them), best first name (their signature > display name > the
                listing's agent name; never a company or role word), live properties, slots asked / answered, consecutive unanswered automated
                touches, the last inbound / outbound per channel, annoyed, the ball (them / us).
    may_send    may_send(contact, channel, kind, body, property, now, mailbox=...) -> Decision(ok, reason, retry_at): the 13 rules (see the RULES
                block). An error reading the store fails CLOSED; record() never raises into a send path.
    facts       facts(text): a UNION with deal_ledger.facts (never replacing it): occupancy (tenant in place, rented at $X, Section 8, vacant),
                systems (roof / furnace / HVAC / water heater + recent / new / N years / unknown), photos available ("Google the address",
                "pictures on Zillow", an attachment), price floor, access (lockbox, call to show, ShowingTime), condition, timeline, contract status.

CLI:  python -m engine.conversation --backfill [--days 30] [--dry-run] | --person <e-mail|phone> | --stats
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
UTC = timezone.utc

ENABLED = True                     # tests written before v6.6 pin it off (tests/conftest.py `_pre_v66_defaults`)
HUNT_PITCHES_PER_DEAL = 2          # v7.3: a verified buyer on a hunting deal: the pitch and one follow-up about that property
COLD_CAP = 3                       # rule 3: unanswered automated touches to a person, all channels and properties
LIVE_SESSION_FAST_LANE = True
ACTIVE_DEAL_BUYER_EXEMPT = True
WARM_FIRST_WAIT = timedelta(hours=72)
WARM_QUIET = timedelta(days=14)
REASK_WAIT = timedelta(hours=72)
LIVE_WINDOW = timedelta(days=14)   # rule 5: another property touched or answered inside this window is a live thread
DUPLICATE_WINDOW = timedelta(days=7)
ANSWERS_PER_DAY = 8          # v6.8 (Dec 10): 3 left live agents unanswered mid-conversation; was 3
LIVE_SESSION_ANSWERS_PER_DAY = 12   # v7.7.1 (Dec 14): 8 cut active LIVE_SESSION SMS threads (702 Allenwood CT) off mid-thread
LIVE_SESSION_WINDOW = timedelta(minutes=30)
ENGAGED_ANSWER_EXEMPT = True        # v8.2.5: answers to someone who wrote us in 24 h are held only by the anti-loop ceiling
ENGAGED_WINDOW = timedelta(hours=24)
ENGAGED_ANSWER_CEILING = 30         # anti-loop: no thread gets more than 30 automated answers in one Eastern day
HOPELESS_QUIET = timedelta(days=60)
UNPROMPTED_PER_DAY = 1

ANSWER_KINDS = frozenset({"reply", "salvage"})
COLD_KINDS = frozenset({"cold", "touch1", "touch2", "touch3", "touch4", "cold_opener", "dispo", "sniper"})
UNPROMPTED_KINDS = frozenset({*COLD_KINDS, "warm_followup", "followup", "pitch", "teaser", "partner_note", "buyer_note", "nudge",
                              "checkin", "prewarm", "metro_pitch", "blast", "backup_checkin", "buyer_pitch",
                              "buyer_checkin", "buyer_hunt_pitch"})
BUYER_FOLLOWUP_WAIT = timedelta(hours=48)
BUYER_PITCHES_PER_DAY = 2          # v6.8: a cash buyer may hear about two different deals a day
BUYER_CHECKIN_GAP = timedelta(days=6)   # v7.1: a relationship check-in ("what are you buying now?") at most weekly ...
BUYER_CHECKIN_UNANSWERED = 3            # ... and never a 4th in a row with no reply (engine/buyer_relationships rests them 90 days)
EXCLUDED_KINDS = frozenset({"alert"})
RESTATE_WRITTEN = True          # v8.2.2: an LOI the agent asked for may restate the number already sent (not repeat_number)
CORRECTION_GAP = timedelta(days=7)


# -- storage --------------------------------------------------------------------------------------------------------------------------
def db_path() -> Path:
    return Path(os.environ.get("WHOLESALE_CONVERSATIONS_DB") or ROOT / "state" / "conversations.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS ident (key TEXT PRIMARY KEY, person TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shared (key TEXT PRIMARY KEY, why TEXT);
CREATE TABLE IF NOT EXISTS person (person TEXT PRIMARY KEY, first_name TEXT DEFAULT '', name_rank INTEGER DEFAULT 0,
    owner_mailbox TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, dedupe TEXT UNIQUE, ts TEXT NOT NULL, contact TEXT NOT NULL, channel TEXT,
    mailbox TEXT, direction TEXT, kind TEXT, property TEXT, message_id TEXT, body_hash TEXT, asked TEXT, facts TEXT, questions TEXT,
    numbers TEXT, annoyed INTEGER DEFAULT 0, automated INTEGER DEFAULT 1, status TEXT DEFAULT '', source TEXT DEFAULT 'live');
CREATE INDEX IF NOT EXISTS events_contact ON events(contact, ts);
CREATE TABLE IF NOT EXISTS refusals (id INTEGER PRIMARY KEY, ts TEXT, contact TEXT, channel TEXT, kind TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS salvage (person TEXT PRIMARY KEY, ts TEXT, verdict TEXT, property TEXT);
CREATE TABLE IF NOT EXISTS metrics (ts TEXT, name TEXT, value INTEGER);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


@contextlib.contextmanager
def connect(path: Path | None = None):
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=30000")
        con.executescript(SCHEMA)
        if fresh:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        yield con
        con.commit()
    finally:
        con.close()


# -- identity ---------------------------------------------------------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_GMAIL = {"gmail.com", "googlemail.com"}


def norm_email(value: Any) -> str:
    m = _EMAIL.search(str(value or "").lower())
    if not m:
        return ""
    local, _, domain = m.group(0).partition("@")
    local = local.split("+", 1)[0]
    if domain in _GMAIL:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}" if local else ""


def norm_phone(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits[-10:] if len(digits) >= 10 else ""


def contact_key(value: Any) -> str:
    """"e:<e-mail>" / "p:<10 digits>" / "" (a key passed in is returned as is)."""
    text = str(value or "").strip()
    if text.startswith(("e:", "p:")):
        return text
    if "@" in text:
        email = norm_email(text)
        return f"e:{email}" if email else ""
    phone = norm_phone(text)
    return f"p:{phone}" if phone else ""


def _person_of(con, key: str, *, create: bool = True) -> str:
    row = con.execute("SELECT person FROM ident WHERE key=?", (key,)).fetchone()
    if row:
        return row["person"]
    if not create:
        return ""
    con.execute("INSERT OR IGNORE INTO ident(key, person) VALUES (?, ?)", (key, key))
    con.execute("INSERT OR IGNORE INTO person(person, created) VALUES (?, ?)", (key, datetime.now(UTC).isoformat()))
    return key


def _keys_of(con, person: str) -> list[str]:
    return [r["key"] for r in con.execute("SELECT key FROM ident WHERE person=?", (person,))]


def link(a: Any, b: Any, *, con=None) -> str:
    """Tie two contact keys to one person (never through a shared office line). Returns the person id ("" when nothing could be linked)."""
    ka, kb = contact_key(a), contact_key(b)
    if not ka or not kb or ka == kb:
        return ""
    if con is None:
        try:
            with connect() as c:
                return link(ka, kb, con=c)
        except Exception as exc:                                          # noqa: BLE001 - identity is best effort, never stops a send path
            LOGGER.warning("conversation.link failed: %s", type(exc).__name__)
            return ""
    if con.execute("SELECT 1 FROM shared WHERE key IN (?, ?)", (ka, kb)).fetchone():
        return ""
    pa, pb = _person_of(con, ka), _person_of(con, kb)
    if pa == pb:
        return pa
    emails_a = {k for k in _keys_of(con, pa) if k.startswith("e:")}
    emails_b = {k for k in _keys_of(con, pb) if k.startswith("e:")}
    if emails_a and emails_b:
        # two e-mail people: only through a phone that is theirs alone. A phone already tied to another e-mail is an office line.
        for k in (ka, kb):
            if k.startswith("p:"):
                con.execute("INSERT OR IGNORE INTO shared(key, why) VALUES (?, 'tied to two e-mail people')", (k,))
                return ""
    keep, drop = sorted((pa, pb))
    con.execute("UPDATE ident SET person=? WHERE person=?", (keep, drop))
    a_row = con.execute("SELECT * FROM person WHERE person=?", (keep,)).fetchone()
    b_row = con.execute("SELECT * FROM person WHERE person=?", (drop,)).fetchone()
    if a_row and b_row:
        name, rank = (b_row["first_name"], b_row["name_rank"]) if (b_row["name_rank"] or 0) > (a_row["name_rank"] or 0) else (a_row["first_name"], a_row["name_rank"])
        owner = a_row["owner_mailbox"] or b_row["owner_mailbox"]
        con.execute("UPDATE person SET first_name=?, name_rank=?, owner_mailbox=? WHERE person=?", (name, rank, owner, keep))
        con.execute("DELETE FROM person WHERE person=?", (drop,))
    return keep


def person_id(contact: Any) -> str:
    key = contact_key(contact)
    if not key:
        return ""
    with connect() as con:
        return _person_of(con, key, create=False) or key


# -- text readers ---------------------------------------------------------------------------------------------------------------------
_QUOTE_CUT = re.compile(r"(?im)^(?:On .{0,200}wrote:|-{2,}\s*Original Message|From:\s.+|>.*)$")


def their_words(text: str) -> str:
    """Their own words: quoted history, signature and legal footer cut."""
    from engine import hot_reply_alerts as hra
    raw = str(text or "")
    m = _QUOTE_CUT.search(raw)
    if m:
        raw = raw[:m.start()]
    return hra.strip_boilerplate(hra.strip_signature(raw)).strip()


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or "")) if s.strip()]


def questions_in(text: str) -> list[str]:
    return [s for s in sentences(text) if s.endswith("?")]


def statements(text: str) -> list[str]:
    return [s for s in sentences(text) if not s.endswith("?")]


SLOTS = ("available", "occupancy", "systems", "photos", "price_floor", "condition", "access", "timeline", "offer_open")

# a question of OURS asking for the slot
ASK = {
    "available": re.compile(r"\b(?:still available|is it available|available\b|still on the market|already under contract)\b", re.I),
    "occupancy": re.compile(r"\b(?:vacant|occupied|occupancy|tenants?|anyone living|who(?:'s| is) living|lives? there|lease)\b", re.I),
    "systems": re.compile(r"\b(?:roof|furnace|hvac|water heater|mechanicals?|plumbing|electrical|foundation|systems?|boiler)\b", re.I),
    "photos": re.compile(r"\b(?:photos?|pictures?|pics|video|walk-?through video)\b", re.I),
    "price_floor": re.compile(r"\b(?:net|bottom[- ]line|lowest (?:cash )?(?:number|price)|seller(?:'s)? (?:number|price)|price (?:does|would) the seller|"
                              r"(?:what|which) price|have in mind|realistic|what (?:does|would|will) the seller (?:need|want|take|accept))\b", re.I),
    "condition": re.compile(r"\b(?:condition|repairs?|known issues|work (?:needed|it needs)|rehab needed)\b", re.I),
    "access": re.compile(r"\b(?:lockbox|lock box|access|showing instructions|get (?:a look )?inside|walk ?it|walkthrough)\b", re.I),
    "timeline": re.compile(r"\b(?:timeline|timing|close by|closing date|how soon|preferred date)\b", re.I),
    "offer_open": re.compile(r"\b(?:open to (?:an? )?(?:as-is |cash |as-is cash )*(?:offer|sale|close)|(?:still )?consider(?:ing)? an as-is|"
                             r"consider an offer|entertain (?:an? )?offer)\b", re.I),
}

# a statement of THEIRS that answers the slot ("unknown" is an answer: we never ask it again)
GIVE = {
    "available": re.compile(r"\b(?:still available|is available|it'?s available|currently available|back on (?:the )?market|still active|"
                            r"under contract|pending|sold|off (?:the )?market|no longer available|not available|accepted an offer|"
                            r"cash offer on the table|waiting (?:for|on) signatures)\b", re.I),
    "occupancy": re.compile(r"\b(?:vacant|empty|tenant[- ]occupied|owner[- ]occupied|occupied|tenants? (?:in place|has been|pays|living|is|are)|"
                            r"(?:has|have|with) (?:a |long[- ]term )?tenants?|tenant in place|section 8|rented(?: at| for)?|month[- ]to[- ]month|"
                            r"lease (?:ends|expires|runs)|nobody (?:lives|living)|no one (?:lives|living)|squatter)\b", re.I),
    "systems": re.compile(r"\b(?:roof|furnace|hvac|a/?c|water heater|boiler|mechanicals?|electrical|plumbing)\b[^.!?\n]{0,120}"
                          r"\b(?:recent|new(?:er)?|updated|replaced|serviced|years?|yrs?|old|original|unknown|not sure|don'?t know|"
                          r"working|works|work(?:ing)? order|good|fine|okay|ok|leak\w*|bad|needs?|no hvac|none)\b|"
                          r"\b(?:ages?|condition) of the (?:roof|furnace|hvac|mechanicals?|systems?)[^.!?\n]{0,60}\b(?:unknown|not known)\b|"
                          r"\bno (?:hvac|central air|furnace)\b", re.I),
    "photos": re.compile(r"\b(?:photos?|pictures?|pics|video)\b[^.!?\n]{0,60}\b(?:online|on (?:the )?(?:mls|listing|zillow|realtor)|in the listing|attached|current|"
                         r"available|sent|here|link)\b|\bgoogle the address\b|\b(?:zillow|realtor\.com|redfin)\b|"
                         r"\b(?:see|view) the (?:interior|exterior|listing)?\s*(?:and (?:interior|exterior) )?(?:photos|pictures)\b|"
                         r"\bsent (?:you )?(?:a |the )?video\b|\bvideo (?:is )?attached\b", re.I),
    "condition": re.compile(r"\b(?:full rehab|full gut|down to the studs|renovated|updated|move[- ]in ready|needs? (?:work|everything|a full|tlc)|"
                            r"cosmetic|as[- ]is|don'?t know (?:the )?condition|condition (?:is )?unknown|no (?:additional )?information on (?:its|the) condition|"
                            r"in good (?:shape|condition)|good condition|major repairs?|not aware of any (?:major )?repairs)\b", re.I),
    "access": re.compile(r"\b(?:lock ?box|combo|code is|call (?:me )?to show|showingtime|showing time|go (?:check it out|take a look)|"
                         r"(?:set|schedule) (?:up )?a showing|(?:happy|glad) to show)\b", re.I),
    "timeline": re.compile(r"\b(?:fast close|quick close|close (?:asap|quickly|fast|before|by)|before the end of the year|ready to go|"
                           r"timeline|by (?:the )?end of (?:the )?(?:month|year))\b", re.I),
    "offer_open": re.compile(r"\b(?:open to (?:an? )?(?:as-is |cash )*offers?|review(?:s)? all offers|consider (?:your|an|any|all) offers?|"
                             r"send (?:over )?(?:an?|your) offer|make (?:an?|your) offer|submit (?:an?|your) offer|motivated|"
                             r"aren'?t they all|room for negotiation|flexib\w+|will consider your offer|put (?:an? )?(?:as-is )?offer together)\b", re.I),
}

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d{2,7})(?:\.\d{2})?\s*([kK])?\b")
_THOUSANDS = re.compile(r"\b(\d{2,3}),(\d{3})\b|\b(\d{2,3})\s?[kK]\b")


def dollar_amounts(text: str) -> list[int]:
    out = []
    for m in _MONEY.finditer(str(text or "")):
        n = int(m.group(1).replace(",", ""))
        if m.group(2):
            n *= 1000
        if 1_000 <= n <= 5_000_000:
            out.append(n)
    return sorted(set(out))


def facts(text: str) -> dict[str, Any]:
    """Slots their message answers (a UNION with deal_ledger.facts, which keeps its own names). Statements only; quoted history, signature and
    legal footer cut first."""
    from engine import deal_ledger
    words = their_words(text)
    out: dict[str, Any] = {}
    said = " \n".join(statements(words))
    for slot, pat in GIVE.items():
        if m := pat.search(said):
            out[slot] = m.group(0)[:80]
    try:
        legacy = deal_ledger.facts(said)
    except Exception:                                                     # noqa: BLE001
        legacy = {}
    for name, slot in (("occupancy", "occupancy"), ("photos_available", "photos"), ("systems_condition", "systems"),
                       ("walkthrough_access", "access"), ("price_floor", "price_floor"), ("monthly_rent", "occupancy")):
        if legacy.get(name) and slot not in out:
            out[slot] = legacy[name]
    if legacy.get("price_floor"):
        out["price_floor"] = legacy["price_floor"]
    elif m := re.search(r"\b(?:would sell|sell (?:it|the property)|seller (?:needs|wants|is at|would take|will take)|needs? to be at|"
                        r"walk away with|net(?:s|ting)?)\b[^.!?\n]{0,40}?\$?\s?(\d{2,3}(?:,\d{3})+|\d{2,3}\s?[kK])\b", words, re.I):
        raw = m.group(1).replace(",", "").lower().strip()
        out["price_floor"] = int(raw[:-1].strip()) * 1000 if raw.endswith("k") else int(raw)
    from engine import hot_reply_alerts as hra
    status = hra.classify_thread_status(words)
    if status:
        out["status"] = status
    elif re.search(r"\b(?:cash offer on the table|waiting (?:for|on) signatures|have (?:an|another) offer)\b", words, re.I):
        out["status"] = "competing_offer"
    if re.search(r"(?i)\b(?:(?:it|house|home|property|this one) (?:has |already |just )*sold|already sold|sold (?:last|this|yesterday|over)|"
                 r"closed (?:last|this|on it)|is (?:off|no longer on) the market)\b", words) and not re.search(r"(?i)\bsold as[- ]is\b", words):
        out["status"] = "sold"
    if re.search(r"(?im)^\s*(?:stop|unsubscribe|remove me|no more)[.!]?\s*$|\b(?:stop (?:e-?mailing|texting|contacting)|remove me from|"
                 r"take me off|do not (?:e-?mail|contact|text) me|don'?t (?:e-?mail|contact|text) me)\b", words):
        out["status"] = "stop"
    if re.search(r"\b(?:no wholesalers?|not open to (?:assignments|wholesalers)|don'?t work with wholesalers)\b", words, re.I):
        out["status"] = "no_wholesalers"
    from core import opt_out as _oo
    if re.search(r"(?i)\b(?:not interested|will pass|we'?ll pass|pass on (?:this|your)|won'?t (?:work|accept)|my folks don'?t want)\b", _oo.scrub(words)):   # v6.7: a negotiating "not interested in <terms>" is no pass
        out.setdefault("status", "pass")
    return out


# the topics of THEIR questions / requests and what an answer to each must mention (unknown topics are not enforced)
TOPICS: dict[str, tuple[re.Pattern[str], re.Pattern[str]]] = {
    "offer": (re.compile(r"\b(?:what(?:'s| is| was| would be) your (?:best )?(?:offer|number|price)|what (?:can|could|would|will) you (?:offer|pay|do)|"
                         r"how much (?:can|could|would|will) you|(?:send|submit|make|put)(?: over| in| together)? (?:me |us )?(?:an?|your)(?: formal| written| best)? offer|"
                         r"formal offer|written offer|best offer|purchase agreement)\b", re.I),
              re.compile(r"\$\s?\d|\boffer\b|\bnumbers?\b|\bprice\b|\bcomps\b|\bwritten\b|\bagreement\b", re.I)),
    "phone": (re.compile(r"\b(?:phone number|number (?:to|I can|we can) (?:reach|call|text)|provide a (?:phone )?number|call me|give me a call|"
                         r"can (?:you|we) (?:call|talk)|good number)\b", re.I),
              re.compile(r"\d{3}[\s.-]?\d{4}|\bcall\b|\btext\b|\bemail\b|\be-mail\b|\bphone\b", re.I)),
    "pof": (re.compile(r"\b(?:proof of funds|pof|pre-?approval|lender letter)\b", re.I),
            re.compile(r"\b(?:proof of funds|pof|title|earnest|funds)\b", re.I)),
    "license": (re.compile(r"\b(?:are you (?:a |an )?(?:licensed|realtor|agent|broker)|buyer or (?:a )?realtor|represented|buyer'?s agent|your own agent|"
                           r"working with an agent)\b", re.I),
                re.compile(r"\b(?:principal|not a licensed|unrepresented|buying for myself|no (?:realtor|agent)|investor|my own behalf)\b", re.I)),
    "identity": (re.compile(r"\b(?:who are you|what company|your (?:full|last) name|what is your name|which company)\b", re.I),
                 re.compile(r"\b(?:maharsh|khatri)\b", re.I)),
    "showing": (re.compile(r"\b(?:want to see|like to see|interested in (?:seeing|a tour)|schedule a (?:showing|viewing|walk)|"
                           r"(?:don'?t|do not) need to see|see (?:the )?interior|when (?:can|could|would) you (?:see|view|walk))\b", re.I),
                re.compile(r"\b(?:video|photos?|walk|lockbox|buyer|see|showing|inspection|view)\b", re.I)),
    "assignment": (re.compile(r"\b(?:assign(?:ing|ment)?|wholesal\w+|reselling|own (?:investment )?portfolio|contingent upon securing|another purchaser|end buyer)\b", re.I),
                   re.compile(r"\b(?:principal|assign\w*|close|closing|title|purchas\w+|myself|partner)\b", re.I)),
    "email": (re.compile(r"\b(?:what'?s (?:a|your) (?:good )?e-?mail|your e-?mail|e-?mail address)\b", re.I),
              re.compile(r"@|\be-?mail\b", re.I)),
    "deposit": (re.compile(r"\b(?:earnest money|deposit|emd)\b[^.?]*\?", re.I),
                re.compile(r"\b(?:earnest|deposit|emd|\$\s?\d)\b", re.I)),
    "close": (re.compile(r"\b(?:when (?:can|could) you close|how (?:fast|soon|quickly) can you close|closing date)\b", re.I),
              re.compile(r"\b(?:close|closing|days|date)\b", re.I)),
    "entity": (re.compile(r"\b(?:individually or through|business entity|through an? (?:llc|entity))\b", re.I),
               re.compile(r"\b(?:entity|llc|individual|myself|name|principal)\b", re.I)),
}
_REQUEST = re.compile(r"^\s*(?:please|kindly|can you|could you|would you|send|provide|let me know|does|do|did|are|is|can|could|would|will|"
                      r"what|whats|what's|when|where|how|who|which)\b|\b(?:not received|haven'?t received|still waiting on|waiting for) (?:any |an? |your )?"
                      r"(?:formal |written )?(?:offer|number)\b", re.I)


def question_topics(text: str) -> list[str]:
    """The topics their latest message asks about (questions and requests); topics we can't classify are not listed."""
    words = their_words(text)
    asks = [s for s in sentences(words) if s.endswith("?") or _REQUEST.search(s)]
    blob = " ".join(asks)
    return [topic for topic, (ask, _ok) in TOPICS.items() if ask.search(blob)]


def unanswered_topics(body: str, topics: Iterable[str]) -> list[str]:
    text = re.sub(r"(?im)^\s*(?:hi|hello|hey)\b[^\n,]{0,40},", "", str(body or ""))
    return [t for t in topics if t in TOPICS and not TOPICS[t][1].search(text)]


def asked_slots(body: str) -> list[str]:
    """Slots a draft of OURS asks for (its question sentences only)."""
    out: list[str] = []
    for q in questions_in(str(body or "")):
        out.extend(slot for slot, pat in ASK.items() if pat.search(q) and slot not in out)
    return out


ANNOYED = re.compile(
    r"\b(?:so many (?:of these )?(?:type )?e-?mails?|so many emails|receiving so many|stop wasting my time|wasting my time|time waster|"
    r"already told you|already answered|i answered (?:this|that)|asked (?:me )?(?:that|this|the same (?:questions?|thing)) (?:already|multiple times|again)|"
    r"same questions? (?:multiple|again|over)|please (?:read|stop)|read the emails carefully|you keep (?:asking|sending|emailing)|"
    r"who is this|is this (?:a )?spam|this is spam|spamming|again\?{1,}|\?{3,}|!{3,}|you(?:'re| are) just like all the others|"
    r"stop (?:e-?mailing|texting|contacting)|leave me alone)\b", re.I)


def annoyed(text: str) -> bool:
    return bool(ANNOYED.search(their_words(text) or str(text or "")))


GENERIC = (
    ("floating", re.compile(r"\bjust floating this back\b", re.I)),
    ("backup", re.compile(r"\bkeep me in mind as (?:a )?(?:cash )?backup\b", re.I)),
    ("following_up", re.compile(r"\bfollowing up on my (?:last|previous) (?:e-?mail|note|message)\b", re.I)),
    ("circling_back", re.compile(r"\bcircling back\b", re.I)),
    ("any_update", re.compile(r"\bany updates?\b", re.I)),
    ("walkthrough_slot", re.compile(r"\bwould [^.?!\n]{1,40} work for a walk-?through\b", re.I)),
    ("checking_in", re.compile(r"\bjust checking (?:in|back)\b|\bchecking in\b", re.I)),
    ("touching_base", re.compile(r"\btouching base\b", re.I)),
)
BACKUP = re.compile(r"\b(?:keep me in mind as (?:a )?(?:cash )?backup|as a (?:cash )?backup(?: offer)?|backup offer)\b", re.I)
_HI_THERE = re.compile(r"^\s*hi there\s*,", re.I | re.M)
_GREETING = re.compile(r"^\s*(?:hi|hello|hey|dear)\s+([^,\n]{1,40}),", re.I | re.M)


def body_hash(body: str) -> str:
    text = re.sub(r"(?im)^\s*(?:hi|hello|hey|dear)\b[^\n,]{0,40},", "", str(body or ""))
    text = re.split(r"(?im)^\s*(?:thanks|thank you|best|regards)\s*,?\s*$", text)[0]
    return hashlib.sha256(" ".join(re.findall(r"[a-z0-9$]+", text.lower())).encode()).hexdigest()[:20]


_SUFFIX = {"street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "court": "ct", "lane": "ln", "boulevard": "blvd", "place": "pl",
           "circle": "cir", "terrace": "ter", "highway": "hwy", "parkway": "pkwy", "north": "n", "south": "s", "east": "e", "west": "w"}


def prop_key(street: Any = "", canonical: Any = "") -> str:
    """The property: the normalized street, so every send path (some know only the street, some the canonical id
    state|county|address|unit) lands on one key; with no street, the address part of the canonical id."""
    source = street
    if not source and canonical:
        parts = str(canonical).split("|")
        source = " ".join(p for p in parts[2:4] if p) if len(parts) >= 3 else str(canonical)
    words = re.findall(r"[a-z0-9]+", str(source or "").lower())
    return " ".join(_SUFFIX.get(w, w) for w in words)


# -- recording ------------------------------------------------------------------------------------------------------------------------
NAME_RANK = {"signature": 3, "display": 2, "listing": 1}


def _set_name(con, person: str, name: str, source: str) -> None:
    from engine import reply_brain
    clean = reply_brain.clean_name(name or "")
    if not clean:
        return
    rank = NAME_RANK.get(source, 1)
    row = con.execute("SELECT name_rank FROM person WHERE person=?", (person,)).fetchone()
    if row is None or rank >= (row["name_rank"] or 0):
        con.execute("UPDATE person SET first_name=?, name_rank=? WHERE person=?", (clean, rank, person))


def record(contact: Any, *, channel: str, direction: str, kind: str = "", text: str = "", mailbox: str = "", street: str = "",
           canonical: str = "", message_id: str = "", ts: datetime | None = None, name: str = "", display_name: str = "",
           automated: bool = True, source: str = "live", link_to: Iterable[Any] = (), con=None) -> bool:
    """Append one event (idempotent on message_id / dedupe). Never raises: a send path keeps going when the store is unreadable."""
    if not ENABLED and source == "live":
        return False
    if con is None:
        try:
            with connect() as c:
                return record(contact, channel=channel, direction=direction, kind=kind, text=text, mailbox=mailbox, street=street,
                              canonical=canonical, message_id=message_id, ts=ts, name=name, display_name=display_name,
                              automated=automated, source=source, link_to=link_to, con=c)
        except Exception as exc:                                          # noqa: BLE001
            LOGGER.warning("conversation.record failed: %s", type(exc).__name__)
            return False
    key = contact_key(contact)
    if not key:
        return False
    ts = (ts or datetime.now(UTC)).astimezone(UTC)
    person = _person_of(con, key)
    for other in link_to:
        if contact_key(other):
            person = link(key, other, con=con) or person
    prop = prop_key(street, canonical)
    if direction == "in":
        f = facts(text)
        asked, topics = [], question_topics(text)
        numbers = sorted({*dollar_amounts(their_words(text)), *([int(f["price_floor"])] if isinstance(f.get("price_floor"), int) else [])})
        flag = int(annoyed(text))
        status = str(f.pop("status", "") or "")
        from engine import reply_brain
        _set_name(con, person, reply_brain.signature_name(text) or reply_brain.bare_signature_name(text), "signature")
        _set_name(con, person, display_name, "display")
        if key.startswith("e:"):
            from engine import hot_reply_alerts as hra
            for phone in hra.phones_in(text)[:1]:              # the agent's own signature number (operator numbers never)
                link(key, phone, con=con)
    else:
        f, topics, flag, status = {}, [], 0, ""
        asked = asked_slots(text) if text else _KIND_ASKS.get(kind, [])
        numbers = dollar_amounts(text)
        _set_name(con, person, name, "listing")
        if channel == "email" and mailbox:
            con.execute("UPDATE person SET owner_mailbox=? WHERE person=? AND COALESCE(owner_mailbox,'')=''", (mailbox, person))
    dedupe = f"{channel}|{direction}|{message_id}" if message_id else \
        f"{channel}|{direction}|{key}|{ts.isoformat()[:16]}|{body_hash(text)}"
    cur = con.execute(
        "INSERT OR IGNORE INTO events(dedupe, ts, contact, channel, mailbox, direction, kind, property, message_id, body_hash, asked, facts, "
        "questions, numbers, annoyed, automated, status, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (dedupe, ts.isoformat(), key, channel, mailbox, direction, kind or ("reply" if direction == "in" else ""), prop, message_id,
         body_hash(text) if text else "", json.dumps(asked), json.dumps(sorted(f)), json.dumps(topics), json.dumps(numbers), flag,
         int(bool(automated)), status, source))
    return bool(cur.rowcount)


# slots a stored send without its body asked (the backfill reads send records that never kept the text)
_KIND_ASKS = {"touch1": ["available", "occupancy", "systems", "photos", "price_floor"], "cold": ["available", "occupancy", "systems", "photos"],
              "touch2": ["available"], "touch3": ["offer_open"]}


# -- state ------------------------------------------------------------------------------------------------------------------------------
@dataclass
class PersonState:
    person: str = ""
    keys: list[str] = field(default_factory=list)
    first_name: str = ""
    owner_mailbox: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def inbound(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e["direction"] == "in"]

    @property
    def outbound(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e["direction"] == "out"]

    @property
    def last(self) -> dict[str, Any] | None:
        return self.events[-1] if self.events else None

    @property
    def last_in(self) -> dict[str, Any] | None:
        return self.inbound[-1] if self.inbound else None

    @property
    def last_out(self) -> dict[str, Any] | None:
        return self.outbound[-1] if self.outbound else None

    @property
    def replied_ever(self) -> bool:
        return bool(self.inbound)

    @property
    def ball(self) -> str:
        return "" if not self.events else "them" if self.events[-1]["direction"] == "in" else "us"

    def after_last_in(self) -> list[dict[str, Any]]:
        t = self.last_in["_ts"] if self.last_in else None
        return [e for e in self.outbound if t is None or e["_ts"] > t]

    def unprompted_since_reply(self) -> list[dict[str, Any]]:
        return [e for e in self.after_last_in() if e["automated"] and e["kind"] in UNPROMPTED_KINDS]

    def answered(self, prop: str) -> set[str]:
        return {slot for e in self.inbound if not prop or not e["property"] or e["property"] == prop for slot in e["facts"]}

    def asks(self, prop: str, slot: str) -> list[datetime]:
        return [e["_ts"] for e in self.outbound if slot in e["asked"] and (not prop or not e["property"] or e["property"] == prop)]

    @property
    def annoyed(self) -> bool:
        return bool(self.last_in and self.last_in["annoyed"])

    def latest_status(self, prop: str = "") -> str:
        for e in reversed(self.inbound):
            if e["status"] and (not prop or not e["property"] or e["property"] == prop):
                return e["status"]
        return ""

    def live_properties(self, now: datetime) -> set[str]:
        """Properties with a touch or a message inside LIVE_WINDOW that their latest message there didn't settle."""
        out = set()
        for e in self.events:
            if e["property"] and now - e["_ts"] <= LIVE_WINDOW:
                out.add(e["property"])
        return {p for p in out if self.latest_status(p) not in ("under_contract", "sold", "dead", "pass", "no_wholesalers", "stop")}


def _row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["_ts"] = datetime.fromisoformat(d["ts"])
    for k in ("asked", "facts", "questions", "numbers"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    return d


def person_state(contact: Any, *, con=None, extra: Iterable[Any] = ()) -> PersonState:
    if con is None:
        with connect() as c:
            return person_state(contact, con=c, extra=extra)
    keys = [k for k in (contact_key(contact), *(contact_key(x) for x in extra)) if k]
    persons = {p for k in keys if (p := _person_of(con, k, create=False))}
    all_keys = sorted({k for p in persons for k in _keys_of(con, p)} | set(keys))
    ps = PersonState(person=sorted(persons)[0] if persons else (keys[0] if keys else ""), keys=all_keys)
    best = -1
    for p in sorted(persons):
        row = con.execute("SELECT * FROM person WHERE person=?", (p,)).fetchone()
        if row:
            if row["first_name"] and (row["name_rank"] or 0) > best:
                ps.first_name, best = row["first_name"], row["name_rank"] or 0
            ps.owner_mailbox = ps.owner_mailbox or row["owner_mailbox"] or ""
    if all_keys:
        marks = ",".join("?" * len(all_keys))
        ps.events = [_row(r) for r in con.execute(f"SELECT * FROM events WHERE contact IN ({marks}) ORDER BY ts, id", all_keys)]
    return ps


# -- the gate ----------------------------------------------------------------------------------------------------------------------------
@dataclass
class Decision:
    ok: bool
    reason: str = ""
    retry_at: datetime | None = None

    def __bool__(self) -> bool:
        return self.ok


OK = Decision(True)


def _et_day(t: datetime) -> Any:
    return t.astimezone(ET).date()


def may_send(contact: Any, channel: str, kind: str, body: str = "", property: str = "", now: datetime | None = None, *,
             mailbox: str = "", human: bool = False, healthy_mailboxes: Iterable[str] | None = None, extra_contacts: Iterable[Any] = (),
             canonical: str = "", their_channel_ok: bool = True, record_refusal: bool = True,
             restate_written: bool = False) -> Decision:
    """RULES (v6.6 Part B), in order; the first that fails is the reason:
       12 annoyed: their latest message is annoyed -> one salvage reply ever, nothing else
        1 ball: they wrote last (any channel, any mailbox) -> only an answer to it (reply / salvage)
        2 answer first: an answer must address every question topic in their latest message
        3 cold cap: a person who never replied gets at most 3 automated touches in all
        4 warm cadence: after a reply, one follow-up after 72 h of silence, a check-in 14 days later, then nothing
        5 one live thread: no cold touch on a second property while another of theirs is live
        6 one channel a day: no e-mail and text on the same Eastern day (unless they used both, or this answers them in their channel)
        7 sticky mailbox: e-mail leaves from their owner mailbox (or the one they last wrote to) unless the owner is unhealthy
        8 no re-ask: a slot they answered never again; one we asked and they ignored once more after 72 h; never a third time
        9 no generic filler on an engaged thread; the backup line only after they said under contract
       10 greeting: never "Hi there," when we know their first name
       11 daily cap: one unprompted touch a day, three answers
        + never the same body twice in 7 days, never the same dollar figure again after they answered it
    """
    if not ENABLED or human or kind in EXCLUDED_KINDS:
        return OK
    now = (now or datetime.now(UTC)).astimezone(UTC)
    key = contact_key(contact)
    if not key:
        return OK
    try:
        with connect() as con:
            ps = person_state(key, con=con, extra=extra_contacts)
            row = con.execute("SELECT verdict, ts FROM salvage WHERE person=?", (ps.person,)).fetchone() if ps.person else None
            salvaged = bool(row)
            quiet = bool(row and row["verdict"] == "HOPELESS" and now - _parse(row["ts"]) < HOPELESS_QUIET)    # v6.6 Part E: 60 quiet days
            is_answer = kind in ANSWER_KINDS or (kind in ("auto", "") and ps.ball == "them")
            if quiet and not is_answer:
                decision = Decision(False, "salvage_quiet_60d", _parse(row["ts"]) + HOPELESS_QUIET)
            else:
                decision = _decide(ps, channel, kind, body, prop_key(property, canonical), now, mailbox, healthy_mailboxes, salvaged,
                                   restate_written=restate_written)
            if not decision.ok and record_refusal:
                reason = decision.reason.split(":")[0]
                # v8.2 (Dec 16: 24,049 refusal rows in 24 h, 218 distinct): the same refusal is written once an hour, not every cycle
                if not (DISTINCT_REFUSALS and con.execute(
                        "SELECT 1 FROM refusals WHERE contact=? AND kind=? AND reason=? AND ts>=? LIMIT 1",
                        (key, kind, reason, (now - REFUSAL_REPEAT).isoformat())).fetchone()):
                    con.execute("INSERT INTO refusals(ts, contact, channel, kind, reason) VALUES (?,?,?,?,?)",
                                (now.isoformat(), key, channel, kind, reason))
            return decision
    except Exception as exc:                                              # noqa: BLE001 - fail CLOSED
        LOGGER.warning("conversation.may_send unreadable store: %s", type(exc).__name__)
        return Decision(False, "conversation_store_unreadable", now + timedelta(minutes=10))


# v8.2 (2026-12-17): every live deal (deal_ledger.active_buyer_deal: under contract, buyer hunt / matched, a written offer on record, a
# seller floor or walkthrough stage) is "active": its buyer pitches are never held by the cross-deal cold cap. Off = the v8.1 test below.
ACTIVE_DEALS_V82 = True


def _is_active_buyer_deal(prop: str) -> bool:
    """True when `prop` is an active UNDER_CONTRACT or viable BUYER_HUNT deal (v8.2: any live deal, deal_ledger.active_buyer_deal)."""
    if not prop:
        return False
    try:
        from engine import deal_ledger, deal_underwriting
        if not deal_ledger.path().exists():
            return False
        want = prop_key(prop)
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if not isinstance(d, dict) or d.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
                continue
            if prop_key(str(d.get("street") or "")) != want:
                continue
            if ACTIVE_DEALS_V82:
                return deal_ledger.active_buyer_deal(d)
            if d.get("stage") == "UNDER_CONTRACT" or d.get("contract_executed"):
                return True
            if d.get("status") == "BUYER_HUNT":
                return bool(deal_underwriting.is_viable_for_buyer_blast(d)[0])
            return False
    except Exception:  # noqa: BLE001
        return False
    return False


# v8.1 (2026-12-16): the cross-deal cold cap (3 unanswered touches across every property) starved the shortlists of live deals: on Dec 16
# a Columbus deal had 14 of 25 buyer pitches skipped as cold_cap, a second deal 24, an Indiana deal 19. A buyer pitch on a live, viable deal
# (the seller's floor or our offer is known, a walkthrough is open, or a buyer is matched) is news to the buyer: it is held by the
# per-deal limit (the pitch and one follow-up) and the daily per-person cap instead. Stop lists, dedupe and body rules are unchanged.
WARM_DEAL_PITCH = True
_WARM_PITCH_STAGES = {"FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "WALKTHROUGH_BOOKED", "BUYER_MATCHED"}


def _is_warm_buyer_deal(prop: str) -> bool:
    if not prop:
        return False
    try:
        from engine import deal_ledger, deal_underwriting
        if not deal_ledger.path().exists():
            return False
        want = prop_key(prop)
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if not isinstance(d, dict) or d.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
                continue
            if prop_key(str(d.get("street") or "")) != want:
                continue
            if d.get("no_wholesalers") or d.get("no_assignment"):
                return False
            if d.get("stage") in _WARM_PITCH_STAGES or deal_ledger.offers_made(d):
                return bool(deal_underwriting.is_viable_for_buyer_blast(d)[0])
            return False
    except Exception:  # noqa: BLE001
        return False
    return False


def _decide(ps: PersonState, channel: str, kind: str, body: str, prop: str, now: datetime, mailbox: str,
            healthy: Iterable[str] | None, salvaged: bool, *, restate_written: bool = False) -> Decision:
    if not ps.events:
        return _body_rules(ps, kind, body, prop, now, engaged=False)
    is_answer = kind in ANSWER_KINDS or (kind in ("auto", "") and ps.ball == "them")
    unprompted = not is_answer
    if ps.annoyed and kind != "salvage":
        return Decision(False, "annoyed")
    if kind == "salvage" and salvaged:
        return Decision(False, "salvage_once")
    if kind == "correction":                                        # 2026-12-11 (owner): correcting a false statement we sent is not held
        week = now - CORRECTION_GAP                                  # by the cadence rules; one per person per 7 days, body rules still apply
        if any(e["kind"] == "correction" and e["_ts"] >= week for e in ps.outbound):
            return Decision(False, "correction_once_7d")
        return _body_rules(ps, kind, body, prop, now, engaged=True)
    if unprompted and ps.ball == "them":
        return Decision(False, "ball_with_them")
    if kind in ("touch2", "touch3", "touch4") and ps.replied_ever:      # v6.6 Part F: a cold bump only to a person who never replied anywhere
        return Decision(False, f"{kind}_after_reply")
    if is_answer and ps.last_in:
        if missed := unanswered_topics(body, ps.last_in["questions"]):
            return Decision(False, "unanswered_question:" + ",".join(missed))
    automated = [e for e in ps.outbound if e["automated"]]
    is_active_deal_pitch = kind == "buyer_hunt_pitch" or (kind == "buyer_pitch" and _is_active_buyer_deal(prop))
    if is_active_deal_pitch:
        # v7.3 / v8.0: verified buyers on UNDER_CONTRACT / viable BUYER_HUNT deals are exempt from cold_cap (preserving DNC/opt-out/dup guards).
        if not ACTIVE_DEAL_BUYER_EXEMPT:
            same = [e for e in automated if prop and e["property"] == prop]
            if not ps.replied_ever and len(same) >= HUNT_PITCHES_PER_DEAL:
                return Decision(False, "cold_cap")
    elif WARM_DEAL_PITCH and kind == "buyer_pitch" and _is_warm_buyer_deal(prop):
        same = [e for e in automated if prop and e["property"] == prop]
        if not ps.replied_ever and len(same) >= HUNT_PITCHES_PER_DEAL:
            return Decision(False, "deal_touches_2" if ACTIVE_DEALS_V82 else "cold_cap")
    elif unprompted and not ps.replied_ever and len(automated) >= COLD_CAP:
        return Decision(False, "cold_cap")
    if unprompted and ps.replied_ever:
        bumps = ps.unprompted_since_reply()
        if kind in ("buyer_pitch", "buyer_hunt_pitch"):             # v6.8: a new deal is news to a buyer: the warm limits are per deal
            bumps = [e for e in bumps if not prop or not e["property"] or e["property"] == prop]
        last_out = ps.last_out["_ts"] if ps.last_out else None
        if kind == "buyer_checkin":                                 # v7.1: the buyer relationship cadence (engine/buyer_relationships.py):
            checks = [e for e in bumps if e["kind"] == "buyer_checkin"]  # weekly at most, 3 unanswered in a row, then quiet
            if len(checks) >= BUYER_CHECKIN_UNANSWERED:
                return Decision(False, "checkin_unanswered_3")
            if last_out and now - last_out < BUYER_CHECKIN_GAP:
                return Decision(False, "checkin_gap_6d", last_out + BUYER_CHECKIN_GAP)
            bumps = []
        if len(bumps) >= 2:
            return Decision(False, "warm_done")
        if kind in ("buyer_pitch", "buyer_hunt_pitch"):             # one pitch + one follow-up per deal, 48 h apart
            if bumps and now - bumps[0]["_ts"] < BUYER_FOLLOWUP_WAIT:
                return Decision(False, "buyer_followup_48h", bumps[0]["_ts"] + BUYER_FOLLOWUP_WAIT)
        elif not bumps and last_out and now - last_out < WARM_FIRST_WAIT:
            return Decision(False, "warm_wait_72h", last_out + WARM_FIRST_WAIT)
        elif len(bumps) == 1 and now - bumps[0]["_ts"] < WARM_QUIET:
            return Decision(False, "warm_quiet_14d", bumps[0]["_ts"] + WARM_QUIET)
    if kind in COLD_KINDS and prop:
        others = ps.live_properties(now) - {prop}
        if others:
            return Decision(False, "one_live_thread")
    today = _et_day(now)
    other = {"email": ("sms", "gv"), "sms": ("email",), "gv": ("email",)}.get(channel, ())
    sent_other_today = any(e["channel"] in other and _et_day(e["_ts"]) == today for e in ps.outbound)
    used_both = {e["channel"] for e in ps.inbound if _et_day(e["_ts"]) == today} >= {channel, *other[:1]}
    answers_their_channel = is_answer and ps.last_in and ps.last_in["channel"] in ({channel} | ({"sms", "gv"} if channel != "email" else set()))
    if sent_other_today and not used_both and not answers_their_channel:
        return Decision(False, "one_channel_a_day", datetime.combine(today + timedelta(days=1), datetime.min.time(), ET).replace(hour=9))
    if channel == "email" and mailbox and ps.owner_mailbox and mailbox != ps.owner_mailbox:
        wrote_to = {e["mailbox"] for e in ps.inbound if e["channel"] == "email" and e["mailbox"]}
        healthy_set = set(healthy) if healthy is not None else None
        if not (is_answer and mailbox in wrote_to) and not (healthy_set is not None and ps.owner_mailbox not in healthy_set):
            return Decision(False, f"not_owner_mailbox:{ps.owner_mailbox}")
    todays = [e for e in ps.outbound if e["automated"] and _et_day(e["_ts"]) == today]
    if unprompted and not (ACTIVE_DEAL_BUYER_EXEMPT and is_active_deal_pitch) and sum(1 for e in todays if e["kind"] in UNPROMPTED_KINDS) >= (
            BUYER_PITCHES_PER_DAY if kind in ("buyer_pitch", "buyer_hunt_pitch") else UNPROMPTED_PER_DAY):
        return Decision(False, "daily_cap")
    live_session = bool(
        LIVE_SESSION_FAST_LANE
        and ps.last_in is not None
        and now - ps.last_in["_ts"] <= LIVE_SESSION_WINDOW
        and (
            any(abs((ps.last_in["_ts"] - e["_ts"]).total_seconds()) <= LIVE_SESSION_WINDOW.total_seconds() for e in ps.outbound)
            or sum(1 for e in ps.inbound if _et_day(e["_ts"]) == today) >= 2
        )
    )
    answer_cap = LIVE_SESSION_ANSWERS_PER_DAY if live_session else ANSWERS_PER_DAY
    if ENGAGED_ANSWER_EXEMPT and is_answer and ps.last_in is not None and now - ps.last_in["_ts"] <= ENGAGED_WINDOW:
        # v8.2.5 (Dec 16 pack, failure 15): an agent who texted us in the last 24 hours is a live conversation, not a cold number:
        # only the anti-loop ceiling applies to our answers (the old cap left the agent's 19:50Z text on an active deal unanswered)
        answer_cap = max(answer_cap, ENGAGED_ANSWER_CEILING)
    if is_answer and sum(1 for e in todays if e["kind"] in ANSWER_KINDS) >= answer_cap:
        return Decision(False, "daily_answer_cap")
    h = body_hash(body) if body else ""
    if h and any(e["body_hash"] == h and now - e["_ts"] <= DUPLICATE_WINDOW
                 and (not is_answer or not prop or not e["property"] or e["property"] == prop)
                 for e in ps.outbound):
        return Decision(False, "duplicate_body")
    standing = last_number_sent(ps, prop) if (RESTATE_WRITTEN and restate_written) else None
    for n in dollar_amounts(body):
        if standing is not None and n == standing:
            continue                                # v8.2.2: the written letter they asked for restates the number already on the table
        sent = [e["_ts"] for e in ps.outbound if n in e["numbers"] and (not prop or not e["property"] or e["property"] == prop)]
        if sent and any(i["_ts"] > max(sent) for i in ps.inbound) and not re.search(
                r"\b(?:what (?:was|is) your offer|remind me|resend|send (?:it )?again)\b", " ".join(q for q in ps.last_in["questions"]) if ps.last_in else "", re.I):
            return Decision(False, f"repeat_number:{n}")
    return _body_rules(ps, kind, body, prop, now, engaged=ps.replied_ever)


def last_number_sent(ps: PersonState, prop: str) -> int | None:
    """v8.2.2: the highest figure in our latest outbound message on this property that named one (the offer on the table)."""
    rows = [e for e in ps.outbound if e["numbers"] and (not prop or not e["property"] or e["property"] == prop)]
    if not rows:
        return None
    return max(max(rows, key=lambda e: e["_ts"])["numbers"])


def _body_rules(ps: PersonState, kind: str, body: str, prop: str, now: datetime, *, engaged: bool) -> Decision:
    if not body:
        return OK
    for slot in ([] if kind == "buyer_checkin" else asked_slots(body)):   # v7.1: buy-box questions are tracked by engine/buy_box
        if slot in ps.answered(prop):
            return Decision(False, f"reask:{slot}")
        asks = ps.asks(prop, slot)
        if len(asks) >= 2:
            return Decision(False, f"asked_twice:{slot}")
        if asks and now - max(asks) < REASK_WAIT:
            return Decision(False, f"reask_too_soon:{slot}", max(asks) + REASK_WAIT)
    for name, pat in GENERIC:
        if pat.search(body) and (engaged or kind != "touch2"):
            if name == "backup" and ps.latest_status(prop) in ("under_contract", "competing_offer"):
                continue
            return Decision(False, f"generic:{name}")
    if BACKUP.search(body) and ps.latest_status(prop) not in ("under_contract", "competing_offer"):
        return Decision(False, "backup_on_open_thread")
    if ps.first_name and _HI_THERE.search(body):
        return Decision(False, "greeting_hi_there")
    return OK


# -- one-line adapters for the send paths --------------------------------------------------------------------------------------------------
def item_kind(item: dict[str, Any]) -> str:
    """The conversation kind of a sender queue item: a partner note, a follow-up stage, a warm thread answer ("auto": an answer when they wrote
    last, else unprompted) or a cold first touch."""
    kind = str(item.get("kind") or "").lower()
    if item.get("track") == "partner":
        return "partner_note"
    if kind in ("touch2", "touch3", "touch4", "warm_followup", "salvage", "reply"):
        return kind
    subject = str(item.get("subject") or "").lstrip().lower()
    if item.get("warm") or item.get("in_reply_to") or subject.startswith(("re:", "fwd:", "fw:")):
        return "auto"
    return "touch1"


def gate_item(item: dict[str, Any], body: str | None = None, now: datetime | None = None, *, mailbox: str = "",
              record_refusal: bool = True, healthy_mailboxes: Iterable[str] | None = None) -> Decision:
    """may_send for a national_autopilot queue item (e-mail)."""
    return may_send(str(item.get("to") or ""), "email", item_kind(item), item.get("body") if body is None else body,
                    str(item.get("street") or ""), now, mailbox=mailbox, canonical=str(item.get("canonical_property_id") or ""),
                    extra_contacts=[item.get("agent_phone") or ""], record_refusal=record_refusal, healthy_mailboxes=healthy_mailboxes)


def touch2_block(rec: dict[str, Any], now: datetime | None = None) -> str:
    """Why a Touch-2 bump of `rec` (a send record) must not go: they answered on ANY channel or mailbox after it (a Telnyx text, a Voice
    message, an e-mail to another mailbox), or the person's gate refuses an unprompted touch. '' = nothing in the way."""
    if not ENABLED:
        return ""
    to = str(rec.get("to") or "")
    try:
        ps = person_state(to, extra=[rec.get("agent_phone") or ""])
    except Exception:                                                     # noqa: BLE001 - can't tell = no bump
        return "cannot tell: conversation store unreadable"
    since = _parse(rec.get("timestamp")) or datetime.min.replace(tzinfo=UTC)
    answered = [e for e in ps.inbound if e["_ts"] > since]
    if answered:
        return f"they replied ({answered[-1]['channel']}, conversation memory)"
    return refused(may_send(to, "email", "touch2", "", str(rec.get("street") or ""), now, extra_contacts=[rec.get("agent_phone") or ""],
                            record_refusal=False))


def refused(decision: Decision) -> str:
    """'' when allowed, else "conversation: <reason>" (the send paths' one-line form)."""
    return "" if decision else f"conversation: {decision.reason}"


# -- reply writers (v6.6 Part D) ----------------------------------------------------------------------------------------------------------
WRAP_UP = "Thanks, that gives me what I need. I'm running my numbers now and will come back to you here by email."
FACT_KEYS = {                                  # deal_ledger fact keys -> the slot they answer
    "occupancy": ("occupancy",),
    "systems": ("systems_condition", "roof_age", "furnace_age", "water_heater_age"),
    "photos": ("photos_available", "photos_external", "video_received", "media_condition"),
    "price_floor": ("price_floor",),
}
_FUTURE_MEDIA = re.compile(r"\b(?:will|i'?ll|can|could|going to|gonna|let me|try to|plan to)\s+(?:\w+\s+){0,2}(?:send|share|get|forward|upload)\b"
                           r"|\b(?:no|don'?t have|not)\s+(?:any\s+)?(?:photos|pictures|pics|video)\b", re.I)


def media_in(inb: Any, core: str) -> bool:
    """Real property materials in THIS message: an attachment, a photo / video link, or "photos are on the listing" said as a fact. A promise
    to send them later, a "no photos", or a question about photos is not materials (the audit's "Thanks for sending the property materials"
    went to replies that had none)."""
    if getattr(inb, "property_attachments", None):
        return True
    from engine import media_analyzer
    if media_analyzer.property_links(core):
        return True
    said = " ".join(statements(core))
    return bool(media_analyzer.LISTING_PHOTOS.search(said)) and not _FUTURE_MEDIA.search(said)


def says_under_contract(text: str) -> bool:
    """Their own words (signature and legal footer stripped) say under contract / pending: the only time the backup line may go."""
    from engine import hot_reply_alerts as hra
    words = hra.strip_boilerplate(hra.strip_signature(their_words(text)))
    if hra.classify_thread_status(words) == "under_contract":
        return True
    said = " ".join(statements(words))
    return bool(re.search(r"(?i)\b(?:is|it'?s|we have (?:it|this(?: one)?)|currently|already|now)\s+(?:\w+\s+){0,2}(?:under contract|pending)\b", said)
                and not re.search(r"(?i)\b(?:not|no longer|isn'?t|was|fell|back on)\b[^.]{0,20}\b(?:under contract|pending)\b", said))


ESIGN_DOMAINS = ("dotloop.com", "docusign.net", "docusign.com")
_ESIGN_ASK = re.compile(r"\b(?:please (?:review and )?sign|(?:review|ready) (?:and|to) sign|signature (?:requested|needed|required)|"
                        r"has sent you (?:a )?(?:document|loop|envelope)|invited you to (?:sign|a loop)|action required|needs your signature)\b", re.I)


def esign_notice(sender: str, subject: str, text: str = "") -> bool:
    """A dotloop / DocuSign message asking us to sign: [SIGN-NOW] push only (never answered, never auto-signed: a binding signature is
    the operator's own act)."""
    domain = str(sender or "").strip().lower().rpartition("@")[2]
    if not any(domain == d or domain.endswith("." + d) for d in ESIGN_DOMAINS):
        return False
    return bool(_ESIGN_ASK.search(f"{subject}\n{text[:2000]}"))


def sign_now(inb: Any, street: str = "") -> bool:
    """One [SIGN-NOW] phone push per message (ledger-deduped by message id). No street in the push (ntfy topics are public)."""
    if not ENABLED or not esign_notice(getattr(inb, "sender", ""), getattr(inb, "subject", ""), getattr(inb, "text", "")):
        return False
    from engine import push_notify
    mid = str(getattr(inb, "message_id", "") or "")
    return bool(push_notify.send_push("[SIGN-NOW] a document is waiting for your signature",
                                      f"A transaction platform sent a signing request to {getattr(inb, 'mailbox', '') or 'a mailbox'}. "
                                      "Open it from your inbox; nothing is signed automatically.", priority="high",
                                      dedup_key=f"signnow:{hashlib.sha256(mid.encode()).hexdigest()[:16]}", category="ready_to_sign"))


def single_live_property(contact: Any, now: datetime | None = None) -> str:
    """The person's ONE live property key (touched or answered in the last 14 days), else '' (none, or more than one: never guessed)."""
    try:
        live = person_state(contact).live_properties((now or datetime.now(UTC)).astimezone(UTC))
    except Exception:                                                     # noqa: BLE001
        return ""
    return next(iter(live)) if len(live) == 1 else ""


# -- helpers for writers ------------------------------------------------------------------------------------------------------------------
NEXT_QUESTIONS = (
    ("occupancy", "Is it vacant or tenant-occupied right now?"),
    ("systems", "Do you know the rough ages of the roof, furnace and water heater?"),
    ("photos", "Could the seller send a short recorded phone video of each room?"),
    ("price_floor", "What would the seller need to net on an as-is cash close?"),
)


ONLINE_QUESTIONS = (                                  # v6.7: the listing already shows photos: what the photos don't answer instead
    ("occupancy", "Is it vacant or tenant-occupied right now?"),
    ("timeline", "What's driving the sale, and what timeline does the seller have in mind?"),
    ("systems", "Is there anything the listing doesn't show, like the age of the roof, furnace or water heater, or any foundation, "
                "plumbing or electrical issues?"),
    ("price_floor", "What would the seller need to net on an as-is cash close?"),
)


def next_step(contact: Any, property: str = "", now: datetime | None = None, *, canonical: str = "", known: Iterable[str] = (),
              photos_online: bool | None = None, deal: dict[str, Any] | None = None) -> str:
    """The ONE question still worth asking: a missing slot asked fewer than twice (and not in the last 72 h), else "" (a plain sign-off).
    v6.7: never the photo / video question when the listing already shows photos (engine/listing_media)."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    prop = prop_key(property, canonical)
    try:
        ps = person_state(contact)
    except Exception:                                                     # noqa: BLE001
        ps = PersonState()
    have = ps.answered(prop) | set(known)
    if photos_online is None:
        try:
            from engine import listing_media
            photos_online = listing_media.for_street(property, "", deal) if (property or deal) else False
        except Exception:                                                 # noqa: BLE001 - unknown: the older question list
            photos_online = False
    for slot, question in (ONLINE_QUESTIONS if photos_online else NEXT_QUESTIONS):
        if slot in have:
            continue
        asks = ps.asks(prop, slot)
        if len(asks) >= 2 or (asks and now - max(asks) < REASK_WAIT):
            continue
        return question
    return ""


GREETING_REPAIR = True        # v7.0: fix a "Hi there," / brokerage greeting from what we know instead of refusing the send (tests pin it off)
_GREETING = re.compile(r"^(\s*(?:Hi|Hello|Hey|Dear))(?:[ \t]+([^\n,]*?))?[ \t]*,", re.I)


def repair_greeting(contact: Any, body: str, *, texts: Any = (), stored: str = "", display: str = "", extra_contacts: Any = ()) -> str:
    """The opening "Hi <x>," made right (2026-12-11 audit: 8 of 40 pool threads got "Hi there," with a known name; others "Hi Cordovarealty,"
    or "Hi C. Realty Team," when the agent signs "William"). When <x> is "there", a brokerage, a team or anything that is not a person's first
    name, and the person's first name is known (the latest signature in `texts`, a bare signed name, the conversation memory, the stored
    contact or a person-like display name), the greeting becomes "Hi <first>,". With nothing known, a non-person name becomes "there". A
    person's name already in the greeting is never changed. Never raises: an unreadable memory leaves the body as it was."""
    text = str(body or "")
    if not GREETING_REPAIR:
        return text
    m = _GREETING.match(text)
    if not m:
        return text
    from engine import reply_brain
    current = (m.group(2) or "").strip()
    if current and current.casefold() != "there" and reply_brain.clean_name(current) and not re.search(r"(?i)\bteam\b", current):
        return text
    known = reply_brain.thread_first_name(texts, stored=stored, display=display)
    if not known and contact:
        try:
            known = best_first_name(contact, *[c for c in (extra_contacts or ()) if c])
        except Exception:                                                 # noqa: BLE001
            known = ""
    known = reply_brain.clean_name(known) if known else ""
    if known:
        return f"{m.group(1)} {known}," + text[m.end():]
    if current and current.casefold() != "there" and not re.search(r"(?i)\bteam\b", current):
        return f"{m.group(1)} there," + text[m.end():]
    return text


def best_first_name(contact: Any, *extra: Any) -> str:
    try:
        return person_state(contact, extra=extra).first_name
    except Exception:                                                     # noqa: BLE001
        return ""


def owner_mailbox(contact: Any) -> str:
    try:
        return person_state(contact).owner_mailbox
    except Exception:                                                     # noqa: BLE001
        return ""


def mark_salvaged(contact: Any, verdict: str, property: str = "", now: datetime | None = None) -> None:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    with connect() as con:
        ps = person_state(contact, con=con)
        if ps.person:
            con.execute("INSERT OR IGNORE INTO salvage(person, ts, verdict, property) VALUES (?,?,?,?)",
                        (ps.person, now.isoformat(), verdict, prop_key(property)))


def note(name: str, value: int = 1, now: datetime | None = None) -> None:
    """A count for the [CONVO-QUALITY] line (e.g. "sms_stuck_resolved", "salvage_plan:WATCH"). Never raises."""
    try:
        with connect() as con:
            con.execute("INSERT INTO metrics(ts, name, value) VALUES (?,?,?)", ((now or datetime.now(UTC)).astimezone(UTC).isoformat(), name, int(value)))
    except Exception:                                                     # noqa: BLE001
        LOGGER.warning("conversation.note failed")


ANSWER_WINDOW = timedelta(minutes=45)


# v8.2 (2026-12-17): [CONVO-QUALITY] counted every cycle's re-check of the same held touch ("re-asks blocked 6,149" was 22 people, "cold-cap
# holds 1,554" was 55) and every inbound as "due" (thank-yous, passes and stops included). Now: distinct (person, kind, reason) holds, and
# only inbound that asked a question or named a number, from someone not stopped / annoyed, is due an answer within 45 minutes.
DISTINCT_REFUSALS = True
REFUSAL_REPEAT = timedelta(hours=1)
_NO_ANSWER_STATUS = {"stop", "stopped", "opt_out", "pass", "passed", "dead", "sold", "no_wholesalers", "hostile"}


def quality(now: datetime | None = None, hours: int = 24) -> dict[str, int]:
    """Part G counts for the last `hours`: replies answered within 45 min (of those due), re-asks / generic filler blocked, cold-cap holds,
    annoyed threads, salvage sent and the last plan's buckets, SMS stuck threads re-opened. Counts only."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    since = (now - timedelta(hours=hours)).isoformat()
    out = {"answered_45m": 0, "due": 0, "reask_blocked": 0, "generic_blocked": 0, "cold_cap_holds": 0, "annoyed": 0, "salvage_sent": 0,
           "sms_stuck_resolved": 0}
    with connect() as con:
        sql = ("SELECT DISTINCT contact, kind, reason FROM refusals WHERE ts>=?" if DISTINCT_REFUSALS
               else "SELECT contact, kind, reason FROM refusals WHERE ts>=?")
        for _c, _k, reason in con.execute(sql, (since,)):
            r = str(reason or "")
            out["reask_blocked"] += r in ("reask", "asked_twice", "reask_too_soon")
            out["generic_blocked"] += r in ("generic", "backup_on_open_thread")
            out["cold_cap_holds"] += r == "cold_cap"
        ins = con.execute("SELECT contact, ts, annoyed, questions, numbers, status FROM events WHERE direction='in' AND ts>=? AND ts<=?",
                          (since, (now - ANSWER_WINDOW).isoformat())).fetchall()
        for contact, ts, flag, questions, numbers, status in ins:
            if DISTINCT_REFUSALS and (flag or str(status or "").lower() in _NO_ANSWER_STATUS
                                      or not (_has(questions) or _has(numbers))):
                continue
            ps = person_state(contact, con=con)
            t = datetime.fromisoformat(ts)
            out["due"] += 1
            out["answered_45m"] += any(e["direction"] == "out" and t < e["_ts"] <= t + ANSWER_WINDOW for e in ps.events)
        out["annoyed"] = len({p.person for (c,) in con.execute("SELECT DISTINCT contact FROM events WHERE direction='in' AND ts>=?", (since,))
                              for p in [person_state(c, con=con)] if p.annoyed})
        out["salvage_sent"] = con.execute("SELECT COUNT(*) FROM salvage WHERE verdict='SALVAGE' AND ts>=?", (since,)).fetchone()[0]
        for name, value in con.execute("SELECT name, SUM(value) FROM metrics WHERE ts>=? GROUP BY name", (since,)):
            if name == "sms_stuck_resolved":
                out[name] = int(value or 0)
        last = con.execute("SELECT ts FROM metrics WHERE name LIKE 'salvage_plan:%' ORDER BY ts DESC LIMIT 1").fetchone()
        if last:
            for name, value in con.execute("SELECT name, value FROM metrics WHERE ts=? AND name LIKE 'salvage_plan:%'", (last[0],)):
                out["plan_" + name.split(":", 1)[1].lower()] = int(value)
    return out


def _has(raw) -> bool:
    text = str(raw or "").strip()
    return bool(text) and text not in ("[]", "{}", "null", "None", '""')


def quality_line(now: datetime | None = None) -> str:
    try:
        q = quality(now)
    except Exception:                                                     # noqa: BLE001
        return "[CONVO-QUALITY] unreadable right now"
    plan = ", ".join(f"{k[5:].upper()} {v}" for k, v in q.items() if k.startswith("plan_"))
    return (f"[CONVO-QUALITY] answered within 45 min {q['answered_45m']}/{q['due']}, re-asks blocked {q['reask_blocked']}, "
            f"generic blocked {q['generic_blocked']}, cold-cap holds {q['cold_cap_holds']}, annoyed threads {q['annoyed']}, "
            f"salvage sent {q['salvage_sent']}" + (f" (last plan: {plan})" if plan else "") + f", SMS stuck resolved {q['sms_stuck_resolved']}")


def refusal_counts(since: datetime) -> dict[str, int]:
    """reason -> count since `since` (counts only, for the [CONVO-QUALITY] line)."""
    try:
        with connect() as con:
            rows = con.execute("SELECT reason, COUNT(*) n FROM refusals WHERE ts>=? GROUP BY reason", (since.astimezone(UTC).isoformat(),))
            return {r["reason"]: r["n"] for r in rows}
    except Exception:                                                     # noqa: BLE001
        return {}


def stats() -> dict[str, Any]:
    with connect() as con:
        n_people = con.execute("SELECT COUNT(DISTINCT person) FROM ident").fetchone()[0]
        by_channel = {r["channel"]: r["n"] for r in con.execute("SELECT channel, COUNT(*) n FROM events GROUP BY channel")}
        by_dir = {r["direction"]: r["n"] for r in con.execute("SELECT direction, COUNT(*) n FROM events GROUP BY direction")}
        mailboxes = sorted({r["mailbox"] for r in con.execute("SELECT DISTINCT mailbox FROM events WHERE channel='email' AND mailbox!=''")})
        annoyed_n = con.execute("SELECT COUNT(DISTINCT contact) FROM events WHERE annoyed=1").fetchone()[0]
        shared = con.execute("SELECT COUNT(*) FROM shared").fetchone()[0]
    return {"persons": n_people, "events_by_channel": by_channel, "events_by_direction": by_dir, "mailboxes": mailboxes,
            "annoyed_contacts": annoyed_n, "shared_lines": shared}


def mask(key: str) -> str:
    if key.startswith("e:"):
        local, _, domain = key[2:].partition("@")
        return f"{local[:1]}***@{domain}"
    if key.startswith("p:"):
        return f"...{key[-4:]}"
    return "?"


def timeline(contact: Any) -> list[str]:
    ps = person_state(contact)
    out = [f"person {mask(ps.person)} keys={[mask(k) for k in ps.keys]} owner={ps.owner_mailbox or '-'} name={'yes' if ps.first_name else 'no'} "
           f"ball={ps.ball or '-'} annoyed={ps.annoyed}"]
    for e in ps.events:
        out.append(f"  {e['ts'][:16]} {e['direction']:3} {e['channel']:5} {e['mailbox'] or '-':7} {e['kind'] or '-':14} prop={'yes' if e['property'] else '-'} "
                   f"asked={','.join(e['asked']) or '-'} facts={','.join(e['facts']) or '-'} q={','.join(e['questions']) or '-'}"
                   + (" ANNOYED" if e["annoyed"] else "") + (f" status={e['status']}" if e["status"] else ""))
    return out


# -- backfill ---------------------------------------------------------------------------------------------------------------------------
def _send_records(days: int, now: datetime) -> list[dict[str, Any]]:
    from engine.auto_negotiator import _na
    na = _na()
    rows: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        rows.extend(na.load_state().get("sends") or [])
    with contextlib.suppress(Exception):
        log = na.read_json(na.LOG_PATH, [])
        rows.extend(log if isinstance(log, list) else log.get("sends") or [])
    since = now - timedelta(days=days)
    out = []
    for r in rows:
        ts = na.parse_iso(r.get("timestamp"))
        if ts and ts >= since and str(r.get("status") or "sent").startswith(("sent", "bounced")) and r.get("to"):
            out.append({**r, "_ts": ts})
    return out


def _sms_rows(days: int, now: datetime) -> list[dict[str, Any]]:
    path = Path(os.environ.get("SMS_STATE_DIR", "state")) / "sms_gateway.sqlite3"
    candidates = [path, *Path(os.environ.get("SMS_STATE_DIR", "state")).glob("*.sqlite*")]
    since = (now - timedelta(days=days)).isoformat()
    for p in candidates:
        if not p.exists():
            continue
        with contextlib.suppress(Exception):
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute("SELECT id, phone, body, at, direction FROM sms_history WHERE at>=? ORDER BY at", (since,)).fetchall()
                return [dict(r) for r in rows]
            finally:
                con.close()
    return []


def backfill(days: int = 30, *, dry_run: bool = False, now: datetime | None = None, sends: list[dict[str, Any]] | None = None,
             sms_rows: list[dict[str, Any]] | None = None, mail: Iterable[dict[str, Any]] | None = None) -> dict[str, int]:
    """Read-only rebuild from the send state, chat3_send_log.json, the SMS history and (when `mail` is given or the mailboxes are readable)
    INBOX + Spam + Sent of every mailbox. Idempotent: events dedupe on Message-ID / SMS row id."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    sends = _send_records(days, now) if sends is None else sends
    sms_rows = _sms_rows(days, now) if sms_rows is None else sms_rows
    mail = list(_mail_rows(days, now)) if mail is None else list(mail)
    counts = {"sends": 0, "sms": 0, "mail_in": 0, "mail_out": 0, "added": 0, "linked": 0}
    if dry_run:
        counts.update(sends=len(sends), sms=len(sms_rows), mail_in=sum(1 for m in mail if m.get("direction") == "in"),
                      mail_out=sum(1 for m in mail if m.get("direction") == "out"))
        return counts
    from engine.auto_negotiator import _na
    with connect() as con:
        for r in sends:
            counts["sends"] += 1
            kind = str(r.get("kind") or ("reply" if r.get("wave") == "reply" else "touch1"))
            counts["added"] += record(r["to"], channel="email", direction="out", kind=kind, mailbox=str(r.get("account") or "primary"),
                                      street=str(r.get("street") or ""), canonical=str(r.get("canonical_property_id") or ""),
                                      message_id=str(r.get("message_id") or ""), ts=r.get("_ts") or _na().parse_iso(r.get("timestamp")),
                                      name=str(r.get("recipient_first_name") or ""), automated=bool(r.get("auto", True)),
                                      source="backfill", con=con)
            if r.get("agent_phone"):
                counts["linked"] += bool(link(r["to"], r["agent_phone"], con=con))
        for r in sms_rows:
            counts["sms"] += 1
            ts = _parse(r.get("at"))
            if ts is None:
                continue
            counts["added"] += record(r["phone"], channel="sms", direction="in" if r.get("direction") == "in" else "out",
                                      kind="reply" if r.get("direction") == "in" else "auto", text=str(r.get("body") or ""),
                                      message_id=f"sms:{r.get('id')}", ts=ts, source="backfill", con=con)
        for m in mail:
            counts["mail_in" if m.get("direction") == "in" else "mail_out"] += 1
            counts["added"] += record(m["contact"], channel="email", direction=m["direction"], kind=m.get("kind") or ("reply" if m["direction"] == "in" else "auto"),
                                      text=str(m.get("text") or ""), mailbox=str(m.get("mailbox") or ""), street=str(m.get("street") or ""),
                                      message_id=str(m.get("message_id") or ""), ts=m.get("ts"), display_name=str(m.get("name") or ""),
                                      automated=m["direction"] == "out", source="backfill", con=con)
        with contextlib.suppress(Exception):
            from engine import deal_ledger
            for deal in deal_ledger.doc()["deals"].values():
                if deal.get("agent_email") and deal.get("agent_phone"):
                    counts["linked"] += bool(link(deal["agent_email"], deal["agent_phone"], con=con))
    return counts


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), UTC)
    with contextlib.suppress(Exception):
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    return None


def _mail_rows(days: int, now: datetime) -> Iterable[dict[str, Any]]:
    """INBOX + Spam + Sent of every mailbox, read-only (BODY.PEEK): human messages from people we wrote to, and our Sent messages to them.
    An unreadable mailbox is skipped (the live hooks fill it in)."""
    import email
    import email.utils
    from engine.auto_negotiator import _na, parse_inbound
    na = _na()
    known = {norm_email(r.get("to")) for r in _send_records(days, now)}
    known.discard("")
    since = (now - timedelta(days=days)).strftime("%d-%b-%Y")
    for acct in na.load_accounts():
        own = [a.user.lower() for a in na.load_accounts()]
        try:
            conn, _user = na.imap_connect(acct)
        except Exception as exc:                                          # noqa: BLE001
            LOGGER.warning("backfill: %s unreadable (%s)", acct.id, type(exc).__name__)
            continue
        try:
            for label in ("inbox", "spam", "sent"):
                try:
                    name = "INBOX" if label == "inbox" else f'"{(na._sent_folder if label == "sent" else na._spam_folder)(conn)}"'
                    if conn.select(name, readonly=True)[0] != "OK":
                        continue
                    typ, data = conn.uid("search", None, "SINCE", since)
                    if typ != "OK":
                        continue
                    for uid in (data[0] or b"").split():
                        typ, got = conn.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM TO CC)])")
                        if typ != "OK" or not got or not isinstance(got[0], tuple):
                            continue
                        head = email.message_from_bytes(got[0][1])
                        sender = norm_email(email.utils.parseaddr(str(head.get("From") or ""))[1])
                        tos = {norm_email(a) for _n, a in email.utils.getaddresses([str(head.get("To") or ""), str(head.get("Cc") or "")]) if a}
                        if label == "sent":
                            hits = tos & known
                        else:
                            hits = {sender} & known
                        if not hits:
                            continue
                        typ, body = conn.uid("fetch", uid, "(BODY.PEEK[])")
                        if typ != "OK" or not body or not isinstance(body[0], tuple):
                            continue
                        inb = parse_inbound(body[0][1], acct.id, "inbox" if label != "spam" else "spam", int(uid), own_addresses=own)
                        if label == "sent":
                            for to in hits:
                                yield {"contact": to, "direction": "out", "text": inb.text, "mailbox": acct.id, "message_id": inb.message_id,
                                       "ts": inb.date, "street": na.street_of_subject(inb.subject) or ""}
                        elif inb.human:
                            yield {"contact": inb.sender, "direction": "in", "text": inb.text, "mailbox": acct.id, "message_id": inb.message_id,
                                   "ts": inb.date, "name": inb.sender_name, "street": na.street_of_subject(inb.subject) or ""}
                except Exception as exc:                                  # noqa: BLE001
                    LOGGER.warning("backfill: %s/%s skipped (%s)", acct.id, label, type(exc).__name__)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()


# -- live hooks (one line each in the send / read paths) -------------------------------------------------------------------------------------
def inbound_email(inb: Any, rec: dict[str, Any] | None, now: datetime | None = None) -> None:
    """auto_negotiator.run_once: every human message from someone we wrote to (any mailbox, INBOX or Spam)."""
    if not ENABLED:
        return
    r = rec or {}
    link_to = [p for p in (r.get("agent_phone"), r.get("phone")) if p]
    record(inb.sender, channel="email", direction="in", text=str(getattr(inb, "text", "") or ""), mailbox=str(getattr(inb, "mailbox", "") or ""),
           street=str(r.get("street") or ""), canonical=str(r.get("canonical_property_id") or ""), message_id=str(getattr(inb, "message_id", "") or ""),
           ts=getattr(inb, "date", None) or now, display_name=str(getattr(inb, "sender_name", "") or ""), link_to=link_to)


def outbound_email(to: str, body: str, *, kind: str, mailbox: str, street: str = "", canonical: str = "", message_id: str = "",
                   now: datetime | None = None, automated: bool = True, name: str = "", phone: str = "") -> None:
    if not ENABLED:
        return
    record(to, channel="email", direction="out", kind=kind, text=body or "", mailbox=mailbox, street=street, canonical=canonical,
           message_id=message_id, ts=now, automated=automated, name=name, link_to=[phone] if phone else [])


def sms_event(phone: str, body: str, *, direction: str, now: datetime | None = None, message_id: str = "", kind: str = "",
              street: str = "", channel: str = "sms", automated: bool = True) -> None:
    if not ENABLED:
        return
    record(phone, channel=channel, direction=direction, kind=kind or ("reply" if direction == "in" else "auto"), text=body or "",
           street=street, message_id=message_id, ts=now, automated=automated)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--person")
    ap.add_argument("--stats", action="store_true")
    args = ap.parse_args(argv)
    if args.backfill:
        print(json.dumps(backfill(args.days, dry_run=args.dry_run), sort_keys=True))
    if args.person:
        print("\n".join(timeline(args.person)))
    if args.stats:
        print(json.dumps(stats(), sort_keys=True))
    if not (args.backfill or args.person or args.stats):
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
