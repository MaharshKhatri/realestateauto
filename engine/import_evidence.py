"""v8.2.19: import evidence that a CSV was imported today says nothing about when the listing was observed.

`free_lead_sourcing.build_deal_item` stamps `freshness_checked` with the current time, which is right for a lead sourced right now and
wrong for research that was observed days earlier. This module decides, from the evidence a research record actually carries, what the
queue may believe:

* ``source_observed_at`` -- when the listing itself was observed. The only field that can establish freshness.
* ``source_updated_at`` -- when the source last changed the listing. If it is later than the observation, the observation is stale.
* ``imported_at`` -- set by this code to the real import time; a value in the CSV is never trusted as the import time.
* ``source_url`` / ``source_type`` -- where the record came from. A malformed URL, or two different URLs claimed for one record, is an
  incorrect source mapping and cannot be resolved here.
* ``verification_method`` / ``verification_status`` -- carried through verbatim. This module never upgrades them and never derives a
  verification from the presence of a field.

Missing, stale, conflicting or future-dated observation keeps the record held. Nothing here fetches, verifies or prices anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

DEFAULT_MAX_AGE_HOURS = 72.0          # engine/national_autopilot.FRESHNESS_MAX_AGE_HOURS
FUTURE_TOLERANCE = timedelta(minutes=5)   # clock skew only; a real future date is not evidence
CONFLICT_TOLERANCE = timedelta(hours=1)   # a source update this much after the observation invalidates it
PRESERVED_KEYS = ("source_observed_at", "source_updated_at", "imported_at", "source_url", "source_type",
                  "verification_method", "verification_status")
SOURCE_ALIASES = ("source_url", "listing_url")


def _parse(value: Any) -> datetime | None:
    """An ISO date/datetime, naive treated as UTC. Anything else is not guessed at."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _url_problem(url: str) -> str:
    if not url:
        return ""
    try:
        p = urlparse(url)
    except ValueError:
        return "the source mapping is not a URL"
    if p.scheme not in ("http", "https") or not p.netloc or "." not in p.netloc:
        return "the source mapping is not an http(s) URL with a host"
    return ""


@dataclass(frozen=True)
class Evidence:
    """What one research record establishes about its listing, plus the reason it cannot be treated as fresh ("" = fresh)."""
    source_observed_at: str = ""
    source_updated_at: str = ""
    imported_at: str = ""
    source_url: str = ""
    source_type: str = ""
    verification_method: str = ""
    verification_status: str = ""
    hold_reason: str = ""

    @property
    def fresh(self) -> bool:
        return not self.hold_reason

    def as_item_fields(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for key in PRESERVED_KEYS:
            value = getattr(self, key)
            if value:
                out[key] = value
        return out


def assess(spec: dict[str, Any], *, now: datetime, max_age_hours: float = DEFAULT_MAX_AGE_HOURS) -> Evidence:
    """The evidence one research record carries. Held unless a source observation exists, is parseable, is in the past and is recent."""
    spec = spec or {}
    imported = now.astimezone(timezone.utc).isoformat()
    observed_raw = _clean(spec.get("source_observed_at"))
    updated_raw = _clean(spec.get("source_updated_at"))
    observed, updated = _parse(observed_raw), _parse(updated_raw)
    urls = []
    for key in SOURCE_ALIASES:                      # one record naming two different listing URLs is an unresolved mapping
        url = _clean(spec.get(key))
        if url:
            urls.append(url.rstrip("/"))
    distinct = sorted(set(urls))
    source_url = distinct[0] if len(distinct) == 1 else ""
    source_type = _clean(spec.get("source_type"))
    method = _clean(spec.get("verification_method"))
    status = _clean(spec.get("verification_status"))
    hold = ""
    if len(distinct) > 1:
        hold = "conflicting source mappings: the record names more than one listing URL"
    elif source_url and (problem := _url_problem(source_url)):
        hold = problem
        source_url = ""
    elif not observed:
        hold = ("the source observation timestamp cannot be read" if observed_raw
                else "no source observation timestamp: freshness cannot be established")
    elif observed > now.astimezone(timezone.utc) + FUTURE_TOLERANCE:
        hold = "the source observation is in the future"
    elif updated and updated > observed + CONFLICT_TOLERANCE:
        hold = "the source was updated after the listing was observed"
    elif max_age_hours > 0 and now.astimezone(timezone.utc) - observed > timedelta(hours=max_age_hours):
        hold = f"the source observation is older than {int(max_age_hours)} hours"
    return Evidence(source_observed_at=observed.astimezone(timezone.utc).isoformat() if observed else observed_raw,
                    source_updated_at=updated.astimezone(timezone.utc).isoformat() if updated else updated_raw,
                    imported_at=imported, source_url=source_url, source_type=source_type,
                    verification_method=method, verification_status=status, hold_reason=hold)
