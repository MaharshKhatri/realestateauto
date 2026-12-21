"""v6.2 step 2: the unanswered-reply watchdog.

Every human message on a known deal or buyer thread (the 11 mailboxes' INBOX + Spam, Telnyx texts, Google Voice texts / voicemails forwarded to
Gmail) that has had no answer in its thread for 45+ minutes is listed with a plain-words reason:

    AI budget                  the reply engine queued a template because the AI budget stopped it
    gate refused: <gate>       a send gate refused the drafted answer
    thread unmatched           the sender is known but the house can't be told (two houses, or none named)
    state unknown              the thread has no state, so the state gate can't clear an answer
    human-only / warm hold     the deal is held for the operator (warm negotiation, human-only lock)
    waiting on the operator    an escalation ([READY-TO-SIGN], [CALL-REQUIRED] ...) is the operator's by design
    not read yet               the reply engine has not processed the message
    no answer drafted          the engine read it and drafted nothing

Answered = a later message of ours in the same thread (Gmail Sent of that mailbox, matched like the reply engine does), a Telnyx text to that
number after it, or (Voice) a Sent message to the Voice relay of that number. A pending, non-escalation approval draft is NOT listed here: the
30-minute [UNSENT-DRAFT] alert already names it. One "[UNANSWERED] N replies waiting" e-mail per new batch (each message alerted once).
Self-mail only: streets and senders may appear in the e-mail, never in a public log.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from engine import desk_state

LOGGER = logging.getLogger(__name__)
AFTER = timedelta(minutes=45)
LOOKBACK_DAYS = 3
ET_NAME = "America/New_York"


@dataclass
class Row:
    key: str
    channel: str              # email / sms / voice
    mailbox: str
    street: str
    sender: str
    age_min: int
    reason: str
    command: str
    received: str

    def line(self) -> str:
        return (f"- {self.street or 'unknown house'} | {self.sender} | {self.channel}{' ' + self.mailbox if self.mailbox else ''} | "
                f"{self.age_min} min | {self.reason}\n    {self.command}")


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _parse(stamp: Any) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    except ValueError:
        return None


# v6.8: the reply engine's recorded decision per message (auto_negotiator.decided) -> no answer due, or the reason it is waiting
DECISIONS_NOT_DUE = {"stopped", "ai_stopped", "courtesy", "ai_courtesy", "dead_or_withdrawn", "answered", "ai_sent"}
DECISION_REASONS = {
    "old": ("older than the reply engine's baseline: the operator answers", "scripts/mail_hub.py --inbox --days 2   then --reply"),
    "ai_scheduled": ("reply scheduled but not sent (send window / gap / a gate at send time)", "scripts/mail_hub.py --approvals list"),
    "ai_blocked": ("the engine's draft was blocked by a gate", "scripts/mail_hub.py --approvals list   (then --reply by hand)"),
    "ai_fallback": ("the model failed: deterministic draft queued", "scripts/mail_hub.py --approvals list"),
    "ai_queued": ("draft queued for approval", "scripts/mail_hub.py --approvals list"),
    "ai_parked": ("draft parked after 3 failed send-time checks", "scripts/mail_hub.py --approvals list   (send / edit, or reprocess)"),
    "ai_shadow": ("shadow mode: draft queued for approval", "scripts/mail_hub.py --approvals list"),
    "ai_escalated": ("escalated to the operator (READY-TO-SIGN / CALL-REQUIRED / REVIEW)", "scripts/mail_hub.py --approvals list"),
    "ai_budget_held": ("AI budget: template draft held", "scripts/mail_hub.py --approvals list"),
    "ai_budget_auto": ("AI budget: template reply scheduled", "scripts/mail_hub.py --approvals list"),
    "ai_cancelled_queued": ("scheduled draft cancelled at send time: queued for approval", "scripts/mail_hub.py --approvals list"),
    "ai_cancelled": ("scheduled draft cancelled at send time: nothing was sent", "scripts/mail_hub.py --inbox --days 2   then --reply"),
    "orphan_requeued": ("scheduled draft was cancelled with no approval row: queued for approval now", "scripts/mail_hub.py --approvals list"),
}

# v7.4 (Dec 12: five pool replies sat "reply scheduled but not sent" for hours): a draft cancelled at send time before v7.3 left the
# decision "ai_scheduled", no pending item and no approval row, and the message was marked processed, so nothing ever revisited it. The
# runner's scan (never the read-only CLI) queues each such message for approval once. Nothing is sent from here.
REQUEUE_ORPHANS = True
ORPHAN_AFTER = timedelta(minutes=30)
ORPHAN_REASON = "a scheduled reply was cancelled at send time and never queued: review the draft"


# v8.2.17 (2026-12-19 reconciliation: 12 agent replies owed while every one read "handled"): when the engine SCHEDULED a reply it retired
# the message's approval row as "superseded: handled by the autonomous reply engine" before anything went out. A send later cancelled at
# send time, or dropped when the desk went approval-only, left a message nobody answered that [UNANSWERED] skipped (superseded = handled)
# and the orphan re-queue skipped too (an approval row existed). Such a row is not evidence of an answer: only Sent is.
ENGINE_RETIRED_WHY = "handled by the autonomous reply engine"
ENGINE_RETIRE_HONEST = True


def engine_retired(item: dict[str, Any]) -> bool:
    """True for an approval the reply engine retired when it only scheduled (or closed) a reply: it proves nothing was sent."""
    return bool(ENGINE_RETIRE_HONEST and item.get("status") == "superseded" and item.get("superseded_why") == ENGINE_RETIRED_WHY)


def orphan_scheduled(inb: Any, *, approvals: list[dict[str, Any]], an_state: dict[str, Any], now: datetime) -> bool:
    """True for a message the engine scheduled a reply to that is neither pending nor in the approval queue (any status)."""
    mid = getattr(inb, "message_id", "") or ""
    if not mid:
        return False
    dec = (an_state.get("decisions") or {}).get(mid) or {}
    when = _parse(dec.get("ts"))
    if dec.get("what") != "ai_scheduled" or when is None or now - when < ORPHAN_AFTER:
        return False
    for lane in ("ai_pending", "pending"):
        if any((row or {}).get("message_id") == mid for row in (an_state.get(lane) or {}).values()):
            return False
    return not any(item.get("message_id") == mid and not engine_retired(item) for item in approvals)


# -- reasons -------------------------------------------------------------------------------------------------------------------------
# v8.2.18 (2026-12-19 reconcile): rows the operator closed as stale / resolved, or moved to a human (human_required: a call is owed, not an
# e-mail; operator_review: answered by hand) are decisions, not owed replies. Before this the [UNANSWERED] list went from 4 to 14.
RECONCILED_HANDLED = True
RECONCILED_STATUSES = ("stale", "resolved", "human_required", "operator_review")


def email_reason(inb: Any, rec: dict[str, Any] | None, *, approvals: list[dict[str, Any]], an_state: dict[str, Any], thread_key: str = "",
                 status: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """(reason, command) for one unanswered e-mail, or None when it is not ours to list (a pending draft: [UNSENT-DRAFT] has it)."""
    if rec is not None and rec.get("notice"):
        return None                                                  # v6.2c-4: a dotloop notice: no answer is due
    item = next((i for i in reversed(approvals) if i.get("message_id") == inb.message_id and not engine_retired(i)), None)
    if item is not None:
        st_ = item.get("status")
        if st_ in ("rejected", "dismissed", "sent", "info", "superseded") or (RECONCILED_HANDLED and st_ in RECONCILED_STATUSES):
            return None                                              # the operator decided (or it went): not unanswered
        if st_ == "pending":
            extra = item.get("llm") or item.get("extra") or {}
            if item.get("kind") == "escalation":
                return f"waiting on the operator ({item.get('scenario') or 'escalation'})", f"scripts/mail_hub.py --approvals list   (#{item['id']})"
            if extra.get("ai_budget") or any("AI budget" in str(r) for r in item.get("reasons") or []):
                return "AI budget: template draft held", f"scripts/mail_hub.py --approvals send {item['id']}   (or reprocess {item['id']})"
            if item.get("body"):
                return None                                          # a draft waits: [UNSENT-DRAFT] reports it at 30 minutes
            why = "; ".join(str(r) for r in (item.get("reasons") or [])[-2:]) or "no draft"
            return f"gate refused: {why}", f"scripts/mail_hub.py --approvals reprocess {item['id']}"
    if rec is None:
        return "thread unmatched (sender known, house not identified)", "scripts/mail_hub.py --inbox --days 2   (then --reply on the right house)"
    if rec.get("ambiguous"):
        return "thread unmatched (two possible houses)", "scripts/mail_hub.py --inbox --days 2   (then --reply on the right house)"
    if not str(rec.get("state") or "").strip():
        return "state unknown (the state gate can't clear an answer)", "scripts/queue_ops.py set <id> state <ST>   then --approvals reprocess"
    if (status or {}).get("status") in ("human_only", "hold") or (thread_key and thread_key in (an_state.get("ai_human_only") or {})):
        return "human-only / warm hold", "answer it from Gmail (the deal is held for you)"
    street = str(rec.get("street") or "")
    for ev in reversed(an_state.get("ai_events") or []):
        when = _parse(ev.get("ts"))
        if ev.get("street") == street and ev.get("mailbox") == inb.mailbox and when and when >= _utc(inb.date) - timedelta(minutes=1):
            if ev.get("action") in ("reply_blocked", "reply_cancelled"):
                return f"gate refused: {ev.get('note') or ev.get('action')}", "scripts/mail_hub.py --approvals list"
            if "budget" in str(ev.get("note") or "").lower():
                return "AI budget", "scripts/mail_hub.py --approvals list"
            break
    if inb.message_id and inb.message_id not in set(an_state.get("processed") or []):
        return "not read yet by the reply engine", "scripts/mail_hub.py --auto-run"
    what = str(((an_state.get("decisions") or {}).get(inb.message_id) or {}).get("what") or "")
    if what in DECISIONS_NOT_DUE:
        return None                                                  # v6.8: a stop, a courtesy close, a DEAD deal: no answer is due
    if what in DECISION_REASONS:
        reason, cmd = DECISION_REASONS[what]
        return reason, cmd
    if what:
        return f"engine outcome {what}: nothing was sent", "scripts/mail_hub.py --approvals list   (or --reply by hand)"
    return ("read before the engine recorded its decisions (v6.8): look at it and answer by hand",
            "scripts/mail_hub.py --inbox --days 1   then --reply")


# -- answered? -----------------------------------------------------------------------------------------------------------------------
ANY_MAILBOX = True            # v6.8: a reply typed in ANY mailbox's Sent counts (fixtures before v6.8 pin it off)
SAME_SUBJECT = True           # v6.8b: same person + same subject after the inbound = answered
NO_ANSWER_DUE = True          # v6.8b: receipts, thank-yous, "I'll get back to you", under contract / sold, third parties are not listed

# -- no answer due (v6.8b, the 2026-12-10 alert audit: 13 of 13 [UNANSWERED] rows were closed threads, thanks, promises or title mail) ------
_ACK = re.compile(r"(?i)^\W*(?:ok(?:ay)?|thanks?|thank you|ty|got it|received|receipt|sounds good|will do|perfect|great|noted|appreciated?|"
                  r"you'?re welcome|no problem|confirmed|done|yes,? (?:received|got it))\b")
_WAIT = re.compile(r"(?i)\b(?:i'?ll|i will|we'?ll|we will|will)\s+(?:\w+\s+){0,2}(?:get|send|have|let you know|get back|follow up|circle back|"
                   r"check|reach out|forward|update you|pass (?:it|this) along)\b|\b(?:waiting (?:on|to hear)|checking with (?:the |my )?(?:seller|client|owner))\b")
_THIRD_PARTY = re.compile(r"(?i)\b(?:title|settlement|escrow|closing|abstract|attorney|law (?:firm|office)|lender|mortgage)\b")
_RECEIPT_SUBJECT = re.compile(r"(?i)\b(?:receipt|earnest money|emd|wire (?:confirmation|received)|commitment|title order|closing (?:date|disclosure))\b")


def _domain(addr: str) -> str:
    return str(addr or "").rsplit("@", 1)[-1].lower()


def no_answer_due(inb: Any, rec: dict[str, Any] | None, *, knows: Any = lambda s: True) -> str:
    """Why this message needs no answer from us ("" = it may). Conservative: a question mark or a dollar figure is always answerable."""
    from engine.auto_negotiator import core_text
    from engine import hot_reply_alerts as hra
    core = " ".join(core_text(getattr(inb, "text", "") or "").split())
    words = core.split()
    status = hra.classify_thread_status(core) if core else None
    if status in ("under_contract", "sold"):
        return f"they said {status.replace('_', ' ')}"
    sender = str(getattr(inb, "sender", "") or "").lower()
    their = str((rec or {}).get("to") or "").lower()
    who = f"{getattr(inb, 'sender_name', '') or ''} {sender}"
    if (rec is not None and their and sender != their and _domain(sender) != _domain(their) and not knows(sender)
            and (_THIRD_PARTY.search(who) or _RECEIPT_SUBJECT.search(str(getattr(inb, "subject", "") or "")))):
        return "third party on the deal (title / attorney / lender): no answer due from the desk"
    if "?" in core or "$" in core or not words:
        return ""
    from engine import text_rules
    if text_rules.polite_pass(core):                                   # v8.1: "No thank you" / "Not interested" / "Pass"
        return "they passed on this deal (PASSED_THIS_DEAL): no answer due"
    if len(words) <= 15 and _ACK.search(core):
        return "a thank-you / receipt"
    if len(words) <= 30 and _WAIT.search(core):
        return "they promised to come back to us"
    return ""



def email_answered(inb: Any, sent_rows: Iterable[tuple], own: set[str], *, street: str = "") -> bool:
    """Our answer went out after their message: the same thread (Message-ID / References / subject), or (v6.8) a message to the same
    person naming the same street, typed by hand in any of our mailboxes."""
    from engine.auto_negotiator import _na, sent_matches, subject_key
    rows = [m for m in sent_rows if set(m[1]) - own and _utc(m[0]) > _utc(inb.date)]
    if any(sent_matches(inb, m) for m in rows):
        return True
    # v6.8b (2026-12-10): a reply typed in Gmail to the same person under the same subject counts even when its References point at
    # another message of the thread (the operator answered an earlier message, or the agent's client dropped the headers)
    key = subject_key(inb.subject)
    if SAME_SUBJECT and key and any(inb.sender in m[1] and subject_key(str(m[2] if len(m) > 2 else "")) == key for m in rows):
        return True
    if not (ANY_MAILBOX and street):
        return False
    na = _na()
    want = na.normalize_street(street)
    who = na.normalize_counterparty(inb.sender)
    for m in rows:
        to = {na.normalize_counterparty(r) for r in m[1]}
        if (who in to or inb.sender in m[1]) and want and want in na.normalize_street(str(m[2] if len(m) > 2 else "")):
            return True
    return False


def sms_rows(db_path: Path, since: datetime) -> dict[str, list[tuple[datetime, str]]]:
    """phone10 -> [(when, direction)] from the Telnyx history (empty when the table isn't there)."""
    out: dict[str, list[tuple[datetime, str]]] = {}
    if not db_path.exists():
        return out
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sms_history)")}
        if not cols:
            return out
        direction = "direction" if "direction" in cols else "'out'"
        body = "body" if "body" in cols else "''"
        from engine import text_rules
        last_out: dict[str, str] = {}
        for phone, at, d, text in con.execute(f"SELECT phone, at, {direction}, {body} FROM sms_history WHERE at>=? ORDER BY at",
                                              (since.isoformat(),)):
            when = _parse(at)
            msg_text = str(text or "")
            if str(d or "out") != "in":
                last_out[str(phone)] = msg_text
            if when and str(d or "out") == "in" and (text_rules.is_reaction(msg_text) or text_rules.is_non_re_spam(msg_text)
                                                        or text_rules.polite_pass(msg_text)
                                                        or text_rules.checkback_ack(msg_text, last_out.get(str(phone), ""))):
                continue                                              # v7.2: tapbacks & v8.0 non-RE spam are never owed an answer (v8.2.5: check-back acks)
            if when:
                digits = "".join(ch for ch in str(phone) if ch.isdigit())[-10:]
                out.setdefault(digits, []).append((when, str(d or "out")))
    finally:
        con.close()
    return out


def sms_unanswered(history: dict[str, list[tuple[datetime, str]]], deal_for_phone: Any, now: datetime, *, stopped: Any = lambda p: False) -> list[Row]:
    rows: list[Row] = []
    for phone, events in history.items():
        ins = [w for w, d in events if d == "in"]
        if not ins or stopped(phone):
            continue
        last_in = max(ins)
        if any(w > last_in for w, d in events if d != "in") or now - last_in < AFTER:
            continue
        deal = deal_for_phone(phone)
        if not deal:
            continue                                                  # only a known deal or buyer counts
        rows.append(Row(key=f"sms:{phone}:{last_in.isoformat()}", channel="sms", mailbox="", street=str(deal.get("street") or deal.get("label") or ""),
                        sender=f"...{phone[-4:]}", age_min=int((now - last_in).total_seconds() // 60), received=last_in.isoformat(),
                        reason=str(deal.get("why") or "no text drafted (check [SMS-STUCK] / the SMS worker log)"),
                        command=f'scripts/sms_send.py --to {phone} --body "..." --dry-run'))
    return rows


def voice_unanswered(events: Iterable[dict[str, Any]], answered: Any, now: datetime) -> list[Row]:
    """Google Voice texts / voicemails the matcher attributed to a house (gv_texts.json events) with no answer since."""
    rows: list[Row] = []
    latest: dict[str, dict[str, Any]] = {}
    for e in events:
        if e.get("kind") not in ("text", "voicemail") or not e.get("matches"):
            continue
        when = _parse(e.get("ts"))
        if not when or now - when < AFTER or now - when > timedelta(days=LOOKBACK_DAYS):
            continue
        phone = str(e.get("phone") or "")
        prev = latest.get(phone)
        if prev is None or when > prev["_when"]:
            latest[phone] = {**e, "_when": when}
    for phone, e in latest.items():
        if answered(phone, e["_when"], e):
            continue
        street = ", ".join(sorted({str(m.get("street") or m.get("street_key") or "") for m in e["matches"]} - {""})) or "attributed house"
        rows.append(Row(key=f"voice:{e.get('mid') or phone}", channel="voice", mailbox="primary", street=street,
                        sender=f"...{phone[-4:]}" if phone else "unknown number", age_min=int((now - e["_when"]).total_seconds() // 60),
                        received=e["_when"].isoformat(), reason=f"Google Voice {e.get('kind')}: no text back yet",
                        command=f'scripts/sms_send.py --to {phone} --body "..." --dry-run' if phone else "answer it in Google Voice"))
    return rows


# -- the scan --------------------------------------------------------------------------------------------------------------------------
FETCH_SECONDS = float(os.getenv("UNANSWERED_FETCH_SECONDS", "60"))    # v7.0: one mailbox folder never holds the whole scan (v7.0b: 120 -> 60)
# v7.0b (2026-12-11: the scan took 4 min 50 s live, the primary inbox read timing out inside it): the mailboxes are read in parallel, one worker
# per mailbox (each read opens its own IMAP connection), and the whole read phase stops at DEADLINE_SECONDS; a mailbox still reading then is
# reported as "<mailbox>: deadline" and skipped (can't tell = not listed), never waited for.
WORKERS = max(1, int(os.getenv("UNANSWERED_WORKERS", "6")))
DEADLINE_SECONDS = float(os.getenv("UNANSWERED_DEADLINE_SECONDS", "150"))
HEADER_PREFILTER = True                                                    # v7.0: bodies only for messages that may be ours


def _relevant(idx: Any):
    def keep(info: dict[str, Any]) -> bool:
        if info.get("bulk"):
            return False
        if not HEADER_PREFILTER or not hasattr(idx, "might_relate"):
            return True
        return bool(idx.might_relate(info))
    return keep


def _boxed(label: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
    import threading
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:                                   # noqa: BLE001 - re-raised below
            box["error"] = exc
    worker = threading.Thread(target=run, name=f"unanswered-{label}", daemon=True)
    worker.start()
    worker.join(max(1.0, FETCH_SECONDS))
    if worker.is_alive():
        raise TimeoutError(f"{label} read took over {FETCH_SECONDS:.0f} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _fetch_boxed(io: Any, mb: str, folder: str, days: int, idx: Any) -> list[Any]:
    """io.fetch under a wall-clock limit (a daemon thread the process drops at exit). A timeout raises TimeoutError, which the scan reports
    as "<mailbox> <folder>: TimeoutError" and goes on: the 2026-12-10 audit's primary-inbox pass hung for 56 minutes, and a scan that never
    returns raises no [UNANSWERED] alert at all."""
    kwargs: dict[str, Any] = {"relevant": _relevant(idx)}
    if _accepts(io.fetch, "exclude_own"):
        kwargs["exclude_own"] = True                                   # v7.3: our own alerts never reach the header fetch
    return list(_boxed(f"{mb} {folder}", io.fetch, mb, folder, days, **kwargs) or [])


def _accepts(fn: Any, name: str) -> bool:
    import inspect
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _read_one(io: Any, mb: str, days: int, idx: Any) -> tuple[list | None, dict[tuple[str, str], list], list[str]]:
    """One mailbox: Sent, then INBOX and Spam (each under FETCH_SECONDS). No Sent = no folders read (can't tell = not listed)."""
    errors: list[str] = []
    folders: dict[tuple[str, str], list] = {}
    try:
        sent = list(_boxed(f"{mb} sent", io.sent_messages, mb, days + 1))
    except Exception as exc:                                           # noqa: BLE001 - can't tell = not listed as unanswered
        return None, folders, [f"{mb} sent: {type(exc).__name__}"]
    for folder in ("inbox", "spam"):
        try:
            folders[(mb, folder)] = _fetch_boxed(io, mb, folder, days, idx)
        except Exception as exc:                                       # noqa: BLE001
            errors.append(f"{mb} {folder}: {type(exc).__name__}")
    return sent, folders, errors


def read_mailboxes(io: Any, days: int, idx: Any, *, deadline: float | None = None) -> tuple[dict[str, list], dict[tuple[str, str], list], list[str]]:
    """Every mailbox in parallel under one overall deadline. Returns (sent per mailbox, inbound per (mailbox, folder), errors)."""
    import queue as _queue
    import threading
    import time
    limit = DEADLINE_SECONDS if deadline is None else deadline
    sent_by: dict[str, list] = {}
    inbound_by: dict[tuple[str, str], list] = {}
    errors: list[str] = []
    mailboxes = list(io.accounts)
    todo: _queue.Queue = _queue.Queue()
    for mb in mailboxes:
        todo.put(mb)
    done: _queue.Queue = _queue.Queue()
    stop = threading.Event()

    def work() -> None:
        while not stop.is_set():                                      # past the deadline nobody starts another mailbox
            try:
                mb = todo.get_nowait()
            except _queue.Empty:
                return
            try:
                done.put((mb, _read_one(io, mb, days, idx)))
            except BaseException as exc:                               # noqa: BLE001
                done.put((mb, exc))
    for i in range(min(WORKERS, max(1, len(mailboxes)))):       # daemon threads: a hung read never holds the process at exit
        threading.Thread(target=work, name=f"unanswered-mb{i}", daemon=True).start()
    end = time.monotonic() + max(1.0, limit)
    finished: set[str] = set()
    while len(finished) < len(mailboxes):
        left = end - time.monotonic()
        if left <= 0:
            break
        try:
            mb, got = done.get(timeout=left)
        except _queue.Empty:
            break
        finished.add(mb)
        if isinstance(got, BaseException):
            errors.append(f"{mb}: {type(got).__name__}")
            continue
        sent, folders, errs = got
        errors.extend(errs)
        if sent is not None:
            sent_by[mb] = sent
            inbound_by.update(folders)
    stop.set()
    for mb in mailboxes:
        if mb not in finished:
            errors.append(f"{mb}: deadline")
    return sent_by, inbound_by, errors


def scan(now: datetime | None = None, *, io: Any = None, days: int = LOOKBACK_DAYS, repair: bool = False) -> tuple[list[Row], list[str]]:
    """Every unanswered human reply on a known thread, oldest first, plus read errors (mailbox: exception name)."""
    from engine import auto_negotiator as an
    now = _utc(now or datetime.now(timezone.utc))
    na = an._na()
    io = io or an.GmailIO()
    st_main = na.load_state()
    try:
        queue = na.load_queue()
    except Exception:                                                  # noqa: BLE001
        queue = []
    try:
        partners = na.load_partner_queue()
    except Exception:                                                  # noqa: BLE001
        partners = []
    idx = an.build_index(st_main, queue, partners)
    try:
        from engine import deal_ledger
        deals = deal_ledger.doc().get("deals") or {}
    except Exception:                                                  # noqa: BLE001 - an unreadable ledger never invents an answer
        deals = {}
    try:
        from engine import sms_transport
        text_history = sms_rows(Path(sms_transport.root()) / "sms_compliance.db", now - timedelta(days=LOOKBACK_DAYS))
    except Exception:                                                  # noqa: BLE001 - no readable texts = no cross-channel claim
        text_history = {}
    an_state = an.load_state()
    approvals = an.load_approvals()["items"]
    own = {a.lower() for a in io.own_addresses()}
    rows: list[Row] = []
    errors: list[str] = []
    sent_by, inbound_by, read_errors = read_mailboxes(io, days, idx)
    errors.extend(read_errors)
    every_sent = [row for rows_ in sent_by.values() for row in rows_]
    for mb in list(io.accounts):
        if mb not in sent_by:
            continue
        sent = every_sent if ANY_MAILBOX else sent_by[mb]             # v6.8: the operator may answer from any mailbox
        for folder in ("inbox", "spam"):
            if (mb, folder) not in inbound_by:
                continue
            for m in inbound_by[(mb, folder)]:
                if not m.human or now - _utc(m.date) < AFTER:
                    continue
                rec = idx.relate(m)
                if rec is None and not idx.knows(m.sender):
                    continue                                          # only known deal / buyer threads count
                if email_answered(m, sent, own, street=str((rec or {}).get("street") or "")):
                    continue
                deal = deals.get(str((rec or {}).get("id") or "")) if rec else None
                if deal:
                    from engine import response_reconciliation as rr
                    contacts = {m.sender, str((rec or {}).get("to") or ""), str(deal.get("agent_phone") or "")}
                    if rr.answered_by_deal_action(deal, inbound_at=m.date, channel="email", contacts=contacts):
                        continue
                    from engine import deal_ledger
                    phone = deal_ledger.digits(deal.get("agent_phone"))[-10:]
                    if phone and any(when > _utc(m.date) and direction != "in"
                                     for when, direction in text_history.get(phone, [])):
                        continue
                if NO_ANSWER_DUE and no_answer_due(m, rec, knows=idx.knows):
                    continue
                try:
                    status = na.status_for(rec) if rec and rec.get("street") else None
                except Exception:                                      # noqa: BLE001
                    status = None
                key = an.thread_key(rec, m) if rec else ""
                got = email_reason(m, rec, approvals=approvals, an_state=an_state, thread_key=key, status=status)
                if got is None:
                    continue
                reason, cmd = got
                if repair and REQUEUE_ORPHANS and orphan_scheduled(m, approvals=approvals, an_state=an_state, now=now):
                    try:
                        approvals.append(an.queue_for_approval(
                            m, an.Verdict("AMBIGUOUS", False, [ORPHAN_REASON], an.core_text(m.text)), rec, io=io, now=now, mode="iron",
                            state=(rec or {}).get("state")))
                        reason, cmd = DECISION_REASONS["orphan_requeued"]
                    except Exception as exc:                          # noqa: BLE001 - the scan still reports the row
                        LOGGER.warning("orphan requeue failed: %s", type(exc).__name__)
                if folder == "spam":
                    reason += " (in Spam)"
                rows.append(Row(key=f"email:{m.message_id or (mb + ':' + str(m.uid))}", channel="email", mailbox=mb,
                                street=str((rec or {}).get("street") or ""), sender=f"{m.sender_name} <{m.sender}>".strip(),
                                age_min=int((now - _utc(m.date)).total_seconds() // 60), reason=reason, command=cmd,
                                received=_utc(m.date).isoformat()))
    rows += _sms_rows(now, errors)
    primary = next((a for a in io.accounts if getattr(io.accounts[a], "primary", False)), next(iter(io.accounts), "primary"))
    rows += _voice_rows(now, io, errors, sent=sent_by.get(primary))
    rows = [r for r in rows if not handled(r)]
    rows.sort(key=lambda r: r.received)
    return rows, errors


# -- handled by a person: no answer is due (a receipt, an FYI, under contract, a hostile no) -----------------------------------------------
def _handled_path() -> Path:
    return desk_state.directory() / "unanswered_handled.json"


def _handled() -> dict[str, Any]:
    try:
        data = json.loads(_handled_path().read_text())
        return {"keys": dict(data.get("keys") or {}), "streets": dict(data.get("streets") or {})}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"keys": {}, "streets": {}}


def _street_key(street: str) -> str:
    return " ".join(str(street or "").lower().replace(".", "").split())


def handled(row: Row) -> bool:
    """v6.8: a row the operator (or the coordinator) marked handled: by its key, or every message on that street received before the mark."""
    data = _handled()
    if row.key in data["keys"]:
        return True
    mark = data["streets"].get(_street_key(row.street))
    return bool(mark and row.street and (row.received or "") <= str(mark.get("before") or ""))


def mark_handled(*, keys: Iterable[str] = (), streets: Iterable[str] = (), why: str = "", now: datetime | None = None) -> dict[str, int]:
    now = _utc(now or datetime.now(timezone.utc))
    keys, streets = list(keys), list(streets)
    data = _handled()
    for k in keys:
        data["keys"][k] = {"why": why, "at": now.isoformat()}
    for st in streets:
        data["streets"][_street_key(st)] = {"why": why, "before": now.isoformat()}
    path = _handled_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)
    return {"keys": len(keys), "streets": len(streets)}


def _sms_rows(now: datetime, errors: list[str]) -> list[Row]:
    try:
        from engine import deal_ledger, sms_transport
        hist = sms_rows(Path(sms_transport.root()) / "sms_compliance.db", now - timedelta(days=LOOKBACK_DAYS))
        deals = deal_ledger.doc().get("deals", {})
        by_phone: dict[str, dict[str, Any]] = {}
        for key, d in deals.items():
            for p in (d.get("agent_phone"), d.get("phone"), *(d.get("phones") or [])):
                digits = deal_ledger.digits(p)[-10:] if p else ""
                if digits:
                    by_phone[digits] = {"street": d.get("street") or key, "stage": d.get("stage")}
        try:
            buyers = json.loads((Path("state") / "verified_buyers.json").read_text())
            for b in (buyers.get("buyers") if isinstance(buyers, dict) else buyers) or []:
                digits = deal_ledger.digits(b.get("phone"))[-10:] if b.get("phone") else ""
                if digits and digits not in by_phone:
                    by_phone[digits] = {"street": f"buyer: {b.get('name') or b.get('company') or ''}".strip()}
        except (OSError, ValueError):
            pass

        try:
            from engine.auto_negotiator import _na
            stops = {str(p)[-10:] for p in (_na().load_state().get("do_not_contact_phones") or [])}
        except Exception:                                            # noqa: BLE001
            stops = set()

        def stopped(phone: str) -> bool:
            return phone[-10:] in stops
        return sms_unanswered(hist, lambda p: by_phone.get(p) if (by_phone.get(p) or {}).get("stage") != "DEAD" else None, now, stopped=stopped)
    except Exception as exc:                                          # noqa: BLE001
        errors.append(f"sms: {type(exc).__name__}")
        return []


def _voice_rows(now: datetime, io: Any, errors: list[str], *, sent: list | None = None) -> list[Row]:
    try:
        from engine import gv_reply_matcher as gv
        from engine.auto_negotiator import _na
        na = _na()
        store = gv.load(Path(na.GV_PATH))
        if sent is None:                                               # v7.0b: the scan's own (time-boxed) Sent read when it has one
            sent = _boxed("voice sent", io.sent_messages,
                          next((a for a in io.accounts if getattr(io.accounts[a], "primary", False)), next(iter(io.accounts), "primary")),
                          LOOKBACK_DAYS + 1)
        hist = sms_rows(_sms_db(), now - timedelta(days=LOOKBACK_DAYS + 1))

        def answered(phone: str, when: datetime, e: dict[str, Any]) -> bool:
            if any(w > when and d != "in" for w, d in hist.get(phone[-10:], [])):
                return True
            for m in sent:
                if _utc(m[0]) <= when:
                    continue
                for to in m[1]:
                    if phone and gv.is_relay(to) and phone in gv.relay_numbers(to):
                        return True
                    if any(to.lower() == str(x.get("to") or "").lower() for x in e.get("matches") or []):
                        return True
            return False
        return voice_unanswered(store.get("events") or [], answered, now)
    except Exception as exc:                                          # noqa: BLE001
        errors.append(f"voice: {type(exc).__name__}")
        return []


def _sms_db() -> Path:
    from engine import sms_transport
    return Path(sms_transport.root()) / "sms_compliance.db"


# -- alert + hook ----------------------------------------------------------------------------------------------------------------------
def _seen_path() -> Path:
    return desk_state.directory() / "unanswered_alerted.json"


def _load_seen() -> dict[str, str]:
    try:
        return dict(json.loads(_seen_path().read_text()))
    except (OSError, ValueError, TypeError):
        return {}


def alert(rows: list[Row], now: datetime, *, emit: Any = None) -> int:
    """One "[UNANSWERED] N replies waiting" e-mail when any row is new; each message is alerted once. Returns the number of new rows."""
    from engine import desk_alerts
    seen = _load_seen()
    new = [r for r in rows if r.key not in seen]
    if not new:
        return 0
    body = [f"{len(rows)} replies have waited 45+ minutes with no answer ({len(new)} new since the last alert).", ""]
    body += [("NEW " if r in new else "    ") + r.line() for r in rows]
    (emit or desk_alerts.emit)("UNANSWERED", f"{len(rows)} replies waiting", "\n".join(body))
    for r in new:
        seen[r.key] = now.isoformat()
    cutoff = now - timedelta(days=LOOKBACK_DAYS + 2)
    seen = {k: v for k, v in seen.items() if (_parse(v) or now) >= cutoff}
    path = _seen_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen))
    tmp.replace(path)
    return len(new)


LAST_COUNT: dict[str, Any] = {}


def _count_path() -> Path:
    return desk_state.directory() / "unanswered_count.json"


def last_count() -> dict[str, Any]:
    try:
        return dict(json.loads(_count_path().read_text()))
    except (OSError, ValueError, TypeError):
        return {}


WATCH_HOURS = (8, 20)                                                 # 8 AM-8 PM Eastern, every day of the week


def watching(now: datetime) -> bool:
    from zoneinfo import ZoneInfo
    return WATCH_HOURS[0] <= now.astimezone(ZoneInfo(ET_NAME)).hour < WATCH_HOURS[1]


def tick(now: datetime) -> dict[str, int]:
    """Runner hook (every 10 minutes): 8 AM-8 PM ET, every day."""
    if not watching(now):
        return {"unanswered": 0, "alerted": 0}
    rows, errors = scan(now, repair=True) if REQUEUE_ORPHANS else scan(now)
    n = alert(rows, now)
    try:
        _count_path().parent.mkdir(parents=True, exist_ok=True)
        _count_path().write_text(json.dumps({"at": now.isoformat(), "count": len(rows), "errors": len(errors)}))
    except OSError:
        pass
    return {"unanswered": len(rows), "alerted": n, "read_errors": len(errors)}


def digest_lines(now: datetime) -> list[str]:
    c = last_count()
    if not c:
        return ["UNANSWERED: not checked yet"]
    return [f"UNANSWERED: {c.get('count', 0)} replies waiting 45+ min (checked {str(c.get('at', ''))[11:16]} UTC)"]


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Unanswered human replies on our threads (45+ minutes)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--days", type=int, default=LOOKBACK_DAYS)
    ap.add_argument("--handled", action="append", default=[], help="a row key (email:<message-id>, sms:<phone>:<time>) needing no answer")
    ap.add_argument("--handled-street", action="append", default=[], help="every message on this street received until now needs no answer")
    ap.add_argument("--why", default="")
    args = ap.parse_args(argv)
    if args.handled or args.handled_street:
        print(json.dumps(mark_handled(keys=args.handled, streets=args.handled_street, why=args.why)))
        return 0
    rows, errors = scan(days=args.days)
    if args.json:
        print(json.dumps({"rows": [asdict(r) for r in rows], "errors": errors}, indent=1))
    else:
        print(f"{len(rows)} replies waiting 45+ minutes with no answer")
        for r in rows:
            print(r.line())
        for e in errors:
            print(f"COULD NOT READ: {e}")
    return 2 if errors else 0


def hook(now: datetime) -> dict[str, int]:
    """v6.8: the runner hook = the 10-minute reply SLA (re-drive once, then [SLA-MISS]; engine/reply_sla.py) + the 45-minute [UNANSWERED] scan."""
    out: dict[str, int] = {}
    try:
        from engine import reply_sla
        out.update(reply_sla.tick(now))
    except Exception as exc:                                          # noqa: BLE001 - the SLA watchdog never stops the scan
        LOGGER.warning("reply SLA failed: %s", type(exc).__name__)
    out.update(tick(now))
    return out


def _sla_tiers(now: datetime) -> dict[str, int]:
    from engine import reply_sla
    return reply_sla.tiers_hook(now)


RUNNER_HOOKS = {"unanswered": hook, "reply_sla_tiers": _sla_tiers}

if __name__ == "__main__":
    raise SystemExit(main())
