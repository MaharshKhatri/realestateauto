"""Read-only lookup of uncertain outcomes. There is no submission path here."""

import imaplib
import re
from urllib.parse import quote

from core import mail

from . import release, telnyx
from .bridge import insert_event
from .legacy import digest
from .migration import jobs, locked, paths, source
from .promotion import audit


def lookup(row):
    key = row["job_key"]
    ref = row["provider_id"]
    s = release.scope()
    if row["channel"] == "email":
        if not ref or not re.fullmatch(r"<[\w.+-]+@[\w.-]+>", ref) or not row["box"]:
            return "unknown"
        acct = release.mailbox(
            s | {"mailbox": row["box"], "email": s["roster"][row["box"]]}
        )
        with imaplib.IMAP4_SSL(
            "imap.gmail.com", ssl_context=mail.ssl_context(), timeout=12
        ) as client:
            client.login(acct.email, acct.password)
            if client.select('"[Gmail]/Sent Mail"', readonly=True)[0] != "OK":
                return "unknown"
            status, items = client.uid(
                "search", None, "HEADER", "Message-ID", '"' + ref + '"'
            )
            if status != "OK" or len(items[0].split()) != 1:
                return "unknown"
            status, headers = client.uid(
                "fetch",
                items[0].split()[0],
                "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID TO)])",
            )
            if status != "OK":
                return "unknown"
            from email.parser import BytesParser
            from email.utils import parseaddr

            from .legacy import point

            msg = BytesParser().parsebytes(headers[0][1])
            if (
                msg.get("Message-ID") == ref
                and digest(point("email", parseaddr(msg.get("To"))[1]))
                == row["recipient_hash"]
            ):
                return "submitted"
            return "unknown"
    if not ref:
        with source(paths()[1]) as db:
            item = db.execute(
                "SELECT provider_message_id FROM outbound WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            ref = item[0] if item else None
    if not ref:
        return "unknown"
    data = telnyx.request("/messages/" + quote(ref, safe=""))["data"]
    if (
        data["id"] != ref
        or len(data["to"]) != 1
        or data["from"]["phone_number"] != s["sms"]
        or data["messaging_profile_id"] != s["telnyx"]["profile_id"]
        or digest(telnyx.e164(data["to"][0]["phone_number"])) != row["recipient_hash"]
    ):
        return "unknown"
    state = data["to"][0]["status"]
    return (
        state
        if state in {"delivered", "sending_failed", "delivery_failed"}
        else "unknown"
    )


def sweep(engine, now, query=lookup):
    with locked(engine) as c:
        c.exec_driver_sql(
            """INSERT OR IGNORE INTO outreach_reconcile(job_key,since)
        SELECT job_key,checked_at FROM outreach_job WHERE state='uncertain'
        OR (state='in_flight' AND checked_at<=?)""",
            (now - 180,),
        )
        rows = (
            c.exec_driver_sql(
                """SELECT j.*,r.since,r.escalated,d.box FROM outreach_reconcile r
        JOIN outreach_job j USING(job_key) LEFT JOIN outreach_dispatch d USING(job_key)
        WHERE r.resolved=0 AND (r.last_checked IS NULL OR r.last_checked<=? OR (r.escalated=0 AND r.since<=?))
        ORDER BY r.since LIMIT 100""",
                (now - 60, now - 600),
            )
            .mappings()
            .all()
        )
        for row in c.exec_driver_sql(
            "SELECT job_key FROM outreach_reconcile WHERE resolved=0 AND escalated=0 AND since<=?",
            (now - 600,),
        ).all():
            k = row[0]
            audit(c, now, "uncertain_10m", k)
            insert_event(c, "alert", k, "uncertain_10m", {"job_key": k}, now)
            c.exec_driver_sql(
                "UPDATE outreach_reconcile SET escalated=1 WHERE job_key=?", (k,)
            )
    resolved = 0
    for row in rows:
        try:
            state = query(row)
        except Exception:  # noqa: BLE001 - ambiguous provider outcomes must remain on hold
            state = "unknown"
        if state not in {"submitted", "delivered", "sending_failed", "delivery_failed"}:
            state = "unknown"
        key = row["job_key"]
        with locked(engine) as c:
            changed = c.exec_driver_sql(
                "UPDATE outreach_reconcile SET last_checked=?,result=?,resolved=? WHERE job_key=? AND resolved=0",
                (now, state, int(state != "unknown"), key),
            )
            if changed.rowcount and state != "unknown":
                resolved += 1
                c.execute(
                    jobs.update().where(jobs.c.job_key == key).values(state=state)
                )
                c.exec_driver_sql(
                    "UPDATE outreach_feed SET status=?,changed=? WHERE job_key=?",
                    (state, now, key),
                )
                insert_event(
                    c,
                    "reconciled",
                    key,
                    state,
                    {
                        "job_key": key,
                        "channel": row["channel"],
                        "lead_id": row["lead_id"],
                        "contact_id": row["contact_id"],
                    },
                    now,
                )
    return {"checked": len(rows), "resolved": resolved}
