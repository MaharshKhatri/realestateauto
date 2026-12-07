"""Gmail <-> Google Voice text bridge (operator 2026-11-18).

Every text sent to the operator's Google Voice number lands in Gmail from
`<my_num>.<peer_num>.<token>@txt.voice.google.com`; replying to that Gmail thread sends an SMS straight back through Voice.
Google Voice has no API, so this is the only compliant route: nothing here drives Voice's web app.

* `parse_gv_message` turns one such e-mail into the peer's phone (10 digits and E.164), the relay address and the clean text
  (the Voice footer is cut).
* `sync_gv_inbox` reads recent relay mail (headers first; a body is downloaded only for a peer who is one of our buyers or
  listing agents), stores the latest reply address / thread / log on the contact, and applies the SAME state machine as an
  e-mail reply: `firm_outbox.handle_reply` (agreement, per-deal pass, opt-out, interest) plus the preferences only a text
  shows: `daytime_only`, `buyer_stage_pref = signed_contract_only` and a confirmed walkthrough.
* `queue_or_send_gv_reply` answers by text through `contact_guard.can_contact(channel="sms")` (quiet hours, passes, dead
  numbers, human-only, buyer stage). With `gv_bridge.auto_send` off (the default) the reply is drafted and e-mailed to the
  operator ("[njw-sms] draft", with the one-click Voice link); on a human-only deal it is always a `[njw-hold]` card.

Texts are never started by the desk: a first touch is the operator's own one click (`scripts/sms_launchpad.py`), and an
automatic answer only goes to someone who texted us (TCPA: no automated first text to a cell phone).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import settings

log = logging.getLogger(__name__)
RELAY_DOMAIN = "txt.voice.google.com"
_FOOTER = re.compile(r"(?im)^\s*(?:to respond to this text message|to reply(?:,| to this)|your account\b|help center\b|"
                     r"sent via google voice|this (?:text )?message was sent to|this email was sent to you|--\s*$)")
_PHONE_IN_TEXT = re.compile(r"(?:\+?1[\s.-]*)?\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})")
# preferences a text shows (2026-11-18, Matthew Sigman: "I'm going to pass for now. If you have a signed contract on a
# property in my area, please email it to me.")
_SIGNED_ONLY = re.compile(r"(?i)\b(?:if you have|once you have|when you have|send me|e-?mail me)\b[^.?!]{0,40}\bsigned\s+contract\b|"
                          r"\bsigned\s+contract\b[^.?!]{0,60}\b(?:e-?mail|send)\b[^.?!]{0,20}\b(?:it|them|me)\b|"
                          r"\bonly\b[^.?!]{0,30}\bsigned\s+contracts?\b")
_DAYTIME = re.compile(r"(?i)\b(?:contact|call|text|reach)\s+me\b[^.?!]{0,30}\b(?:during the day|in the daytime|daytime|"
                      r"during business hours|between \d)|\bdaytime only\b|\bnot (?:at night|after \d|late)\b|"
                      r"\bbusiness hours only\b")
_WALK_OK = re.compile(r"(?i)\b(?:confirmed|see you|works for me|sounds good|i'?ll be there|i will be there)\b")
_WALK_WORDS = re.compile(r"(?i)\b(?:walk(?:\s?through)?|tour|showing|see the (?:house|property)|tomorrow|thursday|friday|"
                         r"monday|tuesday|wednesday)\b")


@dataclass
class GVMessage:
    peer10: str
    peer_e164: str
    relay_address: str
    body: str
    date: datetime | None = None
    subject: str = ""
    kind: str = "sms"                       # sms | voicemail
    message_id: str = ""
    references: list[str] = field(default_factory=list)


def _digits(v: Any) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d[-10:] if len(d) >= 10 else ""


def parse_gv_message(sender: str, subject: str, plaintext_body: str, date: datetime | None = None, *,
                     message_id: str = "", references: list[str] | None = None) -> GVMessage | None:
    """One Voice relay e-mail -> the peer's number, the relay address and the clean text; None when it isn't one."""
    addr = (re.search(r"[\w.+-]+@[\w.-]+", sender or "") or [""])[0]       # the token's case is kept: it is the thread key
    local, _, domain = addr.partition("@")
    domain = domain.lower()
    peer = ""
    if domain.endswith(RELAY_DOMAIN):
        parts = [p for p in local.split(".") if p]
        nums = [p for p in parts if re.fullmatch(r"\+?\d{10,15}", p)]
        peer = _digits(nums[1]) if len(nums) >= 2 else ""
    if not peer:                                            # voicemail / notification mail names the number in the subject
        m = _PHONE_IN_TEXT.search(subject or "")
        peer = "".join(m.groups()) if m else ""
    if not peer or (not domain.endswith(RELAY_DOMAIN) and "voice" not in addr.lower()):
        return None
    body = (plaintext_body or "").replace("\r\n", "\n").replace("\r", "\n")
    cut = _FOOTER.search(body)
    body = (body[:cut.start()] if cut else body).strip()
    body = re.sub(r"(?i)^\s*google voice\s*\n+", "", body).strip()          # the relay's own header line
    body = re.sub(r"\n{3,}", "\n\n", body)
    kind = "voicemail" if re.search(r"(?i)voicemail", subject or "") else "sms"
    return GVMessage(peer10=peer, peer_e164="+1" + peer, relay_address=f"{local}@{domain}" if domain.endswith(RELAY_DOMAIN) else "",
                     body=body, date=date, subject=(subject or "").strip(), kind=kind, message_id=message_id,
                     references=list(references or []))


def gv_link(peer10: str) -> str:
    return f"https://voice.google.com/u/0/messages?itemId=t.%2B1{peer10}"


def prefs_in(text: str) -> dict[str, Any]:
    """The preferences a text states: `daytime_only`, `buyer_stage_pref`, a walkthrough confirmation."""
    out: dict[str, Any] = {}
    if _SIGNED_ONLY.search(text or ""):
        out["buyer_stage_pref"] = "signed_contract_only"
    if _DAYTIME.search(text or ""):
        out["daytime_only"] = True
    if _WALK_OK.search(text or "") and _WALK_WORDS.search(text or ""):
        out["walkthrough_confirmed"] = " ".join((text or "").split())[:160]
    return out


# -- matching a number to a person we know ---------------------------------------------------------------------------------
def match_peer(session: Session, peer10: str) -> tuple[str, Any, Any] | None:
    """("target", FirmTarget, None) for a buyer / partner, ("contact", Contact, Lead) for a lead's listing agent."""
    from db.models import Contact, FirmTarget
    tail = peer10[-4:]
    for t in session.scalars(select(FirmTarget).where(FirmTarget.phone.like(f"%{tail}"))):
        if _digits(t.phone) == peer10:
            return "target", t, None
    for c in session.scalars(select(Contact).where(Contact.phone.like(f"%{tail}"))):
        if _digits(c.phone) == peer10:
            return "contact", c, c.lead
    return None


def known_peers(session: Session) -> set[str]:
    from db.models import Contact, FirmTarget
    out = {_digits(p) for (p,) in session.execute(select(FirmTarget.phone).where(FirmTarget.phone.is_not(None)))}
    out |= {_digits(p) for (p,) in session.execute(select(Contact.phone).where(Contact.phone.is_not(None)))}
    out.discard("")
    return out


def _store(obj: Any, msg: GVMessage, direction: str = "in") -> None:
    """The latest relay address, last message id / references and a short log on the contact record."""
    attr = "data_json" if hasattr(obj, "data_json") else "raw_json"
    d = dict(getattr(obj, attr) or {})
    if msg.relay_address:
        d["gv_reply_address"] = msg.relay_address
    if msg.message_id:
        d["gv_thread_id"] = msg.message_id
        d["gv_references"] = (list(d.get("gv_references") or []) + [msg.message_id])[-10:]
    d["gv_subject"] = msg.subject or d.get("gv_subject")
    log_ = list(d.get("gv_log") or [])
    log_.append({"id": msg.message_id, "at": (msg.date or datetime.utcnow()).isoformat(timespec="minutes"),
                 "dir": direction, "text": msg.body[:160]})
    d["gv_log"] = log_[-20:]
    setattr(obj, attr, d)


# -- reading the inbox ------------------------------------------------------------------------------------------------------
def sync_gv_inbox(session: Session, gmail_client: Any, *, now: datetime | None = None) -> dict[str, int]:
    """Scan recent relay mail through `gmail_client.fetch_voice(since, wanted)` (a list of dicts: sender, subject, body, date,
    message_id, references), store the thread on the matched contact and run the e-mail state machine. Counts only."""
    from types import SimpleNamespace

    from engine import firm_outbox as fo
    cfg = dict(settings().get("gv_bridge") or {})
    since = (now or datetime.utcnow()).date() - timedelta(days=int(cfg.get("lookback_days", 3)))
    peers = known_peers(session)
    out = {"gv_seen": 0, "gv_matched": 0, "gv_prefs": 0, "gv_handled": 0}
    for raw in gmail_client.fetch_voice(since, lambda p10: p10 in peers):
        out["gv_seen"] += 1
        msg = parse_gv_message(raw.get("sender", ""), raw.get("subject", ""), raw.get("body", ""), raw.get("date"),
                               message_id=raw.get("message_id", ""), references=raw.get("references"))
        if msg is None or not msg.body:
            continue
        hit = match_peer(session, msg.peer10)
        if hit is None:
            continue                                    # a stranger's text is never stored
        kind, obj, lead = hit
        if msg.message_id and msg.message_id in {str(x.get("id")) for x in
                                                 ((getattr(obj, "data_json", None) or getattr(obj, "raw_json", None) or {})
                                                  .get("gv_log") or [])}:
            continue                                    # already stored
        out["gv_matched"] += 1
        _store(obj, msg)
        prefs = prefs_in(msg.body)
        if prefs:
            attr = "data_json" if hasattr(obj, "data_json") else "raw_json"
            setattr(obj, attr, {**dict(getattr(obj, attr) or {}), **prefs})
            out["gv_prefs"] += 1
        if kind == "target" and obj.email:
            mail = SimpleNamespace(message_id=msg.message_id or f"<gv:{msg.peer10}:{int((msg.date or datetime.utcnow()).timestamp())}>",
                                   subject=msg.subject or "text message", from_email=obj.email, text=msg.body,
                                   in_reply_to=None, references=msg.references, received=msg.date, auto_reply=False)
            if fo.handle_reply(session, mail, obj.id, now) is not None:
                out["gv_handled"] += 1
        session.flush()
    return out


# -- answering ---------------------------------------------------------------------------------------------------------------
def clean_sms(text: str, limit: int | None = None) -> str:
    """Plain text for a text message: no Markdown, one space between words, within the limit (None if it doesn't fit)."""
    limit = limit or int((settings().get("gv_bridge") or {}).get("max_chars", 480))
    t = re.sub(r"[*_`#>]+", "", text or "")
    t = re.sub(r"\s*\n\s*", " ", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    return t if t and len(t) <= limit else ""


def _inbound_texts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The contact's texts to us from the stored Voice log (oldest first, with their times)."""
    out = []
    for i, e in enumerate(data.get("gv_log") or []):
        if str(e.get("dir", "in")) != "in":
            continue
        at = str(e.get("at") or "")
        try:
            at = datetime.fromisoformat(at).strftime("%b %-d %-I:%M %p")
        except ValueError:
            pass
        out.append({"id": str(e.get("id") or f"{e.get('at')}:{i}:{str(e.get('text'))[:30]}"), "at": at,
                    "text": e.get("text") or ""})
    return out


def _announce(session: Session, contact: Any, data: dict[str, Any], key: str, now: datetime | None, smtp_factory: Any, *,
              subject: str, subject_many: str, header: str, body: str) -> str:
    """The operator's [njw-hold] / [njw-sms] card for a drafted text: every text from this contact not yet announced, in
    order, plus the draft for the last one (burst coalescing: one e-mail per contact per window, deal_locks)."""
    from engine import deal_locks as dl
    return dl.coalesced_alert(session, key, subject=subject, subject_many=subject_many, header=header,
                              messages=_inbound_texts(data), draft=body, draft_label="Drafted text for the last one (NOT sent):",
                              tail="", now=now, smtp_factory=smtp_factory)


def queue_or_send_gv_reply(session: Session, contact: Any, text: str, lead: Any = None, dry_run: bool = False, *,
                           now: datetime | None = None, smtp_factory: Any = None, auto_send: bool | None = None) -> dict[str, Any]:
    """Answer a text. Returns {"status": sent | draft | hold | blocked | dry_run | too_long, "reason": ...}. Never starts a
    conversation: the contact must have texted us (a stored relay address)."""
    from engine import contact_guard as cg
    from engine import deal_locks as dl
    data = (getattr(contact, "data_json", None) if hasattr(contact, "data_json") else getattr(contact, "raw_json", None)) or {}
    relay = data.get("gv_reply_address")
    body = clean_sms(text)
    if not body:
        return {"status": "too_long", "reason": f"empty or over {int((settings().get('gv_bridge') or {}).get('max_chars', 480))} characters"}
    if not relay:
        return {"status": "blocked", "reason": "they have not texted us (no Google Voice thread): the first text is yours"}
    decision = cg.can_contact(session, contact, lead, "sms", now, is_reply=True)
    if not decision.ok:
        return {"status": "blocked", "reason": decision.reason, "retry_at": decision.retry_at}
    street = (getattr(getattr(lead, "property", None), "street_address", "") or "").title()
    peer = _digits(getattr(contact, "phone", None))
    who = getattr(contact, "name", None) or getattr(contact, "org", None) or peer
    if lead is not None and dl.human_only(session, lead_id=lead.id):
        res = ""
        if not dry_run:
            res = _announce(session, contact, data, f"sms-hold:{peer}:{lead.id}", now, smtp_factory,
                            subject=f"[njw-hold] SMS {street or 'deal'}: reply waiting for your YES",
                            subject_many=f"[njw-hold] SMS {street or 'deal'}: {{n}} texts waiting for your YES",
                            header=f"Draft text to {who} ({gv_link(peer)}), NOT sent (human-only deal).", body=body)
        return {"status": "hold", "reason": "human-only deal", **({"coalesced": res} if res else {})}
    send_now = bool((settings().get("gv_bridge") or {}).get("auto_send", False)) if auto_send is None else auto_send
    if dry_run:
        return {"status": "dry_run", "text": body, "to": relay}
    if not send_now:
        res = _announce(session, contact, data, f"sms-draft:{peer}", now, smtp_factory,
                        subject=f"[njw-sms] draft for {who}", subject_many=f"[njw-sms] draft for {who} ({{n}} texts)",
                        header=f"Text to {who} ({peer}), one click: {gv_link(peer)}", body=body)
        return {"status": "draft", "text": body, "coalesced": res}
    send_via_gmail(relay, data, body, smtp_factory=smtp_factory)
    _store(contact, GVMessage(peer10=peer, peer_e164="+1" + peer, relay_address=relay, body=body, date=now), "out")
    return {"status": "sent", "text": body}


def send_via_gmail(relay: str, data: dict[str, Any], body: str, *, smtp_factory: Any = None) -> str:
    """Plain-text Gmail reply to the Voice relay address, in the thread (Voice turns it into an SMS)."""
    import os
    from email.message import EmailMessage

    from core.mail import clean_app_password
    from engine import agent_outreach as ao
    msg = EmailMessage()
    user = os.environ["SMTP_USER"].strip()
    from core.mail import sender_address
    msg["From"], msg["To"] = sender_address(user), relay
    subject = str(data.get("gv_subject") or "Text message")
    msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    mid = ao.new_message_id()
    msg["Message-ID"] = mid
    if data.get("gv_thread_id"):
        msg["In-Reply-To"] = data["gv_thread_id"]
        msg["References"] = " ".join(dict.fromkeys([*(data.get("gv_references") or []), data["gv_thread_id"]]))
    msg.set_content(body)
    with (smtp_factory or ao.smtp_connection)() as smtp:
        smtp.login(user, clean_app_password(os.environ["SMTP_APP_PASSWORD"]))
        smtp.send_message(msg)
    return mid


# -- the live Gmail client + the desk hook ------------------------------------------------------------------------------------
class ImapGmailClient:
    """Reads Voice relay mail over IMAP, read-only (BODY.PEEK): headers first, a body only for a number we know."""

    def __init__(self, user: str, password: str) -> None:
        self.user, self.password = user, password

    def fetch_voice(self, since: date, wanted: Any) -> list[dict[str, Any]]:
        from email import message_from_bytes
        from email.utils import parsedate_to_datetime

        from engine import gmail_autopilot as gm
        out: list[dict[str, Any]] = []
        with gm.Mailbox(self.user, self.password) as mb:
            typ, data = mb.imap.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"), "FROM", RELAY_DOMAIN)
            if typ != "OK":
                raise gm.GmailError("Gmail search failed")
            uids = sorted(int(x) for x in (data[0] or b"").split() if x.isdigit())
            heads = mb._fetch(uids, "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID REFERENCES)]") if uids else {}
            keep = []
            for uid, blob in heads.items():
                h = message_from_bytes(blob)
                m = parse_gv_message(h.get("From", ""), h.get("Subject", ""), "x")
                if m is not None and wanted(m.peer10):
                    keep.append(uid)
            bodies = mb._fetch(keep, "BODY.PEEK[]") if keep else {}
            for uid, blob in bodies.items():
                msg = message_from_bytes(blob)
                part = msg.get_body(preferencelist=("plain",)) if hasattr(msg, "get_body") else None
                text = part.get_content() if part is not None else ""
                try:
                    when = parsedate_to_datetime(msg.get("Date")).replace(tzinfo=None)
                except (TypeError, ValueError):
                    when = None
                out.append({"sender": msg.get("From", ""), "subject": msg.get("Subject", ""), "body": text, "date": when,
                            "message_id": (msg.get("Message-ID") or "").strip(),
                            "references": (msg.get("References") or "").split()})
        return out


def run_sync(*, now: datetime | None = None, client: Any = None) -> dict[str, Any]:
    """The desk hook (every daytime run): one Voice inbox pass in its own transaction. Counts only; a Gmail failure is a
    short code, never a failed run."""
    from db.database import session_scope
    from engine import gmail_autopilot as gm
    if not (settings().get("gv_bridge") or {}).get("enabled", True):
        return {}
    try:
        if client is None:
            creds = gm.credentials()
            if not creds:
                return {}
            client = ImapGmailClient(*creds)
        with session_scope() as s:
            return {k: v for k, v in sync_gv_inbox(s, client, now=now).items() if v}
    except Exception as exc:                   # noqa: BLE001 - the run goes on
        return {"gv_error": type(exc).__name__}
