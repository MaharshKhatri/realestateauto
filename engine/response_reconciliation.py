"""Cross-channel response reconciliation (v8.3.1).

An inbound message is answered by any real outbound reply on the same conversation, not only by a reply on the same
transport. Before this, an e-mail answered by a Telnyx text stayed in [UNANSWERED] (and a text answered from Gmail
stayed there too), which produced duplicate answers and inflated the unanswered queue. The rules here are deliberately
narrow: the outbound must be provider-confirmed SENT/DELIVERED, it must be after the inbound, and it must share an
identified contact or deal key. A draft, a scheduled message, a failed send or an ambiguous provider record never
counts as an answer. No contact information is invented or inferred from a name.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from engine import delivery_evidence as de

CHANNELS = {"email", "sms", "voice"}


def _when(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _keys(row: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in ("deal_id", "contact", "phone", "email", "thread", "thread_key", "street"):
        value = str(row.get(key) or "").strip().casefold()
        if value:
            out.add(f"{key}:{value}")
    return out


def _eligible_outbound(row: Mapping[str, Any], inbound_at: datetime) -> bool:
    state = de.classify(row)
    if not de.answered_state(state):
        return False
    at = de.provider_sent_time(row)
    # Undated outbound evidence cannot establish that it followed this inbound. In particular, `updated`/`created`
    # describe when the ledger row changed, not when the provider accepted the message.
    return bool(at and at > inbound_at)


def answered_elsewhere(inbound: Mapping[str, Any], outbound: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The first provider-confirmed outbound on another channel that answers `inbound`, or None.

    Same-channel replies are deliberately left to the existing, stricter thread matchers in engine/unanswered.py;
    this function only fills the cross-channel gap, so it cannot mask the "same subject but a different conversation"
    case that those matchers already handle.
    """
    inbound_at = _when(inbound.get("at") or inbound.get("received") or inbound.get("date"))
    if not inbound_at:
        return None
    channel = str(inbound.get("channel") or "").strip().lower()
    keys = _keys(inbound)
    if not keys:
        return None
    for row in outbound:
        if not isinstance(row, Mapping):
            continue
        other = str(row.get("channel") or "").strip().lower()
        if not other or other == channel or other not in CHANNELS:
            continue
        if not keys & _keys(row):
            continue
        if not _eligible_outbound(row, inbound_at):
            continue
        return dict(row)
    return None


def reconcile_inbound(inbound: Iterable[Mapping[str, Any]], outbound: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Classify every inbound as answered / unanswered with the evidence that decided it.

    -> {inbound key: {"answered": bool, "channel": ..., "evidence": row|None, "state": ...}}. Same-channel evidence is
    reported as state "SAME_CHANNEL" and left unanswered here for the existing channel-specific logic.
    """
    rows = list(outbound)
    out: dict[str, dict[str, Any]] = {}
    for i, inbound in enumerate(inbound):
        if not isinstance(inbound, Mapping):
            continue
        key = str(inbound.get("id") or inbound.get("message_id") or inbound.get("key") or f"inbound:{i}")
        found = answered_elsewhere(inbound, rows)
        out[key] = {"answered": bool(found), "channel": str(inbound.get("channel") or ""),
                    "evidence": found, "state": de.classify(found) if found else ""}
    return out


def _action_channel(action: Mapping[str, Any]) -> str:
    raw = str(action.get("channel") or "").strip().lower()
    if raw in CHANNELS:
        return raw
    kind = str(action.get("kind") or "").strip().lower()
    if kind in {"sms", "text", "sms_reply", "text_reply"}:
        return "sms"
    if kind in {"voice", "call"}:
        return "voice"
    return "email"


def answered_by_deal_action(deal: Mapping[str, Any], *, inbound_at: Any, channel: str,
                            contacts: Iterable[str]) -> dict[str, Any] | None:
    """Provider-confirmed action on the same deal and contact, after the inbound, on a different channel.

    This reads the ledger's own `actions` (the same records the sender and digest use). An action is evidence only when
    its status is a real send; `pending`, `held`, `draft` and `expired` are not answers.
    """
    when_in = _when(inbound_at)
    if not when_in or not isinstance(deal, Mapping):
        return None
    wanted = {str(c or "").strip().casefold() for c in contacts if str(c or "").strip()}
    if not wanted:
        return None
    for action in (deal.get("actions") or {}).values():
        if not isinstance(action, Mapping) or _action_channel(action) == channel:
            continue
        if de.classify(action) not in de.OUTBOUND_CONFIRMED:
            continue
        at = de.provider_sent_time(action)
        if not at or at <= when_in:
            continue
        to = str(action.get("to") or "").strip().casefold()
        if to and to in wanted:
            return dict(action)
    return None
