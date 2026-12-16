"""Telnyx number-type lookup before the first text to a number (operator 2026-12-12).

A cold or program text to a landline is a wasted send and a carrier strike (40021 / 40001 ...). Before the FIRST text to a number we
have never texted and that never texted us, one Telnyx Number Lookup (GET /v2/number_lookup/{+1...}?type=carrier) reads the line type:
"fixed line" / "landline" = never text it (the gateway's stop list, reason "carrier lookup: landline"); with the mobile-only profile
(SMS_MOBILE_ONLY, default on) any other non-mobile type (voip, toll free ...) is skipped too, without a stop entry; a lookup that fails = send as before (the lookup saves money, it is not a compliance gate, so it fails open). Answers are cached for 180
days; every paid lookup is one row (day, phone, type), so the daily cost is counted, never guessed. Switch: SMS_CARRIER_LOOKUP (on by
default; needs TELNYX_API_KEY). Daily cap SMS_LOOKUP_DAILY_CAP (300). Price per lookup TELNYX_LOOKUP_PRICE_USD (0.005, the operator's
figure, not read from Telnyx's price page)."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from engine import desk_state

ET = ZoneInfo("America/New_York")
CACHE_DAYS = 180
TIMEOUT = 8
LANDLINE_TYPES = {"fixed line", "fixed_line", "landline", "fixed"}
SCHEMA = """CREATE TABLE IF NOT EXISTS carrier_lookup(phone TEXT PRIMARY KEY, line_type TEXT, carrier TEXT, checked_at TEXT);
CREATE TABLE IF NOT EXISTS carrier_lookup_spend(id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, phone TEXT, line_type TEXT, ok INTEGER);
CREATE INDEX IF NOT EXISTS carrier_lookup_spend_day ON carrier_lookup_spend(day);"""

FETCH = None                                    # test seam: fn(e164) -> (line_type, carrier) or raises


def enabled() -> bool:
    return os.getenv("SMS_CARRIER_LOOKUP", "on").strip().lower() not in ("0", "off", "false", "no") and bool(
        FETCH or os.getenv("TELNYX_API_KEY"))


def price() -> float:
    try:
        return float(os.getenv("TELNYX_LOOKUP_PRICE_USD", "0.005"))
    except ValueError:
        return 0.005


def daily_cap() -> int:
    try:
        return int(os.getenv("SMS_LOOKUP_DAILY_CAP", "300"))
    except ValueError:
        return 300


def db(state_dir=None):
    return desk_state.database("carrier_lookup.db", SCHEMA, root=Path(state_dir) if state_dir else None)


def e164(phone) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return "+1" + digits if len(digits) == 10 else ""


def record(phone, kind: str, *, carrier: str = "", now: datetime | None = None, state_dir=None) -> bool:
    """Persist a known line type (e.g., 'voip' learned from Telnyx 40021) in the local carrier cache."""
    number = e164(phone)
    line = str(kind or "").strip().lower()
    if not number or not line:
        return False
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    with db(state_dir) as con:
        con.execute("INSERT OR REPLACE INTO carrier_lookup VALUES (?,?,?,?)", (number, line, str(carrier or ""), ts))
    return True


def _telnyx(number):
    req = urllib.request.Request(f"https://api.telnyx.com/v2/number_lookup/{number}?type=carrier",
                                 headers={"Authorization": f"Bearer {os.environ['TELNYX_API_KEY']}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:     # noqa: S310 (fixed https host)
        data = (json.loads(resp.read().decode()) or {}).get("data") or {}
    carrier = data.get("carrier") or {}
    return str(carrier.get("type") or "").strip().lower(), str(carrier.get("name") or "")


def cached(phone, now, state_dir=None):
    number = e164(phone)
    if not number:
        return None
    with db(state_dir) as con:
        row = con.execute("SELECT line_type, checked_at FROM carrier_lookup WHERE phone=?", (number,)).fetchone()
    if row and datetime.fromisoformat(row[1]) > now.astimezone(timezone.utc) - timedelta(days=CACHE_DAYS):
        return row[0]
    return None


def line_type(phone, now, state_dir=None):
    """-> the number's line type ("mobile", "fixed line", "voip", ...), "" when unknown. One paid lookup at most, cached."""
    number = e164(phone)
    if not number:
        return ""
    hit = cached(number, now, state_dir)
    if hit is not None:
        return hit
    if not enabled():
        return ""
    day = now.astimezone(ET).date().isoformat()
    with db(state_dir) as con:
        used = con.execute("SELECT COUNT(*) FROM carrier_lookup_spend WHERE day=?", (day,)).fetchone()[0]
    if used >= daily_cap():
        return ""
    try:
        kind, carrier = (FETCH or _telnyx)(number)
        ok = 1
    except (urllib.error.URLError, OSError, ValueError, KeyError, TimeoutError):
        kind, carrier, ok = "", "", 0
    with db(state_dir) as con:
        con.execute("INSERT INTO carrier_lookup_spend(day, phone, line_type, ok) VALUES (?,?,?,?)", (day, number[-4:], kind, ok))
        if ok:
            con.execute("INSERT OR REPLACE INTO carrier_lookup VALUES (?,?,?,?)",
                        (number, kind, carrier, now.astimezone(timezone.utc).isoformat()))
    return kind


MOBILE_TYPES = {"mobile", "wireless", "cellular", "cell"}


def mobile_only() -> bool:
    """v7.3 (Dec 12): our Telnyx messaging profile is mobile-only, so Telnyx itself refuses every non-mobile destination with 40021 ("Destination
    is not a mobile phone"): 179 refusals in 7 days, 12 of 15 measured on VoIP lines. With SMS_MOBILE_ONLY on (default) a first text goes only
    to a number the lookup calls mobile; set it off if the profile's mobile-only setting is ever turned off."""
    return os.getenv("SMS_MOBILE_ONLY", "on").strip().lower() not in ("0", "off", "false", "no")


def skip_types():
    """Line types never texted first, when SMS_MOBILE_ONLY is off. Default: fixed lines only. Measured 2026-12-12 (15 + 15 numbers): 12 of
    15 numbers that failed 40021 were VoIP (Twilio, Vonage) and 1 was a fixed line; numbers that text us first are never screened."""
    raw = os.getenv("SMS_LOOKUP_SKIP_TYPES")
    return {t.strip().lower() for t in raw.split(",") if t.strip()} if raw else LANDLINE_TYPES


def is_landline(kind) -> bool:
    """True = do not send a first text to this line type. An unknown type (lookup failed / over the daily cap) is never skipped."""
    kind = str(kind or "").strip().lower()
    if not kind:
        return False
    if mobile_only():
        return kind not in MOBILE_TYPES
    return kind in skip_types()


def is_fixed(kind) -> bool:
    return str(kind or "").strip().lower() in LANDLINE_TYPES


def report(day=None, state_dir=None, now=None):
    """Counts and dollars for one Eastern day (default today): {"day", "lookups", "failed", "landlines", "cost_usd"}."""
    day = day or (now or datetime.now(timezone.utc)).astimezone(ET).date().isoformat()
    with db(state_dir) as con:
        rows = con.execute("SELECT line_type, ok FROM carrier_lookup_spend WHERE day=?", (day,)).fetchall()
    lookups = len(rows)
    return {"day": day, "lookups": lookups, "failed": sum(1 for _, ok in rows if not ok),
            "skipped": sum(1 for kind, _ in rows if is_landline(kind)),
            "by_type": {k or "unknown": sum(1 for kind, _ in rows if (kind or "unknown") == (k or "unknown"))
                        for k in {kind for kind, _ in rows}},
            "cost_usd": round(lookups * price(), 4)}


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--report", nargs="?", const="", help="daily lookup count and cost (YYYY-MM-DD, default today)")
    p.add_argument("--days", type=int, default=0, help="also the previous N days")
    a = p.parse_args()
    today = datetime.now(timezone.utc).astimezone(ET).date()
    start = datetime.fromisoformat(a.report).date() if a.report else today
    for i in range(a.days + 1):
        print(json.dumps(report((start - timedelta(days=i)).isoformat(), state_dir=os.getenv("SMS_STATE_DIR"))))
