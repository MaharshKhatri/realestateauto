"""The 15-channel distribution checklist every controlled deal goes through (operator standard, 2026-12-18).

Each deal we control (signed, or accepted and in buyer hunt) gets one row per channel. A row starts NOT_REVIEWED and has to reach an
explicit outcome before the checklist counts as reviewed:

* NOT_APPLICABLE or BLOCKED need a written reason (no account, the platform forbids it, the state is buy-box only ...);
* COMPLETE needs evidence that something really happened on that channel (a live listing or thread URL, or contacts reached);
* a channel that is unavailable is never marked COMPLETE, and an unreviewed channel never counts as reviewed.

Automation is allowed only where the row says the platform permits it (``platform_permission == "automated"``), the account exists, the
marketing is authorized for the deal and the content version is the approved one; every other channel gets a draft and its destination
link for a person to post. Facebook groups, marketplaces and REIA communities are never automated here (their terms and access
controls).

The same buyer is never contacted for the same deal on two channels: ``claim_contact`` records one owner channel per contact identity
(e-mail, phone or company domain) and refuses a second one, and a channel already PUBLISHED is not posted again inside its cadence.

State lives in ``state/distribution/<property id>.json`` (git-ignored, mode 600), written under a lock. No street, name or price is
stored here beyond what the caller passes for the URL / next-action fields; reports print counts and channel ids only.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import desk_state

UTC = timezone.utc


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    automatable: bool              # the desk itself may act here when the row allows it (our own mailboxes / consented texts)
    repost_days: int               # the shortest gap before the same channel may be posted again for the same deal


CHANNELS: tuple[Channel, ...] = (
    Channel("investorlift", "InvestorLift", False, 7),
    Channel("buy_box_cartel", "Buy Box Cartel", False, 7),
    Channel("myhousedeals", "MyHouseDeals", False, 7),
    Channel("fb_local_cash_buyers", "Local Facebook cash-buyer groups", False, 5),
    Channel("fb_regional_rei", "Regional Facebook real estate investor groups", False, 5),
    Channel("regional_wholesaling", "Regional wholesaling communities", False, 5),
    Channel("buyer_crm", "Existing qualified buyer CRM", True, 2),
    Channel("email_campaign", "Eligible email campaigns", True, 2),
    Channel("sms_voice", "Consented SMS and existing Voice conversations", True, 2),
    Channel("jv_partners", "Existing JV and co-wholesale partners", True, 3),
    Channel("pm_acquisitions", "Local property management acquisition teams", False, 7),
    Channel("investor_agents", "Licensed investor-focused agents", False, 7),
    Channel("reia", "Local REIAs", False, 7),
    Channel("comp_cash_buyers", "Recent comparable cash purchasers", False, 7),
    Channel("rental_rehab_operators", "Nearby established rental operators and specialist rehab businesses", False, 7),
)
CHANNEL_IDS = tuple(c.id for c in CHANNELS)
BY_ID = {c.id: c for c in CHANNELS}

STATES = ("NOT_REVIEWED", "ELIGIBLE", "READY", "APPROVAL_REQUIRED", "PUBLISHED", "CONTACTED", "ACTIVE", "BLOCKED", "NOT_APPLICABLE",
          "COMPLETE")
NEEDS_REASON = {"BLOCKED", "NOT_APPLICABLE"}
LIVE = {"PUBLISHED", "CONTACTED", "ACTIVE", "COMPLETE"}
REVIEWED = set(STATES) - {"NOT_REVIEWED"}
# what may follow what; anything may go to BLOCKED / NOT_APPLICABLE (with a reason), and a BLOCKED row may be reviewed again
TRANSITIONS: dict[str, set[str]] = {
    "NOT_REVIEWED": {"ELIGIBLE", "BLOCKED", "NOT_APPLICABLE"},
    "ELIGIBLE": {"READY", "APPROVAL_REQUIRED", "BLOCKED", "NOT_APPLICABLE"},
    "APPROVAL_REQUIRED": {"READY", "BLOCKED", "NOT_APPLICABLE"},
    "READY": {"PUBLISHED", "CONTACTED", "BLOCKED", "NOT_APPLICABLE"},
    "PUBLISHED": {"ACTIVE", "COMPLETE", "BLOCKED"},
    "CONTACTED": {"ACTIVE", "COMPLETE", "BLOCKED"},
    "ACTIVE": {"COMPLETE", "BLOCKED"},
    "BLOCKED": {"ELIGIBLE", "NOT_APPLICABLE"},
    "NOT_APPLICABLE": {"ELIGIBLE"},
    "COMPLETE": {"ACTIVE"},
}
FIELDS = ("property_id", "channel_id", "eligibility", "marketing_authorization", "platform_permission", "account_available",
          "approved_content_version", "owner", "status", "last_action_at", "url", "unique_inquiries", "qualified_buyers", "appointments",
          "written_offers", "next_action", "reason_unavailable")
PERMISSIONS = ("automated", "manual_only", "forbidden", "unknown")


class ChecklistError(ValueError):
    """A change the standard does not allow; the message says why."""


def directory() -> Path:
    return desk_state.directory() / "distribution"


def _path(property_id: str) -> Path:
    safe = re.sub(r"[^a-z0-9|_.-]", "_", property_id.lower())
    return directory() / (hashlib.sha256(safe.encode()).hexdigest()[:16] + ".json")


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC)


def blank_row(property_id: str, channel_id: str) -> dict[str, Any]:
    row: dict[str, Any] = {name: None for name in FIELDS}
    row.update(property_id=property_id, channel_id=channel_id, status="NOT_REVIEWED", unique_inquiries=0, qualified_buyers=0,
               appointments=0, written_offers=0, platform_permission="unknown", owner="operator")
    return row


def new_checklist(property_id: str) -> dict[str, Any]:
    return {"property_id": property_id, "rows": {cid: blank_row(property_id, cid) for cid in CHANNEL_IDS}, "contacts": {}, "history": []}


def load(property_id: str) -> dict[str, Any]:
    doc = desk_state.read(_path(property_id), None)
    if not doc:
        return new_checklist(property_id)
    for cid in CHANNEL_IDS:                                  # a channel added to the standard later appears as NOT_REVIEWED
        doc["rows"].setdefault(cid, blank_row(property_id, cid))
    return doc


def _edit(property_id: str):
    return desk_state.edit(_path(property_id), new_checklist(property_id))


def ensure(property_id: str) -> dict[str, Any]:
    """Create the 15 rows for a controlled deal (idempotent)."""
    with _edit(property_id) as doc:
        for cid in CHANNEL_IDS:
            doc["rows"].setdefault(cid, blank_row(property_id, cid))
        doc.setdefault("contacts", {})
        doc.setdefault("history", [])
        return doc


def check_transition(row: dict[str, Any], status: str, *, reason: str = "", url: str = "", evidence: int = 0) -> None:
    old = row.get("status") or "NOT_REVIEWED"
    if status not in STATES:
        raise ChecklistError(f"unknown status {status}")
    if status == old:
        return
    if status not in TRANSITIONS.get(old, set()):
        raise ChecklistError(f"{row['channel_id']}: {old} -> {status} is not allowed")
    if status in NEEDS_REASON and not (reason or row.get("reason_unavailable")):
        raise ChecklistError(f"{row['channel_id']}: {status} needs a reason")
    if status in {"PUBLISHED", "CONTACTED", "ACTIVE", "COMPLETE"}:
        unavailable = row.get("platform_permission") == "forbidden" or row.get("account_available") is False \
            or row.get("eligibility") is False or row.get("marketing_authorization") is False
        if unavailable:
            raise ChecklistError(f"{row['channel_id']}: an unavailable channel is never {status}")
    if status == "PUBLISHED" and not (url or row.get("url")):
        raise ChecklistError(f"{row['channel_id']}: PUBLISHED needs the live listing or thread URL")
    if status == "COMPLETE" and not (url or row.get("url")) and not (evidence or row.get("qualified_buyers") or row.get("unique_inquiries")):
        raise ChecklistError(f"{row['channel_id']}: COMPLETE needs a live URL or contacts actually reached")
    if status == "READY" and not row.get("approved_content_version"):
        raise ChecklistError(f"{row['channel_id']}: READY needs the approved content version")


def update(property_id: str, channel_id: str, *, status: str | None = None, reason: str = "", url: str = "", evidence: int = 0,
           now: datetime | None = None, **fields: Any) -> dict[str, Any]:
    """Change one row; every rule above is checked first and nothing is written when one fails."""
    if channel_id not in BY_ID:
        raise ChecklistError(f"unknown channel {channel_id}")
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ChecklistError(f"unknown field(s) {sorted(unknown)}")
    if "platform_permission" in fields and fields["platform_permission"] not in PERMISSIONS:
        raise ChecklistError("platform_permission must be one of " + ", ".join(PERMISSIONS))
    when = _now(now)
    with _edit(property_id) as doc:
        row = doc["rows"].setdefault(channel_id, blank_row(property_id, channel_id))
        trial = {**row, **fields}
        if status:
            check_transition(trial, status, reason=reason, url=url, evidence=evidence)
            if status == "PUBLISHED":
                _post_ok(doc, channel_id, when)
            trial["status"] = status
            if status == "ELIGIBLE":
                trial["reason_unavailable"] = None     # reviewed again: an old reason no longer applies
        if reason:
            trial["reason_unavailable"] = reason
        if url:
            trial["url"] = url
        trial["last_action_at"] = when.isoformat()
        if status == "PUBLISHED":
            doc.setdefault("posts", {}).setdefault(channel_id, []).append(when.isoformat())
        row.clear()
        row.update(trial)
        doc.setdefault("history", []).append({"at": when.isoformat(), "channel": channel_id, "status": row["status"]})
        return dict(row)


def _post_ok(doc: dict[str, Any], channel_id: str, when: datetime) -> None:
    posts = (doc.get("posts") or {}).get(channel_id) or []
    gap = timedelta(days=BY_ID[channel_id].repost_days)
    for stamp in posts:
        try:
            last = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if when - last < gap:
            raise ChecklistError(f"{channel_id}: already posted inside {BY_ID[channel_id].repost_days} days")


def record_post(property_id: str, channel_id: str, url: str, *, now: datetime | None = None) -> dict[str, Any]:
    """A repost on a channel that is already live: refused inside the channel's cadence, and never on an unavailable channel."""
    when = _now(now)
    with _edit(property_id) as doc:
        row = doc["rows"].setdefault(channel_id, blank_row(property_id, channel_id))
        if row.get("status") not in LIVE - {"COMPLETE"}:
            raise ChecklistError(f"{channel_id}: a repost needs a live row (status is {row.get('status')})")
        if not url:
            raise ChecklistError(f"{channel_id}: a repost needs its URL")
        _post_ok(doc, channel_id, when)
        doc.setdefault("posts", {}).setdefault(channel_id, []).append(when.isoformat())
        row.update(url=url, last_action_at=when.isoformat())
        doc.setdefault("history", []).append({"at": when.isoformat(), "channel": channel_id, "status": "REPOST"})
        return dict(row)


def can_automate(row: dict[str, Any], content_version: str) -> str:
    """'' when the desk may act on this channel by itself, else the reason a person has to (a draft and the destination link)."""
    if not BY_ID[row["channel_id"]].automatable:
        return "not a channel the desk sends on: prepare a draft and the destination link"
    if row.get("platform_permission") != "automated":
        return "the platform does not permit automated posting"
    if row.get("account_available") is not True:
        return "no account available"
    if row.get("eligibility") is not True or row.get("marketing_authorization") is not True:
        return "the deal is not eligible or not authorized for marketing here"
    if not content_version or row.get("approved_content_version") != content_version:
        return "the content is not the approved version"
    if row.get("status") not in {"READY", "PUBLISHED", "CONTACTED", "ACTIVE"}:
        return f"status is {row.get('status')}"
    return ""


def contact_identity(contact: str) -> str:
    """One identity per buyer: a lower-cased e-mail without Gmail dots / +tags, a phone's last 10 digits, else the company domain."""
    value = str(contact or "").strip().lower()
    if "@" in value:
        local, _, domain = value.partition("@")
        local = local.split("+", 1)[0]
        if domain in {"gmail.com", "googlemail.com"}:
            return "email:" + local.replace(".", "") + "@gmail.com"
        return "email:" + local + "@" + domain
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 10:
        return "phone:" + digits[-10:]
    return "name:" + re.sub(r"[^a-z0-9]+", " ", value).strip()


FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com", "me.com", "live.com",
             "msn.com", "comcast.net", "att.net"}


# brokerages whose agents are independent people: one agent there never speaks for another
SHARED_BROKERAGE = {"kw.com", "kwrealty.com", "kellerwilliams.com", "remax.net", "remax.com", "exprealty.com", "compass.com",
                    "cbrealty.com", "coldwellbanker.com", "century21.com", "bhhs.com", "howardhanna.com", "redfin.com", "realbroker.com"}
PERSON_CHANNELS = {"investor_agents"}      # licensed agents are reached one by one, never as a company


def company_key(contact: str, channel_id: str = "") -> str:
    """The company behind a business e-mail (its domain); '' for free webmail, phones, shared brokerages and agent channels."""
    value = str(contact or "").strip().lower()
    if "@" not in value or channel_id in PERSON_CHANNELS:
        return ""
    domain = value.rsplit("@", 1)[1]
    return "" if domain in FREE_MAIL or domain in SHARED_BROKERAGE else "company:" + domain


def claim_contact(property_id: str, channel_id: str, contact: str, *, now: datetime | None = None) -> str:
    """Record that ``channel_id`` contacts this person about this deal. Returns '' when it may, else the channel that already owns them
    (the same person, or another person at the same company, already reached for this deal on another channel or mailbox)."""
    ident = contact_identity(contact)
    company = company_key(contact, channel_id)
    with _edit(property_id) as doc:
        owners = doc.setdefault("contacts", {})
        for key in (ident, company):
            if key and owners.get(key) and owners[key]["channel"] != channel_id:
                return owners[key]["channel"]
        if company and owners.get(company) and owners[company].get("identity") != ident:
            return owners[company]["channel"]                # one company, one conversation per deal, even on the same channel
        stamp = _now(now).isoformat()
        owners[ident] = {"channel": channel_id, "at": stamp, "identity": ident}
        if company:
            owners.setdefault(company, {"channel": channel_id, "at": stamp, "identity": ident})
        return ""


def summary(property_id: str) -> dict[str, Any]:
    """Counts only: how many of the 15 are reviewed, live, complete, blocked / not applicable (each with a reason), not reviewed."""
    doc = load(property_id)
    rows = [doc["rows"][cid] for cid in CHANNEL_IDS]
    by: dict[str, int] = {}
    for row in rows:
        by[row["status"]] = by.get(row["status"], 0) + 1
    missing_reason = [r["channel_id"] for r in rows if r["status"] in NEEDS_REASON and not r.get("reason_unavailable")]
    reviewed = sum(1 for r in rows if r["status"] in REVIEWED)
    return {"total": len(CHANNEL_IDS), "reviewed": reviewed, "live": sum(1 for r in rows if r["status"] in LIVE),
            "complete": by.get("COMPLETE", 0), "unavailable": by.get("BLOCKED", 0) + by.get("NOT_APPLICABLE", 0),
            "not_reviewed": [r["channel_id"] for r in rows if r["status"] == "NOT_REVIEWED"], "missing_reason": missing_reason,
            "all_reviewed": reviewed == len(CHANNEL_IDS) and not missing_reason, "by_status": by}


def report_line(property_id: str) -> str:
    s = summary(property_id)
    return (f"distribution: {s['reviewed']}/{s['total']} reviewed, {s['live']} live, {s['complete']} complete, "
            f"{s['unavailable']} unavailable" + (f", not reviewed: {', '.join(s['not_reviewed'])}" if s["not_reviewed"] else ""))


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    p = argparse.ArgumentParser(description="15-channel distribution checklist (counts only)")
    p.add_argument("--property", required=True, help="canonical property id")
    p.add_argument("--init", action="store_true", help="create the 15 rows")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.init:
        ensure(a.property)
    print(json.dumps(summary(a.property)) if a.json else report_line(a.property))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
