"""Discovery, domain limits and authenticated-domain preflight for national cold mail."""
from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import lru_cache
import time

from engine import desk_state


def slots(env):
    return sorted({int(m[1]) for key in env if (m := re.fullmatch(r"POOL_SMTP_([1-9]\d*)_USER", key))})


def warmup(day, account_id):
    maximum = max(1, min(35, int(os.getenv(account_id.upper() + "_DAILY_CAP", os.getenv("WORKSPACE_DAILY_CAP", "35")))))
    return min(maximum, 10 if day <= 3 else 20 if day <= 7 else 30 if day <= 14 else maximum)


def trips(bounces, sends):
    return bounces >= 3 or (sends >= 50 and bounces / sends > .04)


def domain_room(sender, recipient, rows, now):
    source = sender.rpartition("@")[2].lower()
    dest = recipient.rpartition("@")[2].lower()
    day = now - timedelta(days=1)
    hour = now - timedelta(hours=1)
    from engine.auto_negotiator import _na
    na = _na()
    from_count = to_count = 0
    for row in rows:
        if row.get("status") not in ("sent", "sending", "ambiguous") or row.get("kind") == "reply":
            continue
        at = na.parse_iso(row.get("timestamp") or row.get("ts"))
        if not at or at < day:
            continue
        if row.get("sender_domain") == source:
            from_count += 1
        if at >= hour and str(row.get("to") or "").rpartition("@")[2].lower() == dest:
            to_count += 1
    return (from_count < int(os.getenv("MAIL_DOMAIN_DAILY_CAP", "150")) and
            (dest in na.FREE_MAIL or to_count < int(os.getenv("RECIPIENT_DOMAIN_HOURLY_CAP", "3"))))


def dns_auth(domain, *, lookup=None, selectors=None):
    if lookup is None:
        import dns.resolver
        def lookup(name):
            try:
                return [b"".join(r.strings).decode() for r in dns.resolver.resolve(name, "TXT", lifetime=4)]
            except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
                return []
    selectors = selectors or os.getenv("MAIL_DKIM_SELECTORS", "google").split(",")
    spf = [s for s in lookup(domain) if s.lower().startswith("v=spf1 ")]
    dmarc = [s for s in lookup("_dmarc." + domain) if re.match(r"^v=DMARC1\s*;", s, re.I)]
    # Google Workspace sends from this domain. Look up the key on the same d= domain;
    # a published record alone cannot attest that a particular received message passed.
    authorized = len(spf) == 1 and bool(re.search(r"(?:^|\s)include:_spf\.google\.com(?:\s|$)", spf[0], re.I))
    policy = len(dmarc) == 1 and bool(re.search(r"(?:^|;)\s*p=(?:none|quarantine|reject)(?:;|\s|$)", dmarc[0], re.I))
    signed = any(re.search(r"(?:^|;)\s*p=[A-Za-z0-9+/=]{40,}", txt, re.I)
                 for sel in selectors if sel.strip() for txt in lookup(sel.strip() + "._domainkey." + domain))
    return authorized and policy and signed


@lru_cache(maxsize=256)
def _auth(domain, interval):
    try:
        return dns_auth(domain)
    except Exception:
        return False


def ready(account, st, now):
    domain = account.user.rpartition("@")[2].lower()
    if domain in {"gmail.com", "googlemail.com"}:
        return True
    if _auth(domain, int(now.timestamp()) // 3600):
        return True
    from engine import desk_alerts
    desk_alerts.emit("API_OR_AUTH_EXHAUSTED", domain, "Check the sending domain's Google Workspace SPF, DKIM and DMARC records.")
    return False
