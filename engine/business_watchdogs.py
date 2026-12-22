"""Independent business-outcome watchdogs (v8.3.1).

Health checks that only prove a process is running are not enough: the December 21 report showed every service active
while no fresh lead, no provider-confirmed SMS and no hourly digest existed. These watchdogs read outcomes the business
actually needs, from the same state the sender and digest use:

  * provider-confirmed outbound SMS in the last 24 hours (outbox status sent/delivered, never "queued")
  * fresh never-contacted lead inventory (engine.supply_continuity)
  * unanswered inbound count and its age (the [UNANSWERED] count file)
  * queue age for the oldest unsent lead
  * pending approvals, including the oldest age and how many exceed four hours
  * last hourly desk-digest heartbeat
  * reply-engine / LLM shadow mode while approvals are pending

Every finding names its evidence and a threshold. Missing/unreadable evidence is reported as unknown, never as zero,
so a broken reader cannot look healthy. This module does not send outreach, alter approvals or change modes.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

EMAIL_SENDS_MIN_24H = int(os.environ.get("WATCHDOG_EMAIL_SENDS_MIN", "1"))
PROVIDER_SENDS_MIN_24H = int(os.environ.get("WATCHDOG_PROVIDER_SENDS_MIN", "1"))
UNANSWERED_MAX = int(os.environ.get("WATCHDOG_UNANSWERED_MAX", "0"))
QUEUE_AGE_MAX_HOURS = float(os.environ.get("WATCHDOG_QUEUE_AGE_HOURS", "48"))
APPROVAL_MAX_HOURS = float(os.environ.get("WATCHDOG_APPROVAL_HOURS", "4"))
DIGEST_MAX_MINUTES = float(os.environ.get("WATCHDOG_DIGEST_MINUTES", "90"))
FRESH_MIN = int(os.environ.get("WATCHDOG_FRESH_MIN", "1"))
DELIVERED_STATUSES = {"sent", "delivered", "accepted", "submitted"}
SEVERITY_RANK = {"unknown": 1, "warning": 2, "critical": 3}


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def finding(key: str, severity: str, value: Any, threshold: Any, evidence: str) -> dict[str, Any]:
    return {"key": key, "severity": severity, "value": value, "threshold": threshold, "evidence": evidence}


def evaluate(snapshot: Mapping[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """Pure outcome evaluation. Unknown (None) values produce an `unknown` finding, not a pass."""
    now = _now(now)
    out: list[dict[str, Any]] = []

    sends = snapshot.get("provider_sends_24h")
    if sends is None:
        out.append(finding("provider_sends", "unknown", None, PROVIDER_SENDS_MIN_24H, "SMS outbox unreadable"))
    elif int(sends) < PROVIDER_SENDS_MIN_24H:
        out.append(finding("provider_sends", "critical", int(sends), PROVIDER_SENDS_MIN_24H,
                           "no provider-confirmed outbound SMS in 24 hours"))

    if "email_sends_24h" in snapshot:
        email_sends = snapshot.get("email_sends_24h")
        if email_sends is None:
            out.append(finding("provider_email_sends", "unknown", None, EMAIL_SENDS_MIN_24H, "email send ledger unreadable"))
        elif int(email_sends) < EMAIL_SENDS_MIN_24H:
            out.append(finding("provider_email_sends", "critical", int(email_sends), EMAIL_SENDS_MIN_24H,
                               "no SMTP-accepted outbound email in 24 hours"))

    fresh = snapshot.get("fresh_leads")
    if fresh is None:
        out.append(finding("fresh_leads", "unknown", None, FRESH_MIN, "lead queue unreadable"))
    elif int(fresh) < FRESH_MIN:
        out.append(finding("fresh_leads", "critical", int(fresh), FRESH_MIN,
                           "zero fresh never-contacted leads while capacity exists"))

    unanswered = snapshot.get("unanswered")
    if unanswered is None:
        out.append(finding("unanswered", "unknown", None, UNANSWERED_MAX, "unanswered count state unreadable"))
    elif int(unanswered) > UNANSWERED_MAX:
        age = snapshot.get("unanswered_age_min")
        out.append(finding("unanswered", "warning" if (age or 0) < 120 else "critical", int(unanswered), UNANSWERED_MAX,
                           f"unanswered inbound count is {unanswered}; count file age {age} min"))

    age = snapshot.get("queue_age_hours")
    if "queue_age_hours" in snapshot:
        if age is None:
            out.append(finding("queue_age", "unknown", None, QUEUE_AGE_MAX_HOURS, "queue age unreadable"))
        elif float(age) > QUEUE_AGE_MAX_HOURS:
            out.append(finding("queue_age", "warning", float(age), QUEUE_AGE_MAX_HOURS,
                               "oldest unsent lead is older than the freshness window"))

    pending = snapshot.get("pending_approvals")
    old = snapshot.get("oldest_approval_hours")
    if pending is None:
        out.append(finding("approval_age", "unknown", None, APPROVAL_MAX_HOURS, "approval queue unreadable"))
    elif int(pending) > 0 and old is None:
        out.append(finding("approval_age", "unknown", None, APPROVAL_MAX_HOURS,
                           f"{pending} approvals pending; oldest age unreadable"))
    elif int(pending) > 0 and float(old) > APPROVAL_MAX_HOURS:
        out.append(finding("approval_age", "critical" if float(old) >= 8 else "warning", float(old), APPROVAL_MAX_HOURS,
                           f"{pending} approvals pending; oldest is {old} hours old"))

    digest_age = snapshot.get("digest_age_min")
    if digest_age is None:
        out.append(finding("digest", "unknown", None, DIGEST_MAX_MINUTES, "desk-digest state unreadable"))
    elif float(digest_age) > DIGEST_MAX_MINUTES:
        out.append(finding("digest", "warning", float(digest_age), DIGEST_MAX_MINUTES,
                           "hourly desk digest has not recorded a run inside the window"))

    mode = str(snapshot.get("reply_mode") or "").strip().lower()
    llm = str(snapshot.get("llm_mode") or "").strip().lower()
    if pending is not None and int(pending) > 0 and ("shadow" in mode or "shadow" in llm):
        out.append(finding("shadow_pipeline", "warning", {"reply": mode, "llm": llm}, "live/approved",
                           "approvals are waiting while the reply or LLM engine is in shadow mode"))
    return out


def _sms_provider_sends(now: datetime) -> int | None:
    """Count distinct provider-accepted/delivered outbound SMS in the last 24h across real ledger tables.

    Checks `desk_sms` (active campaign sender), `outbound` (SMSGateway ledger) and `outbox` (queued/legacy table),
    deduplicating by provider message ID and excluding any ID whose receipt failed delivery. Returns None when the
    database is missing/unreadable or contains none of those tables (unknown, never zero).
    """
    from engine import sms_transport
    path = Path(sms_transport.root()) / "sms_compliance.db"
    if not path.exists():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not (tables & {"desk_sms", "outbound", "outbox"}):
            return None
        since_dt = now - timedelta(hours=24)
        since_iso = since_dt.isoformat()
        since_ts = since_dt.timestamp()
        marks = ",".join("?" for _ in DELIVERED_STATUSES)
        statuses = tuple(sorted(DELIVERED_STATUSES))
        failed_ids: set[str] = set()
        if "desk_sms_receipt" in tables:
            rcols = {r[1] for r in con.execute("PRAGMA table_info(desk_sms_receipt)")}
            if {"provider_id", "status"} <= rcols:
                for (pid,) in con.execute(
                    "SELECT DISTINCT provider_id FROM desk_sms_receipt "
                    "WHERE status IN ('sending_failed','delivery_failed','failed') AND COALESCE(provider_id,'')!=''"
                ):
                    failed_ids.add(str(pid))
        seen_ids: set[str] = set()
        anon_count = 0
        saw_source = False
        if "desk_sms" in tables:
            dcols = {r[1] for r in con.execute("PRAGMA table_info(desk_sms)")}
            if {"status", "at", "provider_id"} <= dcols:
                saw_source = True
                for (pid,) in con.execute(
                    f"SELECT provider_id FROM desk_sms WHERE status IN ({marks}) AND at>=? AND COALESCE(provider_id,'')!=''",
                    (*statuses, since_ts),
                ):
                    if str(pid) not in failed_ids:
                        seen_ids.add(str(pid))
        if "outbound" in tables:
            ocols = {r[1] for r in con.execute("PRAGMA table_info(outbound)")}
            stamp = "updated_at" if "updated_at" in ocols else ("created_at" if "created_at" in ocols else "")
            if stamp and {"status", "provider_message_id"} <= ocols:
                saw_source = True
                for (pid,) in con.execute(
                    f"SELECT provider_message_id FROM outbound WHERE status IN ({marks}) AND {stamp}>=? "
                    "AND COALESCE(provider_message_id,'')!=''",
                    (*statuses, since_iso),
                ):
                    if str(pid) not in failed_ids:
                        seen_ids.add(str(pid))
        if "outbox" in tables:
            cols = {r[1] for r in con.execute("PRAGMA table_info(outbox)")}
            stamp = "updated_at" if "updated_at" in cols else ("created_at" if "created_at" in cols else "")
            if stamp and "status" in cols:
                saw_source = True
                if "provider_message_id" in cols:
                    for (pid,) in con.execute(
                        f"SELECT provider_message_id FROM outbox WHERE status IN ({marks}) AND {stamp}>=?",
                        (*statuses, since_iso),
                    ):
                        if pid:
                            if str(pid) not in failed_ids:
                                seen_ids.add(str(pid))
                        else:
                            anon_count += 1
                else:
                    row = con.execute(
                        f"SELECT COUNT(*) FROM outbox WHERE status IN ({marks}) AND {stamp}>=?",
                        (*statuses, since_iso),
                    ).fetchone()
                    anon_count += int(row[0] if row else 0)
        if not saw_source:
            return None
        return len(seen_ids) + anon_count
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _email_provider_sends(now: datetime) -> int | None:
    """Count distinct SMTP-accepted/sent/delivered outbound emails in the last 24h from national_send_state.json.

    Never counts drafts, queued, sending, or failed rows. Returns None when the send state is missing/unreadable.
    """
    from engine import desk_state
    candidates = [
        Path(os.environ["NATIONAL_SEND_STATE"]) if os.environ.get("NATIONAL_SEND_STATE") else None,
        Path(desk_state.directory()).parent / "data" / "overnight_drops" / "national_send_state.json",
        Path(desk_state.directory()) / "national_send_state.json",
    ]
    path = next((p for p in candidates if p is not None and p.exists()), None)
    if path is None:
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping):
            return None
        rows = doc.get("sends")
        if not isinstance(rows, list):
            return None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    since_dt = now - timedelta(hours=24)
    seen_ids: set[str] = set()
    anon_count = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("status") or "").strip().lower()
        if status not in DELIVERED_STATUSES:
            continue
        when = _parse(row.get("timestamp") or row.get("sent_at") or row.get("at"))
        if when is None or when < since_dt or when > now + timedelta(minutes=5):
            continue
        mid = str(row.get("message_id") or "").strip()
        if mid:
            seen_ids.add(mid)
        else:
            anon_count += 1
    return len(seen_ids) + anon_count


def _approvals(now: datetime) -> tuple[int | None, float | None]:
    try:
        from engine import auto_negotiator
        items = auto_negotiator.load_approvals().get("items") or []
    except Exception:                                                   # noqa: BLE001 - unreadable is unknown
        return None, None
    pending = [i for i in items if isinstance(i, Mapping) and i.get("status") == "pending"]
    ages: list[float] = []
    for item in pending:
        when = _parse(item.get("created") or item.get("date"))
        if when:
            ages.append((now - when).total_seconds() / 3600)
    return len(pending), (round(max(ages), 1) if ages else None)


def _modes() -> tuple[str, str]:
    try:
        from engine import auto_negotiator
        ctl = auto_negotiator.control()
        return str(ctl.get("mode") or ""), str(ctl.get("llm_mode") or "")
    except Exception:                                                   # noqa: BLE001
        return "", ""


def collect(now: datetime | None = None) -> dict[str, Any]:
    """Read the real production state for `evaluate`; any unreadable source stays None."""
    from engine import desk_state, desk_digest, supply_continuity
    now = _now(now)
    inv = supply_continuity.inventory(now=now)
    unanswered = age_min = None
    try:
        count = json.loads((Path(desk_state.directory()) / "unanswered_count.json").read_text(encoding="utf-8"))
        unanswered = int(count.get("count"))
        when = _parse(count.get("at"))
        age_min = round((now - when).total_seconds() / 60, 1) if when else None
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    pending, oldest = _approvals(now)
    digest_age = None
    try:
        last = json.loads(desk_digest._state_path().read_text(encoding="utf-8")).get("last")
        when = _parse(last)
        digest_age = round((now - when).total_seconds() / 60, 1) if when else None
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    reply_mode, llm_mode = _modes()
    return {"provider_sends_24h": _sms_provider_sends(now), "email_sends_24h": _email_provider_sends(now),
            "fresh_leads": inv.get("fresh"),
            "queue_age_hours": inv.get("oldest_queued_hours"), "unanswered": unanswered,
            "unanswered_age_min": age_min, "pending_approvals": pending, "oldest_approval_hours": oldest,
            "digest_age_min": digest_age, "reply_mode": reply_mode, "llm_mode": llm_mode}


def _active_map(value: Any) -> dict[str, str]:
    """Read the active findings from current or legacy state; JSON lists are not compared as tuples."""
    out: dict[str, str] = {}
    if isinstance(value, Mapping):
        for key, severity in value.items():
            key, severity = str(key), str(severity)
            if key and severity in SEVERITY_RANK:
                out[key] = severity
    elif isinstance(value, list):
        for row in value:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                key, severity = str(row[0]), str(row[1])
                if key and severity in SEVERITY_RANK:
                    out[key] = severity
    return out


def reconcile_state(previous: Mapping[str, Any] | None, findings: Iterable[Mapping[str, Any]]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """One deterministic transition: new, escalated and recovered findings; de-escalation changes state silently.

    The state is keyed by finding name and always stores the current highest severity as a plain string, so a JSON
    round-trip cannot make the same alarm look new. A key leaves `active` only after its recovery has been emitted once.
    """
    previous = previous if isinstance(previous, Mapping) else {}
    before = _active_map(previous.get("active"))
    if not before:
        before = _active_map(previous.get("signature"))
    current: dict[str, str] = {}
    detail: dict[str, Mapping[str, Any]] = {}
    for item in findings:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip()
        severity = str(item.get("severity") or "").strip()
        if not key or severity not in SEVERITY_RANK:
            continue
        if key not in current or SEVERITY_RANK[severity] > SEVERITY_RANK[current[key]]:
            current[key] = severity
            detail[key] = item
    events: list[dict[str, Any]] = []
    for key in sorted(current):
        severity = current[key]
        old = before.get(key)
        if old is None:
            events.append({"event": "new", "key": key, "severity": severity, "finding": dict(detail[key])})
        elif SEVERITY_RANK[severity] > SEVERITY_RANK.get(old, 0):
            events.append({"event": "escalated", "key": key, "severity": severity, "previous": old,
                           "finding": dict(detail[key])})
    for key in sorted(set(before) - set(current)):
        events.append({"event": "recovered", "key": key, "previous": before[key]})
    return current, events


def run(now: datetime | None = None, *, dry: bool = False) -> dict[str, Any]:
    """Collect, evaluate and (unless dry) alert only for new, escalated or recovered findings."""
    from engine import desk_alerts, desk_state
    now = _now(now)
    snap = collect(now)
    findings = evaluate(snap, now)
    out = {"snapshot": snap, "findings": findings, "alerted": False, "events": []}
    if dry:
        return out
    state_path = Path(desk_state.directory()) / "business_watchdogs.json"
    state = desk_state.read(state_path, {})
    active, events = reconcile_state(state, findings)
    out["events"] = events
    severities = {str(item.get("severity") or "") for item in findings if isinstance(item, Mapping)}
    overall = ("critical" if "critical" in severities else "unknown" if "unknown" in severities
               else "warning" if severities else "ok")
    stamp = now.isoformat()
    state.update(
        active=active,
        checked_at=stamp,
        updated_at=stamp,
        status=overall,
        findings=[dict(f) for f in findings if isinstance(f, Mapping)],
        snapshot=dict(snap),
    )
    state.pop("signature", None)
    if not events:
        desk_state.atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
        return out
    lines: list[str] = []
    for event in events:
        if event["event"] == "recovered":
            lines.append(f"- RECOVERED {event['key']}: the previous {str(event['previous']).upper()} finding is no longer measured")
            continue
        item = event["finding"]
        label = "NEW" if event["event"] == "new" else f"ESCALATED from {str(event['previous']).upper()}"
        lines.append(f"- {label} {item['severity'].upper()} {item['key']}: {item['value']} "
                     f"(threshold {item['threshold']}) - {item['evidence']}")
    desk_alerts.emit("BUSINESS-WATCH", f"{len(events)} outcome change(s)",
                     "Independent business-outcome watchdog. These are measured from provider/queue state, not from process liveness.\n\n"
                     + "\n".join(lines) + "\n\nNo outreach, approval or mode was changed by this check.\n")
    state.update(last_alert_at=stamp, last_events=events[-20:])
    desk_state.atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    out["alerted"] = True
    return out


def tick(now: datetime | None = None) -> None:
    """RUNNER_HOOKS["business_watchdogs"]: measure outcomes and alert only on a new or escalated finding."""
    run(now)


RUNNER_HOOKS = {"business_watchdogs": tick}
