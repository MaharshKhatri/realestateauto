"""v6.8: the 10-minute reply SLA. No human-written message (text or e-mail, seller or buyer) waits more than 10 minutes in reply hours
without either a reply going out or a clear human escalation.

Every 10 minutes (runner hook `unanswered`, engine/unanswered.py), 8 AM-8 PM Eastern, any day:

  TEXTS   the latest inbound text per conversation, 10+ minutes old, with no text of ours after it (sms_compliance.db):
          - its handoff finished with no answer -> re-driven ONCE (sms_gateway.redraft_stuck(min_age=10 min): back to `pending`, so the
            SMS worker drafts it again: the model, the redraft loop, then the vetted templates);
          - 10 minutes after that re-drive (or 20 minutes old and its handoff never finished) and still no text of ours -> ONE [SLA-MISS].
  E-MAIL  a message the reply engine left without an answer (its decision is ai_blocked / ai_fallback / ai_queued in
          auto_negotiator_state.json), 10+ minutes old, in a live llm_mode:
          - re-driven ONCE: a grant for one more redraft loop (`grants()`, read by ai_negotiator._redraft_allowed), which the unattended pass
            uses when it re-reads the pending reply (the 12-25 minute send delay still applies after);
          - 10 minutes after that, still no answer -> ONE [SLA-MISS].
          A reply waiting as READY-TO-SIGN / CALL-REQUIRED (an escalation approval) is already the operator's: never re-driven or re-alerted.

Then `redraft.self_heal()`: the once-a-day [SELF-HEAL] naming refusal classes seen 3+ times in 24 hours.

Nothing here sends a message to a counterparty; the alerts go to the operator (desk_alerts). Side file: state/reply_sla.json (message ids,
timestamps, no text).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger(__name__)
ENABLED = True
SLA = timedelta(minutes=10)
LOOKBACK = timedelta(hours=23)
HOURS = (8, 20)                                       # reply hours, Eastern, every day
EMAIL_REDRIVE = frozenset({"ai_blocked", "ai_fallback", "ai_queued"})
LIVE_LLM = ("price_free_live", "priced_live")
ET = ZoneInfo("America/New_York")


def in_hours(now: datetime) -> bool:
    h = now.astimezone(ET).hour
    return HOURS[0] <= h < HOURS[1]


def _path() -> Path:
    from engine import desk_state
    return Path(desk_state.directory()) / "reply_sla.json"


def _load() -> dict[str, Any]:
    try:
        doc = json.loads(_path().read_text())
    except (OSError, ValueError):
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    for k in ("email_seen", "email_redriven", "sms_missed", "email_missed"):
        doc.setdefault(k, {})
    return doc


def _save(doc: dict[str, Any], now: datetime) -> None:
    cutoff = (now - timedelta(days=3)).isoformat()
    for k in ("email_seen", "email_redriven", "sms_missed", "email_missed"):
        doc[k] = {m: t for m, t in doc[k].items() if str(t) >= cutoff}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True))
    tmp.replace(path)


def grants() -> dict[str, int]:
    """Message ids the SLA watchdog re-drove: each gets one more redraft loop (ai_negotiator._redraft_allowed)."""
    return {m: 1 for m in _load()["email_redriven"]}


def _parse(stamp: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _emit(kind: str, entity: str, body: str, emit: Any) -> None:
    if emit is None:
        from engine import desk_alerts
        emit = desk_alerts.emit
    try:
        emit(kind, entity, body)
    except Exception:                                                # noqa: BLE001 - an alert failure never stops the watchdog
        LOGGER.warning("%s alert not sent", kind, exc_info=True)


# -- texts -----------------------------------------------------------------------------------------------------------------------------
def _sms_pending(db_path: Path, now: datetime) -> list[dict[str, Any]]:
    """Latest inbound per conversation, 10 min-23 h old, with no text of ours after it (read-only)."""
    if not db_path.exists():
        return []
    now = now.astimezone(timezone.utc)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """SELECT i.provider, i.event_id, i.from_phone, i.received_at, i.handoff_status, i.text FROM inbound i
               WHERE i.received_at<=? AND i.received_at>=?
                 AND NOT EXISTS (SELECT 1 FROM inbound j WHERE j.provider=i.provider AND j.from_phone=i.from_phone
                                 AND j.to_phone=i.to_phone AND j.received_at>i.received_at)
                 AND NOT EXISTS (SELECT 1 FROM sms_history h JOIN outbound o ON o.idempotency_key=h.id
                                 WHERE h.phone=i.from_phone AND h.at>i.received_at
                                 AND o.status IN ('sent','sending','unknown','queued','accepted','delivered'))
               ORDER BY i.received_at""",
            ((now - SLA).isoformat(), (now - LOOKBACK).isoformat())).fetchall()
        stops = {r[0] for r in con.execute("SELECT phone FROM dnc").fetchall()}
    finally:
        con.close()
    return [dict(r) for r in rows if r["from_phone"] not in stops]


def sms_tick(now: datetime, *, emit: Any = None, ledger: Any = None, db_path: Path | None = None) -> dict[str, int]:
    from engine import deal_ledger, desk_state, sms_gateway, sms_transport
    path = db_path or Path(sms_transport.root()) / "sms_compliance.db"
    if not path.exists():
        return {"sms_redriven": 0, "sms_missed": 0}
    led = ledger or sms_transport.ledger()
    redraft_file = Path(desk_state.directory()) / "sms_redraft.json"
    redriven = sms_gateway.redraft_stuck(led, now, state_path=redraft_file, min_age=SLA)
    done = desk_state.read(redraft_file, {}) or {}
    doc = _load()
    missed = 0
    from engine import sms_approval
    waiting = sms_approval.pending_phones(path.parent)          # v8.2.14: a drafted answer waits for the operator
    for row in _sms_pending(path, now):
        key = f"{row['provider']}:{row['event_id']}"
        if row["from_phone"] in waiting:
            continue
        text = str(row.get("text") or "")
        if key in doc["sms_missed"] or sms_gateway.classify_inbound_text(text) in {"stop", "start"} or deal_ledger.binding_request(text):
            continue
        received = _parse(row["received_at"]) or now
        at = _parse(done.get(key)) if isinstance(done, dict) else None
        if row["handoff_status"] == "complete":
            late = at is not None and now - at >= SLA          # re-driven once, still nothing 10 minutes later
        else:
            late = now - received >= 2 * SLA                   # the handoff never finished (failed / stuck processing)
        if not late:
            continue
        mins = int((now - received).total_seconds() // 60)
        _emit("SLA-MISS", f"sms {key}", "\n".join([
            f"A text from ...{str(row['from_phone'])[-4:]} has waited {mins} minutes with no answer, after the automatic re-draft.",
            f"Handoff: {row['handoff_status'] or 'unknown'}. Every AI draft and template was refused or the worker did not finish it.",
            "Answer it by hand: python scripts/sms_send.py --to <their number> --body '...' (every gate still applies).",
        ]), emit)
        doc["sms_missed"][key] = now.isoformat()
        missed += 1
    if missed:
        _save(doc, now)
    return {"sms_redriven": redriven, "sms_missed": missed}


# -- e-mail ----------------------------------------------------------------------------------------------------------------------------
def email_tick(now: datetime, *, emit: Any = None, state: dict[str, Any] | None = None, control: dict[str, Any] | None = None,
               approvals: list[dict[str, Any]] | None = None) -> dict[str, int]:
    from engine import auto_negotiator as an
    ctl = control if control is not None else an.control()
    if ctl.get("llm_mode") not in LIVE_LLM or not ctl.get("enabled", True):
        return {"email_redriven": 0, "email_missed": 0}
    st = state if state is not None else an.load_state()
    items = approvals if approvals is not None else an.load_approvals()["items"]
    escalated = {a.get("message_id") for a in items if a.get("kind") == "escalation"}
    sent = {a.get("message_id") for a in items if a.get("status") == "sent"}
    doc = _load()
    redriven = missed = 0
    changed = False
    for mid, row in (st.get("decisions") or {}).items():
        what = str((row or {}).get("what") or "")
        ts = _parse((row or {}).get("ts"))
        if what not in EMAIL_REDRIVE or ts is None or now - ts > LOOKBACK or mid in escalated or mid in sent:
            doc["email_seen"].pop(mid, None)
            continue
        first = _parse(doc["email_seen"].setdefault(mid, ts.isoformat())) or ts
        changed = True
        if now - first < SLA or mid in doc["email_missed"]:
            continue
        if mid not in doc["email_redriven"]:
            doc["email_redriven"][mid] = now.isoformat()     # one more redraft loop on the next pass that reads it
            redriven += 1
            continue
        if now - (_parse(doc["email_redriven"][mid]) or now) < SLA:
            continue
        mins = int((now - first).total_seconds() // 60)
        _emit("SLA-MISS", f"email {mid}", "\n".join([
            f"An e-mail reply has waited {mins} minutes with no answer after the automatic re-draft (engine outcome: {what}).",
            f"Message-ID: {mid}",
            "See it with: python scripts/mail_hub.py --approvals list   (send / edit / reprocess from there).",
        ]), emit)
        doc["email_missed"][mid] = now.isoformat()
        missed += 1
    if changed or redriven or missed:
        _save(doc, now)
    return {"email_redriven": redriven, "email_missed": missed}


# -- v8.2.17: tiers on every waiting human message, any mode, 24/7 ----------------------------------------------------------------------
# A reply waiting in the approval queue is measured from the time THEY wrote: 5 minutes = a warning (counted, on /desk), 8 minutes = ONE
# [REPLY-SLA 8m] e-mail listing every newly escalated reply, 10 minutes = ONE [REPLY-SLA BREACH] e-mail. Nothing is ever sent to the
# counterparty to beat the clock (an acknowledgment sent only to stop a timer is worse than a late answer).
TIERS_ON = True
WARN, ESCALATE, BREACH = timedelta(minutes=5), timedelta(minutes=8), timedelta(minutes=10)
NO_REPLY_DUE = frozenset({"OPT_OUT", "COURTESY_CLOSE", "SPAM_FOLDER"})


def approval_tiers(now: datetime, *, emit: Any = None, approvals: list[dict[str, Any]] | None = None) -> dict[str, int]:
    from engine import auto_negotiator as an
    items = approvals if approvals is not None else an.load_approvals()["items"]
    doc = _load()
    for k in ("tier_warn", "tier_escalated", "tier_breached"):
        doc.setdefault(k, {})
    warn: list[str] = []
    esc: list[str] = []
    breach: list[str] = []
    from engine.deal_controls import acknowledgment
    for a in items:
        if acknowledgment(a):
            continue
        if a.get("status") != "pending" or a.get("scenario") in NO_REPLY_DUE or a.get("folder") == "spam":
            continue
        mid = str(a.get("message_id") or a.get("id"))
        got = _parse(a.get("date")) or _parse(a.get("created"))
        if got is None or now - got > LOOKBACK:
            continue
        age = now - got
        mins = int(age.total_seconds() // 60)
        line = f"#{a.get('id')} {a.get('street') or a.get('subject') or ''} ({a.get('mailbox') or ''}): {mins} min, {a.get('scenario') or a.get('kind') or ''}"
        if age >= BREACH and mid not in doc["tier_breached"]:
            doc["tier_breached"][mid] = now.isoformat()
            breach.append(line)
        elif age >= ESCALATE and mid not in doc["tier_escalated"] and mid not in doc["tier_breached"]:
            doc["tier_escalated"][mid] = now.isoformat()
            esc.append(line)
        elif age >= WARN and not any(mid in doc[k] for k in ("tier_warn", "tier_escalated", "tier_breached")):
            doc["tier_warn"][mid] = now.isoformat()
            warn.append(line)
    if esc:
        _emit("REPLY-SLA-ESCALATE", f"tier8 {now.isoformat()[:16]}", "\n".join(
            ["These replies have waited 8 minutes. Answer them, or they breach at 10:", *esc,
             "python scripts/mail_hub.py --approvals list"]), emit)
    if breach:
        _emit("REPLY-SLA-BREACH", f"tier10 {now.isoformat()[:16]}", "\n".join(
            ["These replies passed 10 minutes with no answer:", *breach, "python scripts/mail_hub.py --approvals list"]), emit)
    if warn or esc or breach:
        cutoff = (now - timedelta(days=3)).isoformat()
        for k in ("tier_warn", "tier_escalated", "tier_breached"):
            doc[k] = {m: t for m, t in doc[k].items() if str(t) >= cutoff}
        _save(doc, now)
    return {"sla_warn": len(warn), "sla_escalated": len(esc), "sla_breached": len(breach)}


def tiers_hook(now: datetime) -> dict[str, int]:
    """Runner hook `reply_sla_tiers` (every minute, any hour, any day). Never raises."""
    if not (ENABLED and TIERS_ON):
        return {}
    try:
        return approval_tiers(now)
    except Exception as exc:                                          # noqa: BLE001
        LOGGER.warning("reply SLA tiers failed: %s", type(exc).__name__)
        return {"tiers_error": 1}


def tick(now: datetime, *, emit: Any = None) -> dict[str, int]:
    """Runner hook body (from engine/unanswered.py every 10 minutes). Never raises."""
    out: dict[str, int] = {}
    if not ENABLED or not in_hours(now):
        return out
    for name, fn in (("sms", sms_tick), ("email", email_tick)):
        try:
            out.update(fn(now, emit=emit))
        except Exception as exc:                                      # noqa: BLE001 - one channel's failure never stops the other
            LOGGER.warning("reply SLA %s check failed: %s", name, type(exc).__name__)
            out[f"{name}_error"] = 1
    try:
        from engine import redraft
        out["self_heal"] = redraft.self_heal(now, emit=emit)
    except Exception as exc:                                          # noqa: BLE001
        LOGGER.warning("self-heal check failed: %s", type(exc).__name__)
    return out


__all__ = ["tick", "sms_tick", "email_tick", "grants", "in_hours", "approval_tiers", "tiers_hook"]
