"""Application-DB sender permissions and cutover state. No provider traffic on import."""

import json
import os
import smtplib
from pathlib import Path

from sqlalchemy import select

from core import config, mail
from engine import sender_pool

from . import policy, promotion, telnyx
from .legacy import digest, point
from .migration import check, locked, paths, release, sender, sms_check
from .preflight import config as operator_file

# Immutable operator hold, including normalized Gmail aliases and a mislabeled roster.
HELD_ADDRESS_DIGEST = "26b82f2a72837a4e01390f4dda7d8f2b3b2c444b8e2b88803145672658ffefb5"


def scope():
    config.settings()
    params = operator_file(Path(os.environ["OUTREACH_OPERATOR_CONFIG"]))
    boxes = {b["id"]: b for b in params["mailboxes"]}
    primary = boxes["primary"]
    if primary.get("live_send_permitted") or not primary["operator_hold"]:
        raise ValueError("primary hold")
    box = boxes[config.env("OUTREACH_MAILBOX_ID")]
    address = point("email", box["address"])
    roster = {}
    for ident, b in boxes.items():
        if b.get("live_send_permitted") is not True:
            continue
        value = point("email", b["address"])
        if (
            b["operator_hold"]
            or ident == "primary"
            or digest(value) == HELD_ADDRESS_DIGEST
            or value == point("email", primary["address"])
            or value == str(config.env("SMTP_USER", "")).lower()
        ):
            raise ValueError("held identity")
        roster[ident] = value
    if (
        box["id"] not in roster
        or address != config.env("OUTREACH_MAILBOX")
        or address.endswith("@gmail.com")
        or len(roster) not in {1, 10}
    ):
        raise ValueError("canary or roster mismatch")
    if len(roster) == 10:
        from collections import Counter

        domains = Counter(a.split("@")[1] for a in roster.values())
        if domains.pop("gmail.com", 0) != 4 or sorted(domains.values()) != [2, 2, 2]:
            raise ValueError("expected four personal and three paired business domains")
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
        "email_cap": policy.CUSTOM,
        "roster": roster,
        "seed": policy.seed(),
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
        if state["stage"] != "off":
            raise ValueError("scope locked")
        roster = s.get("roster", {s["mailbox"]: s["email"]})
        if state["scope_hash"] not in {None, digest(s)} and (
            con.exec_driver_sql(
                "SELECT 1 FROM outreach_sender WHERE live_send_permitted=1 LIMIT 1"
            ).first()
            or con.exec_driver_sql(
                "SELECT 1 FROM outreach_job WHERE state IN ('queued','in_flight','uncertain') LIMIT 1"
            ).first()
        ):
            raise ValueError("pause and reconcile old scope first")
        existing = dict(
            con.exec_driver_sql("SELECT box,address FROM outreach_mailbox").all()
        )
        if not existing.items() <= roster.items():
            raise ValueError("cannot replace existing accounts")
        for box, address in roster.items():
            con.exec_driver_sql(
                "INSERT OR IGNORE INTO outreach_mailbox(box,address,domain,seeded,initial) VALUES(?,?,?,?,?)",
                (
                    box,
                    address,
                    address.split("@")[1],
                    now,
                    s.get("seed", policy.seed()),
                ),
            )
        for channel, cap in [
            ("email", min(policy.seed(), s["email_cap"])),
            ("sms", policy.DISPATCH["sms"]),
        ]:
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
    q = con.exec_driver_sql("SELECT path,due FROM outreach_quality WHERE id=1").first()
    return {
        "stage": r["stage"],
        "canary_hash": r["canary_hash"],
        "promotion": q[0] if q else None,
        "reviews_due": q[1] if q else None,
        "active_mailboxes": [
            x[0]
            for x in con.exec_driver_sql(
                "SELECT box FROM outreach_mailbox WHERE enabled=1 AND paused IS NULL ORDER BY box"
            )
        ],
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


def routed(s, box):
    if box == "primary" or box not in s["roster"]:
        raise ValueError("not in released roster")
    return s | {"_pilot": s["mailbox"], "mailbox": box, "email": s["roster"][box]}


def assert_scope(con, s, stage):
    original = s.copy()
    if "_pilot" in original:
        pilot = original.pop("_pilot")
        if s["mailbox"] == "primary" or s["roster"].get(s["mailbox"]) != s["email"]:
            raise ValueError("routing mismatch")
        original.update(mailbox=pilot, email=s["roster"][pilot])

    r = con.execute(select(release)).mappings().one()
    rows = {
        m.channel: m.identity
        for m in con.execute(
            select(sender).where(sender.c.live_send_permitted.is_(True))
        )
    }
    if (
        r["scope_hash"] != digest(original)
        or rows != {k: original[k] for k in ("email", "sms")}
        or r["stage"] != stage
    ):
        raise ValueError("scope or release stage mismatch")
    return r


def abort(engine, now):
    with locked(engine) as con:
        con.exec_driver_sql("UPDATE outreach_mailbox SET enabled=0")
        con.execute(sender.update().values(live_send_permitted=False))
        con.execute(release.update().values(stage="off", changed_at=now))
        return state_info(con)


def mailbox(s, authenticate=False):
    if (
        s["mailbox"] == "primary"
        or digest(point("email", s["email"])) == HELD_ADDRESS_DIGEST
    ):
        raise ValueError("primary hold")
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
        conditions["restriction_source"] = "dnc" in counts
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
    funding = policy.runway(current.get("balance_micro_usd"))
    conditions["runway"] = funding["pass"]
    return {
        "checks": conditions,
        "provider": current,
        "funding": funding,
        "ready": all(conditions.values()),
    }


def advance(engine, s, command, now, evidence=None):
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
            delivered = canary_outcomes(con)
        if command == "seed":
            con.exec_driver_sql(
                "UPDATE outreach_mailbox SET seeded=?,initial=?,enabled=0",
                (now, policy.seed()),
            )
        if command == "flip":
            con.exec_driver_sql(
                "UPDATE outreach_mailbox SET enabled=(box=?)", (s["mailbox"],)
            )
        if command == "ramp":
            if len(s.get("roster", {})) != 10:
                raise ValueError("full roster missing")
            promotion.promote(con, previous, delivered, now, evidence)
            con.exec_driver_sql("UPDATE outreach_mailbox SET enabled=1")
            con.execute(
                sender.update()
                .where(sender.c.channel == "email")
                .values(daily_cap=policy.DISPATCH["email"])
            )
        con.execute(
            sender.update()
            .where(sender.c.channel == "sms")
            .values(daily_cap=policy.DISPATCH["sms"])
        )
        con.execute(release.update().values(stage=target, changed_at=now))
        return state_info(con)
