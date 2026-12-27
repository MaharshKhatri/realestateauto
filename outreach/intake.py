"""Read host-owned observations, including updates to receipt rows. Never consume an outbox."""

from datetime import datetime

from sqlalchemy import select

from db.models import InboundReply

from . import bridge, events, governor, migration, policy
from .budget import ET
from .legacy import digest, point
from .store import atomic, flag, restrict


def email_feedback(c, item, now):
    if item["channel"] != "email" or item["outcome"] not in {
        "hard_bounce",
        "soft_bounce",
        "complaint",
        "spam_placement",
        "delivered",
    }:
        return
    ref = item["evidence"]
    matches = c.exec_driver_sql(
        "SELECT job_key FROM outreach_job WHERE channel='email' AND (job_key=? OR provider_id=?) AND recipient_hash=?",
        (ref, ref, digest(item["endpoint"])),
    ).all()
    if len(matches) == 1:
        governor.feedback(c, item["id"], matches[0][0], item["outcome"], now)
    elif item["outcome"] != "delivered":
        bridge.insert_event(
            c,
            "alert",
            item["id"],
            "unlinked_feedback",
            {"observation": item["id"]},
            now,
        )


def pull(engine, db, ledger, now):
    """Commit the sidecar first. Source IDs make re-reading after a crash harmless."""
    streams = {}
    with engine.connect() as c:
        emails = (
            c.execute(
                select(InboundReply.__table__)
                .where(InboundReply.id > bridge.position(c, "email_in"))
                .order_by(InboundReply.id)
            )
            .mappings()
            .all()
        )
        since = bridge.position(c, "sms_in")
    with migration.source(ledger) as src:
        texts = src.execute(
            "SELECT rowid AS n,* FROM inbound WHERE rowid>? ORDER BY rowid", (since,)
        ).fetchall()
        receipts = src.execute("SELECT * FROM desk_sms_receipt").fetchall()
    with atomic(db):
        for row in emails:
            key = row["message_id"]
            try:
                endpoint = point("email", row["from_email"] or "")
                if row["status"] == "opted_out":
                    restrict(db, "email", endpoint, "opt_out", key, now=now)
                if row["status"] == "bounce":
                    # A mailer daemon's address is never the bounced recipient.
                    flag(db, "bounce_review", key, "resolve_original_recipient", now)
                elif row["body_text"] and row["received_at"]:
                    events.record(
                        db,
                        {
                            "origin": "host_email",
                            "source_id": key,
                            "channel": "email",
                            "endpoint": endpoint,
                            "thread": row["in_reply_to"] or key,
                            "evidence": key,
                            "body": row["body_text"],
                            "outcome": "inbound",
                            "observed": int(
                                row["received_at"].replace(tzinfo=ET).timestamp()
                            ),
                        },
                        now,
                    )
                else:
                    flag(db, "identity_review", key, "incomplete_email", now)
            except ValueError:
                flag(db, "identity_review", key, "invalid_email", now)
            streams["email_in"] = row["id"]
        for row in texts:
            stamp = datetime.fromisoformat(row["received_at"])
            if stamp.tzinfo is None:
                raise ValueError("ambiguous SMS time")
            key = row["event_id"]
            if row["text"].strip():
                events.record(
                    db,
                    {
                        "origin": "host_sms/" + row["provider"],
                        "source_id": key,
                        "channel": "sms",
                        "endpoint": row["from_phone"],
                        "thread": row["message_id"] or key,
                        "evidence": key,
                        "body": row["text"],
                        "outcome": "inbound",
                        "observed": int(stamp.timestamp()),
                    },
                    now,
                )
            else:
                flag(db, "human_review", key, "media_only", now)
            streams["sms_in"] = row["n"]
    with migration.locked(engine) as c:
        changed = 0
        for row in receipts:
            item = dict(row)
            changed += bridge.insert_event(
                c, "receipt", digest(item), row["status"], item, now
            )
        for stream, n in streams.items():
            bridge.checkpoint(c, stream, n)
    return {"email": len(emails), "sms": len(texts), "receipt_changes": changed}


def inventory(c, now):
    result = {}
    for channel in policy.DISPATCH:
        pending = c.exec_driver_sql(
            "SELECT count(*) FROM outreach_feed WHERE channel=? AND status='pending'",
            (channel,),
        ).scalar()
        day = int(
            datetime.fromtimestamp(now, ET)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        verified = c.exec_driver_sql(
            """SELECT count(DISTINCT lower(json_extract(payload,'$.endpoint'))) FROM outreach_feed
          WHERE channel=? AND json_extract(payload,'$.created') BETWEEN ? AND ?
          AND json_extract(payload,'$.contact_verified')=1 AND json_extract(payload,'$.verification_until')>?
          AND length(json_extract(payload,'$.verification_evidence'))>0
          AND (channel='email' OR json_extract(payload,'$.line_type')='mobile')""",
            (channel, day, now, now),
        ).scalar()
        result[channel] = {
            **policy.depth(channel, pending),
            "host_verified_today": verified,
            "supply_floor": policy.SUPPLY[channel],
            "shortfall": max(0, policy.SUPPLY[channel] - verified),
        }
    return result
