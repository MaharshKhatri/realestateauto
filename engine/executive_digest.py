"""The one-page Executive CEO Brief, mailed to the operator's own inbox at 8:30 AM and 4:30 PM ET. Read-only apart from its own sent marker.

    python -m engine.executive_digest [--print]
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine.deal_priority import reply_weight
from engine import anthropic_client as ac                           # noqa: E402
from engine import auto_negotiator as an                            # noqa: E402
from engine import ceo_negotiator as ceo                            # noqa: E402
from engine import digest_header                                    # noqa: E402
from engine import emd_tracker                                      # noqa: E402
from engine import priority_directives                              # noqa: E402

ET = ZoneInfo("America/New_York")
SLOTS = ((8, 30), (16, 30))
MAX_SMS = 5


def _tail(path: Path, n: int) -> list[str]:
    try:
        return [x for x in path.read_text(encoding="utf-8").splitlines() if x.strip()][-n:]
    except OSError:
        return []


def sms_pack(limit: int = MAX_SMS) -> list[str]:
    """The first `limit` entries of the hand-send SMS pack (each text goes to one person; software never texts)."""
    try:
        text = (emd_tracker.state_dir() / "sms_copy_paste_pack.md").read_text(encoding="utf-8")
    except OSError:
        return []
    body = text.split("## Ready to text", 1)[-1]
    blocks = re.split(r"(?m)^(?=### )", body)
    return [b.split("\n## ", 1)[0].strip() for b in blocks if b.startswith("### ")][:limit]


def build(now: datetime) -> str:
    data = emd_tracker.load()
    try:
        health = an._na().mailbox_read_health(an._na().load_state(), now)
        bad = [k for k, v in health.items() if not v["healthy"]]
        health_line = f"mailboxes: {len(health) - len(bad)}/{len(health)} reading" + (f"; RED: {', '.join(bad)}" if bad else "")
    except Exception as exc:                                     # noqa: BLE001
        health_line = f"mailbox health unknown ({type(exc).__name__})"
    rep = ac.budget_report(now)
    out = ["EXECUTIVE CEO BRIEF " + now.astimezone(ET).strftime("%a %b %d, %I:%M %p ET"), "", *priority_directives.lines(),
           "1. SYSTEM HEALTH AND CAPITAL", health_line,
           f"deposit cash free ${data['available_emd_cash']:,.0f} of ${data['starting_capital']:,.0f}; open escrows {len(data['active_escrows'])}",
           f"API credit used ${rep['sprint_usd']:.2f} of ${rep['sprint_cap_usd']:.2f} (today ${rep['today_usd']:.2f}), cutoff {ac.CREDITS_EXPIRE:%b %d %I:%M %p}"]
    for e in data["active_escrows"]:
        d = emd_tracker.deadlines(e["effective_date"])
        out.append(f"  {e['id']}: day 7 {d[7]:%a %m/%d}, day 8 {d[8]:%a %m/%d} noon" + ("" if not emd_tracker.protected(e) else " (backed by buyer)"))
    pending = sorted((i for i in an.load_approvals()["items"] if i.get("status") == "pending"),      # the likeliest money first
                     key=lambda i: -(i.get("weight") or reply_weight(i.get("scenario"))))
    out += ["", f"2. DECISIONS WAITING ON YOU ({len(pending)})"]
    out += [f"#{i['id']} {i.get('scenario')} {i.get('street') or ''} ({i.get('state') or '?'}) [{i.get('mailbox')}]" for i in pending[:7]] or ["none"]
    if len(pending) > 7:
        out.append(f"...and {len(pending) - 7} more: scripts/mail_hub.py --approvals list")
    texts = sms_pack()
    out += ["", f"3. 1-TO-1 TEXTS (copy and send by hand, max {MAX_SMS}; check the listing is still active)"] + (texts or ["none ready"])
    calls = [c for c in ceo.load_convos().values() if c.get("status") == "active" and (c.get("signal") == "CONTRACT_SIGNED" or c.get("deadline"))]
    out += ["", "4. MANDATORY CLOSING CALLS"] + ([f"{c.get('street')} ({c.get('state')}): {'signed' if c.get('signal') == 'CONTRACT_SIGNED' else 'deadline ' + c.get('deadline', '')}"
                                                  for c in calls[:2]] or ["none today"])
    out += ["", "5. BRAIN SHIFTS AND OVERNIGHT STRATEGY"] + (_tail(emd_tracker.state_dir() / "ceo_shifts.log", 6) or ["no shifts"])
    log = _tail(emd_tracker.state_dir() / "ceo_strategy_log.md", 60)
    starts = [i for i, line in enumerate(log) if line.startswith("## ")]
    out += log[starts[-1]:][:16] if starts else ["no overnight review yet"]
    return "\n".join(out)


def due_slot(now: datetime, sent: str | None) -> str | None:
    n = now.astimezone(ET)
    if n.weekday() == 6:
        return None
    for h, m in reversed(SLOTS):
        if (n.hour, n.minute) >= (h, m):
            key = f"{n:%Y-%m-%d}T{h:02d}"
            return None if sent == key else key
    return None


def send_if_due(now: datetime, mailer: Callable[[str, str], None] | None = None) -> bool:
    marker = emd_tracker.state_dir() / "ceo_brief_sent.json"
    try:
        sent = json.loads(marker.read_text(encoding="utf-8")).get("slot")
    except (OSError, ValueError):
        sent = None
    key = due_slot(now, sent)
    if not key:
        return False
    (mailer or an._na().mail_self)(f"[CEO-BRIEF] {now.astimezone(ET):%a %m/%d %H:%M}", digest_header.prepend(build(now), now))
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"slot": key}), encoding="utf-8")
    return True


def _hook(now: datetime) -> None:
    send_if_due(now)


RUNNER_HOOKS = {"brain_30m": _hook}

if __name__ == "__main__":
    print(build(datetime.now(timezone.utc)))
