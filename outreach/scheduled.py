"""Integration callback for ONE due, reviewed, nonbinding inquiry owned by the host."""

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

from . import bridge, dispatch, eligibility, governor, release, telnyx
from .legacy import digest, point
from .migration import jobs, locked
from .queue import gate


class AuthenticationRefused(ValueError):
    def __init__(self, box):
        self.box = box
        super().__init__("mailbox authentication refused")


def deliver_due(engine, review_db, ids, decision):
    """The host provides the complete reviewed message and current restriction store.
    A pre-submit account failure returns to the host. Ambiguous results never retry.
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
    with engine.connect() as c:
        release.assert_scope(c, s, "ramp")
        governor.active(c, int(time.time()))
        if channel == "email":
            preferred = decision.get("mailbox")
            excluded = governor.exclusion(c, key, preferred)
            with Session(bind=c) as host_session:
                accounts = sender_pool.status(host_session)["accounts"]
            box, _ = governor.plan(
                c,
                key,
                channel,
                int(time.time()),
                decision["zone"],
                recipient=address.split("@")[1],
                preferred=preferred,
                account_limits={
                    a["id"]: a["cap"]
                    for a in accounts
                    if a["role"] == "pool" and a["sent_today"] < a["cap"]
                },
                excluded=excluded,
            )
            s = release.routed(s, box)
            decision = decision | {"mailbox": box}
    if channel == "sms":
        eligibility.log_segments(engine, key, text, int(time.time()))
    offer = decision["purpose"] == "reviewed_offer"
    if not offer and deal_controls.cold_prospect_hold(subject, text):
        raise ValueError("restricted language")

    with engine.connect() as con:
        street = con.scalar(
            select(Property.street_address).where(Property.id == ids["property_id"])
        )
    if not street or not conversation.ENABLED:
        raise ValueError("missing address or conversation history")

    def verify(con):
        now = int(time.time())
        release.assert_scope(con, s, "ramp")
        governor.active(con, now)
        if (
            channel == "email"
            and not con.exec_driver_sql(
                "SELECT 1 FROM outreach_mailbox WHERE box=? AND address=? AND enabled=1 AND paused IS NULL",
                (s["mailbox"], s["email"]),
            ).first()
        ):
            raise AuthenticationRefused(s["mailbox"])
        if offer:
            if (
                channel != "email"
                or subject != "Property inquiry"
                or text != bridge.offer_body(street, decision["offer_cents"])
            ):
                raise ValueError("offer text mismatch")
            bridge.ceiling(con, ids, decision)
        if (
            decision["due"] > now
            or not 8
            <= datetime.fromtimestamp(now, ZoneInfo(decision["zone"])).hour
            < 21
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

    def inspect_phase(phase):
        def check():
            eligibility.check_recipient(review_db, decision, street, int(time.time()))
            with engine.connect() as con:
                verify(con)

        eligibility.record_check(engine, key, phase, int(time.time()), check)

    inspect_phase("enqueue")
    if channel == "sms":
        if subject or telnyx.e164(address) == s["sms"]:
            raise ValueError("invalid SMS")
        outcome = dispatch.enqueue(
            engine, s, address, key, ids=ids, zone=decision["zone"]
        )
        if outcome != "queued":
            return outcome
        dispatch.transmit_sms(
            engine,
            s,
            address,
            key,
            body=text,
            review=verify,
            zone=decision["zone"],
            final_check=lambda: inspect_phase("send"),
        )
    elif channel == "email" and subject:
        try:
            account = release.mailbox(s)
        except (ValueError, OSError) as exc:
            raise AuthenticationRefused(s["mailbox"]) from exc
        message = EmailMessage()
        message["From"] = account.email
        inboxes = [
            a.email
            for a in sender_pool.load_accounts()
            if a.role == "primary" and a.email
        ]
        if inboxes:
            message["Reply-To"] = point("email", inboxes[0])
        message["To"] = address
        message["Subject"] = subject
        message["Message-ID"] = make_msgid(domain=account.email.split("@")[1])
        message.set_content(text)
        if not outbound_authorization.authorize_email(message, primary=False).allowed:
            raise ValueError("mail held")
        dispatch.enqueue_email(engine, s, ids, decision, review_db, text)
        _deliver_email(
            engine, s, key, address, message, account, verify, street, inspect_phase
        )
    else:
        raise ValueError("invalid channel or subject")
    return "submitted"


def _deliver_email(
    engine, s, key, address, message, account, verify, street, inspect_phase
):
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
            .values(state="in_flight", provider_id=str(message["Message-ID"]))
        )
        if claimed.rowcount != 1:
            raise ValueError("email claim refused")
    state = "held"
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=12) as client:
            client.ehlo()
            client.starttls(context=mail.ssl_context())
            client.ehlo()
            try:
                client.login(account.email, account.password)
            except smtplib.SMTPAuthenticationError as exc:
                state = "auth_refused"
                raise AuthenticationRefused(account.id) from exc
            inspect_phase("send")
            with Session(engine) as session, session.begin():
                excluded = [
                    a.id for a in sender_pool.load_accounts() if a.id != account.id
                ]
                picked = sender_pool.pick_sender(session, "opener", exclude=excluded)
                if picked is None:
                    raise eligibility.Deferred("host capacity", int(time.time()) + 60)
                if picked != account or release.mailbox(s) != account:
                    raise AuthenticationRefused(account.id)
                verify(session.connection())
                if not outbound_authorization.authorize_email(
                    message, primary=False
                ).allowed:
                    raise ValueError("mail held")
                governor.handoff(session.connection(), key, int(time.time()))
                state = "uncertain"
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
    except eligibility.Deferred:
        state = "deferred"
        raise
    except AuthenticationRefused:
        state = "auth_refused"
        raise
    finally:
        with locked(engine) as con:
            con.execute(
                jobs.update()
                .where(jobs.c.job_key == key)
                .values(state=state, provider_id=str(message["Message-ID"]))
            )
