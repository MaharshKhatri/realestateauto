"""v8.2.19: zero-incremental-cost contact evidence, one deterministic verdict per address.

This module never probes a mailbox, never opens a connection, never sends a verification message and never spends a credit. It only
classifies the evidence the desk already holds, so a caller can tell these apart:

* invalid syntax -- the address cannot be parsed at all;
* invalid domain -- the domain cannot receive mail as written (reserved TLD, bad label, IP literal);
* published business contact -- the address is published by a source that is tied to the address's own domain;
* corroborated professional identity -- two independent sources state the same person at that domain;
* historical successful correspondence -- the desk has a real sent/reply history with the address;
* valid existing verification evidence -- a provider's SAFE_TO_EMAIL verdict that is still inside its window;
* unknown deliverability -- everything else, including a domain that merely has an MX record;
* suppressed contacts -- the address is on a suppression list (always first).

A valid MX record proves only that the DOMAIN accepts mail. It says nothing about one mailbox, so this module never turns MX presence
into a deliverability claim. `mailbox_deliverability` stays "unknown" unless the desk actually observed past delivery, and even then it
is "past_delivery_observed", never "verified".

Nothing here marks a record eligible: eligibility stays with the sender's own gates (national_autopilot.refusal and the pre-send gate).
The classification is advisory evidence for review, staging and reporting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

INVALID_SYNTAX = "INVALID_SYNTAX"
INVALID_DOMAIN = "INVALID_DOMAIN"
PUBLISHED_BUSINESS_CONTACT = "PUBLISHED_BUSINESS_CONTACT"
CORROBORATED_PROFESSIONAL_IDENTITY = "CORROBORATED_PROFESSIONAL_IDENTITY"
HISTORICAL_SUCCESSFUL_CORRESPONDENCE = "HISTORICAL_SUCCESSFUL_CORRESPONDENCE"
VALID_EXISTING_VERIFICATION = "VALID_EXISTING_VERIFICATION"
UNKNOWN_DELIVERABILITY = "UNKNOWN_DELIVERABILITY"
SUPPRESSED = "SUPPRESSED"

CATEGORIES = (SUPPRESSED, INVALID_SYNTAX, INVALID_DOMAIN, HISTORICAL_SUCCESSFUL_CORRESPONDENCE, VALID_EXISTING_VERIFICATION,
              PUBLISHED_BUSINESS_CONTACT, CORROBORATED_PROFESSIONAL_IDENTITY, UNKNOWN_DELIVERABILITY)

SAFE_TO_EMAIL = "SAFE_TO_EMAIL"
# TLDs that can never be a real public mail domain (RFC 2606 / RFC 6761 reserved names).
_RESERVED_TLDS = {"invalid", "test", "example", "localhost", "local", "internal", "home", "lan"}
_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_LOCAL = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}$")
_SENTENCE = re.compile(r"[^a-z0-9]+")

DEFAULT_VERIFICATION_MAX_AGE_DAYS = 180.0
DEFAULT_SOURCE_MAX_AGE_DAYS = 730.0


def normalize_email(raw: Any) -> str:
    """Lower-case, trimmed address (the only normalisation this module applies)."""
    return str(raw or "").strip().lower()


def domain_of(email: str) -> str:
    """The domain part of an already-normalised address ("" when there is no single @)."""
    e = normalize_email(email)
    return e.rsplit("@", 1)[1] if e.count("@") == 1 else ""


def syntax_problem(email: Any) -> str | None:
    """A fixed reason when the address cannot be parsed as local@domain, else None. Never a deliverability claim."""
    e = normalize_email(email)
    if not e:
        return "no address"
    if e.count("@") != 1:
        return "not one local@domain address"
    local, domain = e.split("@", 1)
    if not local or not domain:
        return "empty local part or domain"
    if len(e) > 254 or len(local) > 64:
        return "address is longer than the RFC limit"
    if not _LOCAL.match(local):
        return "the local part has characters an address cannot carry"
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return "the local part has an empty dot-separated run"
    return None


def domain_problem(domain: Any) -> str | None:
    """A fixed reason when the domain cannot be a real public mail domain, else None. Deliberately structural only."""
    d = normalize_email(domain).rstrip(".")
    if not d:
        return "no domain"
    if len(d) > 253:
        return "domain is longer than the RFC limit"
    labels = d.split(".")
    if len(labels) < 2:
        return "a mail domain needs at least one dot"
    for label in labels:
        if not _LABEL.match(label):
            return "a domain label is empty, too long or has a character a host name cannot carry"
    tld = labels[-1]
    if tld.isdigit():
        return "the last label is numeric (an address, not a mail domain)"
    if len(tld) < 2:
        return "the top-level domain is shorter than two letters"
    if tld in _RESERVED_TLDS:
        return "the domain uses a reserved name that cannot receive public mail"
    return None


@dataclass(frozen=True)
class EvidenceSource:
    """One thing the desk already holds about an address. No source is fetched or verified by this module."""
    kind: str                                  # listing / brokerage_site / directory / sent_mail / crm / other
    url: str = ""
    name: str = ""                             # the person or company the source states
    email: str = ""                            # the address the source itself publishes (may be the target)
    observed_at: datetime | None = None
    published_contact: bool = False            # the source publishes this as a business contact channel


@dataclass(frozen=True)
class VerificationEvidence:
    """A provider verdict already on record (engine/email_verifier.py); nothing is called here."""
    verdict: str = ""
    provider: str = ""
    checked_at: datetime | None = None
    raw: str = ""                              # the provider's own status word when one is on record
    mx_present: bool | None = None             # domain-level DNS evidence only: never a mailbox verdict


@dataclass(frozen=True)
class Correspondence:
    """A real exchange the desk already had: the strongest delivery evidence there is, and still not a mailbox verification."""
    last_success_at: datetime | None = None
    messages: int = 0
    mailbox: str = ""


@dataclass(frozen=True)
class Assessment:
    email: str
    category: str
    reasons: tuple[str, ...] = ()
    mailbox_deliverability: str = "unknown"
    domain_route: str = "unknown"              # mx_present / mx_absent / unknown -- a DOMAIN fact only
    evidence_count: int = 0
    freshest_evidence_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"email": self.email, "category": self.category, "reasons": list(self.reasons),
                "mailbox_deliverability": self.mailbox_deliverability, "domain_route": self.domain_route,
                "evidence_count": self.evidence_count,
                "freshest_evidence_at": self.freshest_evidence_at.isoformat() if self.freshest_evidence_at else None}


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _host(url: str) -> str:
    m = re.match(r"^[a-z][a-z0-9+.-]*://([^/?#]+)", str(url or "").strip().lower())
    host = (m.group(1) if m else "").split("@")[-1].split(":")[0].rstrip(".")
    return host


def _same_site(host: str, domain: str) -> bool:
    """A source belongs to the address's own domain when its host is that domain or a subdomain of it."""
    return bool(host and domain and (host == domain or host.endswith("." + domain)))


def _name_key(text: Any) -> str:
    return _SENTENCE.sub("", str(text or "").lower())


def _fresh(sources: Iterable[EvidenceSource], now: datetime, max_age_days: float) -> tuple[list[EvidenceSource], list[str]]:
    """Sources inside the age window, plus one fixed reason per source that is too old to count."""
    kept: list[EvidenceSource] = []
    stale: list[str] = []
    limit = timedelta(days=max_age_days) if max_age_days and max_age_days > 0 else None
    for s in sources:
        seen = _aware(s.observed_at)
        if limit is not None and seen is not None and now - seen > limit:
            stale.append(f"a {s.kind} source is older than {int(max_age_days)} days and does not count")
            continue
        kept.append(s)
    return kept, stale


def classify(email: Any, *, sources: Iterable[EvidenceSource] = (), verification: VerificationEvidence | None = None,
             correspondence: Correspondence | None = None, suppressed: bool = False, suppression_reason: str = "",
             now: datetime | None = None, verification_max_age_days: float = DEFAULT_VERIFICATION_MAX_AGE_DAYS,
             source_max_age_days: float = DEFAULT_SOURCE_MAX_AGE_DAYS) -> Assessment:
    """One deterministic category from the evidence supplied. No I/O, no clock reads when `now` is given."""
    when = _aware(now) or datetime.now(timezone.utc)
    addr = normalize_email(email)
    sources = list(sources or [])
    reasons: list[str] = []
    evidence_count = sum(1 for s in sources) + (1 if verification and verification.verdict else 0) + \
        (1 if correspondence and (correspondence.messages or correspondence.last_success_at) else 0)
    times = [t for t in (_aware(s.observed_at) for s in sources) if t is not None]
    if verification and verification.checked_at:
        times.append(_aware(verification.checked_at))
    if correspondence and correspondence.last_success_at:
        times.append(_aware(correspondence.last_success_at))
    freshest = max(times) if times else None
    route = "unknown"
    if verification and verification.mx_present is not None:
        route = "mx_present" if verification.mx_present else "mx_absent"

    def done(category: str, *, deliverability: str = "unknown") -> Assessment:
        return Assessment(addr, category, tuple(reasons), deliverability, route, evidence_count, freshest)

    if suppressed:
        reasons.append(suppression_reason or "the address is on a suppression list")
        return done(SUPPRESSED)

    problem = syntax_problem(addr)
    if problem:
        reasons.append(problem)
        return done(INVALID_SYNTAX)
    domain = domain_of(addr)
    problem = domain_problem(domain)
    if problem:
        reasons.append(problem)
        return done(INVALID_DOMAIN)

    kept, stale = _fresh(sources, when, source_max_age_days)
    reasons.extend(stale)

    if correspondence and (correspondence.messages or correspondence.last_success_at):
        if correspondence.messages:
            reasons.append(f"{int(correspondence.messages)} message(s) already exchanged with this address")
        else:
            reasons.append("a past exchange with this address is on record")
        reasons.append("past delivery is observed evidence, not a current mailbox verification")
        return done(HISTORICAL_SUCCESSFUL_CORRESPONDENCE, deliverability="past_delivery_observed")

    if verification and str(verification.verdict or "").strip().upper() == SAFE_TO_EMAIL:
        checked = _aware(verification.checked_at)
        limit = timedelta(days=verification_max_age_days) if verification_max_age_days and verification_max_age_days > 0 else None
        if checked is None:
            reasons.append("a safe-to-email verdict has no checked date, so its age cannot be established")
        elif limit is not None and when - checked > limit:
            reasons.append(f"the safe-to-email verdict is older than {int(verification_max_age_days)} days")
        else:
            reasons.append(f"an existing provider verdict is {SAFE_TO_EMAIL}"
                           + (f" from {verification.provider}" if verification.provider else ""))
            return done(VALID_EXISTING_VERIFICATION)
    elif verification and verification.verdict:
        reasons.append(f"the provider verdict {str(verification.verdict)[:40]} is not a safe-to-email verdict")

    # A single published source counts only when it is the address's own site: a third-party page that merely lists the address
    # cannot establish that the business publishes it as a contact channel (that needs corroboration below).
    published = [s for s in kept if s.published_contact and _same_site(_host(s.url), domain)]
    if published:
        src = published[0]
        reasons.append(f"a {src.kind} source tied to {domain} publishes this as a business contact")
        return done(PUBLISHED_BUSINESS_CONTACT)

    identities: dict[str, list[EvidenceSource]] = {}
    for s in kept:
        key = _name_key(s.name)
        if key and (_same_site(_host(s.url), domain) or _same_site(domain_of(s.email), domain)):
            identities.setdefault(key, []).append(s)
    for key, group in sorted(identities.items()):
        origins = {(_host(s.url) or domain_of(s.email)) for s in group}
        if len(group) >= 2 and len(origins) >= 2:
            reasons.append(f"{len(group)} independent sources state the same identity at {domain}")
            return done(CORROBORATED_PROFESSIONAL_IDENTITY)

    if route == "mx_present":
        reasons.append("the domain has an MX record; that proves the domain accepts mail, never that this mailbox exists")
    elif route == "mx_absent":
        reasons.append("no MX record was seen for the domain; that is domain evidence, not proof about this mailbox")
    if not reasons:
        reasons.append("no evidence beyond the address itself")
    return done(UNKNOWN_DELIVERABILITY)
