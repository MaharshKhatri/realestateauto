"""Funnel attribution and bounded exploration for sourcing and outbound selection."""
from __future__ import annotations

import hashlib
import re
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
    def number(value):
        match = re.fullmatch(r"\s*([\d,.]+)%?\s*",str(value or ""))
        try:
            return float(match[1].replace(",","")) if match else 0
        except ValueError:
            return 0
    original, current = number(row.get("original_list_price")), number(row.get("ask") or row.get("list_price"))
    if number(row.get("price_drop_pct")) >= 15 or original>0 and 0<current<=.85*original:
        return "price_drop"
    if any(t in text for t in ("estate", "probate", "absentee")):
        return "estate_absentee"
    if number(row.get("dom") or row.get("days_on_market")) >= 60 and any(t in text for t in ("vacant", "as-is", "investor special", "duplex")):
        return "distressed"
    return "other"


def dimensions(row,now):
    from engine.outreach_policy import zone_for
    zone=zone_for(row)
    market=str(row.get("city") or row.get("market") or "").split(",")[0].strip().lower()
    return (market,str(row.get("zip") or ""),str(row.get("cohort") or cohort(row)),
            str(row.get("subject_variant") or "original"),now.astimezone(zone).hour if zone else now.hour)


def log(stage, row, thread, event, now=None):
    if stage not in STAGES or not thread or not event:
        return
    now = now or datetime.now(timezone.utc)
    with desk_state.database("attribution.db", SCHEMA) as db:
        parent = db.execute("SELECT market,zip,cohort,variant,hour FROM funnel WHERE thread=? AND stage='sent' LIMIT 1", (thread,)).fetchone()
        dims = tuple(parent) if parent else dimensions(row,now)
        db.execute("INSERT OR IGNORE INTO funnel VALUES(?,?,?,?,?,?,?,?,?)",
                   (str(event) + ":" + stage, thread, stage, *dims, now.isoformat()))


def scores():
    """One outcome per thread, with a prior so a single reply cannot win a whole market."""
    path = desk_state.directory() / "attribution.db"
    if not path.exists():
        return {}
    with desk_state.database("attribution.db", SCHEMA) as db:
        rows = db.execute("SELECT thread,market,zip,cohort,variant,hour,stage FROM funnel").fetchall()
    threads = {}
    for row in rows:
        key = tuple(row[:6])
        threads[key] = max(threads.get(key, 0), STAGES[row["stage"]])
    totals = {}
    for (_, market, zip_code, group, variant, hour), reward in threads.items():
        for key in (market, (market,zip_code,group,variant,hour)):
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


def subject_for(row, now):
    """Keep an existing conversation's subject. Experiment only on first-touch seller mail."""
    if row.get("kind") or row.get("track") == "partner" or row.get("in_reply_to") or row.get("subject_variant"):
        return row
    street = str(row.get("street") or "").strip()
    if not street or not row.get("subject"):
        return row
    original = dict(row, subject_variant="original")
    alternative = dict(row, subject_variant="availability", subject=f"Availability of {street}")
    values = scores()
    # Use the approved original as the prior until we have evidence for a variant.
    key = dimensions(original, now)
    weights = {key: values.get(key, .21)}
    alt_key = dimensions(alternative, now)
    weights[alt_key] = values.get(alt_key, .2)
    return choose([original, alternative], key=lambda candidate: dimensions(candidate, now),
                  seed=(row.get("id") or street, now.date()), values=weights)


def prioritize(rows, now, *, values=None):
    """Rank candidates inside their original priority tier using observed funnel outcomes."""
    if len(rows) < 2:
        return rows
    values = scores() if values is None else values
    if not values:
        return rows
    tier = rows[0].get("tier") or rows[0].get("lead_tier")
    group = [row for row in rows if (row.get("tier") or row.get("lead_tier")) == tier]
    weights = {}
    for row in group:
        key = dimensions(row, now)
        weights[key] = values.get(key, values.get(key[0], .2))
    if len(set(weights.values())) < 2:
        return rows
    first = choose(group, key=lambda row: dimensions(row, now), seed=now.isoformat()[:16], values=weights)
    return [first, *(row for row in rows if row is not first)]
