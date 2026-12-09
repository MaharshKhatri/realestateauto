"""National Do Not Call registry scrub for automated texts to listing agents' cells (v5.6 item 24).

The FTC lets a registered seller download the registry by area code (the first five free); the data must be at most 31 days old when a call or
text is placed (16 CFR 310.4(b)(3)(iv)). This keeps the downloaded numbers in a local SQLite file (state/national_dnc.sqlite, git-ignored,
mode 600) and answers one question per phone:

    "clear"       the number's area code is covered by a download at most 31 days old and the number is not on it;
    "registered"  it is on the registry (never texted by software);
    "unscrubbed"  no download, or only an old one, covers its area code (the text goes to the hand-send list instead).

`python -m engine.national_dnc --load FILE [--date YYYY-MM-DD] [--area-codes 313,248]` loads one FTC download (re-loading an area code replaces
its numbers); `--status` lists the covered area codes and their age; `--check PHONE` prints the verdict (last four digits only).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_AGE_DAYS = 31
SCRUB = True                              # tests written before v5.6 pin this off (tests/conftest.py); production always scrubs


def path() -> Path:
    if os.environ.get("NATIONAL_DNC_DB"):
        return Path(os.environ["NATIONAL_DNC_DB"])
    return Path(os.environ.get("LEAD_SOURCING_STATE_DIR") or ROOT / "state") / "national_dnc.sqlite"


def digits10(phone: object) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d if len(d) == 10 else ""


@contextlib.contextmanager
def _db(create: bool = False):
    p = path()
    if not create and not p.exists():
        yield None
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=30)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS numbers(phone TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE IF NOT EXISTS areas(area TEXT PRIMARY KEY, list_date TEXT NOT NULL, count INTEGER NOT NULL)")
        yield con
        con.commit()
    finally:
        con.close()
    with contextlib.suppress(OSError):
        os.chmod(p, 0o600)


def parse_lines(lines: Iterable[str]) -> Iterable[str]:
    """FTC downloads: one number per line ('2015551234', '201,5551234', '201-555-1234'); headers and blanks are skipped."""
    for line in lines:
        number = digits10(line.split("#", 1)[0])
        if number:
            yield number


def load(lines: Iterable[str], list_date: date, area_codes: Iterable[str] = ()) -> dict[str, int]:
    """Replace the numbers of every area code in this download (and of `area_codes`, which may have none registered) and stamp its date."""
    numbers = sorted(set(parse_lines(lines)))
    areas = {n[:3] for n in numbers} | {re.sub(r"\D", "", a) for a in area_codes if re.sub(r"\D", "", a)}
    with _db(create=True) as con:
        for area in areas:
            con.execute("DELETE FROM numbers WHERE phone LIKE ?", (area + "%",))
        con.executemany("INSERT OR IGNORE INTO numbers(phone) VALUES (?)", ((n,) for n in numbers))
        for area in areas:
            count = sum(n.startswith(area) for n in numbers)
            con.execute("INSERT OR REPLACE INTO areas(area, list_date, count) VALUES (?,?,?)", (area, list_date.isoformat(), count))
    return {"areas": len(areas), "numbers": len(numbers)}


def _today(now: datetime | date | None) -> date:
    if now is None:
        return date.today()
    return now.date() if isinstance(now, datetime) else now


def status(phone: object, now: datetime | date | None = None) -> str:
    """"clear", "registered" or "unscrubbed" (see the module notes). A number that is not a 10-digit US number is "unscrubbed"."""
    number = digits10(phone)
    if not number:
        return "unscrubbed"
    try:
        with _db() as con:
            if con is None:
                return "unscrubbed"
            area = con.execute("SELECT list_date FROM areas WHERE area=?", (number[:3],)).fetchone()
            if not area or (_today(now) - date.fromisoformat(area[0])).days > MAX_AGE_DAYS:
                return "unscrubbed"
            return "registered" if con.execute("SELECT 1 FROM numbers WHERE phone=?", (number,)).fetchone() else "clear"
    except (sqlite3.Error, ValueError):
        return "unscrubbed"                                     # an unreadable file never clears a number


def coverage(now: datetime | date | None = None) -> list[dict[str, object]]:
    with _db() as con:
        if con is None:
            return []
        rows = con.execute("SELECT area, list_date, count FROM areas ORDER BY area").fetchall()
    out = []
    for area, listed, count in rows:
        age = (_today(now) - date.fromisoformat(listed)).days
        out.append({"area": area, "list_date": listed, "age_days": age, "numbers": count, "fresh": age <= MAX_AGE_DAYS})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--load", metavar="FILE")
    ap.add_argument("--date", help="the download's date (default today)")
    ap.add_argument("--area-codes", default="", help="area codes this download covers (comma separated), even with no numbers on it")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--check", metavar="PHONE")
    a = ap.parse_args(argv)
    if a.load:
        when = date.fromisoformat(a.date) if a.date else date.today()
        with open(a.load, encoding="utf-8", errors="replace") as fh:
            print(json.dumps(load(fh, when, a.area_codes.split(","))))
    if a.check:
        print(f"...{digits10(a.check)[-4:]}: {status(a.check)}")
    if a.status or not (a.load or a.check):
        print(json.dumps(coverage(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
