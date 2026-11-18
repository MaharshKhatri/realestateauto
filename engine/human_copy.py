"""Plain, human outreach copy (e-mail + SMS) and the linter that keeps it that way.

Listing agents, sellers and buyers get dozens of templated "investor" e-mails a day. The ones that get answered
read like a quick note from a person, so every message this system drafts is built here:

  * a low-key subject (``question on 12 Main St``, ``12 Main St (saw the Nov 12 sale date)``);
  * 3-5 short plain sentences above the sign-off (aim for under 85 words; 110 is the hard limit);
  * a plain signature: first name, then ``Full Name | Company``, then the phone number;
  * everything the law or our own rules require (investor / may-assign disclosure, unrepresented-buyer wording,
    offer terms, CAN-SPAM postal address and opt-out) under a ``--- Offer Summary ---`` divider below the
    signature, where it is complete and easy to find without turning the note into a form letter.

`lint()` rejects stock phrases ("I hope this email finds you well", "opportunity", "synergy", ...), em-dashes,
markdown, bullet lists and long bodies. tests/test_human_copy.py runs it over every template and offer track.
"""
from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from urllib.parse import quote

from core.config import settings
from core.text import format_phone, postal_title

MAX_WORDS = 110          # hard limit above the sign-off
TARGET_WORDS = 85        # what the templates aim for
SMS_MAX_CHARS = 320      # two SMS segments
DIVIDER = "--- Offer Summary ---"
DETAILS = "--- Details ---"            # same block for a no-price inquiry
SIGNOFFS = ("Thanks,", "Best,", "Thank you,")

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
            "postal": (op.get("mailing_address") or "").strip()}


def money(v: float | None) -> str:
    return f"${v:,.0f}" if v else "?"


def street(address: str | None) -> str:
    """'12 SAMPLE ST, Newark' / '12 Sample St, Newark' -> '12 Sample St' (what a person types in a subject)."""
    # "1555 Forge Pond Rd." + "." never prints "Rd.." (2026-11-18 hold draft): the trailing period is dropped here
    return postal_title((address or "").split(",")[0].strip()).strip().rstrip(".").strip()


# A team / office name in the contact's name field ("The Smith Group", "Keller Team", "ABC Realty LLC"): never "Hi The,"
_GROUP_NAME = re.compile(r"(?i)^the(?:\s|$)|\b(?:group|team|realty|realtors?|associates|llc|inc|partners|properties|homes|"
                         r"real estate|brokerage)\b")


_HANDLE_WORDS = re.compile(r"(?i)realtor|realty|broker|homes|properties|sells")


def handle_like(name: str | None, email: str | None = None) -> bool:
    """A display name that is really an e-mail handle ("Stacystefanirealtor <stacystefanirealtor@gmail.com>", 2026-11-18):
    one token that equals the address's local part, carries a brokerage word, or runs past 12 letters."""
    words = (name or "").replace('"', " ").split()
    if len(words) != 1:
        return False
    w = words[0].strip(".,").lower()
    local = (email or "").split("@")[0].lower()
    return bool(local and w == re.sub(r"[^a-z]", "", local)) or w == local or bool(_HANDLE_WORDS.search(w)) or len(w) > 12


def first_name(name: str | None, fallback: str = "there") -> str:
    """The greeting name. A person: their first name. A team / office (2026-11-18: "Hi The,"): "<Group> Team" when the
    name is short and reads as a team ("The Smith Group" -> "Smith Group Team"), else the fallback ("there")."""
    raw = " ".join((name or "").replace(",", " ").split())
    if raw and _GROUP_NAME.search(raw):
        core = re.sub(r"(?i)^the(?:\s+|$)", "", raw)
        core = re.sub(r"(?i)\s*\b(?:llc|inc|l\.l\.c\.)\.?$", "", core).strip(" .,")
        core = re.sub(r"(?i)\s+team$", "", core).strip()
        if core and len(core.split()) <= 3 and re.fullmatch(r"[A-Za-z][A-Za-z&.'\- ]*", core):
            return f"{postal_title(core) if core.isupper() or core.islower() else core} Team"
        return fallback
    parts = raw.split()
    return parts[0].title() if parts else fallback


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


def footer_lines(op: dict[str, str] | None = None, opt_out: str = 'Reply "no more" and I won\'t e-mail you again.'
                 ) -> list[str]:
    """CAN-SPAM: the sender's postal address and a working opt-out on every commercial e-mail."""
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


def conversational_disclosure(company: str = "") -> str:
    """The one who's-buying line on a priced reply in a live thread (CFA: honest about who signs and that it can be an
    entity; the LOI says "and/or assigns ... may assign" in full)."""
    return ("I'm an investor buying as a principal, cash and as-is, not a licensed agent; the purchasing entity (me, or "
            "one I designate, which may include my investment partner) is named before attorney review ends.")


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


def investor_disclosure(company: str) -> str:
    """The who's-buying line in a listing-agent e-mail (operator 2026-11-18: no "and/or assigns" / "assign" wording in
    agent e-mails): a principal, closing in their own name or a designated purchasing entity (which may include an
    investment partner) named before attorney review ends. The attached LOI carries the full principal clause."""
    who = company or "me"
    return (f"Who's buying: {who}, a real estate investor buying as a principal, not a licensed agent. The buyer is me "
            "or a designated purchasing entity (which may include my investment partner), named before attorney review "
            "ends; the seller's price and terms stay the same.")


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
    """"$465,000-$475,000" / "$495,700 to $500,700" -> "around $470,000" / "around $500,000" (3.3a: one number, never a
    range in a seller e-mail): the midpoint, rounded to the nearest $5,000 (a "around" already in front is kept once)."""
    def one(m: re.Match[str]) -> str:
        lo, hi = _amount(m.group(1)), _amount(m.group(2))
        if not lo or not hi or hi < lo or hi > 2 * lo:
            return m.group(0)
        return f"around {money(round((lo + hi) / 2 / 5000) * 5000)}"
    out = _RANGE.sub(one, text or "")
    return re.sub(r"(?i)\b(around|about|roughly|approximately|near)\s+around\s", r"\1 ", out)


def seller_guard(text: str) -> str:
    """Every e-mail to a listing agent, right before it goes (agent_outreach.deliver): no price range (3.3a) and no
    "assign / assignee / assignment" wording (3.3b: "me or my investment partner" / "designated purchasing entity")."""
    out = single_figure(text or "")
    for rx, sub in _ASSIGN_SUBS:
        out = rx.sub(sub, out)
    return out


# -- lint --------------------------------------------------------------------------------------------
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


def lint(text: str, *, max_words: int = MAX_WORDS, sms: bool = False) -> list[str]:
    """Problems that make a message read as spam, AI or legalese. Empty list = ship it."""
    problems: list[str] = []
    if "—" in text:
        problems.append("em-dash")
    if "**" in text or re.search(r"(^|\s)__\w", text) or re.search(r"^#{1,6}\s", text, re.M):
        problems.append("markdown")
    for m in sorted({m.group(1).lower() for m in _FORBIDDEN_RE.finditer(text)}):
        problems.append(f"forbidden phrase: {m!r}")
    if sms:
        if len(text) > SMS_MAX_CHARS:
            problems.append(f"SMS is {len(text)} characters (max {SMS_MAX_CHARS})")
        if "STOP" not in text:
            problems.append("SMS has no STOP opt-out")
        return problems
    head, _ = split_signature(text)
    if any(_BULLET_RE.match(line) for line in head.splitlines()):
        problems.append("bullet list above the signature")
    n = word_count(head)
    if n > max_words:
        problems.append(f"{n} words above the signature (max {max_words})")
    return problems
