"""v6.1 item 6: no manual e-mails, ever. A reply the engine drafted but did not send within 30 minutes, during reply hours, gets one
[UNSENT-DRAFT] alert with the reason it is waiting (the approval queue's reasons, or the scheduled send that never went). The goal is zero
manual sends: every alert names why the engine held it, so the rule that held it can be fixed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

from engine import desk_state

AFTER = timedelta(minutes=30)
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
    """Drain safe, non-offer held approvals (e.g. CEO_ASK_MEDIA, wake-held AMBIGUOUS) through full auto_negotiator send gates."""
    from engine import auto_negotiator as an
    out = {"checked": 0, "drained": 0, "superseded": 0, "skipped": 0}
    if not AUTO_DRAIN_SAFE_HOLDS:
        return out
    na = an._na()
    if not na.reply_window_open(now):
        return out
    ctl = an.control()
    if not ctl.get("enabled") or ctl.get("mode") not in ("live", "full_autonomous"):
        return out
    if io is None:
        with __import__("contextlib").suppress(Exception):
            from engine import mail_io
            io = mail_io.MailIO()
    if io is None:
        return out
    st = na.load_state()
    idx = an.build_index(io)
    sent_cache: dict[str, list[Any]] = {}
    own = set(io.own_addresses()) if hasattr(io, "own_addresses") else set()
    for item in an.load_approvals().get("items") or []:
        if not _is_safe_hold_item(item):
            continue
        out["checked"] += 1
        inb = an.inbound_from_approval(item)
        rec = idx.relate(inb) or {
            "street": item.get("street") or "",
            "state": item.get("state") or "",
            "track": item.get("track") or "deal",
            "agent_name": item.get("from_name") or "",
        }
        box = str(inb.mailbox or "")
        if box not in sent_cache:
            try:
                sent_cache[box] = io.sent_messages(box) if hasattr(io, "sent_messages") else []
            except Exception:  # noqa: BLE001
                sent_cache[box] = []
        when = _parse(item.get("date"))
        if when and any(m[0] > when and an.sent_matches(inb, m) and (set(m[1]) - own) for m in sent_cache[box]):
            if not dry_run:
                an.update_approval(item["id"], status="superseded", superseded_by="already_sent", superseded_at=na.utc_iso(now))
            out["superseded"] += 1
            continue
        clar = str(item.get("scenario") or "") == "AMBIGUOUS"
        state = str(rec.get("state") or item.get("state") or "").upper()
        body = str(item.get("body") or "")
        res = an.check_reply(inb, body, rec=rec, io=io, st=st, now=now, auto=True, state=state or None,
                             price_ok=False, phone_ok=False, clarification=clar, scenario=f"LIVE_{item.get('scenario') or 'DRAIN'}")
        if not res.ok:
            out["skipped"] += 1
            continue
        if dry_run:
            out["drained"] += 1
            continue
        send_res = an.send_reply(inb, res.body, io=io, st=st, idx=idx, now=now, auto=True,
                                 scenario=f"LIVE_DRAIN_{item.get('scenario') or 'SAFE'}", state=state or None,
                                 clarification=clar, source="live_drain")
        if send_res.ok:
            an.update_approval(item["id"], status="auto_drained", drained_at=na.utc_iso(now), drained_why="v77_safe_live_drain")
            out["drained"] += 1
        else:
            out["skipped"] += 1
    return out


def tick(now: datetime) -> dict[str, int]:
    """Runner hook: first drain safe held approvals, then emit one [UNSENT-DRAFT] per remaining aged draft inside reply hours (8 AM-8 PM ET)."""
    from engine import auto_negotiator as an, desk_alerts
    if not an._na().reply_window_open(now):
        return {"unsent": 0, "alerted": 0}
    drain = drain_safe_holds(now) if AUTO_DRAIN_SAFE_HOLDS else {"drained": 0}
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
    out = {"unsent": len(rows), "alerted": len(new)}
    if drain.get("drained"):
        out["drained"] = int(drain["drained"])
    return out


RUNNER_HOOKS = {"unsent_drafts": tick}
