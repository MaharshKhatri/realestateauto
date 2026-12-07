"""Human-action alerts. Reserve a stable Message-ID before SMTP, even across restarts."""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

from engine import desk_state

TYPES = frozenset({"URGENT_CALL_REQUIRED", "MONEY_OR_CONTRACT_REQUIRED", "SYSTEM_FAILURE",
                   "API_OR_AUTH_EXHAUSTED", "TELNYX_10DLC_APPROVED", "MANUAL_SMS_BATCH"})
SCHEMA = """CREATE TABLE IF NOT EXISTS alerts(kind TEXT,entity TEXT,digest TEXT,status TEXT,
message_id TEXT,updated TEXT,PRIMARY KEY(kind,entity,digest));"""


def emit(kind, entity, body, *, deliver=None):
    if kind not in TYPES:
        return False
    if kind == "MANUAL_SMS_BATCH" and os.getenv("SMS_TRANSPORT_MODE", "copy_paste_queue") != "copy_paste_queue":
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
            msg, _ = na.build_message(to, f"[{kind}] {entity}", body, cold=False)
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


def legacy(subject, body):
    """Old producers also pass through the human-action policy."""
    upper = subject.upper()
    if upper.startswith("[READY-TO-SIGN]"):
        return False  # the packet generator owns the signable-document notification
    if ("SIGN-IN" in (subject + body).upper() or "AUTHENTICATION FAILED" in (subject + body).upper()) and upper.startswith("[AUTOPILOT-WARN]"):
        return emit("API_OR_AUTH_EXHAUSTED", subject, body)
    return False
