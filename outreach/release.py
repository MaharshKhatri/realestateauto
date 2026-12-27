"""Application-DB sender permissions and cutover state. No provider traffic on import."""

import json
import os
import smtplib
from pathlib import Path

from sqlalchemy import select

from core import config, mail
from engine import sender_pool

from . import telnyx
from .legacy import digest, point
from .migration import check, locked, paths, release, sender, sms_check
from .preflight import config as operator_file


def scope():
    config.settings()
    params = operator_file(Path(os.environ["OUTREACH_OPERATOR_CONFIG"]))
    boxes = [m for m in params["mailboxes"] if m.get("live_send_permitted") is True]
    if len(boxes) != 1:
        raise ValueError("choose exactly one mailbox")
    box = boxes[0]
    address = point("email", box["address"])
    if (
        box["id"] == "primary"
        or box["operator_hold"]
        or box["historical_daily_cap"] <= 0
        or address.split("@")[1] in {"gmail.com", "googlemail.com"}
        or address != config.env("OUTREACH_MAILBOX")
        or box["id"] != config.env("OUTREACH_MAILBOX_ID")
        or address.lower() == str(config.env("SMTP_USER", "")).lower()
    ):
        raise ValueError("mailbox scope mismatch")
    t = params["telnyx"]
    actual = telnyx.profile()
    if (
        t.get("live_send_permitted") is not True
        or any(actual[k] != t[k] for k in ("profile_id", "number", "webhook", "name"))
        or config.env("TELNYX_PUBLIC_KEY") != t["public_key"]
        or t["monthly_cap_cents"] != 6000
        or config.env("OUTREACH_SMS_MONTHLY_CAP_CENTS") != "6000"
    ):
        raise ValueError("SMS scope mismatch")
    return {
        "email": address,
        "sms": actual["number"],
        "mailbox": box["id"],
        "telnyx": actual,
        "email_cap": min(
            box["historical_daily_cap"], config.settings().outreach.daily_email_limit
        ),
    }


def require_provider(s):
    if telnyx.profile() != s["telnyx"]:
        raise ValueError("changed provider identity")
    result = telnyx.probe(s["telnyx"])
    if not result["provider_ready"]:
        raise ValueError("live Telnyx gate failed")
    return result


def configure(engine, s, now):
    """Set the two sender flags. The release stage remains off until all checks pass."""
    with locked(engine) as con:
        check(con, True)
        state = con.execute(select(release)).mappings().one()
        if state["stage"] != "off" or state["scope_hash"] not in {None, digest(s)}:
            raise ValueError("scope locked")
        for channel, cap in [("email", min(20, s["email_cap"])), ("sms", 50)]:
            old = con.scalar(
                select(sender.c.identity).where(sender.c.channel == channel)
            )
            if old is None:
                con.execute(
                    sender.insert().values(
                        channel=channel,
                        identity=s[channel],
                        daily_cap=cap,
                        live_send_permitted=True,
                    )
                )
            elif old != s[channel]:
                raise ValueError("sender change refused")
            else:
                con.execute(
                    sender.update()
                    .where(sender.c.channel == channel)
                    .values(live_send_permitted=True, daily_cap=cap)
                )
        con.execute(release.update().values(changed_at=now, scope_hash=digest(s)))
        return state_info(con)


def state_info(con):
    r = con.execute(select(release)).mappings().one()
    return {
        "stage": r["stage"],
        "monthly_cap_cents": r["cap_micro_usd"] // 10000,
        "changed_at": r["changed_at"],
        "senders": {
            m.channel: {
                "daily_cap": m.daily_cap,
                "live_send_permitted": m.live_send_permitted,
            }
            for m in con.execute(select(sender))
        },
    }


def assert_scope(con, s, stage):
    r = con.execute(select(release)).mappings().one()
    rows = {
        m.channel: m.identity
        for m in con.execute(
            select(sender).where(sender.c.live_send_permitted.is_(True))
        )
    }
    if (
        r["scope_hash"] != digest(s)
        or rows != {k: s[k] for k in ("email", "sms")}
        or r["stage"] != stage
    ):
        raise ValueError("scope or release stage mismatch")
    return r


def abort(engine, now):
    with locked(engine) as con:
        con.execute(sender.update().values(live_send_permitted=False))
        con.execute(release.update().values(stage="off", changed_at=now))
        return state_info(con)


def mailbox(s, authenticate=False):
    drops = Path(
        config.env("NATIONAL_AUTOPILOT_DROPS") or config.DATA_DIR / "overnight_drops"
    )
    holds = json.loads((drops / "mailbox_holds.json").read_text())
    if not isinstance(holds, dict) or "primary" not in holds or s["mailbox"] in holds:
        raise ValueError("mailbox hold")
    accounts = [
        a
        for a in sender_pool.load_accounts()
        if a.id == s["mailbox"] and a.email == s["email"] and a.is_pool
    ]
    if (
        len(accounts) != 1
        or not accounts[0].usable
        or not accounts[0].enabled
        or accounts[0].daily_cap <= 0
    ):
        raise ValueError("mailbox unavailable")
    if authenticate:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=12) as client:
            client.ehlo()
            client.starttls(context=mail.ssl_context())
            client.ehlo()
            client.login(accounts[0].email, accounts[0].password)
            if client.noop()[0] != 250:
                raise ValueError("SMTP session rejected")
    return accounts[0]


def preflight(s, engine):
    from engine import sms_approval, sms_transport
    from engine.sms_gateway import SMSGatewayConfig, assigned_ok, campaign_open

    ledger = paths()[1]
    conditions = {
        "same_ledger_path": (
            SMSGatewayConfig.from_env().state_dir / "sms_compliance.db"
        ).resolve()
        == ledger
    }
    try:
        with engine.connect() as con:
            check(con, True)
            stage = con.scalar(select(release.c.stage))
            assert_scope(con, s, stage)
        conditions["schema_and_scope"] = True
    except Exception:  # noqa: BLE001 - fail closed and collect the other checks
        conditions["schema_and_scope"] = False
    try:
        counts = sms_check(ledger)
        conditions["ledger_present"] = True
        conditions["restriction_source"] = counts["dnc"] > 0 and counts["consent"] > 0
    except Exception:  # noqa: BLE001 - fail closed and collect the other checks
        conditions["ledger_present"] = False
    try:
        snapshot = json.loads((ledger.parent / "telnyx_campaign.json").read_text())
        conditions["local_campaign"] = bool(
            snapshot["provisioned"] is True
            and s["sms"] in {telnyx.e164(n) for n in snapshot["assigned_numbers"]}
            and campaign_open(ledger.parent)
            and assigned_ok(ledger.parent, s["sms"])
        )
    except (OSError, ValueError, KeyError, TypeError):
        conditions["local_campaign"] = False
    conditions["sms_mode"] = sms_transport.mode() == "a2p_live"
    conditions["approval_policy"] = not sms_approval.held("outreach-canary")
    try:
        mailbox(s, True)
    except Exception:  # noqa: BLE001 - fail closed and collect the other checks
        conditions["smtp_authenticated"] = False
    else:
        conditions["smtp_authenticated"] = True
    current = telnyx.probe(s["telnyx"])
    conditions["provider"] = current["provider_ready"]
    return {
        "checks": conditions,
        "provider": current,
        "ready": all(conditions.values()),
    }


def advance(engine, s, command, now):
    from .dispatch import canary_outcomes

    expected, target = {
        "seed": ("off", "seed"),
        "flip": ("seed", "canary"),
        "soak": ("canary", "soak"),
        "ramp": ("soak", "ramp"),
    }[command]
    with locked(engine) as con:
        previous = assert_scope(con, s, expected)
        if previous["changed_at"] > now:
            raise ValueError("clock regression")
        if command in {"soak", "ramp"}:
            canary_outcomes(con)
        if command == "ramp":
            if now - previous["changed_at"] < 48 * 3600:
                raise ValueError("48 hours have not elapsed")
            con.execute(
                sender.update()
                .where(sender.c.channel == "email")
                .values(daily_cap=min(s["email_cap"], mailbox(s).daily_cap))
            )
            con.execute(
                sender.update().where(sender.c.channel == "sms").values(daily_cap=150)
            )
        if command == "seed":
            con.execute(
                sender.update()
                .where(sender.c.channel == "email")
                .values(daily_cap=min(20, s["email_cap"], mailbox(s).daily_cap))
            )
            con.execute(
                sender.update().where(sender.c.channel == "sms").values(daily_cap=50)
            )
        con.execute(release.update().values(stage=target, changed_at=now))
        return state_info(con)
