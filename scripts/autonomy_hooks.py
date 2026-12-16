"""Concrete scheduler and adapter hooks for the existing daemon.

The repository's production modules keep their existing business logic.  Wire
their bound callables into these functions once at startup; no routine event is
allowed to call ``push_notify`` directly.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from apscheduler.schedulers.base import BaseScheduler
    from engine.sms_gateway import SendResult, SMSGateway

from engine.attachment_filter import (
    AttachmentFilterResult,
    classify_attachments,
    iter_surfaced_parts,
)
from engine.call_queue import (
    TIER_1_EVENT_TYPES,
    CallQueueStore,
    render_daily_call_sheet,
)
ET = ZoneInfo("America/New_York")


def normalize_legacy_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Map legacy daemon labels without granting them extra privileges.

    ``[CALL-NOW]`` becomes an ordinary legacy event; it still reaches Tier 2
    only if a factual trigger field is present.  The old EMD kill-switch label
    is normalized only for Business Day 7/8, and the router validates it again.
    """

    normalized = dict(event)
    original_type = str(normalized.get("type", ""))
    kind = original_type.strip().lower()
    if kind in {"[call-now]", "call_now", "call-now"}:
        normalized["type"] = "legacy_call_now"
    elif kind in {"[attachment]", "attachment"}:
        normalized["type"] = "inbound_email"
    elif kind == "emd_kill_switch":
        try:
            business_day = int(normalized.get("business_day"))
        except (TypeError, ValueError):
            business_day = 0
        if business_day in (7, 8):
            normalized["type"] = "emd_kill_switch_day7_8"
    normalized.setdefault("legacy_type", original_type)
    return normalized


def make_ntfy_push_sink(publish: Callable[..., Any]) -> Callable[[dict[str, Any]], None]:
    """Adapt ``engine.push_notify.publish`` to the closed Tier-1 sink.

    ``publish`` must accept ``title``, ``message``, ``priority``, and ``tags``
    keyword arguments.  Any attempt to send a non-Tier-1 event raises before the
    network call, which makes the zero-interruption rule testable.
    """

    def push_now(payload: Mapping[str, Any]) -> None:
        event_type = str(payload.get("type", ""))
        if event_type not in TIER_1_EVENT_TYPES:
            raise PermissionError(f"Push blocked for non-Tier-1 event: {event_type}")
        if event_type == "emd_kill_switch_day7_8":
            data = payload.get("data") or {}
            raw_business_day = data.get("business_day")
            try:
                business_day = int(raw_business_day)
            except (TypeError, ValueError):
                business_day = 0
            if business_day not in (7, 8):
                raise PermissionError("EMD kill-switch push requires Business Day 7 or 8")
        publish(
            title=str(payload["title"]),
            message=str(payload["message"]),
            priority="urgent",
            tags=["rotating_light", event_type],
        )

    return push_now


def make_digest_sink(
    append_tier3: Callable[[Mapping[str, Any]], None]
) -> Callable[[dict[str, Any]], None]:
    """Adapt ``engine.executive_digest.append_tier3`` to the router."""

    def digest_sink(envelope: Mapping[str, Any]) -> None:
        append_tier3(envelope)

    return digest_sink


def classify_mail_attachments(message: Any) -> AttachmentFilterResult:
    """Drop-in replacement for mail_hub's old boolean attachment test."""

    return classify_attachments(message)


def store_surfaced_attachments(
    message: Any,
    directory: str | Path,
    deal_id: str,
    *,
    max_bytes: int = 25 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Persist only surfaced MIME parts with deterministic, exclusive creates.

    The caller supplies the existing attachment root.  Files are namespaced by
    a sanitized deal ID and content digest, so retries do not overwrite or
    duplicate a stored part.  No inline signature asset reaches this function.
    """

    safe_deal = re.sub(r"[^A-Za-z0-9_.-]+", "-", deal_id).strip("-.")
    if not safe_deal:
        raise ValueError("deal_id must contain a safe path character")
    root = Path(directory) / safe_deal
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    records: list[dict[str, Any]] = []
    for part, meta in iter_surfaced_parts(message):
        payload = part.get_payload(decode=True) or b""
        if len(payload) > max_bytes:
            raise ValueError(
                f"Attachment {meta.filename!r} exceeds the {max_bytes}-byte limit"
            )
        filename = PurePath(meta.filename.replace("\\", "/")).name[:120]
        digest = hashlib.sha256(payload).hexdigest()
        destination = root / f"{digest[:20]}-{filename}"
        try:
            descriptor = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            status = "stored"
        except FileExistsError:
            status = "duplicate"
        records.append(
            {
                "deal_id": deal_id,
                "filename": filename,
                "content_type": meta.content_type,
                "size_bytes": len(payload),
                "sha256": digest,
                "path": str(destination),
                "status": status,
            }
        )
    return records


def append_tier3_jsonl(
    path: str | Path, envelope: Mapping[str, Any]
) -> None:
    """Append one digest envelope durably; suitable for executive_digest."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        dict(envelope), sort_keys=True, ensure_ascii=False, default=str
    )
    descriptor = os.open(
        destination,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o600,
    )
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def make_jsonl_digest_sink(
    path: str | Path,
) -> Callable[[dict[str, Any]], None]:
    """Build an ``append_tier3``-compatible durable JSONL sink."""

    def append(envelope: Mapping[str, Any]) -> None:
        append_tier3_jsonl(path, envelope)

    return append


def build_email_router_event(
    message: Any,
    *,
    event_id: str,
    deal_id: str,
    property_address: str,
    contact_name: str,
    phone: str,
    estimated_fee: str = "0",
    probability_of_close: str = "0.25",
    deal_math: Mapping[str, Any] | None = None,
    counterparty_phone_requested: bool = False,
    refuses_email_sms: bool = False,
    competing_offer_deadline: str | None = None,
    script_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one router event for any inbound email.

    ``has_substantive_attachment`` is false for signature-only mail, so the
    caller can suppress the old ``[ATTACHMENT]`` label while still allowing an
    explicit phone request or a real deadline to reach the call queue.
    """

    report = classify_attachments(message)
    return {
        "event_id": event_id,
        "type": "inbound_email",
        "deal_id": deal_id,
        "property_address": property_address,
        "contact_name": contact_name,
        "phone": phone,
        "estimated_fee": estimated_fee,
        "probability_of_close": probability_of_close,
        "deal_math": dict(deal_math or {}),
        "counterparty_phone_requested": counterparty_phone_requested,
        "refuses_email_sms": refuses_email_sms,
        "competing_offer_deadline": competing_offer_deadline,
        "script_context": dict(script_context or {}),
        "has_substantive_attachment": report.has_surfaced,
        "attachments": report.to_dict(),
    }


def build_mail_event(
    message: Any,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Compatibility wrapper for mail hubs that only emit attachment events.

    Signature-only mail returns ``None`` unless an explicit call trigger is
    present.  New integrations should call ``build_email_router_event`` for
    every message and let the three-tier router make the final decision.
    """

    event = build_email_router_event(message, **kwargs)
    explicit_call_trigger = bool(
        event["counterparty_phone_requested"]
        or event["refuses_email_sms"]
        or event["competing_offer_deadline"]
    )
    if not event["has_substantive_attachment"] and not explicit_call_trigger:
        return None
    event["type"] = "inbound_email_attachment"
    return event


def compile_morning_call_sheet(
    queue_store: CallQueueStore,
    *,
    state_dir: str | Path = "state",
    now: datetime | None = None,
) -> str:
    local_date = (now or datetime.now(ET)).astimezone(ET).date()
    queue_store.compile_daily_queue(local_date)
    return render_daily_call_sheet(local_date, state_dir=state_dir)


async def retry_sms_handoffs(sms_gateway: SMSGateway) -> int:
    from engine.sms_gateway import CeoNegotiatorHandoff
    return await sms_gateway.retry_pending_handoffs(CeoNegotiatorHandoff(gateway=sms_gateway))


def send_negotiator_sms(
    sms_gateway: SMSGateway,
    envelope: Mapping[str, Any],
    *,
    reply_text: str,
    contact_timezone: str,
) -> SendResult:
    """The single outbound-SMS call used by ``ceo_negotiator.py``.

    The stable provider/event key makes a retry idempotent.  Ambiguous provider
    outcomes and key-binding conflicts are surfaced for reconciliation instead
    of being sent blindly through a second path.
    """

    from engine.sms_gateway import SMSInFlight
    try:
        result = sms_gateway.send_text(
            to=str(envelope["from_phone"]),
            body=reply_text,
            timezone_name=contact_timezone,
            idempotency_key=(
                f"sms-reply:{envelope['provider']}:{envelope['event_id']}"
            ),
        )
    except SMSInFlight as exc:
        raise RuntimeError(
            "SMS idempotency key needs reconciliation before retry"
        ) from exc
    if result.status == "unknown":
        raise RuntimeError(result.detail)
    return result


def run_ceo_actions(now: datetime | None = None) -> None:
    """One bounded operator check. The brain timer and sender share the SQLite slot."""
    local = (now or datetime.now(ET)).astimezone(ET)
    root = Path(__file__).resolve().parents[1]
    if (not 480 <= local.hour * 60 + local.minute <= 1200
            or not (root / "data/CLOUD_ACTIVE").exists() or (root / "data/MAC_ACTIVE").exists()):
        return
    subprocess.run([sys.executable, "-m", "engine.ceo_actions", "--run"],
                   cwd=root, timeout=60, check=True)


def register_autonomy_jobs(
    scheduler: BaseScheduler,
    *,
    queue_store: CallQueueStore,
    executive_brief: Callable[[str], Any],
    sms_gateway: SMSGateway,
    state_dir: str | Path = "state",
) -> None:
    """Install the complete ET schedule.

    ``executive_brief`` is the existing digest callable and receives
    ``"08:30"`` or ``"16:30"``.  All jobs use replace_existing so a daemon
    restart cannot create duplicate schedules.
    """

    from apscheduler.triggers.cron import CronTrigger
    common = {
        "replace_existing": True,
        "coalesce": True,
        "max_instances": 1,
        "misfire_grace_time": 300,
    }
    scheduler.add_job(run_ceo_actions, CronTrigger(hour="8-19", minute="*/15", timezone=ET),
                      id="ceo-actions", **common)
    scheduler.add_job(run_ceo_actions, CronTrigger(hour=20, minute=0, timezone=ET),
                      id="ceo-actions-end", **common)
    scheduler.add_job(
        lambda: executive_brief("08:30"),
        CronTrigger(hour=8, minute=30, timezone=ET),
        id="executive-brief-0830",
        **common,
    )
    scheduler.add_job(
        lambda: compile_morning_call_sheet(
            queue_store, state_dir=state_dir
        ),
        CronTrigger(hour=8, minute=45, timezone=ET),
        id="daily-call-queue-0845",
        **common,
    )
    scheduler.add_job(
        lambda: executive_brief("16:30"),
        CronTrigger(hour=16, minute=30, timezone=ET),
        id="executive-brief-1630",
        **common,
    )
    scheduler.add_job(
        sms_gateway.process_due_outbox,
        CronTrigger(minute="*", timezone=ET),
        id="sms-outbox-every-minute",
        **common,
    )
    scheduler.add_job(
        partial(retry_sms_handoffs, sms_gateway),
        CronTrigger(minute="*/5", timezone=ET),
        id="sms-handoff-retry-every-five-minutes",
        **common,
    )


__all__ = [
    "append_tier3_jsonl",
    "build_email_router_event",
    "build_mail_event",
    "classify_mail_attachments",
    "compile_morning_call_sheet",
    "make_digest_sink",
    "make_jsonl_digest_sink",
    "make_ntfy_push_sink",
    "normalize_legacy_event",
    "register_autonomy_jobs",
    "retry_sms_handoffs",
    "run_ceo_actions",
    "send_negotiator_sms",
    "store_surfaced_attachments",
]
