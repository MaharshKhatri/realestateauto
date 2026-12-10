"""Manual and Telnyx transports share identities, explicit consent, opt-outs and reservations."""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import random
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from engine import deal_ledger, desk_alerts, desk_state, free_lead_sourcing as sourcing, national_dnc, outreach_policy, sms_copy
from engine.sms_gateway import (
    OPT_OUT_TEXT, ComplianceLedger, ProviderError, SMSContact, SMSGateway, SMSGatewayConfig, SMSError,
    classify_inbound_text,
)


def direct_b2b():
    return os.getenv("SMS_DIRECT_B2B", "").strip().lower() in ("1", "true", "yes", "on")


def append_opt_out():
    """v5.9: never (no carrier STOP-notice line on any outbound text); tests may flip sms_gateway.APPEND_OPT_OUT to exercise old fixtures."""
    from engine import sms_gateway
    return bool(sms_gateway.APPEND_OPT_OUT)

SCHEMA = """CREATE TABLE IF NOT EXISTS phone_entities(phone TEXT,deal TEXT,role TEXT,contact TEXT,
PRIMARY KEY(phone,deal,role));
CREATE TABLE IF NOT EXISTS desk_sms(id TEXT PRIMARY KEY,phone TEXT,from_number TEXT,day TEXT,at REAL,parts INTEGER,status TEXT,provider_id TEXT);
CREATE TABLE IF NOT EXISTS manual_notices(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS desk_incoming(id TEXT PRIMARY KEY,phone TEXT,body TEXT,received TEXT,status TEXT);
CREATE INDEX IF NOT EXISTS desk_sms_at ON desk_sms(at);
CREATE TABLE IF NOT EXISTS desk_sms_attempt (
    id TEXT PRIMARY KEY, lane TEXT NOT NULL, parent TEXT UNIQUE, errors TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS desk_sms_receipt (
    provider_id TEXT, phone TEXT, status TEXT, errors TEXT, PRIMARY KEY(provider_id,phone)
);
CREATE INDEX IF NOT EXISTS desk_sms_phone ON desk_sms(phone, at);
CREATE INDEX IF NOT EXISTS desk_sms_provider ON desk_sms(provider_id);
CREATE INDEX IF NOT EXISTS desk_sms_day ON desk_sms(day, from_number, at);
CREATE INDEX IF NOT EXISTS desk_sms_number ON desk_sms(from_number, at);
CREATE TABLE IF NOT EXISTS desk_sms_spam (from_number TEXT, at REAL, codes TEXT);"""
LANDLINE = {"10002", "21614", "30006", "40001", "40013", "40302", "40305"}
# v6.2 step 6: 40021 (33 rejections on Dec 8-9) is on none of Telnyx's published error-code pages (messaging error codes, the API error
# catalog, message detail records; read 2026-12-09), so it is NOT treated as a landline (that dead-listed the number for good). An
# undocumented code is no carrier-brake strike; the number gets no cold / program text for UNDOCUMENTED_BACKOFF and is reported as
# "undocumented" so the operator can ask Telnyx support. A reply to someone who texted us still goes.
UNDOCUMENTED = {"40021"}
UNDOCUMENTED_BACKOFF = timedelta(days=7)
CARRIER_REJECT = {"40002", "40300", "40008", "40012", "40003"}   # spam / policy: the ONLY codes that are carrier-brake strikes
# v6.1 item 3: landline, invalid or unreachable numbers go on the dead-number list (the Telnyx stop list) and are never retried;
# spam-filter rejections rotate the copy and slow the sending number. Telnyx 40012 invalid destination, 40008 undeliverable,
# 40300 blocked by the recipient's STOP; Twilio-style 21211 invalid "to", 30003 unreachable handset, 30005 unknown handset.
DEAD_NUMBER = LANDLINE | {"40012", "40008", "40300", "21211", "30003", "30005"}
SPAM_FILTER = {"40002", "40003", "30007"}
SPAM_SLOW = timedelta(minutes=60)          # a number with a spam rejection sends at half pace for this long
STRIKE_ALERT_AT = 2                        # v6.1 item 3: [SMS-STRIKES] at the second carrier strike of the day
BRAKE_WINDOW = 25                                                  # strikes are counted over a number's latest 25 attempts
LOGGER = logging.getLogger(__name__)
COLD_START = 8 * 60 + 30
COLD_END = 20 * 60 + 30
FOLLOWUP_DAILY_CAP = 150
COOLDOWN = timedelta(hours=48)
INACTIVE_STAGES = {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"}
ET = ZoneInfo("America/New_York")


def mode():
    value = os.getenv("SMS_TRANSPORT_MODE","copy_paste_queue")
    if value not in ("copy_paste_queue","a2p_live"):
        raise ValueError("unknown SMS_TRANSPORT_MODE")
    return value


def root():
    return Path(os.getenv("SMS_STATE_DIR") or desk_state.directory())


def db(state_dir=None):
    return desk_state.database("sms_compliance.db", SCHEMA, root=state_dir or root())


def ledger():
    return ComplianceLedger(root() / "sms_compliance.db")


def bind(phone, deal, role, contact):
    phone = deal_ledger.digits(phone)
    if not phone or not deal:
        return
    with db() as con:
        con.execute("INSERT OR REPLACE INTO phone_entities VALUES (?,?,?,?)",(phone,deal,role,contact))


def suppress(phone, now, *, book=None, reason="recipient opt out"):
    """A STOP: the SMS ledger and the deal ledger first (they stop every text and pending action at once), then the global
    stop list. v5.6: a failure in the sender module can no longer undo the local stop; it raises so the caller retries the
    global write."""
    (book or ledger()).suppress(phone, reason=reason, source="sms", now=now)
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        for deal in data["deals"].values():
            if phone == deal_ledger.digits(deal.get("agent_phone")):
                deal["sms_suppressed_at"] = now.isoformat()
            if buyer := deal.get("buyers", {}).get(phone):
                buyer.update(withdrawn=True, sms_suppressed_at=now.isoformat())
            for action in deal.get("actions", {}).values():
                if deal_ledger.digits(action.get("to")) == phone and action.get("status") == "pending":
                    action["status"] = "superseded"
    from engine.auto_negotiator import _na
    na = _na()
    na.suppress_global(na.load_state(), phones=[phone], reason="sms_opt_out", now=now)


def ingest(phone, text, event, now):
    phone = deal_ledger.digits(phone)
    if not phone or not event:
        return False
    if classify_inbound_text(text) == "stop":
        suppress(phone, now)
        return True
    with db() as con:
        con.execute("INSERT OR IGNORE INTO desk_incoming VALUES(?,?,?,?,'pending')",(event,phone,text,now.isoformat()))
        rec = con.execute("SELECT status FROM desk_incoming WHERE id=?",(event,)).fetchone()
        links = con.execute("SELECT deal,role,contact FROM phone_entities WHERE phone=?",(phone,)).fetchall()
    if rec["status"] == "done":
        return True
    doc = deal_ledger.doc()["deals"]
    links = [r for r in links if r["deal"] in doc and doc[r["deal"]].get("stage") not in ("DEAD","ASSIGNED_CLOSED")]
    if len(links) != 1:
        return False
    deal,role,contact = links[0]
    with desk_state.edit(deal_ledger.path(),{"deals":{}}) as doc:
        d = doc["deals"][deal]
        refs = [a["message_id"] for a in d.get("actions",{}).values() if a.get("to")==phone and a.get("message_id") and a.get("status")=="sent"]
        deal_ledger.apply_message(d,who=phone,role=role,text=text,message_id=event,now=now,
                                  thread={"channel":"sms","sender":phone,"message_id":event,"references":refs[-1:]})
    with db() as con:
        con.execute("UPDATE desk_incoming SET status='done' WHERE id=?",(event,))
    return True


def delivery(event, gateway):
    data = event.get("data") or {}
    if data.get("event_type") not in ("message.finalized","message.sent"):
        return False
    payload = data.get("payload") or {}
    if data.get("event_type") != "message.finalized":
        return True
    codes = {str(e.get("code")) for e in (payload.get("errors") or []) if isinstance(e, dict)}
    provider_id = payload.get("id")
    for dest in payload.get("to") or []:
        phone = deal_ledger.digits(dest.get("phone_number"))
        if not phone or not provider_id:
            continue
        if codes & DEAD_NUMBER:
            gateway.ledger.suppress(phone, reason="carrier: dead number (" + ",".join(sorted(codes & DEAD_NUMBER)) + ")", source="telnyx")
        status = dest.get("status") or "unknown"
        errors = ",".join(sorted(codes))
        with db(gateway.config.state_dir) as con:
            con.execute("INSERT OR REPLACE INTO desk_sms_receipt VALUES (?,?,?,?)", (provider_id, phone, status, errors))
            con.execute("UPDATE desk_sms SET status=? WHERE provider_id=? AND phone=?", (status, provider_id, phone))
            con.execute("UPDATE desk_sms_attempt SET errors=? WHERE id IN "
                        "(SELECT id FROM desk_sms WHERE provider_id=? AND phone=?)", (errors, provider_id, phone))
            sender = (payload.get("from") or {}).get("phone_number")
            if codes - {"", "None"}:                    # v5.6: every rejection's Telnyx code is logged, strike or not
                LOGGER.warning("Telnyx rejection from %s to ...%s: codes %s (%s)", sender, phone[-4:], errors,
                               "carrier-brake strike" if codes & CARRIER_REJECT else "not a strike")
            if codes & UNDOCUMENTED:
                LOGGER.warning("Telnyx code %s to ...%s is undocumented: no strike, no cold text to this number for 7 days",
                               ",".join(sorted(codes & UNDOCUMENTED)), phone[-4:])
            if sender and codes & SPAM_FILTER:
                con.execute("INSERT INTO desk_sms_spam VALUES (?,?,?)", (deal_ledger.digits(sender) or sender,
                                                                      gateway.clock().timestamp(), errors))
            throttled = bool(sender and codes & CARRIER_REJECT
                             and carrier_brake(con, sender, gateway.clock())["throttled"])
        if codes & CARRIER_REJECT:
            strike_alert(gateway.clock(), state_dir=gateway.config.state_dir)
        if throttled:
            desk_alerts.emit("SYSTEM-CRITICAL", f"Telnyx carrier brake {sender}",
                             "Three or more carrier rejections in the latest 25 attempts. The sending number is throttled.")
    return True


def enqueue_action(deal, action, now):
    phone = deal_ledger.digits(action["to"])
    if not phone or sourcing.sms_toll_free(phone):
        return False
    bind(phone,deal["id"],"seller" if phone==deal_ledger.digits(deal.get("agent_phone")) else "buyer",phone)
    row = {"id":action["id"],"deal_id":deal["id"],"priority":deal.get("priority",9),"market":deal.get("market"),
           "phone":phone,"phone10":phone[-10:],"street":deal["street"],"state":deal["state"],"text":action["body"],
           "added":now.isoformat(),"timezone":str(outreach_policy.zone_for(deal) or ""),"kind":action["kind"]}
    with sourcing._state_lock():
        data = desk_state.read(sourcing.sms_queue_path(),{"rows":[]})
        if any(r.get("id")==row["id"] for r in data["rows"]):
            return False
        data["rows"].append(row)
        desk_state.atomic(sourcing.sms_queue_path(),json.dumps(data))
    return True


def pool_id(phone, deal_id):
    return hashlib.sha256(f"sms-pool|{phone[-10:]}|{deal_id}".encode()).hexdigest()[:28]


def row_id(row):
    return row.get("id") or hashlib.sha256((str(row.get("phone10"))+"|"+str(row.get("street"))+"|"+str(row.get("added"))).encode()).hexdigest()[:24]


def copy_for(row,now):
    phone = deal_ledger.digits(row.get("phone") or row.get("phone10"))
    if not phone or sourcing.sms_toll_free(phone) or row.get("pool"):
        return None
    book = ledger()
    if book.is_suppressed(phone):
        return None
    contact = book.get_contact(phone)
    if not direct_b2b() and (not contact or not contact.sms_permitted or not contact.consent_source):
        return None
    tz_hint = {"timezone": (contact.timezone if contact else "") or row.get("timezone") or "", "state": row.get("state") or "", "city": row.get("city") or "", "zip": row.get("zip") or ""}
    if not outreach_policy.open_now(tz_hint, now):
        return None
    data = deal_ledger.doc()["deals"]
    d = data.get(row.get("deal_id"))
    body = outreach_policy.clean(row.get("text") or row.get("sms") or row.get("body"))
    if not body or outreach_policy.copy_error(body):
        return None
    if d:
        a = d.get("actions",{}).get(row_id(row),{})
        if d.get("stage") in ("DEAD","ASSIGNED_CLOSED") or a.get("status") not in ("pending","reserved"):
            return None
        if phone != deal_ledger.digits(d.get("agent_phone")):
            b = d.get("buyers",{}).get(phone,{})
            if b.get("withdrawn") or a.get("kind") == "pitch" and not deal_ledger.fits_buyer(d, b):
                return None
            if a.get("kind") == "address_and_window":
                body = outreach_policy.buyer_release(d, booking="I will confirm your proposed time" in body)
            outreach_policy.anti_circumvention_guard(body,d,b)
        else:
            if not outreach_policy.seller_allowed(d["state"],now):
                return None
            body = outreach_policy.seller_copy(body,d["state"])
    elif not outreach_policy.seller_allowed(row.get("state"),now) or row.get("kind") in ("buyer","partner","pitch"):
        return None
    else:
        body = outreach_policy.seller_copy(body,row.get("state"))
    if append_opt_out() and book.needs_opt_out_notice(phone,now=now,idempotency_key=row_id(row)) and OPT_OUT_TEXT not in body:
        body += " " + OPT_OUT_TEXT
    return phone,body


def pending(now):
    return [(r,copy) for r in sourcing.sms_queue_rows() if r.get("status") not in ("sent","unknown","delivered")
            and (copy:=copy_for(r,now))]


def mark(key,status,now,provider_id=""):
    deal_id = None
    with sourcing._state_lock():
        data = desk_state.read(sourcing.sms_queue_path(),{"rows":[]})
        row = next((r for r in data["rows"] if row_id(r)==key),None)
        if not row:
            raise ValueError("unknown SMS queue id")
        row.update(status=status,sent_at=now.isoformat(),provider_id=provider_id)
        deal_id = row.get("deal_id")
        desk_state.atomic(sourcing.sms_queue_path(),json.dumps(data))
    if deal_id and not row.get("pool"):
        from engine.desk_dispatch import finish
        finish(deal_id,key,status,provider_id or "manual-"+key,"sms",now)


def campaign_limits(gate):
    def bounded(env, field, default, convert):
        values = [convert(default)]
        values.extend(convert(v) for v in (os.getenv(env), gate.get(field)) if v not in (None, ""))
        return min(values)

    cap = min(bounded("TELNYX_BRAND_DAILY_CAP", "daily_cap", 1000, int),
              bounded("TELNYX_TMOBILE_DAILY_CAP", "tmobile_daily_cap", 1000, int))
    mps = bounded("TELNYX_CAMPAIGN_MPS", "mps", .25 if mode() == "a2p_live" else gate.get("mps") or .25, float)
    return cap, mps


def pool_numbers(gate):
    configured = os.getenv("TELNYX_FROM_NUMBERS") or os.getenv("SMS_FROM_NUMBER", "")
    numbers = {deal_ledger.digits(n) for n in configured.split(",")}
    assigned = {deal_ledger.digits(n) for n in gate.get("assigned_numbers", ())}
    return sorted((numbers & assigned) - {""}) if gate.get("provisioned") else []


def carrier_brake(con, sender, now):
    """Throttle a sending number after 3+ spam / policy rejections (CARRIER_REJECT only) in its latest 25 attempts. Landline,
    invalid-number and other delivery codes are logged and reported, never strikes."""
    recent = con.execute(
        "SELECT d.at, COALESCE(a.errors,'') AS errors FROM desk_sms d "
        "LEFT JOIN desk_sms_attempt a USING(id) WHERE d.from_number=? ORDER BY d.at DESC LIMIT ?",
        (sender, BRAKE_WINDOW),
    ).fetchall()
    strikes = sum(bool(CARRIER_REJECT.intersection(row["errors"].split(","))) for row in recent)
    active = len(recent) == BRAKE_WINDOW and strikes > 2 and recent[0]["at"] > now.timestamp() - 1800
    return {"attempts": len(recent), "strikes": strikes, "throttled": active}


def brake_report(now, *, state_dir=None, hours=24):
    """Per sending number: the brake window (latest 25 attempts) with its strikes and every rejection code in it, plus every code
    seen in the last `hours`. Codes only (no recipient numbers): what tripped the brake and what did not count."""
    out = {}
    with db(state_dir) as con:
        senders = [r[0] for r in con.execute("SELECT DISTINCT from_number FROM desk_sms WHERE from_number IS NOT NULL AND at>=?",
                                              (now.timestamp() - hours * 3600,))]
        for sender in senders:
            window = con.execute(
                "SELECT COALESCE(a.errors,'') AS errors FROM desk_sms d LEFT JOIN desk_sms_attempt a USING(id) "
                "WHERE d.from_number=? ORDER BY d.at DESC LIMIT ?", (sender, BRAKE_WINDOW)).fetchall()
            day = con.execute(
                "SELECT COALESCE(a.errors,'') AS errors FROM desk_sms d LEFT JOIN desk_sms_attempt a USING(id) "
                "WHERE d.from_number=? AND d.at>=?", (sender, now.timestamp() - hours * 3600)).fetchall()
            in_window = collections.Counter(c for r in window for c in r["errors"].split(",") if c)
            in_day = collections.Counter(c for r in day for c in r["errors"].split(",") if c)
            brake = carrier_brake(con, sender, now)
            out[sender] = {
                **brake, "window_codes": dict(in_window), "strike_codes": {c: n for c, n in in_window.items() if c in CARRIER_REJECT},
                "not_strikes": {c: n for c, n in in_window.items() if c not in CARRIER_REJECT},
                "sent_last_hours": len(day), "codes_last_hours": dict(in_day),
            }
    return out


def undocumented_backoff(con, phone, now):
    """The undocumented Telnyx codes this number drew in the last UNDOCUMENTED_BACKOFF (empty = none)."""
    since = (now - UNDOCUMENTED_BACKOFF).timestamp()
    rows = con.execute("SELECT a.errors FROM desk_sms d JOIN desk_sms_attempt a ON a.id=d.id WHERE d.phone=? AND d.at>=? AND a.errors!=''",
                       (phone, since)).fetchall()
    return sorted({c for r in rows for c in str(r[0]).split(",")} & UNDOCUMENTED)


def reserve_number(gate, key, phone, text, now, *, lane="cold", parent=None, sender=None,
                   state_dir=None, spacing=0, track_contact=False):
    numbers = pool_numbers(gate)
    cap, mps = campaign_limits(gate)
    per_number = int(os.getenv("SMS_SENDER_DAILY_CAP", "1000"))
    if not (numbers and cap > 0 and mps > 0) or sender is not None and sender not in numbers:
        return None
    parts = sms_copy.segments(text)
    stamp = now.timestamp()
    day = now.astimezone(ET).date().isoformat()
    with db(state_dir) as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM desk_sms WHERE id=?", (key,)).fetchone():
            return None
        if lane != "reply" and undocumented_backoff(con, phone, now):
            return None
        # A follow-up claims its parent once. Any inbound, even an unclassified reply, cancels it.
        if parent:
            if con.execute("SELECT 1 FROM desk_sms_attempt WHERE parent=?", (parent,)).fetchone():
                return None
            first = con.execute("SELECT at,status FROM desk_sms WHERE id=? AND phone=?", (parent, phone)).fetchone()
            if (not first or first["status"] not in ("sent", "delivered", "accepted", "queued", "sending")
                    or not COOLDOWN.total_seconds() <= stamp - first["at"] < 72 * 3600):
                return None
            at = datetime.fromtimestamp(first["at"], timezone.utc).isoformat()
            if con.execute("SELECT 1 FROM inbound WHERE from_phone=? AND received_at>=?", (phone, at)).fetchone():
                return None
        if track_contact and con.execute("SELECT 1 FROM desk_sms WHERE phone=? AND at>?", (
                phone, stamp - COOLDOWN.total_seconds())).fetchone():
            return None
        last = con.execute("SELECT at,parts FROM desk_sms ORDER BY at DESC LIMIT 1").fetchone()
        if last and last["at"] + last["parts"] / mps + spacing > stamp:
            return None
        slowed = {n for n in numbers if spam_strikes(con, n, now)}           # v6.1 item 3: half pace after a spam-filter rejection
        if slowed and lane != "reply":
            mine = {n: con.execute("SELECT MAX(at) FROM desk_sms WHERE from_number=?", (n,)).fetchone()[0] for n in slowed}
            numbers = [n for n in numbers if n not in slowed or not mine[n] or mine[n] + 2 * 2 / mps <= stamp]
            if not numbers:
                return None
        usage = {r["from_number"]: r["n"] for r in con.execute(
            "SELECT from_number,SUM(parts) n FROM desk_sms WHERE day=? GROUP BY from_number", (day,))}
        if lane != "reply":
            if sum(usage.values()) + parts > cap:
                return None
            healthy = []
            for number in numbers:
                if usage.get(number, 0) + parts > per_number:
                    continue
                if carrier_brake(con, number, now)["throttled"]:
                    continue
                healthy.append(number)
            if not healthy:
                return None
            # Prefer the number with the most remaining capacity. An unhealthy number probes after a quiet period.
            sender = min(healthy, key=lambda n: (usage.get(n, 0), n))
        con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,'reserved','')", (key, phone, sender, day, stamp, parts))
        con.execute("INSERT INTO desk_sms_attempt(id,lane,parent) VALUES (?,?,?)", (key, lane, parent))
        return sender


def spam_strikes(con, sender, now, window=SPAM_SLOW):
    return con.execute("SELECT COUNT(*) FROM desk_sms_spam WHERE from_number=? AND at>?",
                       (deal_ledger.digits(sender) or sender, now.timestamp() - window.total_seconds())).fetchone()[0]


def copy_variant(now, *, state_dir=None):
    """v6.1 item 3: the copy rotation offset: every spam-filter rejection in the last 24 hours moves every text to the next wording."""
    try:
        with db(state_dir) as con:
            return int(con.execute("SELECT COUNT(*) FROM desk_sms_spam WHERE at>?", (now.timestamp() - 86400,)).fetchone()[0])
    except Exception:                                                # noqa: BLE001
        return 0


def failure_codes(now, *, state_dir=None, hours=24):
    """{code: count} of every Telnyx error code on our texts in the last `hours` (digest), plus the day's carrier strikes."""
    out: dict[str, int] = {}
    with db(state_dir) as con:
        for row in con.execute("SELECT COALESCE(a.errors,'') e FROM desk_sms d LEFT JOIN desk_sms_attempt a USING(id) WHERE d.at>=?",
                               (now.timestamp() - hours * 3600,)):
            for code in filter(None, row["e"].split(",")):
                out[code] = out.get(code, 0) + 1
    return out


def strike_alert(now, *, state_dir=None):
    """One [SMS-STRIKES] a day once 2+ carrier strikes landed today (codes only, never a recipient number)."""
    codes = failure_codes(now, state_dir=state_dir, hours=max(1, now.astimezone(ET).hour + 1))
    strikes = sum(n for c, n in codes.items() if c in CARRIER_REJECT)
    if strikes < STRIKE_ALERT_AT:
        return False
    day = now.astimezone(ET).date().isoformat()
    body = (f"{strikes} carrier strikes on texts today (codes: " + ", ".join(f"{c} x{n}" for c, n in sorted(codes.items())) +
            ").\n\nDead numbers (landline / invalid / unreachable) are on the stop list and never retried; spam-filter rejections rotate "
            "the copy and slow that sending number for an hour. Three strikes in a number's latest 25 attempts throttle it.\n"
            "Detail: python scripts/national_autopilot.py --sms-brake-report")
    try:
        return bool(desk_alerts.emit("SMS-STRIKES", f"{strikes} carrier strikes {day}", body))
    except Exception:                                                # noqa: BLE001
        return False


def complete(gateway, key, phone, result=None, error=None, *, success_time=None):
    codes = {str(code) for code in getattr(error, "codes", ())}
    if codes & DEAD_NUMBER:
        gateway.ledger.suppress(phone, reason="carrier: dead number (" + ",".join(sorted(codes & DEAD_NUMBER)) + ")", source="telnyx")
    transient = (isinstance(error, ProviderError) and error.accepted is False and not codes
                 and error.status_code in (503, None))
    status = (result.status if result else "unknown" if getattr(error, "accepted", False) is None
              else "retryable" if transient else "rejected")
    provider_id = (result.message_id or "") if result else ""
    with db(gateway.config.state_dir) as con:
        con.execute("BEGIN IMMEDIATE")
        receipt = con.execute("SELECT status,errors FROM desk_sms_receipt WHERE provider_id=? AND phone=?",
                              (provider_id, phone)).fetchone()
        recorded_status = receipt["status"] if receipt else status
        errors = receipt["errors"] if receipt else ",".join(sorted(codes))
        con.execute("UPDATE desk_sms SET status=?,provider_id=? WHERE id=?", (recorded_status, provider_id, key))
        if success_time:
            con.execute("UPDATE desk_sms SET at=MAX(at,?) WHERE id=?", (success_time.timestamp(), key))
        if errors:
            con.execute("UPDATE desk_sms_attempt SET errors=? WHERE id=?", (errors, key))
        if codes & SPAM_FILTER:
            sender = (con.execute("SELECT from_number FROM desk_sms WHERE id=?", (key,)).fetchone() or [None])[0]
            if sender:
                con.execute("INSERT INTO desk_sms_spam VALUES (?,?,?)", (sender, (success_time or gateway.clock()).timestamp(), errors))
    if codes & CARRIER_REJECT:
        strike_alert(success_time or gateway.clock(), state_dir=gateway.config.state_dir)
    return status


def cold_minute(now):
    local = now.astimezone(ET)
    return local.hour * 60 + local.minute - COLD_START if local.weekday() < 6 else -1


def paced_limit(now, cap):
    minute = cold_minute(now)
    if 0 <= minute < COLD_END - COLD_START:
        return cap * min(COLD_END - COLD_START, minute + 3) // (COLD_END - COLD_START)
    return 0


def usage(now, *, state_dir=None):
    day = now.astimezone(ET).date().isoformat()
    with db(state_dir) as con:
        return {r["lane"]: r["units"] for r in con.execute(
            "SELECT COALESCE(a.lane,'cold') lane,SUM(d.parts) units FROM desk_sms d "
            "LEFT JOIN desk_sms_attempt a USING(id) WHERE d.day=? GROUP BY lane", (day,))}


def _hungry_metros(now):
    try:
        from engine import buyer_targets
        return {m["metro"].lower() for m in buyer_targets.under_target(now)}
    except Exception:                                                # noqa: BLE001
        return set()


def _in_metros(row, metros):
    text = f"{row.get('market') or ''} {row.get('city') or ''}".lower()
    return any(m and m in text for m in metros)


def _program_rows(now, gateway, *, intent_only=False):
    book = gateway.ledger
    contacts = book.program_contacts()
    suppressed = book.suppressed_phones()
    emails, phones = sourcing._stop_lists()
    deals = deal_ledger.doc()["deals"]
    with db(gateway.config.state_dir) as con:
        cooling = {r[0] for r in con.execute("SELECT DISTINCT phone FROM desk_sms WHERE at>?",
                                           (now.timestamp() - COOLDOWN.total_seconds(),))}
        prior = {r["id"]: dict(r) for r in con.execute(
            "SELECT id,status,at FROM desk_sms WHERE at>=?", (now.timestamp() - 72 * 3600,))}
        attempted = {r[0] for r in con.execute("SELECT id FROM desk_sms")}
        bumped = {r[0] for r in con.execute("SELECT parent FROM desk_sms_attempt WHERE parent IS NOT NULL")}
        replies = {r["from_phone"]: r["at"] for r in con.execute(
            "SELECT from_phone,MAX(received_at) at FROM inbound WHERE received_at>=? GROUP BY from_phone",
            ((now - timedelta(hours=72)).astimezone(timezone.utc).isoformat(),))}
    queue = sourcing.sms_queue_rows(pending_only=False)
    hungry = _hungry_metros(now)
    queue = sorted((r for r in queue if r.get("pool")), key=lambda r: (    # v6.0 item 2 / v6.1 item 2: buyers first
        r.get("kind") not in ("buyer", "partner"), not _in_metros(r, hungry),
        not r.get("sms_only"), not bool(sms_copy.listing_hooks(r)), r.get("added") or "",
    ))
    variant = copy_variant(now, state_dir=gateway.config.state_dir)
    fresh, bumps, hand = [], [], []
    for row in queue:
        phone = row["phone"]
        if sourcing.sms_toll_free(phone) or phone in suppressed or (not direct_b2b() and phone not in contacts) or phone in cooling or sourcing._sms_row_stopped(row, emails, phones):
            continue
        if (row["state"] in sourcing.SMS_BARRED_STATES or deals.get(row["deal_id"], {}).get("stage") in INACTIVE_STAGES
                or row.get("kind") == "listing" and not outreach_policy.seller_allowed(row["state"], now)):
            continue
        if dnc_hold(row, now):                                  # v5.6: a listing agent's cell is texted by software only once scrubbed
            hand.append((row_id(row), national_dnc.status(phone, now)))
            continue
        zone = outreach_policy.zone_for({"timezone": contacts.get(phone) or row.get("timezone"),
                                         "state": row["state"], "city": row.get("city"), "zip": row.get("zip")})
        if not zone:
            continue
        local = now.astimezone(zone)
        if not intent_only and not 8 * 60 <= local.hour * 60 + local.minute < 20 * 60 + 30:
            continue
        key = row_id(row)
        if not row.get("status") and key not in attempted:
            limit = 154 - (1 + len(OPT_OUT_TEXT) if (append_opt_out() and book.needs_opt_out_notice(phone, now=now, idempotency_key=key)) else 0)
            body = sms_copy.compose({**row, "copy_variant": variant} if variant else row, limit=limit)
            if body:
                fresh.append((row, key, body, str(zone), None))
        elif key in prior and key not in bumped:
            p = prior[key]
            if p["status"] not in ("sent", "delivered", "accepted", "queued", "sending"):
                continue
            if (now.timestamp() - p["at"] < COOLDOWN.total_seconds()
                    or replies.get(phone, "") >= datetime.fromtimestamp(p["at"], timezone.utc).isoformat()):
                continue
            if body := sms_copy.compose(row, bump=True):
                bumps.append((row, key + "-bump", body, str(zone), key))
    if hand and not intent_only:
        sourcing.sms_queue_hand_send(hand, now)
    return fresh, sorted(bumps, key=lambda entry: prior[entry[4]]["at"])


def dnc_hold(row, now):
    """v5.6 item 24: an automated text to a listing agent's cell needs National DNC data at most 31 days old that clears the number
    (engine/national_dnc). Registered or unscrubbed = no automated text; sms_queue_hand_send moves the row (unscrubbed to the hand-send
    list, registered to stopped)."""
    return bool(national_dnc.SCRUB and _row_is_listing(row) and national_dnc.status(row.get("phone") or row.get("phone10"), now) != "clear")


def _row_is_listing(row):
    return str(row.get("kind") or ("listing" if row.get("street") else "")).strip().lower() == "listing"


def send_program_text(gateway, phone, body, key, now, zone, *, kind="buyer"):
    """v5.7: one program text we start (a walk request to a buyer with no live thread), under the same consent as the cold program
    (SMS_DIRECT_B2B or a documented consent), the campaign's number reservation, quiet hours, brakes and the stop list.
    -> (status, from_number)."""
    if sourcing.sms_toll_free(phone) or gateway.ledger.is_suppressed(phone):
        return "skipped", ""
    contact = gateway.ledger.get_contact(phone)
    if not contact or not contact.sms_permitted or not contact.consent_source:
        if not direct_b2b():
            return "no_consent", ""
        contact = SMSContact(phone=phone, timezone=str(zone), sms_permitted=True, consent_source=f"b2b_{kind}", business_line=True)
    gate = desk_state.read(Path(gateway.config.state_dir) / "telnyx_campaign.json", {})
    with_notice = body
    if append_opt_out() and gateway.ledger.needs_opt_out_notice(phone, now=now, idempotency_key=key):
        with_notice += " " + OPT_OUT_TEXT
    number = reserve_number(gate, key, phone, with_notice, now, lane="cold", state_dir=gateway.config.state_dir, spacing=.1,
                            track_contact=True)
    if not number:
        return "deferred", ""
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key, now=now,
                                  timezone_name=str(zone), queue_if_unavailable=False, program=True)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        return "rejected", number
    complete(gateway, key, phone, result, success_time=gateway.clock())
    return result.status, number


def send_operator_text(gateway, phone, body, key, now, zone):
    """v6.0 item 15: one operator correction (scripts/sms_send.py) through the program's own gates: consent (a recorded opt-in or
    SMS_DIRECT_B2B), the stop list, the campaign number reservation (brand cap, 0.25/s throttle, carrier brake), quiet hours and the
    duplicate guard. Unlike a program text it may go inside the 48-hour cooldown (it answers a live thread). -> (status, from_number)."""
    if sourcing.sms_toll_free(phone) or gateway.ledger.is_suppressed(phone):
        return "suppressed", ""
    contact = gateway.ledger.get_contact(phone)
    if not contact or not contact.sms_permitted or not contact.consent_source:
        if not direct_b2b():
            return "no_consent", ""
        contact = SMSContact(phone=phone, timezone=str(zone), sms_permitted=True, consent_source="b2b_operator", business_line=True)
    if gateway.ledger.outbound_status(key):                          # the same text to the same number already went
        return "duplicate", ""
    gate = desk_state.read(Path(gateway.config.state_dir) / "telnyx_campaign.json", {})
    number = reserve_number(gate, key, phone, body, now, lane="cold", state_dir=gateway.config.state_dir)
    if not number:
        return "deferred", ""
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key, now=now,
                                  timezone_name=str(zone), queue_if_unavailable=False, program=True)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        return "rejected:" + (",".join(sorted(str(c) for c in getattr(exc, "codes", ()))) or type(exc).__name__), number
    complete(gateway, key, phone, result, success_time=gateway.clock())
    return result.status, number


def _dispatch_program(gateway, gate, item, now, rng):
    row, key, body, zone, parent = item
    phone = row["phone"]
    if row["kind"] == "listing":
        if not outreach_policy.seller_allowed(row["state"], now):
            return "skipped"
        body = outreach_policy.seller_copy(body, row["state"])
    if sourcing.sms_toll_free(phone) or gateway.ledger.is_suppressed(phone) or dnc_hold(row, now):
        return "skipped"
    with_notice = body
    if append_opt_out() and gateway.ledger.needs_opt_out_notice(phone, now=now, idempotency_key=key):
        with_notice += " " + OPT_OUT_TEXT

    contact = gateway.ledger.get_contact(phone)
    if not contact or not contact.sms_permitted or not contact.consent_source:
        if not direct_b2b():
            return "skipped"
        contact = SMSContact(
            phone=phone,
            timezone=str(zone),
            sms_permitted=True,
            consent_source=f"b2b_{row.get('kind', 'directory')}",
            business_line=True,
        )
    number = reserve_number(gate, key, phone, with_notice, now, lane="followup" if parent else "cold",
                            parent=parent, state_dir=gateway.config.state_dir, spacing=rng.uniform(.1, .8),
                            track_contact=True)
    if not number:
        return "deferred"
    if not parent and row["kind"] == "listing":
        fields = {k: row[k] for k in ("city", "market", "zip", "agent_name", "listing_id", "url", "description",
                                      "ask", "dom", "beds", "sqft", "rehab", "facts", "underwriting",
                                      "assignment_target") if row.get(k) is not None}
        deal_id = deal_ledger.upsert(row["street"], row["state"], now, agent_phone=phone,
                                     agent_email=row.get("email") or "", **fields)
        bind(phone, deal_id, "seller", row.get("email") or phone)
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key,
                                  now=now, timezone_name=zone, queue_if_unavailable=False, program=True)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        if not parent:
            mark(key, "rejected", now)
        if isinstance(exc, ProviderError) and exc.status_code in (401, 402, 403) and not exc.codes:
            desk_alerts.emit("API_OR_AUTH_EXHAUSTED", "telnyx", "Telnyx rejected the campaign credentials or balance.")
            return "deferred"
        return "rejected"
    complete(gateway, key, phone, result, success_time=gateway.clock())
    if not parent:
        mark(key, result.status, now, result.message_id or "")
    return result.status


SHUTDOWN = threading.Event()        # v6.2 step 4: set by the SMS service on SIGTERM; worker threads stop picking work and wake from their waits


def _interruptible_sleep(seconds):
    SHUTDOWN.wait(seconds)


def _live_tick(now, gateway, limit, *, sleep=_interruptible_sleep, rng=None):
    gate = desk_state.read(Path(gateway.config.state_dir) / "telnyx_campaign.json", {})
    counts = {"mode": "a2p_live", "sent": 0, "followups": 0, "used": usage(now, state_dir=gateway.config.state_dir)}
    cap, mps = campaign_limits(gate)
    if not pool_numbers(gate) or not gateway.primary or mps <= 0:
        return {**counts, "held": "Telnyx campaign or pool unavailable"}
    if not 0 <= cold_minute(now) < COLD_END - COLD_START:
        return counts
    cold = counts["used"].get("cold", 0)
    followups = counts["used"].get("followup", 0)
    budget = max(0, paced_limit(now, cap) - cold - followups)
    if not budget:
        return counts
    rng = rng or random.Random()
    fresh, bumps = _program_rows(now, gateway)
    seen = set()
    def unique(entries):
        result = []
        for entry in entries:
            phone = entry[0]["phone"]
            if phone not in seen:
                seen.add(phone)
                result.append(entry)
        return result
    bumps = unique(bumps)
    fresh = unique(fresh)
    bump_slots = max(0, paced_limit(now, min(FOLLOWUP_DAILY_CAP, cap)) - followups)
    # Reserve pace for fresh messages first; carry a small separate allowance for due bumps.
    attempts = min(limit, budget)
    planned_bumps = min(bump_slots, len(bumps), max(1, attempts // 5)) if attempts > 1 or not fresh else 0
    batch = fresh[:attempts - planned_bumps] + bumps[:planned_bumps]
    if len(batch) < attempts:
        batch += bumps[planned_bumps:min(bump_slots, planned_bumps + attempts - len(batch))]
    previous_parts = 1
    for index, item in enumerate(batch):
        if SHUTDOWN.is_set():                                       # v6.2 step 4: a stop was asked for: the text in flight finished, no new one
            break
        if index:
            # v6.1 item 2 (Dec 9: 60-97 texts a day against a 1,000 brand cap): the wait follows the previous text's segments, so a
            # 2-segment text no longer makes the next reservation "deferred" and end the whole batch at one or two texts a tick.
            sleep(previous_parts / mps + rng.uniform(.85, 1.3))
        current = gateway.clock()
        if SHUTDOWN.is_set() or not 0 <= cold_minute(current) < COLD_END - COLD_START:
            break
        status = _dispatch_program(gateway, gate, item, current, rng)
        if status == "deferred":                                    # the shared throttle (a reply took the slot): wait once, try again
            sleep(2 / mps + rng.uniform(.85, 1.3))
            current = gateway.clock()
            status = _dispatch_program(gateway, gate, item, current, rng)
        previous_parts = max(1, sms_copy.segments(item[2]) or 1)
        if status == "sent":
            counts["followups" if item[-1] else "sent"] += 1
        if status == "deferred":
            break
    return counts


def tick(now, *, limit=10):
    if mode()=="copy_paste_queue":
        rows = pending(now)
        high = [(row_id(r),p,t) for r,(p,t) in rows if str(r.get("priority",9)) in {"0","1","P0","P1"}]
        with desk_state.lock(root()/".manual-sms-alert.lock"):
            with db() as con:
                seen = {r[0] for r in con.execute("SELECT id FROM manual_notices")}
            new = sorted((r for r in high if r[0] not in seen))[:limit]
            if new:
                key = hashlib.sha256("|".join(r[0] for r in new).encode()).hexdigest()[:20]
                desk_alerts.emit("MANUAL_SMS_BATCH",key,"\n\n".join(p+"  "+i+"\n"+t for i,p,t in new))
                with db() as con:
                    con.executemany("INSERT OR IGNORE INTO manual_notices VALUES(?)",[(r[0],) for r in new])
        return {"mode":mode(),"available":len(high)}
    cfg = replace(SMSGatewayConfig.from_env(), state_dir=root())
    gateway = SMSGateway.from_env()
    return _live_tick(now, SMSGateway(cfg, primary=gateway.primary), limit)


PROACTIVE_GAP = timedelta(minutes=10)


def recent_outbound(gateway, phone, now, gap=PROACTIVE_GAP):
    """v5.7: did we text this number in the last `gap`? A text that is not the answer to a new inbound waits until it is False."""
    since = (now - gap).astimezone(timezone.utc).isoformat()
    with gateway.ledger._db() as con:
        return bool(con.execute("SELECT 1 FROM sms_history WHERE phone=? AND at>=? AND COALESCE(direction,'out')='out' LIMIT 1",
                                (phone, since)).fetchone())


def send_reply(gateway, message, body, *, key, sleep=time.sleep):
    """Use the receiving pool number and the shared campaign rate, independently of program quotas."""
    state_dir = gateway.config.state_dir
    existing = gateway.ledger.outbound_status(key)
    if existing and existing["status"] == "failed":
        with db(state_dir) as con:
            attempt = con.execute("SELECT status FROM desk_sms WHERE id=?", (key,)).fetchone()
        if attempt and attempt["status"] == "retryable":
            key += "-retry"
            existing = gateway.ledger.outbound_status(key)
    if existing:
        return existing["status"], existing["provider_message_id"]
    from engine.sms_negotiator import _repeated
    history = gateway.ledger.history(message.from_phone, message.to_phone, through=gateway.clock())
    if _repeated(body, history):
        return "duplicate", None
    gate = desk_state.read(Path(state_dir) / "telnyx_campaign.json", {})
    if message.to_phone not in pool_numbers(gate) or not gateway.primary:
        raise RuntimeError("Inbound SMS sender number is unavailable")
    _, mps = campaign_limits(gate)
    if mps <= 0:
        raise RuntimeError("Telnyx campaign throughput is unavailable")
    phone = message.from_phone
    # A short wait for the campaign token is independent of the cold sender's quiet hours and counters.
    deadline = time.monotonic() + 20
    while True:
        if gateway.ledger.is_suppressed(phone):
            return "suppressed", None
        now = gateway.clock()
        number = reserve_number(gate, key, phone, body, now, lane="reply", sender=message.to_phone,
                                state_dir=state_dir)
        if number:
            break
        with db(state_dir) as con:
            reservation = con.execute("SELECT status FROM desk_sms WHERE id=?", (key,)).fetchone()
            if reservation and reservation["status"] == "reserved" and not gateway.ledger.outbound_status(key):
                # Recover a crash between the campaign reservation and the gateway reservation.
                con.execute("DELETE FROM desk_sms WHERE id=? AND status='reserved'", (key,))
                con.execute("DELETE FROM desk_sms_attempt WHERE id=?", (key,))
        if time.monotonic() >= deadline:
            raise RuntimeError("SMS reply budget slot temporarily busy")
        sleep(.3)
    try:
        result = gateway.send_sms(to=phone, body=body, from_number=number, idempotency_key=key,
                                  now=now, reply_to=message, queue_if_unavailable=False)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        if isinstance(exc, ProviderError) and set(exc.codes) & LANDLINE:
            return "suppressed", None
        raise
    return complete(gateway, key, phone, result, success_time=gateway.clock()), result.message_id


def status(now):
    book = ledger()
    contacts = book.program_contacts()
    suppressed = book.suppressed_phones()
    emails, phones = sourcing._stop_lists()
    queued = [row for row in sourcing.sms_queue_rows(pending_only=False)
              if row.get("pool") and not row.get("status") and row["phone"] not in suppressed
              and not sourcing._sms_row_stopped(row, emails, phones)]
    gate = desk_state.read(root() / "telnyx_campaign.json", {})
    cap, mps = campaign_limits(gate)
    gateway = SMSGateway(SMSGatewayConfig(state_dir=root()))
    fresh, followups = _program_rows(now, gateway, intent_only=True)
    with db() as con:
        accepted = con.execute("SELECT COUNT(*) FROM desk_sms WHERE status IN ('sent','delivered','accepted','sending','queued')").fetchone()[0]
    return {
        "mode": mode(), "provisioned": bool(gate.get("provisioned")), "active_numbers": len(pool_numbers(gate)),
        "daily_campaign_segments": cap, "campaign_mps": mps, "sent_attempts_by_lane": usage(now),
        "pending": len(queued), "eligible": len(fresh), "due_followups": len(followups),
        "desk_sms_accepted": accepted,
        "awaiting_documented_consent": 0 if direct_b2b() else sum(row["phone"] not in contacts for row in queued),
        "floor": sourcing.SMS_QUEUE_FLOOR, "target": sourcing.SMS_QUEUE_TARGET,
    }
