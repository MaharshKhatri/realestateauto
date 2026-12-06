"""Funnel attribution and bounded exploration for sourcing and outbound selection."""
from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timezone

from engine import desk_state

STAGES = {"sent": 0, "replied": 1, "floor": 3, "walkthrough": 5, "buyer_match": 8, "closed": 20}
SCHEMA = """CREATE TABLE IF NOT EXISTS funnel(event TEXT PRIMARY KEY, thread TEXT, stage TEXT,
market TEXT, zip TEXT, cohort TEXT, variant TEXT, hour INTEGER, created TEXT);
CREATE INDEX IF NOT EXISTS funnel_thread ON funnel(thread);
CREATE INDEX IF NOT EXISTS funnel_market ON funnel(market,cohort,variant);"""


def cohort(row):
    text = " ".join(str(row.get(k) or "") for k in ("signals", "condition", "description", "status", "remarks")).lower()
    if any(t in text for t in ("back on market", "back-on-market", "fell out", "fell through")):
        return "back_on_market"
    if float(row.get("price_drop_pct") or 0) >= 15:
        return "price_drop"
    if any(t in text for t in ("estate", "probate", "absentee")):
        return "estate_absentee"
    if any(t in text for t in ("vacant", "as-is", "investor special", "duplex")):
        return "distressed"
    return "other"


def log(stage, row, thread, event, now=None):
    if stage not in STAGES or not thread or not event:
        return
    now = now or datetime.now(timezone.utc)
    with desk_state.database("attribution.db", SCHEMA) as db:
        parent = db.execute("SELECT market,zip,cohort,variant,hour FROM funnel WHERE thread=? AND stage='sent' LIMIT 1", (thread,)).fetchone()
        dims = tuple(parent) if parent else (str(row.get("market") or row.get("city") or "").lower(),
                str(row.get("zip") or ""), str(row.get("cohort") or cohort(row)),
                str(row.get("subject_variant") or "original"), now.hour)
        db.execute("INSERT OR IGNORE INTO funnel VALUES(?,?,?,?,?,?,?,?,?)",
                   (str(event) + ":" + stage, thread, stage, *dims, now.isoformat()))


def scores():
    """One outcome per thread, with a prior so a single reply cannot win a whole market."""
    path = desk_state.directory() / "attribution.db"
    if not path.exists():
        return {}
    with desk_state.database("attribution.db", SCHEMA) as db:
        rows = db.execute("SELECT thread,market,cohort,variant,hour,stage FROM funnel").fetchall()
    threads = {}
    for row in rows:
        key = tuple(row[:5])
        threads[key] = max(threads.get(key, 0), STAGES[row["stage"]])
    totals = {}
    for (_, market, group, variant, hour), reward in threads.items():
        for key in (market, (market, group, variant, hour)):
            n, value = totals.get(key, (0, 0))
            totals[key] = n + 1, value + reward
    return {key: (reward + 1) / (n + 5) for key, (n, reward) in totals.items()}


def choose(rows, *, key, seed, values=None):
    if not rows:
        return None
    rng = random.Random(hashlib.sha256(str(seed).encode()).digest())
    if rng.random() < .15:
        return rng.choice(list(rows))
    values = scores() if values is None else values
    return max(rows, key=lambda row: (values.get(key(row), .2), rng.random()))
