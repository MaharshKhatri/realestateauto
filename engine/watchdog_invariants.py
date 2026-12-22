"""Shared hourly self-healing invariant alarms for Mac & cloud watchdogs (counts and codes only)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

SMS_MIN_BY_NOON = 15
RULES_SHARE_MAX = 0.40
MIN_SUPPLY_DAYS = 1.5


def _sms_sent_today(sms_db: Path, now: datetime) -> int | None:
    if not sms_db.exists():
        return None
    day = now.astimezone(ET).date().isoformat()
    try:
        con = sqlite3.connect(f"file:{sms_db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(parts), 0) FROM desk_sms WHERE day=? AND status IN ('sent','delivered','accepted','queued','sending')",
                (day,),
            ).fetchone()
            return int((row or [0])[0] or 0)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None


def _sms_blocker(sms_db: Path, orch_status: dict[str, Any]) -> str:
    sms_info = orch_status.get("sms") if isinstance(orch_status.get("sms"), dict) else {}
    if held := sms_info.get("held"):
        return f"orchestrator sms lock held ({held})"
    if not sms_db.exists():
        return "sms_compliance.db missing"
    try:
        con = sqlite3.connect(f"file:{sms_db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT status, COUNT(*) FROM desk_sms GROUP BY status ORDER BY COUNT(*) DESC LIMIT 4"
            ).fetchall()
            if rows:
                return "desk_sms=" + ", ".join(f"{s}:{n}" for s, n in rows)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass
    return "check autonomous-sms journal & Telnyx campaign"


def evaluate_hourly_invariants(
    now: datetime,
    *,
    root: Path | None = None,
    orchestrator_path: Path | None = None,
    sms_db_path: Path | None = None,
    spend_summary: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Return [(problem_key, diagnostic_text)] for critical pipeline flatlines (counts/codes only)."""
    base = root or Path(__file__).resolve().parents[1]
    orch_p = orchestrator_path or (base / "state" / "orchestrator_status.json")
    sms_db = sms_db_path or (base / "data" / "overnight_drops" / "sms_compliance.db")
    if not sms_db.exists() and (alt := base / "state" / "sms_compliance.db").exists():
        sms_db = alt
    now_et = now.astimezone(ET)
    problems: list[tuple[str, str]] = []

    orch: dict[str, Any] = {}
    if orch_p.exists():
        try:
            raw = json.loads(orch_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                orch = raw
        except Exception:  # noqa: BLE001
            orch = {}

    # 1. SMS flatline check: < 15 segments by noon ET during weekdays/cold window
    if 12 <= now_et.hour < 21 and now_et.weekday() < 6:
        sms_used = _sms_sent_today(sms_db, now)
        if sms_used is not None and sms_used < SMS_MIN_BY_NOON:
            why = _sms_blocker(sms_db, orch)
            problems.append((
                "sms-low-noon",
                f"SMS output is only {sms_used} segments by {now_et:%I:%M %p} ET (min {SMS_MIN_BY_NOON}); blocker: {why}",
            ))

    # 2. Rules fallback overuse check: rules > 40% of replies today
    summary = spend_summary
    if summary is None:
        try:
            from engine import ai_spend
            summary = ai_spend.summary(now)
        except Exception:  # noqa: BLE001
            summary = None
    if isinstance(summary, dict):
        src = summary.get("replies_by_source") or {}
        total = sum(int(v or 0) for k, v in src.items() if k != "queue")
        rules_n = int(src.get("rules") or 0)
        if total >= 5 and rules_n / total > RULES_SHARE_MAX:
            pct = round(100.0 * rules_n / total, 1)
            problems.append((
                "rules-overuse",
                f"rules fallback wrote {rules_n}/{total} replies ({pct}% > 40% threshold); policy={summary.get('model_policy')} today=${summary.get('today_usd')}/{summary.get('daily_cap_usd')}",
            ))

    # 3. Fresh email supply check: < 1.5 days
    sup = orch.get("supply") if isinstance(orch.get("supply"), dict) else {}
    if sup and sup.get("days") is not None:
        try:
            days = float(sup["days"])
        except (TypeError, ValueError):
            days = 99.0
        if days < MIN_SUPPLY_DAYS:
            lr = orch.get("last_refill") if isinstance(orch.get("last_refill"), dict) else {}
            reason = lr.get("provider") or lr.get("skipped") or lr.get("error") or f"appended={lr.get('appended', 0)}"
            problems.append((
                "supply-low-1d5",
                f"fresh email supply dropped to {days:.2f} days ({sup.get('eligible', '?')} eligible < {MIN_SUPPLY_DAYS}d target); last_refill={reason}",
            ))

    # 4. Persistent business-outcome watchdog check (24/7): a running daemon must not read OK when outcomes stall,
    # and a missing, corrupt, or stale business_watchdogs.json heartbeat must raise an actionable alarm.
    bw_path = base / "state" / "business_watchdogs.json"
    if not bw_path.exists():
        problems.append(("watchdog-missing", "business_watchdogs.json missing; business outcome monitoring has no heartbeat"))
    else:
        try:
            bw = json.loads(bw_path.read_text(encoding="utf-8"))
            if not isinstance(bw, dict):
                raise ValueError("not a dict")
            raw_stamp = bw.get("checked_at") or bw.get("updated_at")
            checked = datetime.fromisoformat(str(raw_stamp).replace("Z", "+00:00")) if raw_stamp else None
            if checked and checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            if checked is None or (now - checked).total_seconds() > 45 * 60:
                age_txt = "unreadable" if checked is None else f"{int((now - checked).total_seconds() // 60)}m old"
                problems.append(("watchdog-stale", f"business_watchdogs.json last checked {age_txt} (>45m limit)"))
            active = bw.get("active") if isinstance(bw.get("active"), dict) else {}
            for key in ("fresh_leads", "provider_sends", "provider_email_sends", "unanswered", "approval_age"):
                sev = active.get(key)
                if sev in ("critical", "warning", "unknown"):
                    detail = ""
                    for f in bw.get("findings") or []:
                        if isinstance(f, dict) and f.get("key") == key:
                            detail = f" ({f.get('evidence')})"
                            break
                    problems.append((f"outcome-{key}", f"business outcome {key}={sev}{detail}"))
        except Exception as exc:  # noqa: BLE001 - unreadable watchdog state fails loudly
            problems.append(("watchdog-unreadable", f"business_watchdogs.json unreadable ({type(exc).__name__})"))
    return problems
