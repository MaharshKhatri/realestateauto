"""Local event intake. Only explicit, linked observed answers close reply clocks."""

import base64
import json
import re
import time
import zlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .legacy import digest, point
from .store import atomic, flag, restrict

OPT_OUT = re.compile(
    r"\b(?:unsubscribe(?: me)?|stopall|stop(?!\s+by\b)(?:\s+(?:texting|emailing|calling|contacting|messaging|sending|all|it|please|now|these|this|the messages))?|opt[\s-]?out|remove me|take me off|no more (?:messages|texts|emails|calls)|(?:don't|do not|never|dont)\s+(?:text|call|contact|email|message))\b",
    re.IGNORECASE,
)
RULES = [
    ("wrong_person", r"\bwrong (?:number|person|address)\b"),
    ("hostile", r"\b(?:harassment|report you|sue you)\b"),
    ("not_now", r"\b(?:not interested|not now|later|next month|not selling)\b"),
    ("already_listed", r"\b(?:already listed|under contract)\b"),
    ("needs_evidence", r"\b(?:proof of funds|show proof|send evidence)\b"),
    ("wants_call", r"\b(?:call me|give me a call)\b"),
    ("price_objection", r"\b(?:too low|too high|need more|lowest price)\b"),
    ("question", r"\?"),
    ("interested", r"\b(?:interested|tell me more|send details)\b"),
]


def classify(body):
    part = (
        re.split(
            r"(?im)^(?:>|on .+ wrote:\s*$|--\s*$|-----original message-----|begin forwarded message:)",
            body,
        )[0]
        .strip()
        .replace("’", "'")
    )
    if OPT_OUT.search(part) or re.fullmatch(
        r"(?:cancel|end|quit|revoke|stop all)[.!\s]*", part, re.IGNORECASE
    ):
        return "opt_out", 1.0
    if re.fullmatch(r"help[.! ]*", part, re.IGNORECASE):
        return "help", 1.0
    for name, pattern in RULES:
        if re.search(pattern, part, re.IGNORECASE):
            return name, 0.7
    return "review", 0.0


def add_window_seconds(observed, seconds, zone):
    # Operating window for review. DST transitions in the supported zones occur outside it.
    local = datetime.fromtimestamp(observed, ZoneInfo(zone))
    while True:
        start = local.replace(hour=8, minute=0, second=0, microsecond=0)
        end = start.replace(hour=21)
        local = max(local, start)
        if local < end:
            available = int((end - local).total_seconds())
            if seconds <= available:
                return int((local + timedelta(seconds=seconds)).timestamp())
            seconds -= available
        local = start + timedelta(days=1)


def validate(event):
    for key in (
        "origin",
        "source_id",
        "channel",
        "outcome",
        "endpoint",
        "thread",
        "evidence",
    ):
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ValueError("Missing required evidence")
    if (
        type(event.get("observed")) is not int
        or not 0 <= event["observed"] <= 4102444800
    ):
        raise ValueError("Expected UTC epoch seconds")
    for key in ("party", "property_id", "prior", "zone", "body"):
        if key in event and not isinstance(event[key], str):
            raise ValueError("Expected text")
    if event["outcome"] not in {
        "inbound",
        "hard_bounce",
        "complaint",
        "soft_bounce",
        "spam_placement",
        "manual_reply",
        "accepted",
        "sent",
        "delivered",
        "failed",
        "unknown",
        "reserved",
        "delivery_failed",
        "sending_failed",
        "delivery_unconfirmed",
        "draft",
    }:
        raise ValueError("Unknown outcome")
    if event["outcome"] == "inbound" and not event.get("body", "").strip():
        raise ValueError("Missing inbound content")
    return point(event["channel"], event["endpoint"])


def record(db, e, now):
    contact = validate(e)
    channel = e["channel"]
    outcome = e["outcome"]
    ts = e["observed"]
    thread = e["thread"]
    party = e.get("party", "")
    property_id = e.get("property_id", "")
    body = e.get("body", "")
    incoming = outcome == "inbound"
    category, confidence = classify(body) if incoming else (outcome, 1.0)
    key = digest(e["origin"], e["source_id"])
    fingerprint = digest(e)
    seen = db.execute(
        "SELECT fingerprint FROM observation WHERE id=?", (key,)
    ).fetchone()
    if seen and seen[0] == fingerprint:
        return "duplicate"
    if (
        incoming
        and category in {"opt_out", "wrong_person", "hostile"}
        or outcome in {"complaint", "hard_bounce"}
    ):
        restrict(db, channel, contact, category, key, now=now)
        if party and category in {"opt_out", "hostile", "complaint"}:
            restrict(db, "party", party, category, key, now=now)
    if seen:
        flag(db, "conflict", key, fingerprint, now)
        db.execute(
            """UPDATE send_job SET status='held',reason='conflict' WHERE status='queued'
          AND decision_id IN (SELECT id FROM decision WHERE thread IN (?,(SELECT thread FROM observation WHERE id=?)))""",
            (thread, key),
        )
        return "conflict"
    db.execute(
        "INSERT INTO observation VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
        (
            key,
            e["origin"],
            e["source_id"],
            fingerprint,
            ts,
            channel,
            outcome,
            contact,
            thread,
            party,
            property_id,
            e.get("prior"),
            e["evidence"],
            category,
            confidence,
            body,
        ),
    )
    if outcome == "manual_reply":
        db.execute(
            """UPDATE send_job SET status='held',reason='manual_activity' WHERE status='queued'
            AND decision_id IN (SELECT id FROM decision WHERE thread=? OR (channel=? AND endpoint=?))""",
            (thread, channel, contact),
        )
    if outcome in (
        "unknown",
        "reserved",
        "delivery_unconfirmed",
        "delivery_failed",
        "failed",
        "sending_failed",
        "soft_bounce",
    ):
        flag(db, "reconcile", key, outcome, now)
        restrict(db, channel, contact, "delivery_review", key, now=now)
    if incoming:
        db.execute(
            """UPDATE send_job SET status='replied',reason='inbound' WHERE status='queued'
                   AND decision_id IN (SELECT id FROM decision WHERE thread=? OR (party=? AND ?!='') OR (channel=? AND endpoint=?))""",
            (thread, party, party, channel, contact),
        )
        if not party or not property_id:
            flag(db, "identity_review", key, "unresolved_link", now)
        if confidence < 0.65 or category in ("wrong_person", "help", "hostile"):
            flag(db, "human_review", key, category, now)
        if category not in ("opt_out", "wrong_person", "hostile"):
            try:
                if not e.get("zone"):
                    raise ValueError("Missing timezone")
                due, hard, business = [
                    add_window_seconds(ts, n, e["zone"])
                    for n in (180 if channel == "sms" else 600, 1800, 14400)
                ]
            except (ValueError, ZoneInfoNotFoundError):
                due = hard = business = None
                flag(db, "timezone_review", key, "missing_or_invalid", now)
            db.execute(
                "INSERT INTO reply_sla VALUES(?,?,?,?,NULL,NULL)",
                (key, due, hard, business),
            )
    if outcome == "manual_reply" or incoming:
        prior = e.get("prior") if outcome == "manual_reply" else key
        if not prior:
            flag(db, "unlinked_manual", key, "missing_reference", now)
        else:
            matches = db.execute(
                """SELECT o.id,o.observed FROM observation o JOIN observation i ON i.id=o.prior
             WHERE i.id=? AND o.outcome='manual_reply' AND i.outcome='inbound' AND o.observed>=i.observed
             AND o.thread=i.thread AND o.endpoint=i.endpoint AND o.channel=i.channel AND i.party!='' AND o.party=i.party
             AND i.property_id!='' AND i.property_id=o.property_id ORDER BY o.observed,o.id""",
                (prior,),
            ).fetchall()
            if matches:
                db.execute(
                    "UPDATE reply_sla SET answered_by=?,answered=? WHERE inbound=?",
                    (matches[0][0], matches[0][1], prior),
                )
                db.executemany(
                    "UPDATE exception SET resolved=? WHERE kind='unlinked_manual' AND ref=? AND resolved IS NULL",
                    ((now, r[0]) for r in matches),
                )
            if outcome == "manual_reply" and not any(r[0] == key for r in matches):
                flag(db, "unlinked_manual", key, "check_prior", now)
    return "recorded"


def ingest(db, events, now=None):
    from collections import Counter

    counts = Counter()
    now = int(time.time()) if now is None else now
    with atomic(db):
        for event in events:
            try:
                if not isinstance(event, dict):
                    raise TypeError("Bad event shape")
                validate(event)
                digest(event)
            except (ValueError, TypeError):
                flag(db, "parse_error", digest(str(event)), "invalid_event", now)
                counts["invalid"] += 1
                continue
            counts[record(db, event, now)] += 1
    return dict(counts)


def archive(db, now):
    with atomic(db):
        rows = list(
            db.execute(
                "SELECT id,body FROM observation WHERE observed<? AND body IS NOT NULL",
                (now - 90 * 86400,),
            )
        )
        db.executemany(
            "UPDATE observation SET compressed=?,body=NULL WHERE id=?",
            ((zlib.compress(body.encode()), key) for key, body in rows),
        )
    return len(rows)


def history(db, thread):
    for r in db.execute(
        "SELECT * FROM observation WHERE thread=? ORDER BY observed,id", (thread,)
    ):
        row = dict(r)
        data = row.pop("compressed")
        if data is not None:
            row["body"] = zlib.decompress(data).decode()
        yield row


def webhook(db, raw, signature, timestamp, profile, now):
    """Local replay of Telnyx V2 raw bytes. Reject invalid proof before parsing."""
    try:
        if (
            not re.fullmatch("[0-9]{1,12}", timestamp)
            or abs(now - int(timestamp)) > 300
        ):
            raise ValueError()
        pub = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(profile["public_key"], validate=True)
        )
        pub.verify(
            base64.b64decode(signature, validate=True),
            timestamp.encode("ascii") + b"|" + raw,
        )
    except (ValueError, InvalidSignature, TypeError) as exc:
        raise ValueError("Invalid or stale webhook") from exc
    try:
        data = json.loads(raw)["data"]
        p = data["payload"]
        kind = data["event_type"]
        if kind not in ("message.received", "message.sent", "message.finalized"):
            raise ValueError()
        inbound = kind == "message.received"
        if p.get("messaging_profile_id") != profile["profile_id"] or len(p["to"]) != 1:
            raise ValueError()
        to = p["to"][0]
        sender = p["from"]["phone_number"]
        remote = sender if inbound else to["phone_number"]
        own = to["phone_number"] if inbound else sender
        if point("sms", own) != profile["number"]:
            raise ValueError()
        stamp = datetime.fromisoformat(data["occurred_at"])
        if stamp.tzinfo is None:
            raise ValueError()
        status = (
            "inbound" if inbound else "sent" if kind == "message.sent" else to["status"]
        )
        if not inbound and status not in {
            "delivered",
            "sent",
            "delivery_failed",
            "sending_failed",
            "delivery_unconfirmed",
            "failed",
            "unknown",
        }:
            raise ValueError()
        return ingest(
            db,
            [
                {
                    "origin": "telnyx",
                    "source_id": data["id"],
                    "observed": int(stamp.timestamp()),
                    "channel": "sms",
                    "endpoint": remote,
                    "outcome": status,
                    "thread": digest("unmatched", point("sms", remote), own),
                    "body": p.get("text", "") if inbound else "",
                    "evidence": p["id"],
                    "raw_digest": digest(data),
                }
            ],
            now,
        )
    except (KeyError, ValueError, IndexError, TypeError, AttributeError):
        with atomic(db):
            flag(
                db,
                "webhook_review",
                digest(base64.b64encode(raw).decode()),
                "invalid_signed_envelope",
                now,
            )
        return {"invalid": 1}
