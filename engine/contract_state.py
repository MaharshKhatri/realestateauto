"""Correct contract labels from authoritative withdrawal and buyer evidence (v8.3.1).

The December 21 Hamilton incident showed a deal labelled UNDER_CONTRACT and buyer_confirmed after a cancellation notice
had been sent, with no secured buyer. Marketing was already held by engine/deal_controls, but every dashboard, digest
and buyer surface still read the stale contract labels. This module repairs the labels from evidence that already
exists; it never creates a contract, a buyer or a price.

Rules:
  * A withdrawal/cancellation block applies from a durable deal event with a timestamp and an evidence reference, or
    from the existing recorded address block. A bare status label is never enough. Both are overridden only by the
    supported, current `withdrawal_cleared` review.
  * The deal becomes stage DEAD / status withdrawn_refund_pending, with the reason recorded.
  * `accepted_at`, `buyer_hunt_at`, `buyer_hunt_done_at` and a `buyer_confirmed`/`buyer_unconfirmed_review` status are
    cleared because none of them is supportable after withdrawal.
  * `contract_executed` is cleared only when no contract evidence exists. A recorded contract URL / signed agreement id
    is preserved: the operator may still need it for the cancellation and refund, and erasing it would destroy evidence.
  * `withdrawal_cleared` is never written here; only the supported review recorder can supply it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

CONTRACT_EVIDENCE = ("purchase_contract_url", "executed_contract_url", "psa_url", "signed_assignable_agreement_id",
                     "contract_evidence_url", "executed_contract_evidence_url")
STALE_STATUSES = {"buyer_confirmed", "buyer_unconfirmed_review", "BUYER_HUNT"}
RECONCILIATION_LIMIT = 10
WITHDRAWAL_EVENT_KINDS = {
    "cancellation", "cancelled", "canceled", "contract_cancelled", "contract_canceled", "notice_of_cancellation",
    "mutual_release", "termination", "terminated", "contract_terminated", "withdrawal", "withdrawn",
    "withdrawal_notice", "listing_withdrawn", "refund_requested", "refund_pending", "rescission",
}
EVENT_TIME_KEYS = ("at", "occurred_at", "sent_at", "received_at", "recorded_at", "created_at", "date")
EVENT_EVIDENCE_KEYS = ("evidence_url", "document_url", "notice_url", "attachment_url", "evidence_id", "document_id",
                       "notice_id", "message_id", "email_message_id", "provider_message_id", "source_id")


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def has_contract_evidence(deal: Mapping[str, Any]) -> bool:
    if any(str(deal.get(key) or "").strip() for key in CONTRACT_EVIDENCE):
        return True
    review = deal.get("marketing_review")
    return bool(isinstance(review, Mapping) and review.get("executed_contract") is True
                and str(review.get("executed_contract_url") or "").strip())


def _when(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _event_rows(deal: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """Durable events from the supported ledger fields, without inventing events from labels."""
    rows: list[tuple[str, Mapping[str, Any]]] = []
    for field in ("deal_events", "events", "contract_events", "deal_history"):
        value = deal.get(field)
        if isinstance(value, Mapping):
            rows.extend((str(key), row) for key, row in value.items() if isinstance(row, Mapping))
        elif isinstance(value, (list, tuple)):
            rows.extend((str(i), row) for i, row in enumerate(value) if isinstance(row, Mapping))
    for field in ("withdrawal_event", "cancellation_event", "termination_event"):
        value = deal.get(field)
        if isinstance(value, Mapping):
            rows.append((field, value))
    return rows


def durable_withdrawal(deal: Mapping[str, Any]) -> dict[str, str] | None:
    """The strongest durable cancellation/withdrawal event, or None.

    An event is durable evidence only when it has a recognised event kind, a real timestamp and a reference to the
    notice or document that supports it. A status such as "withdrawn" with no event and no evidence reference is not
    enough to change a deal that the existing address protection does not cover.
    """
    best: tuple[datetime, str, str, str] | None = None
    for event_id, event in _event_rows(deal):
        kind = str(event.get("kind") or event.get("type") or event.get("event") or event.get("action") or "").strip().lower()
        kind = kind.replace("-", "_").replace(" ", "_")
        if kind not in WITHDRAWAL_EVENT_KINDS:
            continue
        when = None
        for key in EVENT_TIME_KEYS:
            if event.get(key):
                when = _when(event.get(key))
                if when is not None:
                    break
        if when is None:
            continue
        evidence = next((str(event.get(key)).strip() for key in EVENT_EVIDENCE_KEYS
                         if str(event.get(key) or "").strip()), "")
        if not evidence:
            continue
        reason = "cancellation_notice" if ("cancel" in kind or kind in {"termination", "terminated",
                                                                       "contract_terminated", "mutual_release",
                                                                       "refund_requested", "refund_pending",
                                                                       "rescission"}) else "withdrawal_notice"
        label = str(event.get("id") or event.get("event_id") or event_id).strip()
        candidate = (when, reason, label, evidence)
        if best is None or candidate[0] > best[0]:
            best = candidate
    if best is None:
        return None
    when_value, reason, label, evidence = best
    return {"reason": reason, "event": label, "evidence": evidence, "at": when_value.isoformat()}


def withdrawal_reason(deal: Mapping[str, Any]) -> str:
    """Why this deal is withdrawn from marketing, or "" when it is not."""
    from engine import deal_controls
    if not isinstance(deal, Mapping):
        return ""
    event = durable_withdrawal(deal)
    if event:
        # A reinstatement review clears only the withdrawal it actually reviewed. An older clearance cannot erase a
        # later cancellation notice (2026-12-21: a review from before the notice was allowed to reopen the deal).
        if deal_controls.withdrawal_cleared(dict(deal)):
            proof = deal.get("withdrawal_cleared")
            cleared_at = _when(proof.get("cleared_at")) if isinstance(proof, Mapping) else None
            event_at = _when(event.get("at"))
            if cleared_at and event_at and cleared_at >= event_at:
                return ""
        return event["reason"]
    if deal_controls.withdrawal_cleared(dict(deal)):
        return ""
    # The recorded address block remains a protection of last resort. It cannot be weakened by a missing event.
    if not deal_controls.WITHDRAWN.search(str(deal.get("street") or deal.get("address") or "")):
        return ""
    if deal.get("cancellation_sent_at") or deal.get("notice_sent_at") or deal.get("cancelled_at"):
        return "cancellation_notice"
    return "withdrawal_block"


def reconcile_deal(deal: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Repair one deal in place; -> the correction record, or None when nothing needed changing.

    Safe to call from a gate: it only removes labels that the withdrawal makes unsupportable and records why.
    """
    if not isinstance(deal, dict):
        return None
    reason = withdrawal_reason(deal)
    if not reason:
        return None
    event = durable_withdrawal(deal)
    now = _now(now)
    before = {"stage": deal.get("stage"), "status": deal.get("status"),
              "contract_executed": deal.get("contract_executed"), "accepted_at": deal.get("accepted_at")}
    changed = False
    if str(deal.get("stage") or "").upper() != "DEAD":
        deal["stage"] = "DEAD"
        changed = True
    if str(deal.get("status") or "").lower() not in {"withdrawn", "withdrawn_refund_pending"}:
        deal["status"] = "withdrawn_refund_pending"
        changed = True
    for key in ("accepted_at", "buyer_hunt_at", "buyer_hunt_done_at"):
        if deal.get(key):
            deal.pop(key, None)
            changed = True
    if str(deal.get("status") or "") in STALE_STATUSES:
        deal["status"] = "withdrawn_refund_pending"
        changed = True
    if deal.get("contract_executed") and not has_contract_evidence(deal):
        deal.pop("contract_executed", None)
        changed = True
    if not changed:
        return None
    record = {"at": now.isoformat(), "reason": reason, "before": before,
              "after": {"stage": deal.get("stage"), "status": deal.get("status"),
                        "contract_executed": deal.get("contract_executed")},
              "evidence": (f"durable {event['reason']} event {event['event']} cites evidence {event['evidence']}; "
                           "no current withdrawal_cleared review") if event else
                          "deal address matches the recorded withdrawal block; no current withdrawal_cleared review"}
    log = deal.setdefault("state_reconciliation", [])
    log.append(record)
    del log[:-RECONCILIATION_LIMIT]
    return record


def tick(now: datetime | None = None, *, dry: bool = False) -> dict[str, int]:
    """Runner hook: reconcile every deal in the ledger. Dry runs report without writing."""
    from engine import deal_ledger, desk_state
    now = _now(now)
    counts = {"checked": 0, "corrected": 0}
    if dry:
        deals = (deal_ledger.doc().get("deals") or {})
        for deal in deals.values():
            counts["checked"] += 1
            counts["corrected"] += int(reconcile_deal(deal, now) is not None)
        return counts
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        for deal in (doc.get("deals") or {}).values():
            counts["checked"] += 1
            counts["corrected"] += int(reconcile_deal(deal, now) is not None)
    return counts


RUNNER_HOOKS = {"money_safety": tick, "money_safety_night": tick}
