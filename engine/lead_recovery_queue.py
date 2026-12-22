"""Durable lead recovery queue for realestateauto (v8.3.8).

Closes the structural lead-factory gap where enriched or partially enriched listings parked for missing
sold comps, missing agent contact, temporary source failures, provider outages, underwriting, or buyer
matching were dropped until rediscovered by a future sourcing pass.

Guarantees:
  * Atomic, flock-serialized persistence at `state/lead_recovery_queue.json` (mode 0600).
  * Duplicate protection via canonical property key (`STATE|ZIP5|NORMALIZED_STREET`).
  * Bounded per-reason retries with exponential backoff; permanent rejections are never retried blindly.
  * Event-driven wake-ups (`notify_comps_available(zip5)`, `notify_provider_recovered(provider)`) so
    valid parked records immediately resume when their missing evidence arrives.
  * Never fabricates leads, comps, contacts, prices, or freshness; never bypasses STOP/DNC, quotas,
    or provider permissions.
  * Per-stage counts, permanent rejection counts, and actionable operational alerts.

CLI (safe read-only by default):
    python -m engine.lead_recovery_queue --stats [--json]
    python -m engine.lead_recovery_queue --enqueue-staged [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from engine import desk_state

RECOVERABLE_REASONS = (
    "missing_comps",
    "missing_contact",
    "source_failure",
    "partial_enrichment",
    "awaiting_underwriting",
    "provider_recovered",
    "awaiting_buyer_match",
)

PERMANENT_REASONS = (
    "permanent_suppressed",
    "permanent_not_viable",
    "permanent_blocked_state",
    "permanent_invalid_listing",
    "permanent_max_retries",
    "permanent_duplicate",
)

MAX_ATTEMPTS: dict[str, int] = {
    "missing_comps": 6,
    "missing_contact": 4,
    "source_failure": 5,
    "partial_enrichment": 4,
    "awaiting_underwriting": 3,
    "provider_recovered": 4,
    "awaiting_buyer_match": 3,
}

# Exponential retry schedule in seconds (15m, 1h, 4h, 12h, 24h)
BACKOFF_SECONDS = (900, 3600, 14400, 43200, 86400)
BACKLOG_ALERT_THRESHOLD = int(os.environ.get("LEAD_RECOVERY_ALERT_BACKLOG", "200"))
COMPS_STALL_HOURS = float(os.environ.get("LEAD_RECOVERY_COMPS_STALL_HOURS", "12"))

_THREAD_LOCK = threading.Lock()
_STREET_SUFFIXES = {
    "street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "boulevard": "blvd",
    "lane": "ln", "court": "ct", "place": "pl", "circle": "cir", "terrace": "ter",
    "parkway": "pkwy", "highway": "hwy", "north": "n", "south": "s", "east": "e", "west": "w",
}


def _now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return _now(dt).astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _zip5(value: Any) -> str:
    m = re.search(r"\b(\d{5})\b", str(value or ""))
    return m.group(1) if m else ""


def _norm_street(value: Any) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower())
    tokens = [_STREET_SUFFIXES.get(t, t) for t in text.split() if t]
    return " ".join(tokens)


def canonical_key(candidate: Mapping[str, Any]) -> str:
    """Stable deduplication key for a listing: STATE|ZIP5|NORMALIZED_STREET."""
    state = str(candidate.get("state") or "").strip().upper()
    zip5 = _zip5(candidate.get("zip") or candidate.get("postal_code"))
    street = _norm_street(candidate.get("street") or candidate.get("address"))
    if not street:
        return ""
    return f"{state}|{zip5}|{street}"


def queue_path() -> Path:
    env = os.environ.get("LEAD_RECOVERY_QUEUE_PATH")
    if env:
        return Path(env)
    return Path(desk_state.directory()) / "lead_recovery_queue.json"


def _empty_doc() -> dict[str, Any]:
    return {"version": 1, "items": {}, "stats": {"total_enqueued": 0, "total_eligible": 0, "total_permanent": 0, "total_retries": 0}}


@contextlib.contextmanager
def _file_lock(path: Path):
    lock_path = path.with_suffix(".lock")
    with _THREAD_LOCK:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _load_unlocked(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        return _empty_doc(), False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), dict):
            return _empty_doc(), True
        doc.setdefault("version", 1)
        doc.setdefault("stats", {"total_enqueued": 0, "total_eligible": 0, "total_permanent": 0, "total_retries": 0})
        return doc, False
    except (OSError, ValueError, UnicodeDecodeError):
        return _empty_doc(), True


def _save_unlocked(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _backoff_for(attempts: int) -> int:
    idx = max(0, min(len(BACKOFF_SECONDS) - 1, attempts - 1))
    return BACKOFF_SECONDS[idx]


def _normalize_reason(reason: str) -> str:
    r = str(reason or "").strip().lower()
    mapping = {
        "needs_comps": "missing_comps",
        "no_contact": "missing_contact",
        "unverified": "missing_contact",
        "verifier_unavailable": "provider_recovered",
        "held_back": "provider_recovered",
        "errors": "source_failure",
        "error": "source_failure",
        "blocked": "permanent_suppressed",
        "stopped": "permanent_suppressed",
        "not_viable": "permanent_not_viable",
        "retail": "permanent_not_viable",
        "duplicates": "permanent_duplicate",
        "duplicate": "permanent_duplicate",
    }
    r = mapping.get(r, r)
    if r in RECOVERABLE_REASONS or r in PERMANENT_REASONS or r == "eligible":
        return r
    return "source_failure"


def _merge_candidate(existing: dict[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for k, v in incoming.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        merged[k] = v
    return merged


def enqueue(
    candidate: Mapping[str, Any],
    reason: str,
    *,
    detail: str = "",
    provider: str = "",
    source: str = "",
    now: datetime | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Durably add or update a candidate in the recovery queue without creating duplicates.

    Never resurrects a record already marked `eligible` or `permanent_*` unless it is newly seen
    with a permanent exclusion (permanent wins over recoverable).
    """
    ts = _now(now)
    ts_iso = _iso(ts)
    norm_reason = _normalize_reason(reason)
    key = canonical_key(candidate)
    if not key:
        return {"action": "skipped_no_key", "key": ""}

    p = path or queue_path()
    with _file_lock(p):
        doc, corrupt = _load_unlocked(p)
        items = doc["items"]
        existing = items.get(key)
        is_perm = norm_reason in PERMANENT_REASONS

        if existing is not None:
            cur_status = str(existing.get("status") or "")
            if cur_status in ("eligible", "permanent") and not is_perm:
                return {"action": "kept_" + cur_status, "key": key, "reason": existing.get("reason")}
            existing["candidate"] = _merge_candidate(existing.get("candidate") or {}, candidate)
            existing["updated_at"] = ts_iso
            if detail:
                existing["detail"] = detail[:240]
            if provider:
                existing["blocked_provider"] = provider
            if is_perm:
                existing["status"] = "permanent"
                existing["reason"] = norm_reason
                existing["next_attempt_at"] = None
                existing.setdefault("history", []).append({"at": ts_iso, "event": "permanent", "reason": norm_reason, "detail": detail[:160]})
                doc["stats"]["total_permanent"] = int(doc["stats"].get("total_permanent") or 0) + 1
                action = "rejected_permanent"
            else:
                if existing.get("reason") != norm_reason:
                    existing["reason"] = norm_reason
                    existing["stage"] = norm_reason
                    existing.setdefault("history", []).append({"at": ts_iso, "event": "reparked", "reason": norm_reason, "detail": detail[:160]})
                if not existing.get("next_attempt_at"):
                    existing["next_attempt_at"] = ts_iso
                action = "updated"
            existing["history"] = existing.get("history", [])[-20:]
        else:
            status = "permanent" if is_perm else ("eligible" if norm_reason == "eligible" else "parked")
            next_at = None if status != "parked" else ts_iso
            items[key] = {
                "key": key,
                "zip": _zip5(candidate.get("zip") or candidate.get("postal_code")),
                "state": str(candidate.get("state") or "").strip().upper(),
                "street": str(candidate.get("street") or candidate.get("address") or ""),
                "source": source or str(candidate.get("source") or ""),
                "status": status,
                "stage": norm_reason,
                "reason": norm_reason,
                "detail": detail[:240],
                "blocked_provider": provider,
                "attempts": 0,
                "max_attempts": MAX_ATTEMPTS.get(norm_reason, 0),
                "first_seen_at": ts_iso,
                "updated_at": ts_iso,
                "next_attempt_at": next_at,
                "candidate": dict(candidate),
                "history": [{"at": ts_iso, "event": "enqueued", "reason": norm_reason, "detail": detail[:160]}],
            }
            doc["stats"]["total_enqueued"] = int(doc["stats"].get("total_enqueued") or 0) + 1
            if is_perm:
                doc["stats"]["total_permanent"] = int(doc["stats"].get("total_permanent") or 0) + 1
            elif status == "eligible":
                doc["stats"]["total_eligible"] = int(doc["stats"].get("total_eligible") or 0) + 1
            action = "enqueued"
        if corrupt:
            doc["stats"]["corrupt_recovered"] = int(doc["stats"].get("corrupt_recovered") or 0) + 1
        _save_unlocked(p, doc)
        return {"action": action, "key": key, "reason": norm_reason}


def notify_comps_available(zip_code: Any, *, now: datetime | None = None, path: Path | None = None) -> int:
    """Wake all parked `missing_comps` records for `zip_code` so they retry immediately on the next drain."""
    z = _zip5(zip_code)
    if len(z) != 5:
        return 0
    ts = _now(now)
    ts_iso = _iso(ts)
    p = path or queue_path()
    woken = 0
    with _file_lock(p):
        doc, _ = _load_unlocked(p)
        for entry in doc["items"].values():
            if entry.get("status") == "parked" and entry.get("reason") == "missing_comps" and entry.get("zip") == z:
                entry["next_attempt_at"] = ts_iso
                entry["updated_at"] = ts_iso
                entry["detail"] = f"comps_available:{z}"
                entry.setdefault("history", []).append({"at": ts_iso, "event": "wake_comps", "zip": z})
                entry["history"] = entry["history"][-20:]
                woken += 1
        if woken:
            _save_unlocked(p, doc)
    return woken


def notify_provider_recovered(provider: str, *, now: datetime | None = None, path: Path | None = None) -> int:
    """Wake parked `source_failure` / `provider_recovered` records waiting on `provider`."""
    prov = str(provider or "").strip().lower()
    if not prov:
        return 0
    ts = _now(now)
    ts_iso = _iso(ts)
    p = path or queue_path()
    woken = 0
    with _file_lock(p):
        doc, _ = _load_unlocked(p)
        for entry in doc["items"].values():
            if (
                entry.get("status") == "parked"
                and entry.get("reason") in ("source_failure", "provider_recovered")
                and str(entry.get("blocked_provider") or "").strip().lower() in ("", prov)
            ):
                entry["next_attempt_at"] = ts_iso
                entry["updated_at"] = ts_iso
                entry["detail"] = f"provider_recovered:{prov}"
                entry.setdefault("history", []).append({"at": ts_iso, "event": "wake_provider", "provider": prov})
                entry["history"] = entry["history"][-20:]
                woken += 1
        if woken:
            _save_unlocked(p, doc)
    return woken


def drain(
    now: datetime | None = None,
    *,
    processor: Callable[[dict[str, Any]], dict[str, Any] | str],
    limit: int = 50,
    available_comp_zips: Iterable[str] = (),
    recovered_providers: Iterable[str] = (),
    exclude_keys: Iterable[str] = (),
    path: Path | None = None,
) -> dict[str, Any]:
    """Process due parked items through `processor(entry)` with bounded retries and durable state updates.

    `processor(entry)` returns either a status/reason string or a dict:
      {"outcome": "eligible" | <recoverable_reason> | <permanent_reason>,
       "detail": str, "provider": str, "candidate_patch": dict}
    """
    ts = _now(now)
    ts_iso = _iso(ts)
    p = path or queue_path()

    for z in available_comp_zips:
        notify_comps_available(z, now=ts, path=p)
    for prov in recovered_providers:
        notify_provider_recovered(prov, now=ts, path=p)

    skip_keys = set(exclude_keys or ())
    # Snapshot due keys under lock, run processor OUTSIDE lock so slow I/O never stalls enqueues.
    with _file_lock(p):
        doc, _ = _load_unlocked(p)
        due: list[dict[str, Any]] = []
        for entry in doc["items"].values():
            if entry.get("status") != "parked" or entry.get("key") in skip_keys:
                continue
            nxt = _parse_iso(entry.get("next_attempt_at"))
            if nxt is None or nxt <= ts:
                due.append(json.loads(json.dumps(entry)))
        due.sort(key=lambda e: (e.get("next_attempt_at") or "", e.get("first_seen_at") or "", e.get("key") or ""))
        due = due[:max(0, int(limit))]

    report: dict[str, Any] = {
        "processed": 0,
        "eligible": 0,
        "reparked": 0,
        "permanent": 0,
        "exhausted": 0,
        "errors": 0,
        "transitions": [],
    }
    if not due:
        return report

    for snapshot in due:
        key = snapshot["key"]
        try:
            raw = processor(snapshot)
            if isinstance(raw, Mapping):
                outcome = _normalize_reason(str(raw.get("outcome") or "source_failure"))
                detail = str(raw.get("detail") or "")
                provider = str(raw.get("provider") or "")
                patch = raw.get("candidate_patch") if isinstance(raw.get("candidate_patch"), Mapping) else {}
            else:
                outcome = _normalize_reason(str(raw or "source_failure"))
                detail, provider, patch = "", "", {}
        except Exception as exc:  # noqa: BLE001 - one bad item must never stall the queue
            outcome = "source_failure"
            detail = f"processor_error:{type(exc).__name__}"
            provider = ""
            patch = {}
            report["errors"] += 1

        report["processed"] += 1
        with _file_lock(p):
            doc, _ = _load_unlocked(p)
            entry = doc["items"].get(key)
            if entry is None or entry.get("status") != "parked":
                continue
            if patch:
                entry["candidate"] = _merge_candidate(entry.get("candidate") or {}, patch)
            prev_reason = str(entry.get("reason") or "")
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["updated_at"] = ts_iso
            doc["stats"]["total_retries"] = int(doc["stats"].get("total_retries") or 0) + 1

            if outcome == "eligible":
                entry["status"] = "eligible"
                entry["stage"] = "eligible"
                entry["reason"] = "eligible"
                entry["detail"] = detail[:240]
                entry["next_attempt_at"] = None
                entry.setdefault("history", []).append({"at": ts_iso, "event": "eligible", "from": prev_reason, "detail": detail[:160]})
                doc["stats"]["total_eligible"] = int(doc["stats"].get("total_eligible") or 0) + 1
                report["eligible"] += 1
                report["transitions"].append({"key": key, "from": prev_reason, "to": "eligible"})
            elif outcome in PERMANENT_REASONS:
                entry["status"] = "permanent"
                entry["stage"] = outcome
                entry["reason"] = outcome
                entry["detail"] = detail[:240]
                entry["next_attempt_at"] = None
                entry.setdefault("history", []).append({"at": ts_iso, "event": "permanent", "from": prev_reason, "reason": outcome, "detail": detail[:160]})
                doc["stats"]["total_permanent"] = int(doc["stats"].get("total_permanent") or 0) + 1
                report["permanent"] += 1
                report["transitions"].append({"key": key, "from": prev_reason, "to": outcome})
            else:
                # Moving to a genuinely new stage resets the per-stage retry ceiling while retaining total history.
                stage_cap = MAX_ATTEMPTS.get(outcome, 3)
                if outcome != prev_reason:
                    entry["stage_attempts"] = 0
                stage_tries = int(entry.get("stage_attempts") or 0) + 1
                entry["stage_attempts"] = stage_tries
                entry["reason"] = outcome
                entry["stage"] = outcome
                entry["max_attempts"] = stage_cap
                entry["detail"] = detail[:240]
                if provider:
                    entry["blocked_provider"] = provider
                if stage_tries >= stage_cap:
                    entry["status"] = "permanent"
                    entry["reason"] = "permanent_max_retries"
                    entry["detail"] = f"exhausted:{outcome}({stage_tries}/{stage_cap}) {detail}".strip()[:240]
                    entry["next_attempt_at"] = None
                    entry.setdefault("history", []).append({"at": ts_iso, "event": "exhausted", "from": outcome, "attempts": stage_tries})
                    doc["stats"]["total_permanent"] = int(doc["stats"].get("total_permanent") or 0) + 1
                    report["exhausted"] += 1
                    report["permanent"] += 1
                    report["transitions"].append({"key": key, "from": prev_reason, "to": "permanent_max_retries"})
                else:
                    delay_s = _backoff_for(stage_tries)
                    # Immediate progression when advancing from one stage to the next (e.g. missing_comps -> missing_contact).
                    entry["next_attempt_at"] = ts_iso if outcome != prev_reason else _iso(ts + timedelta(seconds=delay_s))
                    entry.setdefault("history", []).append({"at": ts_iso, "event": "reparked", "from": prev_reason, "to": outcome, "attempt": stage_tries})
                    report["reparked"] += 1
                    report["transitions"].append({"key": key, "from": prev_reason, "to": outcome})
            entry["history"] = entry.get("history", [])[-20:]
            _save_unlocked(p, doc)
    return report


def metrics(now: datetime | None = None, *, path: Path | None = None) -> dict[str, Any]:
    """Read-only per-stage counts, rejection counts, ages, and actionable operational alerts."""
    ts = _now(now)
    p = path or queue_path()
    with _file_lock(p):
        doc, corrupt = _load_unlocked(p)
    by_status: dict[str, int] = {}
    by_stage: dict[str, int] = {}
    permanent_by_reason: dict[str, int] = {}
    due_now = 0
    oldest_parked_hours: float | None = None
    oldest_comps_hours: float | None = None

    for entry in doc["items"].values():
        st = str(entry.get("status") or "unknown")
        rsn = str(entry.get("reason") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
        by_stage[rsn] = by_stage.get(rsn, 0) + 1
        if st == "permanent":
            permanent_by_reason[rsn] = permanent_by_reason.get(rsn, 0) + 1
        elif st == "parked":
            nxt = _parse_iso(entry.get("next_attempt_at"))
            if nxt is None or nxt <= ts:
                due_now += 1
            seen = _parse_iso(entry.get("first_seen_at"))
            if seen is not None:
                age_h = round(max(0.0, (ts - seen).total_seconds() / 3600.0), 2)
                oldest_parked_hours = age_h if oldest_parked_hours is None else max(oldest_parked_hours, age_h)
                if rsn == "missing_comps":
                    oldest_comps_hours = age_h if oldest_comps_hours is None else max(oldest_comps_hours, age_h)

    parked = by_status.get("parked", 0)
    alerts: list[dict[str, Any]] = []
    if corrupt:
        alerts.append({"key": "recovery_corrupt", "severity": "critical", "detail": "lead_recovery_queue.json was corrupt; reinitialized empty"})
    if parked >= BACKLOG_ALERT_THRESHOLD:
        alerts.append({"key": "recovery_backlog_high", "severity": "warning", "value": parked, "threshold": BACKLOG_ALERT_THRESHOLD,
                       "detail": f"{parked} candidates parked in recovery queue"})
    if permanent_by_reason.get("permanent_max_retries", 0) > 0:
        n_ex = permanent_by_reason["permanent_max_retries"]
        alerts.append({"key": "recovery_exhausted", "severity": "warning", "value": n_ex, "threshold": 0,
                       "detail": f"{n_ex} candidate(s) exhausted bounded recovery retries"})
    if oldest_comps_hours is not None and oldest_comps_hours >= COMPS_STALL_HOURS:
        alerts.append({"key": "recovery_stalled_comps", "severity": "warning", "value": oldest_comps_hours, "threshold": COMPS_STALL_HOURS,
                       "detail": f"oldest missing_comps candidate parked {oldest_comps_hours}h (>= {COMPS_STALL_HOURS}h)"})

    return {
        "total": len(doc["items"]),
        "parked": parked,
        "due_now": due_now,
        "eligible": by_status.get("eligible", 0),
        "permanent": by_status.get("permanent", 0),
        "by_status": dict(sorted(by_status.items())),
        "by_stage": dict(sorted(by_stage.items())),
        "permanent_by_reason": dict(sorted(permanent_by_reason.items())),
        "oldest_parked_hours": oldest_parked_hours,
        "oldest_comps_hours": oldest_comps_hours,
        "stats": dict(doc.get("stats") or {}),
        "alerts": alerts,
    }


def summary_counts(now: datetime | None = None, *, path: Path | None = None) -> dict[str, Any]:
    m = metrics(now, path=path)
    return {
        "parked": m["parked"],
        "due_now": m["due_now"],
        "eligible": m["eligible"],
        "permanent": m["permanent"],
        "missing_comps": m["by_stage"].get("missing_comps", 0),
        "missing_contact": m["by_stage"].get("missing_contact", 0),
        "alerts": len(m["alerts"]),
    }


def seed_from_staged_files(base: Path | None = None, *, now: datetime | None = None, path: Path | None = None) -> dict[str, int]:
    """Seed parked records from existing staged JSON files (idempotent, zero provider calls)."""
    root = base or Path(__file__).resolve().parents[1]
    ts = _now(now)
    added = updated = skipped = 0
    for staged in sorted((root / "data" / "overnight_drops").glob("staged_*.json")):
        try:
            doc = json.loads(staged.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = doc if isinstance(doc, list) else (doc.get("candidates") or doc.get("items") or [])
        for r in rows:
            if not isinstance(r, Mapping):
                continue
            reason = "partial_enrichment" if not (r.get("agent_email") or r.get("price")) else "missing_comps"
            if r.get("arv") and r.get("agent_email"):
                reason = "awaiting_buyer_match"
            res = enqueue(r, reason, detail=f"seeded_from:{staged.name}", source=staged.name, now=ts, path=path)
            if res["action"] == "enqueued":
                added += 1
            elif res["action"] == "updated":
                updated += 1
            else:
                skipped += 1
    return {"added": added, "updated": updated, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Durable lead recovery queue.")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--enqueue-staged", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.enqueue_staged:
        res = seed_from_staged_files()
        print(json.dumps({"seeded": res, "metrics": metrics()}, indent=2, sort_keys=True))
        return 0
    if args.stats or not argv:
        rep = metrics()
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
