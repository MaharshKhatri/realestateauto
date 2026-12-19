"""Human-action alerts. Reserve a stable Message-ID before SMTP, even across restarts."""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

from engine import desk_state

IMMEDIATE = {
    "MONEY_OR_CONTRACT_REQUIRED": "APPROVE-CONTRACT",
    "APPROVE-CONTRACT": "APPROVE-CONTRACT",
    "HOT-DEAL-ACTION": "HOT-DEAL-ACTION",
    "SYSTEM-CRITICAL": "SYSTEM-CRITICAL",
    "HUMAN-HANDOFF": "CEO-ACTION",          # v8.1.1: a texter asked for a person / called out the bot: auto-replies halted on that thread
    "SYSTEM_FAILURE": "SYSTEM-CRITICAL",
    "API_OR_AUTH_EXHAUSTED": "SYSTEM-CRITICAL",
    "SELLER-NET-CALL": "CALL-NOW",          # v5.6: the seller's net fits our ceiling: call with the exact offer script
    "COMPETING-OFFER": "CALL-NOW",          # v5.6: another offer is on the table: call now, never e-mail alone
    "SHORT-SALE-CALL": "CALL-NOW",          # v5.6: a short sale: call for the lowest lender-approved number
    "MONEY-SHEET": "MONEY-SHEET",           # v5.6: the 8:15 AM call sheet (phones in full: a self-mail)
    "SMS-REPLY": "SMS-REPLY",               # v5.7: every inbound text with our answer underneath
    "DESK-DIGEST": "DESK-DIGEST",           # v5.7: the hourly digest of every inbound (e-mail, SMS, Voice) by deal
    "EMD-CAP": "EMD-CAP",                   # v5.8: an acceptance would push the earnest money owed over EMD_CAP_USD
    "CANCEL-SENT": "CANCEL-SENT",           # v5.8: the Day-8 written cancellation and refund request went out
    "CALL-LOG": "CALL-LOG",                 # v5.8: a call transcript was read; contacts it couldn't match need the operator
    "INSPECTION-DEADLINE": "INSPECTION-DEADLINE",
    "DEAL-AT-RISK": "DEAL-AT-RISK",         # v6.9: an accepted deal is <= 5 business days from its inspection end with no committed buyer  # v6.0: 2 business days before an inspection deadline with no buyer committed
    "SMS-STUCK": "SMS-STUCK",               # v6.0: every drafted text was refused: the reason and a suggested text
    "POF-REQUEST": "POF-REQUEST",           # v6.0: an agent asked for proof of funds: buyer POFs + lender letter requested
    "AUTO-LOI": "AUTO-LOI",                 # v6.0: automatic offer letters switched on / off (ceiling violation)
    "BUYER-HUNT": "BUYER-HUNT",             # v6.0: a seller accepted / countered near the ceiling: buyers first
    "UNSENT-DRAFT": "UNSENT-DRAFT",         # v6.1: a drafted reply sat unsent 30+ minutes in reply hours
    "UNDER-CAPACITY": "UNDER-CAPACITY",     # v6.1: a healthy mailbox under 50% of its cap at 2 PM
    "SMS-STRIKES": "SMS-STRIKES",           # v6.1: 2+ carrier strikes on texts today
    "CALL-OWED": "CALL-NOW",                # v6.1: a counterparty asked for a call: stays in the digest until logged done
    "AI-BUDGET": "AI-BUDGET",               # v6.2: a reply the AI budget / API could not write: template draft queued
    "10DLC": "10DLC",                       # v6.5: a configured sending number is not assigned to the campaign
    "BUYER-SLA": "BUYER-SLA",               # v6.5: an accepted deal with no buyer reply at 24 h / no confirmed buyer at 48 h
    "UNANSWERED": "UNANSWERED",             # v6.2: human replies with no answer and no draft for 45+ minutes
    "SUPPLY-LOW": "SUPPLY-LOW",             # v6.2c-2: under 1 sending day of never-e-mailed leads queued
    "REPLY-SLA-ESCALATE": "REPLY-SLA 8m",   # v8.2.17: a reply waiting on the operator's approval for 8+ minutes (coalesced per tick)
    "REPLY-SLA-BREACH": "REPLY-SLA BREACH", # v8.2.17: a reply waiting 10+ minutes (coalesced per tick)
    "SLA-MISS": "SLA-MISS",                 # v6.8: a human message still unanswered 10 min after its automatic re-drive
    "SELF-HEAL": "SELF-HEAL",
    "DRAFT-PARKED": "DRAFT-PARKED",         # v7.0b: a scheduled reply failed its send-time checks 3 times: parked, nothing sent
    "BUYER-COVERAGE": "BUYER-COVERAGE",     # v6.8: a READY deal reached fewer than 5 real cash buyers in 24 h (sourcing started)
    "BUYER-CONFIRMED": "BUYER-CONFIRMED",   # v6.8: a buyer replied "Confirmed" on a deal
    "PACKET-NEEDED": "PACKET-NEEDED",       # v7.4: a confirmed buyer texted an e-mail and the packet could not be sent by itself
    "LISTING-STATUS": "LISTING-STATUS",     # v7.4: a warm deal's listing now reads sold / pending / off market (listing APIs)
    "DEAL-WATCH": "DEAL-WATCH",             # v8.2.14: the read-only weekend watch found something new (services, approvals, locks, deadlines)
    "SMS-APPROVAL": "APPROVE-REPLY",        # v8.2.14: an automated text was drafted and held for the operator's approval
    "INSPECTION-CLOCK": "INSPECTION-CLOCK", # v6.8: an accepted deal has no escrow on file (no inspection deadline running)               # v6.8: a refusal class blocked reply drafts 3+ times in 24 h (counts only)
}
ROUTINE = {"DEAL-REPLY", "PARTNER-REPLY", "CALL-NOW", "REVIEW", "TELNYX_10DLC_APPROVED",
           "URGENT_CALL_REQUIRED", "MANUAL_SMS_BATCH", "AI-DIGEST", "APPROVE-REPLY", "AUTOPILOT-WARN"}
TYPES = frozenset(IMMEDIATE) | ROUTINE
# 2026-12-11 (the owner: "the inbox is flooding with alerts"; 33 alerts in 3 hours, SUPPLY-LOW 9x and SLA-MISS 6x because each new body
# was a new alert): status alerts the owner does not act on go out at most once per kind per THROTTLE_HOURS; the rest are held and
# listed in the next [DESK-DIGEST] ("HELD ALERTS"). Money, contract, call-now and system-critical alerts are never throttled.
THROTTLED = frozenset({"SUPPLY-LOW", "SLA-MISS", "BUYER-COVERAGE", "UNSENT-DRAFT", "BUYER-HUNT", "UNANSWERED", "SELF-HEAL",
                       "UNDER-CAPACITY", "BUYER-SLA", "INSPECTION-CLOCK", "SMS-STUCK", "AI-BUDGET", "DRAFT-PARKED", "POF-REQUEST",
                       "SMS-STRIKES", "BUYER-CONFIRMED", "AUTO-LOI", "CALL-LOG", "LISTING-STATUS", "SMS-APPROVAL"})
THROTTLE_HOURS = float(os.environ.get("ALERT_THROTTLE_HOURS", "6") or 6)
HELD_SCHEMA = "CREATE TABLE IF NOT EXISTS held(kind TEXT, entity TEXT, at TEXT);"
SCHEMA = """CREATE TABLE IF NOT EXISTS alerts(kind TEXT,entity TEXT,digest TEXT,status TEXT,
message_id TEXT,updated TEXT,PRIMARY KEY(kind,entity,digest));"""


def _recently_sent(kind, now=None):
    from datetime import timedelta
    since = ((now or datetime.now(timezone.utc)) - timedelta(hours=THROTTLE_HOURS)).astimezone(timezone.utc).isoformat()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
        return bool(db.execute("SELECT 1 FROM alerts WHERE kind=? AND status NOT IN ('local','failed') AND updated>=? LIMIT 1",
                               (kind, since)).fetchone())


def _hold(kind, entity, now=None):
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA + HELD_SCHEMA) as db:
        db.execute("INSERT INTO held VALUES (?,?,?)", (kind, str(entity)[:140], stamp))


def held_lines(now=None, hours=24):
    """The throttled alerts of the last `hours`, grouped by kind with the latest titles: one section of the [DESK-DIGEST]."""
    from datetime import timedelta
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).astimezone(timezone.utc).isoformat()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA + HELD_SCHEMA) as db:
        rows = db.execute("SELECT kind, entity FROM held WHERE at>=? ORDER BY at DESC", (since,)).fetchall()
    out, seen = [], {}
    for kind, entity in rows:
        seen.setdefault(kind, []).append(entity)
    for kind, titles in sorted(seen.items(), key=lambda kv: -len(kv[1])):
        uniq = list(dict.fromkeys(titles))[:3]
        out.append(f"{kind} x{len(titles)}: " + " | ".join(uniq))
    return out


def record(kind, entity, *, now=None):
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    digest = hashlib.sha256(str(entity).encode()).hexdigest()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
        db.execute("INSERT OR IGNORE INTO alerts VALUES (?,?,?,'local','',?)", (kind, digest, digest, stamp))


def daily_totals(now):
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo("America/New_York"))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
        return {r[0]: r[1] for r in db.execute(
            "SELECT kind,COUNT(*) FROM alerts WHERE status='local' AND updated>=? GROUP BY kind", (start,))}


def emit(kind, entity, body, *, deliver=None):
    if kind not in TYPES:
        return False
    if kind not in IMMEDIATE:
        record(kind, entity)
        return False
    if kind in THROTTLED and THROTTLE_HOURS > 0 and _recently_sent(kind):
        _hold(kind, entity)
        return False
    digest = hashlib.sha256(body.encode()).hexdigest()
    key = (kind, str(entity), digest)
    mid = "<desk-" + hashlib.sha256(repr(key).encode()).hexdigest() + "@khatriacquisitions.com>"
    stamp = datetime.now(timezone.utc).isoformat()
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
        if not db.execute("INSERT OR IGNORE INTO alerts VALUES(?,?,?,'reserved',?,?)", (*key, mid, stamp)).rowcount:
            return False
    try:
        if deliver:
            deliver(kind, body, mid)
        else:
            from engine.auto_negotiator import _na
            na = _na()
            to = (
                os.environ.get("OPERATOR_ALERT_EMAIL")
                or os.environ.get("HUMAN_ACTION_MAIL_TO")
                or "khatrimaharsh@gmail.com"
            ).strip()
            msg, _ = na.build_message(to, f"[{IMMEDIATE[kind]}] {entity}"[:150], body, cold=False)
            msg.replace_header("Message-ID", mid)
            na.send_smtp(msg)
    except Exception as exc:
        from engine.auto_negotiator import _na
        ambiguous = _na().classify_send_failure(exc) == "ambiguous"
        with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
            if ambiguous:
                db.execute("UPDATE alerts SET status='unknown' WHERE kind=? AND entity=? AND digest=?", key)
            else:
                db.execute("DELETE FROM alerts WHERE kind=? AND entity=? AND digest=?", key)
        raise
    with desk_state.database("sent_alerts_dedupe.db", SCHEMA) as db:
        db.execute("UPDATE alerts SET status='sent' WHERE kind=? AND entity=? AND digest=?", key)
    return True


def provider_failure(provider, status):
    """Alert on account-level failures without including a credential or request URL."""
    if status not in (401, 402, 403):
        return
    import contextlib
    with contextlib.suppress(Exception):
        emit("SYSTEM-CRITICAL", f"{provider} HTTP {status}", "The provider rejected the account or reported exhausted credit.")


def route(subject, body):
    """Pass through the daily digest and scheduled CEO actions. Handle all other alerts here."""
    import re
    tag = re.match(r"^\[([^\] #]+)", subject.strip().upper())
    kind = tag[1] if tag else "OTHER"
    if kind in {"AUTOPILOT-DAILY", "CEO-ACTION"}:
        return True
    if kind in IMMEDIATE:
        emit(kind, subject.partition("]")[2].strip(), body)
    elif kind == "AUTOPILOT-WARN" and re.search(
        r"authenticat|sign.in|credential|API budget|credit.{0,30}(?:exhaust|empty)|sender is stuck|daemon.{0,20}fail",
        subject + "\n" + body, re.I
    ):
        emit("SYSTEM-CRITICAL", subject.partition("]")[2].strip(), body)
    else:
        record(kind, subject + "|" + body)
    return False


def legacy(subject, body):
    return route(subject, body)
