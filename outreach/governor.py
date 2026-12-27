"""Transactional admission and health over the managed sender roster."""

from . import policy
from .bridge import insert_event
from .eligibility import Deferred
from .legacy import digest
from .promotion import audit, quality_current


def jitter(key, channel):
    low, high = policy.JITTER[channel]
    return low + int(digest("jitter", key)[:8], 16) % (high - low + 1)


def plan(
    c,
    key,
    channel,
    now,
    zone,
    *,
    recipient="",
    preferred=None,
    excluded=None,
    required=None,
    host_cap=None,
    account_limits=None,
):
    if c.exec_driver_sql(
        "SELECT 1 FROM outreach_dispatch WHERE job_key=?", (key,)
    ).first():
        raise ValueError("duplicate dispatch")
    at = policy.window(now, zone)
    if at > now:
        raise Deferred("quiet", at)
    day = str(policy.local_day(now))
    tomorrow = policy.window(now, zone, tomorrow=True)
    total = c.exec_driver_sql(
        "SELECT COUNT(*) FROM outreach_dispatch WHERE channel=? AND day=?",
        (channel, day),
    ).scalar()
    if total >= policy.DISPATCH[channel]:
        raise Deferred("daily limit", tomorrow)
    if channel == "sms":
        next_at = c.exec_driver_sql(
            "SELECT MAX(next_at) FROM outreach_dispatch WHERE box='sms'"
        ).scalar()
        if next_at and next_at > now:
            raise Deferred("number jitter", next_at)
        return ("sms", "telnyx")
    if not recipient:
        raise ValueError("recipient domain missing")
    recent = c.exec_driver_sql(
        "SELECT MAX(at) FROM outreach_dispatch WHERE recipient_domain=?", (recipient,)
    ).scalar()
    if recent and recent + policy.RECIPIENT_GAP > now:
        raise Deferred("recipient cooldown", recent + policy.RECIPIENT_GAP)
    candidates = []
    earliest = tomorrow
    usage = {
        r[0]: r[1]
        for r in c.exec_driver_sql(
            "SELECT box,COUNT(*) FROM outreach_dispatch WHERE day=? AND channel='email' GROUP BY box",
            (day,),
        )
    }
    domains = {
        r[0]: r[1]
        for r in c.exec_driver_sql(
            "SELECT domain,COUNT(*) FROM outreach_dispatch WHERE day=? AND channel='email' GROUP BY domain",
            (day,),
        )
    }
    for box, domain, seeded, initial, halved in c.exec_driver_sql(
        "SELECT box,domain,seeded,initial,halved FROM outreach_mailbox WHERE enabled=1 AND paused IS NULL ORDER BY box"
    ):
        if box == "primary" or domain == excluded or required and box != required:
            continue
        limit = policy.warm(policy.ordinal(seeded, now), domain, initial) // (
            2 if halved else 1
        )
        if host_cap is not None:
            limit = min(limit, host_cap)
        if account_limits is not None:
            limit = min(limit, account_limits.get(box, 0))
        used = usage.get(box, 0)
        if used >= limit or domains.get(domain, 0) >= policy.domain_limit(domain):
            continue
        last = (
            c.exec_driver_sql(
                "SELECT MAX(at) FROM outreach_dispatch WHERE domain=?", (domain,)
            ).scalar()
            or 0
        )
        after = (
            c.exec_driver_sql(
                "SELECT next_at FROM outreach_dispatch WHERE box=? ORDER BY at DESC LIMIT 1",
                (box,),
            ).scalar()
            or 0
        )
        allowed = max(after, last + policy.DOMAIN_GAP)
        if allowed > now:
            earliest = min(earliest, allowed)
            continue
        candidates.append((used / limit, box != preferred, after, box, domain))
    if not candidates:
        raise Deferred("mailbox or domain capacity", earliest)
    return min(candidates)[-2:]


def reserve(c, key, channel, now, zone, **kwargs):
    box, domain = plan(c, key, channel, now, zone, **kwargs)
    c.exec_driver_sql(
        "INSERT INTO outreach_dispatch VALUES(?,?,?,?,?,?,?,?,?)",
        (
            key,
            channel,
            box,
            domain,
            kwargs.get("recipient", ""),
            str(policy.local_day(now)),
            now,
            now + jitter(key, channel),
            int(channel == "sms"),
        ),
    )
    return box


def active(c, now):
    if not quality_current(c, now):
        raise ValueError("review deadline reached or no promotion evidence")


def pause(c, box, reason, now):
    row = c.exec_driver_sql(
        "SELECT domain FROM outreach_mailbox WHERE box=?", (box,)
    ).first()
    if not row:
        raise ValueError("unknown mailbox")
    c.exec_driver_sql(
        "UPDATE outreach_mailbox SET paused=?,seeded=CASE WHEN ?='bounce' THEN ? ELSE seeded END WHERE box=?",
        (reason, reason, now, box),
    )
    changed = c.exec_driver_sql(
        """UPDATE outreach_feed SET excluded=?,last_reason='redistribute'
       WHERE channel='email' AND status='pending' AND json_extract(payload,'$.mailbox')=?""",
        (row[0], box),
    ).rowcount
    audit(c, now, "mailbox_pause", box, reason=reason, rerouted=changed)
    insert_event(
        c,
        "alert",
        digest(box, reason, now),
        "mailbox_pause",
        {"box": box, "reason": reason},
        now,
    )
    return row[0]


def failover(c, box, key, now):
    """Only an explicit refusal before SMTP DATA can return an existing key to pending."""
    row = c.exec_driver_sql(
        "SELECT state FROM outreach_job WHERE job_key=?", (key,)
    ).first()
    if row and row[0] != "auth_refused":
        raise ValueError("ambiguous provider outcome")
    domain = pause(c, box, "auth", now)
    c.exec_driver_sql(
        "DELETE FROM outreach_dispatch WHERE job_key=? AND box=?", (key, box)
    )
    c.exec_driver_sql(
        "DELETE FROM outreach_job WHERE job_key=? AND state='auth_refused'", (key,)
    )
    c.exec_driver_sql(
        "UPDATE outreach_feed SET excluded=? WHERE job_key=?", (domain, key)
    )
    audit(c, now, "failover", key, box=box, excluded=domain)


def feedback(c, source_id, key, kind, now):
    if kind not in {
        "hard_bounce",
        "soft_bounce",
        "complaint",
        "spam_placement",
        "delivered",
    }:
        raise ValueError("unsupported feedback")
    row = c.exec_driver_sql(
        "SELECT box FROM outreach_dispatch WHERE channel='email' AND job_key=?", (key,)
    ).first()
    if not row:
        raise ValueError("feedback without dispatch")
    box = row[0]
    if not c.exec_driver_sql(
        "INSERT OR IGNORE INTO outreach_feedback VALUES(?,?,?,?,?)",
        (source_id, key, box, kind, now),
    ).rowcount:
        return "duplicate"
    if kind == "spam_placement":
        c.exec_driver_sql("UPDATE outreach_mailbox SET halved=1 WHERE box=?", (box,))
        audit(c, now, "spam_placement", box, event=source_id)
        return "halved"
    counts = c.exec_driver_sql(
        """SELECT count(*),coalesce(sum(bounce),0),coalesce(sum(complaint),0) FROM
      (SELECT d.job_key,max(CASE WHEN f.kind IN ('hard_bounce','soft_bounce') THEN 1 ELSE 0 END) bounce,
       max(CASE WHEN f.kind='complaint' THEN 1 ELSE 0 END) complaint
       FROM (SELECT job_key FROM outreach_dispatch WHERE box=? ORDER BY at DESC LIMIT 100) d
       LEFT JOIN outreach_feedback f ON f.job_key=d.job_key GROUP BY d.job_key)""",
        (box,),
    ).first()
    n, bounces, complaints = counts
    if n and (bounces * 100 >= 4 * n or complaints * 1000 >= 3 * n):
        pause(c, box, "bounce" if bounces * 100 >= 4 * n else "complaint", now)
        return "paused"
    return "recorded"
