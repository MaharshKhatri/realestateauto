"""Three-tier notification router and the daily mandatory-call queue.

Tier 1 is deliberately closed: only ``system_down``, ``disk_critical``, and a
validated Business-Day 7/8 EMD kill switch can reach ntfy.  Routine replies,
``call_now`` labels, attachments, and ordinary deal milestones go to the
executive digest unless the event contains one of the four explicit call
triggers defined below.

State files are written atomically and guarded with ``flock`` because the mail,
SMS, and autopilot processes can run concurrently on Ubuntu.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from datetime import date as Date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .call_scripts import SCRIPT_KEYS, render_call_script

ET = ZoneInfo("America/New_York")
QUEUE_CAP = 25
DAILY_QUEUE_FILENAME = "daily_call_queue.json"
CANDIDATE_FILENAME = "call_candidates.json"
CENT = Decimal("0.01")
ZERO = Decimal(0)


class Tier(str, Enum):
    TIER_1_PUSH_NOW = "TIER_1_PUSH_NOW"
    TIER_2_DAILY_CALL_QUEUE = "TIER_2_DAILY_CALL_QUEUE"
    TIER_3_AUTONOMOUS_DIGEST = "TIER_3_AUTONOMOUS_DIGEST"


class CallReason(str, Enum):
    PHONE_REQUESTED = "counterparty_explicitly_requested_phone"
    DIGITAL_REFUSED = "counterparty_refuses_email_and_text"
    COMPETING_OFFER = "competing_offer_deadline_under_24h"
    BUYER_ACCESS = "agent_requires_verbal_walkthrough_for_active_buyer"
    TITLE_CLOSING = "live_title_closing_or_emd_wire_bottleneck"


TIER_1_EVENT_TYPES = frozenset({"system_down", "disk_critical", "emd_kill_switch_day7_8"})
TITLE_STAGES = frozenset(
    {
        "title",
        "closing",
        "escrow",
        "emd",
        "emd_wire",
        "wire",
        "title_closing",
        "closing_execution",
    }
)
REASON_SCRIPT = {
    CallReason.PHONE_REQUESTED: "agent_qualification_structure",
    CallReason.DIGITAL_REFUSED: "agent_qualification_structure",
    CallReason.COMPETING_OFFER: "competing_offer_fast_close",
    CallReason.BUYER_ACCESS: "dispo_buyer_lock",
    CallReason.TITLE_CLOSING: "title_double_close",
}
REQUIRED_SCRIPT_CONTEXT = {
    "competing_offer_fast_close": (
        "sender_name",
        "sender_legal_name",
        "emd",
        "close_date",
    ),
    "agent_qualification_structure": (
        "sender_name",
        "sender_legal_name",
        "emd",
        "missing_fact_question",
    ),
    "repair_anchored_counter": (
        "sender_name",
        "comp_1",
        "comp_2",
        "comp_3",
        "adjusted_comp_value",
        "repair_roof",
        "repair_hvac",
        "repair_foundation",
        "repair_other",
        "seller_ask",
        "gap",
    ),
    "dispo_buyer_lock": (
        "sender_name",
        "sender_legal_name",
        "buyer_emd",
        "review_deadline",
        "wire_deadline",
        "close_date",
    ),
    "title_double_close": (
        "sender_name",
        "sender_legal_name",
        "emd",
        "title_company",
    ),
}

# These values are always computed from the canonical queue item, so they do
# not need to be duplicated in script_context.  The renderer protects them
# from stale overrides as well.
DERIVED_SCRIPT_CONTEXT = frozenset(
    {
        "contact_name",
        "property_address",
        "offer",
        "max_allowable_offer",
        "seller_ask",
        "adjusted_comp_value",
        "arv",
        "repairs",
        "buyer_costs",
        "target_assignment_fee",
        "buyer_ceiling",
        "assignment_price",
        "gap",
        "competing_deadline",
    }
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Datetime must be timezone-aware; naive values are rejected")
    return value.astimezone(UTC)


def parse_datetime(value: str | datetime, *, naive_timezone: ZoneInfo = ET) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=naive_timezone)
    return parsed.astimezone(UTC)


def decimal_value(value: object, default: Decimal = ZERO) -> Decimal:
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value
    try:
        parsed = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except (InvalidOperation, AttributeError, ValueError):
        return default
    return parsed if parsed.is_finite() else default


def money(value: object) -> str:
    amount = decimal_value(value).quantize(CENT, rounding=ROUND_HALF_UP)
    return f"${amount:,.2f}"


def normalize_phone(value: str) -> str:
    """Normalize a North-American or already-E.164 number without guessing.

    Ten digits are treated as NANP.  Other international numbers must arrive
    with a leading ``+``.  Extensions are rejected rather than silently lost.
    """

    raw = str(value or "").strip()
    if re.search(r"(?:ext\.?|x)\s*\d+\s*$", raw, re.IGNORECASE):
        raise ValueError("Phone extensions are not dialable queue keys")
    if raw.startswith("+"):
        digits = re.sub(r"\D", "", raw)
        if not 8 <= len(digits) <= 15:
            raise ValueError(f"Invalid E.164 phone number: {value!r}")
        return "+" + digits
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    raise ValueError(f"Phone must be E.164 or a 10-digit NANP number: {value!r}")


def canonical_deal_key(deal_id: str | None, property_address: str | None) -> str:
    if deal_id and str(deal_id).strip():
        normalized = re.sub(r"[^a-z0-9]+", "-", str(deal_id).lower()).strip("-")
        return "id:" + normalized
    if property_address and str(property_address).strip():
        normalized = re.sub(
            r"[^a-z0-9]+", "-", str(property_address).lower()
        ).strip("-")
        return "address:" + normalized
    raise ValueError("A deal_id or property_address is required")


@dataclass(frozen=True, slots=True)
class DealMath:
    """Conservative buyer-ceiling math.

    buyer_ceiling = ARV * arv_multiplier - repairs - buyer_costs
    max_offer = buyer_ceiling - target_assignment_fee

    All values are display/underwriting inputs, not claims about market value.
    """

    arv: Decimal = ZERO
    repairs: Decimal = ZERO
    buyer_costs: Decimal = ZERO
    target_assignment_fee: Decimal = ZERO
    arv_multiplier: Decimal = Decimal("0.70")
    seller_price: Decimal | None = None
    offer: Decimal | None = None
    max_offer_override: Decimal | None = None

    def __post_init__(self) -> None:
        for name in (
            "arv",
            "repairs",
            "buyer_costs",
            "target_assignment_fee",
            "arv_multiplier",
        ):
            object.__setattr__(self, name, decimal_value(getattr(self, name)))
        if self.seller_price is not None:
            object.__setattr__(
                self, "seller_price", decimal_value(self.seller_price)
            )
        if self.offer is not None:
            object.__setattr__(self, "offer", decimal_value(self.offer))
        if self.max_offer_override is not None:
            object.__setattr__(
                self,
                "max_offer_override",
                decimal_value(self.max_offer_override),
            )
        if not Decimal("0.40") <= self.arv_multiplier <= Decimal("0.90"):
            raise ValueError("arv_multiplier must be between 0.40 and 0.90")
        if min(
            self.arv,
            self.repairs,
            self.buyer_costs,
            self.target_assignment_fee,
        ) < 0:
            raise ValueError("Deal math inputs cannot be negative")
        if self.max_offer_override is not None and self.max_offer_override < 0:
            raise ValueError("max_offer_override cannot be negative")
        if self.seller_price is not None and self.seller_price < 0:
            raise ValueError("seller_price cannot be negative")
        if self.offer is not None and self.offer < 0:
            raise ValueError("offer cannot be negative")

    @property
    def buyer_ceiling(self) -> Decimal:
        value = (
            self.arv * self.arv_multiplier
            - self.repairs
            - self.buyer_costs
        )
        return max(ZERO, value).quantize(CENT, rounding=ROUND_HALF_UP)

    @property
    def max_allowable_offer(self) -> Decimal:
        computed = max(
            ZERO, self.buyer_ceiling - self.target_assignment_fee
        ).quantize(CENT, rounding=ROUND_HALF_UP)
        if self.max_offer_override is None:
            return computed
        override = self.max_offer_override.quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        # An explicit override can lower the formula result.  It can supply a
        # ceiling only when ARV was not provided; it can never raise a computed
        # formula ceiling.
        if self.arv == 0:
            return override
        return min(computed, override)

    @property
    def recommended_offer(self) -> Decimal:
        if self.offer is not None:
            return min(self.offer, self.max_allowable_offer)
        if self.seller_price is not None:
            return min(self.seller_price, self.max_allowable_offer)
        return self.max_allowable_offer

    def to_dict(self) -> dict[str, Any]:
        return {
            "arv": str(self.arv),
            "repairs": str(self.repairs),
            "buyer_costs": str(self.buyer_costs),
            "target_assignment_fee": str(self.target_assignment_fee),
            "arv_multiplier": str(self.arv_multiplier),
            "seller_price": None if self.seller_price is None else str(self.seller_price),
            "offer": None if self.offer is None else str(self.offer),
            "max_offer_override": (
                None
                if self.max_offer_override is None
                else str(self.max_offer_override)
            ),
            "buyer_ceiling": str(self.buyer_ceiling),
            "max_allowable_offer": str(self.max_allowable_offer),
            "recommended_offer": str(self.recommended_offer),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DealMath:
        return cls(
            arv=decimal_value(data.get("arv")),
            repairs=decimal_value(data.get("repairs")),
            buyer_costs=decimal_value(data.get("buyer_costs")),
            target_assignment_fee=decimal_value(data.get("target_assignment_fee")),
            arv_multiplier=decimal_value(
                data.get("arv_multiplier"), Decimal("0.70")
            ),
            seller_price=(
                None
                if data.get("seller_price") is None
                else decimal_value(data.get("seller_price"))
            ),
            offer=(
                None if data.get("offer") is None else decimal_value(data.get("offer"))
            ),
            max_offer_override=(
                None
                if data.get(
                    "max_offer_override",
                    data.get("max_allowable_offer", data.get("max_offer")),
                )
                is None
                else decimal_value(
                    data.get(
                        "max_offer_override",
                        data.get("max_allowable_offer", data.get("max_offer")),
                    )
                )
            ),
        )


@dataclass(slots=True)
class CallCandidate:
    deal_id: str
    phone: str
    contact_name: str
    property_address: str
    reason: CallReason
    estimated_fee: Decimal
    probability_of_close: Decimal
    deal_math: DealMath
    created_at: datetime
    competing_offer_deadline: datetime | None = None
    queue_date: str | None = None
    missing_facts: tuple[str, ...] = ()
    notes: str = ""
    script_key: str | None = None
    email_thread_id: str | None = None
    active_buyer_id: str | None = None
    title_stage: str | None = None
    script_context: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    dedupe_key: str = ""
    outcome: str = ""
    completed_at: datetime | None = None

    def __post_init__(self) -> None:
        self.phone = normalize_phone(self.phone)
        self.reason = CallReason(self.reason)
        if isinstance(self.deal_math, Mapping):
            self.deal_math = DealMath.from_dict(self.deal_math)
        if not isinstance(self.deal_math, DealMath):
            raise TypeError("deal_math must be DealMath or a mapping")
        if isinstance(self.created_at, str):
            self.created_at = parse_datetime(self.created_at)
        if isinstance(self.competing_offer_deadline, str):
            self.competing_offer_deadline = parse_datetime(
                self.competing_offer_deadline
            )
        if isinstance(self.queue_date, Date):
            self.queue_date = self.queue_date.isoformat()
        if isinstance(self.completed_at, str):
            self.completed_at = parse_datetime(self.completed_at)
        self.estimated_fee = decimal_value(self.estimated_fee)
        self.probability_of_close = decimal_value(self.probability_of_close)
        if self.estimated_fee < 0:
            raise ValueError("estimated_fee cannot be negative")
        if not Decimal(0) <= self.probability_of_close <= Decimal(1):
            raise ValueError("probability_of_close must be between 0 and 1")
        self.created_at = as_utc(self.created_at)
        if self.competing_offer_deadline is not None:
            self.competing_offer_deadline = as_utc(self.competing_offer_deadline)
        if self.queue_date is not None:
            Date.fromisoformat(self.queue_date)
        if self.completed_at is not None:
            self.completed_at = as_utc(self.completed_at)
        if not self.deal_id and not self.property_address:
            raise ValueError("deal_id or property_address is required")
        if not self.dedupe_key:
            deal_key = canonical_deal_key(self.deal_id, self.property_address)
            self.dedupe_key = f"{deal_key}|{self.phone}"
        if self.script_key is None:
            self.script_key = REASON_SCRIPT[self.reason]
        if self.script_key not in SCRIPT_KEYS:
            raise ValueError(f"Unknown script_key: {self.script_key!r}")
        if isinstance(self.missing_facts, str):
            self.missing_facts = (self.missing_facts,)
        self.missing_facts = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in self.missing_facts
                if str(item).strip()
            )
        )

    def urgency_multiplier(self, now: datetime | None = None) -> Decimal:
        now = as_utc(now or utc_now())
        if self.reason == CallReason.COMPETING_OFFER:
            if self.competing_offer_deadline is None:
                return Decimal("1.25")
            hours = (
                self.competing_offer_deadline - now
            ).total_seconds() / 3600.0
            if hours <= 4:
                return Decimal("3.00")
            if hours <= 12:
                return Decimal("2.50")
            if hours <= 24:
                return Decimal("2.00")
            return Decimal("1.25")
        return {
            CallReason.PHONE_REQUESTED: Decimal("1.25"),
            CallReason.DIGITAL_REFUSED: Decimal("1.30"),
            CallReason.BUYER_ACCESS: Decimal("1.50"),
            CallReason.TITLE_CLOSING: Decimal("1.75"),
        }[self.reason]

    def expected_value(self, now: datetime | None = None) -> Decimal:
        value = (
            self.estimated_fee
            * self.urgency_multiplier(now)
            * self.probability_of_close
        )
        return value.quantize(CENT, rounding=ROUND_HALF_UP)

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        now = as_utc(now or utc_now())
        return {
            "dedupe_key": self.dedupe_key,
            "deal_id": self.deal_id,
            "phone": self.phone,
            "contact_name": self.contact_name,
            "property_address": self.property_address,
            "reason": self.reason.value,
            "script_key": self.script_key,
            "estimated_fee": str(self.estimated_fee),
            "urgency_multiplier": str(self.urgency_multiplier(now)),
            "probability_of_close": str(self.probability_of_close),
            "expected_value": str(self.expected_value(now)),
            "deal_math": self.deal_math.to_dict(),
            "created_at": self.created_at.isoformat(),
            "competing_offer_deadline": (
                None
                if self.competing_offer_deadline is None
                else self.competing_offer_deadline.isoformat()
            ),
            "queue_date": self.queue_date,
            "missing_facts": list(self.missing_facts),
            "notes": self.notes,
            "email_thread_id": self.email_thread_id,
            "active_buyer_id": self.active_buyer_id,
            "title_stage": self.title_stage,
            "script_context": dict(self.script_context),
            "status": self.status,
            "outcome": self.outcome,
            "completed_at": (
                None if self.completed_at is None else self.completed_at.isoformat()
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CallCandidate:
        return cls(
            deal_id=str(data.get("deal_id", "")),
            phone=str(data["phone"]),
            contact_name=str(data.get("contact_name", "there")),
            property_address=str(data.get("property_address", "")),
            reason=CallReason(str(data["reason"])),
            estimated_fee=decimal_value(data.get("estimated_fee")),
            probability_of_close=decimal_value(
                data.get("probability_of_close"), Decimal("0.25")
            ),
            deal_math=DealMath.from_dict(data.get("deal_math", {})),
            created_at=parse_datetime(data["created_at"]),
            competing_offer_deadline=(
                None
                if not data.get("competing_offer_deadline")
                else parse_datetime(data["competing_offer_deadline"])
            ),
            queue_date=data.get("queue_date"),
            missing_facts=(
                (str(data.get("missing_facts")),)
                if isinstance(data.get("missing_facts"), str)
                else tuple(data.get("missing_facts", ()))
            ),
            notes=str(data.get("notes", "")),
            script_key=data.get("script_key"),
            email_thread_id=data.get("email_thread_id"),
            active_buyer_id=data.get("active_buyer_id"),
            title_stage=data.get("title_stage"),
            script_context=dict(data.get("script_context", {})),
            status=str(data.get("status", "pending")),
            outcome=str(data.get("outcome", "")),
            completed_at=(
                None
                if not data.get("completed_at")
                else parse_datetime(data["completed_at"])
            ),
            dedupe_key=str(data.get("dedupe_key", "")),
        )


@dataclass(frozen=True, slots=True)
class RouteResult:
    tier: Tier
    action: str
    reason: str
    dedupe_key: str | None = None
    expected_value: Decimal | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier.value,
            "action": self.action,
            "reason": self.reason,
            "dedupe_key": self.dedupe_key,
            "expected_value": (
                None if self.expected_value is None else str(self.expected_value)
            ),
            "error": self.error,
        }


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # Do not destroy a corrupt file.  The caller can recover from the
        # candidate ledger or inspect the quarantined copy.
        quarantine = path.with_suffix(path.suffix + f".corrupt-{int(utc_now().timestamp())}")
        try:
            os.replace(path, quarantine)
        except OSError:
            pass
        return default


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def next_call_block_date(now: datetime) -> str:
    local = as_utc(now).astimezone(ET)
    target = local.date()
    if local.time() >= time(15, 0):
        target += timedelta(days=1)
    return target.isoformat()


def _merge_candidates(
    existing: CallCandidate, incoming: CallCandidate, now: datetime
) -> CallCandidate:
    winner = incoming if incoming.expected_value(now) >= existing.expected_value(now) else existing
    loser = existing if winner is incoming else incoming
    merged = CallCandidate.from_dict(winner.to_dict(now))
    if existing.status == "completed":
        merged.status = "completed"
        merged.outcome = existing.outcome
        merged.completed_at = existing.completed_at
    elif incoming.status == "completed":
        merged.status = "completed"
        merged.outcome = incoming.outcome
        merged.completed_at = incoming.completed_at
    merged.created_at = min(existing.created_at, incoming.created_at)
    dates = [d for d in (existing.queue_date, incoming.queue_date) if d]
    merged.queue_date = min(dates) if dates else winner.queue_date
    merged.missing_facts = tuple(
        dict.fromkeys(existing.missing_facts + incoming.missing_facts)
    )
    merged.notes = "\n".join(
        dict.fromkeys(filter(None, (existing.notes, incoming.notes)))
    )
    context = dict(loser.script_context)
    context.update(winner.script_context)
    merged.script_context = context
    if existing.competing_offer_deadline and incoming.competing_offer_deadline:
        merged.competing_offer_deadline = min(
            existing.competing_offer_deadline, incoming.competing_offer_deadline
        )
    else:
        merged.competing_offer_deadline = (
            existing.competing_offer_deadline or incoming.competing_offer_deadline
        )
    return merged


class CallQueueStore:
    def __init__(
        self,
        state_dir: str | Path = "state",
        cap: int = QUEUE_CAP,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if not 1 <= cap <= QUEUE_CAP:
            raise ValueError("The call queue cap must be between 1 and 25")
        self.state_dir = Path(state_dir)
        self.cap = cap
        self.clock = clock
        self.queue_path = self.state_dir / DAILY_QUEUE_FILENAME
        self.candidates_path = self.state_dir / CANDIDATE_FILENAME
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def enqueue(self, candidate: CallCandidate) -> dict[str, Any]:
        now = as_utc(self.clock())
        if candidate.queue_date is None:
            candidate.queue_date = next_call_block_date(now)
        with _file_lock(self.candidates_path):
            raw = _read_json(self.candidates_path, {"candidates": []})
            candidates = {
                item["dedupe_key"]: CallCandidate.from_dict(item)
                for item in raw.get("candidates", [])
            }
            if candidate.dedupe_key in candidates:
                candidate = _merge_candidates(
                    candidates[candidate.dedupe_key], candidate, now
                )
            candidates[candidate.dedupe_key] = candidate
            payload = {
                "updated_at": now.isoformat(),
                "candidates": [
                    item.to_dict(now)
                    for item in sorted(
                        candidates.values(), key=lambda entry: entry.dedupe_key
                    )
                ],
            }
            _atomic_write_json(self.candidates_path, payload)

        # Do not let a future-dated candidate overwrite the active call sheet.
        # The 08:45 compiler will pick it up on its target date.
        current_queue = self.load_queue()
        current_date = current_queue.get("date")
        target_date = candidate.queue_date
        today_et = now.astimezone(ET).date().isoformat()
        if current_date is None:
            return self.compile_daily_queue(target_date, now=now)
        if target_date > current_date:
            if current_date < today_et and target_date == today_et:
                return self.compile_daily_queue(target_date, now=now)
            return current_queue
        return self.compile_daily_queue(current_date, now=now)

    def compile_daily_queue(
        self, date: str | Date, *, now: datetime | None = None
    ) -> dict[str, Any]:
        queue_date = date.isoformat() if isinstance(date, Date) else Date.fromisoformat(date).isoformat()
        now = as_utc(now or self.clock())
        with _file_lock(self.queue_path):
            raw = _read_json(self.candidates_path, {"candidates": []})
            candidates = [
                CallCandidate.from_dict(item)
                for item in raw.get("candidates", [])
            ]
            eligible = [
                candidate
                for candidate in candidates
                if candidate.status == "pending"
                and (candidate.queue_date or queue_date) <= queue_date
                and not (
                    candidate.reason == CallReason.COMPETING_OFFER
                    and candidate.competing_offer_deadline is not None
                    and candidate.competing_offer_deadline < now
                )
            ]
            # A second dedupe pass protects the queue if an older ledger was
            # written by a pre-dedupe version of the daemon.
            deduped: dict[str, CallCandidate] = {}
            for candidate in eligible:
                if candidate.dedupe_key in deduped:
                    deduped[candidate.dedupe_key] = _merge_candidates(
                        deduped[candidate.dedupe_key], candidate, now
                    )
                else:
                    deduped[candidate.dedupe_key] = candidate
            ranked = sorted(
                deduped.values(),
                key=lambda item: (
                    -item.expected_value(now),
                    item.competing_offer_deadline
                    or datetime.max.replace(tzinfo=UTC),
                    item.created_at,
                    item.dedupe_key,
                ),
            )
            selected = ranked[: self.cap]
            items = [candidate.to_dict(now) for candidate in selected]
            total_ev = sum(
                (candidate.expected_value(now) for candidate in selected), ZERO
            ).quantize(CENT, rounding=ROUND_HALF_UP)
            payload = {
                "date": queue_date,
                "generated_at": now.isoformat(),
                "timezone": "America/New_York",
                "call_block": "09:00-15:00",
                "cap": self.cap,
                "count": len(items),
                "eligible_count": len(ranked),
                "overflow_count": max(0, len(ranked) - self.cap),
                "total_expected_value": str(total_ev),
                "ranking": "estimated_fee * urgency_multiplier * probability_of_close",
                "items": items,
            }
            _atomic_write_json(self.queue_path, payload)
            return payload

    def load_queue(self) -> dict[str, Any]:
        return _read_json(
            self.queue_path,
            {
                "date": None,
                "cap": self.cap,
                "count": 0,
                "items": [],
            },
        )

    def mark_completed(
        self, dedupe_key: str, *, outcome: str, queue_date: str | None = None
    ) -> dict[str, Any]:
        now = as_utc(self.clock())
        with _file_lock(self.candidates_path):
            raw = _read_json(self.candidates_path, {"candidates": []})
            found = False
            for item in raw.get("candidates", []):
                if item.get("dedupe_key") == dedupe_key:
                    item["status"] = "completed"
                    item["outcome"] = outcome
                    item["completed_at"] = now.isoformat()
                    found = True
                    break
            if not found:
                raise KeyError(f"Unknown dedupe_key: {dedupe_key}")
            _atomic_write_json(self.candidates_path, raw)
        target = queue_date or self.load_queue().get("date") or next_call_block_date(now)
        return self.compile_daily_queue(target, now=now)


def _event_datetime(event: Mapping[str, Any], key: str) -> datetime | None:
    value = event.get(key)
    if not value and key == "competing_offer_deadline":
        value = event.get("competing_deadline") or event.get("offer_deadline")
        if not value and "competing" in str(event.get("type", "")).lower():
            value = event.get("deadline")
    if not value:
        return None
    try:
        return parse_datetime(value)
    except (ValueError, TypeError):
        return None


def detect_call_reason(
    event: Mapping[str, Any], *, now: datetime | None = None
) -> CallReason | None:
    """Return a call reason only for the four contractually allowed triggers."""

    now = as_utc(now or utc_now())
    deadline = _event_datetime(event, "competing_offer_deadline")
    if deadline is not None and now <= deadline <= now + timedelta(hours=24):
        return CallReason.COMPETING_OFFER

    stage = str(event.get("stage", event.get("title_stage", ""))).lower()
    event_type = str(event.get("type", "")).lower()
    title_bottleneck = bool(
        event.get("live_title_closing_emd_wire_bottleneck")
        or event.get("live_title_closing_bottleneck")
        or event.get("live_closing_bottleneck")
        or event.get("live_emd_wire_bottleneck")
        or event.get("live_title_bottleneck")
        or event.get("closing_bottleneck")
        or event.get("wire_bottleneck")
        or event.get("emd_wire_bottleneck")
        or event_type
        in {
            "live_title_closing_emd_wire_bottleneck",
            "live_title_closing_bottleneck",
            "live_closing_bottleneck",
            "live_emd_wire_bottleneck",
            "live_title_bottleneck",
            "closing_bottleneck",
            "wire_bottleneck",
            "title_closing_bottleneck",
            "emd_wire_bottleneck",
            "emd_wire",
            "title_closing",
            "closing_execution",
        }
        or (event.get("title_bottleneck") and stage in TITLE_STAGES)
        or (event.get("emd_kill_switch_day7_8") and stage in TITLE_STAGES)
    )
    if title_bottleneck:
        return CallReason.TITLE_CLOSING

    active_buyer = bool(event.get("active_buyer_id") or event.get("active_buyer"))
    verbal_access = bool(
        event.get("agent_requires_verbal_walkthrough")
        or event.get("agent_requires_verbal_access")
        or event.get("agent_required_verbal_walkthrough")
        or event.get("agent_required_verbal_access")
        or event.get("requires_verbal_walkthrough")
        or event.get("verbal_walkthrough_required")
        or event.get("verbal_access_required")
        or event.get("buyer_access_required")
        or event_type
        in {
            "agent_requires_verbal_walkthrough",
            "agent_requires_verbal_access",
            "agent_required_verbal_walkthrough",
            "agent_required_verbal_access",
            "requires_verbal_walkthrough",
            "verbal_walkthrough_required",
            "verbal_access_required",
            "buyer_access_required",
            "access_coordination",
        }
    )
    if active_buyer and verbal_access:
        return CallReason.BUYER_ACCESS

    if bool(
        event.get("refuses_email_sms")
        or event.get("refuses_digital")
        or event.get("refuses_email")
        or event.get("refuses_sms")
        or event.get("refuses_text")
        or event.get("refuses_email_or_text")
        or event.get("email_or_text_refused")
        or event_type
        in {
            "refuses_email_sms",
            "refuses_digital",
            "refuses_email",
            "refuses_sms",
            "refuses_text",
            "refuses_email_or_text",
            "email_or_text_refused",
        }
    ):
        return CallReason.DIGITAL_REFUSED
    if bool(
        event.get("counterparty_phone_requested")
        or event.get("counterparty_insists_phone")
        or event.get("insists_on_phone")
        or event.get("phone_insistence")
        or event.get("explicit_phone_request")
        or event.get("phone_insisted")
        or event.get("phone_requested")
        or event_type
        in {
            "counterparty_phone_requested",
            "counterparty_insists_phone",
            "insists_on_phone",
            "phone_insistence",
            "explicit_phone_request",
            "phone_insisted",
            "phone_requested",
            "phone_call_requested",
        }
    ):
        return CallReason.PHONE_REQUESTED
    return None


def _candidate_from_event(
    event: Mapping[str, Any], reason: CallReason, now: datetime
) -> CallCandidate:
    raw_deal_math = event.get("deal_math") or {}
    if isinstance(raw_deal_math, DealMath):
        deal_math = raw_deal_math
    elif isinstance(raw_deal_math, Mapping):
        deal_math_data = dict(raw_deal_math)
        if event.get("max_allowable_offer") is not None:
            deal_math_data.setdefault(
                "max_allowable_offer", event.get("max_allowable_offer")
            )
        deal_math = DealMath.from_dict(deal_math_data)
    else:
        raise TypeError("deal_math must be DealMath or an object")
    raw_missing = event.get("missing_facts") or ()
    missing = [raw_missing] if isinstance(raw_missing, str) else list(raw_missing)
    if deal_math.arv <= 0:
        missing.append("Verified ARV from closed comps")
    if deal_math.repairs <= 0:
        missing.append("Repair budget and contractor evidence")
    if deal_math.seller_price is None:
        missing.append("Seller ask or documented net-to-seller floor")
    phone = event.get("phone") or event.get("contact_phone") or event.get("phone_number")
    if not phone:
        raise ValueError("phone is required for a call-queue candidate")
    if not (event.get("deal_id") or event.get("property_address")):
        raise ValueError("deal_id or property_address is required")
    fee = decimal_value(
        event.get("estimated_fee", event.get("fee")),
        deal_math.target_assignment_fee,
    )
    probability = decimal_value(
        event.get(
            "probability_of_close",
            event.get("close_probability"),
        ),
        Decimal("0.25"),
    )
    script_key = (
        str(event["script_key"])
        if event.get("script_key")
        else REASON_SCRIPT[reason]
    )
    script_context = dict(event.get("script_context") or {})
    for required_key in REQUIRED_SCRIPT_CONTEXT.get(script_key, ()):
        if script_context.get(required_key) in (None, ""):
            missing.append(f"Script input required: {required_key}")
    return CallCandidate(
        deal_id=str(event.get("deal_id", "")),
        phone=str(phone),
        contact_name=str(event.get("contact_name", "there")),
        property_address=str(event.get("property_address", "")),
        reason=reason,
        estimated_fee=fee,
        probability_of_close=probability,
        deal_math=deal_math,
        created_at=now,
        competing_offer_deadline=_event_datetime(
            event, "competing_offer_deadline"
        ),
        queue_date=(
            str(event["queue_date"]) if event.get("queue_date") else None
        ),
        missing_facts=tuple(missing),
        notes=str(event.get("notes", "")),
        script_key=script_key,
        email_thread_id=event.get("email_thread_id"),
        active_buyer_id=event.get("active_buyer_id"),
        title_stage=event.get("stage") or event.get("title_stage"),
        script_context=script_context,
    )


class NotificationRouter:
    """The only supported entry point for push, call-queue, and digest events."""

    def __init__(
        self,
        queue_store: CallQueueStore,
        push_now: Callable[[dict[str, Any]], None],
        digest_sink: Callable[[dict[str, Any]], None],
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.queue_store = queue_store
        self.push_now = push_now
        self.digest_sink = digest_sink
        self.clock = clock

    def route(self, event: Mapping[str, Any]) -> RouteResult:
        now = as_utc(self.clock())
        kind = str(event.get("type", "")).strip().lower()
        event_id = str(event.get("event_id") or event.get("id") or "")

        if kind in {"system_down", "disk_critical"}:
            payload = {
                "event_id": event_id,
                "type": kind,
                "title": "[SYSTEM-DOWN]" if kind == "system_down" else "[DISK-CRITICAL]",
                "message": str(event.get("message") or kind.replace("_", " ")),
                "severity": "critical",
                "occurred_at": now.isoformat(),
                "data": dict(event),
            }
            self.push_now(payload)
            return RouteResult(Tier.TIER_1_PUSH_NOW, "push_sent", kind)

        if kind == "emd_kill_switch_day7_8":
            raw_business_day = event.get("business_day")
            try:
                business_day = int(raw_business_day)
            except (TypeError, ValueError):
                business_day = 0
            if business_day in (7, 8):
                title = f"[EMD-KILL-DAY-{business_day}]"
                payload = {
                    "event_id": event_id,
                    "type": kind,
                    "title": title,
                    "message": str(
                        event.get("message")
                        or "EMD kill-switch decision requires the operator"
                    ),
                    "severity": "critical",
                    "occurred_at": now.isoformat(),
                    "data": dict(event),
                }
                self.push_now(payload)
                return RouteResult(Tier.TIER_1_PUSH_NOW, "push_sent", kind)
            return self._to_digest(event, now, "invalid_emd_business_day")

        reason = detect_call_reason(event, now=now)
        if reason is not None:
            try:
                candidate = _candidate_from_event(event, reason, now)
                self.queue_store.enqueue(candidate)
                return RouteResult(
                    Tier.TIER_2_DAILY_CALL_QUEUE,
                    "queued",
                    reason.value,
                    dedupe_key=candidate.dedupe_key,
                    expected_value=candidate.expected_value(now),
                )
            except (ValueError, TypeError, KeyError, OSError) as exc:
                return self._to_digest(
                    event, now, f"call_candidate_rejected:{reason.value}", str(exc)
                )

        return self._to_digest(event, now, "autonomous_email_sms")

    def _to_digest(
        self,
        event: Mapping[str, Any],
        now: datetime,
        reason: str,
        error: str | None = None,
    ) -> RouteResult:
        envelope = {
            "tier": Tier.TIER_3_AUTONOMOUS_DIGEST.value,
            "received_at": now.isoformat(),
            "reason": reason,
            "error": error,
            "event": dict(event),
        }
        self.digest_sink(envelope)
        return RouteResult(
            Tier.TIER_3_AUTONOMOUS_DIGEST,
            "digested",
            reason,
            error=error,
        )

    def route_many(self, events: Iterable[Mapping[str, Any]]) -> list[RouteResult]:
        return [self.route(event) for event in events]


def _slot_for_index(index: int) -> tuple[time, time]:
    if index < 15:
        start_minutes = 9 * 60 + index * 12
    else:
        start_minutes = 12 * 60 + 30 + (index - 15) * 12
    end_minutes = start_minutes + 12
    return (
        time(start_minutes // 60, start_minutes % 60),
        time(end_minutes // 60, end_minutes % 60),
    )


MONEY_SCRIPT_KEYS = frozenset(
    {
        "offer",
        "max_allowable_offer",
        "seller_ask",
        "adjusted_comp_value",
        "arv",
        "repairs",
        "repair_roof",
        "repair_hvac",
        "repair_foundation",
        "repair_other",
        "buyer_costs",
        "target_assignment_fee",
        "buyer_ceiling",
        "assignment_price",
        "gap",
        "emd",
        "buyer_emd",
    }
)


def _script_values(item: Mapping[str, Any]) -> dict[str, Any]:
    math = DealMath.from_dict(item.get("deal_math", {}))
    supplied = dict(item.get("script_context") or {})
    values: dict[str, Any] = {
        "contact_name": item.get("contact_name") or "there",
        "property_address": item.get("property_address") or "the property",
        "offer": money(math.recommended_offer),
        "max_allowable_offer": money(math.max_allowable_offer),
        "seller_ask": money(math.seller_price or ZERO),
        "adjusted_comp_value": money(math.arv),
        "arv": money(math.arv),
        "repairs": money(math.repairs),
        "buyer_costs": money(math.buyer_costs),
        "target_assignment_fee": money(math.target_assignment_fee),
        "buyer_ceiling": money(math.buyer_ceiling),
        "arv_multiplier_percent": format(
            (math.arv_multiplier * 100).normalize(), "f"
        ),
        "assignment_price": money(math.buyer_ceiling),
        "gap": money(max(ZERO, (math.seller_price or ZERO) - math.max_allowable_offer)),
        "competing_deadline": (
            "today's stated deadline"
            if not item.get("competing_offer_deadline")
            else parse_datetime(item["competing_offer_deadline"])
            .astimezone(ET)
            .strftime("%a %b %-d at %-I:%M %p ET")
        ),
    }
    for key, value in supplied.items():
        if key in DERIVED_SCRIPT_CONTEXT:
            # The queue's canonical deal math and deadline always win over a
            # stale or hand-edited script context value.
            continue
        if key in MONEY_SCRIPT_KEYS and isinstance(value, (int, float, Decimal)):
            values[key] = money(value)
        elif key in MONEY_SCRIPT_KEYS and isinstance(value, str):
            stripped = value.strip()
            if re.fullmatch(r"-?[0-9][0-9,]*(?:\.[0-9]{1,2})?", stripped):
                values[key] = money(stripped)
            else:
                values[key] = value
        else:
            values[key] = value
    return values


def render_daily_call_sheet(
    date: str | Date,
    *,
    state_dir: str | Path = "state",
    output_path: str | Path | None = None,
) -> str:
    """Compile and render the 09:00–15:00 ET call sheet.

    The returned Markdown is also written to
    ``state/daily_call_sheet_YYYY-MM-DD.md`` unless ``output_path`` is given.
    """

    queue_date = date.isoformat() if isinstance(date, Date) else Date.fromisoformat(date).isoformat()
    store = CallQueueStore(state_dir)
    queue = store.load_queue()
    if queue.get("date") != queue_date:
        queue = store.compile_daily_queue(queue_date)
    items = list(queue.get("items", []))[:QUEUE_CAP]
    display_date = Date.fromisoformat(queue_date).strftime("%A, %B %-d, %Y")
    lines = [
        f"# Mandatory Call Sheet — {display_date}",
        "",
        "**Block:** 9:00 AM–3:00 PM ET · 10 minutes talk + 2 minutes notes per call  ",
        "**Lunch:** 12:00–12:30 PM · **Buffer/overflow:** 2:30–3:00 PM  ",
        f"**Calls:** {len(items)}/{QUEUE_CAP} · **Ranked EV:** {money(queue.get('total_expected_value', '0'))}  ",
        f"**Eligible but not shown:** {queue.get('overflow_count', 0)} (the file is hard-capped at 25)",
        "",
        "No routine replies belong in this file. Work top-down; record the outcome before the next slot.",
        "",
    ]
    if not items:
        lines.extend(
            [
                "## No mandatory calls",
                "",
                "The autonomous email/SMS engine owns all routine follow-up today. The 9:00 AM–3:00 PM block is released.",
                "",
            ]
        )

    for index, item in enumerate(items):
        start, end = _slot_for_index(index)
        math = DealMath.from_dict(item.get("deal_math", {}))
        missing = list(item.get("missing_facts") or ())
        if not missing:
            missing = ["No missing facts flagged; verify the written contract before committing."]
        script_key = str(item.get("script_key") or "agent_qualification_structure")
        script = render_call_script(script_key, _script_values(item))
        deadline = item.get("competing_offer_deadline")
        deadline_text = (
            "None"
            if not deadline
            else parse_datetime(deadline).astimezone(ET).strftime("%a %b %-d, %-I:%M %p ET")
        )
        lines.extend(
            [
                f"## {start.strftime('%H:%M')}–{end.strftime('%H:%M')} ET | {index + 1}. {item.get('property_address') or item.get('deal_id')}",
                "",
                f"- **Call:** {item.get('contact_name', 'there')} · **{item.get('phone')}**",
                f"- **Trigger:** {str(item.get('reason', '')).replace('_', ' ')}",
                f"- **Competing deadline:** {deadline_text}",
                f"- **EV:** {money(item.get('expected_value', '0'))} = {money(item.get('estimated_fee', '0'))} × {item.get('urgency_multiplier', '1')} × {item.get('probability_of_close', '0')}",
                f"- **Deal math:** ARV {money(math.arv)} × {math.arv_multiplier} − repairs {money(math.repairs)} − buyer costs {money(math.buyer_costs)} = buyer ceiling **{money(math.buyer_ceiling)}**",
                f"- **Target assignment fee:** {money(math.target_assignment_fee)} · **Seller ask:** {money(math.seller_price or ZERO)} · **Current offer:** {money(math.recommended_offer)}",
                f"- **MAX ALLOWABLE OFFER:** **{money(math.max_allowable_offer)}**",
                f"- **Missing facts:** {'; '.join(missing)}",
                f"- **Thread/deal ID:** {item.get('email_thread_id') or item.get('deal_id') or 'not supplied'}",
                f"- **Dedupe key:** `{item.get('dedupe_key')}`",
                "",
                f"### Word-for-word script — `{script_key}`",
                "",
                "```text",
                script.rstrip(),
                "```",
                "",
                "**Outcome:** ______  **Next autonomous action:** ______  **Completed at:** ______",
                "",
            ]
        )
    lines.extend(
        [
            "## 2:30–3:00 PM closeout",
            "",
            "1. Mark every completed candidate in `CallQueueStore.mark_completed` with the actual outcome.",
            "2. Put new facts into the deal record; the negotiator may resume autonomous email/SMS only after the call outcome is saved.",
            "3. Any candidate not reached stays pending and is re-ranked into the next morning's top 25; do not create an ad-hoc push.",
            "",
        ]
    )
    rendered = "\n".join(lines)
    destination = (
        Path(output_path)
        if output_path is not None
        else Path(state_dir) / f"daily_call_sheet_{queue_date}.md"
    )
    _atomic_write_text(destination, rendered)
    return rendered


__all__ = [
    "CANDIDATE_FILENAME",
    "DAILY_QUEUE_FILENAME",
    "ET",
    "QUEUE_CAP",
    "REQUIRED_SCRIPT_CONTEXT",
    "TIER_1_EVENT_TYPES",
    "CallCandidate",
    "CallQueueStore",
    "CallReason",
    "DealMath",
    "NotificationRouter",
    "RouteResult",
    "Tier",
    "canonical_deal_key",
    "detect_call_reason",
    "money",
    "next_call_block_date",
    "normalize_phone",
    "parse_datetime",
    "render_daily_call_sheet",
]
