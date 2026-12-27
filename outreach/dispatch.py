"""Bounded delivery for a named, authorized internal canary and verified application contacts."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from db.models import Contact, DncEntry, InboundReply, Lead, LeadStage, Property
from engine import (
    carrier_lookup,
    deal_controls,
    outbound_authorization,
    sms_gateway,
    sms_transport,
)

from . import budget, eligibility, policy, telnyx
from .legacy import digest, point
from .migration import jobs, locked, paths, release, sender, source
from .release import assert_scope, mailbox, require_provider


def mobile_only(phone, query):
    line = query(telnyx.e164(phone))
    if line == "mobile":
        return "mobile"
    if line == "landline":
        return "email_only"
    return "line_type_hold"


def line_check(engine, number, key, balance, now):
    phone = telnyx.e164(number)
    budget.reserve(engine, "lookup/" + key, budget.LOOKUP, now, balance)
    return mobile_only(phone, telnyx.lookup)


def contact_record(con, ids, channel):
    cid, lid, pid = (ids[k] for k in ("contact_id", "lead_id", "property_id"))
    if any(type(x) is not int or x <= 0 for x in (cid, lid, pid)):
        raise ValueError("invalid contact keys")
    row = con.execute(
        select(
            Contact.phone,
            Contact.email,
            Contact.company,
            Contact.name,
            Contact.dnc_status,
            Lead.status_stage,
            Property.parcel_id,
            Property.street_address,
        )
        .join(Lead, Contact.lead_id == Lead.id)
        .join(Property, Lead.property_id == Property.id)
        .where(
            Contact.id == cid,
            Lead.id == lid,
            Property.id == pid,
            Contact.property_id == pid,
        )
    ).one_or_none()
    if (
        not row
        or row.status_stage not in set(LeadStage)
        or row.status_stage
        in {
            LeadStage.DO_NOT_CONTACT,
            LeadStage.DEAD,
            LeadStage.CLOSED,
            LeadStage.ASSIGNED,
            LeadStage.UNDER_CONTRACT,
        }
    ):
        raise ValueError("inactive or ambiguous lead")
    values = " ".join(
        str(v or "")
        for v in (row.company, row.name, row.email, row.parcel_id, row.street_address)
    )
    if deal_controls.WITHDRAWN.search(values) or "resourcetitle" in re.sub(
        "[^a-z]", "", values.lower()
    ):
        raise ValueError("transaction restriction")
    if str(row.dnc_status).lower() == "dnc":
        raise ValueError("restricted contact")
    if con.scalar(
        select(InboundReply.id)
        .where(
            InboundReply.contact_id == cid,
            InboundReply.status.in_(("opted_out", "bounce")),
        )
        .limit(1)
    ):
        raise ValueError("prior contact restriction")
    if channel == "sms" and row.dnc_status != "clear":
        raise ValueError("uncleared contact")
    return telnyx.e164(row.phone) if channel == "sms" else point("email", row.email)


def sms_clear(con, number, now, zone=None):
    if con.scalar(select(DncEntry.phone).where(DncEntry.phone == number[2:]).limit(1)):
        raise ValueError("DNC")
    with source(paths()[1]) as db:
        values = (number, number[1:], number[2:])
        if db.execute("SELECT 1 FROM dnc WHERE phone IN (?,?,?)", values).fetchone():
            raise ValueError("STOP")
        rows = db.execute(
            "SELECT * FROM consent WHERE phone IN (?,?,?)", values
        ).fetchall()
        if any(
            str(r["consent_source"]).lower() in {"inbound_stop", "revoked", "opt_out"}
            for r in rows
        ):
            raise ValueError("STOP")
        zones = {r["timezone"] for r in rows if r["timezone"]}
        if zone:
            zones.add(zone)
        if len(zones) != 1:
            raise ValueError("unknown or conflicting recipient timezone")
        zone = zones.pop()
        due = policy.window(now, zone)
        if due > now:
            raise eligibility.Deferred("quiet", due)
        if db.execute(
            "SELECT 1 FROM outbound WHERE to_phone IN (?,?,?) AND status IN ('reserved','unknown')",
            values,
        ).fetchone():
            raise ValueError("prior outcome requires reconciliation")
        return zone


def _limits(con, channel, now):
    local = datetime.fromtimestamp(now, budget.ET)
    today = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    cap = con.scalar(select(sender.c.daily_cap).where(sender.c.channel == channel))
    count = con.scalar(
        select(func.count())
        .select_from(jobs)
        .where(jobs.c.channel == channel, jobs.c.checked_at >= today)
    )
    if count >= cap:
        raise ValueError("daily limit")
    last = con.scalar(
        select(func.max(jobs.c.checked_at)).where(jobs.c.channel == channel)
    )
    if last and now - last < (60 if channel == "email" else 10):
        raise ValueError("spacing")


def enqueue(engine, s, number, key, *, ids=None, canary_hash=None, zone=None):
    """The job is never written until the provider has classified the exact destination."""
    stage = "canary" if ids is None else "ramp"
    phone = telnyx.e164(number)
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("opaque job key required")
    if ids is None and key != digest("canary", canary_hash, phone):
        raise ValueError("incorrect canary key")

    def gates(con):
        r = assert_scope(con, s, stage)
        if ids is not None:
            if contact_record(con, ids, "sms") != phone:
                raise ValueError("wrong contact")
        elif not canary_hash or r["canary_hash"] != canary_hash:
            raise ValueError("canary manifest mismatch")
        if con.scalar(select(jobs.c.job_key).where(jobs.c.job_key == key)):
            raise ValueError("duplicate")
        sms_clear(con, phone, int(time.time()), zone)
        _limits(con, "sms", int(time.time()))

    with engine.connect() as con:
        gates(con)
    live = require_provider(s)
    kind = line_check(engine, phone, key, live["balance_micro_usd"], int(time.time()))
    if kind != "mobile":
        return kind
    with locked(engine) as con:
        gates(con)
        con.execute(
            jobs.insert().values(
                job_key=key,
                channel="sms",
                recipient_hash=digest(phone),
                purpose="canary" if ids is None else "scheduled",
                line_type="mobile",
                checked_at=int(time.time()),
                state="queued",
                live_send_permitted=True,
                **(
                    {k: ids[k] for k in ("lead_id", "property_id", "contact_id")}
                    if ids is not None
                    else {}
                ),
            )
        )
    return "queued"


def enqueue_email(engine, s, ids, decision, review_db, body):
    """Queue a separately reviewed, due email. A phone route never implies email approval."""
    from .queue import gate

    now = int(time.time())
    if (
        decision["channel"] != "email"
        or decision["mailbox"] != s["mailbox"]
        or decision["property_id"] != str(ids["property_id"])
        or not decision["id"]
        or type(decision["revision"]) is not int
        or decision["revision"] < 1
        or not body.strip()
    ):
        raise ValueError("email scope")
    address = point("email", decision["endpoint"])
    key = digest("email", decision["id"], decision["revision"])
    zone = ZoneInfo(decision["zone"])
    if not 8 <= datetime.fromtimestamp(now, zone).hour < 21:
        raise ValueError("quiet hours")
    account = mailbox(s)
    with locked(engine) as con:
        assert_scope(con, s, "ramp")
        if contact_record(con, ids, "email") != address:
            raise ValueError("wrong contact")
        if gate(review_db, decision, address, now):
            raise ValueError("decision held")
        if not outbound_authorization.authorize_email(
            recipients=[address], text=body, primary=False
        ).allowed:
            raise ValueError("email authorization denied")
        _limits(con, "email", now)
        if (
            con.scalar(select(sender.c.daily_cap).where(sender.c.channel == "email"))
            > account.daily_cap
        ):
            raise ValueError("mailbox capacity changed")
        con.execute(
            jobs.insert().values(
                job_key=key,
                channel="email",
                recipient_hash=digest(address),
                purpose="scheduled",
                checked_at=now,
                state="queued",
                live_send_permitted=True,
                **{k: ids[k] for k in ("lead_id", "property_id", "contact_id")},
            )
        )
    return key


def canary_input(path):
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or len(rows) != 50:
        raise ValueError("50 internal records required")
    numbers = set()
    for row in rows:
        if (
            row.get("internal") is not True
            or not str(row.get("approval_ref") or "").strip()
        ):
            raise ValueError("missing internal approval")
        numbers.add(telnyx.e164(row["phone"]))
    if len(numbers) != 50:
        raise ValueError("50 unique internal recipients required")
    return sorted(numbers), digest(rows)


def canary_outcomes(con):
    attempts = (
        con.execute(select(jobs).where(jobs.c.purpose == "canary")).mappings().all()
    )
    if len(attempts) != 50 or len({a["recipient_hash"] for a in attempts}) != 50:
        raise ValueError("incomplete canary")
    delivered = 0
    with source(paths()[1]) as db:
        for j in attempts:
            if j["state"] != "submitted" or not j["provider_id"]:
                raise ValueError("unresolved submission")
            receipts = db.execute(
                "SELECT phone,status,errors FROM desk_sms_receipt WHERE provider_id=?",
                (j["provider_id"],),
            ).fetchall()
            if (
                len(receipts) != 1
                or digest(telnyx.e164(receipts[0]["phone"])) != j["recipient_hash"]
            ):
                raise ValueError("missing or ambiguous receipt")
            r = receipts[0]
            if (
                r["status"] not in {"delivered", "delivery_failed", "sending_failed"}
                or r["errors"]
            ):
                raise ValueError("uncertain or rejected receipt")
            delivered += int(r["status"] == "delivered")
    if delivered < 45:
        raise ValueError("delivery below 90 percent")
    return delivered


def transmit_canary(engine, s, phone, key, batch):
    """Only for an approved internal list. Keep existing authorization and gateway locks."""
    phone = telnyx.e164(phone)
    if key != digest("canary", batch, phone):
        raise ValueError("invalid claim key")
    return transmit_sms(
        engine,
        s,
        phone,
        key,
        batch=batch,
        body="Khatri Acquisitions internal delivery check. No action needed. STOP to opt out.",
    )


def transmit_sms(
    engine, s, phone, key, *, body, batch=None, review=None, zone=None, final_check=None
):
    if not batch and not callable(review):
        raise ValueError("scheduled decision required")
    purpose = "canary" if batch else "scheduled"
    now = int(time.time())
    eligibility.log_segments(engine, key, body, now)
    verified = require_provider(s)
    if sms_transport.mode() != "a2p_live":
        raise ValueError("transport hold")
    budget.reserve(
        engine, "sms/" + key, budget.SMS_PART, now, verified["balance_micro_usd"]
    )
    with locked(engine) as con:
        r = assert_scope(con, s, "canary" if batch else "ramp")
        if review:
            review(con)
        if batch and r["canary_hash"] != batch:
            raise ValueError("batch changed")
        zone = sms_clear(con, phone, int(time.time()), zone)
        updated = con.execute(
            jobs.update()
            .where(
                jobs.c.job_key == key,
                jobs.c.purpose == purpose,
                jobs.c.state == "queued",
                jobs.c.recipient_hash == digest(phone),
                jobs.c.line_type == "mobile",
                jobs.c.live_send_permitted.is_(True),
                jobs.c.checked_at >= now - 120,
            )
            .values(state="in_flight")
        )
        if updated.rowcount != 1:
            raise ValueError("claim refused")
    status = "uncertain"
    provider_id = None
    try:
        cfg = sms_gateway.SMSGatewayConfig.from_env()
        ledger = paths()[1]
        if (
            cfg.state_dir / "sms_compliance.db"
        ).resolve() != ledger or not ledger.is_file():
            raise ValueError("unexpected ledger path")

        class CheckedProvider(sms_gateway.TelnyxProvider):
            def send_sms(self, **kw):
                if kw["body"] != body:
                    eligibility.log_segments(engine, key, kw["body"], int(time.time()))
                    raise ValueError("gateway changed reviewed body")
                return super().send_sms(**kw)

        gateway = sms_gateway.SMSGateway(
            cfg,
            primary=CheckedProvider(
                api_key=cfg.telnyx_api_key,
                messaging_profile_id=cfg.telnyx_messaging_profile_id,
                webhook_url=cfg.telnyx_webhook_url,
            ),
        )
        try:
            if (
                telnyx.e164(gateway.config.default_from_number) != s["sms"]
                or gateway.config.telnyx_messaging_profile_id
                != s["telnyx"]["profile_id"]
            ):
                raise ValueError("sender changed")
            previous = carrier_lookup.cached(
                phone, datetime.now(budget.ET), ledger.parent
            )
            if previous and previous != "mobile":
                raise ValueError("conflicting line type")
            carrier_lookup.record(phone, "mobile", state_dir=ledger.parent)
            if review:
                with engine.connect() as con:
                    review(con)
            if final_check:
                final_check()
            result = gateway.send_sms(
                to=phone,
                now=datetime.fromtimestamp(int(time.time()), budget.ET),
                timezone_name=zone,
                from_number=s["sms"],
                idempotency_key=key,
                body=body,
                queue_if_unavailable=False,
                program=True,
            )
            if result.status != "sent" or not result.message_id:
                raise ValueError("delivery submission unresolved")
            provider_id = result.message_id
            status = "submitted"
        finally:
            if gateway.primary:
                gateway.primary.client.close()
    finally:
        with locked(engine) as con:
            con.execute(
                jobs.update()
                .where(jobs.c.job_key == key)
                .values(state=status, provider_id=provider_id)
            )


def run_canary(engine, s, path):
    numbers, batch = canary_input(path)
    with locked(engine) as con:
        r = assert_scope(con, s, "canary")
        if r["canary_hash"] not in {None, batch}:
            raise ValueError("existing batch")
        con.execute(release.update().values(canary_hash=batch))
        for phone in numbers:
            if phone == s["sms"]:
                raise ValueError("self-send refused")
            sms_clear(con, phone, int(time.time()))
    for i, phone in enumerate(numbers):
        key = digest("canary", batch, phone)
        with engine.connect() as con:
            if (
                con.scalar(select(jobs.c.state).where(jobs.c.job_key == key))
                == "submitted"
            ):
                continue
        if i:
            time.sleep(11)
        if enqueue(engine, s, phone, key, canary_hash=batch) != "queued":
            raise ValueError("mobile gate stopped batch")
        transmit_canary(engine, s, phone, key, batch)
    return {"submitted": 50, "delivered": "pending_receipts"}


def verify_claim(phone, sender_number, key):
    """Guard the existing provider boundary, including paths that might queue on failure."""
    from .migration import engine_for
    from .release import scope

    s = scope()
    if s["sms"] != telnyx.e164(sender_number):
        raise ValueError("unscoped number")
    with engine_for(paths()[0]).connect() as con:
        r = con.execute(select(jobs).where(jobs.c.job_key == key)).mappings().one()
        assert_scope(con, s, "canary" if r["purpose"] == "canary" else "ramp")
        if (
            r["state"] != "in_flight"
            or not r["live_send_permitted"]
            or r["channel"] != "sms"
            or r["recipient_hash"] != digest(telnyx.e164(phone))
            or r["line_type"] != "mobile"
            or not 0 <= int(time.time()) - r["checked_at"] <= 120
        ):
            raise ValueError("no valid claim")
