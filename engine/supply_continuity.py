"""Supply continuity: keep the authorized lead queue stocked and expose starvation early (v8.3.1).

The December 21 incident had 255 cold e-mails/day of configured capacity and a 1,200 reserve target, but zero fresh
never-contacted leads. The existing refill engine owns ingestion, contact lookup and buyer matching; what was missing
was a continuous, observable controller that (a) measures the real queue instead of assuming it is stocked, (b) asks
the existing authorized refill path to replenish when the measured depth is short, and (c) fails over between sources
without one broken source stopping the rest.

This module never invents a lead, a contact or a buyer. It reads the queue the sender reads, counts only records with a
real recipient and no send on record, and calls the existing refill hook (which already enforces provider budgets,
contact rules and the queue lock). A missing or unreadable queue reports None, never zero.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

TARGET = int(os.environ.get("SUPPLY_RESERVE_TARGET", "1200"))
LOW_WATER = float(os.environ.get("SUPPLY_LOW_WATER", "0.25"))          # refill below 25% of target
MIN_REFILL_MINUTES = int(os.environ.get("SUPPLY_REFILL_MINUTES", "60"))
MAX_REFILL_MINUTES = int(os.environ.get("SUPPLY_MAX_REFILL_MINUTES", "360"))
SOURCE_COOLDOWN_MINUTES = int(os.environ.get("SUPPLY_SOURCE_COOLDOWN", "30"))
SENT_STATUSES = {"sent", "delivered", "contacted", "emailed", "texted"}
DEAD_STATUSES = {"dead", "closed", "stopped", "suppressed", "bounced", "expired", "rejected", "upgraded", "skipped"}
NON_FRESH_STATUS_PREFIXES = ("held", "skipped", "human_", "manual", "pending_review", "unknown", "quarantin", "block")


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _rows(doc: Any) -> list[dict[str, Any]]:
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)]
    if isinstance(doc, Mapping):
        for key in ("items", "deals", "queue", "rows"):
            if isinstance(doc.get(key), list):
                return [r for r in doc[key] if isinstance(r, dict)]
    return []


def _matches_rule(row: Mapping[str, Any], rules: Iterable[Any]) -> bool:
    hay = " ".join(str(row.get(k) or "") for k in ("id", "street", "address", "to", "email")).casefold()
    rid = str(row.get("id") or "").casefold()
    to = str(row.get("to") or row.get("email") or "").casefold()
    for rule in rules:
        token = str(rule or "").strip().casefold()
        if not token:
            continue
        if token == rid or token == to or token in hay:
            return True
    return False


def _freshness_max_age_hours() -> float:
    try:
        return float(os.environ.get("FRESHNESS_MAX_AGE_HOURS", "72"))
    except (TypeError, ValueError):
        return 72.0


def stage_path() -> Path:
    """Measure the real email acquisition queue that drives `national_autopilot`, never the SMS copy-paste queue."""
    env_override = os.environ.get("NATIONAL_AUTOPILOT_QUEUE")
    if env_override:
        return Path(env_override)
    return Path(__file__).resolve().parents[1] / "data" / "overnight_drops" / "national_send_queue.json"


def _contact_key(row: Mapping[str, Any]) -> str:
    """A non-reversible stable identity for comparing eligible contacts across two measurements."""
    raw = str(row.get("to") or row.get("email") or row.get("phone") or "").strip().casefold()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20] if raw else ""


def _non_fresh_status(status: str) -> bool:
    return bool(status) and (status in DEAD_STATUSES or any(status.startswith(p) for p in NON_FRESH_STATUS_PREFIXES))


def _load_sender_history(queue_path: Path) -> tuple[set[str], set[str], set[str]]:
    """Return (sent_ids, sent_emails, suppressed_emails) from sibling `national_send_state.json` if present."""
    state_file = queue_path.with_name("national_send_state.json")
    if not state_file.exists():
        return set(), set(), set()
    try:
        st = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set(), set()
    if not isinstance(st, Mapping):
        return set(), set(), set()
    sent_ids: set[str] = set()
    sent_emails: set[str] = set()
    for s in (st.get("sends") or ()):
        if not isinstance(s, Mapping):
            continue
        if sid := str(s.get("item") or "").strip():
            sent_ids.add(sid)
        if addr := str(s.get("to") or s.get("email") or "").strip().casefold():
            sent_emails.add(addr)
    suppressed: set[str] = {str(x).strip().casefold() for x in (st.get("do_not_contact") or ()) if str(x).strip()}
    bounced = st.get("bounced")
    if isinstance(bounced, Mapping):
        suppressed.update(str(k).strip().casefold() for k in bounced.keys() if str(k).strip())
    elif isinstance(bounced, list):
        suppressed.update(str(k).strip().casefold() for k in bounced if str(k).strip())
    return sent_ids, sent_emails, suppressed


def inventory(path: Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Measure the queue the sender reads: total, fresh never-contacted, contacted, held, freshness_held and unreadable.

    Only records with a usable recipient, no send on record, no operator/skip/hand/non-fresh hold and (when the queue
    enforces freshness) a fresh active listing check count as `fresh`. Unknown/unreadable queues report `fresh=None`.
    """
    now = _now(now)
    path = path or stage_path()
    try:
        with path.open(encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {"path": str(path), "readable": False, "known": False, "total": None, "fresh": None,
                "contacted": None, "held": None, "freshness_held": None, "skipped": None,
                "target": TARGET, "deficit": None, "oldest_queued_hours": None, "fresh_keys": []}
    rows = _rows(doc)
    skip_rules = list(doc.get("skip") or ()) if isinstance(doc, Mapping) else []
    hold_rules = list(doc.get("hold") or ()) if isinstance(doc, Mapping) else []
    alt_rules = list(doc.get("use_alternates") or ()) if isinstance(doc, Mapping) else []
    doc_freshness = doc.get("document_freshness") if isinstance(doc, Mapping) and isinstance(doc.get("document_freshness"), Mapping) else {}
    required_day = str(doc.get("freshness_required_on") or "") if isinstance(doc, Mapping) else ""
    max_age_h = _freshness_max_age_hours()
    sent_ids, sent_emails, suppressed = _load_sender_history(path)
    fresh = contacted = held = freshness_held = skipped = 0
    fresh_keys: set[str] = set()
    oldest: datetime | None = None
    for row in rows:
        status = str(row.get("status") or "").strip().lower()
        rid = str(row.get("id") or "").strip()
        recipient = str(row.get("to") or row.get("email") or row.get("phone") or "").strip()
        addr = str(row.get("to") or row.get("email") or "").strip().casefold()
        if _non_fresh_status(status) or (skip_rules and _matches_rule(row, skip_rules)) or (addr and addr in suppressed):
            skipped += 1
            continue
        if row.get("alternate") and not (alt_rules and _matches_rule(row, alt_rules)):
            skipped += 1
            continue
        contacted_here = (status in SENT_STATUSES or bool(row.get("sent_at") or row.get("contacted_at")
                                                          or row.get("last_contacted_at") or row.get("message_id"))
                          or (rid and rid in sent_ids) or (addr and addr in sent_emails))
        if contacted_here:
            contacted += 1
            continue
        if not recipient:
            continue
        if row.get("held") or row.get("hand_only") or (hold_rules and _matches_rule(row, hold_rules)):
            held += 1
            continue
        if row.get("freshness_hold"):
            freshness_held += 1
            continue
        if required_day:
            checked_raw = row.get("freshness_checked") or row.get("source_observed_at")
            if not checked_raw and doc_freshness and row.get("street") and row.get("state"):
                try:
                    from engine.deal_ledger import identifier
                    checked_raw = (doc_freshness.get(identifier(str(row["street"]), str(row["state"]))) or {}).get("freshness_checked")
                except Exception:                                       # noqa: BLE001 - fail closed into freshness_held
                    checked_raw = None
            checked = _parse(checked_raw)
            if max_age_h > 0:
                if not checked or (now - checked) > timedelta(hours=max_age_h):
                    freshness_held += 1
                    continue
            elif not checked or checked.date().isoformat() < required_day:
                freshness_held += 1
                continue
        fresh += 1
        if key := _contact_key(row):
            fresh_keys.add(key)
        added = _parse(row.get("added") or row.get("created") or row.get("created_at"))
        if added and (oldest is None or added < oldest):
            oldest = added
    return {"path": str(path), "readable": True, "known": True, "total": len(rows), "fresh": fresh,
            "contacted": contacted, "held": held, "freshness_held": freshness_held, "skipped": skipped,
            "target": TARGET, "deficit": max(0, TARGET - fresh),
            "oldest_queued_hours": round((now - oldest).total_seconds() / 3600, 1) if oldest else None,
            "fresh_keys": sorted(fresh_keys)}


def inventory_known(report: Mapping[str, Any]) -> bool:
    """True only when the queue was read and an actual eligible count exists."""
    return bool(report.get("readable") is True and report.get("known") is not False
                and report.get("fresh") is not None)


def inventory_status(report: Mapping[str, Any]) -> str:
    """`ok` / `low` / `critical` for a real measurement; `unknown` when inventory cannot be measured."""
    if not inventory_known(report):
        return "unknown"
    fresh = float(report["fresh"])
    if TARGET > 0 and fresh < max(1.0, TARGET * LOW_WATER):
        return "critical"
    if TARGET > 0 and fresh < TARGET:
        return "low"
    return "ok"


def inventory_is_healthy(report: Mapping[str, Any]) -> bool:
    """An unavailable queue is never healthy; only a known measurement at or above target is."""
    return inventory_status(report) == "ok"


def needs_refill(report: Mapping[str, Any]) -> bool:
    """A readable queue below the low-water mark needs the existing authorized refill path."""
    return bool(inventory_known(report) and float(report["fresh"]) < max(1.0, TARGET * LOW_WATER))


def retry_minutes(empty_streak: int) -> int:
    """Bounded exponential backoff after successful refills that produced no genuinely new eligible contact.

    The first empty success retries at the normal interval, then 2x, 4x and so on, capped. A measurement that rises, or
    a queue that reaches its target, resets the streak, so a recovering source is never delayed by old failures.
    """
    try:
        streak = max(0, int(empty_streak))
    except (TypeError, ValueError):
        streak = 0
    minutes = MIN_REFILL_MINUTES * (2 ** min(streak, 8))
    return max(1, min(MAX_REFILL_MINUTES, minutes))


def order_sources(sources: Iterable[Mapping[str, Any]], now: datetime | None = None) -> list[Mapping[str, Any]]:
    """Source-level failover order: closed circuits last, then the longest since last success.

    `sources` carry `name`, optional `enabled`, `failures`, `open_until`, `last_success`. A source whose circuit is
    open is not attempted; the others are tried in the caller's order. No source is disabled permanently by failures:
    a cooled-down source is eligible again, so one provider outage cannot starve the desk forever.
    """
    now = _now(now)
    open_: list[Mapping[str, Any]] = []
    live: list[Mapping[str, Any]] = []
    for source in sources:
        if not isinstance(source, Mapping) or source.get("enabled") is False:
            continue
        until = _parse(source.get("open_until"))
        (open_ if until and until > now else live).append(source)
    return live + open_


def pull_with_failover(sources: Iterable[Mapping[str, Any]], pull: Callable[[Mapping[str, Any]], Any],
                       now: datetime | None = None) -> dict[str, Any]:
    """Try each healthy source in order until one returns data; never raises on one source's failure."""
    now = _now(now)
    errors: list[dict[str, str]] = []
    for source in order_sources(sources, now):
        until = _parse(source.get("open_until"))
        if until and until > now:
            continue
        try:
            got = pull(source)
        except Exception as exc:                                        # noqa: BLE001 - fail over to the next source
            errors.append({"source": str(source.get("name") or ""), "error": type(exc).__name__})
            continue
        if got:
            return {"ok": True, "source": source, "result": got, "errors": errors}
        errors.append({"source": str(source.get("name") or ""), "error": "empty"})
    return {"ok": False, "source": None, "result": None, "errors": errors}


def _refill(now: datetime) -> Any:
    from engine import free_lead_sourcing
    return free_lead_sourcing.run_queue_refill_hook(now)


def tick(now: datetime | None = None, *, dry: bool = False, refill: Callable[[datetime], Any] | None = None,
         path: Path | None = None) -> dict[str, Any]:
    """Measure inventory and, when short and due, run the existing authorized refill once.

    The state file records the measurement and the last attempt, so a permanently short queue cannot turn into a
    refill every few minutes. A refill exception is recorded and alerted; it never stops the sender or the other hooks.
    """
    from engine import desk_state
    now = _now(now)
    report = inventory(path, now=now)
    out = {"inventory": report, "status": inventory_status(report), "refilled": False, "attempted": False,
           "refill_effective": False, "new_contacts": None, "error": ""}
    if dry:
        return out
    state_path = Path(desk_state.directory()) / "supply_continuity.json"
    state = desk_state.read(state_path, {})
    if not inventory_known(report):
        # An unreadable measurement is unknown, never healthy and never a reason to claim an empty queue.
        state.update(last_report=report, last_report_at=now.isoformat(), last_status="unknown",
                     last_error=state.get("last_error") or "", inventory_known=False)
        desk_state.atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
        return out
    state["inventory_known"] = True
    last = _parse(state.get("last_attempt"))
    delay = retry_minutes(state.get("empty_streak") or 0)
    due = last is None or now - last >= timedelta(minutes=delay)
    out["next_attempt_minutes"] = delay
    if not needs_refill(report) or not due:
        if not needs_refill(report):
            state["empty_streak"] = 0
        state.update(last_report=report, last_report_at=now.isoformat(), last_status=inventory_status(report))
        desk_state.atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
        return out
    started_fresh = int(report["fresh"])
    out["refilled"] = out["attempted"] = True
    try:
        result = (refill or _refill)(now)
        out["result"] = result
        after = inventory(path, now=now)
        out["after"] = after
        if inventory_known(after):
            before_keys = set(report.get("fresh_keys") or [])
            after_keys = set(after.get("fresh_keys") or [])
            # Identity, not a count delta: a refill that contacts one old lead and adds one new lead still produced one
            # genuinely new eligible contact. A count-only comparison would incorrectly report zero.
            new_contacts = len(after_keys - before_keys) if after_keys or before_keys else max(
                0, int(after["fresh"]) - started_fresh)
            out["new_contacts"] = new_contacts
            out["refill_effective"] = new_contacts > 0
            state["empty_streak"] = 0 if new_contacts > 0 else int(state.get("empty_streak") or 0) + 1
            out["next_attempt_minutes"] = retry_minutes(state["empty_streak"])
        state.update(last_attempt=now.isoformat(), last_error="", last_result=str(result)[:400],
                     last_refill_new_contacts=out["new_contacts"], last_refill_effective=out["refill_effective"])
    except Exception as exc:                                            # noqa: BLE001 - the watchdog records, never crashes the runner
        out["error"] = type(exc).__name__
        state.update(last_attempt=now.isoformat(), last_error=f"{type(exc).__name__}: {exc}"[:400])
        try:
            from engine import desk_alerts
            desk_alerts.emit("SUPPLY-WATCH", f"refill failed: {type(exc).__name__}",
                             f"Fresh never-contacted inventory is {report.get('fresh')} against a target of {TARGET}.\n"
                             f"The authorized refill path raised {type(exc).__name__}. Other hooks continue; check the source "
                             "provider and the refill log before retrying.\n")
        except Exception:                                               # noqa: BLE001 - an alert failure never hides the refill failure
            pass
    state["last_report"] = report
    state["last_report_at"] = now.isoformat()
    state["last_status"] = inventory_status(report)
    desk_state.atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    return out


RUNNER_HOOKS = {"supply_continuity": tick, "supply_continuity_night": tick}
