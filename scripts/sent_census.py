"""Read-only census: what every sending mailbox REALLY sent today, straight from its own Gmail Sent folder.

    python scripts/sent_census.py                 # today (Eastern), every mailbox, a table
    python scripts/sent_census.py --date 2026-12-10 --json

Why (2026-12-10): the operator read the primary Gmail only and believed the ten pool mailboxes sent nothing, while the digest's
"sent in 24 h" numbers are the desk's own ledger over a rolling window. This asks each mailbox itself. For every mailbox it signs in,
opens Sent READ-ONLY (BODY.PEEK headers only: nothing is marked, moved or sent) and counts the messages dated that Eastern day:

    new        first messages to someone else (cold openers, buyer notes, first offers)
    replies    "Re:" / "Fwd:" messages to someone else
    self       notes to ourselves (digests, alerts: never outreach)
    desk       what the desk's ledger says this mailbox sent that day (cross-check)

A mailbox that can't be read prints the exception name only (never a password). Prints no recipient address, name or subject.
"""
from __future__ import annotations

import argparse
import contextlib
import email.utils
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import national_autopilot as na  # noqa: E402

REPLY_PREFIXES = ("re:", "fwd:", "fw:")


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Midnight to midnight Eastern, in UTC."""
    start = datetime(day.year, day.month, day.day, tzinfo=na.ET)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def classify(headers: Iterable[dict[str, str]], own: str, day: date) -> dict[str, int]:
    """Pure: count one mailbox's Sent headers ({"to", "cc", "bcc", "subject", "date"}) dated `day` (Eastern)."""
    lo, hi = day_bounds(day)
    own = own.lower()
    out = {"new": 0, "replies": 0, "self": 0}
    for h in headers:
        try:
            when = email.utils.parsedate_to_datetime(str(h.get("date") or ""))
        except (TypeError, ValueError):
            continue
        if when is None:
            continue
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        if not (lo <= when.astimezone(timezone.utc) < hi):
            continue
        raw = [str(h.get(k) or "") for k in ("to", "cc", "bcc") if h.get(k)]
        addrs = {a.lower() for _n, a in email.utils.getaddresses(raw) if a}
        if not addrs or all(a == own for a in addrs):
            out["self"] += 1
        elif str(h.get("subject") or "").lstrip().lower().startswith(REPLY_PREFIXES):
            out["replies"] += 1
        else:
            out["new"] += 1
    return out


def read_sent_headers(account: na.Account, day: date) -> list[dict[str, str]]:
    """One mailbox's Sent headers since the day before `day` (IMAP SINCE is by date; classify() keeps the Eastern day). Read-only."""
    conn, _user = na.imap_connect(account)
    try:
        typ, _ = conn.select(f'"{na._sent_folder(conn)}"', readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open the Sent folder")
        since = (day - timedelta(days=1)).strftime("%d-%b-%Y")
        typ, data = conn.uid("search", None, "SINCE", since)
        if typ != "OK":
            raise OSError("IMAP search failed")
        ids = data[0].split() if data and data[0] else []
        rows = []
        for _uid, msg in na._fetch_headers(conn, ids, "TO CC BCC SUBJECT DATE", uid=True):
            rows.append({k: str(msg.get(k.capitalize()) or msg.get(k) or "") for k in ("to", "cc", "bcc", "subject", "date")})
        return rows
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


def desk_count(st: dict[str, Any], account_id: str, day: date) -> int:
    """The desk's own ledger for that Eastern day (every external kind, like mailbox_sends_24h)."""
    lo, hi = day_bounds(day)
    return na.mailbox_sends_24h(st, hi, account_id, hours=(hi - lo).total_seconds() / 3600)


def census(day: date, *, reader=read_sent_headers, accounts: list[na.Account] | None = None,
           st: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    accounts = accounts if accounts is not None else na.load_accounts()
    st = st if st is not None else na.load_state()
    now = min(datetime.now(timezone.utc), day_bounds(day)[1])
    rows = []
    for a in accounts:
        row: dict[str, Any] = {"id": a.id, "mailbox": a.user, "cap": na.account_cap(a, st, now), "desk": desk_count(st, a.id, day)}
        try:
            row.update(classify(reader(a, day), a.user or "", day))
            row["outreach"] = row["new"] + row["replies"]
        except Exception as exc:  # noqa: BLE001 - one unreadable mailbox never hides the others
            row["error"] = type(exc).__name__
        rows.append(row)
    return rows


def render(rows: list[dict[str, Any]], day: date) -> list[str]:
    out = [f"Gmail Sent census for {day.isoformat()} (Eastern), read-only",
           f"{'mailbox':<8} {'address':<42} {'new':>4} {'re:':>4} {'total':>5} {'cap':>4} {'desk':>5} {'self':>5}"]
    tot = {"new": 0, "replies": 0, "outreach": 0, "desk": 0}
    for r in rows:
        if "error" in r:
            out.append(f"{r['id']:<8} {r['mailbox']:<42} UNREADABLE ({r['error']})  desk ledger {r['desk']}")
            continue
        for k in tot:
            tot[k] += int(r.get(k) or 0)
        out.append(f"{r['id']:<8} {r['mailbox']:<42} {r['new']:>4} {r['replies']:>4} {r['outreach']:>5} {r['cap']:>4} {r['desk']:>5} {r['self']:>5}")
    out.append(f"TOTAL to other people: {tot['outreach']} ({tot['new']} new + {tot['replies']} replies); desk ledger {tot['desk']}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="Eastern day, YYYY-MM-DD (default today)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    day = date.fromisoformat(args.date) if args.date else datetime.now(na.ET).date()
    rows = census(day)
    print(json.dumps({"date": day.isoformat(), "rows": rows}, indent=1) if args.json else "\n".join(render(rows, day)))
    return 1 if any("error" in r for r in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
