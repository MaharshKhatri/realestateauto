#!/usr/bin/env python3
"""The text follow-up list: listing agents e-mailed 24-48 hours ago who haven't answered, with a ready-to-paste text. The operator
sends these BY HAND from their own phone. Nothing here sends a text: an automated first text to someone who never opted in would
break the 10DLC registration and TCPA (the Telnyx gateway only texts consented numbers and live conversations).

Once a day (10 AM-5 PM ET, Monday-Saturday) the list is written to state/sms_followups_due.md and e-mailed to the operator.
    python scripts/sms_followups.py [--print-count]"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import export_sms_pack as esp                                  # noqa: E402
import national_autopilot as na                                # noqa: E402

OUT = ROOT / "state" / "sms_followups_due.md"
MARK = ROOT / "state" / "sms_followups_sent.json"
MIN_AGE, MAX_AGE = timedelta(hours=24), timedelta(hours=48)
MAX_ROWS = 20


def text_for(first: str, street: str, state: str) -> str:
    hello = f"Hi {first}," if first and first != "there" else "Hi,"
    body = f"{hello} it's {na.hc.operator().get('first') or 'Maharsh'}. I e-mailed you about {street}. Is it still available?"
    return na.ensure_state_disclosure(body, state, na.sg.LISTING_INQUIRY)


def due(now: datetime, st: dict[str, Any] | None = None, queue: list[dict[str, Any]] | None = None,
        inbound: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, str]]:
    """Rows to text today. A mailbox whose inbox can't be read contributes nothing ("can't tell" is never "no reply")."""
    st = st if st is not None else na.load_state()
    queue = queue if queue is not None else na.load_queue()
    items = {str(i.get("id")): i for i in queue}
    own = {a.user.lower() for a in na.load_accounts()}
    if inbound is None:
        inbound = {}
        for a in na.load_accounts():
            try:
                inbound[a.id] = na.inbound_messages(a, now, days=4)
            except Exception:                                   # noqa: BLE001
                continue
    stopped = {str(p) for p in st.get("do_not_contact_phones") or []}
    rows, seen = [], set()
    for rec in st.get("sends") or []:
        sent = na.parse_iso(rec.get("timestamp"))
        if not sent or rec.get("track") != "deal" or rec.get("kind") or str(rec.get("status")) != "sent":
            continue
        if not MIN_AGE <= now.astimezone(timezone.utc) - sent <= MAX_AGE:
            continue
        item = items.get(str(rec.get("item"))) or {}
        display, digits = esp.textable_phone(item.get("phone") or item.get("agent_phone"))
        if not digits or digits in seen or na.gv.norm_phone(digits) in stopped or digits in stopped:
            continue
        box = inbound.get(na.rec_account(rec))
        if box is None or na.responded(rec, box, own) or na.suppression_reason(str(rec.get("to")), now):
            continue
        seen.add(digits)
        rows.append({"phone": display, "street": str(rec.get("street") or ""), "agent": str(item.get("agent_name") or ""),
                     "text": text_for(na.hc.first_name(item.get("agent_name")), str(rec.get("street") or ""), str(rec.get("state") or ""))})
    return rows[:MAX_ROWS]


def run(now: datetime) -> int:
    local = now.astimezone(na.ET)
    if local.weekday() == 6 or not 10 <= local.hour < 17:
        return 0
    try:
        last = json.loads(MARK.read_text(encoding="utf-8")).get("day")
    except (OSError, ValueError):
        last = None
    if last == local.date().isoformat():
        return 0
    rows = due(now)
    if rows:
        lines = [f"# Texts to send by hand, {local:%a %b %-d}", "",
                 "These agents got your e-mail 24-48 hours ago and haven't answered. Send from your own phone, one at a time.", ""]
        for r in rows:
            lines += [f"**{r['street']}** {r['agent']} {r['phone']}", "", f"> {r['text']}", ""]
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text("\n".join(lines), encoding="utf-8")
        os.chmod(OUT, 0o600)
        na.mail_self(f"[SMS-FOLLOWUPS] {len(rows)} texts to send by hand", "\n".join(lines))
    MARK.parent.mkdir(parents=True, exist_ok=True)
    MARK.write_text(json.dumps({"day": local.date().isoformat(), "rows": len(rows)}), encoding="utf-8")
    return len(rows)


RUNNER_HOOKS = {"brain_30m": lambda now: run(now)}

if __name__ == "__main__":
    from core.config import load_dotenv
    load_dotenv()
    if "--print-count" in sys.argv:
        print(f"{len(due(datetime.now(timezone.utc)))} agents are due a text follow-up")
    else:
        print(f"listed {run(datetime.now(timezone.utc))} follow-ups")
