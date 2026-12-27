"""Integration callback for ONE due, reviewed, nonbinding inquiry owned by the host."""

import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import make_msgid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from core import mail
from db.models import Property
from engine import conversation, deal_controls, outbound_authorization, sender_pool

from . import dispatch, release, telnyx
from .legacy import digest, point
from .migration import jobs, locked
from .queue import gate


def deliver_due(engine, review_db, ids, decision):
    """The host provides the complete reviewed message and current restriction store.
    No primary or alternate sender, background loop, retry, or implicit channel change.
    """
    s = release.scope()
    channel = decision["channel"]
    text = decision["body"].strip()
    subject = decision.get("subject", "").strip()
    address = point(channel, decision["endpoint"])
    key = digest(channel, decision["id"], decision["revision"])
    if not (
        text
        and decision["id"]
        and type(decision["revision"]) is int
        and decision["revision"] > 0
        and decision["property_id"] == str(ids["property_id"])
        and decision["contact_id"] == ids["contact_id"]
        and decision["lead_id"] == ids["lead_id"]
        and decision.get("approval_ref")
        and decision["approved_digest"] == digest(ids, channel, address, subject, text)
        and type(decision["due"]) is int
    ):
        raise ValueError("reviewed content required")
    if deal_controls.cold_prospect_hold(subject, text):
        raise ValueError("restricted language")
    if not review_db.execute("SELECT 1 FROM restriction LIMIT 1").fetchone():
        raise ValueError("unpopulated suppression store")

    with engine.connect() as con:
        street = con.scalar(
            select(Property.street_address).where(Property.id == ids["property_id"])
        )
    if not street or not conversation.ENABLED:
        raise ValueError("missing address or conversation history")

    def verify(con):
        now = int(time.time())
        release.assert_scope(con, s, "ramp")
        if (
            decision["due"] > now
            or not 8
            <= datetime.fromtimestamp(now, ZoneInfo(decision["zone"])).hour
            < 20
            or dispatch.contact_record(con, ids, channel) != address
            or gate(review_db, decision, address, now)
            or con.scalar(
                select(Property.street_address).where(Property.id == ids["property_id"])
            )
            != street
            or not conversation.may_send(
                address,
                channel,
                "cold",
                text,
                street,
                mailbox=s["mailbox"] if channel == "email" else "",
            )
        ):
            raise ValueError("decision held")

    with engine.connect() as con:
        verify(con)
    if not release.preflight(s, engine)["ready"]:
        raise ValueError("preflight failed")
    if channel == "sms":
        if (
            subject
            or not re.fullmatch(r"[a-zA-Z0-9 .,!?@'()/:+\-]{1,150}", text)
            or "STOP to opt out." not in text
            or telnyx.e164(address) == s["sms"]
        ):
            raise ValueError("single segment notification required")
        outcome = dispatch.enqueue(engine, s, address, key, ids=ids)
        if outcome != "queued":
            return outcome
        dispatch.transmit_sms(engine, s, address, key, body=text, review=verify)
    elif channel == "email" and subject:
        account = release.mailbox(s)
        message = EmailMessage()
        message["From"] = account.email
        message["To"] = address
        message["Subject"] = subject
        message["Message-ID"] = make_msgid(domain=account.email.split("@")[1])
        message.set_content(text)
        if not outbound_authorization.authorize_email(message, primary=False).allowed:
            raise ValueError("mail held")
        dispatch.enqueue_email(engine, s, ids, decision, review_db, text)
        _deliver_email(engine, s, key, address, message, account, verify, street)
    else:
        raise ValueError("invalid channel or subject")
    return "submitted"


def _deliver_email(engine, s, key, address, message, account, verify, street):
    with locked(engine) as con:
        verify(con)
        now = int(time.time())
        claimed = con.execute(
            jobs.update()
            .where(
                jobs.c.job_key == key,
                jobs.c.state == "queued",
                jobs.c.recipient_hash == digest(address),
                jobs.c.channel == "email",
                jobs.c.live_send_permitted.is_(True),
                jobs.c.checked_at.between(now - 120, now),
            )
            .values(state="in_flight")
        )
        if claimed.rowcount != 1:
            raise ValueError("email claim refused")
    state = "uncertain"
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=12) as client:
            client.ehlo()
            client.starttls(context=mail.ssl_context())
            client.ehlo()
            client.login(account.email, account.password)
            with Session(engine) as session, session.begin():
                excluded = [
                    a.id for a in sender_pool.load_accounts() if a.id != account.id
                ]
                picked = sender_pool.pick_sender(session, "opener", exclude=excluded)
                if picked != account or release.mailbox(s) != account:
                    raise ValueError("sender unavailable")
                verify(session.connection())
                if not outbound_authorization.authorize_email(
                    message, primary=False
                ).allowed:
                    raise ValueError("mail held")
                if client.send_message(
                    message, from_addr=account.email, to_addrs=[address]
                ):
                    raise ValueError("recipient refused")
                sender_pool.record_send(
                    session, account.id, str(message["Message-ID"]), to=address
                )
            state = "submitted"
            if not conversation.record(
                address,
                channel="email",
                direction="out",
                kind="cold",
                text=message.get_content().strip(),
                street=street,
                mailbox=account.id,
                message_id=str(message["Message-ID"]),
            ):
                raise ValueError("submitted email requires conversation reconciliation")
    finally:
        with locked(engine) as con:
            con.execute(
                jobs.update()
                .where(jobs.c.job_key == key)
                .values(state=state, provider_id=str(message["Message-ID"]))
            )
