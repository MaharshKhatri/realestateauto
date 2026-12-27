"""Aggregate health only. No raw contact addresses, message bodies or provider keys."""

from . import TARGETS


def metrics(db, now):
    def counts(sql):
        return dict(db.execute(sql))

    def count(sql, args=()):
        return db.execute(sql, args).fetchone()[0]

    def sla(column):
        return count(
            f"SELECT count(*) FROM reply_sla WHERE answered IS NULL AND {column}<?",
            (now,),
        )

    depths = {}
    for channel, target in TARGETS.items():
        jobs = count(
            "SELECT count(*) FROM send_job j JOIN decision d ON d.id=j.decision_id WHERE j.status='queued' AND d.channel=? AND d.expires>?",
            (channel, now),
        )
        days = jobs / target
        depths[channel] = {
            "scheduled": jobs,
            "days_at_target": days,
            "band": "page"
            if days <= 1
            else "critical"
            if days <= 3
            else "warn"
            if days <= 5
            else "under_10"
            if days < 10
            else "ok",
        }
    oldest = count(
        "SELECT min(due) FROM send_job WHERE status='queued' AND due<=?", (now,)
    )
    return {
        "as_of": now,
        "live_send_permitted": False,
        "spend_enabled_cents": 0,
        "mode": "offline",
        "events": counts("SELECT channel,count(*) FROM observation GROUP BY channel"),
        "outcomes": counts("SELECT outcome,count(*) FROM observation GROUP BY outcome"),
        "classification": counts(
            "SELECT category,count(*) FROM observation WHERE outcome='inbound' GROUP BY category"
        ),
        "exceptions": counts(
            "SELECT kind,count(*) FROM exception WHERE resolved IS NULL GROUP BY kind"
        ),
        "restrictions": counts("SELECT kind,count(*) FROM restriction GROUP BY kind"),
        "jobs": counts("SELECT status,count(*) FROM send_job GROUP BY status"),
        "holds": counts(
            "SELECT reason,count(*) FROM send_job WHERE status='held' GROUP BY reason"
        ),
        "queue_age_seconds": None if oldest is None else now - oldest,
        "simulated_depth": depths,
        "sla": {
            "open": count("SELECT count(*) FROM reply_sla WHERE answered IS NULL"),
            "unknown_time": count(
                "SELECT count(*) FROM reply_sla WHERE answered IS NULL AND due IS NULL"
            ),
            "missed_target": sla("due"),
            "past_30m": sla("hard_due"),
            "past_4h": sla("business_due"),
            "answered_late": count("SELECT count(*) FROM reply_sla WHERE answered>due"),
        },
        "database_bytes": count("PRAGMA page_count") * count("PRAGMA page_size"),
        "provider_health": "unverified",
        "historical_coverage": "unverified",
    }


def router(path, read_token):
    """Optional unmounted internal FastAPI adapter. Requires an explicit internal credential."""
    import hmac
    import time
    from contextlib import closing

    from fastapi import APIRouter, Header, HTTPException

    from .store import open_store

    if not read_token or len(read_token) < 32 or not read_token.isascii():
        raise ValueError("Internal read token required")
    api = APIRouter(prefix="/outreach")

    @api.get("/health")
    @api.get("/metrics")
    def report(authorization: str = Header(default="")):
        if not hmac.compare_digest(
            authorization.encode(), ("Bearer " + read_token).encode()
        ):
            raise HTTPException(401)
        with closing(open_store(path)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return metrics(db, int(time.time()))

    return api
