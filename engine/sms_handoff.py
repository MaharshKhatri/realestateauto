"""v8.1.1 (2026-12-17): a hard human handoff on a text thread.

On Dec 16 a buyer texted "Transfer me to a human", then "Train your AI better bro", and the desk kept answering by itself until the
buyer said STOP. Any inbound text that asks for a person, or asks whether it is talking to an AI / a bot, now halts every automated
text to that number at once and sends one [CEO-ACTION] alert to the operator. Only the operator's own texts (scripts/sms_send.py, keys
"op-" / "correction-") still go to a halted number. The halt stays until `python -m engine.sms_handoff --release <phone>`.

The store holds the last 10 digits, the time and the matched phrase; never the message text.
"""
from __future__ import annotations

import argparse
import logging
import re
from datetime import datetime, timezone

from engine import desk_state

LOGGER = logging.getLogger(__name__)

ENABLED = True
OPERATOR_KEYS = ("op-", "correction-")
SCHEMA = """CREATE TABLE IF NOT EXISTS handoff(phone TEXT PRIMARY KEY, at TEXT NOT NULL, reason TEXT NOT NULL,
released_at TEXT NOT NULL DEFAULT '');"""

_PERSON = r"(?:a\s+|an\s+|the\s+|some\s*one\s+)?(?:real\s+|live\s+|actual\s+)?(?:human(?:\s+being)?|person|representative)"
TRIGGER = re.compile(
    r"\b(?:transfer|connect|put|pass|switch)\s+(?:me\s+)?(?:through\s+|over\s+)?(?:to|with)\s+" + _PERSON + r"\b"
    r"|\b(?:talk|speak|chat|text)\s+(?:to|with)\s+" + _PERSON + r"\b"
    r"|\b(?:real|live|actual)\s+(?:person|human)\b"
    r"|\b(?:are|r)\s+(?:you|u)\s+(?:an?\s+)?(?:ai|a\.i\.?|bot|robot|chat\s*bot|chatgpt|automated|human|real(?!\s+estate)\b)"
    r"|\bis\s+this\s+(?:an?\s+)?(?:ai|a\.i\.?|bot|robot|chat\s*bot|chatgpt|automated|real\s+person|a\s+real\s+person)\b"
    r"|\b(?:train|fix|program)\s+(?:your|ur|the)\s+(?:ai|a\.i\.?|bot|robot)\b"
    r"|\b(?:your|ur)\s+(?:ai|bot|chat\s*bot)\b",
    re.I,
)


def _key(phone) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    return digits[-10:]


def trigger(text: str) -> str:
    """The phrase that asks for a human or calls out the bot, "" when there is none."""
    match = TRIGGER.search(str(text or ""))
    return re.sub(r"\s+", " ", match.group(0)).strip()[:60] if match else ""


def _db(root=None):
    return desk_state.database("sms_handoff.db", SCHEMA, root=root)


def halted(phone, *, root=None) -> bool:
    """True while automated texts to this number are halted. An unreadable store halts nothing (it never blocks the operator)."""
    key = _key(phone)
    if not (ENABLED and len(key) == 10):
        return False
    try:
        with _db(root) as con:
            row = con.execute("SELECT released_at FROM handoff WHERE phone=?", (key,)).fetchone()
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("sms handoff store unreadable")
        return False
    return bool(row) and not row[0]


def halt(phone, reason: str, now: datetime | None = None, *, root=None) -> bool:
    """Halt automated texts to `phone`. -> True when this is a new halt (not already halted)."""
    key = _key(phone)
    if len(key) != 10:
        return False
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    with _db(root) as con:
        row = con.execute("SELECT released_at FROM handoff WHERE phone=?", (key,)).fetchone()
        if row and not row[0]:
            return False
        con.execute("INSERT OR REPLACE INTO handoff(phone, at, reason, released_at) VALUES (?,?,?,'')", (key, stamp, reason[:80]))
    return True


def release(phone, now: datetime | None = None, *, root=None) -> bool:
    key = _key(phone)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    with _db(root) as con:
        return bool(con.execute("UPDATE handoff SET released_at=? WHERE phone=? AND released_at=''", (stamp, key)).rowcount)


def rows(*, root=None) -> list[dict]:
    with _db(root) as con:
        return [dict(r) for r in con.execute("SELECT phone, at, reason, released_at FROM handoff ORDER BY at DESC")]


def operator_key(key: str | None) -> bool:
    return str(key or "").startswith(OPERATOR_KEYS)


def alert_body(phone: str, text: str, deals: list[dict], reason: str) -> str:
    lines = [f"A texter asked for a person ({reason!r}). Automated texts to {phone} are halted.", "",
             f"Their message:\n{str(text or '')[:600]}", ""]
    for d in deals[:4]:
        lines.append(f"Deal: {d.get('street') or d.get('id')}, {d.get('city') or ''} {d.get('state') or ''} (stage {d.get('stage') or '?'})")
    lines += ["", "Text or call them yourself; only your own texts (scripts/sms_send.py) still go to this number.",
              f"Resume automated replies: python -m engine.sms_handoff --release {phone}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Human handoff on SMS threads")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--release")
    args = parser.parse_args(argv)
    if args.release:
        print("released" if release(args.release) else "not halted")
        return 0
    for row in rows():
        state = "released " + row["released_at"][:16] if row["released_at"] else "HALTED"
        print(f"...{row['phone'][-4:]}  {row['at'][:16]}  {state}  {row['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
