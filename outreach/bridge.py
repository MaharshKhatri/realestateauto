"""Durable inbox and return journal in the host's own SQLAlchemy database."""

import json
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal

from sqlalchemy import select

from db.models import Interaction, Lead, Property, Valuation
from engine import quant_pricing

from . import MARKETS
from .legacy import digest
from .migration import locked
from .promotion import audit
from .store import import_stops


def ceiling(con, ids, decision):
    """Consult current host valuation, local underwriting model and recorded offer."""
    market = decision["market"]
    row = con.execute(
        select(
            Property.city,
            Property.annual_taxes,
            Valuation.id,
            Valuation.arv_estimate,
            Valuation.est_repair_cost,
            Valuation.mao_conservative,
            Lead.offer_amount,
        )
        .select_from(Property)
        .join(Valuation, Property.id == Valuation.property_id)
        .join(Lead, Property.id == Lead.property_id)
        .where(
            Property.id == ids["property_id"],
            Lead.id == ids["lead_id"],
            Valuation.is_current.is_(True),
        )
    ).one_or_none()
    if (
        not row
        or row.city != market
        or market not in MARKETS
        or row.id != decision["valuation_id"]
    ):
        raise ValueError("valuation unavailable")
    values = (
        row.arv_estimate,
        row.est_repair_cost,
        row.annual_taxes,
        row.mao_conservative,
        row.offer_amount,
    )
    if (
        any(v is None or not Decimal(str(v)).is_finite() or v < 0 for v in values)
        or not row.arv_estimate
    ):
        raise ValueError("unknown offer input")
    state = MARKETS[market][0]
    cfg = quant_pricing.costs_for(state, city=market)
    if cfg.get("state_code") != state:
        raise ValueError("unsupported valuation profile")
    result = quant_pricing.quant_offer(
        arv=row.arv_estimate,
        repairs=row.est_repair_cost,
        annual_taxes=row.annual_taxes,
        cfg=cfg,
    )
    cap = int(
        (
            Decimal(str(min(result.mao_walkaway, row.mao_conservative))) * 100
        ).to_integral_value(rounding=ROUND_FLOOR)
    )
    amount = decision["offer_cents"]
    if (
        type(amount) is not int
        or not 0 < amount <= cap
        or Decimal(str(row.offer_amount)) * 100 != amount
    ):
        raise ValueError("offer exceeds or differs from host authorization")
    return cap


def offer_body(address, amount):
    return f"Khatri Acquisitions. Would you consider a nonbinding offer of ${Decimal(amount) / 100:,.2f} for {address}?"


def insert_event(c, origin, source_id, kind, payload, now):
    """One return per source key. Link a commercial interaction only with validated keys."""
    key = digest(origin, str(source_id))
    packed = json.dumps(payload, sort_keys=True, allow_nan=False)
    result = c.exec_driver_sql(
        "INSERT INTO outreach_event VALUES(?,?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING",
        (key, origin, str(source_id), kind, packed, now),
    )
    if not result.rowcount:
        old = c.exec_driver_sql(
            "SELECT kind,payload FROM outreach_event WHERE event_key=?", (key,)
        ).first()
        if tuple(old) != (kind, packed):
            raise ValueError("conflicting source event")
        return False
    if payload.get("lead_id") and payload.get("channel") in {"email", "sms"}:
        c.execute(
            Interaction.__table__.insert().values(
                lead_id=payload["lead_id"],
                contact_id=payload.get("contact_id"),
                channel=payload["channel"],
                outcome=kind[:32],
                debrief_json={"outreach_source": key, **payload},
                email_message_id=payload.get("message_id")
                if payload["channel"] == "email"
                else None,
                occurred_at=datetime.fromtimestamp(now, UTC).replace(tzinfo=None),
            )
        )
    return True


def position(c, stream):
    return (
        c.exec_driver_sql(
            "SELECT position FROM outreach_cursor WHERE stream=?", (stream,)
        ).scalar()
        or 0
    )


def checkpoint(c, stream, value):
    c.exec_driver_sql(
        "INSERT INTO outreach_cursor VALUES(?,?) ON CONFLICT(stream) DO UPDATE SET position=max(position,excluded.position)",
        (stream, value),
    )


def publish(engine, d):
    """Trusted host producer. The approval binds immutable host IDs and reviewed wording."""
    from .dispatch import contact_record
    from .legacy import point

    ids = {
        "contact_id": d["contact_id"],
        "lead_id": d["lead_id"],
        "property_id": int(d["property_id"]),
    }
    if (
        type(d["due"]) is not int
        or type(d["revision"]) is not int
        or d["revision"] < 1
        or not d["id"]
    ):
        raise ValueError("invalid decision")
    with locked(engine) as c:
        endpoint = contact_record(c, ids, d["channel"])
        if (
            point(d["channel"], d["endpoint"]) != endpoint
            or not d["approval_ref"]
            or d["approved_digest"]
            != digest(
                ids,
                d["channel"],
                endpoint,
                d.get("subject", "").strip(),
                d["body"].strip(),
            )
        ):
            raise ValueError("decision identity or content mismatch")
        if d["purpose"] == "reviewed_offer":
            ceiling(c, ids, d)
        key = digest(d["channel"], d["id"], d["revision"])
        old = c.exec_driver_sql(
            "SELECT fingerprint FROM outreach_feed WHERE job_key=?", (key,)
        ).scalar()
        if old:
            if old != digest(d):
                raise ValueError("immutable revision conflict")
            return "duplicate"
        ident = c.execute(
            Interaction.__table__.insert().values(
                lead_id=ids["lead_id"],
                contact_id=ids["contact_id"],
                channel=d["channel"],
                outcome="outreach_due",
                debrief_json={"outreach": d},
            )
        ).inserted_primary_key[0]
        stage(c, d, ident)
        return "pending"


def stage(c, d, ident):
    key = digest(d["channel"], d["id"], d["revision"])
    fp = digest(d)
    old = c.exec_driver_sql(
        "SELECT fingerprint FROM outreach_feed WHERE job_key=?", (key,)
    ).scalar()
    if old:
        if old != fp:
            raise ValueError("immutable revision conflict")
        return
    prior = c.exec_driver_sql(
        """SELECT job_key,status,json_extract(payload,'$.revision')
        FROM outreach_feed WHERE channel=? AND json_extract(payload,'$.id')=? ORDER BY 3 DESC LIMIT 1""",
        (d["channel"], d["id"]),
    ).first()
    if prior:
        if prior[2] >= d["revision"] or prior[1] not in {"pending", "held"}:
            raise ValueError("prior effect requires review")
        c.exec_driver_sql(
            "UPDATE outreach_feed SET status='superseded' WHERE job_key=?", (prior[0],)
        )
    c.exec_driver_sql(
        """INSERT INTO outreach_feed(job_key,channel,due,payload,fingerprint,changed)
           VALUES(?,?,?,?,?,?)""",
        (key, d["channel"], d["due"], json.dumps(d, sort_keys=True), fp, d["created"]),
    )
    audit(c, d["created"], "host_decision", key, interaction=ident)


def collect(engine):
    with locked(engine) as c:
        stream = "interactions"
        rows = c.execute(
            select(
                Interaction.id,
                Interaction.debrief_json,
                Interaction.contact_id,
                Interaction.lead_id,
                Interaction.channel,
            )
            .where(
                Interaction.id > position(c, stream),
                Interaction.outcome == "outreach_due",
            )
            .order_by(Interaction.id)
            .limit(1000)
        ).all()
        for row in rows:
            d = row.debrief_json["outreach"]
            if (d["contact_id"], d["lead_id"], d["channel"]) != (
                row.contact_id,
                row.lead_id,
                row.channel,
            ):
                raise ValueError("host linkage mismatch")
            stage(c, d, row.id)
            checkpoint(c, stream, row.id)
        return len(rows)


def mirror(engine, db, now):
    """Replay-safe export. The source cursor commits with its host rows."""
    total = 0
    with locked(engine) as c:
        for stream in ("restriction", "observation", "exception"):
            last = position(c, stream)
            for row in db.execute(
                f"SELECT rowid AS n,* FROM {stream} WHERE rowid>? ORDER BY rowid",
                (last,),
            ):
                item = dict(row)
                n = item.pop("n")
                if stream == "observation":
                    import zlib

                    blob = item.pop("compressed", None)
                    if blob is not None:
                        item["body"] = zlib.decompress(blob).decode()
                    kind = item["outcome"]
                    ref = item["source_id"]
                    origin = "observation/" + item["origin"]
                    sla = db.execute(
                        "SELECT * FROM reply_sla WHERE inbound=?", (item["id"],)
                    ).fetchone()
                    if sla:
                        total += insert_event(
                            c,
                            "question",
                            item["id"],
                            "question",
                            {
                                "thread": item["thread"],
                                "due": sla["due"],
                                "source_id": ref,
                            },
                            now,
                        )
                    if item.get("prior") and kind == "manual_reply":
                        closed = db.execute(
                            "SELECT inbound FROM reply_sla WHERE answered_by=?",
                            (item["id"],),
                        ).fetchone()
                        if closed:
                            total += insert_event(
                                c,
                                "answered",
                                item["id"],
                                "answered",
                                {"inbound": closed[0]},
                                now,
                            )
                else:
                    item.pop("recorded", None)
                    item.pop("resolved", None)
                    kind = origin = stream
                    ref = item["id"]
                inserted = insert_event(c, origin, ref, kind, item, now)
                if inserted and stream == "observation":
                    from .intake import email_feedback

                    email_feedback(c, item, now)
                total += inserted
                checkpoint(c, stream, n)
    return total


def restore_restrictions(engine, db):
    """Rehydrate permanent restrictions from the host journal before reading a restored store."""
    with engine.connect() as c:
        records = [
            json.loads(r[0])
            for r in c.exec_driver_sql(
                "SELECT payload FROM outreach_event WHERE origin='restriction'"
            )
        ]
    if not records:
        return 0
    return import_stops(
        db,
        (
            (r["kind"], r["target"], r["reason"], r["source"], None)
            for r in records
            if r["expires"] is None
        ),
    )


def recover_review(engine, db, now):
    restore_restrictions(engine, db)
    with locked(engine) as c:
        c.exec_driver_sql(
            "DELETE FROM outreach_cursor WHERE stream IN ('observation','restriction','exception','sms_in','email_in')"
        )
    return mirror(engine, db, now)
