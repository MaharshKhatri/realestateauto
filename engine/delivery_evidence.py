"""One evidence model for Gmail, Telnyx SMS and Voice delivery records (v8.3.1).

The desk has three transports with different words for the same outcomes. A Gmail draft is not a send, a queued Telnyx
message is not delivered, an SMTP acceptance is not a provider delivery receipt, and a manual Gmail reply must be
reconciled before an automated reply is dispatched. This module normalises those records into exactly one of SENT,
DRAFT, SCHEDULED, DELIVERED, FAILED or AMBIGUOUS and folds repeated events for the same message without promoting a
weaker claim (a draft never becomes a send by being re-read).

Nothing here sends, mutates a provider or invents delivery evidence. An unknown or contradictory record is AMBIGUOUS,
which callers must treat as "do not dispatch another copy" until a human or a stronger provider event resolves it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

SENT = "SENT"
DRAFT = "DRAFT"
SCHEDULED = "SCHEDULED"
DELIVERED = "DELIVERED"
FAILED = "FAILED"
AMBIGUOUS = "AMBIGUOUS"
STATES = (SENT, DRAFT, SCHEDULED, DELIVERED, FAILED, AMBIGUOUS)
TERMINAL = {DELIVERED, FAILED}
OUTBOUND_CONFIRMED = {SENT, DELIVERED}
NOT_SENT = {DRAFT, SCHEDULED, FAILED, AMBIGUOUS}

_DELIVERED = {"delivered", "delivery_confirmed", "provider_delivered", "received_by_recipient"}
_FAILED = {"failed", "failure", "bounced", "bounce", "rejected", "undeliverable", "error", "carrier_rejected",
           "delivery_failed", "suppressed", "blocked"}
_SENT = {"sent", "accepted", "submitted", "provider_accepted", "smtp_accepted"}
_SCHEDULED = {"scheduled", "queued", "pending", "retry", "deferred", "held", "draft_ready"}
_DRAFT = {"draft", "compose", "composed", "gmail_draft", "unsent"}
_AMBIGUOUS = {"ambiguous", "unknown", "conflict", "unconfirmed", "indeterminate"}


def _text(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _record_status(record: Mapping[str, Any]) -> tuple[str | None, str]:
    """(state, evidence-key) from the first explicit status-like field, else (None, "")."""
    for key in ("delivery_state", "delivery_status", "provider_status", "status", "state", "disposition"):
        raw = _text(record.get(key))
        if not raw:
            continue
        if raw in _DELIVERED:
            return DELIVERED, key
        if raw in _FAILED:
            return FAILED, key
        if raw in _SENT:
            return SENT, key
        if raw in _SCHEDULED:
            return SCHEDULED, key
        if raw in _DRAFT:
            return DRAFT, key
        if raw in _AMBIGUOUS:
            return AMBIGUOUS, key
    return None, ""


def classify(record: Mapping[str, Any] | str | None) -> str:
    """The single state a transport record supports; unknown/inconsistent evidence is AMBIGUOUS."""
    if record is None:
        return AMBIGUOUS
    if isinstance(record, str):
        record = {"status": record}
    if not isinstance(record, Mapping):
        return AMBIGUOUS
    state, _key = _record_status(record)
    if state is not None:
        return state
    # Structural evidence, strongest first. A draft marker wins over a scheduled timestamp: a saved compose with a
    # send-at label is still a draft until the transport accepted it.
    if record.get("is_draft") is True or record.get("draft") is True:
        return DRAFT
    if _text(record.get("provider_message_id")) and (record.get("provider_confirmed") is True
                                                     or _text(record.get("provider")) in {"telnyx", "gmail", "smtp"}):
        return SENT
    if record.get("delivered_at"):
        return DELIVERED
    if record.get("failed_at") or record.get("error") or record.get("error_code"):
        return FAILED
    if record.get("scheduled_at") or record.get("send_at") or record.get("queued_at"):
        return SCHEDULED
    if record.get("sent_at"):
        return SENT                                  # a bare id is not proof of a send: drafts and queued copies also have ids
    return AMBIGUOUS


def _fold(left: str, right: str) -> str:
    """Combine two observations of one message. Contradiction is never resolved in favour of a send."""
    if left == right:
        return left
    pair = {left, right}
    if pair == {DELIVERED, SENT}:
        return DELIVERED
    if pair == {FAILED, SENT} or pair == {FAILED, DELIVERED}:
        return AMBIGUOUS                       # accepted then rejected, or contradictory receipts: a human checks it
    if AMBIGUOUS in pair:
        return AMBIGUOUS
    if FAILED in pair:
        return FAILED                          # failure outranks a mere schedule or draft
    if DELIVERED in pair:
        return DELIVERED
    if SENT in pair:
        return SENT                            # a sent copy outranks a schedule/draft observation
    if SCHEDULED in pair:
        return SCHEDULED
    return DRAFT


def message_key(record: Mapping[str, Any]) -> str:
    """A stable identity across repeated provider events; never a recipient+subject guess."""
    for key in ("provider_message_id", "message_id", "gmail_message_id", "telnyx_message_id", "id", "draft_id"):
        value = str(record.get(key) or "").strip()
        if value:
            return f"{key}:{value}"
    return ""


def reconcile(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """One authoritative state per message id. Records with no identity are returned under a deterministic synthetic key."""
    out: dict[str, dict[str, Any]] = {}
    for i, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        key = message_key(record) or f"anonymous:{i}"
        state = classify(record)
        if key not in out:
            out[key] = {"state": state, "records": [dict(record)]}
        else:
            out[key]["state"] = _fold(out[key]["state"], state)
            out[key]["records"].append(dict(record))
    return out


def answered_state(state: str) -> bool:
    """Only provider-confirmed SENT or DELIVERED evidence answers an inbound message."""
    return state in OUTBOUND_CONFIRMED


PROVIDER_SEND_TIME_FIELDS = ("provider_sent_at", "sent_at", "accepted_at", "provider_accepted_at", "submitted_at")


def provider_sent_time(record: Mapping[str, Any]) -> datetime | None:
    """The time the transport accepted an outbound message, never a local edit or record-creation time.

    A later `updated` timestamp proves only that a row changed. It cannot establish that an outbound followed an inbound,
    because an old send can be edited after a new reply arrives. Delivery time alone is also insufficient: a message
    sent before the inbound can be delivered after it. Undated or ledger-only records therefore have no answer timing.
    """
    if not isinstance(record, Mapping):
        return None
    for key in PROVIDER_SEND_TIME_FIELDS:
        raw = record.get(key)
        if not raw:
            continue
        try:
            when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return None


def _when(record: Mapping[str, Any]) -> datetime | None:
    for key in ("at", "sent_at", "delivered_at", "created_at", "updated", "date"):
        raw = record.get(key)
        if not raw:
            continue
        try:
            when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return None


def manual_before_auto(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Decide whether a manual reply already settles a thread before an automated dispatch.

    `events` carry `source` ("manual" / "gmail_sent" / "auto"), an optional `thread`, a delivery-ish `status`, and `at`.
    -> {"decision": "manual_reconciled" | "duplicate_suppressed" | "dispatch_allowed", "evidence": event|None}.

    A manual SENT/DELIVERED reply closes the thread. An automated SENT/DELIVERED or any AMBIGUOUS evidence for the same
    thread suppresses a second copy (duplicates are worse than a delayed answer). DRAFT and SCHEDULED do not dispatch
    and do not count as sent, but they also do not authorise another automated copy while they exist.
    """
    manual: list[tuple[datetime, Mapping[str, Any]]] = []
    blocking: list[Mapping[str, Any]] = []
    for event in events:
        if not isinstance(event, Mapping):
            continue
        state = classify(event)
        source = _text(event.get("source") or event.get("origin"))
        when = _when(event)
        if state in OUTBOUND_CONFIRMED and source in {"manual", "gmail_sent", "operator", "human"}:
            manual.append((when or datetime.min.replace(tzinfo=timezone.utc), event))
        elif state in OUTBOUND_CONFIRMED or state == AMBIGUOUS:
            blocking.append(event)
        elif state in {DRAFT, SCHEDULED}:
            blocking.append(event)
    if manual:
        latest = max(manual, key=lambda pair: pair[0])[1]
        return {"decision": "manual_reconciled", "evidence": latest}
    if blocking:
        return {"decision": "duplicate_suppressed", "evidence": blocking[0]}
    return {"decision": "dispatch_allowed", "evidence": None}


# -- provider evidence versus the internal ledger ------------------------------------------------------------------------
# The sender's own ledger uses a few names of its own (`CONFIRMED_SENT`, `reserved`, ...). Mapping them explicitly keeps
# the audit deterministic instead of letting an unrecognised internal word look like a provider contradiction.
_LEDGER_STATES = {
    "confirmed_sent": SENT,
    "smtp_sent": SENT,
    "provider_sent": SENT,
    "confirmed_failed": FAILED,
    "send_failed": FAILED,
    "ambiguous_pending": AMBIGUOUS,
    "pending_send": SCHEDULED,
    "reserved": SCHEDULED,
    "sending": SCHEDULED,
    "in_flight": SCHEDULED,
    "queued": SCHEDULED,
    "pending": SCHEDULED,
    "held": SCHEDULED,
}


def ledger_state(record: Mapping[str, Any] | None) -> str:
    """The state an internal ledger row supports, using the same vocabulary as provider evidence.

    A status the ledger uses but this module does not recognise becomes AMBIGUOUS: the audit must not report a
    disagreement as healthy merely because one side's word was not understood.
    """
    if not isinstance(record, Mapping):
        return AMBIGUOUS
    for key in ("delivery_state", "delivery_status", "provider_status", "status", "state", "disposition"):
        raw = _text(record.get(key))
        if raw:
            return _LEDGER_STATES.get(raw) or classify(record)
    return classify(record)


def _audit_pair(key: str, provider: Mapping[str, Any] | None, ledger: Mapping[str, Any] | None,
                *, p_state: str = "", l_state: str = "") -> dict[str, Any] | None:
    """One deterministic discrepancy record for a message key, or None when the two sides agree."""
    p_state = p_state or (classify(provider) if provider is not None else "")
    l_state = l_state or (ledger_state(ledger) if ledger is not None else "")
    item = {"key": key, "provider_state": p_state, "ledger_state": l_state}
    if provider is not None and ledger is None:
        if p_state in OUTBOUND_CONFIRMED or p_state == FAILED:
            return {**item, "kind": "provider_confirmed_ledger_missing",
                    "severity": "warning" if p_state in OUTBOUND_CONFIRMED else "critical"}
        return None
    if provider is None and ledger is not None:
        if l_state in OUTBOUND_CONFIRMED:
            return {**item, "kind": "ledger_sent_provider_missing", "severity": "warning"}
        return None
    if provider is None and ledger is None:
        return None
    if p_state == l_state or (p_state in OUTBOUND_CONFIRMED and l_state in OUTBOUND_CONFIRMED):
        return None
    if p_state in OUTBOUND_CONFIRMED and l_state not in OUTBOUND_CONFIRMED:
        return {**item, "kind": "provider_confirmed_ledger_not_sent",
                "severity": "critical" if l_state == FAILED else "warning"}
    if p_state == FAILED and l_state in OUTBOUND_CONFIRMED:
        return {**item, "kind": "provider_failed_ledger_sent", "severity": "critical"}
    if l_state in OUTBOUND_CONFIRMED and p_state in {DRAFT, SCHEDULED}:
        return {**item, "kind": "provider_not_sent_ledger_sent", "severity": "critical"}
    if l_state in OUTBOUND_CONFIRMED:
        return {**item, "kind": "provider_unconfirmed_ledger_sent", "severity": "warning"}
    if p_state in OUTBOUND_CONFIRMED:
        return {**item, "kind": "provider_confirmed_ledger_not_sent", "severity": "warning"}
    if p_state == FAILED or l_state == FAILED:
        return {**item, "kind": "delivery_state_mismatch", "severity": "warning"}
    return None


def audit_discrepancies(provider_records: Iterable[Mapping[str, Any]],
                        ledger_records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare provider delivery evidence with the internal ledger, one message at a time.

    -> {"checked": n, "discrepancies": [...], "by_severity": {...}}. Only message identities are reported; no recipient,
    subject or body is copied into the audit. A message present on only one side is itself a discrepancy when that side
    claims a send, and contradiction (accepted then failed, provider failed but ledger sent) is never resolved as sent.
    """
    providers = reconcile(provider_records)
    ledgers: dict[str, dict[str, Any]] = {}
    for i, record in enumerate(ledger_records):
        if not isinstance(record, Mapping):
            continue
        key = message_key(record) or f"anonymous:{i}"
        state = ledger_state(record)
        if key not in ledgers:
            ledgers[key] = {"state": state, "record": dict(record)}
        else:
            ledgers[key]["state"] = _fold(ledgers[key]["state"], state)
            ledgers[key]["record"] = dict(record)
    keys = sorted(set(providers) | set(ledgers))
    found: list[dict[str, Any]] = []
    for key in keys:
        group = providers.get(key)
        row = _audit_pair(key, ((group or {}).get("records") or [None])[0],
                          (ledgers.get(key) or {}).get("record"),
                          p_state=str((group or {}).get("state") or ""),
                          l_state=str((ledgers.get(key) or {}).get("state") or ""))
        if row:
            found.append(row)
    by_severity: dict[str, int] = {}
    for row in found:
        by_severity[row["severity"]] = by_severity.get(row["severity"], 0) + 1
    return {"checked": len(keys), "discrepancies": found, "by_severity": by_severity,
            "healthy": not found and bool(keys)}
