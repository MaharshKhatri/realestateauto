"""Promotion evidence is bound to the canary batch and retained across restarts."""

import json
from datetime import datetime, timedelta

from .budget import ET
from .legacy import digest
from .policy import ordinal, warm
from .review import review_scores

COUNTERS = ("duplicates", "cap_breaches", "suppression_errors", "carrier_rejections")


def audit(con, now, kind, ref, **details):
    con.exec_driver_sql(
        "INSERT INTO outreach_audit(at,kind,ref,detail) VALUES(?,?,?,?)",
        (now, kind, ref, json.dumps(details, sort_keys=True)),
    )


def due_at(seed, now):
    d = datetime.fromtimestamp(now, ET).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    for _ in range(9):
        t = int(d.timestamp())
        if d.weekday() < 5 and warm(ordinal(seed, t), "gmail.com") * 10 >= 1000:
            return int((d + timedelta(days=1)).timestamp())
        d += timedelta(days=1)
    raise ValueError("invalid warmup calendar")


def score(rows, n):
    scores = review_scores(rows, n)
    if not scores["pass"] or not all(
        isinstance(r.get("reviewer"), str)
        and r["reviewer"].strip()
        and isinstance(r["thread_id"], str)
        and r["thread_id"].strip()
        for r in rows
    ):
        raise ValueError("quality evidence incomplete")
    return scores, {digest(r["thread_id"]): digest(r) for r in rows}


def decide(hours, delivered, batch, evidence, now):
    if hours < 24:
        raise ValueError("minimum 24 hours")
    if (
        not batch
        or evidence.get("canary_hash") != batch
        or not evidence.get("evidence_ref")
    ):
        raise ValueError("missing canary evidence")
    if (
        type(evidence.get("as_of")) is not int
        or not 0 <= now - evidence["as_of"] <= 3600
    ):
        raise ValueError("stale incident evidence")
    for k in COUNTERS:
        if type(evidence.get(k)) is not int or evidence[k] != 0:
            raise ValueError(k)
    fast = hours < 48
    if not (49 if fast else 45) <= delivered <= 50:
        raise ValueError("delivery below threshold")
    return "fast" if fast else "standard"


def promote(con, previous, delivered, now, evidence):
    hours = (now - previous["changed_at"]) / 3600
    if hours < 48 and not evidence:
        raise ValueError("48 hours or verified fast path required")
    mode = decide(hours, delivered, previous["canary_hash"], evidence or {}, now)
    rows = evidence["reviews"]
    size = 150 if mode == "fast" and len(rows) == 150 else 450
    scores, fingerprints = score(rows, size)
    start = con.exec_driver_sql("SELECT min(seeded) FROM outreach_mailbox").scalar()
    if con.exec_driver_sql("SELECT count(*) FROM outreach_mailbox").scalar() != 10:
        raise ValueError("full ten-account roster required")
    if con.exec_driver_sql(
        "SELECT 1 FROM outreach_audit WHERE at>=? AND kind IN ('duplicate','cap_breach','suppression_error','carrier_rejection') LIMIT 1",
        (previous["changed_at"],),
    ).first():
        raise ValueError("local incident")
    due = due_at(start, now) if size == 150 else None
    con.exec_driver_sql(
        "INSERT OR REPLACE INTO outreach_quality VALUES(1,?,?,?,?,?)",
        (mode, now, due, json.dumps(scores), json.dumps(fingerprints)),
    )
    audit(
        con,
        now,
        "promotion",
        previous["canary_hash"],
        path=mode,
        delivered=delivered,
        hours=hours,
        quality=scores,
        due=due,
        evidence_ref=evidence["evidence_ref"],
        as_of=evidence["as_of"],
        evidence_hash=digest(evidence),
        **{k: evidence[k] for k in COUNTERS},
    )
    return mode


def complete(con, now, rows):
    prev = con.exec_driver_sql(
        "SELECT reviews,due FROM outreach_quality WHERE id=1"
    ).first()
    if not prev:
        raise ValueError("missing promotion")
    scores, ids = score(rows, 450)
    if not json.loads(prev[0]).items() <= ids.items():
        raise ValueError("original sample changed")
    con.exec_driver_sql(
        "UPDATE outreach_quality SET due=NULL,scores=?,reviews=? WHERE id=1",
        (json.dumps(scores), json.dumps(ids)),
    )
    audit(
        con,
        now,
        "quality_closed",
        digest(ids),
        late=bool(prev[1] and now >= prev[1]),
        **scores,
    )
    return scores


def quality_current(con, now):
    row = con.exec_driver_sql("SELECT due FROM outreach_quality WHERE id=1").first()
    return bool(row and (row[0] is None or row[0] > now))
