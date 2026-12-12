"""v7.4 (operator 2026-12-12): Telnyx caller-name (CNAM) lookups for CONFIRMED / high-priority buyer phones only.

A buyer who texts us from a bare number (no name, no LLC on record) is hard to work with: the call sheet and the packet can't greet them
and the shortlist can't match them to a recorded company. One Telnyx Number Lookup (GET /v2/number_lookup/{+1...}?type=caller-name) reads
the registered caller name. It is asked only for a phone that is a buyer on a deal in the deal ledger AND is confirmed (non-circumvention),
committed to a price or qualified, AND has no name / company / LLC on record. Never a seller, a listing agent, or a number on the stop list.

Every paid lookup is claimed first (engine/api_quota "telnyx_cnam": 85% of the monthly allowance) and every answer (found or not) is
cached 180 days in state/caller_name.db, so a number is asked once. The name goes onto the buyer's row in the deal ledger as
"caller_name" (source "telnyx_cnam"); nothing is sent to anyone. Logs and the CLI print the last 4 digits only.

Test seam: FETCH (fn(e164) -> name str). Switch ENABLED / env CALLER_NAME_LOOKUP=off."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from engine import desk_state

LOGGER = logging.getLogger(__name__)

ENABLED = os.getenv("CALLER_NAME_LOOKUP", "on").strip().lower() not in ("0", "off", "false", "no")
PER_RUN = 5
CACHE_DAYS = 180
TIMEOUT = 10
SCHEMA = "CREATE TABLE IF NOT EXISTS caller_name(phone TEXT PRIMARY KEY, name TEXT, checked_at TEXT);"
FETCH: Callable[[str], str] | None = None
NAME_FIELDS = ("name", "company", "llc", "entity", "caller_name", "legal_name")


def e164(phone: Any) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return "+1" + digits if len(digits) == 10 else ""


def _telnyx(number: str) -> str:
    from engine.public_data_enricher import _secret
    key = _secret("TELNYX_API_KEY")
    if not key:
        raise KeyError("no_key")
    req = urllib.request.Request(f"https://api.telnyx.com/v2/number_lookup/{number}?type=caller-name",
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:      # noqa: S310 (fixed https host)
        data = (json.loads(resp.read().decode()) or {}).get("data") or {}
    return str((data.get("caller_name") or {}).get("caller_name") or "").strip()


def db():
    return desk_state.database("caller_name.db", SCHEMA)


def cached(number: str, now: datetime) -> str | None:
    with db() as con:
        row = con.execute("SELECT name, checked_at FROM caller_name WHERE phone=?", (number,)).fetchone()
    if row and datetime.fromisoformat(row[1]) > now.astimezone(timezone.utc) - timedelta(days=CACHE_DAYS):
        return row[0] or ""
    return None


def lookup(phone: Any, now: datetime) -> str:
    """The registered caller name for a phone ("" when none or unknown). One paid lookup at most per number, cached 180 days."""
    number = e164(phone)
    if not number:
        return ""
    hit = cached(number, now)
    if hit is not None:
        return hit
    from engine import api_quota
    if not api_quota.claim("telnyx_cnam", now):
        return ""
    try:
        name = (FETCH or _telnyx)(number)
    except (urllib.error.URLError, OSError, ValueError, KeyError, TimeoutError) as exc:
        LOGGER.warning("caller name lookup for ...%s failed: %s", number[-4:], type(exc).__name__)
        return ""
    name = re.sub(r"\s+", " ", name).strip()
    with db() as con:
        con.execute("INSERT OR REPLACE INTO caller_name VALUES (?,?,?)", (number, name, now.astimezone(timezone.utc).isoformat()))
    return name


def _stopped(number: str, now: datetime) -> bool:
    """On the global phone stop list (the sender's do_not_contact_phones). An unreadable list = stopped (fail closed: no paid lookup)."""
    try:
        from core.script_loader import load
        st = load("national_autopilot").load_state()
        listed = {re.sub(r"\D", "", str(p))[-10:] for p in (st.get("do_not_contact_phones") or [])}
    except Exception:                                                # noqa: BLE001
        return True
    return number[-10:] in listed


def priority(buyer: dict[str, Any]) -> bool:
    return bool(isinstance(buyer, dict) and not buyer.get("withdrawn") and not buyer.get("do_not_contact")
                and (buyer.get("anti_circumvention_confirmed") or buyer.get("committed_price") or buyer.get("qualified")
                     or buyer.get("priority")))


def unnamed(buyer: dict[str, Any]) -> bool:
    return not any(str(buyer.get(f) or "").strip() for f in NAME_FIELDS)


def candidates(deals: dict[str, Any]) -> list[tuple[str, str]]:
    """(deal key, buyer key) for every confirmed / high-priority buyer phone with no name on record, confirmed first."""
    out: list[tuple[int, str, str]] = []
    for key, deal in deals.items():
        if not isinstance(deal, dict) or deal.get("stage") in ("DEAD", "ARCHIVED_DEAD"):
            continue
        agent = e164(deal.get("agent_phone"))
        for who, b in (deal.get("buyers") or {}).items():
            number = e164(who) if "@" not in str(who) else e164((b or {}).get("phone"))
            if not number or number == agent or not priority(b) or not unnamed(b) or b.get("caller_name_checked"):
                continue
            rank = 0 if b.get("anti_circumvention_confirmed") or b.get("committed_price") else 1
            out.append((rank, key, who))
    out.sort()
    return [(k, w) for _r, k, w in out]


def tick(now: datetime, *, limit: int = PER_RUN) -> int:
    """Runner hook: look up the next `limit` unnamed priority buyer phones and write what came back on their ledger rows."""
    if not ENABLED:
        return 0
    from engine import deal_ledger
    picks = candidates(deal_ledger.doc().get("deals") or {})
    done = 0
    for key, who in picks:
        if done >= limit:
            break
        deal = (deal_ledger.doc().get("deals") or {}).get(key) or {}
        b = (deal.get("buyers") or {}).get(who) or {}
        number = e164(who) if "@" not in str(who) else e164(b.get("phone"))
        if _stopped(number, now):
            continue
        name = lookup(number, now)
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
            row = ((data["deals"].get(key) or {}).get("buyers") or {}).get(who)
            if isinstance(row, dict):
                row["caller_name_checked"] = now.isoformat()
                if name and unnamed(row):
                    row["caller_name"] = name
                    row["caller_name_source"] = "telnyx_cnam"
        done += 1
    return done


RUNNER_HOOKS = {"caller_name": tick}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--run", action="store_true")
    p.add_argument("--status", action="store_true")
    a = p.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.run:
        print(json.dumps({"looked_up": tick(now)}))
        return 0
    from engine import deal_ledger
    print(json.dumps({"waiting": len(candidates(deal_ledger.doc().get("deals") or {}))}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
