"""v6.1 item 6: no manual e-mails, ever. A reply the engine drafted but did not send within 30 minutes, during reply hours, gets one
[UNSENT-DRAFT] alert with the reason it is waiting (the approval queue's reasons, or the scheduled send that never went). The goal is zero
manual sends: every alert names why the engine held it, so the rule that held it can be fixed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from engine import desk_state

AFTER = timedelta(minutes=30)


def _parse(stamp: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _seen_path():
    return desk_state.directory() / "unsent_drafts_alerted.json"


def waiting(now: datetime) -> list[dict[str, Any]]:
    """Drafts 30+ minutes old that have not gone out: pending approvals (not escalations, which are the operator's by design: READY-TO-SIGN,
    CALL-REQUIRED) and the LLM engine's scheduled replies whose send time passed."""
    from engine import auto_negotiator as an
    out = []
    for item in an.load_approvals()["items"]:
        if item.get("status") != "pending" or item.get("kind") == "escalation" or not item.get("body"):
            continue
        made = _parse(item.get("created"))
        if made and now - made >= AFTER:
            out.append({"key": f"a{item['id']}", "street": item.get("street") or "", "mailbox": item.get("mailbox") or "",
                        "scenario": item.get("scenario") or "", "age_min": int((now - made).total_seconds() // 60),
                        "why": "; ".join(str(r) for r in (item.get("reasons") or [])[-3:]) or "waiting for approval",
                        "fix": f"scripts/mail_hub.py --approvals send {item['id']}"})
    try:
        st = an._na().load_state()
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


def tick(now: datetime) -> dict[str, int]:
    """Runner hook: one [UNSENT-DRAFT] per draft, inside reply hours (8 AM-8 PM ET)."""
    from engine import auto_negotiator as an, desk_alerts
    if not an._na().reply_window_open(now):
        return {"unsent": 0, "alerted": 0}
    rows = waiting(now)
    seen = desk_state.read(_seen_path(), {"keys": []})
    new = [r for r in rows if r["key"] not in set(seen["keys"])]
    for r in new:
        try:
            desk_alerts.emit("UNSENT-DRAFT", f"{r['street'] or 'a thread'} ({r['scenario']}) {r['key']}",
                             f"A reply the engine drafted has not gone out for {r['age_min']} minutes ({r['mailbox']}).\n\n"
                             f"Why it is waiting: {r['why']}\n\nSend it: {r['fix']}\n\nThe goal is zero manual sends: if this reason should "
                             "not hold a reply, it is a rule to fix.")
        except Exception:                                            # noqa: BLE001
            continue
    if new:
        with desk_state.edit(_seen_path(), {"keys": []}) as data:
            data["keys"] = (data["keys"] + [r["key"] for r in new])[-2000:]
    return {"unsent": len(rows), "alerted": len(new)}


RUNNER_HOOKS = {"unsent_drafts": tick}
