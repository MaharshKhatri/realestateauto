"""v6.2 step 3e: a contact who is the listing agent on any active deal never gets a buyer, partner or JV note.

"Active" = a deal-ledger deal that is not DEAD / ASSIGNED_CLOSED (its agent e-mail and phone), plus every recipient of a deal-track item in the
national send queue (each one is a listing agent we wrote to, or are about to). Read by the metro blast (and so acceptance_blast),
partner_blast.pick, firm_outbox.enqueue and the national sender's partner track. Cached for 60 seconds per process.
"""
from __future__ import annotations

import re
import time
from typing import Any

CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
_CACHE: dict[str, Any] = {"at": 0.0, "set": frozenset()}
TTL = 60.0


def _digits(v: Any) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d[-10:] if len(d) >= 10 else ""


def contacts(*, fresh: bool = False) -> frozenset[str]:
    """Lower-case e-mails and 10-digit phones of every active listing agent."""
    if not fresh and time.monotonic() - _CACHE["at"] < TTL:
        return _CACHE["set"]
    out: set[str] = set()
    try:
        from engine import deal_ledger
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if d.get("stage") in CLOSED:
                continue
            for k in ("agent_email", "listing_agent_email"):
                if e := str(d.get(k) or "").strip().lower():
                    out.add(e)
            for k in ("agent_phone", "listing_agent_phone"):
                if p := _digits(d.get(k)):
                    out.add(p)
    except Exception:                                                  # noqa: BLE001 - an unreadable ledger never opens the gate wider
        pass
    try:
        from engine.auto_negotiator import _na
        for it in _na().load_queue():
            if it.get("track") == "partner":
                continue
            if e := str(it.get("to") or "").strip().lower():
                out.add(e)
            if p := _digits(it.get("agent_phone") or it.get("phone")):
                out.add(p)
    except Exception:                                                  # noqa: BLE001
        pass
    _CACHE.update(at=time.monotonic(), set=frozenset(out))
    return _CACHE["set"]


def is_listing_agent(contact: str | None) -> bool:
    c = str(contact or "").strip().lower()
    if not c:
        return False
    found = contacts()
    return c in found or bool((p := _digits(c)) and p in found)


def reset() -> None:
    _CACHE.update(at=0.0, set=frozenset())
