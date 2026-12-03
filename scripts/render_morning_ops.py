#!/usr/bin/env python3
"""Render the single operator-ready morning command file.

The output combines the ten-inbox ramp, imported buyer liquidity, and the
mandatory 09:00-15:00 ET call sheet.  Missing day-one state is rendered as an
actionable empty section rather than an exception.

CLI::

    python3 scripts/render_morning_ops.py --state-dir state --date 2026-12-03

Run the embedded synthetic suite with::

    pytest -q scripts/render_morning_ops.py
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.call_queue import render_daily_call_sheet
from engine.workspace_pool_ramp import (
    PRIMARY_POOL_ID,
    WorkspacePoolRamp,
    default_mailbox_configs,
)

ET = ZoneInfo("America/New_York")
POOL_ORDER = tuple(f"pool{index}" for index in range(1, 11)) + (PRIMARY_POOL_ID,)
DEFAULT_RAMP_FILENAMES = (
    "workspace_pool_ramp.db",
    "workspace_pool.db",
    "pool_ramp.db",
    "workspace_ramp.db",
    "workspace_pool_ramp.sqlite",
    "workspace_pool_ramp.sqlite3",
    "pool_ramp.sqlite3",
)
CHANNEL_EMAIL_READY = "email_ready"
CHANNEL_PHONE_ONLY = "phone_only"
CHANNEL_NEEDS_ENRICHMENT = "needs_enrichment"


@dataclass(frozen=True, slots=True)
class RampSnapshot:
    rows: tuple[dict[str, Any], ...]
    available: bool
    total_cap: int
    remaining: int
    note: str


@dataclass(frozen=True, slots=True)
class BuyerCoverage:
    available: bool
    note: str
    markets: tuple[dict[str, Any], ...]
    zip_rows: tuple[dict[str, Any], ...]


def _coerce_date(value: str | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def resolve_render_time(day: date, now: datetime | None = None) -> datetime:
    """Use the live clock for today's file and a stable noon for other dates."""

    if now is not None:
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return now.astimezone(UTC)
    current = datetime.now(UTC)
    if current.astimezone(ET).date() == day:
        return current
    return datetime.combine(day, time(12, 0), tzinfo=ET).astimezone(UTC)


def resolve_ramp_db(state_dir: str | Path, ramp_db: str | Path | None = None) -> Path:
    if ramp_db is not None:
        return Path(ramp_db)
    state_path = Path(state_dir)
    for filename in DEFAULT_RAMP_FILENAMES:
        candidate = state_path / filename
        if candidate.exists():
            return candidate
    return state_path / DEFAULT_RAMP_FILENAMES[0]


def _fallback_ramp_rows() -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for config in default_mailbox_configs():
        rows.append(
            {
                "pool_id": config.pool_id,
                "address": config.address,
                "domain": config.domain,
                "market": (config.market_affinity.value if config.market_affinity else "—"),
                "step": "—" if config.workspace else "N/A",
                "daily_cap": "—" if config.workspace else config.daily_cap,
                "sent_today": 0,
                "status": (
                    "RESERVED — live negotiations/title/closings only"
                    if config.reserved
                    else "Ramp DB not initialized"
                ),
                "reserved": config.reserved,
            }
        )
    by_id = {row["pool_id"]: row for row in rows}
    return tuple(by_id[pool_id] for pool_id in POOL_ORDER if pool_id in by_id)


def collect_ramp_snapshot(
    state_dir: str | Path,
    day: date,
    *,
    now: datetime,
    ramp_db: str | Path | None = None,
) -> RampSnapshot:
    """Read ramp state without creating a missing database."""

    db_path = resolve_ramp_db(state_dir, ramp_db)
    if not db_path.is_file():
        return RampSnapshot(
            rows=_fallback_ramp_rows(),
            available=False,
            total_cap=0,
            remaining=0,
            note=(
                f"Ramp DB `{db_path}` is not initialized. Capacity will appear "
                "after the first WorkspacePoolRamp run."
            ),
        )
    try:
        ramp = WorkspacePoolRamp(db_path, clock=lambda: now)
        statuses = {pool_id: ramp.mailbox_status(pool_id, now) for pool_id in POOL_ORDER}
    except Exception as exc:  # noqa: BLE001 - day-one report must stay available
        return RampSnapshot(
            rows=_fallback_ramp_rows(),
            available=False,
            total_cap=0,
            remaining=0,
            note=f"Ramp DB `{db_path}` could not be read: {type(exc).__name__}: {exc}",
        )

    rows: list[dict[str, Any]] = []
    total_cap = 0
    remaining = 0
    fallback_by_id = {row["pool_id"]: row for row in _fallback_ramp_rows()}
    for pool_id in POOL_ORDER:
        status = statuses.get(pool_id)
        if status is None:
            rows.append(fallback_by_id[pool_id])
            continue
        reserved = bool(status["reserved"])
        paused = bool(status["paused"])
        domain_paused = bool(status["domain_paused"])
        cap = int(status["daily_cap"])
        sent = int(status["sent_today"])
        if reserved:
            health = "RESERVED — live negotiations/title/closings only"
        elif paused:
            health = f"PAUSED — {status['pause_reason'] or 'mailbox threshold'}"
        elif domain_paused:
            health = f"DOMAIN PAUSED — {status['domain_pause_reason'] or 'domain threshold'}"
        elif status["workspace"] and not status["ladder_step"]:
            health = "NOT RAMPING — weekend/pre-start"
        else:
            health = "healthy"
        if not reserved:
            total_cap += cap
            remaining += max(0, cap - sent)
        step = status["ladder_step"]
        rows.append(
            {
                "pool_id": pool_id,
                "address": status["address"],
                "domain": status["domain"],
                "market": status["market_affinity"] or "—",
                "step": "N/A" if step is None else str(step),
                "daily_cap": cap,
                "sent_today": sent,
                "status": health,
                "reserved": reserved,
            }
        )
    return RampSnapshot(
        rows=tuple(rows),
        available=True,
        total_cap=total_cap,
        remaining=remaining,
        note=f"Source: `{db_path}` · Ladder date: {day.isoformat()} (mailbox-local).",
    )


def render_ramp_section(snapshot: RampSnapshot) -> str:
    lines = [
        "## 1. Ten-Inbox Ramp Capacity",
        "",
        snapshot.note,
        "",
        "| Pool | Mailbox | Domain | Market | Ladder step | Daily cap | Sent today | Status |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for row in snapshot.rows:
        lines.append(
            "| {pool_id} | {address} | {domain} | {market} | {step} | "
            "{daily_cap} | {sent_today} | {status} |".format(**row)
        )
    if snapshot.available:
        lines.extend(
            [
                "",
                (
                    f"**Total portfolio send ceiling:** {snapshot.total_cap} "
                    "new-outreach sends/day across pool1–pool10.  "
                ),
                (
                    f"**Remaining today:** {snapshot.remaining} · "
                    "`primary` is excluded and reserved for live negotiations/title/closings."
                ),
            ]
        )
    else:
        lines.extend(
            [
                "",
                (
                    "**Total portfolio send ceiling:** unavailable until the ramp DB exists. "
                    "`primary` remains reserved for live negotiations/title/closings."
                ),
            ]
        )
    return "\n".join(lines)


def load_buyer_records(path: str | Path) -> tuple[list[Mapping[str, Any]], bool, str]:
    buyer_path = Path(path)
    if not buyer_path.is_file():
        return (
            [],
            False,
            (
                f"Buyer state `{buyer_path}` is not initialized. "
                "Run `scripts/import_buyer_liquidity_pack.py` first."
            ),
        )
    try:
        payload = json.loads(buyer_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], False, f"Buyer state `{buyer_path}` could not be read: {exc}"
    if isinstance(payload, list):
        raw_records = payload
    elif isinstance(payload, Mapping):
        raw_records = []
        for key in ("buyers", "records", "contacts"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                raw_records = candidate
                break
    else:
        return [], False, f"Buyer state `{buyer_path}` has an unsupported JSON shape."
    records = [record for record in raw_records if isinstance(record, Mapping)]
    return records, True, f"Source: `{buyer_path}` · {len(records)} deduplicated contacts."


def _record_zips(record: Mapping[str, Any]) -> list[str]:
    raw = record.get("target_zips") or record.get("zips") or record.get("target_zip_codes") or []
    if isinstance(raw, str):
        return list(dict.fromkeys(re.findall(r"(?<!\d)(\d{5})(?:-\d{4})?(?!\d)", raw)))
    if isinstance(raw, Sequence):
        zips: list[str] = []
        for value in raw:
            match = re.fullmatch(r"\s*(\d{5})(?:-\d{4})?\s*", str(value))
            if match:
                zips.append(match.group(1))
        return list(dict.fromkeys(zips))
    return []


def _record_is_jv(record: Mapping[str, Any]) -> bool:
    if bool(record.get("is_jv")):
        return True
    role = str(record.get("role") or "")
    company = str(record.get("company") or "")
    return bool(re.search(r"\bjv\b|joint venture", f"{role} {company}", re.IGNORECASE))


def _record_channel(record: Mapping[str, Any]) -> str:
    status = str(record.get("channel_status") or "")
    if status in {CHANNEL_EMAIL_READY, CHANNEL_PHONE_ONLY, CHANNEL_NEEDS_ENRICHMENT}:
        return status
    emails = record.get("emails")
    if record.get("email") or (isinstance(emails, Sequence) and emails):
        return CHANNEL_EMAIL_READY
    phones = record.get("phones")
    if record.get("phone") or (isinstance(phones, Sequence) and phones):
        return CHANNEL_PHONE_ONLY
    return CHANNEL_NEEDS_ENRICHMENT


def build_buyer_coverage(records: Sequence[Mapping[str, Any]]) -> BuyerCoverage:
    markets: dict[str, dict[str, Any]] = {}
    zip_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        market = str(record.get("market") or "Unknown")
        is_jv = _record_is_jv(record)
        channel = _record_channel(record)
        email_ready = channel == CHANNEL_EMAIL_READY
        market_counter = markets.setdefault(
            market,
            {
                "market": market,
                "total": 0,
                "email_ready_buyers": 0,
                "phone_only": 0,
                "email_ready_jv_desks": 0,
                "jv_desks": 0,
                "needs_enrichment": 0,
            },
        )
        market_counter["total"] += 1
        if is_jv:
            market_counter["jv_desks"] += 1
            if email_ready:
                market_counter["email_ready_jv_desks"] += 1
        elif email_ready:
            market_counter["email_ready_buyers"] += 1
        elif channel == CHANNEL_PHONE_ONLY:
            market_counter["phone_only"] += 1
        else:
            market_counter["needs_enrichment"] += 1

        zips = _record_zips(record) or [""]
        for zip_code in zips:
            zip_counter = zip_rows.setdefault(
                (market, zip_code),
                {
                    "market": market,
                    "zip": zip_code,
                    "email_ready_buyers": 0,
                    "email_ready_jv_desks": 0,
                    "jv_desks": 0,
                    "total": 0,
                },
            )
            zip_counter["total"] += 1
            if is_jv:
                zip_counter["jv_desks"] += 1
                if email_ready:
                    zip_counter["email_ready_jv_desks"] += 1
            elif email_ready:
                zip_counter["email_ready_buyers"] += 1
    return BuyerCoverage(
        available=True,
        note="",
        markets=tuple(markets[key] for key in sorted(markets)),
        zip_rows=tuple(
            zip_rows[key] for key in sorted(zip_rows, key=lambda item: (item[0], item[1] or "~"))
        ),
    )


def render_buyer_section(coverage: BuyerCoverage) -> str:
    lines = ["## 2. Buyer Liquidity Coverage by Market", ""]
    if not coverage.available:
        lines.extend([coverage.note, ""])
        return "\n".join(lines).rstrip()
    if not coverage.markets:
        lines.extend(["No deduplicated buyer records are available yet.", ""])
        return "\n".join(lines).rstrip()
    lines.extend(
        [
            coverage.note,
            "",
            (
                "| Market | Total contacts | Email-ready buyers | Phone-only | "
                "Email-ready JV desks | Total JV desks | Needs enrichment |"
            ),
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in coverage.markets:
        lines.append(
            "| {market} | {total} | {email_ready_buyers} | {phone_only} | "
            "{email_ready_jv_desks} | {jv_desks} | {needs_enrichment} |".format(**row)
        )
    lines.extend(
        [
            "",
            "### ZIP / buy-box coverage",
            "",
            "| Market | ZIP | Email-ready buyers | Email-ready JV desks | Total contacts |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for row in coverage.zip_rows:
        lines.append(
            "| {market} | {zip_display} | {email_ready_buyers} | "
            "{email_ready_jv_desks} | {total} |".format(
                **row,
                zip_display=row["zip"] or "(market-wide / unspecified)",
            )
        )
    return "\n".join(lines)


def _nest_markdown_headings(markdown: str, levels: int = 2) -> str:
    prefix = "#" * levels
    return "\n".join(
        f"{prefix}{line}" if line.startswith("#") else line for line in markdown.splitlines()
    )


def render_call_sheet_section(state_dir: str | Path, day: date) -> str:
    """Call the canonical renderer while keeping the morning file singular."""

    try:
        with tempfile.TemporaryDirectory(prefix="morning_ops_calls_") as temp_dir:
            rendered = render_daily_call_sheet(
                day,
                state_dir=state_dir,
                output_path=Path(temp_dir) / "embedded_call_sheet.md",
            )
    except Exception as exc:  # noqa: BLE001 - optional day-one state must not crash
        return (
            "## 3. Mandatory Call Sheet — 9:00 AM–3:00 PM ET\n\n"
            f"Call sheet unavailable: {type(exc).__name__}: {exc}"
        )
    return "\n".join(
        [
            "## 3. Mandatory Call Sheet — 9:00 AM–3:00 PM ET",
            "",
            ("Canonical `render_daily_call_sheet` output; work top-down and record every outcome."),
            "",
            _nest_markdown_headings(rendered),
        ]
    )


def atomic_write_text(path: str | Path, content: str) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(f"{destination.name}.lock")
    descriptor: int | None = None
    temporary_name: str | None = None
    try:
        with lock_path.open("a+b") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            descriptor, temporary_name = tempfile.mkstemp(
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, destination)
            temporary_name = None
            try:
                directory_fd = os.open(destination.parent, os.O_RDONLY)
            except OSError:
                directory_fd = None
            if directory_fd is not None:
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def render_morning_ops(
    date_value: str | date,
    *,
    state_dir: str | Path = "state",
    ramp_db: str | Path | None = None,
    now: datetime | None = None,
) -> str:
    """Render and atomically write ``state/morning_ops_YYYY-MM-DD.md``."""

    day = _coerce_date(date_value)
    state_path = Path(state_dir)
    state_path.mkdir(parents=True, exist_ok=True)
    render_time = resolve_render_time(day, now)
    ramp_snapshot = collect_ramp_snapshot(
        state_path,
        day,
        now=render_time,
        ramp_db=ramp_db,
    )
    buyer_records, buyers_available, buyer_note = load_buyer_records(
        state_path / "verified_buyers.json"
    )
    if buyers_available:
        coverage = build_buyer_coverage(buyer_records)
        coverage = BuyerCoverage(
            available=True,
            note=buyer_note,
            markets=coverage.markets,
            zip_rows=coverage.zip_rows,
        )
    else:
        coverage = BuyerCoverage(
            available=False,
            note=buyer_note,
            markets=(),
            zip_rows=(),
        )
    sections = [
        "\n".join(
            [
                f"# Morning Ops Command File — {day.isoformat()}",
                "",
                (
                    f"**Market date:** {day.strftime('%A, %B %-d, %Y')} · "
                    "**Timezone:** America/New_York  "
                ),
                f"**Generated:** {render_time.isoformat()}  ",
                (
                    "**Scope:** one file for ramp capacity, buyer liquidity, and "
                    "mandatory calls. Routine follow-up stays autonomous."
                ),
            ]
        ),
        render_ramp_section(ramp_snapshot),
        render_buyer_section(coverage),
        render_call_sheet_section(state_path, day),
    ]
    rendered = "\n\n".join(sections).rstrip() + "\n"
    destination = state_path / f"morning_ops_{day.isoformat()}.md"
    atomic_write_text(destination, rendered)
    return rendered


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render the single daily morning operations command file."
    )
    parser.add_argument("--state-dir", default="state", help="State directory")
    parser.add_argument("--date", required=True, help="Market date, YYYY-MM-DD")
    parser.add_argument(
        "--ramp-db",
        default=None,
        help="Optional WorkspacePoolRamp SQLite path override",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        day = _coerce_date(args.date)
        rendered = render_morning_ops(
            day,
            state_dir=args.state_dir,
            ramp_db=args.ramp_db,
        )
    except (OSError, ValueError) as exc:
        print(f"render_morning_ops: {exc}", file=sys.stderr)
        return 1
    destination = Path(args.state_dir) / f"morning_ops_{day.isoformat()}.md"
    print(destination)
    if not rendered:
        return 1
    return 0


# Friendly aliases for small integration hooks.
build_morning_ops = render_morning_ops
render_daily_ops = render_morning_ops


# ---------------------------------------------------------------------------
# Embedded synthetic pytest suite.  No real people, addresses, domains,
# credentials, or telephone numbers are used.
# ---------------------------------------------------------------------------


def _write_buyers(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "buyers": [
                    {
                        "market": "Cincinnati",
                        "company": "Synthetic Maple LLC",
                        "role": "Cash Buyer",
                        "is_jv": False,
                        "channel_status": "email_ready",
                        "email": "buyer@example.test",
                        "target_zips": ["45202", "45203"],
                    },
                    {
                        "market": "Cincinnati",
                        "company": "Synthetic Buckeye JV",
                        "role": "JV Desk",
                        "is_jv": True,
                        "channel_status": "email_ready",
                        "email": "jv@example.test",
                        "target_zips": ["45202"],
                    },
                    {
                        "market": "Indianapolis",
                        "company": "Synthetic Phone Buyer",
                        "role": "Cash Buyer",
                        "is_jv": False,
                        "channel_status": "phone_only",
                        "phone": "+13175550103",
                        "target_zips": ["46204"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )


def test_day_one_missing_state_is_graceful(tmp_path):
    state_dir = tmp_path / "state"
    rendered = render_morning_ops("2026-12-03", state_dir=state_dir)
    destination = state_dir / "morning_ops_2026-12-03.md"
    assert destination.is_file()
    assert rendered == destination.read_text(encoding="utf-8")
    for pool_id in (*(f"pool{index}" for index in range(1, 11)), "primary"):
        assert f"| {pool_id} |" in rendered
    assert "Ramp DB" in rendered and "not initialized" in rendered
    assert "Buyer state" in rendered and "not initialized" in rendered
    assert "No mandatory calls" in rendered
    assert not (state_dir / "workspace_pool_ramp.db").exists()


def test_ramp_capacity_and_buyer_zip_coverage(tmp_path):
    from engine.workspace_pool_ramp import WorkspacePoolRamp

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    fixed_now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    WorkspacePoolRamp(state_dir / "workspace_pool_ramp.db", clock=lambda: fixed_now)
    _write_buyers(state_dir / "verified_buyers.json")

    rendered = render_morning_ops(
        "2026-12-03",
        state_dir=state_dir,
        now=fixed_now,
    )
    assert "| pool5 |" in rendered
    assert "| pool10 |" in rendered
    assert "| primary |" in rendered
    assert "**Total portfolio send ceiling:** 208" in rendered
    assert "| Cincinnati | 2 | 1 | 0 | 1 | 1 | 0 |" in rendered
    assert "| Cincinnati | 45202 | 1 | 1 | 2 |" in rendered
    assert "| Indianapolis | 46204 | 0 | 0 | 1 |" in rendered


def test_call_sheet_is_embedded_without_second_markdown(tmp_path):
    from decimal import Decimal

    from engine.call_queue import CallCandidate, CallQueueStore, CallReason, DealMath

    state_dir = tmp_path / "state"
    fixed_now = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)
    store = CallQueueStore(state_dir, clock=lambda: fixed_now)
    candidate = CallCandidate(
        deal_id="SYNTHETIC-001",
        phone="202-555-0101",
        contact_name="Synthetic Seller",
        property_address="Synthetic Parcel 001, Cincinnati, OH 45202",
        reason=CallReason.PHONE_REQUESTED,
        estimated_fee=Decimal(12000),
        probability_of_close=Decimal("0.50"),
        deal_math=DealMath(
            arv=Decimal(200000),
            repairs=Decimal(30000),
            buyer_costs=Decimal(10000),
            target_assignment_fee=Decimal(12000),
            seller_price=Decimal(110000),
        ),
        created_at=fixed_now,
        queue_date="2026-12-03",
        missing_facts=("Synthetic roof age",),
        script_context={
            "sender_name": "Synthetic Operator",
            "sender_legal_name": "Synthetic Acquisitions LLC",
            "missing_fact_question": "What is the documented synthetic roof age?",
        },
    )
    store.enqueue(candidate)

    rendered = render_morning_ops(
        "2026-12-03",
        state_dir=state_dir,
        now=fixed_now,
    )
    assert "+12025550101" in rendered
    assert "MAX ALLOWABLE OFFER" in rendered
    assert "Synthetic roof age" in rendered
    assert "What is the documented synthetic roof age?" in rendered
    assert "Word-for-word script" in rendered
    assert not (state_dir / "daily_call_sheet_2026-12-03.md").exists()
    assert (state_dir / "morning_ops_2026-12-03.md").is_file()


def test_malformed_optional_state_does_not_crash(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "verified_buyers.json").write_text("{not json", encoding="utf-8")
    (state_dir / "workspace_pool_ramp.db").write_text("not sqlite", encoding="utf-8")
    rendered = render_morning_ops("2026-12-03", state_dir=state_dir)
    assert "could not be read" in rendered
    assert "Morning Ops Command File" in rendered


if __name__ == "__main__":
    raise SystemExit(main())
