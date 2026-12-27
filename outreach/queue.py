"""Scheduling model only. 'simulated' is never a provider outcome or a reply."""

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import MARKETS, PRIMARY, policy
from .legacy import digest, point
from .store import atomic, blocked, flag

DAY = 86400
ET = ZoneInfo("America/New_York")
DAYS = {"email": (0, 3, 8), "sms": (0, 3)}


def _key(text):
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def gate(db, d, contact, now):
    required = (
        "party",
        "property_id",
        "role",
        "thread",
        "transaction",
        "evidence",
        "purpose",
        "zone",
        "source",
        "verification_evidence",
    )
    if not all(isinstance(d.get(k), str) and d[k].strip() for k in required):
        return "missing_context"
    if (
        d.get("role") not in {"buyer", "seller", "listing_agent"}
        or d.get("market") not in MARKETS
    ):
        return "scope_review"
    if d.get("purpose") not in ("nonbinding_inquiry", "reviewed_offer"):
        return "operator_decision"
    if any(
        d.get(k) is not True
        for k in (
            "identity_verified",
            "business_reviewed",
            "contact_verified",
            "restrictions_checked",
            "dnc_clean",
        )
    ):
        return "missing_clearance"
    if (
        d.get("restrictions") != []
        or d.get("open_conflicts") != []
        or d.get("approval") != "reviewed"
    ):
        return "hold"
    if d.get("channel_authorized") is False or d.get("permitted_use") is False:
        return "hold"
    if "permission_until" in d and (
        type(d["permission_until"]) is not int or d["permission_until"] <= now
    ):
        return "stale_or_unknown"
    if any(
        type(d.get(k)) is not int or d[k] <= now
        for k in ("expires", "verification_until", "dnc_until")
    ):
        return "stale_or_unknown"
    if type(d.get("created")) is not int or d["created"] > now:
        return "future_decision"
    if d.get("identity_conflict") is not False:
        return "identity_review"
    if not isinstance(d.get("related_parties"), list) or not isinstance(
        d.get("organization"), str
    ):
        return "association_review"
    values = [
        d["party"],
        d["transaction"],
        d["organization"],
        d["property_id"],
        contact,
        *d["related_parties"],
    ]
    if any(not isinstance(x, str) or "resourcetitle" in _key(x) for x in values):
        return "prohibited_party"
    if any("hamilton" in _key(s) for s in [d["property_id"], d["transaction"]]):
        return "withdrawn_case_review"
    if blocked(
        db, d["channel"], contact, d["party"], d["organization"], d["transaction"], now
    ):
        return "restricted"
    if any(
        blocked(db, d["channel"], contact, v, v, now=now) for v in d["related_parties"]
    ):
        return "restricted_associate"
    try:
        ZoneInfo(d["zone"])
    except (ZoneInfoNotFoundError, ValueError):
        return "timezone_review"
    if db.execute(
        """SELECT 1 FROM observation WHERE outcome IN ('inbound','manual_reply','sent','accepted','delivered','unknown','reserved')
        AND (thread=? OR (channel=? AND endpoint=?) OR (party=? AND property_id=?)) AND observed>=? LIMIT 1""",
        (
            d["thread"],
            d["channel"],
            contact,
            d["party"],
            d["property_id"],
            d["created"],
        ),
    ).fetchone():
        return "prior_activity"
    if db.execute(
        """SELECT 1 FROM observation WHERE outcome IN ('sent','accepted','manual_reply','delivered') AND observed>?
        AND (party=? OR (channel=? AND endpoint=?)) AND property_id=? LIMIT 1""",
        (now - 45 * DAY, d["party"], d["channel"], contact, d["property_id"]),
    ).fetchone():
        return "cooldown"
    return None


def schedule(db, d, now, *, line_query=None):
    """Versioned immutable decision. A correction must have a new revision."""
    ident = d["id"]
    rev = d["revision"]
    if (
        not isinstance(ident, str)
        or not ident.strip()
        or type(rev) is not int
        or rev < 1
    ):
        raise ValueError("Invalid decision reference")
    fingerprint = digest(d)
    ref = digest(ident, rev)
    with atomic(db):
        previous = db.execute(
            "SELECT * FROM decision WHERE logical_id=? ORDER BY revision DESC LIMIT 1",
            (ident,),
        ).fetchone()
        if previous:
            if rev < previous["revision"]:
                return "stale_revision"
            if previous["fingerprint"] == fingerprint:
                return "duplicate"
            db.execute(
                "UPDATE send_job SET status='held',reason='superseded_or_conflicting' WHERE decision_id=? AND status='queued'",
                (previous["id"],),
            )
            if rev == previous["revision"]:
                flag(db, "decision_conflict", ref, fingerprint, now)
                return "conflict"
        try:
            contact = point(d["channel"], d["endpoint"])
            problem = gate(db, d, contact, now)
            if not problem and d["channel"] == "sms":
                from .dispatch import mobile_only

                route = (
                    mobile_only(contact, line_query)
                    if line_query
                    else "sms_evidence_required"
                )
                if route != "mobile":
                    problem = route
        except (ValueError, KeyError, TypeError):
            problem = "malformed"
            contact = ""
        db.execute(
            "INSERT INTO decision VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ref,
                ident,
                rev,
                fingerprint,
                json.dumps(d),
                str(d.get("thread", "")),
                str(d.get("party", "")),
                str(d.get("property_id", "")),
                str(d.get("channel", "")),
                contact,
                d.get("created") if type(d.get("created")) is int else now,
                d.get("expires") if type(d.get("expires")) is int else now,
            ),
        )
        if problem:
            flag(db, "decision_hold", ref, problem, now)
            return problem
        for step, days in enumerate(DAYS[d["channel"]], 1):
            due = max(now, d["created"] + days * DAY)
            if due >= d["expires"]:
                break
            db.execute(
                "INSERT INTO send_job(id,decision_id,revision,step,due,status) VALUES(?,?,?,?,?,'queued')",
                (digest(contact, ref, step), ref, rev, step, due),
            )
        return "queued"


def warmup(db, scope, channel, now, domain=""):
    day = datetime.fromtimestamp(now, ET).date().isoformat()
    r = db.execute("SELECT * FROM warmup WHERE scope=?", (scope,)).fetchone()
    if r and (r["paused"] or day < r["last_day"]):
        return 0, 0
    stage = r["stage"] + int(day > r["last_day"]) if r else 0
    return (
        policy.warm(stage + 1, domain) if channel == "email" else policy.DISPATCH["sms"]
    ), stage


def reserve(db, job, d, now, sender, domain, cap):
    channel = d["channel"]
    local = datetime.fromtimestamp(now, ZoneInfo(d["zone"]))
    if not 8 <= local.hour < 21:
        start = local.replace(hour=8, minute=0, second=0, microsecond=0) + timedelta(
            days=int(local.hour >= 21)
        )
        return "quiet", int(start.timestamp())
    if sender == PRIMARY or cap <= 0:
        return "sender_hold", None
    at = datetime.fromtimestamp(now, ET)
    day = at.date().isoformat()
    tomorrow = int(
        (at + timedelta(days=1))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    limit, stage = warmup(db, sender, channel, now, domain)
    if not limit:
        return "paused", None
    spacing = (
        45 + int(job["id"][:6], 16) % 136
        if channel == "email"
        else 8 + int(job["id"][:6], 16) % 18
    )
    budgets = [
        ("all/" + channel, policy.DISPATCH[channel], 0),
        (sender, min(cap, limit), spacing),
    ]
    if channel == "email":
        budgets.append(("domain/" + domain, policy.domain_limit(domain), 60))
    for scope, quota, gap in budgets:
        prev = db.execute(
            "SELECT * FROM rate_budget WHERE scope=? ORDER BY day DESC LIMIT 1",
            (scope,),
        ).fetchone()
        if prev and now < prev["last_at"]:
            return "clock_review", None
        if prev and prev["day"] == day and prev["used"] >= quota:
            return "cap", tomorrow
        if prev and now < prev["last_at"] + gap:
            return "spacing", prev["last_at"] + gap
    db.execute("INSERT OR REPLACE INTO warmup VALUES(?,?,?,0)", (sender, stage, day))
    for scope, _, _ in budgets:
        db.execute(
            """INSERT INTO rate_budget VALUES (?,?,1,?) ON CONFLICT(scope,day) DO UPDATE SET used=used+1,last_at=excluded.last_at""",
            (scope, day, now),
        )
    return "simulated", None


def simulate_one(db, params, now):
    with atomic(db):
        job = db.execute(
            """SELECT j.*,d.details,d.endpoint FROM send_job j JOIN decision d ON j.decision_id=d.id
                        WHERE j.status='queued' AND j.due<=? ORDER BY j.due,j.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not job:
            return "idle"
        d = json.loads(job["details"])
        channel = d["channel"]
        reason = gate(db, d, job["endpoint"], now)
        when = None
        sender = None
        if not reason:
            earlier = db.execute(
                "SELECT step,completed FROM send_job WHERE decision_id=? AND step=?",
                (job["decision_id"], job["step"] - 1),
            ).fetchone()
            if earlier:
                if not earlier["completed"]:
                    reason = "prior_step_pending"
                elif now - earlier["completed"] < 3 * DAY:
                    reason, when = "cadence", earlier["completed"] + 3 * DAY
        if not reason:
            recent = db.execute(
                """SELECT j.completed,d.property_id,j.decision_id FROM send_job j JOIN decision d ON j.decision_id=d.id
                 WHERE (d.party=? OR (d.channel=? AND d.endpoint=?)) AND j.status='simulated' AND j.completed>?""",
                (d["party"], channel, job["endpoint"], now - 45 * DAY),
            ).fetchall()
            if any(
                r["decision_id"] != job["decision_id"]
                and r["property_id"] == d["property_id"]
                for r in recent
            ):
                reason = "cooldown"
            elif (
                d["role"] == "buyer"
                and len([r for r in recent if r["completed"] > now - 14 * DAY]) >= 2
            ):
                reason = "buyer_cadence"
            elif any(r["completed"] > now - DAY for r in recent):
                reason = "daily_cadence"
        if not reason:
            if channel == "sms":
                sender, domain, cap = (
                    "number/" + params["telnyx"]["number"][-4:],
                    "",
                    policy.DISPATCH["sms"],
                )
            else:
                box = next(
                    (b for b in params["mailboxes"] if b["id"] == d.get("mailbox")),
                    None,
                )
                if not box or box["operator_hold"] is not False or box["id"] == PRIMARY:
                    reason = "sender_hold"
                else:
                    sender, domain, cap = (
                        box["id"],
                        box["address"].split("@")[1].lower(),
                        policy.ceiling(box["address"].split("@")[1].lower()),
                    )
            if not reason:
                reason, when = reserve(db, job, d, now, sender, domain, cap)
        if when is not None and when < d["expires"]:
            db.execute(
                "UPDATE send_job SET due=?,reason=? WHERE id=?",
                (when, reason, job["id"]),
            )
            return "deferred"
        status = "simulated" if reason == "simulated" else "held"
        db.execute(
            "UPDATE send_job SET status=?,reason=?,sender=?,completed=? WHERE id=?",
            (status, reason, sender, now if status == "simulated" else None, job["id"]),
        )
        if status == "held":
            db.execute(
                "UPDATE send_job SET status='held',reason='previous_hold' WHERE decision_id=? AND status='queued'",
                (job["decision_id"],),
            )
        return status
