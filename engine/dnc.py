"""v8.2: one stop list for every text, read at the moment of sending.

Root cause it closes (2026-12-16): a contact texted a removal request on Dec 12 ("delete me ... call list") that the inbound classifier of that day
did not read as a stop. The classifier learned the wording on Dec 14, but nothing re-read texts already stored, so no `dnc` row was ever written
and a desk pitch reached that number on Dec 16. The sender also kept a second stop book (`do_not_contact_phones` in the national state, written
by the e-mail / Voice paths) that the SMS gateway never read.

`ComplianceLedger.is_suppressed` (the check every text passes before the provider call) now asks `extra_reason`:
  1. every stored inbound text from that number, re-read with TODAY's classifier (the last stop / start wins), and
  2. the national stop book's phones (`do_not_contact_phones`), read fresh by file time.
A hit writes the `dnc` row at once (self-heal), so every later reader, old code included, sees it. E-mail paths already share one list
(`national_autopilot.suppression_reason` / `is_suppressed`).
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

SELF_HEAL = True                     # conftest pins this off for fixtures written before v8.2

_ROOT = Path(__file__).resolve().parent.parent
_lock = threading.Lock()
_book: dict[str, Any] = {"key": None, "phones": frozenset()}


def digits10(phone: Any) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d if len(d) == 10 else ""


def _state_path() -> Path:
    drops = os.environ.get("NATIONAL_AUTOPILOT_DROPS")
    return (Path(drops) if drops else _ROOT / "data" / "overnight_drops") / "national_send_state.json"


def global_phones(path: Path | None = None) -> frozenset[str]:
    """The national stop book's phones (10 digits), cached until the file changes. An unreadable file adds nothing here: the SMS ledger's own
    `dnc` table still decides (failing closed on every text because one JSON file is mid-write would stop replies too)."""
    path = path or _state_path()
    try:
        st = path.stat()
    except OSError:
        return frozenset()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _lock:
        if _book["key"] == key:
            return _book["phones"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        phones = frozenset(p for p in (digits10(x) for x in (data.get("do_not_contact_phones") or [])) if p)
    except (OSError, ValueError, AttributeError):
        return frozenset()
    with _lock:
        _book.update(key=key, phones=phones)
    return phones


def inbound_stop(db: Any, phone: str) -> bool:
    """True when the latest stop / start among this number's stored texts is a stop, read with the CURRENT classifier."""
    from .sms_gateway import classify_inbound_text

    rows = db.execute("SELECT text FROM inbound WHERE from_phone=? ORDER BY received_at, created_at", (phone,)).fetchall()
    last = None
    for row in rows:
        try:
            kind = classify_inbound_text(str(row[0] or ""))
        except Exception:                                      # noqa: BLE001 - one odd text never hides the others
            continue
        if kind in {"stop", "start"}:
            last = kind
    return last == "stop"


def extra_reason(db: Any, phone: str) -> str | None:
    """Why a number with no `dnc` row is still stopped, or None."""
    if not SELF_HEAL:
        return None
    if inbound_stop(db, phone):
        return "inbound_stop_rescan"
    if digits10(phone) in global_phones():
        return "global_do_not_contact"
    return None


def rescan(ledger: Any, now: Any = None) -> int:
    """Re-read every stored inbound text with today's classifier and write the missing `dnc` rows. Returns how many were added."""
    with ledger._db() as db:
        phones = [r[0] for r in db.execute("SELECT DISTINCT from_phone FROM inbound").fetchall()]
        have = {r[0] for r in db.execute("SELECT phone FROM dnc").fetchall()}
        todo = [p for p in phones if p not in have and inbound_stop(db, p)]
    for phone in todo:
        ledger.suppress(phone, reason="inbound_stop_rescan", source="v82_dnc_rescan", now=now)
    return len(todo)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Re-read stored inbound texts and add missing stop rows (counts only).")
    ap.add_argument("--rescan", action="store_true")
    a = ap.parse_args()
    if a.rescan:
        from . import sms_transport

        print(json.dumps({"added": rescan(sms_transport.ledger())}))
