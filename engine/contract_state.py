"""Correct contract labels from authoritative withdrawal and buyer evidence (v8.3.1).

The December 21 Hamilton incident showed a deal labelled UNDER_CONTRACT and buyer_confirmed after a cancellation notice
had been sent, with no secured buyer. Marketing was already held by engine/deal_controls, but every dashboard, digest
and buyer surface still read the stale contract labels. This module repairs the labels from evidence that already
exists; it never creates a contract, a buyer or a price.

Rules:
  * A withdrawal/cancellation block applies unless the supported `withdrawal_cleared` evidence is current.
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


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def has_contract_evidence(deal: Mapping[str, Any]) -> bool:
    if any(str(deal.get(key) or "").strip() for key in CONTRACT_EVIDENCE):
        return True
    review = deal.get("marketing_review")
    return bool(isinstance(review, Mapping) and review.get("executed_contract") is True
                and str(review.get("executed_contract_url") or "").strip())


def withdrawal_reason(deal: Mapping[str, Any]) -> str:
    """Why this deal is withdrawn from marketing, or "" when it is not."""
    from engine import deal_controls
    if not isinstance(deal, Mapping):
        return ""
    if not deal_controls.WITHDRAWN.search(str(deal.get("street") or deal.get("address") or "")):
        return ""
    if deal_controls.withdrawal_cleared(dict(deal)):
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
              "evidence": "deal address matches the recorded withdrawal block; no current withdrawal_cleared review"}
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
