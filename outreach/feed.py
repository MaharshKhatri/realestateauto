"""Consume one trusted host decision per worker. Provider calls never own the feed lock."""

import json
import time
from contextlib import closing

from . import governor, scheduled
from .bridge import insert_event
from .eligibility import Deferred
from .migration import locked
from .store import open_store


def claim(engine, channel, now):
    with locked(engine) as c:
        if c.exec_driver_sql("SELECT stage FROM outreach_release").scalar() != "ramp":
            return None
        # Only a decision without any submission claim can safely resume after process death.
        for key, state in c.exec_driver_sql(
            """SELECT f.job_key,j.state FROM outreach_feed f
                LEFT JOIN outreach_job j USING(job_key)
                WHERE f.status='claimed' AND f.lease<=?""",
            (now,),
        ).all():
            status = (
                "pending" if not state else ("held" if state == "queued" else state)
            )
            c.exec_driver_sql(
                "UPDATE outreach_feed SET status=?,lease=NULL,changed=? WHERE job_key=?",
                (status, now, key),
            )
            if state:
                insert_event(c, "recovery", key, status, {"job_key": key}, now)
        row = c.exec_driver_sql(
            """SELECT job_key,payload,excluded FROM outreach_feed
             WHERE channel=? AND status='pending' AND due<=? ORDER BY due,job_key LIMIT 1""",
            (channel, now),
        ).first()
        if not row:
            return None
        c.exec_driver_sql(
            "UPDATE outreach_feed SET lease=?,status='claimed',changed=? WHERE job_key=?",
            (now + 180, now, row[0]),
        )
        return row[0], json.loads(row[1]), row[2]


def once(engine, path, channel, stop, *, deliver=None, clock=time.time):
    if stop.is_set():
        return "stopping"
    now = int(clock())
    item = claim(engine, channel, now)
    if not item:
        return "idle"
    key, d, _excluded = item
    ids = {
        "lead_id": d["lead_id"],
        "contact_id": d["contact_id"],
        "property_id": int(d["property_id"]),
    }
    due = d["due"]
    reason = None
    try:
        if stop.is_set():
            raise Deferred("shutdown", now)
        with closing(open_store(path)) as db:
            state = (deliver or scheduled.deliver_due)(engine, db, ids, d)
    except scheduled.AuthenticationRefused as exc:
        with locked(engine) as c:
            governor.failover(c, exc.box, key, int(clock()))
        state = "pending"
        due = int(clock())
        reason = "auth_failover"
    except Deferred as exc:
        if channel == "email":
            with locked(engine) as c:
                if c.exec_driver_sql(
                    "DELETE FROM outreach_job WHERE job_key=? AND channel='email' AND state='deferred'",
                    (key,),
                ).rowcount:
                    c.exec_driver_sql(
                        "DELETE FROM outreach_dispatch WHERE job_key=?", (key,)
                    )
        state = "pending"
        due = exc.due
        reason = str(exc)
    except Exception as exc:  # noqa: BLE001 - a committed submission must never go back on the queue
        reason = type(exc).__name__
        state = "held"
    with locked(engine) as c:
        result = c.exec_driver_sql(
            "SELECT state,provider_id FROM outreach_job WHERE job_key=?", (key,)
        ).first()
        if result:
            state = "held" if result[0] == "queued" else result[0]
        c.exec_driver_sql(
            """UPDATE outreach_feed SET status=?,due=?,lease=NULL,changed=?,last_reason=?
            WHERE job_key=? AND status='claimed'""",
            (state, due, int(clock()), reason, key),
        )
        if state != "pending":
            insert_event(
                c,
                "dispatch",
                key,
                state,
                {
                    **ids,
                    "channel": channel,
                    "job_key": key,
                    "reason": reason,
                    "message_id": result[1] if result else None,
                },
                int(clock()),
            )
    return state
