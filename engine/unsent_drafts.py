"""v6.1 item 6: no manual e-mails, ever. A reply the engine drafted but did not send within 5 minutes, during reply hours, gets one
[UNSENT-DRAFT] alert with the reason it is waiting (the approval queue's reasons, or the scheduled send that never went). The goal is zero
manual sends: every alert names why the engine held it, so the rule that held it can be fixed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

from engine import desk_state

AFTER = timedelta(minutes=5)
AUTO_DRAIN_SAFE_HOLDS = True
_UNSAFE_SCENARIO_RE = re.compile(r"(?i)(?:APPROVE-CONTRACT|READY-TO-SIGN|CALL-REQUIRED|CONTRACT|OFFER|COMPETING|HOLD_OFFER_OUT)")
_PRICE_RE = re.compile(r"\$\s?\d|\b\d{1,3},\d{3}\b")
_SAFE_HOLD_REASONS = ("ceo negotiator", "waking from sleep", "outside the send window", "live_session")


def _parse(stamp: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _seen_path():
    return desk_state.directory() / "unsent_drafts_alerted.json"


def waiting(now: datetime) -> list[dict[str, Any]]:
    """Drafts 5+ minutes old that have not gone out: pending approvals (not escalations, which are the operator's by design: READY-TO-SIGN,
    CALL-REQUIRED) and the LLM engine's scheduled replies whose send time passed."""
    from engine import auto_negotiator as an
    out = []
    for item in an.load_approvals()["items"]:
        if item.get("status") != "pending" or item.get("kind") == "escalation" or not item.get("body"):
            continue
        made = _parse(item.get("date")) or _parse(item.get("created"))
        if made and now - made >= AFTER:
            out.append({"key": f"a{item['id']}", "street": item.get("street") or "", "mailbox": item.get("mailbox") or "",
                        "scenario": item.get("scenario") or "", "age_min": int((now - made).total_seconds() // 60),
                        "why": "; ".join(str(r) for r in (item.get("reasons") or [])[-3:]) or "waiting for approval",
                        "fix": f"Review approval #{item['id']} in the owning thread and check Sent before responding."})
    try:
        st = an.load_state()
        for key, row in (st.get("ai_pending") or {}).items():
            due = _parse(row.get("send_after") or row.get("due") or row.get("at"))
            if row.get("status") in (None, "scheduled", "pending") and due and now - due >= AFTER:
                out.append({"key": f"p{key}", "street": row.get("street") or "", "mailbox": row.get("mailbox") or "",
                            "scenario": row.get("intent") or row.get("action") or "", "age_min": int((now - due).total_seconds() // 60),
                            "why": row.get("last_error") or row.get("blocked") or "scheduled send never went (check the send gates log)",
                            "fix": "scripts/mail_hub.py --approvals list"})
    except Exception:                                                # noqa: BLE001
        pass
    return out


def _is_safe_hold_item(item: dict[str, Any]) -> bool:
    """True only for non-escalation, price-free clarification / CEO_ASK_MEDIA / wake-held items."""
    if not item or item.get("status") != "pending" or item.get("kind") == "escalation":
        return False
    body = str(item.get("body") or "").strip()
    if not body:
        return False
    scenario = str(item.get("scenario") or "")
    if _UNSAFE_SCENARIO_RE.search(scenario):
        return False
    try:
        from engine import human_copy as hc
        head = hc.split_signature(body)[0] if getattr(hc, "MAILBOX_SIGNATURES", False) else body
    except Exception:  # noqa: BLE001
        head = body
    if _PRICE_RE.search(head):
        return False
    reasons_text = " ".join(str(r or "").lower() for r in (item.get("reasons") or []))
    if scenario == "CEO_ASK_MEDIA":
        return True
    if any(tok in reasons_text for tok in _SAFE_HOLD_REASONS):
        return True
    if scenario == "AMBIGUOUS" and "not clear which house" in reasons_text:
        return True
    return False


def drain_safe_holds(now: datetime, *, io: Any = None, dry_run: bool = False) -> dict[str, int]:
    """Service only the normal live qualifier's scheduled jobs. Never promote approval drafts."""
    from engine import auto_negotiator as an
    out = {"checked": 0, "drained": 0, "superseded": 0, "skipped": 0}
    na = an._na()
    if not AUTO_DRAIN_SAFE_HOLDS or not na.reply_window_open(now):
        return out
    with na.file_lock("auto_negotiator", timeout=0.5):
        ctl = an.control()
        if not ctl.get("enabled") or ctl.get("mode") != "live":
            return out
        state = an.load_state()
        due = [item for item in state.get("pending", {}).values()
               if (at := _parse(item.get("send_after"))) and at <= now]
        out["checked"] = len(due)
        if dry_run or not due:
            return out
        main = na.load_state()
        idx = an.build_index(main, na.load_queue(), na.load_partner_queue())
        counts = {"auto_sent": 0, "cancelled": 0, "errors": 0, "queued_iron": 0}
        an._send_due(now, io=io if io is not None else an.GmailIO(), st=state,
                     st_main=main, idx=idx, out=counts)
        an.save_state(state)
        out.update(drained=counts["auto_sent"], superseded=counts["cancelled"], skipped=counts["errors"])
    return out


def tick(now: datetime) -> dict[str, int]:
    """Runner hook: first service scheduled live replies, then emit one [UNSENT-DRAFT] per remaining aged draft inside reply hours (8 AM-8 PM ET)."""
    from engine import auto_negotiator as an, desk_alerts
    if not an._na().reply_window_open(now):
        return {"unsent": 0, "alerted": 0}
    try:
        drain = drain_safe_holds(now) if AUTO_DRAIN_SAFE_HOLDS else {"drained": 0}
    except Exception as exc:
        an._na().log(f"held reply check deferred ({type(exc).__name__})")
        drain = {"drained": 0}
    rows = waiting(now)
    seen = desk_state.read(_seen_path(), {"keys": []})
    new = [r for r in rows if r["key"] not in set(seen["keys"])]
    delivered = []
    for r in new:
        try:
            accepted = desk_alerts.emit("UNSENT-DRAFT", f"{r['street'] or 'a thread'} ({r['scenario']}) {r['key']}",
                             f"An unresolved draft has waited {r['age_min']} minutes ({r['mailbox']}).\n\n"
                             f"Why it is waiting: {r['why']}\n\nReview: {r['fix']}")
            if accepted is not False:
                delivered.append(r["key"])
        except Exception:                                            # noqa: BLE001
            continue
    if delivered:
        with desk_state.edit(_seen_path(), {"keys": []}) as data:
            data["keys"] = (data["keys"] + delivered)[-2000:]
    out = {"unsent": len(rows), "alerted": len(delivered)}
    if drain.get("drained"):
        out["drained"] = int(drain["drained"])
    return out


RUNNER_HOOKS = {"unsent_drafts": tick}
