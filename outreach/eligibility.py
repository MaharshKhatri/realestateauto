"""Recipient checks. The host remains the final transport authority."""

import os
import re

from engine import sms_copy

from . import policy, telnyx
from .legacy import point
from .migration import locked
from .promotion import audit
from .store import blocked


class SegmentError(ValueError):
    pass


class Deferred(ValueError):
    def __init__(self, reason, due):
        super().__init__(reason)
        self.due = due


def measure(body):
    units = sms_copy.gsm_length(body)
    gsm = units is not None
    return {
        "characters": len(body),
        "units": units if gsm else len(body.encode("utf-16-le")) // 2,
        "encoding": "GSM7" if gsm else "UTF16",
        "segments": sms_copy.segments(body),
    }


def log_segments(engine, key, body, now):
    m = measure(body)
    ok = bool(body.strip() and m["characters"] <= 160 and m["segments"] == 1)
    with locked(engine) as c:
        c.exec_driver_sql(
            "INSERT OR IGNORE INTO outreach_segment VALUES(?,?,?,?,?,?,?)",
            (
                key,
                m["characters"],
                m["units"],
                m["encoding"],
                m["segments"],
                int(ok),
                now,
            ),
        )
        if not ok:
            audit(c, now, "segment_budget_rejected", key, **m)
    if not ok:
        raise SegmentError("SMS exceeds 160 characters or one segment")
    return m


def resolve_mx(domain):
    import dns.resolver

    try:
        return any(
            str(record.exchange).strip(".")
            for record in dns.resolver.resolve(domain, "MX", lifetime=4)
        )
    except dns.exception.DNSException:
        return False


def content(channel, endpoint, body, street, *, first=True, mx=None):
    identity = (
        os.environ.get("OUTREACH_IDENTITY", "Khatri Acquisitions").strip().casefold()
    )
    normalized = " ".join(body.casefold().split())
    if not street or " ".join(street.casefold().split()) not in normalized:
        raise ValueError("property-specific content missing")
    clause = (
        re.split(r"[,;:.!?\n]", body, 1)[0].casefold()
        if channel == "sms"
        else normalized
    )
    if not identity or identity not in clause:
        raise ValueError("sender identity missing")
    if channel == "sms":
        telnyx.e164(endpoint)
        if first and "Reply STOP to opt out" not in body:
            raise ValueError("first touch notice missing")
        if len(body) > 160 or measure(body)["segments"] != 1:
            raise SegmentError("SMS exceeds 160 characters or one segment")
    elif channel == "email":
        user, domain = point("email", endpoint).split("@")
        if (
            len(user) > 64
            or len(endpoint) > 254
            or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+", user)
            or user.startswith(".")
            or user.endswith(".")
            or ".." in user
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in domain.split(".")
            )
        ):
            raise ValueError("email syntax")
        if not (mx or resolve_mx)(domain):
            raise ValueError("MX unresolved")
    else:
        raise ValueError("invalid channel")


def check_recipient(db, d, street, now, *, mx=None):
    channel = d["channel"]
    endpoint = point(channel, d["endpoint"])
    if blocked(
        db,
        channel,
        endpoint,
        d.get("party"),
        d.get("organization"),
        d.get("transaction"),
        now,
    ):
        raise ValueError("decision held")
    due = policy.window(now, d["zone"])
    if due > now:
        raise Deferred("quiet", due)
    content(channel, endpoint, d["body"], street, mx=mx)


def record_check(engine, key, phase, now, check):
    try:
        check()
    except Exception as exc:
        with locked(engine) as con:
            audit(
                con,
                now,
                "eligibility_" + phase,
                key,
                passed=False,
                error=type(exc).__name__,
            )
        raise
    with locked(engine) as con:
        audit(con, now, "eligibility_" + phase, key, passed=True)
