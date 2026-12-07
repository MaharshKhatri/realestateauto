"""Discovery, domain limits and authenticated-domain preflight for national cold mail."""
from __future__ import annotations

import base64
import binascii
import os
import re
from datetime import timedelta
from functools import lru_cache

from engine import desk_state


def slots(env):
    return sorted({int(m[1]) for key in env if (m := re.fullmatch(r"POOL_SMTP_([1-9]\d*)_USER", key))})


def warmup(day, account_id):
    maximum = max(1, min(35, int(os.getenv(account_id.upper() + "_DAILY_CAP", os.getenv("WORKSPACE_DAILY_CAP", "35")))))
    return min(maximum, 10 if day <= 3 else 20 if day <= 7 else 30 if day <= 14 else maximum)


def trips(bounces, sends):
    return bounces >= 3 or (sends >= 50 and bounces / sends > .04)


def domain_counts(rows, now):
    from collections import Counter
    from engine.auto_negotiator import _na

    day = now - timedelta(days=1)
    hour = now - timedelta(hours=1)
    sources, recipients = Counter(), Counter()
    na = _na()
    for row in rows:
        if row.get("status") not in ("sent", "sending", "ambiguous") or row.get("kind") == "reply":
            continue
        at = na.parse_iso(row.get("timestamp") or row.get("ts"))
        if not at or at <= day:
            continue
        sources[str(row.get("sender_domain") or "").lower()] += 1
        if at > hour:
            recipients[str(row.get("to") or "").rpartition("@")[2].lower()] += 1
    return sources, recipients


def sender_room(sender, counts):
    return counts.get(sender.rpartition("@")[2].lower(), 0) < int(os.getenv("MAIL_DOMAIN_DAILY_CAP", "150"))


def recipient_room(recipient, counts):
    from engine.auto_negotiator import _na
    domain = str(recipient or "").rpartition("@")[2].lower()
    return domain in _na().FREE_MAIL or counts.get(domain, 0) < min(3, int(os.getenv("RECIPIENT_DOMAIN_HOURLY_CAP", "3")))


def domain_room(sender, recipient, rows, now):
    sources, recipients = domain_counts(rows, now)
    return sender_room(sender, sources) and recipient_room(recipient, recipients)


def valid_dkim(records):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

    if len(records) != 1:
        return False
    tags = dict(pair.strip().split("=", 1) for pair in records[0].split(";") if "=" in pair)
    try:
        data = base64.b64decode("".join(tags["p"].split()), validate=True)
        if tags.get("k", "rsa").lower() == "ed25519":
            return len(data) == 32
        key = serialization.load_der_public_key(data)
        return tags.get("k", "rsa").lower() == "rsa" and isinstance(key, RSAPublicKey) and key.key_size >= 1024
    except (KeyError, ValueError, binascii.Error):
        return False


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
    authorized = authorized and not any(term.lower() in ("all", "+all") for term in spf[0].split())
    policy = len(dmarc) == 1 and bool(re.search(r"(?:^|;)\s*p=(?:none|quarantine|reject)(?:;|\s|$)", dmarc[0], re.I))
    signed = any(valid_dkim(lookup(sel.strip() + "._domainkey." + domain)) for sel in selectors if sel.strip())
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
