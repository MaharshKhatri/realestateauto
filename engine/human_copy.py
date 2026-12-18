"""Plain, human outreach copy (e-mail + SMS) and the linter that keeps it that way.

Listing agents, sellers and buyers get dozens of templated "investor" e-mails a day. The ones that get answered
read like a quick note from a person, so every message this system drafts is built here:

  * a low-key subject (``question on 12 Main St``, ``12 Main St (saw the Nov 12 sale date)``);
  * 3-5 short plain sentences above the sign-off (aim for under 85 words; 110 is the hard limit);
  * a plain signature: first name, then ``Full Name | Company``, then the phone number;
  * everything the law or our own rules require (investor / may-assign disclosure, unrepresented-buyer wording,
    offer terms, CAN-SPAM postal address and opt-out) under a ``--- Offer Summary ---`` divider below the
    signature, where it is complete and easy to find without turning the note into a form letter;
  * the opt-out is one sentence a person would write (``OPT_OUT_LINE``), on cold commercial e-mail only. Replies in a
    live thread and text messages carry none; stop requests are honored silently by the reply readers.

`lint()` rejects stock phrases ("I hope this email finds you well", "opportunity", "synergy", ...), em-dashes,
markdown, bullet lists and long bodies. tests/test_human_copy.py runs it over every template and offer track.
"""
from __future__ import annotations

import functools
import os
import re
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from core.config import settings
from core.text import format_phone, postal_title

MAX_WORDS = 110          # hard limit above the sign-off
TARGET_WORDS = 85        # what the templates aim for
SMS_MAX_CHARS = 320      # two SMS segments
DIVIDER = "--- Offer Summary ---"
DETAILS = "--- Details ---"            # same block for a no-price inquiry
SIGNOFFS = ("Thanks,", "Best,", "Thank you,")

# The opt-out on cold commercial e-mail (CAN-SPAM 15 U.S.C. 7704(a)(3), (a)(5): a cold message needs a way to say stop, plus a
# postal address). Operator 2026-12-03: no "Reply STOP" / reply "no more" boilerplate anywhere; replies and texts carry no
# opt-out line at all. STOP / UNSUBSCRIBE / CANCEL / QUIT / "please don't e-mail me" still suppresses the sender.
OPT_OUT_LINE = "If you'd rather I not email you again, just let me know."
_OPT_OUT_PRESENT = re.compile(r"(?i)rather I not e-?mail you again|\bno more\b")
# whole footer lines that older code wrote and queued bodies still hold
_BOT_LINE = re.compile(r"(?im)^[ \t]*(?:If you'd rather not hear from me, reply \"no more\"\.?|Reply \"no more\"[^\n]*|Reply STOP[^\n]*)[ \t]*$")
_BOT_SENTENCE = re.compile(r"(?i)[ \t]*\bReply STOP\b[^.\n]*\.?")
_AD_LINE = re.compile(r"(?im)^A business solicitation from [^\n]*\n?")
_ZIP_LINE = re.compile(r"\b[A-Z]{2}\s+\d{5}\b")


def has_opt_out_line(text: str | None) -> bool:
    return bool(_OPT_OUT_PRESENT.search(text or ""))


def plain_opt_out(text: str) -> str:
    """A cold e-mail about to go out: any robotic opt-out line becomes the one plain sentence."""
    return _BOT_LINE.sub(OPT_OUT_LINE, text)


def brand() -> str:
    """The trade name under the first name in live sign-offs (`outreach.signature_brand`); empty = none."""
    return str((settings().get("outreach", {}) or {}).get("signature_brand") or "").strip()


def branded(text: str, op: dict[str, str] | None = None) -> str:
    """Add the trade name under "Thanks,\n<first name>" (once)."""
    name = brand()
    if not name or name in text:
        return text
    first = ((op or operator()).get("first") or "").strip()
    if not first:
        return text
    pattern = rf"(?m)^((?:{'|'.join(re.escape(s) for s in SIGNOFFS)})\n{re.escape(first)})[ \t]*(?=\n|$)"
    return re.sub(pattern, lambda m: f"{m.group(1)}\n{name}", text, count=1)


def strip_reply_footer(text: str, op: dict[str, str] | None = None) -> str:
    """A reply in a live thread reads like a person wrote it: no opt-out line, no solicitation line and no postal footer under
    the sign-off. Statutory disclosure lines stay."""
    op = op or operator()
    owner = [x for x in (op.get("name"), op.get("company"), brand()) if x]
    out = []
    for line in _AD_LINE.sub("", text).split("\n"):
        if line.strip() == OPT_OUT_LINE or _BOT_LINE.match(line):
            continue
        if _ZIP_LINE.search(line) and any(line.strip().startswith(o) for o in owner):
            continue
        out.append(_BOT_SENTENCE.sub("", line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip()

# Phrases that mark a message as mass-produced (or as legalese) the moment an agent opens it.
FORBIDDEN = (
    "i hope this email finds you well", "hope this finds you", "hope you're doing well", "hope you are doing well",
    "i am writing to", "i'm writing to", "i am reaching out", "i'm reaching out", "reaching out", "reach out",
    "excited", "opportunity", "opportunities", "synergy", "letter of intent", "formal offer", "formal",
    "touch base", "circle back", "at your earliest convenience", "do not hesitate", "don't hesitate", "kindly",
    "pursuant", "herein", "hereby", "whereas", "aforementioned", "heretofore", "win-win", "seamless", "leverage",
    "delighted", "thrilled", "game changer", "game-changer", "value proposition", "mutually beneficial",
    "please be advised", "rest assured", "i trust this", "as per", "esteemed", "dear sir", "dear madam",
    "to whom it may concern",
)
_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(re.escape(p) for p in FORBIDDEN) + r")\b", re.I)
_BULLET_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.)])\s+")


# -- operator / formatting ---------------------------------------------------------------------------
def operator() -> dict[str, str]:
    op = settings().operator
    digits = "".join(ch for ch in (op.get("phone") or "") if ch.isdigit())
    name = (op.get("name") or "").strip()
    return {"name": name, "first": name.split()[0] if name else "", "company": (op.get("company_name") or "").strip(),
            "phone": format_phone(digits) or "", "email": (op.get("email") or "").strip(),
            "postal": (os.getenv("MAIL_FOOTER_ADDRESS") or op.get("mailing_address") or "").strip()}


def money(v: float | None) -> str:
    return f"${v:,.0f}" if v else "?"


def street(address: str | None) -> str:
    """'12 SAMPLE ST, Newark' / '12 Sample St, Newark' -> '12 Sample St' (what a person types in a subject)."""
    # "88 Pond Test Rd." + "." never prints "Rd.." (2026-11-18 hold draft): the trailing period is dropped here
    return postal_title((address or "").split(",")[0].strip()).strip().rstrip(".").strip()


# A team / office name in the contact's name field ("The Smith Group", "Keller Team", "ABC Realty LLC"): never "Hi The,"
_GROUP_NAME = re.compile(r"(?i)^the(?:\s|$)|\b(?:group|team|realty|realtors?|associates|llc|inc|partners|properties|homes|"
                         r"real estate|brokerage)\b")


_HANDLE_WORDS = re.compile(r"(?i)realtor|realty|broker|homes|properties|sells|fixerupper")


def handle_like(name: str | None, email: str | None = None) -> bool:
    """A display name that is really an e-mail handle ("Patexamplerealtor <patexamplerealtor@gmail.com>", 2026-11-18):
    one token that equals the address's local part, carries a brokerage word, or runs past 12 letters."""
    words = (name or "").replace('"', " ").split()
    if len(words) != 1:
        return False
    w = words[0].strip(".,").lower()
    local = (email or "").split("@")[0].lower()
    return bool(local and w == re.sub(r"[^a-z]", "", local)) or w == local or bool(_HANDLE_WORDS.search(w)) or len(w) > 12


_GREETING_LINE = re.compile(r"^(\s*(?:Hi|Hello|Hey|Dear))(?:[ \t]+([^\n,]*?))?[ \t]*,", re.I)


def _letters_name(raw: str) -> str:
    """The name with every non-letter stripped from each word ("<<< Pat Example >>>" -> "Pat Example"); "" when nothing is left."""
    words = [re.sub(r"[^A-Za-z'\-]", "", w).strip("'-") for w in str(raw or "").split()]
    return " ".join(w for w in words if re.search(r"[A-Za-z]", w))


JUNK_GREETING_TOKENS = frozenset({
    "kind", "warm", "regards", "sincerely", "best",
    "image", "sent", "maharsh", "khatri", "unverified", "unknown", "cid", "null", "none", "admin",
    "associate", "associates", "broker", "brokers", "realtor", "realtors", "agent", "agents",
    "team", "office", "offices", "llc", "inc", "corp",
})


def sanitize_greeting(text: str) -> str:
    """v6.0 item 11 (2026-12-09 "Hi <<<,"): the opening "Hi <name>," keeps only letters in the name, and falls back to "Hi there," when no
    letter is left or when a role/junk/self token leaks in. Applied at every send point."""
    body = str(text or "")
    m = _GREETING_LINE.match(body)
    if not m or m.group(2) is None:
        return body
    raw = m.group(2)
    words = [w for w in raw.strip().split() if w]
    non_team_junk = JUNK_GREETING_TOKENS - {"team"}
    has_junk = (any(w.strip(".,").lower() in non_team_junk for w in words)
                or raw.strip().lower() == "team" or handle_like(raw))
    if not has_junk and re.fullmatch(r"[A-Za-z][A-Za-z'\- ]*", raw.strip()):
        return body
    name = _letters_name(raw)
    tok = name.split()[0] if name else ""
    if not tok or tok.lower() in JUNK_GREETING_TOKENS or has_junk:
        tok = "there"
    fixed = f"{m.group(1)} {tok},"
    return fixed + body[m.end():]


def first_name(name: str | None, fallback: str = "there") -> str:
    """The greeting name. A person: their first name. A team / office (2026-11-18: "Hi The,"): "<Group> Team" when the
    name is short and reads as a team ("The Smith Group" -> "Smith Group Team"), else the fallback ("there")."""
    raw = " ".join((name or "").replace(",", " ").split())
    if raw and _GROUP_NAME.search(raw):
        core = re.sub(r"(?i)^the(?:\s+|$)", "", raw)
        core = re.sub(r"(?i)\s*\b(?:llc|inc|l\.l\.c\.)\.?$", "", core).strip(" .,")
        core = re.sub(r"(?i)\s+team$", "", core).strip()
        if core and len(core.split()) <= 3 and re.fullmatch(r"[A-Za-z][A-Za-z&.'\- ]*", core):
            first_core = core.split()[0].lower()
            if first_core not in JUNK_GREETING_TOKENS:
                return f"{postal_title(core) if core.isupper() or core.islower() else core} Team"
        return fallback
    parts = _letters_name(raw).split()
    first = parts[0].title() if parts else ""
    if not first or first.lower() in JUNK_GREETING_TOKENS:
        return fallback
    return first


def pick(options: list[str] | tuple[str, ...], key: int | str | None) -> str:
    """Deterministic variety: the same lead always gets the same wording, different leads get different ones."""
    if not options:
        return ""
    k = key if isinstance(key, int) else zlib.crc32(str(key or "").encode())
    return options[k % len(options)]


def plain(text: str) -> str:
    """Last-line defence for dynamic values: no em-dashes, no markdown emphasis."""
    text = re.sub(r"\s*—\s*", ", ", text)
    return text.replace("**", "").replace("__", "")


def short_date(d) -> str:
    """date -> 'Nov 12' (how people write dates in a subject line)."""
    return f"{d:%b} {d.day}"


# -- composition -------------------------------------------------------------------------------------
@dataclass
class Email:
    subject: str
    greeting: str
    paragraphs: list[str]
    signoff: str = "Thanks,"
    signature: list[str] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    summary_title: str = DIVIDER

    @property
    def above_signature(self) -> str:
        return "\n\n".join([self.greeting, *self.paragraphs])

    @property
    def text(self) -> str:
        parts = [self.above_signature, "\n".join([self.signoff, *self.signature])]
        if self.summary:
            parts.append("\n".join([x for x in (self.summary_title, *self.summary) if x]))
        return "\n\n".join(parts)

    def mailto(self, to: str | None) -> str | None:
        return f"mailto:{to}?subject={quote(self.subject)}&body={quote(self.text)}" if to else None


def signature_lines(op: dict[str, str] | None = None) -> list[str]:
    op = op or operator()
    name, company = op["name"].strip(), op["company"].strip()
    # A sole investor's "company" is their own name ("Maharsh" + "Maharsh Khatri"): printed once, the fuller one
    if name and company and (name.lower() in company.lower() or company.lower() in name.lower()):
        name, company = max((name, company), key=len), ""
    who = " | ".join(x for x in (name, company) if x)
    lines = [op["first"]] if op["first"] else []
    if who and who != op["first"]:
        lines.append(who)
    if sig_phone(op):
        lines.append(sig_phone(op))
    return lines


def sig_phone(op: dict[str, str] | None = None) -> str:
    """The phone printed under an e-mail signature: none during an email-first week (operator 2026-11-16: an agent
    dialed the number in the signature and it didn't work), so nobody calls a line that can't answer."""
    op = op or operator()
    return "" if email_only() else (op.get("phone") or "")


def compose(subject: str, greeting: str, paragraphs: list[str], summary: list[str] | None = None, *,
            signoff: str = "Thanks,", summary_title: str = DIVIDER, op: dict[str, str] | None = None) -> Email:
    return Email(subject=plain(subject), greeting=plain(greeting), paragraphs=[plain(p) for p in paragraphs if p],
                 signoff=signoff, signature=signature_lines(op),
                 summary=[plain(s) for s in (summary or []) if s], summary_title=summary_title)


def configured_footer(text: str) -> str:
    """Update the postal line in a previously staged commercial signature."""
    address = " ".join(os.getenv("MAIL_FOOTER_ADDRESS", "").split())
    if not address:
        return text
    lines = text.splitlines()
    signoff = next((i for i, ln in enumerate(lines) if ln.strip() in SIGNOFFS), None)
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("mail:") or (signoff is not None and i > signoff and
                re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\s*$", line)):
            lines[i] = "Mail: " + address
            return "\n".join(lines)
    return text


def footer_lines(op: dict[str, str] | None = None, opt_out: str = OPT_OUT_LINE) -> list[str]:
    """CAN-SPAM: the sender's postal address and a working opt-out on every cold commercial e-mail."""
    op = op or operator()
    return [x for x in (op["email"] and f"E-mail: {op['email']}", op["postal"] and f"Mail: {op['postal']}", opt_out)
            if x]


# Personal-schedule words never go in a business e-mail (operator 2026-11-14: "I'm in classes" / "after my exam" in agent
# replies read as a student, not a buyer). agent_outreach.deliver and firm_outbox.send_due refuse a message that has one.
# "class 4" (a MOD-IV property class) and "first-class" are not schedule words.
PERSONAL_WORDS = re.compile(r"(?<![-\w])(?:class(?:es)?|exams?)\b(?![ -]?\d)", re.I)
BUSY_LINE = ("I'm tied up in meetings and property reviews most of the day, so e-mail or text is the fastest way to "
             "reach me.")
# Email-first weeks (operator 2026-11-15: the cell can't call or text this week): `outreach.email_only_until` (a date,
# inclusive). Until then no copy invites a call and call requests are answered by e-mail with EMAIL_ONLY_LINE.
EMAIL_ONLY_LINE = "I'm tied up in property reviews today and fastest on email this week."


def email_only(today=None) -> bool:
    """True while `outreach.email_only_until` (YYYY-MM-DD, Eastern, inclusive) hasn't passed."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    raw = str((settings().get("outreach") or {}).get("email_only_until") or "").strip()
    if not raw:
        return False
    try:
        until = date.fromisoformat(raw[:10])
    except ValueError:
        return False
    day = today or datetime.now(ZoneInfo("America/New_York")).date()
    return day <= until


def busy_line() -> str:
    return EMAIL_ONLY_LINE if email_only() else BUSY_LINE


# -- 100% virtual operation (operator 2026-11-18: Maharsh never walks, drives to or attends a property) ----------------------
# Who walks a house when a listing agent asks: never the operator. Without a verified partner in the vault the copy says
# only what is true: "a local partner investor or a third-party field inspector" (a field-inspection service such as
# WeGoLook is something arranged for the deal, never an account or partner we already have: Consumer Fraud Act).
WALKER = "a local partner investor or a third-party field inspector"
VERIFIED_WALKER = "my local acquisition partner"
VIDEO_WALK = "a short recorded phone video of each room plus the roof, furnace, water heater and basement"   # v6.2c-2: never live
FIELD_INSPECTION_FALLBACK = "a third-party field inspection (a service like WeGoLook) arranged for this deal"

# First-person wording that says the operator is physically at, driving to or attending a property. "I'll walk through the
# numbers" (a walk through the math) and "walk away" are not attendance. Buyer wording ("let me know if you or your
# contractor can walk it on-site") has no first-person subject and never matches.
_I = (r"(?:I['’]ll|I will|I['’]m|I am|I['’]d|I would|we['’]re|we are|we['’]ll|we will|we['’]d|we would|let['’]s|I could|we could|"
      r"I can|we can|I may|we may|I might|we might|I should|we should|happy to|I plan to|we plan to|I want to|we want to|"
      r"I need to|we need to|I have to|we have to)")
_FILL = (r"(?:just|also|personally|actually|then|be|am|going to|gonna|will|still|go|go and|head over to|head out to|"
         r"love to|like to|plan to|want to|need to|have to|try to|be able to|able to|to)")
_PLACE = r"(?:it|there|the (?:house|property|home|site|unit|listing)|this (?:house|property|home))"
# a walk "through" the deal is not attendance ("I'll walk you through the paperwork")
_WALK_THROUGH_OK = (r"(?:you\s+)?through\s+(?:the\s+|both\s+|my\s+|our\s+|your\s+)?"
                    r"(?:numbers|math|figures|offer|options|both|terms|details|contract|agreement|process|paperwork|loi|"
                    r"next steps|steps|everything|what|how|timeline|changes)")
# a price, not a street number: $395,000 / 395,000 / 395k / 395000, and not followed by a street word ("395 Oak Ave")
_PRICE_SHAPE = (r"(?:\$\s*\d|\d{1,3}(?:,\d{3})+\b|\d{2,3}\s?k\b|\d{5,7}\b)"
                r"(?!\s+\w+\s+(?:st|street|ave|avenue|rd|road|dr|drive|ln|lane|blvd|ct|court|pl|place|way)\b)")
# meet / visit / tour / be there need an attendance OBJECT: "meet you there" is attendance, "meet your deadline" and "meet in
# the middle" are negotiation, "be there for you" is a pleasantry
_ATTEND_VERB = (rf"(?:walk(?:ing|ed|s)?\b(?!\s+away)(?!\s+{_WALK_THROUGH_OK})|"
                r"meet(?:ing)?\s+(?:(?:you|him|her|them)\b(?!\s+(?:halfway|half[- ]way|in the middle|on (?:price|terms)|"
                rf"at\s+{_PRICE_SHAPE}))|"
                r"the (?:seller|agent|buyer|owner|inspector|contractor|tenant)s?\b(?!\s+(?:halfway|half[- ]way|in the middle))|"
                rf"at\b(?!\s+{_PRICE_SHAPE})(?!\s+(?:a|that|your|the|this) (?:price|number|figure))|there\b|up\b|on[- ]?site\b)|"
                rf"visit(?:ing)?\s+{_PLACE}\b|tour(?:ing)?\s+{_PLACE}\b|"
                r"be there(?!\s+for\b)\b|be (?:on[- ]?site|at the (?:house|property|home)|onsite)\b|"
                r"stop(?:ping)? (?:by|over)\b|swing(?:ing)? by\b|drop(?:ping)? by\b|driv(?:e|ing) (?:by|to|out|over)\b|"
                r"come (?:see|by|out|over|look)\b|coming (?:to see|by|out|over)\b|come (?:take|have) a look\b|"
                r"go(?:ing)? (?:there|see|out|to the (?:house|property|home))\b|head(?:ing)? (?:over|out|there)\b|"
                rf"see {_PLACE} in person\b|look at {_PLACE} in person\b|"
                r"(?:attend|join)\s+(?:the|a|our|this)\s+(?:walk-?through|showing|inspection|tour|visit)\b|"
                r"do (?:the|a|our) (?:walk-?through|showing|inspection|tour)\b|on[- ]?site\b|onsite\b)")
ATTENDANCE_RE = re.compile(
    r"(?i)\b" + _I + r"\s+(?:" + _FILL + r"\s+){0,2}" + _ATTEND_VERB
    # past tense: "I walked it", "we toured the house", "I went by", "I drove out"
    + r"|\b(?:I|we)\s+(?:(?:just|also|personally|actually|already)\s+)?(?:walked|toured|visited|went (?:by|to|over|out)|"
      r"drove (?:by|to|out|over))\b(?!\s+(?:you|him|her|them)\s+through)"
    # no first-person subject needed: "can I swing by", "come take a look"
    + r"|\b(?:swing|stop|drop)(?:ping)? by\b|\bcome (?:take|have) a look\b|\bcome see (?:it|the (?:house|property|home))\b"
    + r"|\bmeet you (?:there|at|on)\b(?!\s+(?:price|terms|\$|\d{1,3}(?:,\d{3})+\b))|\bsee you (?:at|there|on|then|tomorrow|thursday|friday|monday|tuesday|wednesday|"
      r"saturday|sunday|this|next)\b|\bmy walk-?through\b|\bwalk (?:it|through) with you\b|\bwalking it\b|"
      r"\bI['’]ll be there(?!\s+for\b)\b|\bdrive by\b|\bdoor-?knock")


def attendance_words(*texts: str | None) -> str | None:
    """The first phrase in the texts that says the operator attends a property in person, or None."""
    for t in texts:
        m = ATTENDANCE_RE.search(t or "")
        if m:
            return m.group(0)
    return None


def walk_clause(verified: bool = False, *, video: bool = True) -> str:
    """Who walks the property for a listing agent, and the video fallback, as one clause (no capital, no period):
    "a local partner investor or a third-party field inspector can walk it during the inspection period, or we could do a
    short recorded phone video ..." (never a live call: walkthrough_policy). `verified` = an active partner in the vault will walk properties;
    `video=False` drops the fallback where the word budget is tight (the written Touch 2 and the fact-check note)."""
    who = f"{VERIFIED_WALKER} will walk the property" if verified else f"{WALKER} can walk it"
    return f"{who} during the inspection period" + (f", or the seller can send {VIDEO_WALK}" if video else "")


def walk_sentence(verified: bool = False) -> str:
    """walk_clause as a capitalised sentence ("A local partner investor or a third-party field inspector can walk it ...")."""
    clause = walk_clause(verified)
    return clause[0].upper() + clause[1:] + "."


def agent_showing_line(verified: bool = False) -> str:
    """The answer to a listing agent's "interested in seeing it / a tour?" (photos or video first, then the walker)."""
    return "As for seeing it, a few interior photos or a short video would help first, and " + walk_clause(
        verified, video=False) + "."


def buyer_walk_line(when: str) -> str:
    """To a buyer (SMS or e-mail) once a walkthrough window is confirmed. Never "I'm walking it" / "we're walking it"."""
    return (f"Our walkthrough window is confirmed for {when}. Let me know if you or your contractor can walk it on-site "
            "during that slot.")


def buyer_walk_tentative_line(when: str) -> str:
    """To a buyer when the walkthrough time is not confirmed by the listing agent yet (never "confirmed")."""
    return (f"A walkthrough is penciled in for {when}; I'll confirm once the agent does. Let me know if you or your "
            "contractor can walk it on-site.")


def personal_words(*texts: str | None) -> str | None:
    """The first personal-schedule word in the texts (subject, body), or None."""
    for t in texts:
        m = PERSONAL_WORDS.search(t or "")
        if m:
            return m.group(0)
    return None


def conversational() -> bool:
    """Replies to an agent who wrote back read like a person, not a form (operator 2026-11-14): no "--- Offer Summary ---"
    / "--- Details ---" block, no postal address or opt-out line (those stay on cold first touches), and a priced
    answer carries one short who's-buying line under the signature. The attached LOI keeps the full disclosure."""
    return bool((settings().get("outreach", {}) or {}).get("conversational_replies", True))


def lead_state_of(session: Any, lead_id: int | None) -> str | None:
    """The state of a lead's house (None = no session / lead: the caller's wording stays the NJ default)."""
    if session is None or lead_id is None:
        return None
    try:
        from core.states import lead_state
        from db.models import Lead
        lead = session.get(Lead, lead_id)
        return lead_state(lead) if lead is not None else None
    except Exception:                                      # noqa: BLE001 - no state: the legacy (NJ) words
        return None


def conversational_disclosure(company: str = "", state: str | None = None) -> str:
    """The one who's-buying line on a priced reply in a live thread (CFA: honest about who signs and that it can be an
    entity; the LOI says "and/or assigns ... may assign" in full). `state`: the house's state, so the entity is named
    "before attorney review ends" only in NJ (2026-11-19, M-P1-6); elsewhere "before the contract is signed"."""
    from core.states import named_before_words
    return ("I'm an investor buying as a principal, cash and as-is, not a licensed agent; the purchasing entity (me, or "
            f"one I designate, which may include my investment partner) is named {named_before_words(state)}.")


def net_to_seller_on() -> bool:
    """Every priced offer states why it nets the seller more (operator 2026-11-17; `outreach.net_to_seller`)."""
    return bool((settings().get("outreach", {}) or {}).get("net_to_seller", True))


def close_window() -> str:
    """The closing window every priced e-mail and the LOI share: `outreach.fast_close_days`-`contracts.closing_days`."""
    fast = int((settings().get("outreach", {}) or {}).get("fast_close_days", 21))
    slow = int((settings().get("contracts", {}) or {}).get("closing_days", 30))
    return f"{min(fast, slow)}-{max(fast, slow)} days"


def net_to_seller_line() -> str:
    """One sentence, three advantages (operator 2026-11-17). Never that we pay the agent or touch their commission:
    only that no BUYER-agent commission is asked of the seller, which is true because the buyer is unrepresented."""
    return ("Why it nets the seller more: I'm an unrepresented principal buyer, so no buyer-agent commission is requested "
            "from the seller; it's truly as-is, with $0 inspection or repair credits, and the seller can leave unwanted "
            f"items behind; and it's all cash, with no mortgage or appraisal contingency, closing in {close_window()} or "
            "on the seller's preferred date.")


def investor_disclosure(company: str, state: str | None = None) -> str:
    """The who's-buying line in a listing-agent e-mail (operator 2026-11-18: no "and/or assigns" / "assign" wording in
    agent e-mails): a principal, closing in their own name or a designated purchasing entity (which may include an
    investment partner) named before attorney review ends (NJ) / before the contract is signed (any other state). The
    attached LOI carries the full principal clause."""
    from core.states import named_before_words
    who = company or "me"
    return (f"Who's buying: {who}, a real estate investor buying as a principal, not a licensed agent. The buyer is me "
            "or a designated purchasing entity (which may include my investment partner), named "
            f"{named_before_words(state)}; the seller's price and terms stay the same.")


# -- the outbound seller-email guard (operator 2026-11-18, items 3.3a / 3.3b) --------------------------------------
_MONEY = r"\$\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?\s?[kK])"
_RANGE = re.compile(_MONEY + r"\s*(?:-|–|—|to)\s*" + _MONEY)
_ASSIGN_SUBS: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(a, re.I), b) for a, b in (
    (r"\band/or assigns\b", "or designated purchasing entity"),
    (r"\b(?:me or )?the investor I may assign (?:it|the contract|this) to\b", "me or my investment partner"),
    (r"\b(?:ours or the assignee's|or the assignee's)\b", "or my investment partner's"),
    (r"\bwe may assign the contract to another investor\b", "we may close through a designated purchasing entity"),
    (r"\bI may assign (?:it|the contract|this)(?: to another investor)?\b",
     "I may close through a designated purchasing entity (me or my investment partner)"),
    (r"\bmay assign\b", "may designate the purchasing entity"),
    (r"\b(?:a )?short assignment rider\b", "a short attorney-review rider"),
    (r"\bassignment rider\b", "attorney-review rider"),
    (r"\bnot assignable\b", "not transferable"),
    (r"\bnot assigned\b", "not resold"),
    (r"\bassignees?'?s?\b", "designated purchasing entity"),
    (r"\bassignments?\b", "designation of the purchasing entity"),
    (r"\bassign(?:ed|ing|s)?\b", "designate"),
))


def _amount(tok: str) -> float:
    t = tok.replace(",", "").replace(" ", "")
    return float(t[:-1]) * 1000 if t[-1:] in "kK" else float(t)


def single_figure(text: str) -> str:
    """"$465,000-$475,000" / "$495,700 to $500,700" -> "around $465,000" / "around $495,000" (3.3a: one number, never a
    range in a seller e-mail). Collapsing a range never moves the price UP (2026-11-19, M-P1-7: the midpoint rounded to
    $5,000 could land above the stated figure, or even above the top of a narrow range): the low end, rounded down to
    $1,000, is the one number. An "around" already in front is kept once."""
    def one(m: re.Match[str]) -> str:
        lo, hi = _amount(m.group(1)), _amount(m.group(2))
        if not lo or not hi or hi < lo or hi > 2 * lo:
            return m.group(0)
        return f"around {money(float(int(lo // 1000) * 1000))}"
    out = _RANGE.sub(one, text or "")
    return re.sub(r"(?i)\b(around|about|roughly|approximately|near)\s+around\s", r"\1 ", out)


# A state's mandatory seller disclosure is statutory / required wording: seller_guard never rewrites it (the Texas
# equitable-interest line says "may assign", which the "assign" rewrite below would garble). Identified by the profile's own
# text (engine/state_rules.disclosure_line) and by the "<State> disclosure:" lead-in every one of them starts with.
_DISCLOSURE_LEAD = re.compile(r"(?:Texas|Ohio|Indiana|Florida|Georgia|Pennsylvania|New York|New Jersey) disclosure:[^\n]*")


def mandatory_disclosures() -> list[str]:
    """Every required-disclosure sentence the state profiles carry (TX / OH / IN today), longest first."""
    out: list[str] = []
    try:
        from core.states import ALL_STATES
        from engine import state_rules
        out = [x for x in (state_rules.disclosure_line(st) for st in ALL_STATES) if x]
        out.extend([state_rules.TX_EQUITABLE_LINE, state_rules.TX_PRECONTRACT_LINE])
    except Exception:                                      # noqa: BLE001 - no profiles: the lead-in pattern still protects
        pass
    return sorted({x for x in out if x}, key=len, reverse=True)


# The verbatim statutory disclosures (Ohio R.C. 5301.95 form, Texas Occ. Code 1101.0045 / Prop. Code 5.0205, from
# config/statutory_disclosures.yaml) say "assigns", "assignment" and "assign": statute text is never rewritten. Matched in
# full whatever the line wrapping, plus from each text's own opening words to the end of its paragraph.
_STATUTORY_LEADIN = re.compile(
    r"(?:Ohio law requires a wholesaler acting as a grantee|Sec\. (?:1101\.0045|5\.0205)\.)[^\n]*(?:\n(?![ \t]*\n)[^\n]*)*")


def _statutory_patterns() -> list[re.Pattern[str]]:
    try:
        from engine import state_rules
        texts = state_rules.statutory_texts()
    except Exception:                                      # noqa: BLE001 - no statutory file: the lead-in pattern still protects
        texts = []
    return list(_compiled_statutory(tuple(texts)))


@functools.lru_cache(maxsize=4)
def _compiled_statutory(texts: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(r"\s+".join(re.escape(w) for w in t.split())) for t in texts)


def seller_guard(text: str) -> str:
    """Every e-mail to a listing agent, right before it goes (agent_outreach.deliver): no price range (3.3a) and no
    "assign / assignee / assignment" wording (3.3b: "me or my investment partner" / "designated purchasing entity").
    A state's mandatory disclosure sentence (TX equitable interest, OH / IN wholesaler lines) and the verbatim statutory
    disclosure texts (OH R.C. 5301.95, TX Occ. Code 1101.0045 / Prop. Code 5.0205) are left exactly as written."""
    keep: list[str] = []

    def hold(sentence: str) -> str:
        keep.append(sentence)
        return f"\x00{len(keep) - 1}\x00"
    work = text or ""
    for rx in _statutory_patterns():
        work = rx.sub(lambda m: hold(m.group(0)), work)
    work = _STATUTORY_LEADIN.sub(lambda m: hold(m.group(0)), work)
    for line in mandatory_disclosures():
        if line in work:
            work = work.replace(line, hold(line))
    work = _DISCLOSURE_LEAD.sub(lambda m: hold(m.group(0)), work)
    out = single_figure(work)
    for rx, sub in _ASSIGN_SUBS:
        out = rx.sub(sub, out)
    return re.sub(r"\x00(\d+)\x00", lambda m: keep[int(m.group(1))], out)


# -- lint --------------------------------------------------------------------------------------------
# v7.6: per-mailbox plain-text signatures with Direct phone & clean CAN-SPAM separation (pinned off for older tests in conftest).
MAILBOX_SIGNATURES = True
DEFAULT_DIRECT_PHONE = "(732) 630-9417"
MAILBOX_TITLES: dict[str, tuple[str, str]] = {
    "maharsh@khatriacquisitions.com": ("Maharsh Khatri", "Managing Partner | Khatri Acquisitions"),
    "acquisitions@khatriacquisitions.com": ("Maharsh Khatri", "Acquisitions | Khatri Acquisitions"),
    "maharsh@khatriinvestments.com": ("Maharsh Khatri", "Acquisitions | Khatri Investments"),
    "acquisitions@khatriinvestments.com": ("Maharsh Khatri", "Acquisitions Team | Khatri Investments"),
    "maharsh@khatrimidwest.com": ("Maharsh Khatri", "Acquisitions | Khatri Midwest"),
    "acquisitions@khatrimidwest.com": ("Maharsh Khatri", "Acquisitions Team | Khatri Midwest"),
}
_STATUTORY_TAIL_RE = re.compile(
    r"(?i)^(?:This solicitation is not from a licensed|Solicitor:|Expected purchaser|Who's buying:|Why it nets|"
    r"Private investor / principal|I'm an investor buying as a principal|Price:|Property:|"
    r"If you'd rather|To stop hearing|Reply \"?no more)"
)
_LEGACY_SIG_LINE_RE = re.compile(
    r"(?i)^(?:Thanks|Thank you|Best|Regards|Sincerely)[,!.]?$|"
    r"^(?:Maharsh|Maharsh Khatri|Khatri Acquisitions|Khatri Investments|Khatri Midwest|"
    r"Managing Partner\s*\||Acquisitions(?: Team)?\s*\||Maharsh Khatri\s*\||Direct:\s*)"
)


def _sig_phone_text(op: dict[str, str] | None = None) -> str:
    op = op or operator()
    if email_only():
        return ""
    raw = str(op.get("phone") or "").strip() or DEFAULT_DIRECT_PHONE
    return raw if raw.lower().startswith("direct:") else f"Direct: {raw}"


def mailbox_signature_lines(sender_email: str | None = None, op: dict[str, str] | None = None) -> list[str]:
    """Per-domain plain-text signature (zero images, zero URLs, no duplicate names)."""
    op = op or operator()
    addr = str(sender_email or "").strip().lower()
    if addr in MAILBOX_TITLES:
        lines = list(MAILBOX_TITLES[addr])
    elif addr.endswith(("@gmail.com", "@googlemail.com")) or not addr:
        lines = ["Maharsh Khatri | Khatri Acquisitions"]
    else:
        local, _, dom = addr.partition("@")
        brand_map = {
            "khatriacquisitions.com": "Khatri Acquisitions",
            "khatriinvestments.com": "Khatri Investments",
            "khatrimidwest.com": "Khatri Midwest",
        }
        brand = brand_map.get(dom, op.get("brand") or op.get("company") or "Khatri Acquisitions")
        if local == "acquisitions" and dom in ("khatriinvestments.com", "khatrimidwest.com"):
            role = f"Acquisitions Team | {brand}"
        elif local == "acquisitions":
            role = f"Acquisitions | {brand}"
        elif local == "maharsh" and dom == "khatriacquisitions.com":
            role = f"Managing Partner | {brand}"
        elif local == "maharsh":
            role = f"Acquisitions | {brand}"
        else:
            role = f"Maharsh Khatri | {brand}"
        lines = ["Maharsh Khatri", role] if not role.startswith("Maharsh Khatri") else [role]
    phone_line = _sig_phone_text(op)
    if phone_line:
        lines.append(phone_line)
    return lines


def apply_mailbox_signature(text: str, sender_email: str | None, op: dict[str, str] | None = None, *, cold: bool = False) -> str:
    """Cleanly replace cramped 'Thanks, Maharsh / Khatri Acquisitions / Maharsh Khatri' signatures with per-mailbox plain-text formatting.

    Preserves statutory disclosures, deal summary lines, and cleanly separates CAN-SPAM postal address + opt-out on cold outreach.
    """
    raw = str(text or "")
    if not raw.strip() or not sender_email:
        return raw
    op = op or operator()
    sig_lines = mailbox_signature_lines(sender_email, op)
    postal = str(op.get("postal") or "").strip()
    lines = raw.splitlines()
    signoff_idx = next((i for i, ln in enumerate(lines) if ln.strip() in SIGNOFFS), None)
    if signoff_idx is None:
        # Handle bodies without an existing sign-off: split off trailing footer/statutory/postal/opt-out lines cleanly
        body_lines: list[str] = []
        tail_lines = []
        in_tail = False
        for ln in lines:
            s = ln.strip()
            if not in_tail and (
                has_opt_out_line(s)
                or _STATUTORY_TAIL_RE.match(s)
                or (postal and postal.casefold() in s.casefold())
                or re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", s)
                and ("," in s or "reply stop" in s.lower() or "opt out" in s.lower())
            ):
                in_tail = True
            if in_tail:
                tail_lines.append(ln)
            else:
                body_lines.append(ln)
        head = "\n".join(body_lines).rstrip()
    else:
        head = "\n".join(lines[:signoff_idx]).rstrip()
        tail_lines = lines[signoff_idx + 1:]
    statutory_lines: list[str] = []
    other_lines: list[str] = []
    saw_postal = False
    saw_opt_out = False
    for ln in tail_lines:
        s = ln.strip()
        if not s:
            continue
        if has_opt_out_line(s):
            saw_opt_out = True
            if "." in s:
                pre = s.split("Reply stop", 1)[0].split("reply stop", 1)[0].strip(" .")
                if pre and ((postal and postal.casefold() in pre.casefold()) or re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", pre)):
                    saw_postal = True
                    if not postal:
                        postal = re.sub(r"^(?:Maharsh(?:\s+Khatri)?|Khatri\s+\w+|Mail:\s*),\s*", "", pre, flags=re.I).strip()
            continue
        if (postal and postal.casefold() in s.casefold()) or re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", s):
            saw_postal = True
            if not postal:
                postal = re.sub(r"^(?:Maharsh(?:\s+Khatri)?|Khatri\s+\w+|Mail:\s*),\s*", "", s, flags=re.I).strip()
            continue
        if _STATUTORY_TAIL_RE.match(s):
            statutory_lines.append(s)
            continue
        if _LEGACY_SIG_LINE_RE.match(s) or s == str(op.get("phone") or "").strip() or s == DEFAULT_DIRECT_PHONE:
            continue
        if brand() and s.casefold() == brand().casefold():
            continue
        if str(op.get("company") or "").strip().casefold() == s.casefold():
            continue
        if s.casefold() in {"maharsh", "maharsh khatri"}:
            continue
        other_lines.append(s)
    blocks = []
    if head:
        blocks.append(head)
    blocks.append("\n".join(["Thanks,", *sig_lines]))
    if other_lines:
        blocks.append("\n".join(other_lines))
    footer_block = list(statutory_lines)
    if cold:
        if (saw_postal or postal) and postal:
            footer_block.append(postal)
        if saw_opt_out or cold:
            footer_block.append(OPT_OUT_LINE)
    if footer_block:
        blocks.append("\n".join(dict.fromkeys(footer_block)))
    return "\n\n".join(blocks)


def split_signature(text: str) -> tuple[str, str]:
    """(everything above the sign-off, the sign-off and below). Falls back to the divider, then the whole text."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() in SIGNOFFS:
            return "\n".join(lines[:i]), "\n".join(lines[i:])
    for divider in (DIVIDER, DETAILS):
        if divider in text:
            head, _, tail = text.partition(divider)
            return head, divider + tail
    return text, ""


def word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9$][A-Za-z0-9$,.'/&%-]*", text))


_GREETING_ANY = re.compile(r"^\s*(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b([^\n]{0,80})", re.I | re.M)
_GREETING_BAD = re.compile(
    r"\b(?:partners?|buyers?|agents?|associates?|brokers?|realtors?|offices?|llc|inc|corp|ltd|company|realty|"
    r"image|sent|unverified|maharsh|khatri)\b|"
    r"^\s*(?:the\s+)?teams?\s*$|<<<|>>>|[{}]",
    re.I,
)


def greeting_problem(text: str) -> str:
    """v6.2 step 3b ("Hi my buying partner,"): a greeting is a real first name or "Hi there,", never a role word, a template brace or a
    raw display name. Empty = fine."""
    for m in _GREETING_ANY.finditer(str(text or "")):
        head = m.group(1).split(",")[0].split("!")[0]
        if _GREETING_BAD.search(head):
            return f"greeting is not a person's first name: {m.group(0).strip()[:60]!r} (use their first name or \"Hi there,\")"
        break                                                          # only the opening greeting
    return ""


_CALLING_NOW_RE = re.compile(r"(?i)\b(?:(?:i(?:'m| am)?\s+)?calling you (?:right )?now|giv(?:e|ing) you a call right now)\b")
_RAW_JSON_RE = re.compile(r'^\s*[\[{]|"(?:body|reply|decision|action|confidence|reasoning_short|read|self_check)"\s*:')


def contains_raw_json(text: str) -> bool:
    return bool(_RAW_JSON_RE.search(str(text or "").strip()))


def unwrap_json_body(text: str) -> str:
    """If a draft accidentally returned `{"body": "..."}`, extract its body string; if unrecoverable JSON, return ''."""
    s = str(text or "").strip()
    if not s.startswith("{"):
        return text
    import json
    try:
        obj = json.loads(s)
        if isinstance(obj, dict) and isinstance(obj.get("body"), str):
            return obj["body"].strip()
    except ValueError:
        pass
    return text


def lint(text: str, *, max_words: int = MAX_WORDS, sms: bool = False, deal: dict | None = None, now: Any = None) -> list[str]:
    """Problems that make a message read as spam, AI or legalese. Empty list = ship it."""
    problems: list[str] = []
    if contains_raw_json(text):
        problems.append("raw JSON text in outbound copy")
    if _CALLING_NOW_RE.search(str(text or "")):
        problems.append("falsely claims 'calling you now'")
    if greet := greeting_problem(text):
        problems.append(greet)
    if "—" in text:
        problems.append("em-dash")
    attend = attendance_words(text)
    if attend:
        problems.append(f"physical-attendance wording: {attend!r} (the operator works 100% remotely)")
    from engine import walkthrough_policy                       # v6.2c-2: never a live walkthrough, FaceTime included
    problems.extend(walkthrough_policy.problems(text, deal=deal, now=now))   # v6.8: + in-person / excuse; booked claims when a deal is given
    if re.search(r"(?i)\breply\s+(?:stop\b|\"no more\")", text) and sms:
        problems.append("opt-out boilerplate")
    if "**" in text or re.search(r"(^|\s)__\w", text) or re.search(r"^#{1,6}\s", text, re.M):
        problems.append("markdown")
    for m in sorted({m.group(1).lower() for m in _FORBIDDEN_RE.finditer(text)}):
        problems.append(f"forbidden phrase: {m!r}")
    if sms:
        if len(text) > SMS_MAX_CHARS:
            problems.append(f"SMS is {len(text)} characters (max {SMS_MAX_CHARS})")
        return problems
    head, _ = split_signature(text)
    if any(_BULLET_RE.match(line) for line in head.splitlines()):
        problems.append("bullet list above the signature")
    n = word_count(head)
    if n > max_words:
        problems.append(f"{n} words above the signature (max {max_words})")
    return problems
