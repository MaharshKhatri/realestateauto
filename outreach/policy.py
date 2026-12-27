"""Operating limits. Processing fixtures have a separate capacity target."""

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .budget import ET, LOOKUP, SMS_PART

DISPATCH = {"email": 1000, "sms": 50}
SUPPLY = {"email": 600, "sms": 100}
DEPTH = {"email": 6000, "sms": 500}
GMAIL = 150
CUSTOM = 125
DOMAIN = 250
DOMAIN_GAP = 60
RUNWAY_DAYS = 21
WORKERS = {"email": 10, "sms": 1}
JITTER = {"email": (45, 180), "sms": (8, 25)}
RECIPIENT_GAP = 10
CANARY = 50


def seed():
    value = int(os.getenv("OUTREACH_EMAIL_SEED", "60"))
    if not 1 <= value <= CUSTOM:
        raise ValueError("invalid seed")
    return value


def ceiling(domain):
    return GMAIL if domain == "gmail.com" else CUSTOM


def domain_limit(domain):
    return 4 * GMAIL if domain == "gmail.com" else DOMAIN


def warm(day, domain, initial=None):
    if day < 1:
        return 0
    cap = ceiling(domain)
    return cap if day >= 5 else min(cap, (initial or seed()) + 25 * (day - 1))


def local_day(now):
    return datetime.fromtimestamp(now, ET).date()


def ordinal(start, now):
    a, b = local_day(start), local_day(now)
    if a > b:
        return 0
    weeks, tail = divmod((b - a).days + 1, 7)
    return weeks * 5 + sum((a.weekday() + i) % 7 < 5 for i in range(tail))


def window(now, zone, *, tomorrow=False):
    local = datetime.fromtimestamp(now, ZoneInfo(zone))
    if tomorrow or local.hour >= 21:
        local = (local + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
    if local.hour < 8:
        local = local.replace(hour=8, minute=0, second=0, microsecond=0)
    while local.weekday() >= 5:
        local = (local + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
    return int(local.timestamp())


def runway(balance):
    required = RUNWAY_DAYS * DISPATCH["sms"] * (LOOKUP + SMS_PART)
    known = type(balance) is int and balance >= 0
    return {
        "required_micro_usd": required,
        "available_micro_usd": balance if known else None,
        "shortfall_micro_usd": max(0, required - balance) if known else None,
        "reason": "balance_unknown"
        if not known
        else "runway_shortfall"
        if balance < required
        else "funded",
        "pass": known and balance >= required,
    }


def depth(channel, count):
    days = count / DISPATCH[channel]
    return {
        "scheduled": count,
        "days_at_target": days,
        "floor": DEPTH[channel],
        "band": "page"
        if days <= 1
        else "critical"
        if days <= 3
        else "warn"
        if days <= 5
        else "below_floor"
        if count < DEPTH[channel]
        else "ok",
    }
