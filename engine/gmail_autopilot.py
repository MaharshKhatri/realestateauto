"""Phase 8: the Gmail autopilot. It reads agent replies over IMAP, sends Touch 2 by itself, and sends a paced daily batch.

The operator's Gmail address and app password from My Setup (SMTP_USER / SMTP_APP_PASSWORD in .env) work for both
smtp.gmail.com and imap.gmail.com. This module uses only the standard library (imaplib, email, smtplib via
engine.agent_outreach.deliver):

* **poll_gmail_replies()** (every `poll_minutes`, or on demand) opens INBOX **read-only** and fetches headers with
  BODY.PEEK, so nothing gets marked as read. It looks only at messages newer than the last UID it saw. A message is
  downloaded past its headers only when it belongs to one of our leads, matched by one of:
  - thread: In-Reply-To / References hold a Message-ID we sent or received;
  - agent_email: the sender is a listing agent we wrote to (their street in the text picks the listing when they
    have several; otherwise agent_latest, the one we wrote to last);
  - address: an unknown sender whose subject names a street we e-mailed about.
  Out-of-office replies are ignored. Bounces take the dead address off the agent's card. Everything else goes to
  engine.reply_negotiator (analyze + record: AGENT_REPLIED, counter, stage, opt-out suppression).
* **Touch 1 -> Touch 2 by itself** (`auto_send_touch2`) happens only when all of these hold:
  - the reply says the house is available;
  - the reply has no number, no other topic (tank, tenants, CO, POF, bidding war, estate, short sale, under
    contract, stop), and no question beyond "what's your offer?";
  - the match came from the thread or the agent's own address;
  - pre-flight shows nothing that blocks a price;
  - the priced packet builds with no warning and its LOI generates.
  The offer then goes out in the agent's Gmail thread (In-Reply-To / References, "Re:" subject) with the one-page
  LOI attached, after a human-paced delay and inside `send_hours`, and is logged with its 48-hour follow-up.
  Anything else waits in the Action Needed box for one click (approve()). Nothing negotiates by itself.
* **run_daily_outbound_autopilot()** sends today's top ready cards (urgent listed foreclosures, due follow-ups, GO /
  VERIFY MLS fixers that have an e-mail) over SMTP, 25-60 s apart, inside the rolling 25-per-24-hours limit. Every
  send goes through engine.autopilot.send (the same gates, logging and 48-hour follow-up as the Send button).

Privacy: unmatched mail is never downloaded or stored. A matched reply keeps only the agent's own words (quoted
history stripped, capped at `max_body_chars`). Nothing goes to any service but Gmail.
"""
from __future__ import annotations

import html as _html
import imaplib
import logging
import os
import random
import re
import smtplib
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from email import message_from_bytes, policy
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from core.mail import GmailSendError, clean_app_password, explain, sender_address, ssl_context
from core.text import format_phone
from agents.base import AgentContext, BaseAgent
from db.database import session_scope
from db.models import Contact, ContactType, InboundReply, Interaction, Lead, SwarmState
from engine import agent_outreach as ao
from engine import daniels_law as dl
from engine import human_copy as hc
from engine import throughput as tp

log = logging.getLogger(__name__)

STATE_KEY = "gmail_autopilot"
OPEN_STATUSES = ("needs_approval", "auto_queued", "sending")
HANDLED_STATUSES = ("auto_sent", "approved", "opted_out", "bounce", "dismissed")
HEADER_FIELDS = ("FROM", "TO", "SUBJECT", "DATE", "MESSAGE-ID", "IN-REPLY-TO", "REFERENCES", "AUTO-SUBMITTED",
                 "X-AUTOREPLY", "X-AUTORESPOND", "PRECEDENCE", "CONTENT-TYPE")
AUTO_OK_INTENTS = {"AVAILABLE", "QUESTION", "ASKS_ROLE", "ASKS_SHOWING", "CALL_ME", "BACKUP", "PRICE_DROP"}
# Pre-flight issues that must reach a person before a price does (the rest are "confirm on the call" notes).
PRICE_BLOCKERS = re.compile(r"FRFPA|payoff|condo / townhouse unit|unit count|sheriff sale in|outlier|not a 1-4|"
                            r"above every comp|confidence [0-4]\d/100", re.I)
OFFER_QUESTION = re.compile(r"what('?s| is| would be) (your|the) (offer|number|price)|how much|what (number|price)|"
                            r"(send|give) (me |us )?(your|an|the) (offer|number)|make (me |us )?an offer|"
                            r"submit (an|your) offer|any offers?|what can you (do|offer|pay)|what are you thinking", re.I)
AUTO_SUBJECT = re.compile(r"^\s*(automatic reply|auto(matic)?[- ]?(reply|response)|out of (the )?office|ooo\b|"
                          r"away from (the |my )?(office|desk)|on vacation|autoreply)", re.I)
BOUNCE_FROM = re.compile(r"^(mailer-daemon|postmaster)@", re.I)
MSGID = re.compile(r"<[^<>\s]+>")


class GmailError(RuntimeError):
    """Gmail could not be reached or refused the sign-in (the message says which)."""


class ApprovalError(ValueError):
    pass


class CampaignError(ValueError):
    pass


def _cfg() -> dict[str, Any]:
    return settings().get("gmail_autopilot", {}) or {}


def credentials() -> tuple[str, str] | None:
    from engine import operator_setup
    operator_setup.sync_from_disk()        # a password fixed in My Setup / .env counts without a restart
    user, pw = os.environ.get("SMTP_USER", "").strip(), clean_app_password(os.environ.get("SMTP_APP_PASSWORD", ""))
    return (user, pw) if user and pw else None


def configured() -> tuple[bool, str]:
    if not _cfg().get("enabled", True):
        return False, "gmail_autopilot.enabled is off in settings"
    if credentials() is None:
        return False, "add your Gmail address and app password in My Setup"
    return True, "ok"


def now_eastern(now: datetime | None = None) -> datetime:
    """Naive America/New_York, the convention interactions are stored in."""
    return ao._eastern(now)


def in_send_hours(now: datetime | None = None) -> bool:
    start, end = (_cfg().get("send_hours") or [8, 20])[:2]
    return int(start) <= now_eastern(now).hour < int(end)


def send_hours_text() -> str:
    start, end = (_cfg().get("send_hours") or [8, 20])[:2]
    fmt = lambda h: f"{(int(h) - 1) % 12 + 1} {'AM' if int(h) < 12 else 'PM'}"   # noqa: E731
    return f"{fmt(start)} to {fmt(end)} Eastern"


# -- parsing --------------------------------------------------------------------------------------------------
@dataclass
class Mail:
    uid: int
    message_id: str
    from_email: str
    from_name: str
    subject: str
    received_at: datetime | None
    in_reply_to: str | None
    references: list[str] = field(default_factory=list)
    text: str = ""
    signed: str = ""                               # the first name they sign with ("Thanks,\nKathy"), 3.4a
    auto_reply: bool = False
    bounce: bool = False
    bounced_ids: list[str] = field(default_factory=list)
    bounced_addresses: list[str] = field(default_factory=list)
    delayed_addresses: list[str] = field(default_factory=list)   # a Delay notice: no cold follow-up for 14 days
    block_code: str | None = None                  # a bounce carrying Gmail's spam / rate code (engine/cold_guard.py)
    block_strong: bool = False                     # Google's OWN account-level wording (not a recipient's policy filter)
    soft_bounce: bool = False                      # the server never answered / the mailbox is full (not counted)


def _ids(value: Any) -> list[str]:
    return MSGID.findall(str(value or ""))


def _received(msg: Message) -> datetime | None:
    try:
        dt = parsedate_to_datetime(str(msg.get("Date")))
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return now_eastern(dt) if dt.tzinfo else dt


def is_auto_reply(msg: Message) -> bool:
    submitted = str(msg.get("Auto-Submitted") or "").strip().lower()
    if submitted and submitted != "no":
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    if str(msg.get("Precedence") or "").strip().lower() in ("auto_reply", "bulk", "junk", "list"):
        return True
    return bool(AUTO_SUBJECT.search(str(msg.get("Subject") or "")))


def _is_bounce(msg: Message, from_email: str) -> bool:
    ctype = str(msg.get("Content-Type") or "").lower()
    return bool(BOUNCE_FROM.match(from_email)) or ("multipart/report" in ctype and "delivery-status" in ctype)


def parse_headers(raw: bytes, uid: int, uidvalidity: int = 0) -> Mail:
    msg = message_from_bytes(raw, policy=policy.default)
    name, addr = parseaddr(str(msg.get("From") or ""))
    mid = (_ids(msg.get("Message-ID")) or [f"<uid-{uidvalidity}-{uid}@imap.local>"])[0]
    irt = (_ids(msg.get("In-Reply-To")) or [None])[0]
    return Mail(uid=uid, message_id=mid, from_email=addr.strip().lower(), from_name=name.strip(),
                subject=str(msg.get("Subject") or "").strip(), received_at=_received(msg), in_reply_to=irt,
                references=_ids(msg.get("References")), auto_reply=is_auto_reply(msg),
                bounce=_is_bounce(msg, addr.strip().lower()))


_QUOTE_START = [
    re.compile(r"^\s*On\b.{0,240}\bwrote:\s*$", re.I),                   # Gmail / Apple Mail (one line)
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}", re.I),           # Outlook
    re.compile(r"^\s*-{2,}\s*Forwarded message\s*-{2,}", re.I),
    re.compile(r"^\s*_{8,}\s*$"),                                        # Outlook web separator
    re.compile(r"^\s*>"),                                                # quoted lines
    re.compile(r"(sent from my (iphone|ipad|android|samsung|galaxy|mobile|phone|cell)|get outlook for (ios|android))", re.I),
    re.compile(r"^--\s*$"),                                             # the standard signature delimiter
]
# A sign-off on its own line ends the message: everything under it is the signature (name, brokerage, phones,
# "Top 1%", "20 Million Dollar Sales Volume", ...), and none of it is part of the answer.
_SIGN_OFF = re.compile(r"^\s*(sincerely|best|best regards|regards|kind regards|warm regards|warmly|thanks|thank you|"
                       r"thanks again|many thanks|cheers|respectfully|all the best|talk soon)[,.!]?\s*$", re.I)
_OUTLOOK_FROM = re.compile(r"^\s*\*?From:\*?\s", re.I)
_OUTLOOK_NEXT = re.compile(r"^\s*\*?(Sent|Date|To|Subject):\*?\s", re.I)


# 3.5 (2026-11-18, Jodi: "He will not be accepting your offer. Jodi Monetti > On Nov 17, 2026, at 8:06 AM, ... wrote:"):
# the quoted thread can start mid-line; everything from there on is ours, never theirs
_INLINE_QUOTE = re.compile(r"(?:^|\s)(?:>\s*)?On\s+\w{3}[^\n]{0,160}?\bwrote:|-{3,}\s*Original Message\s*-{3,}|"
                           r"\bFrom:\s[^\n]{1,120}?\bSent:\s", re.I)


def strip_quoted(text: str, limit: int | None = None) -> str:
    """The agent's own words: everything above the quoted thread, the phone signature or the Outlook header block."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    m = _INLINE_QUOTE.search(raw)
    if m:
        raw = raw[:m.start()]
    lines = raw.split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if any(p.search(line) for p in _QUOTE_START):
            break
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if re.match(r"^\s*On\b", line, re.I) and re.search(r"\bwrote:\s*$", nxt, re.I) and len(line) < 200:
            break                                                        # "On ... <x@y.com>\nwrote:" (wrapped)
        if _OUTLOOK_FROM.match(line) and any(_OUTLOOK_NEXT.match(x) for x in lines[i + 1:i + 5]):
            break
        if _SIGN_OFF.match(line) and any(x.strip() for x in out):
            break
        out.append(line.rstrip())
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    limit = limit or int(_cfg().get("max_body_chars", 4000))
    return body[:limit]


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<div[^>]+class=\"?[^\">]*gmail_quote.*", "", markup)   # Gmail's quoted thread
    markup = re.sub(r"(?is)<blockquote.*?</blockquote>", "", markup)
    markup = re.sub(r"(?is)<(script|style).*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", markup)
    return _html.unescape(re.sub(r"<[^>]+>", "", markup))


def body_text(msg: Message) -> str:
    part = msg.get_body(preferencelist=("plain", "html")) if hasattr(msg, "get_body") else None
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, ValueError):
        content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return _html_to_text(content) if part.get_content_subtype() == "html" else str(content)


_DSN_ACTION = re.compile(r"(?im)^\s*Action:\s*(failed|delayed|delivered|relayed|expanded)\b")
_DELAY_WORDS = re.compile(r"\(delay\)|delivery incomplete|delivery delayed|delayed mail|will (?:keep )?retry|"
                          r"warning: message .{0,40}delayed|still trying", re.I)


def delay_only(flat: str, subject: str = "") -> bool:
    """A delivery-status notice that only says delivery is delayed (Gmail / the remote server is still retrying)."""
    actions = {a.lower() for a in _DSN_ACTION.findall(flat or "")}
    if actions:
        return "failed" not in actions and "delayed" in actions
    return bool(_DELAY_WORDS.search(subject or "")) or (bool(_DELAY_WORDS.search((flat or "")[:4000]))
                                                         and not re.search(r"(?i)\b(?:couldn'?t|could not|wasn'?t|"
                                                                           r"not) (?:be )?delivered\b|address not "
                                                                           r"found|permanent", (flat or "")[:4000]))


_DSN_STATUS = re.compile(r"(?im)^\s*Status:\s*([245])\.(\d{1,3})\.(\d{1,3})")
_SOFT_WORDS = re.compile(r"did not accept our requests to connect|remote server is misconfigured|"
                         r"inbox is full|mailbox (?:is )?full|over (?:its |their )?quota", re.I)


def soft_bounce(flat: str) -> bool:
    """A failure no mailbox provider decided: the recipient's mail server never answered (Gmail gave up connecting
    after its retries: Status 4.4.x, "did not accept our requests to connect", "remote server is misconfigured") or a
    real mailbox is full (5.2.2). 2026-11-13: three dead company servers and two full inboxes tripped the cold-mail
    pause while only five addresses were truly invalid. The address still stays off every list; it just doesn't count
    toward the bounce pause (engine/cold_guard.py). A 5.1.x unknown user, 5.4.1 / 5.7.x refusal or dead domain counts."""
    statuses = [(c, sub, det) for c, sub, det in _DSN_STATUS.findall(flat or "")]
    if any(c == "5" and not (sub == "2" and det == "2") for c, sub, det in statuses):
        return False
    if any(c == "4" and sub == "4" for c, sub, _ in statuses) or any(c == "5" for c, _, _ in statuses):
        return True
    return bool(_SOFT_WORDS.search((flat or "")[:8000]))


_WORDED_RECIPIENT = [
    re.compile(r"(?i)wasn'?t delivered to\s+<?([^\s<>@,;:]+@[^\s<>,;:]+?)>?(?=[\s,;:]|\.(?:\s|$)|$)"),
    re.compile(r"(?i)delivery to the following recipients?[^\n]*\n+\s*<?([^\s<>@,;:]+@[^\s<>,;:]+?)>?(?=[\s,;:]|$)"),
    re.compile(r"(?im)^\s*<([^\s<>@,;:]+@[^\s<>,;:]+)>:\s*(?:host|550|554|user|recipient)"),
]


def _recipients_in_words(flat: str) -> list[str]:
    """The address a bounce is about, from its sentences, when it carries no Final-Recipient line ("Your message wasn't
    delivered to x@y.com because ...", "<x@y.com>: host ... said: 550 5.1.1"). Never a mailer-daemon or our own sender."""
    out: set[str] = set()
    for pat in _WORDED_RECIPIENT:
        for a in pat.findall(flat[:20000]):
            a = a.lower().rstrip(".")
            if not re.match(r"(?:mailer-daemon|postmaster)@", a) and not a.endswith("@googlemail.com"):
                out.add(a)
    return sorted(out)


def parse_message(raw: bytes, uid: int, uidvalidity: int = 0) -> Mail:
    mail = parse_headers(raw, uid, uidvalidity)
    msg = message_from_bytes(raw, policy=policy.default)
    if mail.bounce:
        flat = raw.decode("utf-8", "replace")
        mail.bounced_ids = [m for m in dict.fromkeys(re.findall(r"(?im)^\s*Message-ID:\s*(<[^<>\s]+>)", flat))
                            if m != mail.message_id]
        mail.bounced_addresses = sorted({a.lower() for a in re.findall(
            r"(?im)^\s*(?:Final|Original)-Recipient:\s*rfc822;\s*<?([^\s<>;]+@[^\s<>;]+)>?", flat)})
        if not mail.bounced_addresses:
            mail.bounced_addresses = _recipients_in_words(flat)     # a notice with no machine-readable part (Mimecast, 5.1.1)
        from engine import cold_guard
        mail.block_code = cold_guard.block_code(flat[:20000])
        mail.block_strong = cold_guard.google_own_block(flat[:20000])
        if mail.block_strong and not mail.block_code:
            mail.block_code = cold_guard.google_block_code(flat[:20000])   # Google's own wording with no spam word next to the code
        mail.soft_bounce = soft_bounce(flat)
        if delay_only(flat, mail.subject):
            # "Delivery incomplete ... Gmail will retry for 47 more hours" (2026-11-11: two of these were counted as
            # bounces, the targets closed and cold mail paused at "5 bounces"). Not a bounce: Gmail is still trying, and
            # a real failure later arrives as its own notice. A block code it carries still counts (cold_guard).
            mail.delayed_addresses = list(mail.bounced_addresses)
            mail.bounced_ids, mail.bounced_addresses = [], []
        return mail
    raw = body_text(msg)
    mail.text = strip_quoted(raw)
    mail.signed = signed_name(quoted_cut(raw))
    return mail


# -- IMAP -------------------------------------------------------------------------------------------------------
_imap_factory: Callable[[], Any] | None = None


def set_imap_factory(factory: Callable[[], Any] | None) -> None:
    """Tests (and a dry run) swap in a fake IMAP connection."""
    global _imap_factory
    _imap_factory = factory


def _default_imap() -> Any:
    # WHOLESALING_IMAP_HOST / _PORT: tests point these at a closed local port so no test can reach a real inbox.
    host = os.environ.get("WHOLESALING_IMAP_HOST") or _cfg().get("imap_host", "imap.gmail.com")
    port = int(os.environ.get("WHOLESALING_IMAP_PORT") or _cfg().get("imap_port", 993))
    # 60 s per socket operation: a busy Gmail answer took longer than 30 s on about 1 run in 5 (2026-11-09)
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl_context(), timeout=60)


def _quote_box(name: str) -> str:
    return name if name.upper() == "INBOX" or name.startswith('"') else f'"{name}"'


def _uid_of(meta: bytes) -> int | None:
    m = re.search(rb"UID (\d+)", meta)
    return int(m.group(1)) if m else None


class Mailbox:
    """INBOX, opened read-only: we never set \\Seen, move or delete anything in the operator's Gmail."""

    def __init__(self, user: str, password: str, mailbox: str | None = None) -> None:
        self.user, self.password = user, password
        self.mailbox = mailbox                 # None = INBOX; "\\Sent" = the account's Sent folder (any language)
        self.imap: Any = None
        self.uidvalidity = 0

    def __enter__(self) -> "Mailbox":
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                self.imap = (_imap_factory or _default_imap)()
                try:
                    self.imap.login(self.user, self.password)
                except imaplib.IMAP4.error as exc:
                    self.__exit__()
                    raise GmailError("Gmail refused the sign-in: check the Gmail address and the 16-letter app password "
                                     f"in My Setup ({exc})") from exc
                box = self.mailbox or _cfg().get("mailbox", "INBOX")
                if box == "\\Sent":
                    box = self._special("\\Sent") or "[Gmail]/Sent Mail"
                elif box == "\\All":
                    box = self._special("\\All") or "[Gmail]/All Mail"
                typ, _ = self.imap.select(_quote_box(box), readonly=True)
                if typ != "OK":
                    self.__exit__()
                    raise GmailError("Gmail would not open the inbox")
                _, val = self.imap.response("UIDVALIDITY")
                try:
                    self.uidvalidity = int((val or [b"0"])[0] or 0)
                except (TypeError, ValueError):
                    self.uidvalidity = 0
                return self
            except (TimeoutError, OSError, imaplib.IMAP4.abort) as exc:
                self.__exit__()
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)
                    continue
        why = explain(last_exc, self.user, "imap.gmail.com")
        raise GmailError(f"can't reach Gmail: {why}" if "CERTIFICATE" not in str(last_exc).upper() else why) from last_exc

    def _special(self, flag: str) -> str | None:
        """The mailbox carrying a special-use flag (RFC 6154), e.g. Gmail's Sent folder in any interface language."""
        try:
            typ, data = self.imap.list()
        except Exception:                  # noqa: BLE001 - an old server without LIST attributes: use the default
            return None
        for line in data or []:
            text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            if flag.lower() in text.lower():
                m = re.search(r'"([^"]+)"\s*$', text) or re.search(r"(\S+)\s*$", text)
                if m:
                    return m.group(1)
        return None

    def __exit__(self, *exc: Any) -> None:
        for step in ("close", "logout"):
            try:
                if self.imap is not None:
                    getattr(self.imap, step)()
            except Exception:          # noqa: BLE001 - closing a dead connection must not hide the real error
                pass
        self.imap = None

    def search(self, after_uid: int, since: date) -> list[int]:
        for attempt in range(2):
            try:
                if after_uid:
                    typ, data = self.imap.uid("SEARCH", None, "UID", f"{after_uid + 1}:*")
                else:
                    typ, data = self.imap.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"))
                break
            except (TimeoutError, OSError, imaplib.IMAP4.abort):
                if attempt == 0:
                    self.__exit__()
                    self.__enter__()
                    continue
                raise
        if typ != "OK":
            raise GmailError("Gmail search failed")
        uids = [int(x) for x in (data[0] or b"").split() if x.isdigit()]
        return sorted(u for u in uids if u > after_uid)          # "N:*" always returns the newest message

    def _fetch(self, uids: list[int], what: str) -> dict[int, bytes]:
        out: dict[int, bytes] = {}
        for i in range(0, len(uids), 100):
            chunk = ",".join(str(u) for u in uids[i:i + 100])
            for attempt in range(2):
                try:
                    typ, data = self.imap.uid("FETCH", chunk, f"(UID {what})")
                    break
                except (TimeoutError, OSError, imaplib.IMAP4.abort):
                    if attempt == 0:
                        self.__exit__()
                        self.__enter__()
                        continue
                    raise
            if typ != "OK":
                raise GmailError("Gmail fetch failed")
            for item in data or []:
                if isinstance(item, tuple) and len(item) >= 2:
                    uid = _uid_of(item[0])
                    if uid is not None:
                        out[uid] = item[1]
        return out

    def headers(self, uids: list[int]) -> dict[int, bytes]:
        return self._fetch(uids, f"BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})]")

    def message(self, uid: int) -> bytes:
        return self._fetch([uid], "BODY.PEEK[]").get(uid, b"")


def forward_attachments(gm_id: str, out_dir: Any, *, max_files: int = 6) -> list[Any]:
    """The PDF / document attachments of one inbound message, saved under `out_dir`, for a sealed note's
    {"attach_from": "<Gmail message id>"} (operator 2026-11-16: forward the agent's lease and ledger to the money partner).

    `gm_id` is the id Gmail's web / API shows (16 hex digits); IMAP finds it with X-GM-MSGID in All Mail (read-only,
    BODY.PEEK). Only attachments are kept (PDF, Word, Excel, images, up to 12 MB each, 17 MB in all); the message text is not stored."""
    creds = credentials()
    if creds is None:
        raise GmailError("no Gmail credentials")
    raw = str(gm_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8,20}", raw):
        raise GmailError("not a Gmail message id")
    with Mailbox(*creds, mailbox="\\All") as box:
        typ, data = box.imap.uid("SEARCH", None, "X-GM-MSGID", str(int(raw, 16)))
        uids = [int(x) for x in ((data or [b""])[0] or b"").split() if x.isdigit()] if typ == "OK" else []
        if not uids:
            raise GmailError("message not found")
        blob = box.message(uids[0])
    from pathlib import Path
    msg = message_from_bytes(blob, policy=policy.default)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    for part in msg.iter_attachments():
        name = part.get_filename() or ""
        if not re.search(r"\.(pdf|docx?|xlsx?|csv|jpe?g|png|heic)$", name, re.I):
            continue
        body = part.get_payload(decode=True) or b""
        if not body or len(body) > 12_000_000:
            continue
        safe = re.sub(r"[^\w .()-]+", "_", Path(name).name).strip() or f"attachment{len(saved) + 1}.pdf"
        if sum(p.stat().st_size for p in saved) + len(body) > 17_000_000:
            break                              # Gmail's 25 MB per message, after base64
        path = out_dir / safe
        path.write_bytes(body)
        saved.append(path)
        if len(saved) >= max_files:
            break
    return saved


# -- matching ---------------------------------------------------------------------------------------------------
@dataclass
class Known:
    own: str
    thread: dict[str, int]                         # Message-ID -> lead
    agents: dict[str, list[int]]                   # agent e-mail -> leads where they are the listing agent
    touched: dict[int, datetime]                   # lead -> our last e-mail / text to its agent
    streets: dict[int, re.Pattern[str]]            # lead -> "30 Rieder" pattern (touched leads only)
    seen: set[str]
    phones: dict[str, list[int]] = field(default_factory=dict)   # agent phone (10 digits) -> leads (Google Voice)
    subjects: dict[str, list[int]] = field(default_factory=dict)  # a subject we sent (Re:/Fwd: stripped, lower) -> leads
    exact_subjects: dict[str, list[int]] = field(default_factory=dict)
    vip: set[str] = field(default_factory=set)
    names: dict[int, list[str]] = field(default_factory=dict)     # lead -> its listing agents' names


# Google Voice forwards texts and voicemails to the same Gmail (Voice settings: "Forward messages to email",
# "Get voicemail via email"). Voice has no API for software to send texts or place calls (and automated texts are
# off-limits here anyway), so the desk READS them: an agent's text or voicemail becomes their reply on the lead, a
# 📞 call on the calendar and a drafted text the operator can send from their phone.
_VOICE_TEXT = re.compile(r"@txt\.voice\.google\.com$", re.I)
_VOICE_MAIL = re.compile(r"^voice-noreply@google\.com$", re.I)
_PHONE10 = re.compile(r"\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})")
_VOICE_FOOTER = re.compile(r"(?im)^\s*(to respond to this text message|you received this|this email was sent|"
                           r"your account|help center|help forum|google llc|play message|listen to (the )?message|"
                           r"view this (message|voicemail)|reply to this email)")


def voice_kind(mail: Mail) -> str | None:
    """"voice_text" / "voice_mail" for a Google Voice notification, else None."""
    if _VOICE_TEXT.search(mail.from_email or ""):
        return "voice_text"
    if _VOICE_MAIL.search(mail.from_email or "") and "voicemail" in (mail.subject or "").lower():
        return "voice_mail"
    return None


def voice_phone(mail: Mail) -> str | None:
    for text in (mail.subject or "", mail.from_name or ""):
        m = _PHONE10.search(text)
        if m:
            return "".join(m.groups())
    return None


def strip_voice(text: str) -> str:
    """The agent's own words from a Voice notification: no footer, links or "Transcript:" label."""
    m = _VOICE_FOOTER.search(text or "")
    body = (text or "")[:m.start()] if m else (text or "")
    body = re.sub(r"https?://\S+|<[^>]+>", " ", body)
    body = re.sub(r"(?im)^\s*transcript\s*:\s*", "", body)
    return re.sub(r"[ \t]+", " ", body).strip()


def street_pattern(address: str | None) -> re.Pattern[str] | None:
    st = hc.street(address or "")
    m = re.match(r"\s*(\d+[A-Za-z]?)(?:-\d+)?\s+([A-Za-z][A-Za-z'.-]+)", st)
    if not m:
        return None
    word = m.group(2).rstrip(".")
    if word.lower() in {"n", "s", "e", "w", "north", "south", "east", "west", "old", "new", "st", "mt"}:
        rest = st[m.end():].split()
        if rest:
            word = rf"{re.escape(word)}\.?\s+{re.escape(rest[0].rstrip('.'))}"
            return re.compile(rf"\b{re.escape(m.group(1))}\s+{word}\b", re.I)
    return re.compile(rf"\b{re.escape(m.group(1))}\s+{re.escape(word)}\b", re.I)


def load_known(session: Session) -> Known:
    from engine.scripts import lead_facts
    from engine.vip_agents import vip_emails
    from engine.auto_negotiator import subject_key
    own = (credentials() or ("", ""))[0].lower()
    thread = {mid: lid for mid, lid in session.execute(
        select(Interaction.email_message_id, Interaction.lead_id).where(Interaction.email_message_id.is_not(None)))}
    agents: dict[str, list[int]] = {}
    for email, lid in session.execute(select(Contact.email, Contact.lead_id).where(
            Contact.contact_type == ContactType.LISTING_AGENT, Contact.email.is_not(None), Contact.lead_id.is_not(None))):
        agents.setdefault(email.strip().lower(), []).append(lid)
    touched = {lid: at for lid, at in session.execute(
        select(Interaction.lead_id, func.max(Interaction.occurred_at)).where(
            Interaction.outcome.in_(ao.TOUCH_OUTCOMES)).group_by(Interaction.lead_id))}
    streets: dict[int, re.Pattern[str]] = {}
    for lead in session.scalars(select(Lead).where(Lead.id.in_(list(touched)))) if touched else []:
        pat = street_pattern(lead_facts(lead)["address"])
        if pat is not None:
            streets[lead.id] = pat
    seen = set(session.scalars(select(InboundReply.message_id)))
    phones: dict[str, list[int]] = {}
    for phone, lid in session.execute(select(Contact.phone, Contact.lead_id).where(
            Contact.contact_type == ContactType.LISTING_AGENT, Contact.phone.is_not(None), Contact.lead_id.is_not(None))):
        digits = re.sub(r"\D", "", phone or "")[-10:]
        if len(digits) == 10:
            phones.setdefault(digits, []).append(lid)
    subjects: dict[str, list[int]] = {}
    exact_subjects: dict[str, list[int]] = {}
    for lid, note in session.execute(select(Interaction.lead_id, Interaction.notes).where(
            Interaction.outcome.in_(ao.TOUCH_OUTCOMES), Interaction.notes.is_not(None))):
        key = norm_subject(note)
        if key:
            subjects.setdefault(key, []).append(lid)
        if exact := subject_key(note):
            exact_subjects.setdefault(exact, []).append(lid)
    names: dict[int, list[str]] = {}
    if touched:
        for lid, nm in session.execute(select(Contact.lead_id, Contact.name).where(
                Contact.contact_type == ContactType.LISTING_AGENT, Contact.name.is_not(None),
                Contact.lead_id.in_(list(touched)))):
            names.setdefault(lid, []).append(nm)
    return Known(own=own, thread=thread, agents=agents, touched=touched, streets=streets, seen=seen, phones=phones,
                 subjects=subjects, exact_subjects=exact_subjects, names=names, vip=set(vip_emails(session)))


_SUBJ_PREFIX = re.compile(r"^\s*(?:(?:re|fwd?|fw)\s*:\s*)+", re.I)


def norm_subject(subject: str | None) -> str:
    """A subject with the Re: / Fwd: prefixes and an offer's " \u2014 $x / $y" tail stripped, lower case, one space between
    words ("" when too short to identify anything)."""
    t = _SUBJ_PREFIX.sub("", (subject or "").split(" \u2014 ")[0])
    t = " ".join(t.lower().split())
    return t if len(t) >= 8 else ""


def _name_words(name: str | None) -> list[str]:
    n = " ".join((name or "").replace('"', " ").split())
    if "," in n:                                         # "Moreen, Tonya" -> "Tonya Moreen"
        last, _, first = n.partition(",")
        n = f"{first.strip()} {last.strip()}"
    return [w.lower().strip(".'-") for w in re.findall(r"[A-Za-z][A-Za-z.'-]*", n)]


def name_matches(roster: str | None, display: str | None) -> bool:
    """The same person: both names have a first and a last name, the last names are equal and the first names are equal,
    a nickname of each other ("Kathleen" / "Kathy") or an initial. Never a different person with the same surname."""
    r, d = _name_words(roster), _name_words(display)
    if len(r) < 2 or len(d) < 2 or r[-1] != d[-1]:
        return False
    a, b = r[0], d[0]
    return a == b or (len(b) == 1 and a[0] == b) or (len(a) == 1 and b[0] == a) or _same_person(a, b)


def _usable_display(mail: Mail) -> str:
    name = (mail.from_name or "").strip()
    return "" if not name or hc.handle_like(name, mail.from_email) else name


def subject_candidates(known: Known, mail: Mail) -> list[int]:
    """Touched leads whose sent subject is the subject of this mail (the same thread of ours, headers lost)."""
    subj = norm_subject(mail.subject)
    if not subj:
        return []
    return [lid for lid in dict.fromkeys(known.subjects.get(subj, [])) if lid in known.touched]


def _match_subject_and_name(known: Known, mail: Mail) -> int | None:
    """A reply from an address we never wrote to (the agent's personal address, a teammate's) in no thread of ours: it matches
    only when its subject is one we sent AND the sender's display name, or the name they sign with, is the agent we wrote
    to. Always read with `match_method` subject_name: it waits for the operator, nothing answers it by itself."""
    cands = subject_candidates(known, mail)
    if not cands:
        return None
    display = _usable_display(mail)
    named = [lid for lid in cands if display and any(name_matches(n, display) for n in known.names.get(lid, []))]
    if not named and mail.signed:
        named = [lid for lid in cands if any(_name_words(n) and (_name_words(n)[0] == mail.signed.lower()
                                                                  or _same_person(_name_words(n)[0], mail.signed))
                                             for n in known.names.get(lid, []))]
    return max(named, key=lambda lid: known.touched[lid]) if named else None


def match(known: Known, mail: Mail) -> tuple[int | None, str | None]:
    """(lead_id, method) or (None, None). Body text is used only when the mail has already been downloaded."""
    for mid in [mail.in_reply_to, *reversed(mail.references)]:
        if mid and mid in known.thread:
            return known.thread[mid], "thread"
    kind = voice_kind(mail)
    if kind:
        leads = list(dict.fromkeys(known.phones.get(voice_phone(mail) or "", [])))
        touched = [lid for lid in leads if lid in known.touched]
        if touched:
            return max(touched, key=lambda lid: known.touched[lid]), kind
        return None, None                         # a text from someone who isn't an agent we contacted: never read
    leads = known.agents.get(mail.from_email, [])
    from engine.auto_negotiator import subject_key
    exact = [lid for lid in known.exact_subjects.get(subject_key(mail.subject), []) if lid in leads]
    if len(set(exact)) == 1:
        return exact[0], "thread"
    hay = mail.subject
    if leads:
        touched = [lid for lid in dict.fromkeys(leads) if lid in known.touched]
        named = [lid for lid in (touched or list(dict.fromkeys(leads)))
                 if lid in known.streets and known.streets[lid].search(hay)]
        if len(named) == 1:
            return named[0], "agent_email"
        return None, None                         # an agent we never wrote to: not a reply to us
    hits = [lid for lid, pat in known.streets.items() if pat.search(mail.subject)]
    if len(hits) == 1:
        return hits[0], "address"
    named = _match_subject_and_name(known, mail)
    if named is not None:
        return named, "subject_name"
    return None, None


def _firm_target(known: Known, fthread: dict[str, int], femails: dict[str, int], mail: Mail) -> int | None:
    """A reply from a research-firm prospect: matched by our pitch's Message-ID, else by a pitched address that is
    not one of our listing agents' threads (a listing agent answering a lead thread stays a lead reply)."""
    from engine import firm_outbox as fo
    if mail.message_id in known.seen or (known.own and mail.from_email == known.own) or mail.bounce:
        return None
    lead_id, method = match(known, mail)
    if method == "thread":
        return None
    tid = fo.match(fthread, {}, mail)
    if tid is not None:
        return tid
    if lead_id is not None:
        return None
    return fo.match({}, femails, mail)


def firm_bounced(session: Session, mail: Mail) -> int:
    """A pitch that bounced: the address is remembered (never written to again) and the target closed."""
    from db.models import FirmTarget
    n = 0
    for addr in mail.bounced_addresses or []:
        t = session.scalar(select(FirmTarget).where(FirmTarget.email == addr.lower()))
        if t is not None:
            ao.record_bounce(session, addr, sent=not mail.soft_bounce)
            t.stage, t.notes = "LOST", ((t.notes or "") + f"\nbounced {now_eastern():%Y-%m-%d}").strip()
            n += 1
    return n


def wanted(known: Known, mail: Mail) -> bool:
    """Header-only check: is this message worth downloading?"""
    if mail.message_id in known.seen or (known.own and mail.from_email == known.own):
        return False
    if mail.bounce:
        return True
    if match(known, mail)[0] is not None or mail.from_email in known.vip:
        return True
    # our own subject from an address we never wrote to: downloaded only when the display name is the agent we wrote to, or
    # says nothing (an address as a name: the signature then decides, `_match_subject_and_name`); another person's name is
    # never downloaded
    cands = subject_candidates(known, mail)
    if not cands or voice_kind(mail):
        return False
    display = _usable_display(mail)
    return not display or any(name_matches(n, display) for lid in cands for n in known.names.get(lid, []))


# -- processing -------------------------------------------------------------------------------------------------
def reply_subject(subject: str | None) -> str:
    s = (subject or "").strip()
    return s if re.match(r"(?i)^re\s*:", s) else f"Re: {s}" if s else "Re: your listing"


def _only_offer_questions(text: str) -> bool:
    """Every question in the reply is one Touch 2 answers: what's your offer, are you a buyer or an agent, do you want
    to see it, did you want to submit an offer."""
    from engine import reply_negotiator as rn
    answerable = [OFFER_QUESTION, *rn._COMPILED["ASKS_ROLE"], *rn._COMPILED["ASKS_SHOWING"], *rn._COMPILED["BACKUP"],
                  re.compile(r"(submit|send|make|put in) (an |your |a )?offer", re.I)]
    qs = [q for q in re.findall(r"[^.!?\n]*\?", text or "") if q.strip(" ?")]
    return all(any(p.search(q) for p in answerable) for q in qs)


def asked_to_check_back(session: Session, lead_id: int, exclude_id: int | None = None) -> bool:
    """Our latest answer on the lead asked "mind if I check back in about N days?" (too far apart / not now)."""
    q = select(InboundReply).where(InboundReply.lead_id == lead_id, InboundReply.status.in_(("auto_sent", "approved")))
    if exclude_id is not None:
        q = q.where(InboundReply.id != exclude_id)
    last = session.scalar(q.order_by(InboundReply.resolved_at.desc(), InboundReply.id.desc()).limit(1))
    if last is None:
        return False
    text = " ".join(str(x or "") for x in (last.headline, (last.analysis_json or {}).get("reply_text"))).lower()
    return "check back" in text


def asked_facts_before(session: Session, lead_id: int, exclude_id: int | None = None) -> bool:
    """We already sent this lead's fact question (beds / baths / sqft, the rent roll, unit sales + HOA). Asking it again
    after the agent answered it reads as a bot (2026-11-05: Olga answered "good condition, the website is correct" and
    got the same question back)."""
    q = select(InboundReply.analysis_json).where(InboundReply.lead_id == lead_id,
                                                 InboundReply.status.in_(("auto_sent", "approved")))
    if exclude_id is not None:
        q = q.where(InboundReply.id != exclude_id)
    return any((a or {}).get("kind") == "fact_check" for a in session.scalars(q))


def asked_net_before(session: Session, lead_id: int) -> bool:
    """We already sent this lead's ask-first note ("what would the seller need to net?")."""
    rows = session.scalars(select(Interaction.debrief_json).where(Interaction.lead_id == lead_id,
                                                                 Interaction.debrief_json.is_not(None)))
    return any(((d or {}).get("packet") or {}).get("kind") == "ask_first" for d in rows)


def _ask_first_sends(session: Session, lead_id: int) -> int:
    rows = session.scalars(select(Interaction.debrief_json).where(Interaction.lead_id == lead_id,
                                                                 Interaction.debrief_json.is_not(None)))
    return sum(1 for d in rows if ((d or {}).get("packet") or {}).get("kind") == "ask_first")


def earlier_counter(session: Session, lead_id: int, exclude_id: int | None = None) -> float | None:
    """The newest number an agent already gave us on this lead, if any."""
    q = select(InboundReply.counter_amount).where(InboundReply.lead_id == lead_id,
                                                  InboundReply.counter_amount.is_not(None))
    if exclude_id is not None:
        q = q.where(InboundReply.id != exclude_id)
    return session.scalar(q.order_by(InboundReply.id.desc()).limit(1))


def auto_touch2_block(session: Session, lead: Lead, analysis: Any, method: str | None, text: str) -> str | None:
    """None when Touch 2 may go out by itself; otherwise the plain reason it waits for the operator."""
    from engine import preflight
    from engine.fast_track import is_listed_foreclosure, listed_foreclosure
    if not _cfg().get("auto_send_touch2", True):
        return "auto-send of the offer is off in settings"
    from engine import deal_locks as _dl
    dead = _dl.dead_reason(session, lead.id)
    if dead:
        return dead                                # a hard pass / dead lead: nothing goes out (2026-11-17)
    if (method or "").startswith("voice"):
        return ("they texted you" if method == "voice_text" else "they left you a voicemail") + \
            ": call them back, or text back from your phone (the drafted text is on the lead)"
    if method == "subject_name":
        return "from an address we never wrote to (matched by our subject and the agent's name): confirm it's them"
    if method not in ("thread", "agent_email", "vip_pocket"):
        return "matched by the street name only: confirm it's about this listing"
    intents = set(analysis.parsed.intents)
    if analysis.parsed.counter_amount:
        return "they named a number: your call"
    before = earlier_counter(session, lead.id)
    if before:
        # Asking "what would the seller need to net?" (or opening at our price) after they told us reads as a bot.
        return f"they already gave a number on this house ({hc.money(before)}): your call"
    sent_offer = float(lead.offer_amount or 0)
    if sent_offer:
        # Touch 2 is the FIRST written offer. 2026-11-09, 63 Fixture Ave: three offers had gone out and the agent's
        # concern about a viewing was answered by the desk re-sending its opening e-mail word for word.
        return f"an offer is already out on this house ({hc.money(sent_offer)}): their answer needs a look"
    fact = getattr(analysis, "kind", "") == "fact_check"
    if not ({"AVAILABLE", "BACKUP"} & intents) or (analysis.verdict != "GREEN" and not fact):
        return "not a plain 'still available'"
    extra = intents - AUTO_OK_INTENTS
    if extra:
        return "they also mentioned " + ", ".join(sorted(x.lower().replace("_", " ") for x in extra))
    if "?" in (text or "") and not _only_offer_questions(text):
        # (the negotiator drops QUESTION when another intent is present, so read the text itself)
        return "they asked a question that needs your answer"
    agent = ao.agent_contact(lead)
    if agent is None:
        return "no listing-agent contact on the lead"
    if fact:
        # A no-price question (the unit's size and HOA, the rent roll, beds / baths / sqft on a mismatched parcel):
        # it answers what they asked and asks for the one fact the price needs. No number, no LOI.
        if asked_facts_before(session, lead.id):
            return "we already asked for these facts: their answer needs a look"
        if not _cfg().get("auto_send_fact_check", True):
            return "pre-flight: " + analysis.headline.split(": ", 1)[-1]
        if agent.dnc_status == "dnc":
            return "this agent asked to stop"
        ok, why = ao.smtp_ready()
        return None if ok else why
    try:
        packet = ao.build_packet(lead, agent=agent, generate_loi=False, session=session)
    except ValueError as exc:
        return f"no offer path ({exc})"
    if packet.kind == "ask_first":
        # No price (engine/offer_math.py ask-first tier): "what would the seller need to net?" Nothing in it can be
        # wrong or a lowball, so it answers "still available" by itself like a fact check.
        if not _cfg().get("auto_send_ask_first", True):
            return "ask-first answers wait for you (settings)"
        if asked_net_before(session, lead.id):
            # 2026-11-05: Tracy answered "please submit an offer in writing" and got the same "what would the seller
            # need to net?" back. Asked once; the next answer is a number or the one fact the number needs: the packet
            # then asks for the missing facts (Rule 2, 2026-11-16), which may go once by itself.
            if not ({"facts_followup", "ballpark"} & set(packet.reasons or [])) or _ask_first_sends(session, lead.id) >= 2 \
                    or asked_facts_before(session, lead.id):
                return "we already asked what the seller needs: they want a written number (your call)"
        if agent.dnc_status == "dnc":
            return "this agent asked to stop"
        if is_listed_foreclosure(lead.property):
            return "listed foreclosure: your call"
        ok, why = ao.smtp_ready()
        return None if ok else why
    if packet.kind != "offer" or not packet.anchor:
        return "no price yet: ask who lives there first (FRFPA)"
    if packet.warnings:
        return "; ".join(packet.warnings)
    pf = preflight.check(lead)
    if pf.status == "HOLD":
        return "pre-flight HOLD: " + "; ".join(pf.issues[:2])
    blockers = [i for i in pf.issues if PRICE_BLOCKERS.search(i)]
    if blockers:
        return "pre-flight: " + blockers[0]
    if is_listed_foreclosure(lead.property):
        track = listed_foreclosure(session, lead).track
        if track not in ("CASH_OFFER",):
            return f"listed foreclosure on the {str(track).replace('_', ' ').lower()} track"
    ok, why = ao.smtp_ready()
    if not ok:
        return why
    return None


def parked_reason(session: Session, lead: Lead, row: InboundReply, an: Any) -> str | None:
    """A plain no after our ceiling / best and final already went out in writing: nothing new to say, so the thread
    is parked with no reply (2026-11-14: "Not interested" on 27 Demo Ave got the same $515,000 ceiling e-mail and
    PDF it had received two days earlier)."""
    intents = set(an.parsed.intents)
    if getattr(an, "kind", "") == "counter_inquiry":
        return None              # 3.3c: the one counter-inquiry after a no to our written offer is drafted, not parked
    if "REJECT" not in intents or an.parsed.counter_amount or {"UNDER_CONTRACT", "BACKUP", "COUNTER", "ACCEPT",
                                                                 "POF_REQUEST", "QUESTION"} & intents:
        return None
    price = float(row.price or 0)
    sent = [float(lead.offer_amount or 0)]
    sent += [float(x or 0) for x in session.scalars(select(InboundReply.price).where(
        InboundReply.lead_id == lead.id, InboundReply.id != row.id,
        InboundReply.status.in_(("auto_sent", "approved"))))]
    top = max(sent)
    if top and (not price or price <= top):
        return (f"parked: a no after our written offer of {hc.money(top)}; nothing new to send, so no reply "
                "(a counter or a change on their side reopens it)")
    return None


def _analysis_json(an: Any) -> dict[str, Any]:
    d = an.to_json()
    d.pop("parsed", None)
    return {k: d.get(k) for k in ("verdict", "headline", "numbers", "reply_subject", "reply_text", "sms_text", "actions",
                                  "followup_at", "warnings", "style", "stage_to", "kind")}


def reply_price(an: Any) -> float | None:
    """The number our answer carries (and its LOI): their price when we accept, else our counter / hold / opening."""
    n = an.numbers if hasattr(an, "numbers") else (an or {}).get("numbers") or {}
    verdict = an.verdict if hasattr(an, "verdict") else (an or {}).get("verdict")
    if verdict == "GREEN" and n.get("counter"):
        return float(n["counter"])
    if n.get("our_counter"):
        return float(n["our_counter"])
    return None


def _drop_email(session: Session, contact: Contact, why: str, *, counted: bool = True) -> None:
    """A bounced address comes off the agent's card (kept in the notes); their phone stays."""
    bad, stamp = contact.email, now_eastern().strftime("%Y-%m-%d")
    contact.notes = " | ".join(x for x in (contact.notes, f"{stamp}: e-mail {bad} bounced ({why})") if x)
    ao.record_bounce(session, bad or "", sent=counted)   # never sent to again, whichever card still carries it
    session.flush()
    try:
        with session.begin_nested():
            contact.email = None
            session.flush()
    except IntegrityError:
        contact.confidence_score = 0           # an identical row without the e-mail exists: retire this one
        session.flush()


def analysis_text(method: str | None, text: str) -> str:
    """What the reader analyzes: a VIP's new pocket listing reads as "still available" on that house (Touch 2: the
    desk's firm number, or the no-price net question), never as a reply about the thread's first house."""
    from engine.vip_agents import POCKET_TEXT
    return POCKET_TEXT if method == "vip_pocket" else text


_NOT_A_PERSON = re.compile(r"\b(realty|realtors?|real estate|team|group|office|properties|homes|inc|llc|associates|"
                           r"brokerage|re/?max|info|admin|support|no-?reply|notifications?|mailer|sales)\b", re.I)


_NET_WORDS = re.compile(r"(?i)nets the seller more|no buyer[- ]agent commission|unrepresented|inspection (?:or repair )?"
                        r"credits|no mortgage or appraisal|appraisal contingency")


def _says_net_to_seller(body: str) -> bool:
    """3.2 (operator 2026-11-18): the body already makes the net-to-seller point (unrepresented buyer, no credits, no
    mortgage / appraisal contingency), so the footer line isn't added a second time."""
    return bool(_NET_WORDS.search(body or ""))


_SIGNED_AS = re.compile(r"(?im)^\s*(?:thanks?(?: you)?|thank you|best|regards|best regards|kind regards|warm regards|"
                        r"sincerely|cheers|ty)[,.!]*\s*[\n ]\s*-?\s*([A-Z][a-z]{1,15})\s*$")


def signed_name(text: str | None) -> str:
    """The first name an agent signs with under the sign-off ("Thanks,\nKathy" / "Best, Kathy"), or ''. A bare first
    name (Mail.signed, already found) is returned as it is."""
    t = (text or "").strip()
    if re.fullmatch(r"[A-Z][a-z]{1,15}", t):
        return t
    m = _SIGNED_AS.search(t)
    return m.group(1) if m else ""


def quoted_cut(text: str) -> str:
    """Everything above the quoted thread (the sign-off and signature kept, unlike strip_quoted)."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if any(p.search(line) for p in _QUOTE_START[:5]) or _INLINE_QUOTE.search(line):
            break
        out.append(line)
    return "\n".join(out)


def _same_person(roster: str, signed: str) -> bool:
    """"Kathleen" signs "Kathy", "Robert" signs "Bob": a nickname of the same first name (shared first letters, or a
    common pair), never a different person ("Tonya" for "Vincent")."""
    a, b = roster.lower(), signed.lower()
    pairs = {("robert", "bob"), ("william", "bill"), ("richard", "dick"), ("margaret", "peggy"), ("elizabeth", "betsy"),
             ("elizabeth", "liz"), ("elizabeth", "beth"), ("james", "jim"), ("joseph", "joe"), ("katherine", "kathy"),
             ("kathleen", "kathy"), ("catherine", "cathy"), ("patricia", "pat"), ("jennifer", "jen")}
    return (a, b) in pairs or (b, a) in pairs or (len(b) >= 3 and a[:3] == b[:3])


def writer_contact(lead: Lead, from_email: str | None, from_name: str | None,
                   card: Contact | None = None, text: str | None = None) -> Contact | None:
    """Who the answer greets: the person who wrote. Their own contact on the lead when we have it; else, for a teammate
    writing from an address we don't have (2026-11-10: Tonya answered for Vincent on 26 Demo Road and the reply
    opened "Hi Vincent"), an unsaved copy of the card's agent carrying the sender's display name; else the card's agent.
    The copy is never added to the session: the reply row and the follow-ups stay on the card's agent."""
    addr = (from_email or "").strip().lower()
    known = next((c for c in lead.contacts if c.email and c.email.strip().lower() == addr), None) if addr else None
    signed = signed_name(text)
    if hc.handle_like(from_name, from_email):
        from_name = ""                     # 2.2: "Patexamplerealtor" is her address, not her name (stored: Pat)
    if signed and hc.handle_like(signed, from_email):
        signed = ""
    if known is not None:
        # 3.4a (2026-11-18, Kathy vs the roster's Kathleen): the name they sign with wins, then their display name
        prefer = signed or (hc.first_name(from_name) if from_name and len((from_name or "").split()) <= 4 else "")
        if prefer and prefer.isalpha() and known.name and hc.first_name(known.name).lower() != prefer.lower() and \
                _same_person(hc.first_name(known.name), prefer):
            rest = " ".join(known.name.split()[1:])
            return Contact(lead_id=known.lead_id, contact_type=known.contact_type, name=f"{prefer.title()} {rest}".strip(),
                           email=known.email, company=known.company)
        return known
    card = card or ao.agent_contact(lead)
    name = " ".join((from_name or "").replace('"', " ").split())
    if "," in name:                                       # "Moreen, Tonya" -> "Tonya Moreen"
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}".strip()
    words = name.split()
    if card is None or not addr or not 2 <= len(words) <= 4 or _NOT_A_PERSON.search(name) \
            or not all(re.fullmatch(r"[A-Za-z][A-Za-z.'-]*", w) for w in words):
        return card
    if name.isupper() or name.islower():
        name = name.title()
    if card.name and hc.first_name(card.name).lower() == hc.first_name(name).lower():
        return card
    if signed and _same_person(hc.first_name(name), signed):
        name = f"{signed} " + " ".join(name.split()[1:])
    return Contact(lead_id=card.lead_id, contact_type=card.contact_type, name=name, email=addr, company=card.company)


def _charge_pool_mailbox(session: Session, mail: Mail, now: datetime | None) -> None:
    """Tell the sender pool which mailbox a delivery failure belongs to (engine/sender_pool.py): a hard bounce counts toward
    that mailbox's rate, a Gmail block code trips it, a soft failure counts nothing. By the sent Message-ID in the notice,
    else (no id in it) by the address the last mailbox wrote to. A no-op with one mailbox; never breaks the inbox check."""
    try:
        from engine import sender_pool
        if not sender_pool.pool_active():
            return
        # a mailbox is tripped only by Google's OWN block wording (the same test as the account-wide pause in `handle`): a
        # recipient's "5.7.1 ... spam / reputation" filter is that recipient's policy, not the mailbox's reputation
        code = mail.block_code if mail.block_strong else None
        keys = list(mail.bounced_ids) or ([*mail.bounced_addresses, *mail.delayed_addresses] if code
                                          else list(mail.bounced_addresses))
        hard = not mail.soft_bounce and not mail.delayed_addresses          # a delay notice is never a hard bounce
        for key in dict.fromkeys(keys):
            sender_pool.record_bounce(session, key, hard=hard, block_code=code, now=now)
    except Exception as exc:                    # noqa: BLE001 - the bounce is already handled; the pool is telemetry
        log.warning("sender pool: could not record a bounce: %s", type(exc).__name__)


def handle(session: Session, mail: Mail, known: Known, now: datetime | None = None) -> InboundReply | None:
    """Store one matched message and act on it. Raises IntegrityError when another process got it first."""
    from engine import reply_negotiator as rn
    when = mail.received_at or now_eastern(now)
    if mail.bounce:
        if mail.delayed_addresses:
            from engine import cold_guard
            cold_guard.record_delayed(session, mail.delayed_addresses, now)
        if mail.block_code and mail.block_strong:
            from engine import cold_guard
            # spam / rate block: cold mail stops 7 days. The pause is set from the code itself: note_error("bounce 5.7.1")
            # could not recognise a plain 5.7.1 (it needs the spam words that sit next to it in the notice's own text)
            cold_guard.pause(session, float(cold_guard.cfg().get("block_pause_days", 7)), f"Gmail {mail.block_code}", now)
        leads = {known.thread[m] for m in mail.bounced_ids if m in known.thread}
        q = select(Contact).where(Contact.contact_type == ContactType.LISTING_AGENT, Contact.email.is_not(None))
        hit = [c for c in session.scalars(q.where(func.lower(Contact.email).in_(mail.bounced_addresses)))] \
            if mail.bounced_addresses else []
        if not hit and leads:
            hit = [c for c in session.scalars(q.where(Contact.lead_id.in_(leads)))]
        firm_bounced(session, mail)
        for addr in mail.bounced_addresses:
            # a recipient-side refusal (Mimecast 5.7.0 "Envelope blocked - User Block", 5.1.1, 5.1.10, 5.4.1) marks that
            # address undeliverable even when no card or target carries it any more (an alternate address, a partner's
            # mailbox): the desk never writes to it again. Recorded once (record_bounce is idempotent per address); a
            # recipient's refusal is never a Gmail block (`mail.block_strong`), so it pauses nothing by itself
            if addr != known.own:
                ao.record_bounce(session, addr, sent=not mail.soft_bounce)
        _charge_pool_mailbox(session, mail, now)
        if not hit:
            return None
        row = InboundReply(message_id=mail.message_id, lead_id=hit[0].lead_id, contact_id=hit[0].id,
                           from_email=mail.from_email, subject=mail.subject[:300], received_at=when, status="bounce",
                           note=f"delivery failed to {', '.join(sorted({c.email for c in hit}))}: the address is off "
                                "the card; call the agent or find a new e-mail")
        session.add(row)
        session.flush()
        for c in hit:
            # (counted once: when the bounce names its own address, that address was counted above; a card address that
            # was only found through the thread is still kept off every list but isn't a second bounce)
            _drop_email(session, c, f"bounce {when:%Y-%m-%d}",
                        counted=not mail.soft_bounce and (not mail.bounced_addresses
                                                          or (c.email or "").strip().lower() in mail.bounced_addresses))
            lead = session.get(Lead, c.lead_id) if c.lead_id else None
            if lead is not None and c.phone and c.dnc_status != "dnc":
                from engine import reply_negotiator as rn
                lead.next_followup_at = rn._call_slot(now)      # their e-mail is dead: the call lands on the calendar
        session.flush()
        return row
    lead_id, method = match(known, mail)
    pocket_only = lead_id is None and mail.from_email in known.vip
    if pocket_only:
        # This establishes an agent context for extracting a new property, not an old reply target.
        lead_id = next(iter(known.agents.get(mail.from_email, ())), None)
    if lead_id is None:
        return None
    lead = session.get(Lead, lead_id)
    if lead is None:
        return None
    agent = next((c for c in lead.contacts if c.email and c.email.strip().lower() == mail.from_email), None) \
        or ao.agent_contact(lead)
    voice = (method or "").startswith("voice")
    if voice:
        # The Voice relay address would turn an e-mail into a text from the operator's number: never store it.
        mail = replace(mail, text=strip_voice(mail.text))
    if not voice and mail.from_email:
        # A VIP pocket-listing agent naming a house we don't have: that house becomes the lead, priced now
        # (engine/vip_agents.py), and her e-mail is answered as a "still available" on it.
        from engine import vip_agents as vip
        if mail.from_email in vip.vip_emails(session):
            try:
                pocket = vip.open_pocket_lead(session, text=mail.text, from_email=mail.from_email,
                                              from_name=mail.from_name, message_id=mail.message_id,
                                              current_lead=lead, agent=agent)
            except Exception as exc:                # noqa: BLE001 - the e-mail is still read on its own thread
                log.warning("VIP pocket listing failed: %s", type(exc).__name__)
                pocket = None
            if pocket is not None and pocket.id != lead.id:
                lead, method = pocket, "vip_pocket"
                agent = next((c for c in lead.contacts if c.email and c.email.strip().lower() == mail.from_email),
                             None) or ao.agent_contact(lead)
    if pocket_only and method != "vip_pocket":
        return None
    row = InboundReply(message_id=mail.message_id, lead_id=lead.id, contact_id=agent.id if agent else None,
                       from_email=None if voice else mail.from_email, from_name=mail.from_name[:160],
                       subject=mail.subject[:300], received_at=when, in_reply_to=mail.in_reply_to,
                       references_json=mail.references[-20:], body_text=mail.text, match_method=method)
    session.add(row)
    session.flush()                            # the unique Message-ID claims this mail before anything else is written
    if mail.auto_reply:
        row.status, row.note, row.resolved_at = "auto_reply", "out-of-office / automatic reply: nothing to do", when
        return row
    clear_wait(session, lead.id)                   # they wrote again: any "I'll get back to you on Monday" is answered
    if not voice and rn.is_ack(mail.text):
        # "Sounds good! Thank you!" after a no-price note: nothing to answer, no call (2026-11-04: it became a 📞 call
        # event and "waiting on you"). After a priced offer it may be an acceptance, so it is read like any reply.
        last = session.scalar(select(Interaction).where(Interaction.lead_id == lead.id,
                                                        Interaction.outcome.in_(ao.TOUCH_OUTCOMES))
                              .order_by(Interaction.occurred_at.desc()).limit(1))
        if (last is not None and last.outcome != ao.SENT_OUTCOME) or rn.is_keep_in_mind(mail.text):
            row.status, row.resolved_at, row.verdict = "dismissed", when, "INFO"
            row.headline = "THANKS / ACKNOWLEDGED: nothing to answer"
            row.note = "a thank-you after a no-price note: nothing to answer, no call"
            return row
    if not voice and rn.is_checkin_ok(mail.text) and asked_to_check_back(session, lead.id, row.id):
        # "Sure, you can absolutely" to our "mind if I check back in about 30 days?" (2026-11-04: read as "still
        # available", it got a second "what would the seller need to net?" right after the agent named a number).
        row.status, row.resolved_at, row.verdict = "dismissed", when, "INFO"
        row.headline = "OK TO CHECK BACK: nothing to answer (the check-in date stands)"
        row.note = "they agreed to our check-in: nothing to answer, no call; the follow-up already set stays"
        return row
    an = rn.analyze(session, lead, analysis_text(method, mail.text), now=now,
                    agent=writer_contact(lead, mail.from_email, mail.from_name, card=agent, text=mail.signed or mail.text))
    inter = rn.record(session, lead, an, mail.text, now=now)
    if voice:
        inter.channel = "sms_in" if method == "voice_text" else "voicemail"     # not an e-mail thread to answer in
    else:
        inter.email_message_id = mail.message_id
    row.interaction_id = inter.id
    row.verdict, row.headline = an.verdict, an.headline[:200]
    row.intents_json = sorted(an.parsed.intents)
    row.counter_amount = an.parsed.counter_amount
    row.analysis_json = _analysis_json(an)
    if not voice and mail.from_email and mail.from_email not in {(c.email or "").strip().lower() for c in lead.contacts}:
        # the agent wrote from an address that isn't on the card (a personal one, a teammate's): our answer goes to the
        # address that wrote, and the card's e-mail is never changed by itself (2026-11-19)
        row.analysis_json = {**row.analysis_json, "reply_to_address": mail.from_email, "cross_address": True}
    row.price = reply_price(an)
    if "HARD_PASS" in an.parsed.intents:
        # 2026-11-17 (27 Demo Ave: "Not interested ... wish you the best in your home search" got the ceiling e-mail
        # and PDF again): no reply, ever; rn.record marked the lead DEAD and human-only. Anything else still waiting on
        # the lead is closed too, so no queued Touch 2 or draft goes out behind it.
        row.status, row.resolved_at = "dismissed", when
        row.note = "hard_pass: the agent closed the door in writing; no reply, the lead is dead and human-only"
        session.flush()
        close_open_replies(session, lead.id, "hard_pass: the agent closed the door in writing")
        session.flush()
        return row
    if "ACK_WAIT" in an.parsed.intents:
        # ack_wait_quietly (2026-11-15, Joy at 31 Fixture Pl: "I'll send you a response on Monday" had drafted an answer
        # asking for a number): no e-mail, on any deal; the promised day is kept and the follow-up is the next business
        # morning after it (rn.record set it on the lead); the ✅ calendar event lists it then if nothing came
        row.status, row.resolved_at = "dismissed", when
        if "COURTESY_CLOSE" in an.parsed.intents:
            # 3.5 (2026-11-18): "Please check back" / "keep in touch" / "best of luck with your search": nothing to
            # answer, no [njw-hold]; the check-in (12 days after a contract / backup talk, else 21) is on the lead
            row.note = (f"courtesy_close: no e-mail; check back {an.followup_at:%a %b %-d}")[:500]
        else:
            row.note = (f"ack_wait_quietly: {an.headline.split(': ', 1)[-1]}; follow up "
                        f"{an.followup_at:%a %b %-d %-I:%M %p} if nothing arrives")[:500]
            remember_wait(session, lead, row, an)
        session.flush()
        return row
    if "OPT_OUT" in an.parsed.intents:
        row.status, row.resolved_at = "opted_out", when
        row.note = "they asked to stop: no more e-mails or calls to this agent (internal stop list)"
        return row
    from engine import deal_locks as dl
    if "NO_ASSIGNMENT" in an.parsed.intents:
        dl.mark_no_assignment(session, lead.id)        # also human-only from here
    dead = dl.dead_reason(session, lead.id)
    if dead:
        # 2026-11-17: an earlier reply on this lead was a hard pass (stored before the rule, or with one of our e-mails
        # after it), or the lead is dead: nothing goes out by itself; the operator sees it ([njw-hold]) and answers by
        # hand if the door really reopened
        if dead.startswith("hard_pass") and str(lead.status_stage or "") != "DEAD":
            dl.mark_dead(session, lead, "hard_pass", now=when.replace(tzinfo=None) if when else None)
        row.status = "needs_approval"
        row.note = f"{dead} (nothing goes out by itself; answer by hand if the door really reopened)"[:500]
        session.flush()
        return row
    parked = parked_reason(session, lead, row, an)
    if dl.locked(session, lead_id=lead.id, email=mail.from_email) or \
            (row.analysis_json.get("cross_address") and any(dl.locked(session, email=e) for e in dl.lead_emails(session, lead.id))):
        # (a lock on the agent's card address holds the same deal when they answer from another one)
        # human-only deal (operator 2026-11-14): nothing goes out by itself; the operator gets a [njw-hold] e-mail
        row.status = "needs_approval"
        row.note = ("human-only deal: nothing goes out until you say YES" +
                    (f" (the desk would have sent nothing: {parked})" if parked else ""))[:500]
        session.flush()
        return row
    if parked:
        row.status, row.resolved_at, row.note = "dismissed", when, parked[:500]
        session.flush()
        return row
    if dl.warm(session, lead.id):
        # a live negotiation (an offer on record): the draft waits for the operator, never sent by itself (Rule A)
        row.status = "needs_approval"
        row.note = "live negotiation (offer on record): the draft waits for your YES; nothing goes out by itself"
        session.flush()
        return row
    block = auto_touch2_block(session, lead, an, method, analysis_text(method, mail.text))
    if block is None:
        lo, hi = (_cfg().get("touch2_delay_minutes") or [4, 11])[:2]
        row.status = "auto_queued"
        row.send_after = max(when, now_eastern(now)) + timedelta(minutes=random.uniform(float(lo), float(hi)))
        row.note = ("still available, but the price needs one fact first: a no-price answer asking for it goes out by "
                    "itself in their thread" if getattr(an, "kind", "") == "fact_check" else
                    "still available: the offer goes out by itself in their thread")
    else:
        row.status, row.note = "needs_approval", block
    session.flush()
    return row


# -- state --------------------------------------------------------------------------------------------------------
def _state(session: Session) -> dict[str, Any]:
    row = session.get(SwarmState, STATE_KEY)
    return dict(row.value_json or {}) if row else {}


def _save_state(session: Session, **values: Any) -> None:
    row = session.get(SwarmState, STATE_KEY)
    if row is None:
        row = SwarmState(key=STATE_KEY, value_json={})
        session.add(row)
    row.value_json = {**(row.value_json or {}), **values}
    session.flush()


_poll_lock = threading.Lock()


def poll_gmail_replies(*, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """One inbox check: new messages -> matched replies -> negotiator -> queue / Action Needed; then due auto-sends.

    The network part (IMAP) runs with no database transaction open; each message is then its own transaction."""
    ok, why = configured()
    if not ok:
        return {"ok": False, "error": why}
    user, pw = credentials() or ("", "")
    with _poll_lock:
        with session_scope() as s:
            refresh_open_replies(s, now)
            known, state = load_known(s), _state(s)
            from engine import firm_outbox as fo
            fthread, femails = fo.known(s)
        since = now_eastern(now).date() - timedelta(days=int(_cfg().get("lookback_days", 14)))
        mails: list[Mail] = []
        takedowns: list[tuple[Mail, str]] = []
        with Mailbox(user, pw) as mb:
            same = state.get("account") == user.lower() and state.get("uidvalidity") == mb.uidvalidity
            last = int(state.get("last_uid") or 0) if same else 0
            uids = mb.search(last, since)
            for uid, raw in sorted(mb.headers(uids).items()):
                head = parse_headers(raw, uid, mb.uidvalidity)
                # A Daniel's Law nondisclosure request may come from anyone (engine/daniels_law.py): its body is read
                # even when the sender is unknown; everything else unmatched is never downloaded.
                takedown = (not head.bounce and not head.subject.startswith("[njw-")
                            and dl.candidate(head.subject, head.from_email))
                keep = wanted(known, head) or bool(_firm_target(known, fthread, femails, head))
                if not (takedown or keep):
                    continue
                whole = mb.message(uid)
                if takedown:
                    text = dl.full_text(whole)
                    if dl.confirmed(head.subject, text):
                        takedowns.append((head, text))
                if keep:
                    mails.append(parse_message(whole, uid, mb.uidvalidity))
            uidvalidity = mb.uidvalidity
        counts = {"checked": len(uids), "matched": 0, "auto_queued": 0, "needs_approval": 0, "opted_out": 0,
                  "bounce": 0, "auto_reply": 0}
        failed: list[int] = []
        own_phone = str((hc.operator() or {}).get("phone") or "")
        for head, text in takedowns:
            try:
                with session_scope() as s:
                    if dl.handle(s, message_id=head.message_id, from_email=head.from_email, subject=head.subject,
                                 text=text, received=head.received_at, operator_phones=[own_phone]) is not None:
                        counts["daniels_law"] = counts.get("daniels_law", 0) + 1
            except Exception:                             # noqa: BLE001 - retried on the next check
                log.exception("gmail autopilot: Daniel's Law request uid %s", head.uid)
                failed.append(head.uid)
        for mail in mails:
            tid = None if mail.bounce else _firm_target(known, fthread, femails, mail)
            if tid is not None:
                # A B2B prospect of the research firm (engine/firm_outbox.py): stored there, never a lead reply.
                try:
                    with session_scope() as s:
                        if fo.handle_reply(s, mail, tid, now) is not None:
                            counts["firm_replies"] = counts.get("firm_replies", 0) + 1
                except IntegrityError:
                    pass
                except Exception:                         # noqa: BLE001
                    log.exception("gmail autopilot: firm reply uid %s", mail.uid)
                    failed.append(mail.uid)
                continue
            try:
                with session_scope() as s:
                    row = handle(s, mail, known, now)
                    if row is not None:
                        counts["matched"] += 1
                        counts[row.status] = counts.get(row.status, 0) + 1
            except IntegrityError:
                continue                                  # another process stored this Message-ID first
            except Exception:                             # noqa: BLE001 - one odd e-mail must not stop the rest
                log.exception("gmail autopilot: could not process message uid %s", mail.uid)
                failed.append(mail.uid)
        top = max(uids) if uids else last
        with session_scope() as s:
            _save_state(s, account=user.lower(), uidvalidity=uidvalidity,
                        last_uid=(min(failed) - 1) if failed else top, last_poll=now_eastern(now).isoformat())
    counts["sent"] = send_due(now=now, smtp_factory=smtp_factory)
    return {"ok": True, **counts, "failed": len(failed)}


# -- sending ------------------------------------------------------------------------------------------------------
def _base_packet(session: Session, lead: Lead, agent: Contact | None) -> ao.AgentPacket:
    try:
        return ao.build_packet(lead, agent=agent, generate_loi=False, session=session)
    except ValueError:
        return ao.build_opener(lead, agent)


def send_due(*, now: datetime | None = None, smtp_factory: Any = None) -> int:
    """Send the queued Touch 2 offers whose human-paced delay is over (inside send_hours)."""
    stale = now_eastern(now) - timedelta(minutes=15)
    with session_scope() as s:
        for row in s.scalars(select(InboundReply).where(InboundReply.status == "sending")):
            if (row.resolved_at or row.created_at or stale) <= stale:
                row.status = "needs_approval"
                row.note = "the automatic send may not have gone out: check Gmail's Sent folder before approving"
        ids = list(s.scalars(select(InboundReply.id).where(InboundReply.status == "auto_queued",
                                                           InboundReply.send_after <= now_eastern(now))))
    if not ids or not in_send_hours(now):
        return 0
    return send_queued(ids, now=now, smtp_factory=smtp_factory)[0]


def send_queued(ids: list[int], *, now: datetime | None = None, smtp_factory: Any = None) -> tuple[int, str | None]:
    """Send these queued offers one after another, a few seconds apart (`reply_pace_seconds`: Gmail drops the line
    on a burst of sign-ins). A failure every e-mail would share (sign-in, network, Gmail hanging up three times in a
    row) stops the rest; they stay queued for the next check. Returns (sent, the stopping sentence or None)."""
    lo, hi = (float(x) for x in _cfg().get("reply_pace_seconds", [8, 20]))
    sent, error = 0, None
    if ids:
        log.info("%d answer(s) to agents to send, %.0f-%.0f seconds apart", len(ids), lo, hi)
    for rid in ids:
        if sent:
            wait = random.uniform(lo, hi)
            log.info("next one in %.0f s", wait)
            _sleep(wait)
        try:
            ok = _send_auto(rid, now=now, smtp_factory=smtp_factory)
            sent += int(ok)
            if ok:
                log.info("sent %d of %d", sent, len(ids))
        except GmailSendError as exc:                     # fatal: the next one would fail the same way
            error = str(exc)
            log.warning("gmail autopilot: stopped sending offers: %s", exc)
            break
        except Exception:                                 # noqa: BLE001
            log.exception("gmail autopilot: auto Touch 2 failed for reply %s", rid)
    return sent, error


_sleep = __import__("time").sleep          # tests swap it out (no real waits)


def _send_auto(rid: int, *, now: datetime | None, smtp_factory: Any) -> bool:
    from engine import reply_negotiator as rn
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        if row is None or row.status != "auto_queued":
            return False
        lead = s.get(Lead, row.lead_id) if row.lead_id else None
        if lead is None:
            row.status, row.note = "needs_approval", "the lead is gone"
            return False
        from engine import deal_locks as dl
        dead = dl.dead_reason(s, lead.id)
        if dead:
            row.status, row.note = "needs_approval", f"not sent: {dead}"[:500]
            return False
        if dl.human_only(s, lead_id=lead.id, email=row.from_email):
            row.status, row.note = "needs_approval", "human-only deal: nothing goes out until you say YES"
            return False
        newer = s.scalar(select(Interaction.id).where(
            Interaction.lead_id == lead.id, Interaction.occurred_at > (row.received_at or row.created_at),
            Interaction.id != row.interaction_id,
            Interaction.outcome.in_((*ao.TOUCH_OUTCOMES, ao.REPLY_OUTCOME, ao.PHONE_YES_OUTCOME))).limit(1))
        writer = writer_contact(lead, row.from_email, row.from_name,
                                card=s.get(Contact, row.contact_id) if row.contact_id else None)
        an = rn.analyze(s, lead, analysis_text(row.match_method, row.body_text or ""), now=now, agent=writer)
        block = ("something happened on this lead after the reply" if newer else
                 auto_touch2_block(s, lead, an, row.match_method, row.body_text or ""))
        if block:
            row.status, row.note = "needs_approval", block
            return False
        agent = (s.get(Contact, row.contact_id) if row.contact_id else None) or ao.agent_contact(lead)
        fact = an.kind == "fact_check"
        if not fact:
            packet = ao.build_packet(lead, agent=agent, generate_loi=True, session=s,
                                     reply_flags=set(an.parsed.intents) | {"ANSWERED"})
            if packet.kind != "ask_first" and (packet.warnings or not packet.loi_files.get("pdf")):
                row.status = "needs_approval"
                row.note = "the written offer could not be attached: " + ("; ".join(packet.warnings) or "no PDF")
                return False
            packet = replace(packet, subject=reply_subject(row.subject), agent_email=row.from_email or packet.agent_email)
    if fact:
        return _send_fact_check(rid, an, now=now, smtp_factory=smtp_factory)
    # Claim the row atomically (a second poller in another process can't send it twice), then go to the network
    # with no transaction open.
    with session_scope() as s:
        claimed = s.execute(update(InboundReply).where(InboundReply.id == rid, InboundReply.status == "auto_queued")
                            .values(status="sending", resolved_at=now_eastern(now))).rowcount
    if claimed != 1:
        return False
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        lead = s.get(Lead, row.lead_id)
        try:
            mid = ao.deliver(packet, session=s, now=now, smtp_factory=smtp_factory, in_reply_to=row.message_id,
                             references=list(row.references_json or []))
        except RuntimeError as exc:
            limit = "limit" in str(exc)
            row.status = "auto_queued" if limit else "needs_approval"
            row.note = f"not sent yet: {exc}"
            row.resolved_at = None
            failed = exc
        else:
            failed = None
    if failed is not None:
        if getattr(failed, "fatal", False):
            raise failed                   # the row is saved first; the caller stops the rest of the run
        return False
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        lead = s.get(Lead, row.lead_id)
        lid, cid = lead.id, packet.agent_contact_id

        def _record() -> None:
            ao.record_sent(s, lead, packet, "email_smtp", now, message_id=mid, engaged=True)
            if "CALL_ME" in (row.intents_json or []):
                from engine import reply_negotiator as rn2
                lead.next_followup_at = rn2._call_slot(now)          # they asked for a call: it goes on the calendar
            row.status, row.sent_message_id, row.price = "auto_sent", mid, packet.anchor
            row.analysis_json = {**(row.analysis_json or {}), "sent": {"anchor": packet.anchor, "best": packet.best,
                                                                       "subject": packet.subject}}
            row.resolved_at = now_eastern(now)
            row.note = (f"offer sent in their thread: {hc.money(packet.anchor)} / {hc.money(packet.best)} with the "
                        "1-page written offer; follow-up in 48 hours")

        def _minimal() -> None:
            ao.minimal_send_record(s, lead_id=lid, contact_id=cid, message_id=mid, subject=packet.subject,
                                   kind=packet.kind, engaged=True, now=now)
            row.status, row.sent_message_id, row.resolved_at = "auto_sent", mid, now_eastern(now)   # never sent twice
            row.note = "offer sent in their thread (record saved in minimal form)"

        ao.persist_sent(s, _record, _minimal)        # the e-mail is out: its record is committed, never rolled back
    return True


def _send_fact_check(rid: int, an: Any, *, now: datetime | None, smtp_factory: Any) -> bool:
    """The no-price answer goes out by itself in their thread (claimed first, like Touch 2); no LOI, no number."""
    with session_scope() as s:
        claimed = s.execute(update(InboundReply).where(InboundReply.id == rid, InboundReply.status == "auto_queued")
                            .values(status="sending", resolved_at=now_eastern(now))).rowcount
    if claimed != 1:
        return False
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        lead = s.get(Lead, row.lead_id)
        agent = (s.get(Contact, row.contact_id) if row.contact_id else None) or ao.agent_contact(lead)
        base = _base_packet(s, lead, agent)
        packet = replace(base, kind="followup", subject=reply_subject(row.subject), email_body=an.reply_text,
                         agent_email=row.from_email or base.agent_email, loi_files={})
        try:
            mid = ao.deliver(packet, session=s, now=now, smtp_factory=smtp_factory, in_reply_to=row.message_id,
                             references=list(row.references_json or []))
        except RuntimeError as exc:
            row.status = "auto_queued" if "limit" in str(exc) else "needs_approval"
            row.note, row.resolved_at = f"not sent yet: {exc}", None
            failed = exc
        else:
            failed = None
            when = now_eastern(now)
            follow = an.followup_at or ao.followup_time(now)
            lid, cid = lead.id, (agent.id if agent else None)

            def _record() -> None:
                s.add(Interaction(lead_id=lid, contact_id=cid, channel="email_smtp",
                                  outcome="AGENT_FOLLOWUP_SENT", notes=f"{packet.subject} (asked for the facts, no price)",
                                  next_followup_at=follow, email_message_id=mid, occurred_at=when,
                                  debrief_json={"packet": {"kind": "fact_check"}, "engaged": True}))
                lead.last_contact_at, lead.next_followup_at = when, follow
                ask = {"condo": "what same-size units sold for and the HOA", "units": "the rent roll",
                       "basics": "beds, baths, sqft and condition"}.get((an.numbers or {}).get("fact_check") or "basics")
                row.status, row.sent_message_id, row.resolved_at = "auto_sent", mid, when
                row.note = f"answered in their thread and asked for {ask or 'the facts'} (no price yet)"

            def _minimal() -> None:
                ao.minimal_send_record(s, lead_id=lid, contact_id=cid, message_id=mid, subject=packet.subject,
                                       kind="followup", engaged=True, now=now)
                row.status, row.sent_message_id, row.resolved_at = "auto_sent", mid, when
                row.note = "answered in their thread (record saved in minimal form)"

            ao.persist_sent(s, _record, _minimal)
    if failed is not None:
        if getattr(failed, "fatal", False):
            raise failed
        return False
    return True


def approve(session: Session, reply_id: int, *, subject: str | None = None, body: str | None = None,
            now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """The operator's one click: send the drafted answer (and an LOI at its price) in the agent's thread."""
    from engine.contracts import ContractBlocked, generate
    row = session.get(InboundReply, reply_id)
    if row is None:
        raise ApprovalError(f"reply {reply_id} not found")
    if row.status not in ("needs_approval",):
        raise ApprovalError(f"this reply is already {row.status.replace('_', ' ')}")
    lead = session.get(Lead, row.lead_id) if row.lead_id else None
    if lead is None:
        raise ApprovalError("this reply isn't matched to a lead")
    if (row.match_method or "").startswith("voice"):
        raise ApprovalError("they texted or called you: call them back, or text back from your phone; to answer by "
                            "e-mail instead, use gmail --reply")
    from engine import deal_locks as _dl
    dead = _dl.dead_reason(session, lead.id)
    if dead:
        raise ApprovalError(f"blocked: {dead}")
    an = row.analysis_json or {}
    text = (body if body is not None and body.strip() else an.get("reply_text") or "").strip()
    if not text:
        raise ApprovalError("there's no drafted answer for this one: call the agent or dismiss it")
    op = hc.operator()
    if not hc.conversational():                  # a live thread carries no postal / opt-out block (operator 2026-11-14)
        if op["postal"] and op["postal"] not in text:
            raise ApprovalError("Keep the summary block under your signature: it carries your mailing address (CAN-SPAM).")
        if not hc.has_opt_out_line(text):
            raise ApprovalError(f"Keep the opt-out line in the e-mail: {hc.OPT_OUT_LINE}")
    agent = (session.get(Contact, row.contact_id) if row.contact_id else None) or ao.agent_contact(lead)
    if agent is not None and agent.dnc_status == "dnc":
        raise ApprovalError("this agent asked to stop: nothing more goes to them")
    intents = set(row.intents_json or [])
    price = row.price                         # their number we accept, or our counter / best-and-final / hold
    priced = bool(price) and an.get("verdict") in ("GREEN", "YELLOW", "RED") and "UNDER_CONTRACT" not in intents
    base = _base_packet(session, lead, agent)
    warnings: list[str] = []
    files: dict[str, str] = {}
    # "Still available" (with a question the operator answered by approving): the drafted note is Touch 2 itself.
    touch2 = (not priced and {"AVAILABLE", "BACKUP"} & intents and base.kind == "offer" and not row.counter_amount
              and an.get("verdict") == "GREEN" and an.get("kind", "touch2") != "fact_check")
    # (a no-price note, e.g. "confirm the beds / baths / sqft" on a listing matched to the wrong parcel, never gets
    # an LOI built from the numbers it says it can't trust)
    loi_price = price if priced else (base.anchor if touch2 else None)
    if loi_price:
        try:
            g = generate(session, lead, "loi", price=loi_price)
            files = {p.suffix.lstrip("."): str(p) for p in g.paths}
        except ContractBlocked as exc:
            warnings.extend(exc.reasons)
    kind = "offer" if (priced or touch2) else "followup"
    packet = replace(base, kind=kind, subject=(subject or "").strip() or reply_subject(row.subject), email_body=text,
                     agent_email=an.get("reply_to_address") or row.from_email or base.agent_email, loi_files=files,
                     anchor=loi_price if kind == "offer" else base.anchor)
    session.commit()                          # the LOI record is written before we go to the network
    try:
        mid = ao.deliver(packet, session=session, now=now, smtp_factory=smtp_factory, in_reply_to=row.message_id,
                         references=list(row.references_json or []))
    except (RuntimeError, OSError, ValueError, smtplib.SMTPException) as exc:
        raise ApprovalError(f"Gmail didn't send it: {exc}") from exc
    when = now_eastern(now)
    lid, cid = lead.id, (agent.id if agent else None)
    note = (f"sent in their thread{f' at {hc.money(loi_price)}' if loi_price else ''}"
            + (" with the written offer attached" if files.get("pdf") else ""))

    def _close_row() -> None:
        row.status, row.sent_message_id, row.resolved_at, row.note = "approved", mid, when, note

    def _record() -> None:
        if kind == "offer":
            ao.record_sent(session, lead, packet, "email_smtp", now, message_id=mid, engaged=True)
            follow = an.get("followup_at")
            try:
                later = datetime.fromisoformat(follow) if follow else None
            except ValueError:
                later = None
            if later and lead.next_followup_at and later > lead.next_followup_at:
                lead.next_followup_at = later    # a RED hold drips in 14 days, not 48 hours
        else:
            follow_at = ao.followup_time(now)
            session.add(Interaction(lead_id=lid, contact_id=cid, channel="email_smtp",
                                    outcome="AGENT_FOLLOWUP_SENT", notes=packet.subject, next_followup_at=follow_at,
                                    email_message_id=mid, debrief_json={"packet": {"kind": "reply"}, "engaged": True},
                                    occurred_at=when))
            lead.last_contact_at, lead.next_followup_at = when, follow_at
        _close_row()
        session.flush()

    def _minimal() -> None:
        ao.minimal_send_record(session, lead_id=lid, contact_id=cid, message_id=mid, subject=packet.subject,
                               kind=kind, engaged=True, now=now)
        _close_row()                          # the reply is answered: it must never be sent a second time
        session.flush()

    # 2026-11-19 audit: committed here, not by the caller's scope at exit, so an error after the send (the batch loop, an
    # API handler, a later step) cannot roll the record back and let a retry answer the agent twice
    ao.persist_sent(session, _record, _minimal)
    return {"id": row.id, "lead_id": lead.id, "sent": True, "to": packet.agent_email, "price": loi_price,
            "loi_attached": bool(files.get("pdf")), "warnings": warnings}


ANSWERED_ALREADY = "answered already: an e-mail went to them after this reply"


def answered_since(session: Session, row: InboundReply) -> bool:
    """We already wrote to this agent after their reply came in (a note from the chat, an approved draft, the operator's
    own Gmail). 2026-11-06: a reply the desk read only after Claude's answer went out was answered a second time 14
    minutes later, with a note that contradicted the first."""
    if not row.lead_id:
        return False
    since = row.received_at or row.created_at
    if since is None:
        return False
    return session.scalar(select(Interaction.id).where(
        Interaction.lead_id == row.lead_id, Interaction.occurred_at > since,
        Interaction.id != row.interaction_id, Interaction.outcome.in_(ao.TOUCH_OUTCOMES)).limit(1)) is not None


def approvable(session: Session) -> tuple[list[InboundReply], list[tuple[InboundReply, str]]]:
    """Replies `approve_all` may send (a drafted answer, matched by thread or the agent's own address) and the ones it
    leaves for the operator, with why (no draft, matched only by a street in the subject, the agent asked to stop,
    already answered by a later e-mail)."""
    ok: list[InboundReply] = []
    held: list[tuple[InboundReply, str]] = []
    for row in session.scalars(select(InboundReply).where(InboundReply.status == "needs_approval")
                               .order_by(InboundReply.received_at)):
        an = row.analysis_json or {}
        agent = session.get(Contact, row.contact_id) if row.contact_id else None
        from engine import deal_locks as _dl
        dead = _dl.dead_reason(session, row.lead_id) if row.lead_id else None
        if dead:
            held.append((row, dead))           # a hard pass / dead lead: never sent by itself (approve() refuses too)
        elif answered_since(session, row):
            held.append((row, ANSWERED_ALREADY))
        elif not (an.get("reply_text") or "").strip():
            held.append((row, "no drafted answer: call them or dismiss it"))
        elif (row.match_method or "").startswith("voice"):
            held.append((row, "they texted or left a voicemail: a call (or a text from your phone)"))
        elif row.match_method not in ("thread", "agent_email"):
            held.append((row, "matched only by the street in the subject: check it's about this listing"))
        elif agent is not None and agent.dnc_status == "dnc":
            held.append((row, "the agent asked to stop"))
        else:
            ok.append(row)
    return ok, held


# Answers that go out with no person (learned 2026-11-03: the operator handles calls only). No-price notes always;
# a priced hold / counter only when the agent's number was stated plainly ("wants 355k", "we are at 470"), never one
# read out of a signature. Accepts, unclassified questions and anything else stay for a call.
SAFE_NO_PRICE = ("CONFIRM THE FACTS FIRST", "NUMBERS ON HOLD", "LISTING EXPIRED", "OFF THE TABLE", "TOO FAR APART",
                 "NOT NOW", "CALL REQUEST: ANSWERED IN WRITING", "NO PROOF OF FUNDS YET",
                 "PROOF OF FUNDS AT CONTRACT")
# A priced answer goes out by itself only when the agent stated their number plainly AND the valuation passes every
# certainty check (engine/offer_math.py): a number we send is final, so it never rests on old comps or a guessed size.
SAFE_PRICED = ("BACKUP AT", "HOLD FIRM AT", "HOLD AT", "COUNTER AT", "BEST AND FINAL AT")


def auto_approve(*, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """Send the drafted answers the desk may send by itself (`gmail_autopilot.auto_approve`, default on)."""
    from engine import reply_negotiator as rn
    empty: dict[str, Any] = {"sent": [], "failed": [], "stopped": None}
    if not _cfg().get("auto_approve", True):
        return empty
    with session_scope() as s:
        ok, held = approvable(s)
        for r, why in held:
            if why == ANSWERED_ALREADY:            # closed, so the 📊 report and the call sheet stop asking about it
                r.status, r.resolved_at, r.note = "dismissed", now_eastern(), why
        ids = []
        from engine import deal_locks as dl
        for r in ok:
            if dl.human_only(s, lead_id=r.lead_id, email=r.from_email):
                continue                           # human-only deal: the operator answers (engine/deal_locks.py)
            an = r.analysis_json or {}
            head = str(an.get("headline") or r.headline or "").upper()
            if an.get("kind") == "fact_check":
                if r.lead_id and not asked_facts_before(s, r.lead_id, r.id):
                    ids.append(r.id)               # never the same fact question twice on one house
            elif head.startswith(SAFE_NO_PRICE):
                ids.append(r.id)
            elif head.startswith(SAFE_PRICED) and (not r.counter_amount
                                                   or rn.parse_reply(r.body_text or "").counter_explicit):
                from engine.offer_math import certainty_issues
                lead = s.get(Lead, r.lead_id) if r.lead_id else None
                if lead is not None and not certainty_issues(lead, s):
                    ids.append(r.id)
    return approve_all(now=now, smtp_factory=smtp_factory, ids=ids) if ids else empty


def approve_all(*, now: datetime | None = None, smtp_factory: Any = None,
                ids: list[int] | None = None) -> dict[str, Any]:
    """Send every drafted answer waiting on the operator (or just `ids`), each through approve() with its gates (LOI
    at the drafted price, CAN-SPAM lines, stop list), 8-20 seconds apart, stopping at a Gmail failure every e-mail
    would share. The operator confirms the list once (`gmail --approve-all`) instead of one reply at a time."""
    lo, hi = (float(x) for x in _cfg().get("reply_pace_seconds", [8, 20]))
    with session_scope() as s:
        ok, _ = approvable(s)
        todo = [r.id for r in ok if ids is None or r.id in ids]
    out: dict[str, Any] = {"sent": [], "failed": [], "stopped": None}
    for n, rid in enumerate(todo):
        if n:
            _sleep(random.uniform(lo, hi))
        try:
            with session_scope() as s:
                r = approve(s, rid, now=now, smtp_factory=smtp_factory)
            out["sent"].append(r)
            log.info("sent %d of %d", len(out["sent"]), len(todo))
        except ApprovalError as exc:
            out["failed"].append({"id": rid, "error": str(exc)})
            cause = exc.__cause__
            if getattr(cause, "fatal", False):
                out["stopped"] = str(exc)
                break
    return out


def dismiss(session: Session, reply_id: int, note: str = "") -> dict[str, Any]:
    row = session.get(InboundReply, reply_id)
    if row is None:
        raise ApprovalError(f"reply {reply_id} not found")
    if row.status not in OPEN_STATUSES:
        raise ApprovalError(f"this reply is already {row.status.replace('_', ' ')}")
    row.status, row.resolved_at = "dismissed", now_eastern()
    row.note = note or "dismissed: handled by hand"
    session.flush()
    return {"id": row.id, "status": row.status}


def sending_now(session: Session, lead_id: int) -> bool:
    return bool(session.scalar(select(InboundReply.id).where(InboundReply.lead_id == lead_id,
                                                             InboundReply.status == "sending").limit(1)))


def close_open_replies(session: Session, lead_id: int, note: str) -> int:
    """Settled without a desk answer (a call, a polite no Claude answered, "sharing with the sellers"): every reply
    still waiting on the lead is dismissed with the note, so nothing more goes out on it by itself."""
    rows = list(session.scalars(select(InboundReply).where(InboundReply.lead_id == lead_id,
                                                           InboundReply.status.in_(OPEN_STATUSES))))
    rows = [r for r in rows if r.status != "sending"]          # one already going out finishes on its own
    from engine import reply_negotiator as rn
    for row in rows:
        row.status, row.resolved_at, row.note = "dismissed", now_eastern(), note[:200]
        w = rn.wait_promise(strip_quoted(row.body_text or ""), _naive_et(row.received_at)) if row.body_text else None
        lead = session.get(Lead, lead_id) if w is not None else None
        if w is not None and lead is not None:
            # a promise to answer later ("I'll send you a response on Monday", 2026-11-15 Joy at 31 Fixture Pl): the
            # follow-up morning is kept, so the ✅ calendar event lists it if nothing comes
            from types import SimpleNamespace
            remember_wait(session, lead, row, SimpleNamespace(followup_at=w.followup))
    if rows:
        session.flush()
    return len(rows)


def resolve_open_replies(session: Session, lead_id: int, note: str) -> int:
    """The operator answered this agent another way (card player, lead page, phone): close what was waiting."""
    rows = list(session.scalars(select(InboundReply).where(InboundReply.lead_id == lead_id,
                                                           InboundReply.status.in_(("auto_queued", "needs_approval")))))
    for row in rows:
        row.status, row.resolved_at, row.note = "approved", now_eastern(), note
    if rows:
        session.flush()
    return len(rows)


def reply_thread(session: Session, lead_id: int) -> dict[str, Any] | None:
    """Thread headers for answering the agent's latest e-mail on this lead (None when they never e-mailed us)."""
    row = session.scalar(select(InboundReply).where(InboundReply.lead_id == lead_id,
                                                    InboundReply.status.not_in(("bounce", "auto_reply")),
                                                    func.coalesce(InboundReply.match_method, "").not_like("voice%"))
                         .order_by(InboundReply.received_at.desc(), InboundReply.id.desc()).limit(1))
    if row is not None:
        return {"message_id": row.message_id, "references": list(row.references_json or []),
                "subject": reply_subject(row.subject)}
    inter = session.scalar(select(Interaction).where(Interaction.lead_id == lead_id,
                                                     Interaction.outcome == ao.REPLY_OUTCOME,
                                                     Interaction.email_message_id.is_not(None))
                           .order_by(Interaction.occurred_at.desc()).limit(1))
    return {"message_id": inter.email_message_id, "references": [], "subject": None} if inter else None


def waiting_reply(session: Session, lead_id: int) -> InboundReply | None:
    """The agent's latest reply on this lead that still waits on the operator (Action Needed or the Touch 2 queue)."""
    return session.scalar(select(InboundReply).where(InboundReply.lead_id == lead_id,
                                                     InboundReply.status.in_(("needs_approval", "auto_queued")))
                          .order_by(InboundReply.received_at.desc(), InboundReply.id.desc()).limit(1))


def send_now(rid: int, *, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """⏩ Send now on a queued Touch 2: skip the human-paced wait (every other check still runs)."""
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        if row is None:
            raise ApprovalError(f"reply {rid} not found")
        if row.status != "auto_queued":
            raise ApprovalError(f"this reply is {row.status.replace('_', ' ')}, not waiting to go out")
        row.send_after = now_eastern(now)
    sent = _send_auto(rid, now=now, smtp_factory=smtp_factory)
    with session_scope() as s:
        row = s.get(InboundReply, rid)
        return {"id": rid, "sent": sent, "status": row.status, "note": row.note}


WAIT_KEY = "ack_waits"          # swarm_state: leads whose agent promised an answer, {lead: {promised, followup, ...}}


def waits(session: Session) -> dict[str, dict[str, Any]]:
    st = session.get(SwarmState, WAIT_KEY)
    return dict((st.value_json or {}) if st else {})


def _save_waits(session: Session, data: dict[str, dict[str, Any]]) -> None:
    st = session.get(SwarmState, WAIT_KEY)
    if st is None:
        st = SwarmState(key=WAIT_KEY, value_json={})
        session.add(st)
    st.value_json = {**data}                       # a new dict: the JSON column sees the change
    session.flush()


def _naive_et(dt: datetime | None) -> datetime | None:
    """received_at is stored as Eastern (naive or aware): naive Eastern either way."""
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is None else ao._eastern(dt)


def remember_wait(session: Session, lead: Lead, row: InboundReply, an: Any) -> None:
    """Keep the agent's promised day (counts and dates only, no message text)."""
    from engine import reply_negotiator as rn
    w = rn.wait_promise(row.body_text or "", _naive_et(row.received_at)) if row.body_text else None
    data = waits(session)
    data[str(lead.id)] = {"reply": row.id, "day": w.day if w else "", "promised": w.promised.isoformat() if w else None,
                          "followup": (an.followup_at.isoformat(timespec="minutes") if an.followup_at else None)}
    _save_waits(session, data)


def clear_wait(session: Session, lead_id: int) -> None:
    data = waits(session)
    if data.pop(str(lead_id), None) is not None:
        _save_waits(session, data)


def overdue_waits(session: Session, now: datetime | None = None) -> list[tuple[Lead, dict[str, Any]]]:
    """Promises whose follow-up time has come with nothing new from the agent (the ✅ calendar event lists them)."""
    t = now if (now is not None and now.tzinfo is None) else now_eastern(now)     # the calendar passes naive Eastern
    out = []
    for lid, rec in sorted(waits(session).items()):
        try:
            due = datetime.fromisoformat(rec.get("followup") or "")
        except ValueError:
            continue
        lead = session.get(Lead, int(lid))
        if lead is not None and due <= t and lead.status_stage not in ("DEAD", "DO_NOT_CONTACT", "CLOSED"):
            out.append((lead, rec))
    return out


def refresh_open_replies(session: Session, now: datetime | None = None, *, promote: bool = True) -> int:
    """Re-read replies still waiting on the operator with today's parser (a signature once read as a counter, ...).
    The stored analysis, light and drafted answer are replaced; a counter the new reading drops is cleared on the
    lead too. Nothing is sent."""
    from engine import reply_negotiator as rn
    n = 0
    for row in session.scalars(select(InboundReply).where(InboundReply.status.in_(("needs_approval", "auto_queued")),
                                                          InboundReply.lead_id.is_not(None))):
        lead = session.get(Lead, row.lead_id)
        if lead is None or not row.body_text:
            continue
        text = analysis_text(row.match_method, strip_quoted(row.body_text))
        an = rn.analyze(session, lead, text, now=now,
                        agent=writer_contact(lead, row.from_email, row.from_name,
                                             card=session.get(Contact, row.contact_id) if row.contact_id else None))
        # (the drafted answer too: after a re-price the same "still available" must not keep yesterday's number)
        same = an.headline == row.headline and an.parsed.counter_amount == row.counter_amount and text == row.body_text \
            and sorted(an.parsed.intents) == sorted(row.intents_json or []) \
            and reply_price(an) == row.price and an.reply_text == (row.analysis_json or {}).get("reply_text")
        if same and (row.status == "auto_queued"
                     or not (promote and auto_touch2_block(session, lead, an, row.match_method, text) is None)):
            continue
        old_counter = row.counter_amount
        row.body_text, row.verdict, row.headline = text, an.verdict, an.headline[:200]
        row.intents_json, row.counter_amount = sorted(an.parsed.intents), an.parsed.counter_amount
        kept = {k: v for k, v in (row.analysis_json or {}).items() if k in ("reply_to_address", "cross_address")}
        row.analysis_json, row.price = {**_analysis_json(an), **kept}, reply_price(an)
        if old_counter and not an.parsed.counter_amount and lead.last_counter_amount == old_counter:
            lead.last_counter_amount = None
        if "HARD_PASS" in an.parsed.intents:
            # a hard pass read before the 2026-11-17 rule: closed with no reply, the lead dead and human-only
            from engine import deal_locks as _dl
            _dl.mark_dead(session, lead, "hard_pass", now=now_eastern(now).replace(tzinfo=None),
                          lock_email=rn.hard_pass_abusive(text))
            row.status, row.resolved_at = "dismissed", now_eastern(now)
            row.note = "hard_pass (re-read): the agent closed the door in writing; no reply, the lead is dead"
            n += 1
            continue
        if "ACK_WAIT" in an.parsed.intents:
            # a waiting "I'll get back to you on Monday" (read before the ack_wait rule): closed, no e-mail, the
            # follow-up counted from when they wrote
            w = rn.wait_promise(text, _naive_et(row.received_at)) if row.received_at and \
                "COURTESY_CLOSE" not in an.parsed.intents else None
            an.followup_at = (w.followup if w else an.followup_at)
            if an.followup_at:
                lead.next_followup_at = an.followup_at
            row.status, row.resolved_at = "dismissed", now_eastern(now)
            row.note = (f"ack_wait_quietly (re-read): no e-mail; follow up {an.followup_at:%a %b %-d %-I:%M %p} if "
                        "nothing arrives") if an.followup_at else "ack_wait_quietly (re-read): no e-mail"
            if "COURTESY_CLOSE" not in an.parsed.intents:
                remember_wait(session, lead, row, an)
            n += 1
            continue
        if row.status == "auto_queued":
            n += 1                         # queued already: only the stored reading is refreshed (it sends as planned)
            continue
        if promote and "OPT_OUT" not in an.parsed.intents:
            block = auto_touch2_block(session, lead, an, row.match_method, text)
            if block is None:
                row.status, row.send_after = "auto_queued", now_eastern(now)
                row.note = ("re-read: the price needs one fact first, so a no-price answer asking for it goes out now"
                            if an.kind == "fact_check" else
                            "re-read: they confirmed it's available, so the offer goes out now")
            else:
                row.note = block
        n += 1
    if n:
        session.flush()
    return n


def awaiting_approval_lead_ids(session: Session) -> set[int]:
    """Leads whose latest agent reply is waiting (queued Touch 2 or the operator's click): kept off the card deck."""
    return set(session.scalars(select(InboundReply.lead_id).where(InboundReply.status.in_(OPEN_STATUSES),
                                                                   InboundReply.lead_id.is_not(None))))


# -- the outbound batch -------------------------------------------------------------------------------------------
def auto_sendable(card: dict[str, Any]) -> str | None:
    """None when the batch may send this card; otherwise why it stays for the manual player."""
    a = card.get("agent") or {}
    if not a.get("email") or not card.get("can_smtp"):
        return "no e-mail on file (call or text from the card player)"
    pf = card.get("preflight") or {}
    if pf.get("status") not in ("GO", "VERIFY"):
        return f"pre-flight {pf.get('status')}"
    if card.get("track") == "SHORT_SALE" or "short sale" in str(card.get("label") or "").lower():
        return "lender short sale (low odds): by hand only"
    if card.get("warnings"):
        return "; ".join(card["warnings"])[:160]
    if card.get("packet_kind") == "offer":
        blockers = [i for i in pf.get("issues") or [] if PRICE_BLOCKERS.search(i)]
        if blockers:
            return "priced note with a pre-flight flag: " + blockers[0]
    return None


def agents_written_recently(session: Session, now: datetime | None = None, hours: float = 72) -> set[str]:
    """Listing-agent e-mail addresses we e-mailed (any lead) inside the last `hours`."""
    since = now_eastern(now).replace(tzinfo=None) - timedelta(hours=hours)
    rows = session.execute(select(Contact.email).join(Interaction, Interaction.contact_id == Contact.id)
                           .where(Interaction.channel.in_(("email", "email_smtp")), Interaction.occurred_at >= since,
                                  Contact.email.is_not(None)))
    return {str(e).strip().lower() for (e,) in rows if e}


def held_for_calls(session: Session, day: Any) -> set[int]:
    """Leads whose e-mail waits for today's call: follow-up rows (T0 / T2) not yet dialed without an answer."""
    from engine import call_sheet
    return {i for r in call_sheet.stored(session, day) if r.tier in ("T0", "T2")
            for i in (r.lead_ids or [r.lead_id])} - unanswered_today(session, day)


def unanswered_today(session: Session, day: Any) -> set[int]:
    """Leads whose listing agent was called today without reaching anyone (no answer, voicemail)."""
    start = datetime.combine(day, datetime.min.time())
    return {lid for (lid,) in session.execute(
        select(Interaction.lead_id).where(Interaction.channel == "call", Interaction.occurred_at >= start,
                                          Interaction.outcome.in_(("NO_ANSWER", "LEFT_VM"))).distinct())}


last_pick_stats: dict[str, int] = {}    # the last pick_cards(): deck size and locked cards (drip_skip detail)


def card_locked(session: Session, card: dict[str, Any]) -> bool:
    """A card nothing automatic may send: its deal is human-only / warm / dead, or its agent's ADDRESS is held by the
    operator on any deal (`deal_locks.locked(email=)`: 2026-11-19 audit, an address locked on one house still got
    automated openers about the agent's other listings). Works on a deck card or a pick item."""
    from engine import deal_locks as dl
    lead_id = card.get("lead_id")
    agent = card.get("agent")                                  # a deck card: a dict; a pick item: the agent's name
    addr = str(card.get("email") or (agent.get("email") if isinstance(agent, dict) else "") or "").strip().lower()
    if not lead_id and not addr:
        return False
    if dl.human_only(session, lead_id=lead_id, email=addr or None):
        return True
    return bool(lead_id) and bool(dl.dead_reason(session, lead_id))


def _skip_code(reason: str) -> str:
    """A skip reason as a short code for the public run log (no street, agent or number)."""
    r = (reason or "").lower()
    for code, words in (("noemail", "no e-mail"), ("preflight", "pre-flight hold"), ("shortsale", "short sale"),
                        ("busy", "last 3 days"), ("callsheet", "call sheet"), ("flag", "pre-flight flag")):
        if words in r:
            return code
    return "pre" if r.startswith("pre-flight") else "warn"


def pick_cards(session: Session, limit: int, now: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Today's batch (in deck order: urgent listed foreclosures, due follow-ups, MLS fixers) and what was skipped."""
    from engine import autopilot
    deck = autopilot.deck(session, limit=max(int((settings().get("autopilot", {}) or {}).get("deck_size", 20)),
                                             limit * 2), now=now)
    picked, skipped = [], []
    # One new cold e-mail per agent address per `agent_cold_gap_hours` (72): an agent with 20 listings gets one note
    # about one house, not 20 in a day (2026-11-03 volume plan). Follow-ups on a lead already in touch are not limited.
    gap = float(_cfg().get("agent_cold_gap_hours", 72))
    # 2026-11-18: when the deck is short of the day's openers (fewer than `short_deck_cards`, 80, cards), the same agent
    # may hear about a DIFFERENT house after `agent_cold_gap_short_hours` (48) instead of 72
    if gap > 0 and len(deck["cards"]) < int(_cfg().get("short_deck_cards", 80)):
        gap = min(gap, float(_cfg().get("agent_cold_gap_short_hours", 48)))
    busy = agents_written_recently(session, now, hours=gap) if gap > 0 else set()
    from engine import call_sheet
    # The call sheet and the e-mail work together (2026-11-04: 37% of e-mails got a reply, most calls rang out): a
    # cold row (never contacted, T1/T3/T4) gets its opener e-mail the same morning, so the afternoon call follows it.
    # Only a follow-up row (T0 reply waiting / T2 due follow-up) waits for its call, until a reported no-answer or
    # voicemail releases the e-mail nudge.
    calling = held_for_calls(session, now_eastern(now).date())
    from engine import deal_locks as dl
    global last_pick_stats
    last_pick_stats = {"deck": len(deck["cards"]), "locked": 0}
    refused_today = tp.skipped_leads(session, now)        # cards the drip refused today (they must not head every run)
    for c in deck["cards"]:
        if card_locked(session, c):
            last_pick_stats["locked"] += 1
            continue                               # human-only (the deal OR the agent's address) / dead: nothing automatic
        why = auto_sendable(c)
        addr = str((c.get("agent") or {}).get("email") or "").strip().lower()
        item = {"lead_id": c["lead_id"], "address": c["address"], "kind": c["kind"], "touch": c["touch"],
                "agent": (c.get("agent") or {}).get("name"), "email": addr}
        if why is None and c["lead_id"] in refused_today and int(c.get("touch") or 1) <= 1:
            why = "refused earlier today by a cold-mail check: the next card goes instead"
        if why is None and addr and int(c.get("touch") or 1) <= 1 and addr in busy:
            why = ("this agent already got a new e-mail from us in the last "
                   + (f"{int(gap // 24)} days" if gap % 24 == 0 else f"{gap:g} hours"))
        if why is None and c["lead_id"] in calling:
            why = "a follow-up on today's call sheet: the call goes first"
        if why is None and len(picked) < limit:
            picked.append(item)
            if addr and gap > 0:
                busy.add(addr)
        elif why is not None:
            skipped.append({**item, "reason": why})
    return picked, skipped


@dataclass
class Campaign:
    running: bool = False
    total: int = 0
    sent: int = 0
    failed: int = 0
    current: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    next_send_at: str | None = None
    message: str = ""
    log: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["progress_text"] = (f"🚀 AI Autopilot Sending: {self.sent} / {self.total} Deals Contacted..." if self.running
                              else self.message)
        return d


campaign = Campaign()
_campaign_lock = threading.Lock()
_stop = threading.Event()


def _pace() -> tuple[float, float]:
    lo, hi = (_cfg().get("pace_seconds") or [25, 60])[:2]
    return float(lo), float(hi)


def run_daily_outbound_autopilot(limit: int | None = None, *, now: datetime | None = None, smtp_factory: Any = None,
                                 sleep: Callable[[float], Any] | None = None, rng: random.Random | None = None,
                                 picked: list[dict[str, Any]] | None = None) -> Campaign:
    """Send today's batch one by one, 25-60 s apart (a person's pace), through engine.autopilot.send."""
    from engine import autopilot
    rng = rng or random.Random()
    wait = sleep or (lambda secs: _stop.wait(secs))
    if picked is None:
        limit = limit or autopilot.daily_goal()
        with session_scope() as s:
            room = tp.cold_limit() - ao.sent_last_24h(
                s, now, cold_only=True)
            picked, skipped = pick_cards(s, max(0, min(limit, room)), now)
        campaign.skipped = skipped[:30]
        campaign.total = len(picked)
    for i, item in enumerate(picked):
        if _stop.is_set():
            campaign.message = f"Stopped after {campaign.sent} of {campaign.total}."
            break
        if i:
            secs = rng.uniform(*_pace())
            campaign.next_send_at = (datetime.now() + timedelta(seconds=secs)).isoformat(timespec="seconds")
            if wait(secs) is True:
                campaign.message = f"Stopped after {campaign.sent} of {campaign.total}."
                break
        campaign.current = item["address"]
        try:
            with session_scope() as s:
                if card_locked(s, item):
                    # picked before the lock was set (a drip's cached picks, a batch that waited between e-mails): checked
                    # again at send time, the same gate pick_cards applies (2026-11-19 audit)
                    raise autopilot.AutopilotError("human-only: the deal or the agent's address was locked after this "
                                                   "card was picked; nothing automatic goes out")
                r = autopilot.send(s, item["lead_id"], "smtp", now=now, smtp_factory=smtp_factory)
            campaign.sent += 1
            campaign.log.append({**item, "status": "sent", "stage": r.get("stage"),
                                 "at": datetime.now().isoformat(timespec="seconds")})
        except autopilot.AutopilotError as exc:
            campaign.failed += 1
            campaign.log.append({**item, "status": "skipped", "reason": str(exc)})
            if "limit" in str(exc):
                campaign.message = f"Gmail daily limit reached ({exc})."
                break
            if getattr(exc.__cause__, "fatal", False):
                # Sign-in, certificates or network: every other e-mail would fail the same way.
                campaign.message = f"Stopped: {exc} Nothing else was sent; fix it and click again."
                break
        except Exception as exc:                          # noqa: BLE001 - one failed card must not stop the batch
            log.exception("gmail autopilot: send failed for lead %s", item["lead_id"])
            campaign.failed += 1
            campaign.log.append({**item, "status": "error", "reason": str(exc)[:200]})
    campaign.current, campaign.next_send_at = None, None
    if not campaign.message:
        campaign.message = (f"Done: {campaign.sent} e-mail{'s' if campaign.sent != 1 else ''} sent from your Gmail"
                            + (f", {campaign.failed} skipped" if campaign.failed else "") + ".")
    return campaign


def start_campaign(limit: int | None = None, *, now: datetime | None = None, smtp_factory: Any = None,
                   sleep: Callable[[float], Any] | None = None, background: bool = True) -> dict[str, Any]:
    """The 🚀 button: pick today's batch, then send it in a background thread (one batch at a time)."""
    from engine import autopilot
    ok, why = ao.smtp_ready()
    if not ok:
        raise CampaignError(f"Gmail isn't set up yet: {why}. Open ⚙️ My Setup.")
    if not in_send_hours(now):
        raise CampaignError(f"The autopilot sends between {send_hours_text()} so agents get them in working hours. "
                            "Click again then; the inbox is still checked every few minutes.")
    with _campaign_lock:
        if campaign.running:
            raise CampaignError("Already sending today's batch.")
        limit = limit or autopilot.daily_goal()
        with session_scope() as s:
            room = tp.cold_limit() - ao.sent_last_24h(
                s, now, cold_only=True)
            if room <= 0:
                raise CampaignError("You've sent 25 e-mails in the last 24 hours (Gmail's safe pace); the next "
                                    "batch can go out tomorrow.")
            picked, skipped = pick_cards(s, min(limit, room), now)
        if not picked:
            raise CampaignError("Nothing is ready to send right now: run the data refresh for new listings, or work "
                                "the manual card player for calls.")
        _stop.clear()
        campaign.__init__()                               # fresh progress for this batch
        campaign.running, campaign.total, campaign.skipped = True, len(picked), skipped[:30]
        campaign.started_at = datetime.now().isoformat(timespec="seconds")

    def run() -> None:
        try:
            run_daily_outbound_autopilot(now=now, smtp_factory=smtp_factory, sleep=sleep, picked=picked)
        finally:
            campaign.running = False
            campaign.finished_at = datetime.now().isoformat(timespec="seconds")
            if poller.thread is not None and poller.thread.is_alive():
                poller.kick()                             # the dashboard's loop: look for early replies right away

    if background:
        threading.Thread(target=run, name="gmail-autopilot-send", daemon=True).start()
    else:
        run()
    return campaign.to_json()


def stop_campaign() -> dict[str, Any]:
    _stop.set()
    return campaign.to_json()


# -- Gmail is the record: what the operator sent from Gmail itself ------------------------------------------------
_OPTION = re.compile(r"Option 1:\s*\$([\d,]+)|(?:offer|cash)[^.$]{0,40}\$([\d,]{6,})", re.I)


def sync_sent(*, now: datetime | None = None) -> dict[str, Any]:
    """Import replies the operator sent into a lead's thread from Gmail itself (phone, web, another computer).

    Each one becomes the interaction it is (an offer when it states a price, else a follow-up), closes whatever was
    waiting for that agent and sets the 48-hour follow-up, so the autopilot never sends a second offer on top of a
    reply the operator already wrote. Sent mail outside our lead threads is never downloaded past its headers."""
    from engine import crm
    ok, why = configured()
    if not ok:
        return {"ok": False, "error": why}
    user, pw = credentials() or ("", "")
    with session_scope() as s:
        known, state = load_known(s), _state(s)
    since = now_eastern(now).date() - timedelta(days=int(_cfg().get("lookback_days", 14)))
    found: list[tuple[Mail, int]] = []
    with Mailbox(user, pw, mailbox="\\Sent") as mb:
        same = state.get("account") == user.lower() and state.get("sent_uidvalidity") == mb.uidvalidity
        last = int(state.get("sent_last_uid") or 0) if same else 0
        uids = mb.search(last, since)
        for uid, raw in sorted(mb.headers(uids).items()):
            head = parse_headers(raw, uid, mb.uidvalidity)
            if head.message_id in known.thread:
                continue                                   # sent by the autopilot itself: already logged
            lead_id = next((known.thread[m] for m in [head.in_reply_to, *reversed(head.references)]
                            if m and m in known.thread), None)
            if lead_id is not None:
                found.append((parse_message(mb.message(uid), uid, mb.uidvalidity), lead_id))
        uidvalidity, top = mb.uidvalidity, max(uids) if uids else last
    imported = 0
    for mail, lead_id in found:
        with session_scope() as s:
            if s.scalar(select(Interaction.id).where(Interaction.email_message_id == mail.message_id).limit(1)):
                continue
            lead = s.get(Lead, lead_id)
            if lead is None:
                continue
            agent = ao.agent_contact(lead)
            when = mail.received_at or now_eastern(now)
            m = _OPTION.search(mail.text or "")
            price = float((m.group(1) or m.group(2)).replace(",", "")) if m else None
            if price:
                r = crm.log_call(s, lead, ao.SENT_OUTCOME, notes=f"{mail.subject} (sent from Gmail)", contact=agent,
                                 channel="email_gmail", followup_at=ao.followup_time(when), now=when,
                                 offer_amount=price, debrief={"engaged": True, "imported": "gmail_sent",
                                                              "packet": {"kind": "offer", "anchor": price}})
                inter = s.get(Interaction, r.interaction_id)
                inter.email_message_id = mail.message_id
            else:
                s.add(Interaction(lead_id=lead.id, contact_id=agent.id if agent else None, channel="email_gmail",
                                  outcome="AGENT_FOLLOWUP_SENT", notes=f"{mail.subject} (sent from Gmail)",
                                  next_followup_at=ao.followup_time(when), email_message_id=mail.message_id,
                                  debrief_json={"engaged": True, "imported": "gmail_sent", "packet": {"kind": "reply"}},
                                  occurred_at=when))
                lead.last_contact_at, lead.next_followup_at = when, ao.followup_time(when)
            resolve_open_replies(s, lead.id, "you answered this one in Gmail")
            imported += 1
    with session_scope() as s:
        _save_state(s, account=user.lower(), sent_uidvalidity=uidvalidity, sent_last_uid=top)
    return {"ok": True, "checked": len(uids), "imported": imported}


def run_inbox(*, send: bool = True, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """`manage.py inbox` / the /inbox command / one daemon cycle: Gmail Sent → the inbox → offers out → the table.

    send=True sends every queued "still available" offer now (the operator asked for it, so no 4-11 minute wait and
    no send-hours window); counters, questions and the rest stay in Action Needed with a drafted answer."""
    out: dict[str, Any] = {"ok": True}
    try:
        out["sent_import"] = sync_sent(now=now)
    except GmailError as exc:
        out["sent_import"] = {"ok": False, "error": str(exc)}
    try:
        out["poll"] = poll_gmail_replies(now=now, smtp_factory=smtp_factory)
    except GmailError as exc:
        out.update(ok=False, error=str(exc))
        return out
    sent = 0
    if send:
        with session_scope() as s:
            ids = list(s.scalars(select(InboundReply.id).where(InboundReply.status == "auto_queued")))
            for row in s.scalars(select(InboundReply).where(InboundReply.id.in_(ids))):
                row.send_after = now_eastern(now)
        sent, error = send_queued(ids, now=now, smtp_factory=smtp_factory)
        if error:
            out["send_error"] = error
    out["sent_now"] = sent
    with session_scope() as s:
        out["rows"] = inbox_rows(s, now)
    return out


def inbox_rows(session: Session, now: datetime | None = None, days: int = 2) -> list[dict[str, Any]]:
    """Every agent reply of the last `days` days (and anything still waiting): what they said, what went back."""
    since = now_eastern(now) - timedelta(days=days)
    rows = session.scalars(select(InboundReply).where(
        (InboundReply.received_at >= since) | InboundReply.status.in_(OPEN_STATUSES))
        .order_by(InboundReply.received_at.desc()))
    out = []
    for row in rows:
        if row.status == "auto_reply":
            continue
        j = reply_json(session, row)
        sent = (row.analysis_json or {}).get("sent") or {}
        offer = (f"{hc.money(sent.get('anchor'))} to {hc.money(sent.get('best'))}" if sent.get("anchor") and sent.get("best")
                 else hc.money(row.price) if row.price and row.status in ("approved", "auto_sent") else "")
        if not offer and row.status == "approved" and row.lead_id:
            lead = session.get(Lead, row.lead_id)
            offer = hc.money(lead.offer_amount) if lead is not None and lead.offer_amount else ""
        todo = {"needs_approval": "your call: see the drafted answer", "auto_queued": "goes out on the next check",
                "sending": "going out now", "opted_out": "nothing (they asked to stop)",
                "bounce": "find a new e-mail or call", "dismissed": "nothing"}.get(row.status, "nothing")
        if row.status == "auto_sent" and (row.analysis_json or {}).get("kind") == "fact_check":
            todo = "wait for their facts, then check the numbers and send the offer"
        if "CALL_ME" in (row.intents_json or []) and row.status in ("auto_sent", "approved"):
            todo = "call them (it's on your calendar)"
        if row.status == "needs_approval" and (row.match_method or "").startswith("voice"):
            sms = (row.analysis_json or {}).get("sms_text") or ""
            todo = "call them back" + (f", or text: {sms}" if sms else "")
        if row.status in ("needs_approval", "auto_queued") and (row.note or "").startswith("not sent yet"):
            todo = f"nothing: it retries on the next inbox check (or `gmail --approve {row.id}` now)"
        out.append({**{k: j[k] for k in ("id", "lead_id", "address", "town", "agent", "from", "status", "note")},
                    "said": (row.body_text or "").replace("\n", " ")[:140], "light": j["light"]["text"],
                    "message": (row.body_text or "")[:4000],
                    "offer_sent": offer, "you_do": todo, "received_at": j["received_at"],
                    "phone": (j.get("phone") or {}).get("display"),
                    "draft": j["reply_text"] if row.status == "needs_approval" else "",
                    "numbers": j["numbers"], "offer_ok": j.get("offer_ok")})
    return out


def find_leads(session: Session, query: str, limit: int = 8) -> list[dict[str, Any]]:
    """Leads by street address, town, agent name or agent e-mail (for /reply and `gmail --find`)."""
    from db.models import Property
    from engine.scripts import lead_facts
    q = f"%{query.strip()}%"
    ids = list(session.scalars(select(Lead.id).join(Property, Lead.property_id == Property.id)
                               .where(Property.street_address.ilike(q) | Property.municipality.ilike(q)).limit(limit)))
    ids += [i for i in session.scalars(select(Contact.lead_id).where(
        Contact.contact_type == ContactType.LISTING_AGENT, Contact.name.ilike(q) | Contact.email.ilike(q)).limit(limit))
        if i not in ids]
    out = []
    for lid in ids[:limit]:
        lead = session.get(Lead, lid)
        if lead is None:
            continue
        agent = ao.agent_contact(lead)
        waiting = waiting_reply(session, lid)
        out.append({"lead_id": lid, "address": lead_facts(lead)["address"], "stage": lead.status_stage,
                    "agent": agent.name if agent else None, "agent_email": agent.email if agent else None,
                    "last_touch": ao.last_touch(session, lead), "waiting_reply": waiting.id if waiting else None})
    return out


def resolve_lead(session: Session, ref: Any) -> int:
    """A lead id from "5951", "73 Palisade" or the agent's name / e-mail: a unique match only. Streets that start with
    the words win over ones that merely contain them ("73 Palisade" is not "173 Palisade"), and a lead we have
    e-mailed wins over one we never touched."""
    ref = str(ref).strip()
    if ref.isdigit():
        return int(ref)
    rows = find_leads(session, ref, limit=25)
    low = ref.lower().rstrip(".")
    pool = [r for r in rows if (r["address"] or "").lower().startswith(low)] or rows
    pool = [r for r in pool if r["waiting_reply"] or r["last_touch"]] or pool
    if len(pool) == 1:
        return int(pool[0]["lead_id"])
    if not pool:
        raise ApprovalError(f"no lead matches '{ref}' (try `gmail --find` with fewer words)")
    raise ApprovalError(f"'{ref}' matches {len(pool)} leads: " + "; ".join(
        f"{r['lead_id']} = {r['address']}" for r in pool[:6]) + ". Use the number.")


def resolve_reply(session: Session, ref: Any) -> int:
    """A waiting reply's id from its own id or the house ("73 Palisade"): the reply still open on that lead."""
    ref = str(ref).strip()
    if ref.isdigit():
        return int(ref)
    lead_id = resolve_lead(session, ref)
    row = waiting_reply(session, lead_id)
    if row is None:
        raise ApprovalError(f"nothing from the agent is waiting on lead {lead_id} ({ref})")
    return int(row.id)


DAILY_KEY = "daemon_daily_openers"


def opener_days() -> set[int]:
    """Weekdays (Monday = 0) the cold opener batch may go out: OPENER_DAYS ("0-5", "0,1,2,3,4,5,6") on the cloud desk,
    else `outreach.opener_days`, else Monday-Friday. 2026-11-14: the operator opened Saturday and Sunday to listing-agent
    openers ("agents work all weekend"); B2B cold mail stays weekdays (firm_outbox business hours)."""
    raw = os.environ.get("OPENER_DAYS") or (settings().get("outreach") or {}).get("opener_days")
    days: set[int] = set()
    for part in (raw if isinstance(raw, list) else str(raw or "").split(",")):
        part = str(part).strip()
        if "-" in part:
            a, _, b = part.partition("-")
            if a.strip().isdigit() and b.strip().isdigit():
                days |= set(range(int(a), int(b) + 1))
        elif part.isdigit():
            days.add(int(part))
    return {d for d in days if 0 <= d <= 6} or {0, 1, 2, 3, 4}


def daily_openers(limit: int, *, at: str = "10:30", now: datetime | None = None, smtp_factory: Any = None,
                  sleep: Callable[[float], Any] | None = None, background: bool = False) -> dict[str, Any] | None:
    """The weekday cold batch (opt-in: `install-daemon --daily-openers N`; the cloud desk: DAILY_OPENERS). After each
    wave time in `at` (Eastern) on Monday-Friday, inside send hours, once per wave: the same picks, gates, pacing and
    cold-e-mail cap as the 🚀 button. The day is claimed before the first e-mail, so a crash or a restart never sends a second batch.
    None = not due (off, weekend, too early, already done today)."""
    t = now_eastern(now)
    # `at` may name several waves ("10:30,14:00"): the day's limit is split between them, so no single desk run is
    # busy for half an hour, and a wave the desk missed is sent at its next run (first undone wave first).
    waves: list[tuple[int, int]] = []
    for part in str(at).split(","):
        try:
            hh, mm = (int(x) for x in part.strip().split(":", 1))
        except ValueError:
            continue
        waves.append((hh, mm))
    waves = sorted(set(waves)) or [(10, 30)]
    if limit <= 0 or t.weekday() not in opener_days() or not in_send_hours(now):
        return None
    from engine import cold_guard
    with session_scope() as s:
        if cold_guard.paused(s, now):
            return None                            # bounces / a Gmail warning: openers wait (the wave stays undone)
    today = t.date().isoformat()
    with session_scope() as s:
        row = s.get(SwarmState, DAILY_KEY)
        state = dict(row.value_json or {}) if row is not None else {}
        done = set(state.get("waves") or ([0] if state.get("date") == today else [])) if state.get("date") == today else set()
        due = [i for i, w in enumerate(waves) if (t.hour, t.minute) >= w and i not in done]
        if not due:
            return None
        wave = due[0]
        # What earlier waves didn't use carries over (a short supply at 10:30 is made up after the morning calls and
        # the firm-up pass): each wave sends its share of what is left of the day's limit.
        sent_before = int(state.get("sent_total", state.get("sent")) or 0) if state.get("date") == today else 0
        left = len(waves) - len(done)
        remaining = max(0, limit - sent_before)
        limit = -(-remaining // max(left, 1))
        if row is None:
            row = SwarmState(key=DAILY_KEY, value_json={})
            s.add(row)
        row.value_json = {"date": today, "waves": sorted(done | {wave}), "started": t.isoformat(timespec="seconds"),
                          "limit": limit, "sent_total": sent_before}
        if limit <= 0:
            return None
    try:
        start_campaign(limit, now=now, smtp_factory=smtp_factory, sleep=sleep, background=background)
        out = {"started": True, "total": campaign.total, "sent": campaign.sent, "message": campaign.message}
    except CampaignError as exc:
        out = {"started": False, "total": 0, "sent": 0, "message": str(exc)}
    with session_scope() as s:
        row = s.get(SwarmState, DAILY_KEY)
        prev = dict(row.value_json or {})
        row.value_json = {**prev, **{k: v for k, v in out.items() if k != "started"},
                          "sent_total": int(prev.get("sent_total", 0) or 0) + int(out.get("sent") or 0)}
    return out


last_drip_skip = ""    # why the last drip_openers() call sent nothing (run log `drip_skip`)


def drip_openers(limit: int, *, now: datetime | None = None, smtp_factory: Any = None,
                 sleep: Callable[[float], Any] | None = None, follow_cap: int | None = None) -> dict[str, Any] | None:
    """The scale-up drip (operator 2026-11-14: 80 listing-agent openers a day, 4.5-6.5 minutes apart, every day 8-8).

    Called on every desk run. At most ONE new cold opener per run, and only when (1) today's openers are under `limit`,
    (2) the day is on pace (`cold_guard.on_pace`: no morning burst; a slow hour is made up later) and (3) the shared
    cold clock allows it (`cold_guard.cold_gap_ok`; partner notes share it). Day-3 / Day-7 nudges on unanswered threads
    and Touch 2 cards ride along in the same run (up to `outreach.drip_followups_per_run`, 25-60 s apart): they are
    "on top" of the 80 and don't move the clock. The same picks, gates, caps and logging as the 🚀 batch.
    `follow_cap` = how many nudges / Touch 2 cards ride along (None = `throughput.followups_per_run()`; the in-run cold
    drain passes 0 so it sends only clock-gated openers).
    None = nothing due (off day, outside send hours, cold mail paused, nothing to send)."""
    from engine import cold_guard
    global last_drip_skip
    last_drip_skip = ""
    t = now_eastern(now)
    if limit <= 0 or t.weekday() not in opener_days() or not in_send_hours(now):
        last_drip_skip = "off_hours"
        return None
    from engine import contact_guard
    if contact_guard.quiet(now) is not None:        # 2026-11-18: cold openers and nudges only 8:30 AM - 6:30 PM Eastern
        last_drip_skip = "quiet_hours"
        return None
    ok, _why = ao.smtp_ready()
    if not ok:
        last_drip_skip = "smtp"
        return None
    today = t.date().isoformat()
    follow_cap = tp.followups_per_run() if follow_cap is None else max(0, int(follow_cap))
    with session_scope() as s:
        why_paused = cold_guard.paused(s, now)
        if why_paused:
            # the kind goes to the run log (2026-11-18: a whole morning read only "paused")
            last_drip_skip = "paused:bounces" if "bounces to" in why_paused else "paused:gmail_block"
            return None                            # bounces / a Gmail warning: openers wait
        row = s.get(SwarmState, DAILY_KEY)
        state = dict(row.value_json or {}) if row is not None else {}
        if state.get("date") != today:
            state = {"date": today, "sent_total": 0, "nudges": 0, "mode": "drip"}
        sent_today = int(state.get("sent_total") or 0)
        opener_ok = cold_guard.on_pace(sent_today, limit, t) and cold_guard.cold_gap_ok(s, now)
        yielded = False
        if opener_ok and cold_guard.shared_clock():
            # fair share of the one cold clock: a partner / buyer note further behind its own daily cap takes this slot
            from engine import firm_outbox as fo
            n_sent, n_cap, waiting = fo.note_share(s, now)
            if cold_guard.yield_to_notes(s, now, opener_share=sent_today / max(limit, 1),
                                         note_share=n_sent / max(n_cap, 1), notes_waiting=waiting and n_sent < n_cap,
                                         priority=fo.pof_note_waiting(s)):
                opener_ok, yielded = False, True
        room = tp.cold_limit() - ao.sent_last_24h(s, now, cold_only=True)
        # a wide pick window: due nudges come first in deck order and must not crowd out the opener (2026-11-14: the
        # first drip run found 7 nudges and no opener in a 7-card window). The deck takes ~2.5 minutes to build, so a
        # run's later calls reuse its picks (`tp.pick_cache_minutes`) instead of building it again.
        picked, _skipped = _drip_picks(s, max(0, min(room, follow_cap + 30)), now)
    followups = [c for c in picked if c["kind"] in ("followup", "touch2")][:follow_cap]
    # Every opener candidate in deck order. A card the cold-mail checks refuse (role inbox, dead domain, bounced / delayed
    # address, unconfirmed listing, cold-hold ZIP) costs NO slot: it is counted by reason and the next clean card goes
    # (2026-11-19: only the first opener card was ever tried, so one refused card at the head of the deck blocked every run).
    candidates: list[dict[str, Any]] = []
    clean = 0
    if opener_ok:
        with session_scope() as s:
            for item in picked:
                if item["kind"] in ("followup", "touch2"):
                    continue
                code = tp.precheck(s, item, now)
                if code:
                    tp.count_skip(s, code, now=now)
                    tp.remember_skip(s, item["lead_id"], now, code)
                    continue
                clean += 1
                candidates.append(item)
            tp.note_clean(s, clean, now)
    if not followups and not candidates:
        # why nothing went (counts-only run log): over the day's limit / a note's turn / the 24-hour cap / no card to
        # pick / no opener card / off pace / the cold clock
        last_drip_skip = ("limit" if sent_today >= limit else "yield_note" if yielded
                          else "no_room" if room <= 0
                          else "no_cards" if not picked
                          else "no_opener_card" if opener_ok
                          else "pace" if not cold_guard.on_pace(sent_today, limit, t) else "clock")
        if last_drip_skip in ("no_cards", "no_opener_card"):
            # counts only: the deck's size, cards locked (warm / human-only / dead) and the skip reasons by code
            codes: dict[str, int] = {}
            for x in _skipped:
                k = _skip_code(x.get("reason", ""))
                codes[k] = codes.get(k, 0) + 1
            last_drip_skip += f" deck={last_pick_stats.get('deck', 0)} locked={last_pick_stats.get('locked', 0)} " + \
                " ".join(f"{k}={v}" for k, v in sorted(codes.items()))
        return None
    sent_ids: set[int] = set()
    opener: dict[str, Any] | None = None
    attempts = 0
    with _campaign_lock:
        if campaign.running:
            last_drip_skip = "busy"
            return None
        campaign.__init__()
        campaign.running, campaign.total = True, len(followups) + min(1, len(candidates))
        campaign.started_at = datetime.now().isoformat(timespec="seconds")
    try:
        # first pass: the thread follow-ups, then the first clean opener; if that opener is refused at send time, the next
        # clean candidate goes in the same run (a skip never uses the slot), up to `backfill_attempts`
        todo = [*([*followups, candidates[0]] if candidates else followups)]
        rest = candidates[1:]
        max_tries = int(tp.cfg().get("backfill_attempts", 6))
        while todo:
            run_daily_outbound_autopilot(now=now, smtp_factory=smtp_factory, sleep=sleep, picked=todo)
            sent_ids = {x["lead_id"] for x in campaign.log if x.get("status") == "sent"}
            cand = todo[-1] if todo[-1] in candidates else None
            attempts += 1 if cand is not None else 0
            if cand is not None and cand["lead_id"] in sent_ids:
                opener = cand
                break
            if cand is not None:
                entry = next((x for x in reversed(campaign.log)
                              if x.get("lead_id") == cand["lead_id"] and x.get("status") != "sent"), None)
                if entry is None:
                    break                                 # never tried (a stop or a fatal Gmail error came first): no skip
                why = str(entry.get("reason") or "")
                with session_scope() as s:
                    code = tp.reason_code(why)
                    tp.count_skip(s, code, now=now)
                    if code not in tp.TRANSIENT_CODES:        # a card-specific refusal keeps the card out of today's picks
                        tp.remember_skip(s, cand["lead_id"], now, code)
                if (code in tp.TRANSIENT_CODES or "limit" in why or "paused" in why or "quiet hours" in why
                        or getattr(campaign, "message", "").startswith(("Stopped", "Gmail daily"))):
                    break                                 # every candidate would be refused the same way: stop here
            if not rest or attempts >= max_tries:
                break
            todo = [rest.pop(0)]
            campaign.total += 1
    finally:
        campaign.running = False
        campaign.finished_at = datetime.now().isoformat(timespec="seconds")
    opened = int(opener is not None)
    nudged = sum(1 for c in followups if c["lead_id"] in sent_ids)
    with session_scope() as s:
        ai = 0
        if opened:
            cold_guard.note_cold_send(s, now, who="opener")
            # the opener went out with Claude's pre-written body (job C) when it still passes the copy rules
            from engine.agent_outreach import prewritten_body
            ld = s.get(Lead, opener["lead_id"])
            ai = int(ld is not None and prewritten_body(ld) is not None)
        row = s.get(SwarmState, DAILY_KEY)
        if row is None:
            row = SwarmState(key=DAILY_KEY, value_json={})
            s.add(row)
        ai_today = int(state.get("ai_openers") or 0) + ai
        row.value_json = {**state, "sent_total": sent_today + opened, "nudges": int(state.get("nudges") or 0) + nudged,
                          "ai_openers": ai_today, "limit": limit, "last": t.isoformat(timespec="seconds")}
    if not opened and not nudged:
        last_drip_skip = "all_refused" if attempts else "nothing_sent"
    return {"started": True, "sent": opened + nudged, "openers": opened, "followups": nudged,
            "openers_today": sent_today + opened, "openers_ai_today": ai_today, "yielded": int(yielded),
            "refused": attempts - opened, "message": campaign.message}


_PICKS: dict[str, Any] = {}


def reset_pick_cache() -> None:
    _PICKS.clear()


def _drip_picks(session: Session, limit: int, now: datetime | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """pick_cards, reusing this process's last deck picks for `pick_cache_minutes` inside a desk run (live clock only:
    a test or a replay passes `now` and always builds fresh). Cards already sent or refused leave the cache."""
    import time as _t
    if now is not None or not tp.enabled():
        return pick_cards(session, limit, now)
    ttl = float(tp.cfg().get("pick_cache_minutes", 20)) * 60
    key = now_eastern(None).date().isoformat()
    hit = _PICKS.get("v")
    if hit and hit["day"] == key and _t.monotonic() - hit["at"] < ttl and hit["limit"] >= limit:
        gone = tp.skipped_leads(session, None) | _contacted_since(session, hit["stamp"])
        # a card picked before a lock was set (a note locked the deal or the address meanwhile) is checked again now
        left = [c for c in hit["picked"] if c["lead_id"] not in gone and not card_locked(session, c)]
        if any(c["kind"] not in ("followup", "touch2") for c in left):
            return left[:limit], hit["skipped"]
    picked, skipped = pick_cards(session, limit, now)
    _PICKS["v"] = {"day": key, "at": _t.monotonic(), "limit": limit, "picked": list(picked), "skipped": skipped,
                   "stamp": now_eastern(None)}
    return picked, skipped


def _contacted_since(session: Session, stamp: datetime) -> set[int]:
    return {int(i) for (i,) in session.execute(select(Interaction.lead_id).where(
        Interaction.occurred_at >= stamp, Interaction.channel.in_(("email_smtp", "email_gmail", "email"))).distinct())}


def send_custom_reply(session: Session, lead_id: int, text: str, *, subject: str | None = None,
                      price: float | None = None, now: datetime | None = None, smtp_factory: Any = None,
                      allow_over_walkaway: bool = False, to: str | None = None,
                      cc: list[str] | None = None, attachments: list[str] | None = None) -> dict[str, Any]:
    """`/reply <house> <what to say>`: the operator's own words, in the agent's thread, from Gmail, logged.

    The signature, mailing address and opt-out are added when missing (CAN-SPAM); price=N attaches the 1-page
    offer at N through the normal LOI gates and logs it as an offer. `to`: another address in the same thread
    (2026-11-04: "please contact Geri, who I've CC'd": the answer goes to the colleague, still threaded on the agent's
    message)."""
    from engine.contracts import ContractBlocked, generate
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ApprovalError(f"lead {lead_id} not found")
    agent = ao.agent_contact(lead)
    if agent is None:
        raise ApprovalError("no listing agent on this lead (or they asked to stop)")
    v = lead.property.current_valuation if lead.property else None
    walk = float(v.mao_aggressive) if v is not None and v.mao_aggressive else None
    if price and walk and price > walk and not allow_over_walkaway:
        # The unattended desk agent can't be talked above the walk-away; only the operator can (--over-walkaway).
        raise ApprovalError(f"{hc.money(price)} is above your walk-away ({hc.money(walk)}): not sent")
    thread = reply_thread(session, lead_id)
    op = hc.operator()
    body = text.strip()
    if hc.conversational():
        # a live thread (operator 2026-11-14): signed like a person, no postal / opt-out block; a priced answer carries
        # one who's-buying line (the attached LOI has the full disclosure)
        from engine import deal_locks as dl
        sig = hc.signature_lines(op)
        last = body.splitlines()[-1].strip() if body else ""
        if sig and op["first"] and last.lower() == op["first"].strip().lower():
            sig = sig[1:]
            body += ("\n" + "\n".join(sig)) if sig else ""
        elif not (op["phone"] and op["phone"] in body):
            body += "\n\nThanks,\n" + "\n".join(sig)
        if price and hc.net_to_seller_on() and not _says_net_to_seller(body):
            body += "\n\n" + hc.net_to_seller_line()      # operator 2026-11-17: on every priced e-mail
        if price and not re.search(r"not assignable|assign|designate", body, re.I):
            body += "\n\n" + dl.short_disclosure(session, lead_id, op["company"])
    elif op["postal"] and op["postal"] not in body:
        sig, gap = hc.signature_lines(op), "\n\n"
        # Text already signed with the first name ("Thanks,\nMaharsh") keeps one: no "Maharsh / Maharsh" (2026-11-05)
        last = body.splitlines()[-1].strip() if body else ""
        if sig and op["first"] and last.lower() == op["first"].strip().lower():
            sig, gap = sig[1:], "\n"
        foot = list(hc.footer_lines(op))
        from engine import deal_locks as dl
        if price and dl.direct_buyer(session, lead_id) and not re.search(r"not assignable", body, re.I):
            # the money partner buys directly (no assignment): the line names the buyer on the contract
            foot.insert(0, dl.disclosure(session, lead_id, op["company"] or op["name"]))
        elif price and not dl._assignable(session, lead_id) and not re.search(r"not assign", body, re.I):
            # Pennsylvania (Act 52 of 2024): a direct purchase, never assigned
            foot.insert(0, dl.disclosure(session, lead_id, op["company"] or op["name"]))
        elif price and not re.search(r"assign", body, re.I):
            # a priced reply written in the chat carries the same investor / may-assign line as the first offer's
            # Offer Summary (CFA: nothing hidden; the attached LOI says it too)
            foot.insert(0, hc.investor_disclosure(op["company"] or op["name"], hc.lead_state_of(session, lead_id)))
        if price and hc.net_to_seller_on() and not _says_net_to_seller(body):
            foot.insert(0, hc.net_to_seller_line())
        body += gap + "\n".join(sig) + "\n\n" + "\n".join(foot)
    waiting = waiting_reply(session, lead_id)
    to = (to or "").strip().lower() or \
        (waiting.from_email if waiting is not None and waiting.from_email else None) or agent.email
    if not to:
        raise ApprovalError("no e-mail address for this agent")
    base = _base_packet(session, lead, agent)
    files: dict[str, str] = {}
    warnings: list[str] = []
    if price:
        try:
            g = generate(session, lead, "loi", price=price)
            files = {p.suffix.lstrip("."): str(p) for p in g.paths}
        except ContractBlocked as exc:
            warnings.extend(exc.reasons)
    subj = (subject or "").strip() or ((thread or {}).get("subject")) or f"Re: {base.subject}"
    packet = replace(base, kind="offer" if price else "followup", subject=subj, email_body=body, agent_email=to,
                     loi_files=files, anchor=price or base.anchor, cc=list(cc or []))
    session.commit()
    try:
        mid = ao.deliver(packet, session=session, now=now, smtp_factory=smtp_factory, engaged=True,
                         in_reply_to=(thread or {}).get("message_id"), references=(thread or {}).get("references"),
                         **({"attachments": attachments} if attachments else {}))
    except (RuntimeError, OSError, smtplib.SMTPException) as exc:
        raise ApprovalError(f"Gmail didn't send it: {exc}") from exc
    lid, cid = lead.id, agent.id

    def _record() -> None:
        if price:
            ao.record_sent(session, lead, packet, "email_smtp", now, message_id=mid, engaged=True)
        else:
            when = now_eastern(now)
            session.add(Interaction(lead_id=lid, contact_id=cid, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT",
                                    notes=subj, next_followup_at=ao.followup_time(now), email_message_id=mid,
                                    debrief_json={"packet": {"kind": "reply"}, "engaged": True}, occurred_at=when))
            lead.last_contact_at, lead.next_followup_at = when, ao.followup_time(now)
        resolve_open_replies(session, lid, "answered with your own words (/reply)")

    def _minimal() -> None:
        ao.minimal_send_record(session, lead_id=lid, contact_id=cid, message_id=mid, subject=subj,
                               kind=packet.kind, engaged=True, now=now)
        resolve_open_replies(session, lid, "answered with your own words (/reply)")

    # The e-mail is out: its full record is written in one savepoint and committed, so a failure in the record (or a later
    # failure in the same note item) never erases that it went (a minimal record keeps at least the Message-ID).
    ao.persist_sent(session, _record, _minimal)
    return {"lead_id": lead.id, "to": to, "subject": subj, "threaded": bool(thread), "price": price,
            "loi_attached": bool(files.get("pdf")), "warnings": warnings}


# -- connection test ----------------------------------------------------------------------------------------------
def test_connection(*, send_to_self: bool = False, smtp_factory: Any = None) -> dict[str, Any]:
    """Sign in to smtp.gmail.com and imap.gmail.com with the saved credentials (My Setup / .env); nothing is sent
    unless send_to_self (a two-line note to your own address). Each side reports ok + the plain reason."""
    from email.message import EmailMessage
    creds = credentials()
    if creds is None:
        msg = "No Gmail address / app password saved yet: open ⚙️ My Setup."
        return {"ok": False, "account": "", "smtp": {"ok": False, "detail": msg}, "imap": {"ok": False, "detail": msg}}
    user, pw = creds
    out: dict[str, Any] = {"account": user}
    try:
        with (smtp_factory or ao.smtp_connection)() as smtp:
            smtp.login(user, pw)
            detail = "signed in to smtp.gmail.com"
            if send_to_self:
                note = EmailMessage()
                note["From"], note["To"], note["Subject"] = sender_address(user), user, "Wholesale Cockpit: Gmail test"
                note["Message-ID"] = ao.new_message_id()
                note.set_content("This is the dashboard checking that it can send from your Gmail. Nothing to do.")
                smtp.send_message(note)
                detail += f" and sent a test note to {user}"
        out["smtp"] = {"ok": True, "detail": detail}
    except Exception as exc:                              # noqa: BLE001 - report every failure in plain words
        out["smtp"] = {"ok": False, "detail": explain(exc, user)}
    try:
        with Mailbox(user, pw) as mb:
            out["imap"] = {"ok": True, "detail": f"inbox opened read-only (UIDVALIDITY {mb.uidvalidity})"}
    except GmailError as exc:
        out["imap"] = {"ok": False, "detail": str(exc)}
    except Exception as exc:                              # noqa: BLE001
        out["imap"] = {"ok": False, "detail": explain(exc, user, "imap.gmail.com")}
    out["ok"] = out["smtp"]["ok"] and out["imap"]["ok"]
    return out


# -- background poller --------------------------------------------------------------------------------------------
class _Poller:
    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.event = threading.Event()
        self.last: dict[str, Any] = {}
        self.next_at: datetime | None = None
        self.running = False

    def minutes(self) -> float:
        return max(1.0, float(_cfg().get("poll_minutes", 5)))

    def run_once(self) -> dict[str, Any]:
        self.running = True
        try:
            result = poll_gmail_replies()
        except GmailError as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception as exc:                          # noqa: BLE001 - the loop must survive anything
            log.exception("gmail autopilot poll failed")
            result = {"ok": False, "error": f"inbox check failed: {exc}"}
        finally:
            self.running = False
        self.last = {**result, "at": datetime.now().isoformat(timespec="seconds")}
        return self.last

    def _loop(self) -> None:
        self.next_at = datetime.now() + timedelta(seconds=20)
        self.event.wait(20)
        while True:
            self.event.clear()
            if configured()[0]:
                self.run_once()
            self.next_at = datetime.now() + timedelta(minutes=self.minutes())
            self.event.wait(self.minutes() * 60)

    def start(self) -> None:
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, name="gmail-autopilot-poll", daemon=True)
            self.thread.start()

    def kick(self) -> None:
        """Check now (the 📥 button, the end of a batch)."""
        if self.thread is not None and self.thread.is_alive():
            self.event.set()
        else:
            threading.Thread(target=self.run_once, name="gmail-autopilot-check", daemon=True).start()


poller = _Poller()


def start_background() -> bool:
    """Called by `manage.py server`: the loop always runs and idles until My Setup has the Gmail app password."""
    if not _cfg().get("enabled", True):
        return False
    poller.start()
    return True


# -- the simple home ----------------------------------------------------------------------------------------------
def _kmoney(v: float | None) -> str:
    if not v:
        return "?"
    return f"${v / 1e6:.2f}M" if v >= 1e6 else f"${round(v / 1000):,}K"


def light(row: InboundReply) -> dict[str, Any]:
    an = row.analysis_json or {}
    n = an.get("numbers") or {}
    verdict = row.verdict or "INFO"
    if verdict == "GREEN" and n.get("counter"):
        text, profit = f"🟢 DEAL WORKS AT {_kmoney(n['counter'])} — Your Est. Profit: {hc.money(n.get('fee_at_counter'))}", \
            n.get("fee_at_counter")
    elif verdict == "GREEN":
        text, profit = "🟢 STILL AVAILABLE — SEND YOUR OFFER", None
    elif verdict == "YELLOW":
        text, profit = (f"🟡 COUNTER AT {_kmoney(n.get('our_counter'))} — Your Est. Profit: "
                        f"{hc.money(n.get('fee_at_our_counter'))}"), n.get("fee_at_our_counter")
    elif verdict == "RED":
        their = f"THEIR {_kmoney(n['counter'])} IS PAST YOUR MAX — " if n.get("counter") else ""
        text, profit = f"🔴 {their}HOLD AT {_kmoney(n.get('our_counter'))}", n.get("fee_at_our_counter")
    else:
        text, profit = f"ℹ️ {row.headline or 'Read it and answer'}", None
    return {"verdict": verdict, "text": text, "profit": profit}


def reply_json(session: Session, row: InboundReply) -> dict[str, Any]:
    from engine import compliance
    from engine.scripts import lead_facts
    lead = session.get(Lead, row.lead_id) if row.lead_id else None
    f = lead_facts(lead) if lead else {}
    agent = session.get(Contact, row.contact_id) if row.contact_id else None
    phone = None
    if agent is not None and agent.phone and compliance.classify_number(session, agent.phone, b2b=True) != "dnc":
        phone = {"tel": agent.phone, "display": format_phone(agent.phone)}
    an = row.analysis_json or {}
    return {"id": row.id, "lead_id": row.lead_id, "status": row.status, "address": f.get("address"),
            "town": f.get("town"), "agent": row.from_name or (agent.name if agent else None), "from": row.from_email,
            "phone": phone, "received_at": row.received_at.isoformat() if row.received_at else None,
            "subject": row.subject, "text": (row.body_text or "")[:1500], "match": row.match_method,
            "light": light(row), "headline": row.headline, "note": row.note,
            "reply_subject": reply_subject(row.subject), "reply_text": an.get("reply_text") or "",
            "actions": an.get("actions") or [], "warnings": an.get("warnings") or [],
            "numbers": {k: (an.get("numbers") or {}).get(k) for k in ("counter", "buyer_max", "mao_walkaway",
                                                                     "fee_at_counter", "our_counter",
                                                                     "fee_at_our_counter", "opening_offer")},
            "price": row.price, "lead_url": f"#/lead/{row.lead_id}" if row.lead_id else None,
            # The plain Touch 2 offer fits this reply too ("Yes. Attorney", "available, what's your number?").
            "offer_ok": bool(lead and not row.counter_amount and set(row.intents_json or [])
                             <= {"AVAILABLE", "UNDER_CONTRACT", "QUESTION"}),
            "loi": bool((row.price and row.verdict in ("GREEN", "YELLOW", "RED")
                         and "UNDER_CONTRACT" not in (row.intents_json or []))
                        or ("AVAILABLE" in (row.intents_json or []) and not row.counter_amount
                            and row.verdict == "GREEN")),
            "send_after": row.send_after.isoformat() if row.send_after else None}


def status(session: Session, now: datetime | None = None) -> dict[str, Any]:
    from engine import autopilot
    today = datetime.combine(now_eastern(now).date(), datetime.min.time())
    smtp_today = select(func.count(Interaction.id)).where(Interaction.channel == "email_smtp",
                                                          Interaction.occurred_at >= today)
    emails = int(session.scalar(smtp_today) or 0)
    offers = int(session.scalar(smtp_today.where(Interaction.outcome == ao.SENT_OUTCOME)) or 0)
    replies = int(session.scalar(select(func.count(InboundReply.id)).where(
        InboundReply.received_at >= today, InboundReply.status.not_in(("auto_reply", "bounce")))) or 0)
    waiting = list(session.scalars(select(InboundReply).where(InboundReply.status == "needs_approval")
                                   .order_by(InboundReply.received_at.desc()).limit(25)))
    queued = list(session.scalars(select(InboundReply).where(InboundReply.status.in_(("auto_queued", "sending")))
                                  .order_by(InboundReply.send_after).limit(10)))
    handled = list(session.scalars(select(InboundReply).where(InboundReply.status.in_(HANDLED_STATUSES))
                                   .order_by(InboundReply.resolved_at.desc()).limit(8)))
    ok, why = configured()
    st = _state(session)
    nxt = poller.next_at
    return {"configured": ok, "why": "" if ok else why, "account": (credentials() or ("", ""))[0],
            "send_window_open": in_send_hours(now), "send_hours": send_hours_text(),
            "auto_send_touch2": bool(_cfg().get("auto_send_touch2", True)),
            "goal": autopilot.daily_goal(),
            "sent_24h": ao.sent_last_24h(session, now),
            "daily_email_limit": tp.cold_limit(),
            "today": {"emails_sent": emails, "replies_found": replies, "offers_delivered": offers},
            "poll": {"running": poller.running, "last": poller.last, "last_poll": st.get("last_poll"),
                     "next_at": nxt.isoformat(timespec="seconds") if nxt else None,
                     "minutes": poller.minutes(), "background": poller.thread is not None and poller.thread.is_alive()},
            "campaign": campaign.to_json(),
            "action_needed": [reply_json(session, r) for r in waiting],
            "queued": [reply_json(session, r) for r in queued],
            "handled": [reply_json(session, r) for r in handled]}


# -- swarm agent --------------------------------------------------------------------------------------------------
class GmailRepliesAgent(BaseAgent):
    """`python -m swarm.orchestrator run gmail_replies` (and the daemon, every 5 minutes): one inbox check."""
    name = "gmail_replies"
    description = "Gmail inbox (read-only): agent replies -> negotiator -> auto Touch 2 / Action Needed"

    def run(self, ctx: AgentContext) -> None:
        ok, why = configured()
        if not ok:
            ctx.note(f"Gmail autopilot skipped: {why}")
            return
        r = poll_gmail_replies()
        ctx.records_processed += int(r.get("checked") or 0)
        for k in ("matched", "auto_queued", "needs_approval", "opted_out", "bounce", "sent"):
            if r.get(k):
                ctx.bump(k, int(r[k]))
        if not r.get("ok"):
            ctx.error(str(r.get("error")))
