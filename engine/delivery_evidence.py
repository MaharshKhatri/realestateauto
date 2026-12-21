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
