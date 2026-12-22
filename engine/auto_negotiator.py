"""Five-mailbox reply engine: a deterministic reply classifier, a vetted template arsenal, an approval queue and a strictly allow-listed first-reply auto-qualifier.

Zero model calls, zero paid API: everything here is regular expressions, templates and the same Gmail IMAP / SMTP logins the national sender already uses
(scripts/national_autopilot.py: `primary`, `pool1` .. `pool4`). It exists so that a reply that lands in ANY of the five mailboxes is read, classified and either
answered (the one narrow case) or put in front of the operator with a ready draft, instead of being copied and pasted between mailboxes by hand.

Layers
  1. scripts/mail_hub.py        the CLI: inbox / thread / reply / draft cleanup / approvals / auto-qual (it uses `send_reply` below, which runs every gate)
  2. this module                classify(), the templates, the approvals file, run_once() (the daemon starts `mail_hub.py --auto-run` every few minutes)
  3. the approval queue         data/overnight_drops/pending_reply_approvals.json (local suggested reply and approval status)

What may go out BY ITSELF (mode `live`, never in the default `shadow_approval` mode): ONE price-free discovery reply to a listing agent we cold-wrote on Track 2, from the
mailbox that wrote to them, only when ALL of these hold: the sender is a known Track-2 recipient (never a buyer / partner), the state is in AUTO_STATES, the reply is a simple
positive availability / "make an offer" message with no price, counter, question, attachment, contract / pending / sold word, assignment or proof-of-funds objection, lien /
title word, hostility or opt-out, it is not from the Spam folder, the thread has no autonomous reply yet (MAX 1, so it can never loop), the operator has not written to them
since, a 12-25 minute human-paced delay has passed, no newer message from them has arrived, and every send-time gate passes (state gate incl. Indiana's statutory sentence and
Michigan's holding-out words, copy lint, price-free, mailbox cap and pause, 3-minute gap, 8 AM-8 PM ET reply window, any day).

Everything else (a price, a counter, an attachment, a buyer, "no assignments", a proof-of-funds ask, under contract, an opt-out, anything ambiguous) is classified into a named scenario,
gets the matching vetted template (never an invented number or an uncontracted address) and waits for the operator. Nothing here ever negotiates a price.
"""
from __future__ import annotations

import contextlib
import email
import email.policy
import email.utils
import imaplib
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Iterable

from engine.deal_priority import reply_weight
from engine import telemetry as tm                                  # immutable event ledger (stdlib only; record() never raises)
from engine import conversation                                    # v6.6: one memory per person; may_send is the one gate
SALVAGE_DRAIN_V78 = True                                           # v7.8: drain non-offer SALVAGE threads even when cold daily_cap is full

ROOT = Path(__file__).resolve().parents[1]

# -- settings -----------------------------------------------------------------------------------------------------------------------
AUTO_STATES = frozenset({"MI", "OH", "IN", "TX", "TN", "AL", "WI", "MS", "NC"})       # non-barred states for automated replies (state gate still checks each one)
DELAY_MINUTES = (0.0, 0.5)                                            # near-instant reply dispatch on the next 2-minute loop
SHADOW_HOURS = 24                                                     # a shadow-mode entry waits this long, then expires
REPLY_CAP_24H = 50                                                    # replies one mailbox may send in a rolling 24 hours
REPLY_GAP_SECONDS = 90                                                # spacing between this mailbox's outbound replies
P0_P1_FAST_LANE = True                                                # v7.6: Priority 0 UC buyers & Priority 1 live-session replies bypass cold pacing
WAKE_HOLD_BYPASS_WARM = True                                          # v7.7: wake settling pause only holds cold blasts, never live warm replies
LOOKBACK_DAYS = 3
BASELINE_HOURS = 336                                                  # first pass covers last 14 days
AUTO_MAX_AGE_HOURS = 336                                              # threads up to 14 days old remain eligible for autonomous reply
HUMAN_HOURS = ((0, 0), (24, 0))                                       # 24/7 replies across all mailboxes
MAX_PENDING_TRIES = 3
ALERT_TAG = "[APPROVE-REPLY"
RECEIPT_TAG = "[AUTO-QUAL-SENT]"
ET_NAME = "America/New_York"

LLM_MODES = ("off", "shadow", "price_free_live", "priced_live")      # control file key `llm_mode` (engine/ai_negotiator.py): shadow is the default, so nothing is sent until the operator flips it
LLM_MODE_DEFAULT = "shadow"

SCENARIOS = ("AUTO_QUAL", "PRICE_REQUEST", "PRICE_FLOOR", "ATTACHMENT_RECEIVED", "BUYER_REPLY", "NO_ASSIGNMENTS", "POF_REQUEST", "UNDER_CONTRACT", "TITLE_LIEN", "OPT_OUT",
             "AMBIGUOUS", "STATE_HOLD", "SPAM_FOLDER", "COURTESY_CLOSE", "TITLE_ADMIN")


def drops() -> Path:
    return Path(os.environ.get("NATIONAL_AUTOPILOT_DROPS") or ROOT / "data" / "overnight_drops")


def approvals_path() -> Path:
    return drops() / "pending_reply_approvals.json"


def state_path() -> Path:
    return drops() / "auto_negotiator_state.json"


def control_path() -> Path:
    return drops() / "auto_negotiator_control.json"


def _na() -> Any:
    """The national sender's module (its IMAP / SMTP, state gate, caps and logs). Imported lazily: the daemon starts this engine as a separate process."""
    from core.script_loader import load                         # noqa: PLC0415 - thread-safe (v5.6: SMS worker threads)
    return load("national_autopilot")


def _et(now: datetime) -> datetime:
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo(ET_NAME))


# -- control (shadow / live) ---------------------------------------------------------------------------------------------------------
def control() -> dict[str, Any]:
    raw = _na().read_json(control_path(), {})
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode") if raw.get("mode") in ("live", "full_autonomous") else "shadow_approval"
    llm = raw.get("llm_mode") if raw.get("llm_mode") in LLM_MODES else LLM_MODE_DEFAULT
    return {"enabled": raw.get("enabled", True) is not False, "mode": mode, "set": raw.get("set"), "llm_mode": llm, "llm_mode_set": "llm_mode" in raw and raw.get("llm_mode") in LLM_MODES}


def _write_control(**changes: Any) -> dict[str, Any]:
    na = _na()
    with na.file_lock("auto_negotiator_control"):
        raw = na.read_json(control_path(), {})
        raw = raw if isinstance(raw, dict) else {}
        ctl = {"enabled": raw.get("enabled", True) is not False, "mode": raw.get("mode") or "shadow_approval", "set": raw.get("set"),
               **({"llm_mode": raw["llm_mode"]} if raw.get("llm_mode") in LLM_MODES else {}), **changes}
        na.atomic_write_json(control_path(), ctl)
        return ctl


def set_mode(mode: str) -> dict[str, Any]:
    if mode not in ("live", "shadow_approval", "full_autonomous"):
        raise ValueError("mode must be live, shadow_approval or full_autonomous")
    return _write_control(enabled=True, mode=mode, set=_na().utc_iso())


def set_llm_mode(mode: str) -> dict[str, Any]:
    """off | shadow | price_free_live | priced_live. The LLM engine runs only while the control mode is full_autonomous; this key decides what it may DO with a decision."""
    if mode not in LLM_MODES:
        raise ValueError(f"llm_mode must be one of {', '.join(LLM_MODES)}")
    return _write_control(llm_mode=mode, set=_na().utc_iso())


def _imap_search_token(value: str) -> str:
    """Use a printable ASCII substring of the original header for server search."""
    anchor = max((part.strip() for part in re.findall(r"[ -~]+", value)), key=len, default="")
    if not anchor or (not value.isascii() and len(anchor) < 3):
        return ""
    return '"' + anchor.replace("\\", "\\\\").replace('"', '\\"') + '"'


# -- inbound messages ----------------------------------------------------------------------------------------------------------------
@dataclass
class Attachment:
    filename: str
    ctype: str
    size: int
    inline: bool = False
    data: bytes | None = field(default=None, repr=False)


@dataclass
class Inbound:
    mailbox: str                       # "primary" / "pool1" ..
    folder: str                        # "inbox" / "spam"
    uid: int
    message_id: str
    sender: str
    sender_name: str
    subject: str
    date: datetime
    text: str
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)
    reply_to: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    bulk: bool = False
    auto: bool = False
    bounce: bool = False
    voice: bool = False
    own: bool = False
    cc: list[str] = field(default_factory=list)
    recipients: list[str] = field(default_factory=list)

    @cached_property
    def property_attachments(self) -> list[Attachment]:
        from engine.media_analyzer import property_attachments
        return property_attachments(self.attachments)

    @property
    def human(self) -> bool:
        return not (self.bulk or self.auto or self.bounce or self.voice or self.own)

    @property
    def thread_root(self) -> str:
        return (self.references[0] if self.references else self.in_reply_to) or self.message_id


_NOREPLY = re.compile(r"(?i)(?:^|[._-])(?:no-?reply|do-?not-?reply|donotreply|notifications?|newsletter|mailer|marketing|alerts?|updates?|news|digest|bounce)(?:[._@-]|$)")
_AUTO_SUBJECT = re.compile(r"(?i)\b(?:out of office|automatic reply|auto-?reply|autoreply|vacation|away from (?:my )?(?:desk|office)|undeliverable|delivery status notification|mail delivery)\b")
_DSN_SENDER = re.compile(r"(?i)^(?:mailer-daemon|postmaster)@")
_VOICE_SENDER = re.compile(r"(?i)(?:@txt\.voice\.google\.com$|^voice-noreply@google\.com$)")


def body_text(msg: email.message.Message) -> str:
    """The message text: the plain part, or the HTML part with its tags removed when the plain part is empty (some clients send a blank plain part)."""
    text = ""
    for kind in ("plain", "html"):
        try:
            part = msg.get_body(preferencelist=(kind,))
            got = part.get_content() if part else ""
        except Exception:                                        # noqa: BLE001 - truncated MIME is fine
            got = ""
        if got and got.strip():
            text = got
            break
    if not text.strip():
        for p in msg.walk():
            if p.get_content_maintype() == "text":
                with contextlib.suppress(Exception):
                    text += p.get_payload(decode=True).decode("utf-8", "replace")
    if "<html" in text.lower() or re.search(r"(?i)</?(?:p|div|br|span|b)\b", text):
        text = re.sub(r"(?is)<(?:style|script).*?</(?:style|script)>", " ", text)
        text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text, flags=re.I)
        text = re.sub(r"""(?is)<a\b[^>]*\bhref\s*=\s*["'](https://[^"']+)["'][^>]*>(.*?)</a>""", r"\2 \1 ", text)
        text = re.sub(r"<[^>]+>", " ", text)
    return text


def _attachments(msg: email.message.Message, keep_data: bool) -> list[Attachment]:
    out: list[Attachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        disp = str(part.get("Content-Disposition") or "").lower()
        ctype = part.get_content_type()
        if not name and not disp.startswith("attachment") and not (part.get_content_maintype() == "image" and part.get("Content-ID")):
            continue
        if ctype in ("text/plain", "text/html") and not name:
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:                                        # noqa: BLE001
            data = b""
        out.append(Attachment(name or f"attachment.{ctype.rpartition('/')[2]}", ctype, len(data),
                              inline=disp.startswith("inline") or (not disp and bool(part.get("Content-ID"))), data=data if keep_data else None))
    return out


def parse_inbound(raw: bytes, mailbox: str, folder: str, uid: int, *, own_addresses: Iterable[str] = (), keep_data: bool = False) -> Inbound:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, sender = email.utils.parseaddr(str(msg.get("From") or ""))
    sender = sender.lower()
    subject = str(msg.get("Subject") or "")
    try:
        when = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        when = datetime.now(timezone.utc)
    refs = re.findall(r"<[^>]+>", str(msg.get("References") or ""))
    own = {a.lower() for a in own_addresses}
    local = sender.partition("@")[0]
    bulk = bool(msg.get("List-Unsubscribe")) or str(msg.get("Precedence") or "").lower() in ("bulk", "list", "junk") or bool(_NOREPLY.search(local))
    auto = bool(_AUTO_SUBJECT.search(subject)) or str(msg.get("Auto-Submitted") or "no").lower().startswith("auto")
    bounce = bool(_DSN_SENDER.match(sender)) or bool(re.search(r"(?i)delivery status notification|undeliverable|mail delivery (?:failed|subsystem)", subject))
    return Inbound(mailbox=mailbox, folder=folder, uid=int(uid), message_id=str(msg.get("Message-ID") or "").strip(), sender=sender, sender_name=name or "",
                   subject=subject, date=when.astimezone(timezone.utc), text=body_text(msg),
                   cc=[a.lower() for _,a in email.utils.getaddresses(msg.get_all("Cc", [])) if a and a.lower() not in own and a.lower() != sender],
                   recipients=[a.lower() for _,a in email.utils.getaddresses(msg.get_all("To", []) + msg.get_all("Cc", [])) if a], in_reply_to=str(msg.get("In-Reply-To") or "").strip(), references=refs,
                   reply_to=email.utils.parseaddr(str(msg.get("Reply-To") or ""))[1].lower(), attachments=_attachments(msg, keep_data), bulk=bulk, auto=auto,
                   bounce=bounce, voice=bool(_VOICE_SENDER.search(sender)), own=sender in own)


# -- classification (deterministic) --------------------------------------------------------------------------------------------------
_SIGNOFF = re.compile(r"(?im)^[ \t]*(?:thanks|thank you|thx|best|best regards|regards|sincerely|warm regards|kind regards|cheers|respectfully|talk soon|have a great day)[,!. \t]*$|^--[ \t]*$")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_URL = re.compile(r"(?i)https?://\S+|www\.\S+|\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ADDRESS = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9'.-]+\s+){0,3}(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Pl|Place|Way|Ter|Terrace|Cir|Circle|Hwy|Pkwy)\b\.?", re.I)
_NOISE = re.compile(r"(?i)\b(?:lic(?:ense)?|mls|nmls|dre|id|bre)\s*#?\s*:?\s*[a-z]{0,3}\d[\w-]*|#\s?\d+|\b\d{5}(?:-\d{4})?\b|\b(?:19|20)\d{2}\b|\b\d{1,2}:\d{2}\b")

_OPT_WORDS = re.compile(r"(?im)\b(?:stop|spam|harass\w*|unsolicited|lawyer|attorney general|legal action|sue you|cease and desist|report you|do not (?:contact|e-?mail|call|text|write)|"
                        r"don'?t (?:contact|e-?mail|call|text|write)|remove me|unsubscribe|opt[- ]?out|take me off|scam|fraud|illegal|never contact|leave me alone|"
                        r"not interested|no thanks|no thank you|wrong person|wrong number|block(?:ed)? you)\b|^\W*(?:no more|cancel|quit|end|stopall|revoke)\W*$")
# v8.2.17: "contingency" alone is a contract TERM ("the loan contingency stays in"), never a status; "contingent" still is. "Off-market" before
# deals / options / properties is someone offering inventory, not this listing going off the market.
_UNDER_CONTRACT = re.compile(r"(?i)\b(?:under contract|pending|contingent\b(?!\s+(?:on|upon)\s+(?:(?:your|my|our|the buyer|a|an|the)\s+)?(?:inspection|financing|loan|mortgage|appraisal|cash|buyer))|accepted (?:an )?offer|has an offer|have an offer|multiple offers|(?<!being\s)(?<!be\s)sold(?!\s+as[- ]?is)|closed|"
                             r"off[- ](?:the[- ])?market(?![- ](?:deals?|options?|propert\w*|listings?|opportunit\w*|inventory|houses?|homes?|leads?|stuff))|"
                             r"withdrawn|expired|back-?up|attorney(?: review)?|in review|taken|no longer)\b")
_NO_ASSIGN = re.compile(r"(?i)\b(?:no assign\w*|assignments?|wholesal\w*|double[- ]?clos\w*|cash only|no (?:contract )?flip\w*|end[- ]buyer|assignable)\b")
_POF = re.compile(r"(?i)\b(?:proof of funds|pof|emd|earnest|deposit|pre-?approv\w*|lender letter|bank statement|funds|financing)\b")
# v8.2.17: a title company's or agent's paperwork about a release / refund / escrow is administration, not a proof-of-funds ask: mutual release,
# escrow instructions, disbursement, EMD refund steps, the title file. The operator answers it (never automated: it touches a contract and money).
_TITLE_ADMIN = re.compile(r"(?i)\b(?:mutual release|release (?:form|of (?:any )?(?:earnest|escrow|deposit|contract|emd))|cancellation (?:form|notice|addendum)|"
                          r"signed termination|refund status|duplicate emails?|"
                          r"escrow (?:instructions?|agreement|acceptance|receipt|officer|agent)|disburs\w*|(?:emd|earnest money|deposit) (?:refund|release|return)|"
                          r"refund (?:of )?(?:the )?(?:emd|earnest|deposit)|title (?:file|order|commitment|search|opened|officer|processor)|closing (?:file|instructions)|"
                          r"wire instructions|settlement statement|alta|hud-?1|closing disclosure)\b")
_INCOMING_JV_PITCH = re.compile(r"(?i)\b(?:proposed jv terms|please share your (?:exact )?(?:\w+ )?buy box|your usa entity signs|"
                                r"no fee is due if nothing closes|private seller details wait for a written jv)\b")
_RELEASE_REFUND_PRIORITY = re.compile(r"(?i)\b(?:signed termination|release of (?:any )?(?:emd|earnest|escrow|deposit|contract)|"
                                      r"refund status|mutual release|(?:emd|earnest money|deposit) (?:refund|release|return)|duplicate emails?)\b")
_POF_EXPLICIT = re.compile(r"(?i)\b(?:proof of funds|pof|bank statement|lender letter|pre-?approv\w*)\b")
TITLE_ADMIN_SPLIT = True
_TITLE = re.compile(r"(?i)\b(?:liens?|title (?:issue|problem|defect|company)|probate|foreclos\w*|short sale|bankruptcy|judgment|encumbr\w*|tax sale|quiet title|cloud)\b")
_PRICE_WORDS = re.compile(r"(?i)\b(?:asking|list(?:ed)? price|price|net|bottom line|lowest|minimum|floor|counter\w*|firm|best and final|highest and best|best offer|"
                          r"seller wants|wants at least|needs? to net|comps?|arv|appraisal|per square|per sq)\b")
# A terse invitation to make an offer ("what is your best offer?") asks for OUR number: it is the operator's decision, not a seller's price floor.
_OFFER_INVITE = re.compile(r"(?i)\b(?:what(?:['\u2019]?s| is| are)\s+(?:your|ur)\s+(?:best\s+|highest\s+)?(?:offer|number|price)|what\s+(?:can|would|will)\s+you\s+(?:offer|pay|do)|"
                           r"what\s+are\s+you\s+(?:offering|looking\s+to\s+pay)|(?:send|give)\s+(?:me\s+|us\s+)your\s+best\s+(?:offer|number))\b")
_MONEY = re.compile(r"\$\s?\d|\b\d{1,3}(?:,\d{3})+\b|\b\d{2,3}\s?[kK]\b|\b\d+(?:\.\d+)?\s?(?:k|grand|thousand|million|mil)\b|\b\d{4,7}\b")
_AVAILABLE = re.compile(r"(?im)\b(?:back on (?:the )?market|still available|is available|it['’]?s available|currently available|available|still active|is active|active|on the market|still on the market|still open)\b|"
                        r"\bmake (?:me |us )?an offer\b|\bsubmit (?:an|your) offer\b|\bsend (?:me |us )?(?:an|your) offer\b|\bwhat['’]?s your offer\b|"
                        r"\bhappy to (?:review|consider|look at)\b|\bsend (?:it|them) over\b|^\W*yes\b")
_HARD_STOP = re.compile(r"(?im)\b(?:stop (?:e-?mailing|contacting|sending|writing)|unsubscribe|remove me|do not (?:contact|e-?mail|call)|don'?t (?:contact|e-?mail|call)|not interested|take me off|leave me alone)\b|^\W*(?:no more|cancel|quit|stopall|revoke)\W*$")
_SCHEDULE = re.compile(r"(?i)\b(?:what (?:day|time)|day and time|schedule|showing|appointment|tour|walk[- ]?through|lockbox|combo)\b")
_COURTESY = re.compile(r"(?i)^\W*(?:thanks|thank you|thx|understood|understandable|sounds good|will do|noted|ok(?:ay)?|got it|great|perfect|no problem|you['’]?re welcome|"
                       r"have a (?:great|good|wonderful|nice)|best of luck|take care)\b")
_NEG_AVAILABLE = re.compile(r"(?i)\b(?:no longer available|not available|unavailable|isn['’]?t available|is not available|not active|no longer active)\b")


_ACK_PHRASE = (r"(?:thanks(?: again| for (?:letting me know|the update))?|thank you(?: very much| for (?:letting me know|the update))?|"
               r"(?:(?:that's|that is) )?good to know|sounds good|no problem|(?:i |we )?appreciate it|"
               r"understood|noted|got it|ok(?:ay)?|you're welcome)")
_POLITE_ACK = re.compile(rf"{_ACK_PHRASE}(?:[\s,.!…]+{_ACK_PHRASE})*[\s,.!…]*", re.I)
_BROKER_FOOTER_LEAD = re.compile(r"^\W*(?:(?:Texas(?: Real Estate Commission)?|TREC)\s+)?", re.I)
_OUR_PASS = re.compile(
    r"\b(?:i|we)(?:['’](?:ll|m|re)| (?:will|am|are|must|need to|have to)|(?:['’]ve| have)? decided to) "
    r"(?:going to |have to )?(?:step (?:back|aside)\b|close (?:my|our) file\b|"
    r"pass(?=$|[.!?,]| on (?:this|the)\b| at (?:that|this)\b))"
    r"|\b(?:i(?:['’]m| am)|we(?:['’]re| are)) (?:stepping (?:back|aside)|passing on (?:this|the) (?:deal|property))\b",
    re.I,
)


def short_courtesy(text: str) -> bool:
    text = re.sub(r"^\s*(?:hi|hello|hey) [^,\n]{1,40},\s*", "", text, flags=re.I)
    text = " ".join(text.replace("’", "'").split())
    return len(text) <= 100 and bool(_POLITE_ACK.fullmatch(text))


def core_text(text: str) -> str:
    """Only the sender's new words: quoted history, signature block and "Sent from my iPhone" cut off."""
    from engine.media_analyzer import BROKER_NOTICE
    na = _na()
    t = na.strip_quoted(text or "", limit=4000)
    lines = t.splitlines()
    for i, ln in enumerate(lines):
        if i > 0 and any(x.strip() for x in lines[:i]) and (_SIGNOFF.match(ln) or BROKER_NOTICE.match(_BROKER_FOOTER_LEAD.sub("", ln))):
            lines = lines[:i]
            break
    hra = _na().hra                                                   # a broker's credentials ("Short Sales and Foreclosure Resource") are not the message,
    return hra.strip_boilerplate(hra.strip_signature("\n".join(lines).strip()))   # and a legal footer is never "under contract" (v6.2 step 3f)


def scrub(core: str) -> str:
    """The core text with phone numbers, links, e-mails, license / MLS ids, ZIP codes, years and clock times removed (none of them is money)."""
    t = _URL.sub(" ", core)
    t = _ADDRESS.sub(" ", t)
    t = _PHONE.sub(" ", t)
    return _NOISE.sub(" ", t)


@dataclass
class Verdict:
    scenario: str
    auto_ok: bool
    reasons: list[str]
    core: str = ""

    @property
    def iron(self) -> bool:
        return not self.auto_ok


def classify(inb: Inbound, *, track: str = "deal", state: str | None = None, status: str | None = None) -> Verdict:
    """One scenario per reply and whether it is eligible for the auto-qualifier. Iron-Gate (not eligible) is the default: only a clean, simple, positive
    availability / "make an offer" message from a Track-2 agent in an allowed state, with nothing else in it, is `auto_ok`."""
    from engine import deal_ledger
    from engine.outreach_policy import clean
    core = clean(core_text(inb.text))
    flat = scrub(deal_ledger.RENT.sub(" ",core))
    reasons: list[str] = []
    iron: list[tuple[str, str]] = []

    def hit(scenario: str, why: str) -> None:
        iron.append((scenario, why))
        reasons.append(why)

    from engine import text_rules as _tr                                  # v7.3: an emoji-only reply ("👍") or a tapback is never answered
    if _tr.is_reaction(core):
        return Verdict("COURTESY_CLOSE", False, ["a reaction / emoji only: nothing to answer"], core)
    from core import opt_out as _oo                                       # v6.7: "not interested in discounting" is a negotiation, not a stop
    stopish = _oo.scrub(core)
    if _OPT_WORDS.search(stopish) or na_is_opt_out(stopish) or deal_ledger.HOSTILE.search(stopish):
        hit("OPT_OUT", "opt-out / hostility / hard pass words")
    if track == "partner":
        if _INCOMING_JV_PITCH.search(core):
            hit("AMBIGUOUS", "incoming JV pitch asking for our buy box: operator reviews (not a Track 1 buyer reply)")
        else:
            hit("BUYER_REPLY", "reply from a buyer / partner (Track 1)")
    conditional = re.sub(r"(?:need(?:s)? (?:to be )?|must be |wants? (?:it )?)?under contract before[^.!?]*|(?:walkthrough|showing) before (?:a |the )?contract", "", core, flags=re.I)
    from engine import hot_reply_alerts as _hra                          # v7.4: "after we have an accepted offer" is a condition, not a contract
    conditional = _hra.strip_conditional_accept(conditional)
    if _UNDER_CONTRACT.search(conditional) or (status or "") in ("under_contract", "sold", "dead"):
        hit("UNDER_CONTRACT", "under contract / pending / sold / attorney review / backup" + (f" (thread marked {status})" if status else ""))
    if _NO_ASSIGN.search(core):
        hit("NO_ASSIGNMENTS", "assignment / wholesaler / cash-only objection")
    title_admin = TITLE_ADMIN_SPLIT and bool(_TITLE_ADMIN.search(core))
    if title_admin:
        hit("TITLE_ADMIN", "title / escrow / release paperwork: the operator answers")
    if _POF.search(core) and (not title_admin or _POF_EXPLICIT.search(core)):
        hit("POF_REQUEST", "proof of funds / deposit / financing")
    if _TITLE.search(core):
        hit("TITLE_LIEN", "lien / title / probate / foreclosure wording")
    invite = bool(_OFFER_INVITE.search(core))
    seller_price = bool(_MONEY.search(flat)) or bool(_PRICE_WORDS.search(_OFFER_INVITE.sub(" ", core)))      # the invitation's own words ("best offer") are not a seller's number
    if invite and not seller_price:
        hit("PRICE_REQUEST", "they invite our offer (\"what is your best offer?\"): the operator decides the number, nothing is drafted as a price reply")
    elif _MONEY.search(flat) or _PRICE_WORDS.search(core):
        hit("PRICE_FLOOR", "a price, number or price-negotiation word")
    real_attachments = inb.property_attachments
    if real_attachments:
        hit("ATTACHMENT_RECEIVED", "attachment: " + ", ".join(a.filename for a in real_attachments[:3]))
    if "?" in core:
        hit("AMBIGUOUS", "contains a question")
    if _SCHEDULE.search(core):
        hit("AMBIGUOUS", "a showing / scheduling / access request: the operator answers")
    if len(core) > 450:
        hit("AMBIGUOUS", "longer than a simple reply")
    positive = bool(_AVAILABLE.search(core)) and not _NEG_AVAILABLE.search(core)
    if not positive:
        hit("AMBIGUOUS", "not a plain positive availability / make-an-offer message")
    st = (state or "").upper()
    if st not in AUTO_STATES:
        hit("STATE_HOLD", f"state {st or 'unknown'} is not on the auto-reply list")
    if inb.folder == "spam":
        hit("SPAM_FOLDER", "found in the Spam folder")
    if not iron:
        return Verdict("AUTO_QUAL", True, ["simple positive availability reply, nothing else in it"], core)
    soft = {"not a plain positive availability / make-an-offer message"}
    if all(why in soft or s in ("STATE_HOLD", "SPAM_FOLDER") for s, why in iron) and "?" not in core and len(core) <= 160 and (_COURTESY.search(core) or short_courtesy(core)):
        return Verdict("COURTESY_CLOSE", False, ["a courtesy close (thanks / understood): nothing to answer"], core)
    order = {"OPT_OUT": 0, "BUYER_REPLY": 1, "UNDER_CONTRACT": 2, "NO_ASSIGNMENTS": 3, "TITLE_ADMIN": 3.5, "POF_REQUEST": 4, "TITLE_LIEN": 5, "PRICE_REQUEST": 6, "PRICE_FLOOR": 7, "ATTACHMENT_RECEIVED": 8,
             "STATE_HOLD": 9, "SPAM_FOLDER": 10, "AMBIGUOUS": 11}
    scenario = sorted((s for s, _ in iron), key=lambda s: order.get(s, 99))[0]
    if scenario == "UNDER_CONTRACT" and title_admin and _RELEASE_REFUND_PRIORITY.search(core):
        scenario = "TITLE_ADMIN"
    if scenario in ("STATE_HOLD", "SPAM_FOLDER", "AMBIGUOUS") and any(s in order and order[s] < 9 for s, _ in iron):
        scenario = sorted((s for s, _ in iron if order[s] < 9), key=lambda s: order[s])[0]
    return Verdict(scenario, False, list(dict.fromkeys(reasons)), core)


def stopped(st: dict[str, Any], address: str) -> bool:
    """On the do-not-contact list: this caller's copy, the sender's state ON DISK (another process may have just recorded a stop, incl. whole "@domain"
    entries) or the hand-kept do_not_contact.json."""
    na = _na()
    listed = {str(e).lower() for e in [*(st.get("do_not_contact") or []), *(na.load_state().get("do_not_contact") or [])]} | na.load_dnc()
    return na.dnc_hit(address, listed)


def na_is_opt_out(core: str) -> bool:
    return bool(_na().is_opt_out(core))


# -- templates (the vetted arsenal: no invented number, no uncontracted address, no claim we cannot prove) -----------------------------
def first_name(sender_name: str, fallback: str = "there") -> str:
    from engine import reply_brain                                    # v5.8: "<<< Quinn Example >>>" -> "Quinn"; not a person -> "there"
    return reply_brain.clean_name(sender_name) or fallback


def street_of(rec: dict[str, Any] | None, inb: Inbound | None = None) -> str:
    na = _na()
    if rec and rec.get("street"):
        return str(rec["street"])
    return na.street_of_subject(inb.subject) if inb else ""


def discovery_core(state: str, first: str, street: str) -> str:
    """The price-free discovery reply (Layer 2). Michigan asks for the lowest as-is net by the end of December; other states ask for the seller's timeline."""
    where = f" on {street}" if street else ""
    tail = ("What is the lowest as-is net the seller would take by the end of December?" if (state or "").upper() == "MI"
            else "What timeline is the seller working with, and what would they need to net as-is?")
    return (f"Hi {first},\n\nThanks for getting back to me{where}. To see if it fits, could you tell me whether it is vacant or occupied and how access works "
            "for a walkthrough or video? What shape are the roof, furnace, plumbing and electrical in, and are any water bills, taxes or blight tickets outstanding? "
            f"Interior photos or a short video would help. {tail}")


def _tpl(first: str, body: str) -> str:
    return f"Hi {first},\n\n{body}"


TEMPLATES: dict[str, Callable[[str, str, str], str]] = {
    "PRICE_FLOOR": lambda first, street, state: _tpl(first, "Thank you for the number, I appreciate you being direct. I will run it against the repair scope and come back to you today. "
                                                    "In the meantime, could you send interior photos or a short video, and tell me the age of the roof, furnace and plumbing and whether it is occupied?"),
    "PRICE_REQUEST": lambda first, street, state: _tpl(first, "Thanks for asking. I want to run the numbers carefully before I put an offer in writing. "
                                                      "Could you share what the seller needs to net, and the condition of the roof, furnace and plumbing?"),
    "ATTACHMENT_RECEIVED": lambda first, street, state: _tpl(first, ("Thanks for sending the materials. Could the seller also send a short recorded phone video of each room plus the roof, "
                                                                       "furnace, water heater and basement, so I can firm up an as-is cash number?")),
    "BUYER_REPLY": lambda first, street, state: _tpl(first, "Thanks for getting back to me. So I can send the right deals, what is your buy box (areas, price range and rehab level) "
                                                    "and how quickly can you close?"),
    "NO_ASSIGNMENTS": lambda first, street, state: _tpl(first, "Understood, and thank you for being direct. If the seller would consider a direct purchase by me, or by an entity I name "
                                                       "before closing, I would like to look at it. Otherwise I will step aside."),
    "POF_REQUEST": lambda first, street, state: _tpl(first, "Thanks for asking. " + _pof_line(street, state)
                                                    + " Could you share the seller's timeline?"),   # v5.8 (engine/pof.AGENT_REPLY)
    "UNDER_CONTRACT": lambda first, street, state: _tpl(first, "Thank you for letting me know. If it comes back on the market, I would appreciate a note, and I would be glad to be a backup."),
    "TITLE_LIEN": lambda first, street, state: _tpl(first, "Thanks for flagging that. Could you tell me what is recorded against the property and whether the seller expects to clear it at closing? "
                                                   "I will have a title company look before I go further."),
    "AMBIGUOUS": lambda first, street, state: _tpl(first, "Thanks for the reply. Let me read it carefully and get back to you today."),
    "STATE_HOLD": lambda first, street, state: _tpl(first, "Thanks for the reply. Let me read it carefully and get back to you today."),
    "SPAM_FOLDER": lambda first, street, state: _tpl(first, "Thanks for the reply. Let me read it carefully and get back to you today."),
    "OPT_OUT": lambda first, street, state: "",
    "COURTESY_CLOSE": lambda first, street, state: "",
    "TITLE_ADMIN": lambda first, street, state: "",           # v8.2.17: contract / money paperwork: the operator writes it, no draft
}


def discovery_core_online(state: str, first: str, street: str) -> str:
    """v6.7: the discovery reply when the listing already shows photos: no photo / video request, the questions the photos don't answer."""
    where = f" on {street}" if street else ""
    tail = ("What is the lowest as-is net the seller would take by the end of December?" if (state or "").upper() == "MI"
            else "What timeline is the seller working with, and what would they need to net as-is?")
    return (f"Hi {first},\n\nThanks for getting back to me{where}. I've gone through the listing photos, so a few things they don't show: is it vacant "
            "or occupied, how old are the roof, furnace and water heater, and are there any foundation, plumbing or electrical issues or any "
            f"water bills, taxes or blight tickets outstanding? What's driving the sale, and have there been any offers so far? {tail}")


ONLINE_TEMPLATES: dict[str, Callable[[str, str, str], str]] = {      # v6.7: the listing already shows photos (engine/listing_media)
    "PRICE_FLOOR": lambda first, street, state: _tpl(first, "Thank you for the number, I appreciate you being direct. I will run it against the repair scope and come back to you today. "
                                                    "In the meantime, how old are the roof, furnace and water heater, is there anything the listing photos don't show, "
                                                    "and is it occupied?"),
    "ATTACHMENT_RECEIVED": lambda first, street, state: _tpl(first, "Thanks for sending the materials. Is there anything they and the listing don't show, like the "
                                                                    "age of the roof, furnace or water heater, or any foundation, plumbing or electrical issues?"),
}


def buyer_reply_draft(first: str, text: str, *, subject: str = "", profile: dict[str, Any] | None = None, state: str = "") -> str:
    """Context-aware BUYER_REPLY draft that acknowledges stated criteria and never re-asks already-answered questions."""
    prof = profile or {}
    combined = f"{subject}\n{text}"
    low = combined.lower()
    known_parts: list[str] = []
    missing_asks: list[str] = []

    has_area = bool(
        re.search(r"\b(?:columbus|detroit|memphis|cleveland|akron|dayton|lansing|indianapolis|cincinnati|toledo|summit|stark|\d{5})\b", low)
        or prof.get("market") or prof.get("zips")
    )
    area_match = re.search(
        r"\b(Columbus|Detroit|Memphis|Cleveland|Akron|Dayton|Lansing|Indianapolis|Cincinnati|Toledo|Summit|Stark(?:\s+County)?)\b",
        combined, re.I,
    )
    if area_match:
        known_parts.append(area_match.group(1))
    elif prof.get("market"):
        known_parts.append(str(prof["market"]))

    no_price_cap = bool(re.search(r"\bno (?:set |fixed |strict )?price range\b|\bdepends on the (?:house|deal|property)\b|\bopen (?:on|to) price\b", low))
    has_price = no_price_cap or bool(re.search(r"\$\s*\d|\b\d{2,3}\s*k\b|\ball[- ]in\b", low) or prof.get("max_price") or prof.get("price_max"))
    if no_price_cap:
        known_parts.append("flexible on price depending on the property")
    elif re.search(r"\bduplex\b", low):
        if m := re.search(r"(?:under|below|up to|max)\s*\$?\s*(\d{2,3}(?:,\d{3})?\s*k?)", combined, re.I):
            known_parts.append(f"duplex under ${m.group(1).lstrip('$').strip()}")
        else:
            known_parts.append("duplex")

    has_rehab = bool(re.search(r"\b(?:rehab|turn[- ]?key|light|medium|moderate|heavy|full gut|cosmetic|as[- ]is|fix(?:er)?|any condition|move[- ]in)\b", low)
                     or prof.get("condition"))
    has_funding = bool(re.search(r"\b(?:all[- ]cash|cash|hard money|hml|dscr|private money|conventional|financing)\b", low) or prof.get("funding"))
    has_close = bool(re.search(r"\b\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*(?:day|week)s?\b|\b(?:close|closing)\b[^.\n]{0,25}\b\d{1,2}\s*(?:day|week)s?\b", low)
                     or prof.get("close_days"))
    has_dscr = bool(re.search(r"\bdscr\b", low) or prof.get("min_dscr_post_refi"))
    has_phone = bool(prof.get("phone") or re.search(r"\b(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b", str(text or "")))

    if has_funding:
        if re.search(r"\bhml\b|\bhard money\b", low):
            known_parts.append("hard money")
        elif re.search(r"\bcash\b", low):
            known_parts.append("cash")
    if m_close := re.search(
        r"\b(\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*(?:day|week)s?)\b|\bclose\w*\s+(?:in|within)\s+(\d{1,2}\s*(?:day|week)s?)\b",
        combined, re.I,
    ):
        span = (m_close.group(1) or m_close.group(2) or "").strip()
        if span:
            known_parts.append(f"{span} close")
    if has_dscr:
        if m_dscr := re.search(r"(\d\.\d{1,2})\s*dscr", low):
            known_parts.append(f"{m_dscr.group(1)} DSCR post-refi")

    if not has_area:
        missing_asks.append("preferred areas or ZIPs")
    if not has_price:
        missing_asks.append("target price range")
    if not has_rehab:
        missing_asks.append("preferred rehab level")
    if not has_close:
        missing_asks.append("typical closing timeline")

    # If everything basic is already answered, avoid repeating questions and ask only genuinely useful next detail.
    if not missing_asks:
        if has_dscr:
            tail = "Which sub-markets or ZIPs do you prefer, and what refi LTV/rate assumptions should I underwrite against?"
        elif not has_phone:
            tail = "What is the best cell number if you'd like deal sheets sent directly?"
        else:
            tail = "Are there any specific ZIPs or property types you want excluded?"
    elif len(missing_asks) == 1:
        tail = f"To tighten the matches, what is your {missing_asks[0]}?"
    else:
        tail = f"To send the right deals, could you share your {', '.join(missing_asks[:-1])} and {missing_asks[-1]}?"

    if known_parts:
        ack = f"Thanks for getting back to me and sharing those details ({', '.join(dict.fromkeys(known_parts))})."
    else:
        ack = "Thanks for getting back to me."
    return _tpl(first, f"{ack} {tail}")


def compose(scenario: str, *, state: str, first: str, street: str) -> str:
    """The core text (no sign-off / footer) for a scenario; "" means no reply is drafted (an opt-out). v6.7: when the listing already shows photos
    no photo / video request is drafted (engine/listing_media)."""
    from engine import listing_media
    online = listing_media.for_street(street, state) if street else False
    if scenario == "AUTO_QUAL":
        return discovery_core_online(state, first, street) if online else discovery_core(state, first, street)
    if online and scenario in ONLINE_TEMPLATES:
        return ONLINE_TEMPLATES[scenario](first, street, state)
    body = TEMPLATES.get(scenario, TEMPLATES["AMBIGUOUS"])(first, street, state)
    return listing_media.strip_media_asks(body) if online else body


def with_footer(core: str, *, state: str, account: Any = None) -> str:
    """The sign-off of a reply in a live thread (no opt-out line or postal footer), then the state's statutory lines (Indiana) and the principal-not-agent line
    for a brokerage-sounding mailbox."""
    na = _na()
    if not core.strip():
        return ""
    op = na.hc.operator()
    body = na.hc.branded(f"{core.rstrip()}\n\nThanks,\n{op.get('first') or 'Maharsh'}", op)
    body = na.ensure_state_disclosure(body, state, na.sg.LISTING_INQUIRY)
    body = na.with_principal_line(body, account)
    acct_user = getattr(account, "user", None) or getattr(account, "email", None) or ""
    if na.hc.MAILBOX_SIGNATURES and acct_user:
        body = na.hc.apply_mailbox_signature(body, acct_user, op, cold=False)
    return body


# -- the thread index: who we wrote to, from which mailbox, in which state ---------------------------------------------------------
def house_key(rec: dict[str, Any]) -> str:
    """One house: its canonical identity (state|county|address|unit) when the record has one, else its normalized street."""
    return str(rec.get("canonical_property_id") or "") or _na().normalize_street(rec.get("street"))


def _ambiguous(houses: list[dict[str, Any]]) -> dict[str, Any]:
    """Several houses stay possible: no street is guessed, the state only when every candidate shares it, and nothing automatic may go."""
    latest = houses[-1]
    states = {str(h.get("state") or "").upper() for h in houses}
    out = {**latest, "street": "", "canonical_property_id": None, "state": latest.get("state") if len(states) == 1 else "", "ambiguous": True,
           "candidates": [str(h.get("street") or "") for h in houses]}
    return out


def subject_key(subject):
    import unicodedata
    value = unicodedata.normalize("NFKC", str(subject or "")).translate(
        str.maketrans({"—": "-", "–": "-", "’": "'", "“": '"', "”": '"'}))
    return " ".join(re.sub(r"^\s*(?:(?:re|fw|fwd)\s*:\s*)+", "", value, flags=re.I).split()).casefold()


def message_ids(inbound):
    return {inbound.message_id, inbound.in_reply_to, *inbound.references} - {"", None}


def same_thread(left, right):
    if left.mailbox != right.mailbox:
        return False
    if message_ids(left) & message_ids(right):
        return True
    if (left.in_reply_to or left.references) and (right.in_reply_to or right.references):
        return False
    participants = {right.sender}
    if right.own or right.folder == "sent":
        participants = set(right.recipients)
    return bool(left.sender in participants and subject_key(left.subject)
                and subject_key(left.subject) == subject_key(right.subject))


DECISIONS_KEEP = 3000


def decided(st: dict[str, Any], message_id: str | None, what: str, now: datetime) -> None:
    """v6.8: what the reply engine decided for one message (an outcome code, never message text), so [UNANSWERED] can say why instead
    of "decided nothing". Bounded to the newest DECISIONS_KEEP entries."""
    if not message_id:
        return
    book = st.setdefault("decisions", {})
    book[message_id] = {"what": what, "ts": now.astimezone(timezone.utc).isoformat()}
    if len(book) > DECISIONS_KEEP:
        for k in sorted(book, key=lambda k: book[k].get("ts") or "")[: len(book) - DECISIONS_KEEP]:
            book.pop(k, None)


def sent_matches(inb, row):
    if len(row) < 3 or inb.sender not in row[1]:
        return False
    if len(row) > 3 and row[3] in message_ids(inb):
        return True
    if len(row) > 4 and set(row[4]) & message_ids(inb):
        return True
    if len(row) > 4 and row[4] and (inb.references or inb.in_reply_to):
        return False
    return bool(subject_key(inb.subject) and subject_key(row[2]) == subject_key(inb.subject))


@dataclass
class ThreadIndex:
    by_to: dict[str, dict[str, Any]] = field(default_factory=dict)                    # address -> the latest record
    by_mid: dict[str, dict[str, Any]] = field(default_factory=dict)                   # our Message-ID -> exactly that house's record
    streets: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)       # street -> {house key: record}
    subjects: dict[tuple, list] = field(default_factory=dict)
    houses: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)        # normalized counterparty -> {house key: record}

    def knows(self, sender: str) -> bool:
        return sender in self.by_to or _na().normalize_counterparty(sender) in self.houses

    def add(self, rec: dict[str, Any]) -> None:
        na = _na()
        to, key = rec["to"], house_key(rec)
        self.by_to[to] = rec
        mine = self.houses.setdefault(na.normalize_counterparty(to), {})
        street = na.normalize_street(rec.get("street"))
        if rec.get("canonical_property_id"):                    # the same house first recorded without an identity: one house, not two
            mine.pop(street, None)
        else:
            same = next((k for k, h in mine.items() if na.normalize_street(h.get("street")) == street
                         and str(h.get("state") or "").upper() in (str(rec.get("state") or "").upper(), "")), None)
            if same is not None:                                # keep the identity the house already has
                key = same
                rec["canonical_property_id"] = mine[same].get("canonical_property_id")
                rec["state"] = rec.get("state") or mine[same].get("state")
        mine.pop(key, None)
        mine[key] = rec                                         # the most recent last
        if rec.get("message_id"):
            self.by_mid[str(rec["message_id"]).strip()] = rec
        if subject := subject_key(rec.get("subject")):
            self.subjects.setdefault((rec.get("account") or "", na.normalize_counterparty(to), subject), []).append(rec)
        if street and rec.get("track") == "deal":
            self.streets.setdefault(street, {})[key] = rec

    def notice(self, inb: Inbound) -> dict[str, Any] | None:
        """v6.2c-4: a transaction-platform notice (dotloop) is a notice, never a message to answer. It is tied to the deal whose street
        its body (or subject) names, when exactly one house matches; otherwise it is still a notice, with no house."""
        if not is_notice_sender(inb.sender):
            return None
        na = _na()
        text = f"{inb.subject}\n{inb.text}"
        hits = {house_key(rec): rec for key, recs in self.streets.items() if na.street_in(text, key) for rec in recs.values()}
        base = next(iter(hits.values())) if len(hits) == 1 else {"street": "", "state": "", "track": "deal"}
        return {**base, "notice": True, "match": "notice_body" if len(hits) == 1 else "notice_unmatched"}

    def might_relate(self, info: dict[str, Any]) -> bool:
        """From headers alone (no body downloaded): could this message belong to one of our threads? A known sender, one of our Message-IDs
        in In-Reply-To / References, or a street we wrote about in the subject. Used to skip downloading every other body (v7.0: the
        unanswered scan downloaded the primary inbox's every non-bulk body and never finished)."""
        sender = str(info.get("sender") or "")
        if sender and self.knows(sender):
            return True
        refs = f"{info.get('in_reply_to') or ''} {info.get('references') or ''}"
        if any(mid in self.by_mid for mid in re.findall(r"<[^<>\s]+>", refs)):
            return True
        subject = str(info.get("subject") or "")
        na = _na()
        return any(na.street_in(subject, key) for key in self.streets if key)

    def relate(self, inb: Inbound) -> dict[str, Any] | None:
        """Resolve authoritative headers and exact subjects before considering a named property."""
        if (note := self.notice(inb)) is not None:
            return note
        na = _na()
        who = na.normalize_counterparty(inb.sender)
        for mid in (inb.in_reply_to, *reversed(inb.references)):
            rec = self.by_mid.get(mid)
            if rec and rec.get("account") in (None, "", inb.mailbox):
                return rec
        subject = subject_key(inb.subject)
        exact = [*self.subjects.get((inb.mailbox, who, subject), []),
                 *self.subjects.get(("", who, subject), [])]
        if exact:
            exact_houses = {house_key(r): r for r in exact}
            return exact[-1] if len(exact_houses) == 1 else _ambiguous(list(exact_houses.values()))
        mine = [r for r in (self.houses.get(who) or {}).values() if r.get("account") in (None, "", inb.mailbox)]
        named = [r for r in mine if r.get("track") != "partner"
                 and na.street_in(inb.subject, na.normalize_street(r.get("street")))]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            return _ambiguous(named)
        # v6.2c-4: the same agent writing from a NEW thread with another subject: the street named in the body, else their one house
        houses = [r for r in mine if r.get("track") != "partner"]
        if houses:
            body = strip_quoted_text(inb.text)
            in_body = [r for r in houses if na.street_in(body, na.normalize_street(r.get("street")))]
            if len(in_body) == 1:
                return {**in_body[0], "match": "body_street"}
            if len(in_body) > 1:
                return _ambiguous(in_body)
            other = [a for a in _ADDRESS.findall(f"{inb.subject}\n{body}")
                     if not any(na.street_in(a, na.normalize_street(r.get("street"))) for r in houses)]
            if len({house_key(r) for r in houses}) == 1 and not other:   # another address named: their other listing, never guessed
                return {**houses[-1], "match": "sender_one_house"}
            live = conversation.single_live_property(inb.sender) if not other else ""     # v6.6: their ONE live property (14 days)
            on_it = [r for r in houses if live and conversation.prop_key(r.get("street"), r.get("canonical_property_id") or "") == live]
            if len({house_key(r) for r in on_it}) == 1:
                return {**on_it[-1], "match": "single_live_property"}
        # Older send logs rarely include a subject, but the physical street must still agree.
        named = [rec for key, recs in self.streets.items() if na.street_in(inb.subject, key)
                 for rec in recs.values() if rec.get("account") in (None, "", inb.mailbox)]
        if len(named) == 1:
            return named[0]
        return _ambiguous(named) if named else None


NOTICE_DOMAINS = ("dotloop.com", "docusign.net", "docusign.com")                            # v6.2c-4: transaction-platform notices: matched by address, never answered


# v8.1 (2026-12-16): lenders, title / escrow firms and pay-to-play "wholesaler network" vendors are not sellers. Their mail ran through the
# seller state machine ("state unknown" holds, [UNSENT-DRAFT], [UNANSWERED]): axelradcapital.com (a lender) on 532 Cooper, holtonwise.com
# (a title firm selling an "Approved Wholesaler Network") and truenorth-realty.com (the operator: never reply). They are notices now: logged
# against the house they name, never answered automatically, never listed as unanswered. Env VENDOR_DOMAINS adds more (comma separated).
VENDOR_NOTICES = True
VENDOR_DOMAINS = ("axelradcapital.com", "holtonwise.com", "truenorth-realty.com", "truenorthrealty.com")
_VENDOR_LABEL = re.compile(r"(?:^|[.-])(?:title|escrow|abstract)|(?:title|escrow|abstract)(?:co|company|agency|group|services?|"
                           r"insurance|llc|inc|partners|solutions)?\.", re.I)


def vendor_domains() -> tuple[str, ...]:
    extra = tuple(x.strip().lower().lstrip("@") for x in os.environ.get("VENDOR_DOMAINS", "").split(",") if x.strip())
    return VENDOR_DOMAINS + extra


def is_vendor_sender(sender: str) -> bool:
    domain = str(sender or "").strip().lower().rpartition("@")[2]
    if not domain or domain in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com"):
        return False
    return any(domain == d or domain.endswith("." + d) for d in vendor_domains()) or bool(_VENDOR_LABEL.search("." + domain))


def is_notice_sender(sender: str) -> bool:
    domain = str(sender or "").strip().lower().rpartition("@")[2]
    if VENDOR_NOTICES and is_vendor_sender(sender):
        return True
    return any(domain == d or domain.endswith("." + d) for d in NOTICE_DOMAINS)


_ADDRESS = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9]+\s+){0,2}?(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|"
                      r"Blvd|Boulevard|Way|Pl|Place|Ter|Terrace|Cir|Circle|Pkwy|Parkway|Hwy|Highway)\b\.?", re.I)
_QUOTE_CUT = re.compile(r"(?im)^(?:On .{0,200}wrote:|-{2,}\s*Original Message|From:\s.+|>.*)$")


def strip_quoted_text(text: str) -> str:
    """The sender's own words (quoted history below "On ... wrote:" / "From:" / ">" lines cut), so an old street never decides."""
    m = _QUOTE_CUT.search(str(text or ""))
    return str(text or "")[: m.start()] if m else str(text or "")


_EXT_SKIP_PREFIXES = ("[AUTOPILOT-", "[DEAL-REPLY]", "[PARTNER-REPLY]", "[APPROVE-", "[CALL-NOW]", "[THIN-DEAL]", "[REVIEW]", "[READY-TO-SIGN]", "[AUTO-QUAL-SENT]")
_EXT_SKIP_DOMAINS = ("closedtitle.com", "docusign.net", "docusign.com", "dotloop.com", "stripe.com")
_EXT_STATE_RE = re.compile(r",\s*(MI|OH|IN|TX|TN|AL|WI|MS|NC|FL|KS|AZ|ND|GA|NV)\b|\b(MI|OH|IN|TX|TN|AL|WI|MS|NC)\s+\d{5}\b")
_EXT_BUYER_RE = re.compile(r"(?i)\b(?:co-?buy|buyer|buy\s*box|joint\s+venture|\bjv\b|investor\s+project|investment\s+opportunit|looking\s+in|active\s+renovat|non-?circumvent|duplex|46201|off[- ]?market)\b")
_PERSONAL_THREAD = re.compile(
    r"\b(?:school|classroom|homework|syllabus|office hours|parent.teacher|family|birthday|"
    r"college admissions|campus|transcript|tuition|semester|dentist|doctor|vacation)\b", re.I)
_DEAL_SUBJECT = re.compile(
    r"\b(?:real estate|property|properties|listing|purchase offer|wholesale|walkthrough|"
    r"landlord|tenant|vacant|cash offer|disclosure|comps|fixer|rental|escrow)\b", re.I)
_EXT_SUBJ_NOISE_RE = re.compile(r"(?i)\b(?:newsletter|receipt|invoice|password|verification|security alert|statement|noreply|no-reply|mailer-daemon|template\s+review)\b")


def _verified_buyer_emails() -> set[str]:
    try:
        raw = json.loads((ROOT / "state" / "verified_buyers.json").read_text(encoding="utf-8"))
        return {str(b.get("email") or "").strip().lower() for b in (raw.get("buyers") or []) if b.get("email")}
    except Exception:  # noqa: BLE001
        return set()


def _ingest_external_sent(
    idx: ThreadIndex,
    mailbox: str,
    originals: list[tuple],
    own_set: set[str],
    queue: list[dict[str, Any]],
    partners: list[dict[str, Any]] | None = None,
) -> None:
    """Ingest external Sent messages (including manual Gmail sends) into `ThreadIndex` so manual threads never fall outside tracking."""
    na = _na()
    by_email: dict[str, dict[str, Any]] = {}
    for q in list(partners or []) + list(queue or []):
        addr = str(q.get("to") or "").strip().lower()
        if addr:
            by_email.setdefault(addr, q)
    buyer_emails = _verified_buyer_emails()
    for row in originals or ():
        if len(row) < 4:
            continue
        ts, rcpts, subj, mid = row[0], row[1] or (), str(row[2] or ""), str(row[3] or "")
        subj_s = subj.strip()
        if not subj_s or subj_s.startswith(_EXT_SKIP_PREFIXES):
            continue
        ext = [str(r).strip().lower() for r in rcpts if str(r).strip().lower() and str(r).strip().lower() not in own_set]
        if not ext:
            continue
        for to in ext:
            if to.rpartition("@")[2] in _EXT_SKIP_DOMAINS or _EXT_SUBJ_NOISE_RE.search(to) or _EXT_SUBJ_NOISE_RE.search(subj_s):
                continue
            existing = idx.houses.get(na.normalize_counterparty(to)) or {}
            street = na.street_of_subject(subj_s)
            if not street:
                cleaned = re.sub(r"^(?:(?:re|fw|fwd):\s*)+", "", subj_s, flags=re.I).strip()
                m_addr = re.search(r"\b\d{1,6}(?:\s*[-–]\s*\d{1,6})?\s+[NSEWnsew]?\.?\s*[A-Za-z0-9'.-]+(?:\s+[A-Za-z0-9'.-]+){0,3}", cleaned)
                street = m_addr.group(0).strip() if m_addr else cleaned[:140]
            if any(na.normalize_street(h.get("street")) == na.normalize_street(street) for h in existing.values()) and mid in idx.by_mid:
                continue
            known = by_email.get(to) or {}
            known_street = na.normalize_street(known.get("street"))
            named_deal = bool(known_street and na.street_in(subj_s, known_street))
            address = re.search(r"\b\d{1,6}\s+[\w .'-]+\b(?:st(?:reet)?|ave(?:nue)?|rd|road|dr(?:ive)?|ct|blvd|ln|lane|way|pl|place)\b", subj_s, re.I)
            if ((_PERSONAL_THREAD.search(subj_s) or to.endswith(".edu"))
                    or not (named_deal or address or _EXT_BUYER_RE.search(subj_s) or _DEAL_SUBJECT.search(subj_s))):
                continue
            if not named_deal and known.get("track") != "partner":
                known = {k: known.get(k) for k in ("agent_name", "name", "company")}
            is_partner = (known.get("track") == "partner") or (to in buyer_emails) or bool(_EXT_BUYER_RE.search(subj_s))
            state = str(known.get("state") or "").upper()
            if not state:
                sm = _EXT_STATE_RE.search(subj_s)
                state = (sm.group(1) or sm.group(2) or "").upper() if sm else ""
            rec = {
                "to": to,
                "street": street,
                "state": state,
                "zip": known.get("zip") or "",
                "city": known.get("city") or "",
                "county": known.get("county") or "",
                "canonical_property_id": known.get("canonical_property_id"),
                "account": mailbox,
                "subject": subj_s,
                "track": "partner" if is_partner else "deal",
                "agent_name": known.get("agent_name") or known.get("name") or "",
                "company": known.get("company") or "",
                "timestamp": na.utc_iso(ts) if getattr(ts, "astimezone", None) else "",
                "message_id": mid,
                "manual_thread": True,
            }
            idx.add(rec)


def enrich_manual_record(rec, history, queue):
    """Hydrate an operator-started property from its own Sent text and exact street evidence."""
    if not rec.get("manual_thread") or rec.get("track") == "partner":
        return rec
    na = _na()
    street = na.normalize_street(rec.get("street"))
    sent = [m for m in history if m.own or m.folder == "sent"]
    exact = [q for q in queue if street and na.normalize_street(q.get("street")) == street]
    if len(exact) == 1:
        for key in ("street", "state", "city", "zip", "county", "canonical_property_id", "agent_name", "phone", "ask"):
            if exact[0].get(key):
                rec[key] = exact[0][key]
        return rec
    for message in sent:
        value = core_text(message.text)
        for line in value.splitlines():
            zip_state = re.search(r"\b([A-Z]{2})\s+(\d{5})\b", line)
            if zip_state and street and na.street_in(line, street):
                rec["state"], rec["zip"] = zip_state.groups()
                return rec
    return rec


def build_index(st: dict[str, Any], queue: list[dict[str, Any]], partners: list[dict[str, Any]] | None = None,
                *, sent_extra: dict[str, list[tuple]] | None = None, own_addresses: set[str] | None = None) -> ThreadIndex:
    na = _na()
    idx = ThreadIndex()
    items = {str(i.get("to") or "").lower(): i for i in list(queue) + list(partners or [])}
    for rec in na.all_sends(st):
        to = str(rec.get("to") or "").lower()
        if not to or not (na._is_sent_status(str(rec.get("status") or "")) or str(rec.get("status") or "").startswith("bounced")):
            continue
        street = rec.get("street") or na.street_of_subject(rec.get("subject"))
        earlier = None
        if rec.get("kind") in ("reply", "touch2"):              # a follow-up in a thread: the facts of THAT house's first record, not of the latest house
            earlier = next((h for h in (idx.houses.get(na.normalize_counterparty(to)) or {}).values()
                            if na.normalize_street(h.get("street")) == na.normalize_street(street)), None)
        if earlier is not None:
            merged = dict(earlier)
        else:
            q = items.get(to) or {}
            if q and na.normalize_street(q.get("street")) != na.normalize_street(street):
                q = {k: q.get(k) for k in ("agent_name", "name", "company")}         # another house of this agent: only who they are carries over
            merged = {"to": to, "street": street, "state": rec.get("state") or q.get("state"), "zip": rec.get("zip") or q.get("zip"),
                      "city": rec.get("city") or q.get("city"), "county": rec.get("county") or q.get("county"),
                      "canonical_property_id": rec.get("canonical_property_id"), "account": na.rec_account(rec), "subject": rec.get("subject") or "",
                      "track": "partner" if na.is_partner(rec) else "deal", "agent_name": q.get("agent_name") or q.get("name") or "",
                      "company": rec.get("company") or q.get("company") or "", "timestamp": rec.get("timestamp") or rec.get("ts") or ""}
        merged["message_id"] = rec.get("message_id") or ""
        idx.add(merged)
    if sent_extra:
        own = own_addresses or set()
        for mb, rows in sent_extra.items():
            _ingest_external_sent(idx, mb, rows, own, queue, partners)
    return idx


# -- the approvals file ---------------------------------------------------------------------------------------------------------------
def load_approvals() -> dict[str, Any]:
    raw = _na().read_json(approvals_path(), {})
    raw = raw if isinstance(raw, dict) else {}
    raw.setdefault("next_id", 1)
    raw.setdefault("items", [])
    return raw


def _save_approvals(data: dict[str, Any]) -> None:
    _na().atomic_write_json(approvals_path(), data)


def add_approval(entry: dict[str, Any]) -> dict[str, Any]:
    na = _na()
    with na.file_lock("approvals"):
        data = load_approvals()
        mid = entry.get("message_id")
        if mid and any(i.get("message_id") == mid and i.get("status") in ("pending", "sent") for i in data["items"]):
            return next(i for i in data["items"] if i.get("message_id") == mid and i.get("status") in ("pending", "sent"))
        new_id = data["next_id"]
        conv = entry.get("conv")
        if conv and entry.get("kind") != "escalation":              # ONE active system draft per conversation: a newer inbound message supersedes the older draft
            for old in data["items"]:
                if old.get("conv") == conv and old.get("status") == "pending" and old.get("kind") != "escalation":
                    old.update(status="superseded", superseded_by=new_id, superseded_at=na.utc_iso(), superseded_why="a newer message arrived on the same conversation")
        entry = {**entry, "id": new_id, "status": "pending", "created": na.utc_iso()}
        data["next_id"] += 1
        data["items"].append(entry)
        _save_approvals(data)
        return entry


def update_approval(approval_id: int, **changes: Any) -> dict[str, Any]:
    na = _na()
    with na.file_lock("approvals"):
        data = load_approvals()
        for item in data["items"]:
            if int(item["id"]) == int(approval_id):
                item.update(changes)
                _save_approvals(data)
                return item
    raise KeyError(f"no approval #{approval_id}")


def get_approval(approval_id: int) -> dict[str, Any]:
    for item in load_approvals()["items"]:
        if int(item["id"]) == int(approval_id):
            return item
    raise KeyError(f"no approval #{approval_id}")


def expire_approvals(now: datetime) -> int:
    na = _na()
    n = 0
    with na.file_lock("approvals"):
        data = load_approvals()
        for item in data["items"]:
            exp = na.parse_iso(item.get("expires"))
            if item.get("status") == "pending" and exp and exp <= now:
                item["status"] = "expired"
                n += 1
        if n:
            _save_approvals(data)
    return n


# -- the engine's own state (processed messages, pending autos, MAX-1 marker) ------------------------------------------------------
def load_state() -> dict[str, Any]:
    raw = _na().read_json(state_path(), {})
    raw = raw if isinstance(raw, dict) else {}
    raw.setdefault("processed", [])
    raw.setdefault("pending", {})
    raw.setdefault("auto_qual_sent_at", {})
    return raw


def save_state(data: dict[str, Any]) -> None:
    na = _na()
    data["processed"] = list(dict.fromkeys(data.get("processed") or []))[-3000:]
    # a reply scheduled by `mail_hub.py --reply --send-at` while this pass was running must survive this pass's save
    disk = na.read_json(state_path(), {})
    disk = disk if isinstance(disk, dict) else {}
    mem_next = int(data.get("scheduled_next") or 1)
    have = {int(i.get("id", 0)) for i in data.get("scheduled") or []}
    extra = [i for i in disk.get("scheduled") or [] if int(i.get("id", 0)) >= mem_next and int(i.get("id", 0)) not in have]
    if extra:
        data.setdefault("scheduled", []).extend(extra)
    data["scheduled_next"] = max(mem_next, int(disk.get("scheduled_next") or 1))
    na.atomic_write_json(state_path(), data)


def thread_key(rec: dict[str, Any] | None, inb: Inbound) -> str:
    if rec and (rec.get("manual_thread") or rec.get("track") == "partner"):
        return f"{inb.mailbox}|{inb.sender}|{subject_key(inb.subject)}|{inb.thread_root if inb.references else ''}"
    return (house_key(rec) if rec and rec.get("street") else "") or inb.thread_root


# -- I/O (real Gmail, replaceable in tests) --------------------------------------------------------------------------------------------
def gmail_imap(conn):
    return (getattr(conn, "host", "") == "imap.gmail.com" or
            "X-GM-EXT-1" in getattr(conn, "capabilities", ()))


def imap_scoped_search(conn, days, since, *criteria, uid=True, tail=False, force_tail=False, exclude_from=()):
    """Use Gmail's indexed date search when supported, with portable IMAP fallback. v7.3: exclude_from drops those senders server-side
    in the Gmail search (the unanswered scan passes our own mailboxes: the primary INBOX holds every self-mailed alert and digest, and
    fetching their headers ran the primary read past its 60-second box). The fallbacks still drop them client-side."""
    def search(*terms):
        return conn.uid("search", None, *terms) if uid else conn.search(None, *terms)

    gmail = gmail_imap(conn)
    if gmail and not force_tail:
        try:
            skip = "".join(f" -from:{a}" for a in exclude_from if a and re.fullmatch(r"[\w.+-]+@[\w.-]+", a))
            typ, data = search("X-GM-RAW", f'"newer_than:{days}d{skip}"', *criteria)
            if typ == "OK":
                return typ, data
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            pass
    if gmail and tail and uid:
        response = conn.response("UIDNEXT")[1]
        if response and response[0] and int(response[0]) > 0:
            start = max(1, int(response[0]) - 500)
            if criteria[:1] == ("UID",):
                start = max(start, int(criteria[1].split(":")[0]))
            return search("UID", f"{start}:*")
    return search("SINCE", since, *criteria)


BODY_BATCH = int(os.getenv("IMAP_BODY_BATCH", "25"))      # v7.3c: bodies per UID FETCH round trip (1 = the old one-at-a-time fetch)
_FETCH_UID = re.compile(rb"\bUID (\d+)")


def fetch_bodies(conn, uids):
    """v7.3c: (uid, raw message) for every UID, BODY.PEEK[] (never marks anything read), BODY_BATCH UIDs per round trip. The unanswered
    scan's primary INBOX read fetched 86 bodies one round trip each (about 2.4 s apiece on the VM: 204 s against a 60 s box). A
    response that misses any UID raises, like the single fetch did."""
    uids = [u if isinstance(u, bytes) else str(u).encode() for u in uids]
    size = max(1, BODY_BATCH)
    out = []
    for i in range(0, len(uids), size):
        chunk = uids[i:i + size]
        typ, data = conn.uid("fetch", b",".join(chunk), "(UID BODY.PEEK[])")
        if typ != "OK" or not data:
            raise OSError("incomplete UID body fetch")
        got = {}
        for n, part in enumerate(data):
            if isinstance(part, tuple) and len(part) >= 2:
                m = _FETCH_UID.search(part[0] or b"")
                if not m and n + 1 < len(data) and isinstance(data[n + 1], bytes):
                    m = _FETCH_UID.search(data[n + 1])                  # a server may put "UID n" after the literal
                if m:
                    got[m.group(1)] = part[1]
                elif len(chunk) == 1:
                    got[chunk[0]] = part[1]
        if any(u not in got for u in chunk):
            raise OSError("incomplete UID body fetch")
        out.extend((u, got[u]) for u in chunk)
    return out


def _close_imap(conn):
    if conn is not None:
        with contextlib.suppress(Exception):
            (getattr(conn, "shutdown", None) or conn.logout)()


# v8.2.4 (Dec 17: one pass spent 15+ minutes downloading the Hamilton contract thread, attachments and all, from three folders, while every
# 2-minute tick skipped "another pass is running"): a thread's history may use HISTORY_SECONDS of a pass in all, and each message is read only
# up to THREAD_FETCH_BYTES (the headers and the written reply come first in the message; PDFs and photos follow and are cut).
HISTORY_SECONDS = max(30, int(os.environ.get("AUTO_NEG_HISTORY_SECONDS", "240") or 240))
THREAD_FETCH_BYTES = max(16384, int(os.environ.get("AUTO_NEG_THREAD_FETCH_BYTES", "262144") or 262144))


HISTORY_LAZY = True                     # v8.2.5: the history clock starts at the first thread read; the first history always completes
SUBJECT_SCOPED = True                   # v8.2.5: the subject search is ANDed with the counterparty
# v8.2.6 (Dec 17, 3:49 and 4:01 PM on v8.2.5: 0 answered, 24 "history budget spent"): one thread history ran ~90 IMAP searches (every
# Message-ID / References / In-Reply-To needle x 3 headers x 3 folders), so the first two or three threads used the whole budget, and the
# messages were taken in the same order every pass, so the same ones were deferred again and again.
THREAD_ID_SEARCH = True                 # Gmail: one X-GM-THRID search per folder (plus the reply-to id and the scoped subject)
THREAD_SECONDS = max(15, int(os.environ.get("AUTO_NEG_THREAD_SECONDS", "90") or 90))   # one history's own limit inside the pass budget
DEFER_LAST = True                       # a message deferred on earlier passes goes after the ones not yet tried
_THRID = re.compile(rb"X-GM-THRID (\d+)")
# v8.2.7 (Dec 17, 4:23 and 4:31 PM on v8.2.6: 0 answered, 22 deferred): one 29-message primary thread took ~90 s per read (29 one-at-a-time
# 256 KB body fetches, ~3 s a round trip), three new messages in that one thread each read it again, so the pass budget was gone before the
# other 20 messages started; and every deferred message, even one never started, was counted, so the order never changed.
THREAD_BATCH_FETCH = True               # a thread's bodies come BODY_BATCH UIDs per UID FETCH round trip (missing ones fall back one by one)
THRID_CACHE = True                      # one read per Gmail thread per pass serves every new message in that thread (a failed read too)
DEFER_STARTED_ONLY = True               # only a message whose history actually started is counted as deferred


def pass_order(msgs, acct_id: str, st: dict[str, Any]) -> list[Any]:
    """Oldest first, but (v8.2.6) a message whose history was deferred on earlier passes goes after the ones not deferred as often."""
    deferred = st.get("history_deferred", {}) if DEFER_LAST else {}
    return sorted(msgs, key=lambda m: (min(int(deferred.get(f"{acct_id}|{m.message_id}", 0) or 0), 9), m.date))


def record_deferred(st: dict[str, Any], thread_errors, done, started=None) -> None:
    """Count each deferral; a message handled since leaves the count. At most 300 rows are kept. v8.2.7: with `started` (the messages whose
    history read actually began this pass) a message the pass never reached is not counted, so it goes before the slow ones next pass."""
    if not DEFER_LAST:
        return
    deferred = st.setdefault("history_deferred", {})
    for mb, mid in thread_errors:
        if DEFER_STARTED_ONLY and started is not None and (mb, mid) not in started:
            continue
        if mid:
            deferred[f"{mb}|{mid}"] = int(deferred.get(f"{mb}|{mid}", 0) or 0) + 1
    for key in [k for k in deferred if k.partition("|")[2] in done]:
        deferred.pop(key, None)
    for key in list(deferred)[:max(0, len(deferred) - 300)]:
        deferred.pop(key, None)


def fetch_partial(conn, uids, nbytes: int, check=None):
    """v8.2.7: (uid, first `nbytes` of the raw message) for every UID, BODY.PEEK[]<0.nbytes> (never marks anything read), BODY_BATCH UIDs
    per round trip; `check()` runs before each round trip (it raises when the time is up). A UID the batch answer leaves out is fetched on
    its own; a single fetch that fails raises OSError, like the one-at-a-time loop did."""
    uids = [u if isinstance(u, bytes) else str(u).encode() for u in uids]
    size = max(1, BODY_BATCH)
    item = f"(UID BODY.PEEK[]<0.{int(nbytes)}>)"
    out = []
    for i in range(0, len(uids), size):
        chunk = uids[i:i + size]
        if check:
            check()
        got: dict[bytes, bytes] = {}
        if len(chunk) > 1:
            typ, data = conn.uid("fetch", b",".join(chunk), item)
            if typ == "OK" and data:
                for n, part in enumerate(data):
                    if isinstance(part, tuple) and len(part) >= 2:
                        m = _FETCH_UID.search(part[0] or b"")
                        if not m and n + 1 < len(data) and isinstance(data[n + 1], bytes):
                            m = _FETCH_UID.search(data[n + 1])
                        if m and m.group(1) in chunk:
                            got.setdefault(m.group(1), part[1])
        for u in chunk:
            if u not in got:
                if check and len(chunk) > 1:
                    check()
                typ, data = conn.uid("fetch", u, f"(BODY.PEEK[]<0.{int(nbytes)}>)")
                if typ != "OK" or not data or not isinstance(data[0], tuple):
                    raise OSError("incomplete thread body fetch")
                got[u] = data[0][1]
            out.append((u, got[u]))
    return out


def gmail_thread_id(conn, uid: int | str) -> str:
    """The Gmail thread id (X-GM-THRID) of a message in the selected folder, or "" when the server can't say."""
    try:
        typ, data = conn.uid("fetch", str(uid), "(X-GM-THRID)")
    except (imaplib.IMAP4.error, OSError, ValueError, TypeError):
        return ""
    if typ != "OK":
        return ""
    for part in data or ():
        for chunk in (part if isinstance(part, tuple) else (part,)):
            hit = _THRID.search(chunk) if isinstance(chunk, (bytes, bytearray)) else None
            if hit:
                return hit.group(1).decode()
    return ""


class HistoryBudget(OSError):
    """The pass's thread-history budget is spent: the message waits for the next pass (never answered on part of its history)."""


class GmailIO:
    """The only place that touches the network: IMAP read-only (BODY.PEEK), SMTP send, and operator alerts."""

    def __init__(self) -> None:
        self.na = _na()
        self.accounts = {a.id: a for a in self.na.load_accounts()}
        self.pending_cursors = {}
        self.thread_cache = {}
        self.thread_errors = set()
        self.sent_cache_fallback = set()
        # v8.2.5: the history clock starts at the FIRST thread read, not here (the 11-mailbox inbox read used to spend the whole budget, and
        # 2026-12-17 3:11 PM a pass deferred all 21 new messages and answered none), and no budget applies until one history finished
        self.history_deadline: float | None = None
        self.history_done = 0
        self.thrid_cache: dict[tuple, dict] = {}                 # v8.2.7: (mailbox, thread id, keep_data) -> the messages read this pass
        self.thrid_failed: set[tuple] = set()                    # v8.2.7: (mailbox, thread id) whose read ran out of time this pass
        self.history_started: set[tuple] = set()                 # v8.2.7: (mailbox, message id) whose history read began this pass
        self._sent_read_cache: dict[tuple[str, int], tuple[float, list[tuple]]] = {}
        self._sent_read_locks: dict[tuple[str, int], threading.Lock] = {}
        self._sent_read_lock = threading.Lock()

    def account(self, mailbox: str) -> Any:
        if mailbox not in self.accounts:
            raise KeyError(f"unknown mailbox {mailbox!r}; known: {', '.join(self.accounts)}")
        return self.accounts[mailbox]

    def own_addresses(self) -> list[str]:
        return [a.user.lower() for a in self.accounts.values()]

    def fetch(self, mailbox: str, folder: str, days: int, *, keep_data: bool = False, relevant: Callable[[dict[str, Any]], bool] | None = None,
              only_uid: int | None = None, cursor: dict | None = None, exclude_own: bool = False) -> list[Inbound]:
        na = self.na
        acct = self.account(mailbox)
        own = self.own_addresses()

        def run(force_tail=False) -> list[Inbound]:
            conn, _user = na.imap_connect(acct)
            out: list[Inbound] = []
            try:
                name = "INBOX" if folder == "inbox" else f'"{na._spam_folder(conn)}"'
                typ, _ = conn.select(name, readonly=True)
                if typ != "OK":
                    raise RuntimeError(f"could not open the {folder} folder read-only")
                if only_uid is not None:
                    uids = [str(only_uid).encode()]
                else:
                    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
                    validity = str(conn.response("UIDVALIDITY")[1][0]) if cursor is not None else ""
                    last = cursor.get("last", 0) if cursor and cursor.get("validity") == validity else 0
                    criteria = ("UID", f"{last + 1}:*") if last else ()
                    typ, data = imap_scoped_search(conn, days, since, *criteria, tail=True, force_tail=force_tail,
                                                   exclude_from=own if exclude_own else ())
                    if typ != "OK":
                        raise OSError("UID search failed")
                    uids = sorted((u for u in (data[0] or b"").split() if int(u) > last), key=int)
                    if cursor is not None:
                        uids = uids[:int(os.getenv("DESK_IMAP_PAGE", "60"))]
                    high = int(uids[-1]) if uids else last
                if only_uid is None:
                    heads = na._fetch_headers(conn, uids, "FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED", uid=True)
                    if set(uids) != {uid for uid, _ in heads}:
                        raise OSError("incomplete UID header fetch")
                    wanted = []
                    for uid, msg in heads:
                        sender = email.utils.parseaddr(str(msg.get("From") or ""))[1].lower()
                        info = {"sender": sender, "subject": str(msg.get("Subject") or ""), "in_reply_to": str(msg.get("In-Reply-To") or ""),
                                "references": str(msg.get("References") or ""), "bulk": bool(msg.get("List-Unsubscribe")) or bool(_NOREPLY.search(sender.partition("@")[0]))}
                        if sender in own and info["subject"].startswith("["):
                            continue                                  # our own alert / digest
                        if relevant is None or relevant(info):
                            wanted.append(uid)
                    uids = wanted
                for uid, raw in fetch_bodies(conn, uids):
                    out.append(parse_inbound(raw, mailbox, folder, int(uid), own_addresses=own, keep_data=keep_data))
                if cursor is not None:
                    self.pending_cursors[mailbox + "|" + folder] = {"validity":validity,"last":high}
            finally:
                _close_imap(conn)
            return out

        for attempt in range(2):
            try:
                return run(force_tail=bool(attempt))
            except (OSError, imaplib.IMAP4.abort):
                if attempt:
                    raise

    def invalidate_sent_cache(self, mailbox: str | None = None) -> None:
        """Drop memoized Sent rows (for one mailbox or all) so a send or manual check always sees fresh state."""
        with self._sent_read_lock:
            if mailbox is None:
                self._sent_read_cache.clear()
            else:
                for key in [k for k in self._sent_read_cache if k[0] == mailbox]:
                    self._sent_read_cache.pop(key, None)

    def sent_messages(self, mailbox: str, days: int = 3, *, bypass_cache: bool = False) -> list[tuple]:
        """This mailbox's Sent rows. Reads are memoized per (mailbox, days) for SENT_READ_CACHE_SECONDS and single-flight, so the
        many callers inside one pass (each inbound reply check, the stale-draft sweep, the reply guard) share one IMAP read. A
        failed read is never memoized, and final pre-send guards pass bypass_cache=True so a cached list can never authorize a
        duplicate send."""
        acct = self.account(mailbox)
        if SENT_READ_CACHE_SECONDS <= 0 or bypass_cache:
            rows = self._read_sent_rows(mailbox, acct, days)
            if SENT_READ_CACHE_SECONDS > 0:
                self._sent_read_cache[(mailbox, int(days))] = (time.monotonic(), list(rows))
            return list(rows)
        key = (mailbox, int(days))
        hit = self._sent_read_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < SENT_READ_CACHE_SECONDS:
            return list(hit[1])
        with self._sent_read_lock:
            lock = self._sent_read_locks.setdefault(key, threading.Lock())
        with lock:                                                # single flight: one IMAP read per mailbox and window
            hit = self._sent_read_cache.get(key)
            if hit is not None and time.monotonic() - hit[0] < SENT_READ_CACHE_SECONDS:
                return list(hit[1])
            rows = self._read_sent_rows(mailbox, acct, days)
            self._sent_read_cache[key] = (time.monotonic(), list(rows))
            return list(rows)

    def _read_sent_rows(self, mailbox: str, acct: Any, days: int) -> list[tuple]:
        now = datetime.now(timezone.utc)
        if days < 30:
            return list(self.na.read_sent_index(days=days, account=acct).messages)
        try:
            index = self.na.sent_index_for(acct, now)
        except (OSError, RuntimeError, imaplib.IMAP4.error):
            index = self.na._load_sent_cache(mailbox, now)
            if index is None:
                raise
            self.sent_cache_fallback.add(mailbox)
        return list(index.messages)

    def send(self, msg: Any, mailbox: str) -> None:
        self.na.send_smtp(msg, **self.na._kw(self.account(mailbox)))

    def rescue(self, inbound):
        conn, _ = self.na.imap_connect(self.account(inbound.mailbox))
        try:
            if conn.select(f'"{self.na._spam_folder(conn)}"', readonly=False)[0] != "OK":
                raise OSError("spam mailbox unavailable")
            if conn.uid("MOVE", str(inbound.uid), "INBOX")[0] != "OK":
                raise OSError("unable to rescue reply")
            inbound.folder = "inbox"
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def mail_self(self, subject: str, body: str) -> None:
        self.na.mail_self(subject, body)

    def thread_messages(self, mailbox: str, inb: Inbound, keep_data: bool = False) -> list[Inbound]:
        """Everything in this mailbox (INBOX, Sent, Spam) that belongs to the thread of `inb`: matched by Message-ID / References, read-only."""
        key = (mailbox, inb.message_id, keep_data)
        if key in self.thread_cache:
            return self.thread_cache[key]
        acct = self.account(mailbox)
        own = self.own_addresses()
        ids = {inb.message_id, inb.in_reply_to, *inb.references} - {""}
        id_queries = {_imap_search_token(needle.strip("<>")) for needle in ids} - {""}
        subject = re.sub(r"^(?:(?:re|fw|fwd):\s*)+", "", inb.subject.strip(), flags=re.I)
        subject_query = _imap_search_token(subject)
        sender_query = _imap_search_token(inb.sender)
        out: dict[str, Inbound] = {inb.message_id: inb}
        since_str = imaplib.Time2Internaldate(inb.date - timedelta(days=60))[1:12]
        if HISTORY_LAZY and getattr(self, "history_deadline", None) is None:
            self.history_deadline = time.monotonic() + HISTORY_SECONDS
        deadline = getattr(self, "history_deadline", None)
        if HISTORY_LAZY and not getattr(self, "history_done", 0):
            deadline = None                                      # v8.2.5: every pass finishes at least one history (PASS_LIMIT still bounds it)
        if THREAD_ID_SEARCH:
            own_limit = time.monotonic() + THREAD_SECONDS       # v8.2.6: one slow thread can no longer take the whole pass budget
            deadline = own_limit if deadline is None else min(deadline, own_limit)
        conn = None
        thrid = ""
        started = time.monotonic()
        self.thread_searches = 0
        cached = False
        if deadline is None or time.monotonic() <= deadline:
            started_set = getattr(self, "history_started", None)
            if started_set is not None:
                started_set.add((mailbox, inb.message_id))       # v8.2.7: this history really began (a deferral counts only then)
        try:
            if (THREAD_ID_SEARCH and inb.uid and inb.folder in ("inbox", "spam")
                    and (deadline is None or time.monotonic() <= deadline)):
                try:
                    conn, _user = self.na.imap_connect(acct)
                    if gmail_imap(conn):
                        name = "INBOX" if inb.folder == "inbox" else f'"{self.na._spam_folder(conn)}"'
                        if conn.select(name, readonly=True)[0] == "OK":
                            thrid = gmail_thread_id(conn, inb.uid)
                except (OSError, RuntimeError, imaplib.IMAP4.error):
                    _close_imap(conn)                            # the folder reads below reconnect and use the needle searches
                    conn, thrid = None, ""
            tkey = (mailbox, thrid, keep_data)
            if THRID_CACHE and thrid and (mailbox, thrid) in getattr(self, "thrid_failed", ()):
                # v8.2.7: this Gmail thread already ran out of time this pass: don't spend another THREAD_SECONDS on it
                self.thread_errors.add((mailbox, inb.message_id))
                cached = True
            elif THRID_CACHE and thrid and tkey in getattr(self, "thrid_cache", {}):
                for mid, m in self.thrid_cache[tkey].items():   # v8.2.7: read once per pass, shared by every new message in the thread
                    out.setdefault(mid, m)
                cached = True
            else:
                for label in ("inbox", "sent", "spam"):
                    conn = self._thread_folder(conn, acct, mailbox, label, inb, deadline, id_queries, subject, subject_query, sender_query,
                                               since_str, own, keep_data, out, thrid=thrid)
                    if conn is False:
                        conn = None
                        break
                if THRID_CACHE and thrid and hasattr(self, "thrid_cache"):
                    if (mailbox, inb.message_id) in self.thread_errors:
                        self.thrid_failed.add((mailbox, thrid))
                    else:
                        self.thrid_cache[tkey] = {mid: m for mid, m in out.items() if m is not inb}
        finally:
            _close_imap(conn)
        members = [inb]
        pending = [m for m in out.values() if m is not inb]
        while hits := [m for m in pending if any(same_thread(member, m) for member in members)]:
            members.extend(hits)
            pending = [m for m in pending if m not in hits]
        if THREAD_ID_SEARCH:
            self.na.log(f"auto-negotiator: history {mailbox} {len(members)} msgs {getattr(self, 'thread_searches', 0)} searches "
                        f"{time.monotonic() - started:.1f}s thrid={'y' if thrid else 'n'}{' cached' if cached else ''}"
                        f"{' deferred' if (mailbox, inb.message_id) in self.thread_errors else ''}")
        if (mailbox, inb.message_id) not in self.thread_errors:
            self.history_done = getattr(self, "history_done", 0) + 1
            self.thread_cache[key] = sorted(members, key=lambda m: m.date)
            return self.thread_cache[key]
        return sorted(members, key=lambda m: m.date)

    def _thread_folder(self, conn, acct, mailbox, label, inb, deadline, id_queries, subject, subject_query, sender_query, since_str, own,
                       keep_data, out, thrid: str = ""):
        """One folder of a thread's history on ONE connection per thread (v8.2.4: was a new login per folder). Each message is read only up to
        THREAD_FETCH_BYTES (headers and the written text come first; attachments are cut), and nothing more is read once the pass's history
        budget is spent: the message is marked a thread error, so it is retried whole on the next pass, never answered on half a history.
        Returns the open connection, or False when the history for this message is given up."""
        na = self.na
        for attempt in range(2):
            try:
                if deadline is not None and time.monotonic() > deadline:
                    raise HistoryBudget("thread history budget spent")
                if conn is None:
                    conn, _user = na.imap_connect(acct)
                name = ("INBOX" if label == "inbox" else
                        f'"{(na._sent_folder if label == "sent" else na._spam_folder)(conn)}"')
                typ, _ = conn.select(name, readonly=True)
                if typ != "OK":
                    raise OSError(f"could not open {label} read-only")
                found: set[bytes] = set()
                if thrid:
                    # v8.2.6: Gmail's own thread id finds every message of the conversation in one search; the message it answers is
                    # looked up by its Message-ID (a reply Gmail filed in another conversation), and the scoped subject search follows
                    reply_to = _imap_search_token((inb.in_reply_to or "").strip("<>"))
                    searches: list[tuple[str, ...]] = [("X-GM-THRID", thrid)]
                    if reply_to:
                        searches.append(("HEADER", "Message-ID", reply_to))
                else:
                    searches = [("HEADER", hdr, needle) for needle in sorted(id_queries)
                                for hdr in ("Message-ID", "References", "In-Reply-To")]
                if subject and inb.sender:
                    party = "To" if label == "sent" else "From"
                    if subject_query and sender_query and SUBJECT_SCOPED:
                        # v8.2.5: a generic subject ("Re: Still buying in Detroit?") matched hundreds of our own sends: the subject search
                        # is ANDed with the counterparty (From in INBOX / Spam, To in Sent)
                        searches.append(("HEADER", "Subject", subject_query, "HEADER", party, sender_query))
                    elif subject_query:
                        searches.append(("HEADER", "Subject", subject_query))
                    elif sender_query:
                        searches.append(("HEADER", party, sender_query))
                for criteria in searches:
                    if deadline is not None and time.monotonic() > deadline:
                        raise HistoryBudget("thread history budget spent")
                    self.thread_searches = getattr(self, "thread_searches", 0) + 1
                    typ, data = imap_scoped_search(conn, 60, since_str, *criteria)
                    if typ != "OK":
                        raise OSError("incomplete thread search")
                    if data and data[0]:
                        found.update(data[0].split())
                def spent() -> None:
                    if deadline is not None and time.monotonic() > deadline:
                        raise HistoryBudget("thread history budget spent")

                if THREAD_BATCH_FETCH:
                    # v8.2.7: BODY_BATCH bodies per round trip (a 29-message thread was 29 round trips, ~90 s on the VM)
                    for uid, raw in fetch_partial(conn, sorted(found, key=int), THREAD_FETCH_BYTES, spent):
                        m = parse_inbound(raw, mailbox, label, int(uid), own_addresses=own, keep_data=keep_data)
                        out.setdefault(m.message_id or f"{label}:{uid!r}", m)
                    return conn
                for uid in sorted(found, key=int):
                    spent()
                    typ, data = conn.uid("fetch", uid, f"(BODY.PEEK[]<0.{THREAD_FETCH_BYTES}>)")
                    if typ != "OK" or not data or not isinstance(data[0], tuple):
                        raise OSError("incomplete thread body fetch")
                    m = parse_inbound(data[0][1], mailbox, label, int(uid), own_addresses=own, keep_data=keep_data)
                    out.setdefault(m.message_id or f"{label}:{uid!r}", m)
                return conn
            except HistoryBudget:
                self.thread_errors.add((mailbox, inb.message_id))
                na.log(f"auto-negotiator: thread_messages {mailbox} history budget spent (retried next pass)")
                _close_imap(conn)
                return False
            except (OSError, RuntimeError, imaplib.IMAP4.error) as exc:
                _close_imap(conn)
                conn = None
                if not isinstance(exc, (OSError, imaplib.IMAP4.abort)) or attempt:
                    self.thread_errors.add((mailbox, inb.message_id))
                    na.log(f"auto-negotiator: thread_messages {mailbox}/{label} skipped ({type(exc).__name__})")
                    return False
        return conn


# -- sending a reply: EVERY gate -------------------------------------------------------------------------------------------------------
@dataclass
class ReplyResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    retry: bool = False                                          # the only problems are timing ones (gap / window / waking): try again later
    ambiguous: bool = False                                      # SMTP may have taken it: the outbox settles it; never send it again
    duplicate: bool = False                                      # v8.2.9: this message was already answered from this mailbox: never again
    message_id: str = ""
    subject: str = ""
    to: str = ""
    body: str = ""


TIMING = ("3-minute gap", "outside the send window", "waking from sleep", "24-hour cap reached")


def reply_subject(subject: str) -> str:
    s = re.sub(r"^(?:\s*re\s*:\s*)+", "", subject or "", flags=re.I).strip()
    return f"Re: {s}" if s else "Re:"


# A signature or detail nobody filled in. 2026-12-02/03: three replies went out signed "Operator / Your Company LLC".
_UNFILLED = re.compile(r"(?i)\byour company\b|^[ \t]*operator[ \t]*,?[ \t]*$|\[[^\]\n]{0,40}\b(?:name|phone|number|e-?mail|company|address|date|price|amount)\b[^\]\n]{0,40}\]|\{\{.*?\}\}", re.M)


def recent_manual_or_outbound_guard(
    inb: Inbound,
    *,
    external: list[tuple] | None = None,
    inbox_msgs: list[Inbound] | None = None,
    now: datetime | None = None,
    hours: float = 48.0,
) -> str | None:
    """Block stale automated replies if an outbound reply went out after `inb`, within 48h without a newer inbound, or a newer inbound arrived."""
    sender = str(inb.sender or "").strip().lower()
    if not sender:
        return None
    inb_dt = inb.date.astimezone(timezone.utc) if getattr(inb, "date", None) else None
    thread_sent = []
    for m in external or ():
        rcpts = {str(r).strip().lower() for r in (m[1] or ())}
        if sender in rcpts and sent_matches(inb, m) and getattr(m[0], "astimezone", None):
            thread_sent.append(m[0].astimezone(timezone.utc))
    latest_sent = max(thread_sent, default=None)
    latest_inb = inb_dt
    for m in inbox_msgs or ():
        if same_thread(inb, m) and str(getattr(m, "sender", "") or "").strip().lower() == sender and getattr(m, "date", None):
            mdt = m.date.astimezone(timezone.utc)
            if inb_dt is not None and mdt > inb_dt and getattr(m, "message_id", None) != inb.message_id:
                return "superseded: a newer inbound reply already arrived on this thread"
            if latest_inb is None or mdt > latest_inb:
                latest_inb = mdt
    if latest_sent is not None:
        if inb_dt is not None and latest_sent > inb_dt:
            return "already answered: an outbound reply was sent after this inbound message"
        if now is not None:
            now_u = now.astimezone(timezone.utc)
            if (now_u - latest_sent).total_seconds() < float(hours) * 3600.0 and (latest_inb is None or latest_sent >= latest_inb):
                return f"recent outbound: a reply went out within {int(hours)}h with no newer inbound"
    return None


def conversation_kind(scenario: str) -> str:
    """v6.6: the may_send kind of a reply scenario: a check-in / follow-up is unprompted, a salvage is a salvage, anything else answers them
    when they wrote last ("auto")."""
    s = str(scenario or "").upper()
    if "SALVAGE" in s:
        return "salvage"
    if any(w in s for w in ("CHECKIN", "CHECK_IN", "FOLLOWUP", "FOLLOW_UP", "BACKUP_7D", "BUMP")):
        return "warm_followup"
    return "auto"


def _fresh_sent_messages(io: Any, mailbox: str) -> list[tuple]:
    """Read Sent fresh (bypassing GmailIO's in-pass memo) for final pre-send guards without breaking non-GmailIO test stubs."""
    if isinstance(GmailIO, type) and isinstance(io, GmailIO):
        return io.sent_messages(mailbox, bypass_cache=True)
    return io.sent_messages(mailbox)


def check_reply(inb: Inbound, body: str, *, rec: dict[str, Any] | None, io: Any, st: dict[str, Any], now: datetime, auto: bool, state: str | None = None,
                price_ok: bool = False, phone_ok: bool = False, clarification: bool = False, unlocked=(), capped: bool | None = None,
                scenario: str = "") -> ReplyResult:
    """Every send-time gate for one reply. `auto` makes it stricter (price-free, send window, mailbox not paused); a manual reply keeps 8 AM-8 PM ET."""
    na = _na()
    res = ReplyResult(True, to=inb.sender, subject=reply_subject(inb.subject), body=body)
    bad: list[str] = []
    warn: list[str] = []
    acct = io.account(inb.mailbox)
    if not body.strip():
        bad.append("empty reply body")
    from engine.outreach_policy import copy_error
    if error := copy_error(body):
        bad.append(error)
    if any(stopped(st, addr) or na.suppression_reason(addr, now) for addr in inb.cc):
        bad.append("a CC recipient is suppressed")
    if _UNFILLED.search(body):
        bad.append("the text holds an unfilled placeholder (signature, name or contact detail): fix the operator settings")
    if inb.voice or inb.bounce or inb.own or inb.auto or inb.bulk:
        bad.append("not a human e-mail thread (Voice text, bounce, automatic or our own message): no e-mail reply")
    if rec is None:
        bad.append("the sender is not someone we wrote to (no matching record): replies go only to known recipients")
    from engine import send_lockdown        # v8.2.2: the primary and the seller side of signed deals are operator-only (operator sends run in operator())
    if lock := send_lockdown.email_block([inb.sender, *inb.cc], primary=bool(getattr(acct, "primary", False) or inb.mailbox == "primary")):
        bad.append(lock)
    to = inb.sender
    if stopped(st, to):
        bad.append("the address is on the do-not-contact list")
    bounced = st.get("bounced") or {}
    if to in {str(b).lower() for b in (bounced.keys() if isinstance(bounced, dict) else bounced)}:
        bad.append("the address bounced")
    if na.backoff_until(st, to, now) or na.backoff_until(na.load_state(), to, now):
        bad.append("their mailbox is full: backing off")
    if any(na.normalize_counterparty(i.get("recipient")) == na.normalize_counterparty(to) for i in na.outbox_unresolved()):
        bad.append("an earlier send to them is still unconfirmed (checking Gmail Sent): nothing more until it is settled")
    wake_exempt = WAKE_HOLD_BYPASS_WARM and (
        clarification
        or str(scenario or "").startswith(("AI_", "LIVE_", "CEO_"))
        or (rec is not None and not rec.get("ambiguous"))
    )
    if auto and na.wake_hold(st, now) and not wake_exempt:
        bad.append("waking from sleep: automatic replies wait for the settling pause")
    if auto and rec is not None and rec.get("ambiguous") and not clarification:
        bad.append("it is not clear which house they mean: the operator answers")
    from core import opt_out as _oo
    theirs = _oo.scrub(core_text(inb.text))                                 # v6.7: a negotiating "not interested in <terms>" is not a stop
    from engine.deal_ledger import HOSTILE
    if na.is_opt_out(theirs) or HOSTILE.search(theirs) or (_HARD_STOP.search(theirs) and not auto):
        bad.append("their message is an opt-out / hard pass: no reply")
    track = (rec or {}).get("track") or "deal"
    status = na.status_for(rec) if rec and rec.get("street") else None
    if status and (status.get("status") in ("sold", "dead") or
                   status.get("status") == "under_contract" and track != "partner"):
        if scenario != "WALKTHROUGH_COURTESY":
            (bad if auto else warn).append(f"thread is marked {status['status']}")
    stt = (state or (rec or {}).get("state") or "").upper()
    if not stt and not clarification and not (track == "partner" and not na.sg.names_a_property(body)):
        bad.append("state unknown for this thread: the state gate cannot clear it")
    item = {"state": stt, "zip": (rec or {}).get("zip") or "", "city": (rec or {}).get("city") or "", "track": track, "body": body}
    why = None if clarification and not stt else na.state_block(item, body)  # an empty / generic state fails closed inside the gate for anything property-specific
    if why:
        bad.append(why)
    problems = [p for p in na.hc.lint(body) if "words above the signature" not in p]
    if auto:
        problems = na.hc.lint(body)
    bad.extend(f"copy lint: {p}" for p in problems)
    body_head = na.hc.split_signature(body)[0] if na.hc.MAILBOX_SIGNATURES else body
    if auto and not price_ok and re.search(r"\$\s?\d|\b\d{1,3},\d{3}\b|\b\d{2,3}\s?[kK]\b", body_head):
        bad.append("an automatic reply must be price-free")
    if auto and not phone_ok and _PHONE.search(body_head):
        bad.append("an automatic reply may not contain a phone number")
    if track == "partner":
        problems = na.partner_copy_problems(body, (rec or {}).get("company") or "", cold=False)
        if unlocked:
            from engine import deal_ledger, photo_packer
            deals = deal_ledger.doc()["deals"]
            if all(photo_packer.confirmed(deals.get(key, {}), inb.sender)
                   and deals[key]["buyers"][inb.sender].get("confirmation_message_id") == inb.message_id
                   for key in unlocked):
                problems = [p for p in problems if not p.startswith("a street address (")]
        bad.extend(f"buyer guard: {p}" for p in problems)
    if auto and rec is not None and not (convo := conversation.may_send(
            to, "email", conversation_kind(scenario), body, street_of(rec, inb), now, mailbox=inb.mailbox,
            canonical=str(rec.get("canonical_property_id") or ""), extra_contacts=[rec.get("agent_phone") or ""])):
        bad.append(f"conversation: {convo.reason}")                  # v6.6: the one gate (ball, re-ask, repeats, annoyed, cadence, mailbox)
    if track != "partner" and rec is not None:
        audit_bad, audit_warn = thread_audit(inb, body, rec=rec, io=io, state=stt, auto=auto)
        bad.extend(audit_bad)
        warn.extend(audit_warn)
    paused = na.pause_active(st, now, acct.id) if auto and acct else None
    if paused:
        if "hard bounce" in str((paused or {}).get("why", "")).lower() and rec is not None:
            warn.append("the mailbox's bounce brake is on (cold mail); a reply inside a live thread cannot bounce a new address, so it may go")
        else:
            bad.append("the mailbox is paused")
    msgs = _fresh_sent_messages(io, inb.mailbox)
    since = now.astimezone(timezone.utc) - timedelta(hours=24)
    own = set(io.own_addresses())
    external = [m for m in msgs if (set(m[1]) - own)]
    if auto:
        if anti := recent_manual_or_outbound_guard(inb, external=external, now=now):
            bad.append(anti)
    replies = [m for m in external if m[0] >= since and re.match(r"(?i)\s*re\s*:", str(m[2] or ""))]
    salvage_exempt = SALVAGE_DRAIN_V78 and str(scenario or "") == "SALVAGE" and not price_ok
    if not salvage_exempt and (auto if capped is None else capped) and acct is not None and (why := na.daily_cap_block(
            acct, st, now, gmail_external=sum(1 for m in external if m[0] >= since), thread_reply=True)):
        bad.append(why)                                    # v5.6: an automated or scheduled reply uses the mailbox's one 24 h cap
    if len(replies) >= REPLY_CAP_24H:
        bad.append(f"mailbox reply cap reached ({len(replies)} replies in 24 h, limit {REPLY_CAP_24H})")
    last = max((m[0] for m in external), default=None)
    p0_p1_bypass = False
    if P0_P1_FAST_LANE and auto:
        live_inb = last is not None and 0 <= (inb.date.astimezone(timezone.utc) - last).total_seconds() <= 900
        if track == "partner" and unlocked or live_inb or str(scenario or "").startswith(("AI_BUYER_REPLY", "LIVE_")):
            p0_p1_bypass = True
    if not p0_p1_bypass and last is not None and (now.astimezone(timezone.utc) - last).total_seconds() < REPLY_GAP_SECONDS:
        wait = int(REPLY_GAP_SECONDS - (now.astimezone(timezone.utc) - last).total_seconds())
        bad.append(f"3-minute gap: this mailbox sent a message {int(REPLY_GAP_SECONDS - wait)} s ago, wait {wait} s")
    n = _et(now)
    if auto:
        if not na.reply_window_open(now):
            bad.append("outside the send window (8 AM-8 PM ET, any day)")
    elif HUMAN_HOURS != ((0, 0), (24, 0)):
        lo = n.replace(hour=HUMAN_HOURS[0][0], minute=HUMAN_HOURS[0][1], second=0, microsecond=0)
        hi = n.replace(hour=HUMAN_HOURS[1][0], minute=HUMAN_HOURS[1][1], second=0, microsecond=0)
        if not lo <= n < hi:
            bad.append("outside the send window (8 AM-8 PM ET for a reply)")
    res.problems, res.warnings = bad, warn
    res.ok = not bad
    res.retry = bool(bad) and all(any(t in p for t in TIMING) for p in bad)
    return res


_AUDIT_HARD = ("no walker or confirmed slot", "above the ceiling", "already turned down", "funds or a funding partner", "wholesalers")


def thread_audit(inb: Inbound, body: str, *, rec: dict[str, Any], io: Any, state: str = "", auto: bool = True) -> tuple[list[str], list[str]]:
    """v5.9: the offer-ladder self-audit against the whole thread (our sent messages, their replies) and the deal ledger.
    Automatic replies: every problem blocks. A reply the operator typed: numbers above the ceiling / turned down, funds claims and a
    no-wholesaler deal still block; a repeated question or a bare acknowledgment is only a warning."""
    from engine import deal_ledger, offer_ladder
    history: list[Any] = []
    if hasattr(io, "thread_messages"):
        try:
            history = list(io.thread_messages(inb.mailbox, inb) or [])
        except Exception:                                              # noqa: BLE001 - an unreadable thread: audit what we have
            history = []
    ours = [str(getattr(m, "text", "") or "") for m in history if getattr(m, "own", False) or getattr(m, "folder", "") == "sent"]
    theirs = [str(getattr(m, "text", "") or "") for m in history if not (getattr(m, "own", False) or getattr(m, "folder", "") == "sent")]
    theirs.append(core_text(inb.text))
    try:
        deal = deal_ledger.doc()["deals"].get(deal_ledger.identifier(street_of(rec, inb) or str(rec.get("street") or ""), state or str(rec.get("state") or "").upper()), {})
    except Exception:                                                  # noqa: BLE001
        deal = {}
    key = deal_ledger.identifier(street_of(rec, inb) or str(rec.get("street") or ""), state or str(rec.get("state") or "").upper())
    problems = offer_ladder.self_audit(body, deal=deal, rec=rec, ours=ours, theirs=theirs, key=key)
    from engine import text_rules
    if text_rules.STRICT_BOOKED and (why := text_rules.booked_claim_problem(body, deal=deal or {"id": key})):
        problems.append(why)                                           # v6.8: no "walkthrough confirmed" with nothing booked
    if auto:
        return [f"self-audit: {p}" for p in problems], []
    hard = [p for p in problems if any(k in p for k in _AUDIT_HARD)]
    return [f"self-audit: {p}" for p in hard], [f"self-audit: {p}" for p in problems if p not in hard]


def build_reply_message(inb: Inbound, body: str, account: Any, *, attachments=None, subject=None) -> tuple[Any, str]:
    na = _na()
    refs = " ".join(dict.fromkeys(filter(None, [*inb.references, inb.in_reply_to, inb.message_id]))) if inb.message_id else ""
    msg, mid = na.build_message(inb.sender, subject or reply_subject(inb.subject), body, cold=False, in_reply_to=inb.message_id or None, references=refs or None,
                            **({"attachments": attachments} if attachments else {}), **na._kw(account))
    if inb.cc:
        msg["Cc"] = ", ".join(dict.fromkeys(inb.cc))
    return msg, mid


# v7.4 (2026-12-12): our own "I'll step back / can't get to $X" closes the thread for the warm follow-up sweep.
STEP_BACK = re.compile(r"(?i)step back for now|(?:i(?:'ll| will| am going to|'m going to) )(?:step back|pass)\b|can'?t get to \$|can'?t get (?:to|there) on|"
                       r"(?:do|does)(?: not|n'?t) reach \$|more than (?:i|the house) can pay")


def reply_log_entry(inb: Inbound, rec: dict[str, Any] | None, mid: str, subject: str, now: datetime, *, auto: bool, scenario: str = "") -> dict[str, Any]:
    na = _na()
    r = rec or {}
    return {"timestamp": na.utc_iso(now), "wave": "reply", "kind": "reply", "to": inb.sender, "subject": subject, "status": "sent", "message_id": mid,
            "account": inb.mailbox, "in_reply_to": inb.message_id, "street": r.get("street") or "", "state": r.get("state") or "", "track": r.get("track") or "deal", "auto": bool(auto),
            **({k: r[k] for k in ("canonical_property_id", "zip", "city") if r.get(k)}), **({"scenario": scenario} if scenario else {})}


def log_reply(inb: Inbound, rec: dict[str, Any] | None, mid: str, subject: str, now: datetime, *, auto: bool, scenario: str = "", source: str = "") -> None:
    """Append to chat3_send_log.json (atomic, locked): the operator's log of everything sent. A "Re:" reply is a warm send (no cold slot); the message also lands in
    Gmail Sent, which is what suppresses the Touch-2 bump (the operator-engaged test reads Sent)."""
    na = _na()
    entry = reply_log_entry(inb, rec, mid, subject, now, auto=auto, scenario=scenario)
    if STEP_BACK.search(str(getattr(inb, "_sent_body", "") or "")):        # v7.4: no warm bump after we told them the number doesn't work
        entry["stepped_back"] = True
    na._append_log(entry, na.LOG_PATH)
    conversation.outbound_email(inb.sender, getattr(inb, "_sent_body", ""), kind=conversation_kind(scenario) if auto else "reply",
                                mailbox=inb.mailbox, street=street_of(rec, inb), canonical=str((rec or {}).get("canonical_property_id") or ""),
                                message_id=mid, now=now, automated=bool(auto))
    tm.record("send", event_ts=now, mailbox_id=inb.mailbox, state=(rec or {}).get("state"), channel="email", script_variant=f"reply:{scenario or 'manual'}" + (f";source={source}" if source else ""),
              thread_key=tm.thread_key(na.normalize_street(street_of(rec, inb)), (rec or {}).get("canonical_property_id")),
              distress_segment=("buyer" if (rec or {}).get("track") == "partner" else None), detail=("auto" if auto else "operator"), dedupe=f"send:{tm.mid_key(mid)}")


def scrub_media_asks(body: str, rec: dict[str, Any] | None, inb: Inbound | None, state: str | None = None) -> str:
    """v6.7 send-time net: an automatic reply on a house whose listing already shows photos loses every photo / video request (one question
    the listing doesn't answer goes in its place). Any lookup failure leaves the body as drafted."""
    from engine import listing_media
    if not listing_media.ENABLED or not listing_media.asks_for_media(body):
        return body
    try:
        street = street_of(rec, inb)
        stt = state or (rec or {}).get("state") or ""
        if not listing_media.for_street(street, stt, rec or {}):
            return body
        from engine import deal_ledger
        deal = deal_ledger.doc().get("deals", {}).get(deal_ledger.identifier(street, stt), {})
        known = [k for k, v in (deal.get("facts") or {}).items() if v]
        return listing_media.strip_media_asks(body, known=known)
    except Exception:                                            # noqa: BLE001
        __import__("logging").getLogger(__name__).warning("photo-ask scrub skipped", exc_info=True)
        return body


def _pof_line(street: str, state: str) -> str:
    """v7.3: the deal's proof-of-funds sentence (engine/pof.answer_for: a conditional lender approval on record is described as one)."""
    from engine import pof
    return pof.answer_for(street, state)


ANSWERED_ONCE = True                 # v8.2.9 (Dec 18): a pass that crashed after SMTP left its scheduled / pending item on disk and the next pass sent it
ANSWERED_WINDOW = timedelta(hours=72)  # again (6 identical replies on one thread, 3 on another). A source message is answered once per mailbox in 72 h.


def already_answered(inb: Inbound, now: datetime, *, operator_send: bool = False) -> str:
    """Why this inbound message counts as answered already from its own mailbox ("" = not answered): an outbox intent that went out or is in doubt
    (PENDING_SEND / AMBIGUOUS_PENDING / CONFIRMED_SENT, its log entry's in_reply_to) or a sent row in the send log. Both are written at SMTP time,
    before the pass saves its own state, so a crash later in the pass can no longer make a resend. The operator's own direct reply (not scheduled)
    is never held: a second answer by hand is the operator's choice. An unreadable record holds the send (fail closed)."""
    src = str(getattr(inb, "message_id", "") or "")
    if not ANSWERED_ONCE or operator_send or not src:
        return ""
    na = _na()
    to = na.normalize_counterparty(inb.sender)
    since = now - ANSWERED_WINDOW

    def recent(stamp: Any) -> bool:
        when = na.parse_iso(stamp)
        return when is None or when >= since

    try:
        for i in na.outbox_load().get("intents") or []:
            entry = i.get("log_entry") if isinstance(i.get("log_entry"), dict) else {}
            if (i.get("status") != "CONFIRMED_FAILED" and (i.get("source_message_id") or entry.get("in_reply_to")) == src
                    and i.get("mailbox") == inb.mailbox and na.normalize_counterparty(i.get("recipient")) == to and recent(i.get("created_at_utc"))):
                return f"already answered from {inb.mailbox} ({i.get('status')}): never sent twice"
        raw = na.read_json(na.LOG_PATH, {}) or {}
        for row in (raw.get("sends") or []) if isinstance(raw, dict) else []:
            if (row.get("in_reply_to") == src and row.get("account") == inb.mailbox and str(row.get("status") or "sent") == "sent"
                    and na.normalize_counterparty(row.get("to")) == to and recent(row.get("timestamp"))):
                return f"already answered from {inb.mailbox} (send log): never sent twice"
    except Exception as exc:                                      # noqa: BLE001
        return f"answered-once record unreadable ({type(exc).__name__}): held"
    return ""


def send_reply(inb: Inbound, body: str, *, io: Any, st: dict[str, Any], idx: ThreadIndex, now: datetime, auto: bool = False, dry_run: bool = False,
               scenario: str = "", state: str | None = None, price_ok: bool = False, phone_ok: bool = False,
               attachments: list[str] | None = None, subject: str | None = None, unlocked=(), source: str = "",
               rec_override: dict[str, Any] | None = None, capped: bool | None = None, once: bool = False) -> ReplyResult:
    """Check every gate, then (unless dry-run) send one threaded reply FROM the mailbox that owns the thread and log it. The intent is on disk before SMTP;
    an uncertain failure (dropped line, timeout) is settled by the outbox against Gmail Sent and is never retried or sent from another mailbox."""
    rec = rec_override if rec_override is not None else idx.relate(inb)
    if rec is not None and rec.get("notice"):
        return ReplyResult(False, problems=["a transaction-platform notice (dotloop): no answer goes to it"])
    body = _na().hc.strip_reply_footer(body)          # drafts queued earlier still hold the old footer
    body = _na().hc.sanitize_greeting(body)           # v6.0 item 11: "Hi <<<," -> "Hi there,"
    body = conversation.repair_greeting(inb.sender, body, texts=[inb.text], stored=str((rec or {}).get("agent_name") or ""),
                                        display=inb.sender_name, extra_contacts=[(rec or {}).get("agent_phone") or ""])   # v7.0
    if auto and (rec or {}).get("track") != "partner":   # v6.7: never ask for photos / a video the listing already shows (operator sends untouched)
        body = scrub_media_asks(body, rec, inb, state)
    if auto and (rec or {}).get("track") != "partner" and str(state or (rec or {}).get("state") or "").upper() == "MI":
        from engine import walkthrough_policy                       # v7.3: Michigan seller threads say "my local investment partner",
        body = walkthrough_policy.soften(body, {"state": "MI"})      # never "my cash buyer" (it had run on one SMS path only)
    if auto and (scenario in {"AUTO_QUAL", "ROUTINE"} or scenario.startswith("TIER1_")):
        from engine import ai_negotiator, deal_ledger
        convo = ai_negotiator.thread_history(io, inb)
        info = rec or {}
        stt = state or info.get("state") or ""
        deal = deal_ledger.doc()["deals"].get(deal_ledger.identifier(street_of(rec, inb), stt), {})
        known = {**(deal.get("facts") or {}), **{
            name: value for row in convo if row["from"] == "them"
            for name, value in deal_ledger.facts(row["text"]).items()
        }}
        core = core_text(body)
        reduced = ai_negotiator.distinct_questions(core, convo, known)
        if reduced != core:
            if not ai_negotiator.closer_step(reduced):
                return ReplyResult(False, problems=["questions already answered in this thread"])
            body = with_footer(reduced, state=stt, account=io.account(inb.mailbox))
    try:
        res = check_reply(inb, body, rec=rec, io=io, st=st, now=now, auto=auto, state=state, price_ok=price_ok, phone_ok=phone_ok,
                          clarification=scenario == "AI_CLARIFY_PROPERTY" and not attachments and not price_ok, unlocked=unlocked,
                          capped=(auto or scenario == "SCHEDULED_MANUAL") if capped is None else bool(capped), scenario=scenario)
    except (OSError, imaplib.IMAP4.error):
        return ReplyResult(False, retry=True, problems=["mailbox evidence temporarily unreadable"])
    if dry_run or not res.ok:
        return res
    na = _na()
    from engine import send_lockdown
    if why := already_answered(inb, now, operator_send=send_lockdown.operator_active() and not once):
        res.ok = False
        res.duplicate = True
        res.problems.append(why)
        return res
    acct = io.account(inb.mailbox)
    if auto:
        subject = None
    try:
        msg, mid = build_reply_message(inb, body, acct, attachments=attachments, subject=subject)
    except (OSError, ValueError) as exc:
        res.ok = False
        res.problems.append(f"attachment unavailable: {type(exc).__name__}")
        return res
    res.subject = subject or res.subject
    res.message_id = mid
    from engine import outbound_authorization
    deal_for_gate = None
    deal_error = ""
    if rec and rec.get("street"):
        from engine import deal_ledger
        try:
            deals_map = deal_ledger.doc().get("deals") or {}
            deal_key = deal_ledger.identifier(street_of(rec, inb), state or rec.get("state") or "")
            deal_for_gate = deals_map.get(deal_key)
            if deal_for_gate is None:
                for cand_id in (rec.get("deal_id"), rec.get("id")):
                    if cand_id and cand_id in deals_map:
                        deal_for_gate = deals_map[cand_id]
                        break
            if deal_for_gate is None:
                def _norm_st(s: str) -> str:
                    s = re.sub(r"[^a-z0-9 ]+", " ", str(s or "").lower())
                    repl = {"avenue": "ave", "street": "st", "drive": "dr", "road": "rd", "lane": "ln",
                            "court": "ct", "boulevard": "blvd", "circle": "cir", "place": "pl",
                            "north": "n", "south": "s", "east": "e", "west": "w"}
                    return "".join(repl.get(tok, tok) for tok in s.split())
                want_st = _norm_st(street_of(rec, inb))
                want_state = str(state or rec.get("state") or "").strip().lower()
                if want_st:
                    for cand in deals_map.values():
                        if not isinstance(cand, dict):
                            continue
                        if want_state and str(cand.get("state") or "").strip().lower() != want_state:
                            continue
                        if _norm_st(cand.get("street") or cand.get("address") or "") == want_st:
                            deal_for_gate = cand
                            break
        except Exception as exc:                                   # noqa: BLE001 - unreadable deal evidence refuses the send
            deal_error = f"deal safety evidence is unavailable ({type(exc).__name__}): refusing (fail closed)"
    if deal_error:
        res.ok = False
        res.problems.append(deal_error)
        return res
    gate = outbound_authorization.authorize_email(
        msg, primary=bool(getattr(acct, "primary", False) or inb.mailbox == "primary"), deal=deal_for_gate,
        purpose=("notice" if send_lockdown.operator_active() else
                 "automatic_reply" if auto else "scheduled_reply" if scenario == "SCHEDULED_MANUAL" else "reply"),
        operator=send_lockdown.operator_active())
    if not gate.allowed:
        res.ok = False
        res.problems.append(gate.reason)
        return res
    entry = reply_log_entry(inb, rec, mid, res.subject, now, auto=auto, scenario=scenario)
    try:
        intent = na.outbox_add(message_id=mid, mailbox=inb.mailbox, recipient=inb.sender, kind="reply", now=now, canonical_property_id=(rec or {}).get("canonical_property_id"),
                               subject=res.subject, extra={"log_entry": entry, "source_message_id": inb.message_id})
    except na.DispatchBlocked as exc:
        res.ok = False
        res.problems.append(str(exc))
        return res
    try:
        with na.dispatch_guard(inb.sender, now):
            io.send(msg, inb.mailbox)
        if hasattr(io, "invalidate_sent_cache"):
            io.invalidate_sent_cache(inb.mailbox)
    except na.DispatchBlocked as exc:                            # a stop request landed between the gates and the send
        na.outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", last_error=str(exc)[:120])
        res.ok = False
        res.problems.append(str(exc))
        return res
    except Exception as exc:                                     # noqa: BLE001
        res.ok = False
        what = f"{type(exc).__name__}: {na.mail.redact(str(exc))[:160]}"
        if na.classify_send_failure(exc) == "ambiguous":
            res.ambiguous = True
            na.outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING", last_error=type(exc).__name__,
                             next_check_at=na.utc_iso(now + timedelta(seconds=na.RECONCILE_BACKOFF[0])))
            res.problems.append(f"SMTP unconfirmed ({what}): checking Gmail Sent; it is NOT sent again")
            return res
        na.outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", last_error=type(exc).__name__)
        res.retry = na.mail.is_transient(exc)
        res.problems.append(f"SMTP failed: {what}")
        return res
    na.outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=na.utc_iso(now))
    na.touch_account(inb.mailbox, last_smtp_accept=na.utc_iso(now))
    inb._sent_body = body                                        # v6.6: the conversation store reads it (hash + slots only)
    log_reply(inb, rec, mid, res.subject, now, auto=auto, scenario=scenario, source=source)
    return res


# -- alerts and drafts -------------------------------------------------------------------------------------------------------------------
def alert_text(item: dict[str, Any]) -> tuple[str, str]:
    subject = f"{ALERT_TAG} #{item['id']}] {item['scenario']}: {item.get('street') or item.get('subject') or item['from']} ({item['mailbox']})"[:150]
    lines = [f"Scenario: {item['scenario']}  ({'SHADOW: would have gone out by itself' if item.get('mode') == 'shadow' else 'needs your decision'})",
             f"Mailbox: {item['mailbox']}   Folder: {item.get('folder')}   UID: {item.get('uid')}",
             f"From: {item['from']}   State: {item.get('state') or '?'}   Track: {item.get('track')}",
             f"Why: {'; '.join(item.get('reasons') or [])}"]
    if item.get("llm"):
        lines.append("AI decision: " + "; ".join(f"{k}={v}" for k, v in item["llm"].items() if v not in (None, "", [])))
    lines += ["", "THEIR WORDS:", item.get("their", "")[:700], ""]
    if item.get("body"):
        lines += ["DRAFT REPLY:", item["body"], ""]
    else:
        lines += ["No reply is drafted for this one.", ""]
    lines += ["Send it:   .venv/bin/python scripts/mail_hub.py --approvals send %d" % item["id"],
              "Edit it:   .venv/bin/python scripts/mail_hub.py --approvals edit %d --body-file <file>" % item["id"],
              "Reject it: .venv/bin/python scripts/mail_hub.py --approvals reject %d" % item["id"]]
    return subject, "\n".join(lines)


def conv_key(inb: Inbound, street: str) -> str:
    """The canonical conversation: this mailbox, this sender, this house (a new thread from the same agent about the same house is the same conversation)."""
    return f"{inb.mailbox}|{str(inb.sender).lower()}|{_na().normalize_street(street)}"


def close_courtesy_thread(inb: Inbound, core: str, rec: dict[str, Any], io: Any, st: dict[str, Any]) -> bool:
    """Suppress a polite acknowledgment of the latest outbound pass in this conversation."""
    if not short_courtesy(core):
        return False
    key = conv_key(inb, street_of(rec, inb))
    closed = st.get("closed_courtesy") or {}
    if closed.get(key) != inb.message_id:
        read_thread = getattr(io, "thread_messages", None)
        if read_thread is None:
            return False
        try:
            history = read_thread(inb.mailbox, inb)
        except (OSError, imaplib.IMAP4.error):
            return False
        outbound = max((m for m in history
                        if (m.own or m.folder == "sent") and m.date < inb.date and inb.sender in m.recipients),
                       key=lambda m: m.date, default=None)
        if outbound is None or not _OUR_PASS.search(core_text(outbound.text)):
            return False
        st.setdefault("closed_courtesy", {})[key] = inb.message_id
    pending_key = thread_key(rec, inb)
    for lane in ("pending", "ai_pending", "ai_followups"):
        pending = st.get(lane, {})
        item = pending.get(pending_key)
        if item and item.get("mailbox") == inb.mailbox and item.get("from") == inb.sender:
            when = _na().parse_iso(item.get("date"))
            if when and when <= inb.date:
                pending.pop(pending_key, None)
    return True


def invalidate_stale_drafts(io: Any, now: datetime) -> int:
    """A pending system draft whose conversation the operator (or another session) already answered by hand in Gmail is stale: supersede it so it can never be approved
    on top of the manual reply. Sent mail is read per mailbox once."""
    na = _na()
    own = set(io.own_addresses())
    cache: dict[str, list[tuple]] = {}
    n = 0
    for item in load_approvals()["items"]:
        if item.get("status") != "pending" or item.get("kind") == "escalation" or not item.get("from"):
            continue
        box = str(item.get("mailbox") or "")
        if box not in cache:
            try:
                cache[box] = io.sent_messages(box)
            except Exception:                                    # noqa: BLE001 - "can't tell" never invalidates a draft
                cache[box] = []
        when = na.parse_iso(item.get("date"))
        if when and any(m[0] > when and str(item["from"]).lower() in m[1] and (set(m[1]) - own) for m in cache[box]):
            update_approval(item["id"], status="superseded", superseded_by="manual_reply", superseded_at=na.utc_iso(now), superseded_why="answered by hand in Gmail")
            n += 1
    return n


def _telemetry_inbound(inb: Inbound, scenario: str, rec: dict[str, Any] | None, state: str, street: str, now: datetime) -> None:
    """Ledger rows for one inbound reply the engine read: the reply itself (once per Message-ID, whichever reader saw it first), a seller price floor, an opt-out."""
    mk = tm.mid_key(inb.message_id) or f"u{inb.mailbox}{inb.uid}"
    common = {"event_ts": inb.date or now, "thread_key": tm.thread_key(_na().normalize_street(street), (rec or {}).get("canonical_property_id")), "mailbox_id": inb.mailbox, "state": state or (rec or {}).get("state"),
              "channel": "email", "distress_segment": ("buyer" if (rec or {}).get("track") == "partner" else None)}
    tm.record("reply", detail=f"scenario={scenario}", dedupe=f"reply:{mk}", **common)
    if scenario == "PRICE_FLOOR":
        tm.record("net_floor", detail="scenario=PRICE_FLOOR", dedupe=f"floor:{mk}", **common)
    elif scenario == "OPT_OUT":
        tm.record("opt_out", detail="scenario=OPT_OUT", dedupe=f"optout:{mk}", **common)


def queue_for_approval(inb: Inbound, verdict: Verdict, rec: dict[str, Any] | None, *, io: Any, now: datetime, mode: str, state: str | None,
                       account: Any = None, notify: bool = True, body_core: str | None = None, extra: dict[str, Any] | None = None, scenario: str | None = None,
                       kind: str | None = None) -> dict[str, Any]:
    """`body_core` (the LLM engine's own draft, before the footer) replaces the scenario template; `extra` is stored on the entry as `llm` and shown in the alert. `scenario` names the row (the LLM engine's REVIEW / READY-TO-SIGN ...; the template still follows the verdict); `kind` marks
    a row that is not a reply to send ("escalation": the operator's packet e-mail is the alert and `--approvals reject` acknowledges it, "review": a REVIEW with an editable draft)."""
    na = _na()
    stt = (state or (rec or {}).get("state") or "").upper()
    first = first_name(inb.sender_name or (rec or {}).get("agent_name") or "")
    street = street_of(rec, inb)
    core = body_core if body_core is not None else compose(verdict.scenario, state=stt, first=first, street=street)
    buy_box = False
    reg_profile: dict[str, Any] = {}
    try:                                                         # v6.0 item 12: a buy box goes into the registry and gets the fixed first-look answer
        from engine import anthropic_dispo_brain as brain
        sender_cf = str(inb.sender or "").strip().casefold()
        if sender_cf:
            reg_profile = next((dict(r) for r in brain.registry() if str(r.get("email") or "").strip().casefold() == sender_cf), {})
        theirs = verdict.core or core_text(inb.text)
        if (brain.buyer_box(theirs) or (rec or {}).get("track") == "partner" and brain.has_buy_box(theirs)) and verdict.scenario != "OPT_OUT":
            brain.remember_buy_box(reg_profile, theirs, now, email=inb.sender, name=inb.sender_name, source="buy_box_reply")
            if body_core is None:
                core = f"Hi {first or 'there'},\n\n" + brain.first_look(theirs, reg_profile, channel="email", email=inb.sender)
                buy_box = True
    except Exception as exc:                                     # noqa: BLE001 - the registry note never stops the queue
        na.log(f"buy-box intake failed ({type(exc).__name__})")
    if body_core is None and not buy_box and verdict.scenario == "BUYER_REPLY":
        core = buyer_reply_draft(first, verdict.core or core_text(inb.text), subject=inb.subject, profile=reg_profile, state=stt)
    body = with_footer(core, state=stt, account=account or io.account(inb.mailbox))
    barred = verdict.scenario != "OPT_OUT" and stopped({}, inb.sender)       # read fresh: a stop may have landed a second ago
    if barred:
        body, notify = "", False
    entry = {"mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": inb.message_id, "references": list(inb.references), "in_reply_to": inb.in_reply_to, "from": inb.sender,
             "from_name": inb.sender_name, "subject": inb.subject, "street": street, "state": stt, "track": (rec or {}).get("track") or "unknown",
             "conv": conv_key(inb, street), "scenario": scenario or verdict.scenario, "reasons": verdict.reasons, "their": verdict.core[:900], "body": body, "mode": mode,
             "date": inb.date.isoformat(), "weight": reply_weight(scenario or verdict.scenario), "attachments": [a.filename for a in inb.attachments], "draft": False,
             "expires": na.utc_iso(now + timedelta(hours=SHADOW_HOURS)) if mode == "shadow" else None, **({"llm": extra} if extra else {}), **({"kind": kind} if kind else {}),
             **({"buy_box_reply": True} if buy_box else {})}
    item = add_approval(entry)
    _telemetry_inbound(inb, verdict.scenario, rec, stt, street, now)
    if verdict.scenario == "COURTESY_CLOSE" or barred:           # nothing to answer (or they asked us to stop): kept on file, no draft, no alert
        return update_approval(item["id"], status="info", **({"note": "on the do-not-contact list"} if barred else {}))
    if item.get("alerted") or item.get("status") != "pending":
        return item
    if notify:
        from engine import desk_alerts
        desk_alerts.record("REVIEW", inb.message_id, now=now)
    return item


def inbound_from_approval(item: dict[str, Any]) -> Inbound:
    na = _na()
    return Inbound(mailbox=item["mailbox"], folder=item.get("folder") or "inbox", uid=int(item.get("uid") or 0), message_id=item.get("message_id") or "", sender=item["from"],
                   sender_name=item.get("from_name") or "", subject=item.get("subject") or "", date=na.parse_iso(item.get("date")) or datetime.now(timezone.utc),
                   text=item.get("their") or "", in_reply_to=item.get("in_reply_to") or "", references=list(item.get("references") or []))


# -- the run: read, classify, queue or schedule, send what is due ----------------------------------------------------------------------
# 2026-12-11: the primary's 45-day Sent read (2,100+ messages, mostly our own digests) takes ~66 s, so every inbox page that waits on it
# hit the old 60-second wait and the primary was "unreadable" all morning (no e-mail reply was read or answered). Env AUTO_NEG_FETCH_SECONDS.
FETCH_SECONDS = max(30, int(os.environ.get("AUTO_NEG_FETCH_SECONDS", "180") or 180))
# v8.3.7: every reply check answers "has this mailbox already written to them?" from the same short Sent read. Without a reading
# cache, check_reply opened IMAP's Sent folder again for every inbound message in a pass (29 respondents = 29 logins + searches),
# which pushed the primary's detection past the 60-second target. One read per mailbox per pass, shared by every caller; a refused
# or failed read is never cached, so "can't tell" still fails closed and is retried. Env AUTO_NEG_SENT_CACHE_SECONDS.
SENT_READ_CACHE_SECONDS = max(0.0, float(os.environ.get("AUTO_NEG_SENT_CACHE_SECONDS", "120") or 120))


# v8.2.17 (2026-12-19, an agent objected to our AI communications and asked for a call): someone who asks for a person or a call, objects to
# automation or sounds frustrated is human-only from that message on, in every mode: the thread key, street and property id go in
# ai_human_only (engine state), the sender goes on the operator-only list (no automated e-mail or text anywhere, the operator's own sends
# still pass), and ONE [HUMAN-REQUIRED] alert goes to the operator. The message itself still reaches the approval queue as usual.
HUMAN_REQUIRED_HOOK = True


def mark_human_required(st: dict[str, Any], rec: dict[str, Any] | None, inb: "Inbound", core: str, now: datetime, *, io: Any = None) -> str:
    from engine import conversation_quality as cq                       # noqa: PLC0415
    if not (cq.ENABLED and cq.HUMAN_STOP):
        return ""
    try:
        from engine import hot_reply_alerts as hra                        # noqa: PLC0415 - a signature's "call me at ..." is not a request
        text = hra.strip_signature(core)
    except Exception:                                                     # noqa: BLE001
        text = core
    why = cq.human_required(text)
    if not why:
        return ""
    na = _na()
    rec = rec or {}
    key = thread_key(rec, inb)
    held = st.setdefault("ai_human_only", {})
    street = na.normalize_street(str(rec.get("street") or "")) if rec.get("street") else ""
    for cand in (key, street, str(rec.get("canonical_property_id") or "")):
        if cand:
            held.setdefault(cand, na.utc_iso(now))
    try:
        from engine import send_lockdown                                  # noqa: PLC0415
        if inb.sender and inb.sender not in send_lockdown.load_operator_only().get("emails", set()):
            send_lockdown.edit_operator_only("add", inb.sender)
    except Exception as exc:                                              # noqa: BLE001 - the human-only hold above already stops the engine
        na.log(f"operator-only add failed ({type(exc).__name__})")
    marks = st.setdefault("human_required", {})
    if key not in marks:
        marks[key] = {"at": na.utc_iso(now), "why": why[:80], "message_id": inb.message_id}
        if io is not None and hasattr(io, "mail_self"):
            try:
                io.mail_self(f"[HUMAN-REQUIRED] {rec.get('street') or inb.subject[:60]}",
                             f"{why}\nFrom: {inb.sender} ({inb.mailbox})\nNo automated e-mail, text or follow-up goes to this person from now on. "
                             "Their message is in the approval queue; answer it yourself.")
            except Exception:                                             # noqa: BLE001
                pass
    return why


def run_once(now: datetime, *, io: Any, st_main: dict[str, Any], queue: list[dict[str, Any]], partners: list[dict[str, Any]] | None = None,
             rng: random.Random | None = None, days: int = LOOKBACK_DAYS, sweep: bool = False, drain: bool = False) -> dict[str, Any]:
    """Read both folders of every configured mailbox and return per-pass counts."""
    na = _na()
    rng = rng or random.Random()
    out = {"read": 0, "matched": 0, "already_processed": 0, "not_human": 0, "unmatched": 0, "auto_scheduled": 0, "auto_sent": 0, "queued_iron": 0, "queued_shadow": 0, "cancelled": 0, "expired": 0, "errors": 0, "old": 0, "answered": 0, "already_stopped": 0, "scheduled_sent": 0}
    ctl = control()
    audit = {mb: {"caught_up": 0, "already_answered": 0, "closed": 0, "contract_gates": 0,
                  "actionable_waiting": 0, "errors": 0} for mb in io.accounts} if sweep else {}
    if sweep:
        out.update(mailboxes=audit, sweep_sent=set())
    if not ctl["enabled"] or sweep and not (ctl["mode"] == "full_autonomous" and ctl["llm_mode"] in ("price_free_live", "priced_live")):
        if sweep:
            out.pop("sweep_sent")
            out["skipped"] = "autonomous reply mode is disabled"
        return out
    st = load_state()
    if not st.get("baseline"):                                   # the first pass never floods the operator with old threads: it starts BASELINE_HOURS back
        st["baseline"] = na.utc_iso(now - timedelta(hours=BASELINE_HOURS))
    baseline = now - timedelta(days=days) if sweep else na.parse_iso(st["baseline"]) or now
    idx = build_index(st_main, queue, partners)
    run_scheduled(now, io=io, st=st, st_main=st_main, idx=idx, out=out)
    out["superseded"] = out.get("superseded", 0) + invalidate_stale_drafts(io, now)
    done = set(st["processed"])
    unattended = ctl["mode"] == "full_autonomous" and ctl["llm_mode"] in ("price_free_live", "priced_live")
    legacy = {}
    legacy_rows = []
    if unattended:
        from engine import deal_ledger, media_analyzer
        today = _et(now).date().isoformat()
        if st.get("media_pruned_on") != today:
            media_analyzer.prune(now)
            st["media_pruned_on"] = today
        for approval in load_approvals()["items"]:
            date = na.parse_iso(approval.get("date"))
            if (approval.get("status") in ("pending", "expired") and approval.get("message_id")
                    and date and date >= now - timedelta(days=days)
                    and approval.get("scenario") != "APPROVE-CONTRACT"
                    and not deal_ledger.binding_request(approval.get("their") or "")
                    and approval.get("mode") != "shadow"):
                legacy.setdefault(approval["message_id"], []).append(approval["id"])
                legacy_rows.append(approval)
        if legacy:
            # Read legacy replies by UID even when the normal inbox cursor has passed them.
            done.difference_update(legacy)
    def retire_legacy(mid, reason):
        for ident in legacy.get(mid, []):
            update_approval(ident, status="superseded", superseded_at=na.utc_iso(now), superseded_why=reason)

    own_set = set(io.own_addresses())
    audit_candidates = {}
    sent_cache: dict[str, list[tuple]] = {}

    def relevant(info: dict[str, Any]) -> bool:
        from engine import buyer_intake, desk_inbound
        if desk_inbound.relay_kind(info["sender"]) or buyer_intake.is_candidate_header(info):
            return True
        if info["bulk"]:
            return False
        if sweep and not _PERSONAL_THREAD.search(info["subject"]) and not _EXT_SUBJ_NOISE_RE.search(info["subject"]):
            if info["in_reply_to"] or _DEAL_SUBJECT.search(info["subject"]) or _EXT_BUYER_RE.search(info["subject"]):
                return True
        if idx.knows(info["sender"]):
            return True
        for mid in re.findall(r"<[^>]+>", f"{info['in_reply_to']} {info['references']}"):
            if mid in idx.by_mid:
                return True
        return any(na.street_in(info["subject"], key) for key in idx.streets)

    sent_pages = {}
    def fetch_page(pair):
        mb, folder = pair
        try:
            if hasattr(io, "pending_cursors"):
                kwargs = {"keep_data": True, "cursor": None if sweep else st.get("imap_cursors", {}).get(mb + "|" + folder, {})}
                sent = sent_pages[mb].result(timeout=FETCH_SECONDS)
                def matches(info):
                    if relevant(info):
                        return True
                    subject = subject_key(info["subject"])
                    return not info["bulk"] and any(info["sender"] in row[1] and
                                   (row[3] and row[3] in info["in_reply_to"] + " " + info["references"]
                                    or subject and subject == subject_key(row[2])) for row in sent)
                messages = io.fetch(mb, folder, days, relevant=matches, **kwargs)
                if legacy and not sweep:
                    present = {m.message_id for m in messages}
                    for old in legacy_rows:
                        if old.get("mailbox") != mb or old.get("folder", "inbox") != folder or old.get("message_id") not in legacy or old["message_id"] in present or not old.get("uid"):
                            continue
                        try:
                            messages.extend(m for m in io.fetch(mb, folder, days, only_uid=int(old["uid"]), keep_data=True)
                                            if m.message_id == old["message_id"])
                        except (OSError, ValueError):
                            continue
                return mb, folder, messages, sent, None
            return mb, folder, io.fetch(mb,folder,days,relevant=relevant), [], None
        except Exception as exc:
            return mb, folder, [], [], exc
    pairs = [(mb, folder) for mb in io.accounts for folder in ("inbox", "spam")]
    pages: list[tuple[str, str, list[Any], list[Any], Exception | None]] = []
    sent_worker_slots = len(io.accounts) if hasattr(io, "pending_cursors") else 0
    pool = ThreadPoolExecutor(max_workers=max(1, len(pairs) + sent_worker_slots))
    try:
        if hasattr(io, "pending_cursors"):
            sent_pages = {mb: pool.submit(io.sent_messages, mb, days=45) for mb in io.accounts}
        jobs = {pool.submit(fetch_page, pair): pair for pair in pairs}
        ready, _ = wait(jobs, timeout=FETCH_SECONDS)
        for job, (mb, folder) in jobs.items():
            pages.append(job.result() if job in ready else (mb, folder, [], [], TimeoutError()))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for acct_id, folder, _msgs, originals, error in pages:
        if not error and originals:
            sent_cache[acct_id] = originals
            _ingest_external_sent(idx, acct_id, originals, own_set, queue, partners)
    by_mailbox = {mb: [m for acct, _, msgs, _, err in pages if acct == mb and not err for m in msgs] for mb in io.accounts}
    seen_this_pass = set()
    retry_pages = set()
    for acct_id, folder, msgs, originals, error in pages:
        if error:
            out["errors"] += 1
            if sweep:
                audit[acct_id]["errors"] += 1
            if "auth" in str(error).lower():
                from engine.desk_alerts import emit
                with contextlib.suppress(Exception):
                    emit("SYSTEM-CRITICAL", f"{acct_id} IMAP auth failure", "The mailbox credentials were rejected.")
            na.log(f"auto-negotiator: {acct_id} {folder} unreadable ({type(error).__name__})")
            continue
        for inb in pass_order(msgs, acct_id, st):
                out["read"] += 1
                if inb.message_id and inb.message_id in done and not sweep:
                    out["already_processed"] += 1                # re-read from the lookback window: handled on an earlier pass
                    continue
                from engine import buyer_intake, desk_inbound
                if inb.message_id and desk_inbound.relay_kind(inb.sender):
                    try:
                        if desk_inbound.ingest_relay(inb, now):
                            out["desk_relays"] = out.get("desk_relays", 0) + 1
                        done.add(inb.message_id)
                    except (OSError, ValueError, KeyError) as exc:
                        retry_pages.add((acct_id, folder))
                        out["errors"] += 1
                        if sweep:
                            audit[acct_id]["errors"] += 1
                        na.log(f"desk relay failed ({type(exc).__name__})")
                    continue
                if not sweep and inb.message_id and buyer_intake.detect_source(inb):
                    if buyer_intake.process_inbound(inb, acct=io.account(acct_id), st=st, st_main=st_main, io=io, now=now, out=out, rng=rng):
                        done.add(inb.message_id)
                        continue
                if not inb.message_id or not inb.human:
                    out["not_human"] += 1
                    done.add(inb.message_id) if inb.message_id else None
                    continue
                scan_key = (acct_id, inb.message_id)
                if scan_key in seen_this_pass:
                    continue
                seen_this_pass.add(scan_key)
                if sweep and (inb.date < baseline or _PERSONAL_THREAD.search(inb.subject) or inb.sender.endswith(".edu")):
                    continue
                rec = idx.relate(inb)
                history = [inb]
                if rec is None and hasattr(io, "thread_messages") and (
                        _DEAL_SUBJECT.search(inb.subject) or _EXT_BUYER_RE.search(inb.subject)
                        or na.street_of_subject(inb.subject)):
                    history = io.thread_messages(acct_id, inb)
                    manual = [(m.date, m.recipients, m.subject, m.message_id) for m in history if m.own or m.folder == "sent"]
                    _ingest_external_sent(idx, acct_id, manual, own_set, queue, partners)
                    rec = idx.relate(inb)
                if rec is None and originals:
                    roots = [row for row in originals if sent_matches(inb, row)]
                    hits = [q for q in queue if any(na.street_in(row[2], na.normalize_street(q.get("street"))) for row in roots)]
                    if len(hits) == 1:
                        rec = {**hits[0],"message_id":roots[0][3],"account":acct_id}
                done.add(inb.message_id)
                if rec is not None and not rec.get("notice"):
                    conversation.inbound_email(inb, rec, now)            # v6.6: one memory for this person across every mailbox / channel
                if rec is not None and rec.get("notice"):           # v6.2c-4: a dotloop notice: logged against its deal, never answered
                    out["notices"] = out.get("notices", 0) + 1
                    out["sign_now"] = out.get("sign_now", 0) + int(conversation.sign_now(inb))     # v6.6: a signing request = [SIGN-NOW] push only
                    continue
                if rec is None:
                    if (acct_id, inb.message_id) in getattr(io, "thread_errors", ()):
                        retry_pages.add((acct_id, folder))
                        done.discard(inb.message_id)
                        out["errors"] += 1
                        if sweep:
                            audit[acct_id]["errors"] += 1
                    else:
                        if not sweep and buyer_intake.process_inbound(inb, acct=io.account(acct_id), st=st, st_main=st_main, io=io, now=now, out=out, rng=rng):
                            continue
                        out["unmatched"] += 1
                        if not sweep:
                            from engine import inbound_supply
                            try:
                                if inbound_supply.stage(inb, now, blocked=lambda addr: stopped(st_main, addr)):
                                    out["supply_review"] = out.get("supply_review", 0) + 1
                            except (ValueError, TypeError, OSError, KeyError) as exc:
                                done.discard(inb.message_id)
                                retry_pages.add((acct_id, folder))
                                out["errors"] += 1
                                na.log(f"inbound staging failed: {type(exc).__name__}")
                    continue
                if sweep and inb.sender.rpartition("@")[2] in _EXT_SKIP_DOMAINS:
                    continue
                if sweep and any(other.human and other.message_id != inb.message_id and other.date > inb.date
                                 and same_thread(inb, other) for other in by_mailbox[acct_id]):
                    continue
                from engine import desk_inbound
                core = core_text(inb.text)
                triaged = {}
                if folder == "spam" and ctl.get("llm_mode") != "off" and not na.is_opt_out(core):
                    triaged = desk_inbound.triage(core, inb.subject, now)
                if folder == "spam" and hasattr(io,"pending_cursors") and not sweep:
                    references = {inb.in_reply_to, *inb.references} - {None,""}
                    authenticated_thread = any(row[3] in references and inb.sender in row[1] for row in originals)
                    contacted = any(inb.sender in row[1] for row in originals)
                    if authenticated_thread or contacted and triaged.get("intent") in ("deal_reply", "opt_out"):
                        io.rescue(inb)
                    elif triaged.get("intent") == "unrelated":
                        continue
                out["matched"] += 1
                try:                                             # someone who asks us to text them is SMS-permitted (never a number that said STOP)
                    from engine import routine_replies as rr     # noqa: PLC0415
                    if rr.record_sms_consent(core_text(inb.text), inb.text, state=rec.get("state") or "", message_id=inb.message_id):
                        out["sms_consent"] = out.get("sms_consent", 0) + 1
                except Exception as exc:                         # noqa: BLE001 - the consent note never stops the reply pass
                    na.log(f"sms consent hook failed ({type(exc).__name__})")
                from engine import deal_ledger
                is_stop = na.is_opt_out(core)
                is_threat = bool(deal_ledger.HOSTILE.search(core))
                was_stopped = stopped(st_main, inb.sender) if is_stop or is_threat else False
                if (is_stop or is_threat) and (unattended or was_stopped or is_threat):
                    if not was_stopped:
                        na.suppress_global(st_main, addresses=[inb.sender], domains=na.opt_out_domains(inb.sender) if is_stop else (),
                                           reason="opt_out:engine" if is_stop else "explicit legal threat", now=now)
                    counter = "ai_stopped" if unattended else "already_stopped"
                    out[counter] = out.get(counter, 0) + 1
                    if sweep:
                        audit[acct_id]["closed"] += 1
                    retire_legacy(inb.message_id, "sender suppressed")
                    decided(st, inb.message_id, "stopped", now)
                    if unattended:
                        from engine import ai_negotiator as ai
                        ai.log_event(st, now, rec, inb, "OPT_OUT_OR_HOSTILE", "stopped")
                    continue
                if inb.date < baseline:
                    out["old"] += 1                              # before the engine's baseline: already the operator's business
                    decided(st, inb.message_id, "old", now)
                    continue
                if HUMAN_REQUIRED_HOOK and mark_human_required(st, rec, inb, core, now, io=io):
                    out["human_required"] = out.get("human_required", 0) + 1     # v8.2.17: held for the operator from now on, never answered by itself
                if sweep and any(m[0] > inb.date and sent_matches(inb, m) for m in sent_cache.get(acct_id, originals)):
                    audit[acct_id]["already_answered"] += 1
                    continue
                if sweep and hasattr(io, "thread_messages"):
                    history = io.thread_messages(acct_id, inb)
                    if (acct_id, inb.message_id) in getattr(io, "thread_errors", ()):
                        audit[acct_id]["errors"] += 1
                        audit[acct_id]["actionable_waiting"] += 1
                        continue
                    previous = [m for m in history if (m.own or m.folder == "sent") and m.date < inb.date]
                    if any((m.own or m.folder == "sent") and m.date > inb.date for m in history):
                        audit[acct_id]["already_answered"] += 1
                        continue
                    if previous and not short_courtesy(core) and _OUR_PASS.search(core_text(previous[-1].text)):
                        audit[acct_id]["closed"] += 1
                        continue
                if unattended and close_courtesy_thread(inb, core, rec, io, st):
                    retire_legacy(inb.message_id, "courtesy acknowledgment of our closed thread")
                    decided(st, inb.message_id, "courtesy", now)
                    out["ai_courtesy"] = out.get("ai_courtesy", 0) + 1
                    if sweep:
                        audit[acct_id]["closed"] += 1
                    continue
                if acct_id not in sent_cache:
                    sent_cache[acct_id] = io.sent_messages(acct_id)
                if any(m[0] > inb.date and sent_matches(inb, m) for m in sent_cache[acct_id]):
                    retire_legacy(inb.message_id, "already answered in Gmail Sent")
                    decided(st, inb.message_id, "answered", now)
                    out["answered"] += 1                         # the operator (or another session) already wrote back in this mailbox
                    continue
                key = thread_key(rec, inb)
                status = na.status_for(rec)
                if sweep and rec.get("track") != "partner" and ((status or {}).get("status") in ("under_contract", "sold", "dead")
                        or na.classify_thread_status(core) in ("under_contract", "sold", "dead")):
                    audit[acct_id]["closed"] += 1
                    continue
                verdict = classify(inb, track=rec.get("track") or "deal", state=rec.get("state"), status=(status or {}).get("status"))
                if rec.get("ambiguous") and verdict.scenario != "OPT_OUT":
                    houses = "; ".join(rec.get("candidates") or [])
                    verdict = Verdict("AMBIGUOUS", False, [f"they have more than one house with us ({houses}) and the message names none"], verdict.core)
                if verdict.scenario == "OPT_OUT" and stopped(st_main, inb.sender):
                    out["already_stopped"] += 1                  # the poller already put them on the do-not-contact list: no alert
                    decided(st, inb.message_id, "stopped", now)
                    continue
                quoted_stop = triaged.get("quote") or ""
                explicit_stop = triaged.get("intent") == "opt_out" and bool(
                    na.is_opt_out(quoted_stop) or re.search(r"\b(?:take|keep) me off (?:your|this) (?:mailing |contact )?list\b", quoted_stop, re.I))
                hard_stop = (rec.get("track") or "deal") != "partner" and not na.is_opt_out(verdict.core) and na.is_hard_stop(verdict.core)
                if na.is_opt_out(verdict.core) or explicit_stop or hard_stop:     # an explicit stop (stop / no more / unsubscribe / remove me): suppressed for EVERY mailbox and SAVED before any queue row, alert or draft
                    na.suppress_global(st_main, addresses=[inb.sender], domains=() if hard_stop else na.opt_out_domains(inb.sender),
                                       reason="hard_stop:engine" if hard_stop else "opt_out:engine", now=now)
                    if (rec.get("track") or "deal") != "partner":           # v5.6: the deal is DEAD before any alert or draft
                        na.mark_deal_dead(sender=inb.sender, street=str(rec.get("street") or ""), canonical=rec.get("canonical_property_id"),
                                          reason="hard_stop:engine" if hard_stop else "opt_out:engine", now=now)
                    if hard_stop:
                        out["hard_stops"] = out.get("hard_stops", 0) + 1
                        decided(st, inb.message_id, "stopped", now)
                        continue
                if ctl["mode"] == "full_autonomous" and (unattended or not rec.get("ambiguous")):
                    from engine import ai_negotiator as ai       # noqa: PLC0415 - imported late: ai_negotiator imports this module
                    if unattended and not rec.get("ambiguous") and not stopped(st_main, inb.sender) and not deal_ledger.binding_request(core):
                        try:
                            if hasattr(io, "thread_messages"):
                                history = io.thread_messages(inb.mailbox, inb)
                                if (acct_id, inb.message_id) in getattr(io, "thread_errors", ()):
                                    retry_pages.add((acct_id, folder))
                                    done.discard(inb.message_id)
                                    out["errors"] += 1
                                    continue
                            enrich_manual_record(rec, history, queue)
                            item = ai.find_item(queue, partners, rec)
                            if desk_inbound.observe(inb, {**item, **rec}, history, now, triaged=triaged):
                                out["desk_actions"] = out.get("desk_actions", 0) + 1
                                decided(st, inb.message_id, "dead_or_withdrawn", now)   # v6.8: a DEAD deal / withdrawn buyer: no answer due
                                if sweep:
                                    audit[acct_id]["closed"] += 1
                                continue
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            na.log(f"deal observation failed ({type(exc).__name__})")
                    if unattended or ai.available():
                        outcome = ai.handle(inb, rec, verdict, io=io, st=st, st_main=st_main, now=now, rng=rng, queue=queue, partners=partners)
                        out[outcome] = out.get(outcome, 0) + 1
                        decided(st, inb.message_id, outcome, now)
                        if sweep:
                            if outcome == "ai_escalated":
                                audit[acct_id]["contract_gates"] += 1
                            elif outcome in ("ai_courtesy", "ai_stopped"):
                                audit[acct_id]["closed"] += 1
                            else:
                                audit_candidates[inb.message_id] = acct_id
                                pending = st.get("ai_pending", {}).get(key)
                                if drain and pending and pending.get("message_id") == inb.message_id:
                                    pending["send_after"] = na.utc_iso(now)
                        if outcome in ("ai_scheduled", "ai_courtesy", "ai_stopped"):
                            retire_legacy(inb.message_id, "handled by the autonomous reply engine")
                        continue
                age_h = (now.astimezone(timezone.utc) - inb.date).total_seconds() / 3600
                if verdict.auto_ok and key in st["auto_qual_sent_at"]:
                    verdict = Verdict("AMBIGUOUS", False, ["an automatic reply already went out on this thread (max 1)"], verdict.core)
                if verdict.auto_ok and age_h > AUTO_MAX_AGE_HOURS:
                    verdict = Verdict("AMBIGUOUS", False, [f"reply is {int(age_h)} h old: the operator decides"], verdict.core)
                if verdict.auto_ok and ctl["mode"] == "live":
                    delay = rng.uniform(*DELAY_MINUTES)
                    st["pending"][key] = {"mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": inb.message_id, "from": inb.sender, "from_name": inb.sender_name,
                                          "subject": inb.subject, "date": inb.date.isoformat(), "references": inb.references, "street": rec.get("street"),
                                          "send_after": na.utc_iso(now + timedelta(minutes=delay)), "tries": 0, "text": verdict.core[:400]}
                    out["auto_scheduled"] += 1
                    decided(st, inb.message_id, "ai_scheduled", now)
                elif verdict.auto_ok:
                    queue_for_approval(inb, verdict, rec, io=io, now=now, mode="shadow", state=rec.get("state"))
                    out["queued_shadow"] += 1
                else:
                    queue_for_approval(inb, verdict, rec, io=io, now=now, mode="iron", state=rec.get("state"))
                    out["queued_iron"] += 1
                    decided(st, inb.message_id, "ai_queued", now)
    if hasattr(io, "pending_cursors"):
        for mb, folder, _, _, error in pages:
            key = mb + "|" + folder
            if not error and (mb, folder) not in retry_pages and key in io.pending_cursors:
                st.setdefault("imap_cursors", {})[key] = io.pending_cursors[key]
    record_deferred(st, getattr(io, "thread_errors", ()), done, started=getattr(io, "history_started", None))
    st["processed"] = list(done)
    save_state(st)
    if ctl["mode"] in ("live", "full_autonomous"):
        _send_due(now, io=io, st=st, st_main=st_main, idx=idx, out=out)
    if ctl["mode"] == "full_autonomous":
        from engine import ai_negotiator as ai                   # noqa: PLC0415
        send_at = na.now_et() if hasattr(io, "pending_cursors") else now
        ai.send_due(send_at, io=io, st=st, st_main=st_main, idx=idx, out=out)
        if sweep and drain:
            # Drain due sweep replies through the regular rate gates. Ambiguous sends stay in the outbox.
            while pending := [item for item in st.get("ai_pending", {}).values()
                              if item.get("message_id") in audit_candidates and item.get("unreadable_attempts", 0) < 3]:
                due = min(na.parse_iso(item.get("send_after")) or send_at for item in pending)
                if not na.reply_window_open(send_at):
                    break
                time.sleep(max(1, min(30, (due - send_at).total_seconds())))
                send_at = na.now_et()
                ai.send_due(send_at, io=io, st=st, st_main=st_main, idx=idx, out=out)
        ai.run_followups(now, io=io, st=st, st_main=st_main, idx=idx, out=out)
        from engine import routine_replies as rr                 # noqa: PLC0415
        if na.reply_window_open(now):
            rr.release(now, io=io, st=st_main, idx=idx, out=out, an_st=st)
        if ai.maybe_digest(now, io=io, st=st):
            out["digest"] = out.get("digest", 0) + 1
    elif ctl["mode"] == "shadow_approval" and not sweep:
        from engine import routine_replies as rr                 # noqa: PLC0415 - v8.2.17: the narrow administrative lane (off unless switched on)
        if rr.APPROVAL_LANE and na.reply_window_open(now):
            rr.release(now, io=io, st=st_main, idx=idx, out=out, approval_lane=True, an_st=st)
    if sweep:
        sent = out.pop("sweep_sent")
        for mid, mailbox in audit_candidates.items():
            audit[mailbox]["caught_up" if mid in sent else "actionable_waiting"] += 1
        for mailbox in getattr(io, "sent_cache_fallback", ()):
            audit[mailbox]["errors"] += 1
    out["expired"] = expire_approvals(now)
    save_state(st)
    return out


# -- replies the operator (or a Claude session) wrote now and wants sent later, inside the 8 AM-8 PM reply window ------------------------------
def schedule_reply(inb: Inbound, body: str, not_before: datetime, *, note: str = "") -> dict[str, Any]:
    """Store a manual reply to go out at/after `not_before` (the daemon's next pass inside the window sends it through the same gates as `--reply`)."""
    na = _na()
    with na.file_lock("auto_negotiator_state"):
        st = load_state()
        sched = st.setdefault("scheduled", [])
        mid = inb.message_id
        if any(i.get("message_id") == mid and i.get("body") == body for i in sched):
            return next(i for i in sched if i.get("message_id") == mid and i.get("body") == body)
        entry = {"id": int(st.get("scheduled_next") or 1), "mailbox": inb.mailbox, "folder": inb.folder, "uid": inb.uid, "message_id": mid, "from": inb.sender, "from_name": inb.sender_name,
                 "subject": inb.subject, "date": inb.date.isoformat(), "references": list(inb.references), "body": body, "not_before": na.utc_iso(not_before), "tries": 0,
                 "text": core_text(inb.text)[:400], "note": note}
        st["scheduled_next"] = entry["id"] + 1
        sched.append(entry)
        save_state(st)
        return entry


def run_scheduled(now: datetime, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], idx: ThreadIndex, out: dict[str, int]) -> None:
    na = _na()
    sent_this_pass = 0
    for item in list(st.get("scheduled") or []):
        due = na.parse_iso(item.get("not_before"))
        if due is None or due > now or na.wake_hold(st_main, now) or (sent_this_pass and na.woke_recently(st_main, now)):
            continue
        inb = inbound_from_approval({**item, "their": item.get("text", "")})
        newer = [m for m in io.fetch(inb.mailbox, "inbox", 2, relevant=lambda i: i["sender"] == inb.sender) if m.human and m.message_id != inb.message_id and m.date > inb.date and same_thread(inb, m)]
        if newer:
            st["scheduled"].remove(item)
            with contextlib.suppress(Exception):
                io.mail_self(f"[SCHEDULED-HELD] reply #{item['id']} not sent: a newer message arrived",
                             f"The reply you scheduled for {item.get('subject')} ({inb.mailbox}) was NOT sent because {inb.sender} wrote again first. Read it and decide.")
            continue
        from engine import send_lockdown
        mine = not item.get("auto") and str(item.get("note") or "").startswith("mail_hub")   # v8.2.2: only a reply the operator scheduled
        with (send_lockdown.operator() if mine else contextlib.nullcontext()):
            res = send_reply(
                inb, item["body"], io=io, st=st_main, idx=idx, now=now,
                auto=bool(item.get("auto")),
                scenario=str(item.get("scenario") or "SCHEDULED_MANUAL"),
                subject=item.get("subject") if item.get("source_mid") and not item.get("message_id") else None,
                price_ok=bool(item.get("price_ok")),
                unlocked=tuple(item.get("unlocked") or ()),
                rec_override=item.get("rec"),
                capped=item.get("capped"),
                once=True,
            )
        if res.duplicate:                                        # v8.2.9: it went out on an earlier pass that crashed before saving
            st["scheduled"].remove(item)
            out["scheduled_duplicate"] = out.get("scheduled_duplicate", 0) + 1
            continue
        if res.ambiguous:                                        # it may be gone: never scheduled again
            st["scheduled"].remove(item)
            with contextlib.suppress(Exception):
                io.mail_self(f"[SCHEDULED-UNCONFIRMED] reply #{item['id']} ({inb.mailbox})", "SMTP did not confirm it. The sender is checking Gmail Sent and will "
                             "record it or tell you it did not go. It will not be sent again by itself.")
            continue
        if res.ok:
            sent_this_pass += 1
            st["scheduled"].remove(item)
            out["scheduled_sent"] = out.get("scheduled_sent", 0) + 1
            with contextlib.suppress(Exception):
                io.mail_self(f"[SCHEDULED-SENT] reply #{item['id']} went out ({inb.mailbox})", f"To: {inb.sender}\nSubject: {res.subject}\nMessage-ID: {res.message_id}\n\n{item['body']}")
            continue
        item["tries"] = int(item.get("tries") or 0) + 1
        if res.retry and item["tries"] < 60:
            continue                                             # timing only (gap / window): the next pass tries again
        if item["tries"] >= 3:
            st["scheduled"].remove(item)
            with contextlib.suppress(Exception):
                io.mail_self(f"[SCHEDULED-FAILED] reply #{item['id']} was refused", "; ".join(res.problems)[:600])


def _cancel_to_approval(item: dict[str, Any], why: str, *, io: Any, now: datetime, idx: ThreadIndex, st: dict[str, Any], key: str, out: dict[str, int]) -> None:
    inb = inbound_from_approval({**item, "their": item.get("text", "")})
    rec = idx.relate(inb)
    queue_for_approval(inb, Verdict("AMBIGUOUS", False, [why], item.get("text", "")), rec, io=io, now=now, mode="iron", state=(rec or {}).get("state"))
    st["pending"].pop(key, None)
    out["cancelled"] += 1


def _send_due(now: datetime, *, io: Any, st: dict[str, Any], st_main: dict[str, Any], idx: ThreadIndex, out: dict[str, int]) -> None:
    na = _na()
    sent_this_pass = 0
    for key, item in list(st["pending"].items()):
        due = na.parse_iso(item.get("send_after"))
        if due is None or due > now:
            continue
        if sent_this_pass and na.woke_recently(st_main, now):    # after a sleep the due replies go one per pass, never all at once
            break
        if key in st["auto_qual_sent_at"]:
            st["pending"].pop(key, None)
            continue
        inb = inbound_from_approval({**item, "their": item.get("text", "")})
        rec = idx.relate(inb)
        if rec is None:
            _cancel_to_approval(item, "the thread no longer matches a record", io=io, now=now, idx=idx, st=st, key=key, out=out)
            continue
        if not na.reply_window_open(now):
            continue                                             # wait for 8:00 AM
        newer = [m for m in io.fetch(inb.mailbox, "inbox", 2, relevant=lambda i: i["sender"] == inb.sender)
                 if m.human and m.message_id != inb.message_id and m.date > inb.date]
        if newer:
            _cancel_to_approval(item, "a newer message from them arrived before our delayed reply", io=io, now=now, idx=idx, st=st, key=key, out=out)
            continue
        own = set(io.own_addresses())
        sent_rows = _fresh_sent_messages(io, inb.mailbox)
        if any(m[0] > inb.date and sent_matches(inb, m) for m in sent_rows if (set(m[1]) - own)):
            st["pending"].pop(key, None)
            out["cancelled"] += 1                                # the operator already answered by hand: nothing to add
            continue
        first = first_name(inb.sender_name or rec.get("agent_name") or "")
        acct = io.account(inb.mailbox)
        body = with_footer(compose("AUTO_QUAL", state=rec.get("state") or "", first=first, street=street_of(rec, inb)), state=rec.get("state") or "", account=acct)
        # claim the thread BEFORE sending: a crash after SMTP can never produce a second automatic reply
        st["auto_qual_sent_at"][key] = na.utc_iso(now)
        save_state(st)
        res = send_reply(inb, body, io=io, st=st_main, idx=idx, now=now, auto=True, scenario="AUTO_QUAL", state=rec.get("state"))
        if res.duplicate:                                        # v8.2.9: it already went out on a pass that crashed before saving
            st["pending"].pop(key, None)
            save_state(st)
            continue
        if res.ambiguous:                                        # keep the claim: whether it left is settled by the outbox, never by sending again
            st["pending"].pop(key, None)
            out["errors"] += 1
            save_state(st)
            continue
        if res.ok:
            sent_this_pass += 1
            st["pending"].pop(key, None)
            out["auto_sent"] += 1
            with contextlib.suppress(Exception):
                io.mail_self(f"{RECEIPT_TAG} {rec.get('street') or inb.subject} ({inb.mailbox})"[:150],
                             f"An automatic price-free discovery reply went out.\nMailbox: {inb.mailbox}\nTo: {inb.sender}\nState: {rec.get('state')}\n\nTHEIR WORDS:\n{item.get('text', '')[:500]}\n\n"
                             f"WE SENT:\n{body}\n\nNothing else will be sent automatically on this thread.")
            continue
        st["auto_qual_sent_at"].pop(key, None)                    # nothing went out: release the claim
        item["tries"] = int(item.get("tries") or 0) + 1
        if res.retry and item["tries"] < MAX_PENDING_TRIES + 20:
            item["send_after"] = na.utc_iso(now + timedelta(minutes=4))
        elif item["tries"] >= MAX_PENDING_TRIES or not res.retry:
            _cancel_to_approval(item, "automatic send blocked: " + "; ".join(res.problems)[:300], io=io, now=now, idx=idx, st=st, key=key, out=out)
        save_state(st)
