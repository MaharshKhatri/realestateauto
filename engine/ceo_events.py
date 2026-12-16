"""Read-only evidence for the operator brief. Never forward raw messages or signing URLs."""
from __future__ import annotations

import logging
import os
import queue
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import auto_negotiator as mail, deal_ledger, desk_state, gv_reply_matcher as gv

LOG = logging.getLogger(__name__)
SIGNERS = {"dotloop.com": "Dotloop", "docusign.com": "DocuSign", "docusign.net": "DocuSign"}
TITLE = ("rresohio.com", "resourceres.com")
REGULATORS = ("ftc.gov", "donotcall.gov")
PROVIDERS = (*SIGNERS, *TITLE, *REGULATORS, "investorlift.com")
BID = re.compile(r"(?i)\b(?:offer(?:ing)?|bid|can do|will pay|will buy(?: it)? for|commit to)\b(?:\s+(?:of|is|at|for|you|cash|to pay))*[\s:$-]*(\d{1,3}(?:,\d{3})+|\d{5,7}|\d{2,3}k)\b")
BOOKED = re.compile(r"(?i)\b(?:showing|walk[- ]?through|tour)\b.{0,35}\b(?:booked|confirmed|scheduled)\b")
DONE = re.compile(r"(?i)\b(?:completed|fully signed|fully executed|all parties have signed|signing complete|you (?:have )?signed|voided|declined)\b")
IGNORE = re.compile(r"(?i)\b(?:out of (?:the )?office|automatic reply|unsubscribe|newsletter|webinar|no action (?:is )?(?:needed|required)|do not reply to this survey)\b")


def stamp(value):
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def domain(sender, hosts):
    host = sender.lower().rpartition("@")[2]
    return next((h for h in hosts if host == h or host.endswith("." + h)), "")


@dataclass(frozen=True)
class Event:
    kind: str
    at: datetime
    contact: str
    ref: str = ""
    subject: str = ""
    platform: str = ""
    detail: str = ""


def inbox(deals, io=None):
    """Bound all read-only mailbox scans together. A stalled pool inbox can't block local deadlines."""
    if io is None:
        if not os.getenv("SMTP_USER"):
            return []
        io = mail.GmailIO()
    live = [d for d in deals.values() if d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}]
    known = {who.lower() for d in live for who in (d.get("buyers") or {})}
    known.update(str(d.get("title_email") or "").lower() for d in live)
    known.update(str(d.get("agent_email") or "").lower() for d in live if d.get("offer_letters_sent"))
    known.discard("")
    na = mail._na()
    streets = {na.normalize_street(d["street"]) for d in live}

    def relevant(info):
        sender = info["sender"]
        if domain(sender, PROVIDERS) or gv.is_relay(sender):
            return True
        if info["bulk"]:
            return False
        text = " " + na.normalize_street(info["subject"]) + " "
        return sender in known or any(f" {s} " in text for s in streets)

    results = queue.Queue()

    def fetch(box):
        try:
            results.put(io.fetch(box, "inbox", 3, relevant=relevant, exclude_own=True))
        except Exception as exc:  # One mailbox failure must not suppress other alerts.
            LOG.warning("CEO inbox read failed for %s (%s)", box, type(exc).__name__)
            results.put([])

    deadline = time.monotonic() + 35
    for box in io.accounts:
        threading.Thread(target=fetch, args=(box,), daemon=True).start()
    messages = []
    for _ in io.accounts:
        try:
            messages.extend(results.get(timeout=max(0, deadline - time.monotonic())))
        except queue.Empty:
            LOG.warning("CEO inbox read timed out")
            break
    return messages


def _buyer_event(at, who, ref, text, platform):
    if re.search(r"(?i)\b(?:not interested|pass|withdraw|cancelled|not confirmed|not booked|stop|can't|cannot)\b", text):
        return None
    if bid := BID.search(text):
        price = int(bid[1].lower().replace(",", "").replace("k", "000"))
        if price >= 5000:
            return Event("bid", at, who, ref, platform=platform, detail=f"${price:,}")
    if BOOKED.search(text):
        return Event("booking", at, who, ref, platform=platform)
    if platform in ("InvestorLift", "Google Voice") and re.search(
            r"(?i)\b(?:inquiry|interested|new message|available|offer|walk[- ]?through|showing|access|see it|price|call me|details)\b", text):
        return Event("inquiry", at, who, ref, platform=platform)


def _document(subject):
    # Keep the document name, discarding reminder prefixes, links and envelope identifiers.
    text = re.sub(r"(?i)https?://\S+|\b[a-f0-9-]{16,}\b", "", subject)
    return re.sub(r"(?i)^(?:(?:re|reminder|completed|please sign|complete with docusign|signature requested|fully signed)\s*:\s*)+",
                  "", " ".join(text.split()))[:140].strip()


def mail_events(messages, deals, now):
    na = mail._na()
    streets = {k: na.normalize_street(d["street"]) for k, d in deals.items()}
    for m in messages:
        if m.own or m.bounce or not now - timedelta(days=3) <= m.date <= now:
            continue
        sender, subject = m.sender.lower(), m.subject
        host = domain(sender, PROVIDERS)
        voice = gv.kind(sender, subject)
        if subject.startswith("[") and not (host or voice):
            continue
        body = mail.core_text(m.text)
        text = subject + " " + body
        if IGNORE.search(subject) or not sender or (m.bulk or m.auto) and not (host or voice):
            continue
        ref = m.message_id or f"{m.mailbox}/{m.uid}"
        if host in SIGNERS and re.search(r"(?i)\b(?:account|subscription|license)\b", subject):
            if re.search(r"(?i)\b(?:renewed|confirmed|reactivated)\b", subject):
                yield "", Event("confirmed", m.date, sender, ref, subject, SIGNERS[host])
            elif re.search(r"(?i)\b(?:expires?|expiring|expiration|renew by|verification required)\b", subject):
                yield "", Event("account", m.date, sender, ref, _document(subject), SIGNERS[host])
            continue
        if host in REGULATORS:
            if re.search(r"(?i)\b(?:confirmed|renewed|successfully completed)\b", subject):
                yield "", Event("confirmed", m.date, sender, ref, subject, host)
            elif (re.search(r"(?i)\b(?:registration|account|do not call|dnc|subscription)\b", text)
                  and re.search(r"(?i)\b(?:expires?|expiring|deadline|confirmation required|confirm by|must confirm|renew by)\b", text)):
                yield "", Event("account", m.date, sender, ref, _document(subject), host)
            continue
        phone = deal_ledger.digits(gv.relay_phone(sender, subject)) if voice else ""
        normalized = " " + na.normalize_street(text) + " "
        hits = [k for k, street in streets.items() if f" {street} " in normalized]
        if not hits and not mail._ADDRESS.search(text):
            hits = [k for k, d in deals.items() if sender in (d.get("buyers") or {})
                    or sender == d.get("title_email") or phone and phone in buyer_phones(d)]
        if len(hits) != 1:
            continue
        key = hits[0]
        deal = deals[key]
        if host in SIGNERS:
            doc = _document(subject)
            if not doc:
                continue
            if DONE.search(subject) or re.search(r"(?i)all parties have signed|document has been completed", body):
                yield key, Event("signed", m.date, sender, ref, doc, SIGNERS[host])
            elif re.search(r"(?i)\b(?:sign|signature (?:required|requested)|review and sign|complete with docusign|needs your signature)\b", text):
                yield key, Event("signature", m.date, sender, ref, doc, SIGNERS[host])
        elif (host in TITLE or sender == deal.get("title_email")
              or re.search(r"(?i)\b(?:title|escrow) officer\b", m.sender_name + " " + m.text)):
            if IGNORE.search(body) or re.search(r"(?i)\bclosed successfully\b", subject):
                continue
            if (re.search(r"(?i)\b(?:emd|earnest money|deposit)\b.{0,35}\b(?:received|posted|confirmed|receipt)\b", text)
                    and not re.search(r"(?i)\b(?:not|never|haven't|hasn't|missing|unpaid)\b|\?", text)):
                yield key, Event("funded", m.date, sender, ref)
            elif (deal_ledger.binding_request(body) and re.search(r"(?i)\b(?:wire|emd|earnest money)\b", body)
                  or re.search(r"(?i)\b(?:emd|earnest money|deposit)\b.{0,25}\b(?:due|wire required)\b", text)):
                yield key, Event("wire", m.date, sender, ref)
            elif re.search(r"(?i)\b(?:please|need|confirm|review|sign|provide|request|action required|due|title commitment|closing disclosure)\b|\?", text):
                yield key, Event("title", m.date, sender, ref, _document(subject), "Gmail")
        elif sender == deal.get("agent_email"):
            yield key, Event("answer", m.date, sender, ref)
        else:
            platform, contact = "Gmail", sender
            if host == "investorlift.com":
                from engine import buyer_intake
                if not buyer_intake.detect_source(m):
                    continue
                contact_info = buyer_intake.extract_buyer_contact(m, deal=deal)
                contact = contact_info.get("email") or contact_info.get("phone") or "InvestorLift inbox"
                platform = "InvestorLift"
            elif voice in ("text", "voicemail") and phone:
                platform, contact = "Google Voice", phone
                if contact == deal_ledger.digits(deal.get("agent_phone")):
                    continue
            elif sender not in (deal.get("buyers") or {}) or deal["buyers"][sender].get("withdrawn"):
                continue
            copy = body if platform == "Gmail" and not BOOKED.search(subject) else text
            if event := _buyer_event(m.date, contact, ref, copy, platform):
                yield key, event


def buyer_phones(deal):
    return {deal_ledger.digits(b.get("phone") or who): who for who, b in (deal.get("buyers") or {}).items()
            if not b.get("withdrawn") and ("@" not in who or b.get("phone"))}


def _sms_root():
    return Path(os.getenv("SMS_STATE_DIR") or desk_state.directory())


def bookings(now):
    """Only a buyer who booked the slot needs attention. The VM fills proposed times."""
    path = _sms_root() / "walkthroughs.db"
    if not path.exists():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for key, who, when, changed in db.execute(
                "SELECT deal_id,walker,slot,updated_at FROM walkthroughs WHERE status='walker_booked'"):
            slot = stamp(when)
            if slot and slot > now and who:
                yield key, Event("booking", stamp(changed) or now, who, slot.isoformat(),
                                 detail=slot.strftime("%b %d at %I:%M %p %Z"))


def sms_events(deals, now):
    path = _sms_root() / "sms_compliance.db"
    if not path.exists():
        return
    phones = {}
    for key, d in deals.items():
        for p in (*buyer_phones(d), deal_ledger.digits(d.get("agent_phone"))):
            if p:
                phones.setdefault(p, set()).add(key)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sms_history)")}
        if not columns:
            return
        direction_col = "direction" if "direction" in columns else "'out'"
        for ref, number, body, at, direction in db.execute(
                f"SELECT id,phone,body,at,{direction_col} FROM sms_history WHERE at>=?", ((now - timedelta(days=14)).date().isoformat(),)):
            p = deal_ledger.digits(number)
            keys = phones.get(p, set())
            dt = stamp(at)
            if not keys or not dt or dt > now:
                continue
            matches = [k for k in keys if gv.street_mentioned(body, deals[k]["street"])]
            if len(matches or keys) != 1 or (not matches and mail._ADDRESS.search(body)):
                continue
            key = next(iter(matches or keys))
            if direction == "out":
                yield key, Event("texted", dt, p, ref, detail=body)
            elif p == deal_ledger.digits(deals[key].get("agent_phone")):
                yield key, Event("answer", dt, p, ref)
            elif dt >= now - timedelta(days=3) and (event := _buyer_event(dt, p, ref, body, "SMS")):
                yield key, event


def sent_events():
    """The national sender refreshes these Gmail Sent header tuples across all mailboxes."""
    cache = desk_state.read(desk_state.directory() / "sent_mailbox_cache.json", {})
    for mailbox in cache.values():
        for row in mailbox.get("messages", []):
            if len(row) >= 3 and (at := stamp(row[0])):
                for to in row[1]:
                    yield Event("sent", at, to.lower(), row[3] if len(row) > 3 else "", subject=row[2], detail=" ".join(row[4]) if len(row) > 4 else "")
