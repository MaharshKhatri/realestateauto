"""Manual and Telnyx transports share identities, explicit consent, opt-outs and reservations."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from engine import carrier_lookup, deal_ledger, desk_alerts, desk_state, free_lead_sourcing as sourcing, national_dnc, outreach_policy, sms_copy
from engine.sms_gateway import (
    OPT_OUT_TEXT, ComplianceLedger, ProviderError, SMSApprovalHeld, SMSContact, SMSGateway, SMSGatewayConfig, SMSError,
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
CREATE TABLE IF NOT EXISTS desk_sms_spam (from_number TEXT, at REAL, codes TEXT);
CREATE TABLE IF NOT EXISTS desk_sms_body (id TEXT PRIMARY KEY, day TEXT, fingerprint TEXT, phone TEXT);
CREATE INDEX IF NOT EXISTS desk_sms_body_day ON desk_sms_body(day, fingerprint);"""
# 2026-12-12: 40021 IS documented after all: the HTTP 400 body reads "Destination is not a mobile phone: Mobile-only setting is active but
# the destination is not mobile" (developers.telnyx.com/docs/overview/errors/40021). 147 of 170 refusals on Dec 10-11 were landlines /
# office lines; it is a landline code now (dead-number list, never retried) and refused texts no longer count toward the daily cap.
LANDLINE = {"10002", "21614", "30006", "40001", "40013", "40302", "40305", "40021"}
# v6.2 step 6: 40021 (33 rejections on Dec 8-9) is on none of Telnyx's published error-code pages (messaging error codes, the API error
# catalog, message detail records; read 2026-12-09), so it is NOT treated as a landline (that dead-listed the number for good). An
# undocumented code is no carrier-brake strike; the number gets no cold / program text for UNDOCUMENTED_BACKOFF and is reported as
# "undocumented" so the operator can ask Telnyx support. A reply to someone who texted us still goes.
UNDOCUMENTED: set[str] = set()
UNDOCUMENTED_BACKOFF = timedelta(days=7)
CARRIER_REJECT = {"40002", "40300", "40008", "40003"}   # spam / policy: the ONLY codes that are carrier-brake strikes
# v8.2 (Dec 16: one 40012 "invalid destination number" counted as a carrier-brake strike): 40012 is a bad number, not a spam / policy
# refusal. It stays a dead number (DEAD_NUMBER: never texted again, e-mail-only on every deal) and no longer counts toward the brake.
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


TEXTED_US_DAYS = 30
RECEIPT_FAILED = frozenset({"sending_failed", "delivery_failed"})


def texted_us(gateway, phone) -> bool:
    """2026-12-12 (Reveal Home Buyers: texted "Confirmed" at 22:36, our 22:38 answer was finalized with 40008 at 02:56 and the number went on
    the dead list): a number that texted us in the last 30 days is a live mobile; a delivery error on it is a failed text, never a dead
    number. Unreadable ledger = False (the old rule)."""
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=TEXTED_US_DAYS)).isoformat()
        with gateway.ledger._db() as con:
            return con.execute("SELECT 1 FROM inbound WHERE from_phone=? AND received_at>=? LIMIT 1", (phone, since)).fetchone() is not None
    except Exception:                                                # noqa: BLE001
        return False


VOIP_PERMANENT_V80 = True
COLD_SMS_SPILLOVER_V80 = True
SPILLOVER_MIN_BUYER_MOBILE = 10
_DESK_SCAN_CTX = threading.local()


def _is_cached_non_mobile(phone: str, now: datetime, state_dir=None) -> str:
    """Return cached non-mobile line type ('voip', 'fixed line', 'landline', 'toll_free', etc.) if known, else ''."""
    kind = str(carrier_lookup.cached(phone, now, state_dir) or "").strip().lower()
    if not kind:
        return ""
    if kind in {"voip", "fixed line", "fixed_line", "landline", "fixed", "toll_free", "toll free"} or carrier_lookup.is_landline(kind):
        return kind
    return ""


def _mark_ledger_voip_skipped(phone: str, now: datetime, *, reason: str = "voip_40021") -> int:
    """Permanently advance any pending/reserved pitch action & sms_queue row for a VoIP/dead number so it can never re-enter fresh."""
    digits = deal_ledger.digits(phone)
    if not digits:
        return 0
    changed = 0
    ledger_path = deal_ledger.path()
    if ledger_path.exists():
        with contextlib.suppress(Exception):
            with desk_state.edit(ledger_path, {"deals": {}}) as doc:
                for d in (doc.get("deals") or {}).values():
                    if not isinstance(d, dict):
                        continue
                    for a in (d.get("actions") or {}).values():
                        if not isinstance(a, dict):
                            continue
                        if (deal_ledger.digits(a.get("to") or "") == digits and a.get("kind") in DESK_PITCH_KINDS
                                and (a.get("status") in ("pending", "reserved", "routed_sms")
                                     or (reason.startswith("telnyx_") and a.get("status") == "sent" and not a.get("replied")))):
                            a["status"] = "skipped_voip"
                            a["skip_reason"] = reason
                            a["skipped_at"] = now.isoformat()
                            changed += 1
    q_path = sourcing.sms_queue_path()
    if q_path.exists():
        with contextlib.suppress(Exception):
            with sourcing._state_lock():
                q_doc = desk_state.read(q_path, {"rows": []})
                dirty = False
                for r in q_doc.get("rows") or ():
                    if (isinstance(r, dict) and deal_ledger.digits(r.get("phone") or r.get("phone10")) == digits
                            and r.get("kind") in DESK_PITCH_KINDS and r.get("status") not in ("delivered", "skipped_voip")
                            and (r.get("status") != "sent" or reason.startswith("telnyx_"))):
                        r["status"] = "skipped_voip"
                        r["skip_reason"] = reason
                        dirty = True
                if dirty:
                    desk_state.atomic(q_path, json.dumps(q_doc))
    return changed


def landline_first_text(gateway, phone, now) -> bool:
    """2026-12-12: before the FIRST text to a number (never texted by us, never texted us), one cached Telnyx line-type lookup. A fixed
    line (and in v8.0, any VoIP / non-mobile line when VOIP_PERMANENT_V80 is active) goes on the stop list & is marked skipped_voip."""
    if not carrier_lookup.enabled() or texted_us(gateway, phone):
        return False
    digits = deal_ledger.digits(phone)
    try:
        with gateway.ledger._db() as con:
            sent = con.execute("SELECT 1 FROM outbound WHERE to_phone IN (?,?,?) LIMIT 1",
                               (phone, digits, "+1" + digits)).fetchone()
    except Exception:                                                # noqa: BLE001
        sent = None
    if sent:
        return False
    kind = carrier_lookup.line_type(phone, now, gateway.config.state_dir)
    if not carrier_lookup.is_landline(kind):
        return False
    if carrier_lookup.is_fixed(kind) or VOIP_PERMANENT_V80:
        try:
            label = "landline" if carrier_lookup.is_fixed(kind) else (kind or "voip")
            gateway.ledger.suppress(phone, reason=f"carrier lookup: {label}", source="carrier_lookup", now=now)
        except Exception:                                                # noqa: BLE001
            LOGGER.warning("carrier lookup: could not record a non-mobile line")
        if VOIP_PERMANENT_V80:
            _mark_ledger_voip_skipped(phone, now, reason=f"carrier_{kind or 'voip'}")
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
        if codes & DEAD_NUMBER and not texted_us(gateway, phone):
            gateway.ledger.suppress(phone, reason="carrier: dead number (" + ",".join(sorted(codes & DEAD_NUMBER)) + ")", source="telnyx")
            if VOIP_PERMANENT_V80:
                if "40021" in codes:
                    carrier_lookup.record(phone, "voip", now=gateway.clock(), state_dir=gateway.config.state_dir)
                elif "40012" in codes:                                  # v8.2: an invalid number is screened before Telnyx from now on
                    carrier_lookup.record(phone, "invalid", now=gateway.clock(), state_dir=gateway.config.state_dir)
                _mark_ledger_voip_skipped(phone, gateway.clock(), reason="telnyx_" + (",".join(sorted(codes & DEAD_NUMBER)) or "dead"))
                try:
                    from engine import number_screen
                    number_screen.mark_email_only(phone, "telnyx_" + (",".join(sorted(codes & DEAD_NUMBER)) or "dead"), gateway.clock())
                except Exception:                                       # noqa: BLE001 - bookkeeping never stops the receipt
                    LOGGER.debug("mark e-mail-only failed", exc_info=True)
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
        if status in RECEIPT_FAILED:
            # 2026-12-12: a text the carrier never delivered (Reveal, 40008) still counted as "sent", so the one-unprompted-text rule
            # refused its resend for 24 hours. The gateway's own outbound row now says failed.
            try:
                with gateway.ledger._db() as ocon:
                    ocon.execute("UPDATE outbound SET status='failed', error=COALESCE(error,'') || ? WHERE provider_message_id=?",
                                (f" receipt:{status}:{errors}", provider_id))
            except Exception:                                        # noqa: BLE001
                LOGGER.warning("receipt status not written to outbound", exc_info=True)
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


RELEASABLE = ("rejected", "failed")   # desk_sms statuses a local refusal leaves behind
RELEASE_LOCAL_REFUSALS = True   # v6.8: scripts/sms_send.py could never retry a text whose first try a local gate refused


def queued(action_id):
    """True when this desk action already sits in the SMS queue (enqueue_action returns False for a row it already holds)."""
    try:
        return any(r.get("id") == action_id for r in desk_state.read(sourcing.sms_queue_path(), {"rows": []}).get("rows", []))
    except Exception:                                                     # noqa: BLE001
        return False


def release(key, state_dir=None):
    """v6.8: give back a reservation that never reached the provider (a local refusal), so the same text can be tried again later."""
    with db(state_dir) as con:
        con.execute("DELETE FROM desk_sms WHERE id=? AND COALESCE(provider_id,'')=''", (key,))
        con.execute("DELETE FROM desk_sms_attempt WHERE id=? AND NOT EXISTS (SELECT 1 FROM desk_sms WHERE id=?)", (key, key))
        con.execute("DELETE FROM desk_sms_body WHERE id=? AND NOT EXISTS (SELECT 1 FROM desk_sms WHERE id=?)", (key, key))


def pool_id(phone, deal_id):
    return hashlib.sha256(f"sms-pool|{phone[-10:]}|{deal_id}".encode()).hexdigest()[:28]


def row_id(row):
    return row.get("id") or hashlib.sha256((str(row.get("phone10"))+"|"+str(row.get("street"))+"|"+str(row.get("added"))).encode()).hexdigest()[:24]


# v8.1 (2026-12-16): a buyer text is written when it is staged and can sit in the queue for days; when the deal's buyer price moved
# meanwhile (a contracted deal $103K -> $100.5K by the dispo ladder; a Columbus deal texts quoting $115,000 with a $95,000 buyer price) the
# old number went out. At send time a figure within 0.5x-1.3x of the deal's one buyer price that differs from it is replaced by it.
CANONICAL_PITCH_PRICE = True
_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\s?([kK]))?\b")
_CLAUSE_END = re.compile(r"[.;:!?\n]|,\s")


_NOT_PRICE_CONTEXT = re.compile(r"\b(?:arv|after[- ]repair|rehab|repairs?|rent|rents|rented|comps?|sold|value|taxes|fmr|hud|per month|/mo|a month|ask(?:ing)?|list(?:ed)?)\b", re.I)


def canonical_buyer_price(deal: dict) -> int:
    """The deal's one buyer price: a locked canonical spec (or the dispo ladder's step on it), else the ladder's step, else the stored
    buyer price. 0 = none on record (the text is left as written)."""
    deal = deal if isinstance(deal, dict) else {}
    if pin := deal_ledger.pinned_buyer_price(deal):
        return pin                                                     # v8.2: the operator's exact pin
    try:
        canon = deal_ledger.apply_canonical_deal_facts(dict(deal))
        for value in (canon.get("buyer_price") if canon is not deal and deal_ledger.canonical_lock_spec(deal.get("street"), deal.get("state")) else None,
                      (deal.get("dispo_ladder") or {}).get("price"), deal.get("buyer_price"),
                      (deal.get("underwriting") or {}).get("buyer_price")):
            if value not in (None, "") and float(value) > 0:
                return int(float(value))
    except (TypeError, ValueError):
        return 0
    return 0


def canonical_price_text(body: str, deal: dict) -> str:
    price = canonical_buyer_price(deal)
    if price <= 0:
        return body
    text = body or ""

    def fix(m):
        value = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
        before = _CLAUSE_END.split(text[:m.start()])[-1][-30:]
        after = _CLAUSE_END.split(text[m.end():])[0][:20]
        context = before + " " + after
        if _NOT_PRICE_CONTEXT.search(context):
            return m.group(0)                                          # an ARV / rehab / rent / comp figure is not the price
        if 0.5 * price <= value <= 1.3 * price and abs(value - price) > 500:
            return f"${price:,}"
        return m.group(0)
    return _MONEY.sub(fix, text)


def copy_for(row, now, *, book=None, deals=None):
    _ctx = getattr(_DESK_SCAN_CTX, "opts", None) or {}
    phone = deal_ledger.digits(row.get("phone") or row.get("phone10"))
    if not phone or sourcing.sms_toll_free(phone) or row.get("pool"):
        return None
    book = book or _ctx.get("book") or ledger()
    if book.is_suppressed(phone):
        return None
    contact = book.get_contact(phone)
    if not direct_b2b() and (not contact or not contact.sms_permitted or not contact.consent_source):
        return None
    tz_hint = {"timezone": (contact.timezone if contact else "") or row.get("timezone") or "", "state": row.get("state") or "", "city": row.get("city") or "", "zip": row.get("zip") or ""}
    if not outreach_policy.open_now(tz_hint, now):
        return None
    data = deals if deals is not None else (_ctx.get("deals") if _ctx.get("deals") is not None else deal_ledger.doc()["deals"])
    d = data.get(row.get("deal_id"))
    body = outreach_policy.clean(row.get("text") or row.get("sms") or row.get("body"))
    if not body or outreach_policy.copy_error(body):
        return None
    from engine.deal_controls import MARKETING, stopped, text_hold
    if text_hold(body) or (row.get("deal_id") and not d):
        return None
    if d:
        a = d.get("actions",{}).get(row_id(row),{})
        if stopped(d):
            return None
        if a.get("kind") in MARKETING:
            from engine.deal_underwriting import is_viable_for_buyer_blast
            if not is_viable_for_buyer_blast(d, now=now)[0]:
                return None
        if d.get("stage") in ("DEAD","ASSIGNED_CLOSED") or a.get("status") not in ("pending","reserved","routed_sms"):
            return None
        if phone != deal_ledger.digits(d.get("agent_phone")):
            b = d.get("buyers",{}).get(phone,{})
            fits = deal_ledger.fits_buyer_hunt if str(row_id(row)).startswith("contract-") else deal_ledger.fits_buyer   # v7.5
            if b.get("withdrawn") or a.get("kind") == "pitch" and not fits(d, b):
                return None
            if a.get("kind") == "address_and_window":
                body = outreach_policy.buyer_release(d, booking="I will confirm your proposed time" in body)
            if CANONICAL_PITCH_PRICE and a.get("kind") in ("pitch", "metro_pitch", "price_update"):
                body = canonical_price_text(body, d)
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


SPAM_HOLD = True                     # v8.2.2: 2+ spam strikes within 24 h hold the number's cold lanes for 24 h after the last one
SPAM_HOLD_STRIKES = 2
SPAM_HOLD_WINDOW = timedelta(hours=24)


def spam_hold(con, sender, now):
    """v8.2.2 (Dec 17, 1:17 PM: the 4th 40002 of the day went out 25 s after a restart because the brake's 30-minute clock had
    lapsed): a number with SPAM_HOLD_STRIKES spam / policy rejections within 24 h of each other sends no cold, follow-up or program
    text until 24 h after the last of them, whatever carrier_brake's window says. Read from the ledger, so a restart can't clear it."""
    if not SPAM_HOLD:
        return False
    rows = [r[0] for r in con.execute("SELECT at FROM desk_sms_spam WHERE from_number=? AND at>? ORDER BY at DESC", (
        deal_ledger.digits(sender) or sender, now.timestamp() - 2 * SPAM_HOLD_WINDOW.total_seconds()))]
    if not rows or rows[0] <= now.timestamp() - SPAM_HOLD_WINDOW.total_seconds():
        return False
    return sum(at > rows[0] - SPAM_HOLD_WINDOW.total_seconds() for at in rows) >= SPAM_HOLD_STRIKES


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


# v6.5 Part A: the number pool. Sticky sender (one of our numbers per contact, for good), local presence on first texts, a per-number
# warm-up ramp on the cold lanes and a pool-wide cap on one cold body (no snowshoeing). The brand / T-Mobile daily cap stays the pool's
# one shared limit (campaign_limits): adding numbers never raises it.
STICKY = True                                  # module switches: a test may pin one off with monkeypatch
RAMP = True
SAME_BODY_GUARD = True
NUMBERS_CONFIG = Path(__file__).resolve().parents[1] / "config" / "sms_numbers.yaml"
LIVE_STATUSES_SQL = "status NOT IN ('rejected','retryable','failed')"
_GREETING = re.compile(r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening))\b[^,!.:\n\-]{0,40}[,!.:\-]+\s*", re.I)


def ramp_caps():
    """SMS_NUMBER_RAMP (default 25,50,75,100): a number's cold-lane segment cap on its 1st / 2nd / 3rd / 4th+ sending day."""
    raw = os.getenv("SMS_NUMBER_RAMP") or "25,50,75,100"
    try:
        caps = [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        caps = []
    return caps if caps and all(c > 0 for c in caps) else [25, 50, 75, 100]


def same_body_limit():
    try:
        return max(1, int(os.getenv("SMS_SAME_BODY_PER_DAY") or 40))
    except ValueError:
        return 40


def area_code(number):
    d = deal_ledger.digits(number)
    return d[2:5] if d else ""


def last4(number):
    return "..." + (re.sub(r"\D", "", str(number or ""))[-4:] or "????")


def market_key(city="", state=""):
    city = re.sub(r"[^a-z0-9]+", "_", str(city or "").strip().lower()).strip("_")
    state = str(state or "").strip().lower()
    return f"{city}_{state}" if city and state else ""


def market_codes(market=None):
    """Area codes configured for a deal's market. `market` is a key ("columbus_oh"), a "City, ST" string or a dict with city / state
    (or market) fields."""
    if not market:
        return set()
    if isinstance(market, dict):
        keys = [market_key(market.get("city"), market.get("state"))]
        if "," in str(market.get("market") or ""):
            c, _, st = str(market["market"]).rpartition(",")
            keys.append(market_key(c, st))
    elif "," in str(market):
        c, _, st = str(market).rpartition(",")
        keys = [market_key(c, st)]
    else:
        keys = [str(market).strip().lower()]
    try:
        import yaml
        conf = yaml.safe_load(NUMBERS_CONFIG.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, ImportError):
        return set()
    table = {str(k).lower(): {str(c) for c in (v or [])} for k, v in (conf.get("markets") or {}).items()}
    return set().union(*(table.get(k, set()) for k in keys if k))


def sending_day(con, number, day):
    """1 on a number's first sending day, 2 on its second ... counted from its first send (desk_sms in the SMS DB)."""
    before = con.execute(f"SELECT COUNT(DISTINCT day) FROM desk_sms WHERE from_number=? AND day<? AND {LIVE_STATUSES_SQL}",
                         (number, day)).fetchone()[0]
    return int(before or 0) + 1


def _exempt_keys():
    """Established numbers that skip the warm-up ramp: config/sms_numbers.yaml `ramp_exempt` (area code + last 4, "AAA*LLLL", so no full
    number sits in a tracked file) plus env SMS_RAMP_EXEMPT (comma list of full numbers or "AAA*LLLL")."""
    entries = [x for x in (os.getenv("SMS_RAMP_EXEMPT") or "").split(",") if x.strip()]
    try:
        import yaml
        conf = yaml.safe_load(NUMBERS_CONFIG.read_text(encoding="utf-8")) or {}
        entries += [str(x) for x in (conf.get("ramp_exempt") or [])]
    except (OSError, ValueError, ImportError):
        pass
    keys = set()
    for entry in entries:
        if "*" in entry:
            code, _, tail = entry.partition("*")
            code, tail = re.sub(r"\D", "", code), re.sub(r"\D", "", tail)
            if len(code) == 3 and len(tail) == 4:
                keys.add(code + tail)
        elif d := deal_ledger.digits(entry):
            keys.add(d[2:5] + d[-4:])
    return keys


def ramp_exempt(number):
    """An established number: no 25 / 50 / 75 / 100 warm-up. The brand / T-Mobile pool cap, the per-number cap, the carrier brake, the
    same-body cap and the sticky sender still apply to it."""
    d = deal_ledger.digits(number)
    return bool(d) and d[2:5] + d[-4:] in _exempt_keys()


def ramp_cap(con, number, day):
    caps = ramp_caps()
    return caps[min(sending_day(con, number, day), len(caps)) - 1]


def cold_used(con, number, day):
    """Segments this number sent today outside the reply lane (the lanes the ramp caps)."""
    return int(con.execute(
        "SELECT COALESCE(SUM(d.parts),0) FROM desk_sms d LEFT JOIN desk_sms_attempt a USING(id) "
        f"WHERE d.from_number=? AND d.day=? AND COALESCE(a.lane,'cold')<>'reply' AND d.{LIVE_STATUSES_SQL}", (number, day)).fetchone()[0])


def body_fingerprint(text):
    """The cold body with its greeting removed, whitespace and case folded (the same pitch to many people hashes the same)."""
    rest = _GREETING.sub("", str(text or ""), count=1)
    return hashlib.sha256(re.sub(r"\s+", " ", rest).strip().lower().encode()).hexdigest()[:32]


def same_body_count(con, fingerprint, day, phone=""):
    return int(con.execute(
        "SELECT COUNT(DISTINCT b.phone) FROM desk_sms_body b JOIN desk_sms d USING(id) "
        f"WHERE b.day=? AND b.fingerprint=? AND b.phone<>? AND d.{LIVE_STATUSES_SQL}", (day, fingerprint, phone)).fetchone()[0])


def sticky_sender(con, phone):
    """v6.5: the pool number this contact already texts with ("" = none): the latest of the number they texted (inbound.to_phone),
    the gateway's live outbound rows and our own live reservations (desk_sms). Once set, every later text uses it."""
    from engine import sms_gateway
    best = (0.0, "")
    try:
        row = con.execute(f"SELECT from_number n, at t FROM desk_sms WHERE phone=? AND {LIVE_STATUSES_SQL} ORDER BY at DESC LIMIT 1",
                          (phone,)).fetchone()
        if row and row["n"]:
            best = (float(row["t"] or 0), row["n"])
    except Exception:                                                # noqa: BLE001
        pass
    for sql, args in (("SELECT to_phone n, received_at t FROM inbound WHERE from_phone=? ORDER BY received_at DESC LIMIT 1", (phone,)),
                      ("SELECT from_phone n, created_at t FROM outbound WHERE to_phone=? AND status NOT IN ('failed','cancelled','rejected') "
                       "ORDER BY created_at DESC LIMIT 1", (phone,))):
        try:
            row = con.execute(sql, args).fetchone()
        except Exception:                                            # noqa: BLE001 - the gateway tables may not exist yet
            continue
        if row and row["n"] and sms_gateway._ts(row["t"]) >= best[0]:
            best = (sms_gateway._ts(row["t"]), row["n"])
    return best[1]


def sticky_alert(phone, number, why):
    """One [SMS-STUCK] per contact and retired number: the text is held, never moved to another number."""
    body = (f"A text to the contact ending {last4(phone)} is held: their number with us ({last4(number)}) is {why}. A contact never gets "
            "texts from two of our numbers, so nothing goes until that number is back on the campaign and healthy, or you answer them "
            "yourself.\nCheck: python -m engine.sms_transport --pool-status")
    try:
        return bool(desk_alerts.emit("SMS-STUCK", f"sender retired {last4(number)} contact {last4(phone)}", body))
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("sticky sender alert failed", exc_info=True)
        return False


def undocumented_backoff(con, phone, now):
    """The undocumented Telnyx codes this number drew in the last UNDOCUMENTED_BACKOFF (empty = none)."""
    since = (now - UNDOCUMENTED_BACKOFF).timestamp()
    rows = con.execute("SELECT a.errors FROM desk_sms d JOIN desk_sms_attempt a ON a.id=d.id WHERE d.phone=? AND d.at>=? AND a.errors!=''",
                       (phone, since)).fetchall()
    return sorted({c for r in rows for c in str(r[0]).split(",")} & UNDOCUMENTED)


def reserve_number(gate, key, phone, text, now, *, lane="cold", parent=None, sender=None,
                   state_dir=None, spacing=0, track_contact=False, market=None, why=None):
    """Claim a pool number for one text (None = not now). `why`, a list, gets the hold reason: "sticky_retired", "sticky_busy",
    "same_body", "ramp" or "busy"."""
    why = why if why is not None else []
    numbers = pool_numbers(gate)
    cap, mps = campaign_limits(gate)
    per_number = int(os.getenv("SMS_SENDER_DAILY_CAP", "1000"))
    if not (numbers and cap > 0 and mps > 0) or sender is not None and sender not in numbers:
        why.append("busy")
        return None
    parts = sms_copy.segments(text)
    stamp = now.timestamp()
    day = now.astimezone(ET).date().isoformat()
    stuck = None
    picked = None
    with db(state_dir) as con:
        con.execute("BEGIN IMMEDIATE")
        picked, stuck = _reserve(con, numbers, cap, mps, per_number, key, phone, text, parts, stamp, day, now, lane, parent,
                                 sender, spacing, track_contact, market, why)
    if stuck:
        sticky_alert(phone, *stuck)
    return picked


REPLIES_FIRST = True        # v6.8: a cold / program text waits while an inbound text is being answered (the throughput slot is the reply's)
REPLY_SLOT_WAIT_SECONDS = 300  # v6.8: at the campaign's 0.05 msg/s one 2-part text holds the slot 40 s; several replies queue behind each other
REPLY_WAIT_MINUTES = 30     # an inbound left in pending / processing longer than this (a crashed handoff) no longer holds cold texts
BUYER_SMS_PRIORITY_V78 = True   # v7.8: allocate up to 150/day SMS segments to clear UC / BUYER_HUNT buyer shortlists ahead of cold seller SMS
BUYER_SMS_DAILY_CAP = 150


def _reply_waiting(con, now, phone=""):
    """An inbound text from SOMEONE ELSE is waiting for its answer (a text to the person who wrote is that answer)."""
    cutoff = (now - timedelta(minutes=REPLY_WAIT_MINUTES)).astimezone(timezone.utc).isoformat()
    try:
        return con.execute("SELECT 1 FROM inbound WHERE handoff_status IN ('pending','processing') AND received_at>=? "
                           "AND from_phone<>? LIMIT 1", (cutoff, phone or "")).fetchone() is not None
    except sqlite3.OperationalError:                                   # no inbound table (a bare test ledger)
        return False


def _reserve(con, numbers, cap, mps, per_number, key, phone, text, parts, stamp, day, now, lane, parent, sender, spacing,
             track_contact, market, why):
    if con.execute("SELECT 1 FROM desk_sms WHERE id=?", (key,)).fetchone():
        why.append("busy")
        return None, None
    if lane != "reply" and undocumented_backoff(con, phone, now):
        why.append("undocumented")                            # v6.2 step 6: no cold / program text for 7 days after an undocumented code
        return None, None
    # A follow-up claims its parent once. Any inbound, even an unclassified reply, cancels it.
    if parent:
        if con.execute("SELECT 1 FROM desk_sms_attempt WHERE parent=?", (parent,)).fetchone():
            why.append("busy")
            return None, None
        first = con.execute("SELECT at,status FROM desk_sms WHERE id=? AND phone=?", (parent, phone)).fetchone()
        if (not first or first["status"] not in ("sent", "delivered", "accepted", "queued", "sending")
                or not COOLDOWN.total_seconds() <= stamp - first["at"] < 72 * 3600):
            why.append("busy")
            return None, None
        at = datetime.fromtimestamp(first["at"], timezone.utc).isoformat()
        if con.execute("SELECT 1 FROM inbound WHERE from_phone=? AND received_at>=?", (phone, at)).fetchone():
            why.append("busy")
            return None, None
    if track_contact and con.execute("SELECT 1 FROM desk_sms WHERE phone=? AND at>?", (
            phone, stamp - COOLDOWN.total_seconds())).fetchone():
        why.append("busy")
        return None, None
    if lane != "reply" and not str(key).startswith(("op-", "correction-")) and REPLIES_FIRST and _reply_waiting(con, now, phone):   # an operator text is an answer too
        why.append("reply_first")                             # v6.8 (Dec 10: 6 replies starved, "reply budget slot temporarily busy")
        return None, None
    last = con.execute("SELECT at,parts FROM desk_sms ORDER BY at DESC LIMIT 1").fetchone()
    if last and last["at"] + last["parts"] / mps + spacing > stamp:
        why.append("busy")
        return None, None
    if COLD_PACING and lane in ("cold", "followup") and not str(key).startswith(("op-", "correction-")):
        gap = COLD_SMS_GAP_SECONDS * (2 if any(spam_strikes(con, n, now) for n in numbers) else 1)
        prev = con.execute("SELECT MAX(d.at) FROM desk_sms d JOIN desk_sms_attempt a ON a.id=d.id WHERE a.lane IN ('cold','followup') "
                           "AND d.id NOT LIKE 'op-%' AND d.id NOT LIKE 'correction-%'").fetchone()[0]
        if prev and prev + gap > stamp:
            why.append("cold_pace")                           # v8.2.2: ~30 cold texts an hour at most, half that after a 40002
            return None, None
    sticky = sticky_sender(con, phone) if STICKY else ""
    if sticky:
        if sender is not None and sender != sticky:
            why.append("sticky_mismatch")                     # never a second number, whatever the caller asked for
            return None, None
        if sticky not in numbers:
            why.append("sticky_retired")
            return None, (sticky, "no longer on the campaign (removed or unassigned)")
        if lane != "reply" and carrier_brake(con, sticky, now)["throttled"]:
            why.append("sticky_retired")
            return None, (sticky, "braked by carrier rejections")
        if lane != "reply" and spam_hold(con, sticky, now):
            why.append("spam_hold")                           # held, not retired: it comes back 24 h after the last strike
            return None, None
    slowed = {n for n in numbers if spam_strikes(con, n, now)}           # v6.1 item 3: half pace after a spam-filter rejection
    if slowed and lane != "reply":
        mine = {n: con.execute("SELECT MAX(at) FROM desk_sms WHERE from_number=?", (n,)).fetchone()[0] for n in slowed}
        numbers = [n for n in numbers if n not in slowed or not mine[n] or mine[n] + 2 * 2 / mps <= stamp]
        if not numbers or sticky and sticky not in numbers:
            why.append("sticky_busy" if sticky else "busy")
            return None, None
    usage = {r["from_number"]: r["n"] for r in con.execute(
        "SELECT from_number,SUM(parts) n FROM desk_sms WHERE day=? AND " + LIVE_STATUSES_SQL + " GROUP BY from_number", (day,))}
    fingerprint = body_fingerprint(text) if lane != "reply" else ""
    if lane != "reply":
        if sum(usage.values()) + parts > cap:                     # the brand / T-Mobile cap: one limit for the whole pool
            why.append("busy")
            return None, None
        if SAME_BODY_GUARD and same_body_count(con, fingerprint, day, phone) >= same_body_limit():
            why.append("same_body")                               # T-Mobile "program evasion": one cold body, pool-wide
            return None, None
        healthy, ramped, held = [], False, False
        for number in ([sticky] if sticky else numbers):
            if usage.get(number, 0) + parts > per_number:
                continue
            if RAMP and not ramp_exempt(number) and cold_used(con, number, day) + parts > ramp_cap(con, number, day):
                ramped = True
                continue
            if carrier_brake(con, number, now)["throttled"]:
                continue
            if spam_hold(con, number, now):
                held = True
                continue
            healthy.append(number)
        if not healthy:
            why.append("spam_hold" if held else "ramp" if ramped else "sticky_busy" if sticky else "busy")
            return None, None
        if sticky:
            sender = sticky
        else:
            # A first text: a number local to the deal's market (or to the contact), then the most remaining capacity.
            local = market_codes(market) | {area_code(phone)}
            sender = min(healthy, key=lambda n: (area_code(n) not in local, usage.get(n, 0), n))
    elif sticky:
        sender = sticky
    con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,'reserved','')", (key, phone, sender, day, stamp, parts))
    con.execute("INSERT INTO desk_sms_attempt(id,lane,parent) VALUES (?,?,?)", (key, lane, parent))
    if fingerprint:
        con.execute("INSERT OR REPLACE INTO desk_sms_body VALUES (?,?,?,?)", (key, day, fingerprint, phone))
    return sender, None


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
    if codes & DEAD_NUMBER and not texted_us(gateway, phone):
        gateway.ledger.suppress(phone, reason="carrier: dead number (" + ",".join(sorted(codes & DEAD_NUMBER)) + ")", source="telnyx")
        if VOIP_PERMANENT_V80:
            now_ts = success_time or gateway.clock()
            if "40021" in codes:
                carrier_lookup.record(phone, "voip", now=now_ts, state_dir=gateway.config.state_dir)
            _mark_ledger_voip_skipped(phone, now_ts, reason="telnyx_" + (",".join(sorted(codes & DEAD_NUMBER)) or "dead"))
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


def _program_rows(now, gateway, *, intent_only=False, desk_limit=None):
    if desk_limit is None:
        desk_limit = getattr(_DESK_SCAN_CTX, "desk_limit", None)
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
    if DESK_PITCHES_LIVE:
        prev_ctx = getattr(_DESK_SCAN_CTX, "opts", None)
        _DESK_SCAN_CTX.opts = {
            "book": book, "deals": deals, "suppressed": suppressed,
            "state_dir": gateway.config.state_dir, "desk_limit": desk_limit,
        }
        try:
            fresh.extend(_desk_pitch_rows(now, cooling, attempted, deals))
        finally:
            _DESK_SCAN_CTX.opts = prev_ctx
    if BUYER_SMS_PRIORITY_V78 and fresh:
        def _buyer_row_rank(r):
            row_d = r[0] if isinstance(r, tuple) else r
            did = (row_d.get("deal_id") or row_d.get("deal") or "") if isinstance(row_d, dict) else ""
            d = deals.get(did) or {}
            is_uc = d.get("stage") == "UNDER_CONTRACT" or bool(d.get("contract_executed"))
            is_hunt = d.get("status") == "BUYER_HUNT"
            return (0 if is_uc else 1 if is_hunt else 2, did)
        fresh.sort(key=_buyer_row_rank)
    has_active_buyer_deals = any(
        isinstance(d, dict) and d.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
        and (d.get("stage") == "UNDER_CONTRACT" or bool(d.get("contract_executed")) or d.get("status") == "BUYER_HUNT")
        for d in deals.values()
    )
    seller_sms_held = False
    if BUYER_SMS_PRIORITY_V78 and (fresh or has_active_buyer_deals):
        if COLD_SMS_SPILLOVER_V80 and len(fresh) < SPILLOVER_MIN_BUYER_MOBILE:
            seller_sms_held = False
        else:
            try:
                gate_cap, _ = campaign_limits(desk_state.read(Path(gateway.config.state_dir) / "telnyx_campaign.json", {}))
                day_str = now.astimezone(ET).date().isoformat()
                with db(gateway.config.state_dir) as _con:
                    non_buyer_used = int(_con.execute(
                        "SELECT COALESCE(SUM(d.parts),0) FROM desk_sms d LEFT JOIN desk_sms_attempt a USING(id) "
                        "WHERE d.day=? AND d." + LIVE_STATUSES_SQL + " AND COALESCE(a.lane,'cold')='cold'",
                        (day_str,),
                    ).fetchone()[0])
                seller_cap_left = max(0, gate_cap - BUYER_SMS_DAILY_CAP)
                seller_sms_held = bool(fresh) or non_buyer_used >= seller_cap_left
            except Exception:  # noqa: BLE001
                seller_sms_held = bool(fresh)
    for row in queue:
        phone = row["phone"]
        if seller_sms_held and row.get("kind") not in ("buyer", "partner"):
            continue
        if sourcing.sms_toll_free(phone) or phone in suppressed or (not direct_b2b() and phone not in contacts) or phone in cooling or sourcing._sms_row_stopped(row, emails, phones):
            continue
        if (row.get("state") in sourcing.SMS_BARRED_STATES or deals.get(row.get("deal_id"), {}).get("stage") in INACTIVE_STAGES
                or row.get("kind") == "listing" and not outreach_policy.seller_allowed(row.get("state"), now)):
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


DESK_PITCHES_LIVE = True   # 2026-12-11: a deal's buyer pitch to a phone was marked routed_sms and parked in the SMS queue, but only the
                           # copy-paste mode ever read those rows (pending()); in a2p_live they never went (891 stranded: Hamilton, Woodrow, ...)
DESK_PITCH_KINDS = ("pitch", "metro_pitch", "price_update")
_HUNT_STAGES = ("UNDER_CONTRACT", "ACCEPTED", "BUYER_HUNT")

# v8.1 (2026-12-16): buyer texts go out in strict deal tiers so a contract never waits behind a cold metro pitch:
# 1 = signed / UNDER_CONTRACT, 2 = our number is out or the seller's floor is known (FLOOR_CONFIRMED, walkthrough stages, BUYER_HUNT),
# 3 = BUYER_MATCHED, 4 = everything else. Pacing, caps and every gate are unchanged: this only orders the queue.
SMS_TIERS = True
# v8.1: a buyer text on an Indiana deal was refused by the state gate because the copy lacked IC 32-21-16.5-4's sentence and legal name
# (Dec 16: all 19 of an Indiana deal's texts). The scan now puts the two statutory lines first and runs the gate again; nothing else changes.
STATE_DISCLOSURE_TEXTS = True
_TIER2_STAGES = ("FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "WALKTHROUGH_BOOKED", "ACCEPTED")


def sms_tier(deal: dict) -> int:
    from engine import contract_blast, deal_ledger
    deal = deal if isinstance(deal, dict) else {}
    stage = str(deal.get("stage") or "")
    if stage == "UNDER_CONTRACT" or contract_blast.contract_deal(deal) or deal.get("contract_executed"):
        return 1
    try:
        offer_out = bool(deal_ledger.offers_made(deal))
    except Exception:                                               # noqa: BLE001 - can't tell = no offer
        offer_out = False
    if stage in _TIER2_STAGES or deal.get("status") == "BUYER_HUNT" or offer_out:
        return 2
    if stage == "BUYER_MATCHED":
        return 3
    return 4


def _desk_pitch_rows(now, cooling, attempted, deals):
    """Deal buyer pitches queued by desk_dispatch (no "pool"), each through copy_for's gates (stop list, consent, hours, dead deal, the
    buyer's fit, the anti-circumvention guard), deals under contract first. -> fresh entries (row, key, body, zone, None)."""
    try:
        rows = [r for r in sourcing.sms_queue_rows(pending_only=False) if not r.get("pool") and r.get("kind") in DESK_PITCH_KINDS
                and r.get("status") not in ("sent", "unknown", "delivered", "rejected")]
    except Exception:                                                # noqa: BLE001
        return []
    closed = _closed_thread_streets()
    if closed is None:
        return []
    statuses = (_thread_statuses() or {}) if closed else {}
    from engine import contract_blast
    def live(r):
        d = deals.get(r.get("deal_id")) or {}
        street = str(d.get("street") or r.get("street") or "").strip().lower()
        if not d or not street or d.get("no_wholesalers") or d.get("no_assignment"):
            return False
        # v7.5: an "under contract" mark on a deal WE hold the signed contract on is our own contract, not someone else's; dead / sold still stop
        if street in closed and not (statuses.get(street) == "under_contract" and contract_blast.contract_deal(d)):
            return False
        try:
            from engine import buyer_targets
            return bool(buyer_targets.active(d, now))
        except Exception:                                            # noqa: BLE001 - can't tell = not live
            return False
    rows = [r for r in rows if live(r)]
    def rank(r):
        d = deals.get(r.get("deal_id")) or {}
        if SMS_TIERS:                                               # v8.1: strict deal tiers first (contract, offer out, buyer matched, rest)
            return (sms_tier(d), str(d.get("priority", 9)), r.get("added") or "")
        return (not contract_blast.contract_deal(d), d.get("stage") not in _HUNT_STAGES, str(d.get("priority", 9)), r.get("added") or "")
    out = []
    ctx = getattr(_DESK_SCAN_CTX, "opts", None) or {}
    book = ctx.get("book") or ledger()
    suppressed = ctx.get("suppressed") if ctx.get("suppressed") is not None else book.suppressed_phones()
    state_dir = ctx.get("state_dir")
    desk_limit = ctx.get("desk_limit")
    seen_phones: set[str] = set()
    for row in sorted(rows, key=rank):
        key = row_id(row)
        phone = deal_ledger.digits(row.get("phone") or row.get("phone10"))
        if not phone or sourcing.sms_toll_free(phone) or phone in seen_phones or phone in suppressed or key in attempted or phone in cooling:
            continue
        if VOIP_PERMANENT_V80 and _is_cached_non_mobile(phone, now, state_dir):
            continue
        d = deals.get(row.get("deal_id")) or {}
        if not outreach_policy.open_now(
            {"timezone": row.get("timezone") or "", "state": row.get("state") or d.get("state") or "",
             "city": d.get("city") or "", "zip": d.get("zip") or ""},
            now,
        ):
            continue
        try:
            copy = copy_for(row, now)
        except Exception:                                            # noqa: BLE001 - the anti-circumvention guard refuses a leak
            continue
        if not copy:
            continue
        try:                                                         # the send gate's buyer-marketing rule: TX / FL / KS / NC ... never, MI buy-box only
            from engine import send_state_gate as gate
            st, body = d.get("state") or row.get("state"), copy[1]
            why = gate.blocked_reason(st, gate.BUYER_MARKETING, body, zip=str(d.get("zip") or ""), city=str(d.get("city") or ""))
            if why and STATE_DISCLOSURE_TEXTS and (lines := gate.disclosure_lines(st)) and \
                    gate.disclosure_problem(st, gate.BUYER_MARKETING, body) is not None:
                body = " ".join([*lines, body])                      # v8.1: Indiana's statutory lines lead the text instead of refusing it
                why = gate.blocked_reason(st, gate.BUYER_MARKETING, body, zip=str(d.get("zip") or ""), city=str(d.get("city") or ""))
            if why:
                continue
            copy = (copy[0], body, *copy[2:])
        except Exception:                                            # noqa: BLE001 - the gate can't answer: nothing goes
            continue
        zone = outreach_policy.zone_for({"timezone": row.get("timezone"), "state": row.get("state") or d.get("state"),
                                         "city": d.get("city"), "zip": d.get("zip")})
        if zone:
            seen_phones.add(phone)
            out.append(({**row, "phone": phone}, key, copy[1], str(zone), None))
            if desk_limit and len(out) >= desk_limit:
                break
    return out


def _closed_thread_streets():
    """Streets the thread-status ledger marks dead, sold or under contract with someone else (a deal we walked from keeps its ledger stage)."""
    statuses = _thread_statuses()
    return None if statuses is None else set(statuses)


def _thread_statuses():
    """{street: "dead" | "sold" | "under_contract"} from the thread-status ledger; None when it can't be read."""
    try:
        doc = json.loads((Path(__file__).resolve().parents[1] / "data" / "overnight_drops" / "thread_status.json").read_text())
    except Exception:                                                # noqa: BLE001
        return None
    book = doc.get("threads", doc) if isinstance(doc, dict) else {}
    out = {}
    for key, value in book.items():
        if isinstance(value, dict) and value.get("status") in ("dead", "sold", "under_contract"):
            parts = [p for p in str(key).split("|") if p]
            street = (parts[-1] if len(parts) > 1 else str(key)).strip().lower()
            if out.get(street) not in ("dead", "sold"):              # a dead / sold mark wins over an under-contract one
                out[street] = value["status"]
    return out


def dnc_hold(row, now):
    """v5.6 item 24: an automated text to a listing agent's cell needs National DNC data at most 31 days old that clears the number
    (engine/national_dnc). Registered or unscrubbed = no automated text; sms_queue_hand_send moves the row (unscrubbed to the hand-send
    list, registered to stopped)."""
    return bool(national_dnc.SCRUB and _row_is_listing(row) and national_dnc.status(row.get("phone") or row.get("phone10"), now) != "clear")


def _row_is_listing(row):
    return str(row.get("kind") or ("listing" if row.get("street") else "")).strip().lower() == "listing"


HOLD_REASONS = {"sticky_retired", "sticky_busy", "sticky_mismatch", "same_body", "ramp", "undocumented"}


COLD_COPY = True             # v8.2.2: a cold buyer text that carriers would score as spam is rewritten short and plain (engine/sms_cold_copy)
COLD_PACING = True           # v8.2.2: one cold / follow-up program text per COLD_SMS_GAP_SECONDS across the pool (doubled after a spam strike)
COLD_SMS_GAP_SECONDS = int(os.getenv("COLD_SMS_GAP_SECONDS", "120") or 120)


def cold_body(gateway, phone, body, deal, *, name="", followup=False):
    """v8.2.2 (Dec 17: three Telnyx 40002 spam blocks on long priced buyer pitches): the text a cold program row may send. A number that
    texted us gets the body as written; a cold body that is already safe is kept; an unsafe one is rewritten by sms_cold_copy; "" = hold
    (nothing truthful and safe to say)."""
    if not COLD_COPY or texted_us(gateway, phone):
        return body
    from engine import sms_cold_copy
    if not sms_cold_copy.problems(body):
        return body
    return sms_cold_copy.cold_sms(deal or {}, sms_cold_copy.first_name(body, name), phone, offset=3 if followup else 0)


def _deal_for(row):
    try:
        d = (deal_ledger.doc().get("deals") or {}).get(row.get("deal_id")) if row.get("deal_id") else None
    except Exception:                                                # noqa: BLE001
        d = None
    if isinstance(d, dict):
        return d
    market = row.get("market")
    if isinstance(market, dict):
        return market
    return {"state": row.get("state") or "", "city": row.get("city") or (market if isinstance(market, str) else "")}


def send_program_text(gateway, phone, body, key, now, zone, *, kind="buyer", market=None):
    """v5.7: one program text we start (a walk request to a buyer with no live thread), under the same consent as the cold program
    (SMS_DIRECT_B2B or a documented consent), the campaign's number reservation, quiet hours, brakes and the stop list.
    -> (status, from_number)."""
    if sourcing.sms_toll_free(phone) or gateway.ledger.is_suppressed(phone):
        return "skipped", ""
    if landline_first_text(gateway, phone, now):
        return "landline", ""
    if kind != "listing":                                            # v8.2.2: short, plain cold copy (40002)
        body = cold_body(gateway, phone, body, market if isinstance(market, dict) else {"city": market or ""})
        if not body:
            return "deferred", ""
    from engine import number_screen                                # v8.1.1: the digits + line type before any reservation
    if number_screen.SCREEN and (why := number_screen.check(gateway, phone, now)):
        return ("landline" if number_screen.permanent(why) else "deferred"), ""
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
                            track_contact=True, market=market)
    if not number:
        return "deferred", ""
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key, now=now,
                                  timezone_name=str(zone), queue_if_unavailable=False, program=True)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        if isinstance(exc, SMSApprovalHeld):                          # v8.2.14: a draft for the operator, not a refusal
            return "held_approval", number
        return "rejected", number
    complete(gateway, key, phone, result, success_time=gateway.clock())
    return result.status, number


def send_operator_text(gateway, phone, body, key, now, zone):
    """v6.0 item 15: one operator correction (scripts/sms_send.py) through the program's own gates: consent (a recorded opt-in or
    SMS_DIRECT_B2B), the stop list, the campaign number reservation (brand cap, 0.25/s throttle, carrier brake), quiet hours and the
    duplicate guard. Unlike a program text it may go inside the 48-hour cooldown (it answers a live thread). -> (status, from_number)."""
    from engine import number_screen                                # v8.1.1: digits that can never take a text are marked e-mail-only
    if number_screen.SCREEN and number_screen.structural_problem(phone):
        return "email_only:" + number_screen.check(gateway, phone, now), ""
    if sourcing.sms_toll_free(phone) or gateway.ledger.is_suppressed(phone):
        return "suppressed", ""
    contact = gateway.ledger.get_contact(phone)
    if not contact or not contact.sms_permitted or not contact.consent_source:
        if not direct_b2b():
            return "no_consent", ""
        contact = SMSContact(phone=phone, timezone=str(zone), sms_permitted=True, consent_source="b2b_operator", business_line=True)
    if gateway.ledger.outbound_status(key):                          # the same text to the same number already went
        return "duplicate", ""
    # v8.1.1: 52 of Dec 16's 54 40021s were operator texts, never screened
    if number_screen.SCREEN and (why := number_screen.check(gateway, phone, now, reply=texted_us(gateway, phone))):
        return ("email_only:" if number_screen.permanent(why) else "held:") + why, ""
    gate = desk_state.read(Path(gateway.config.state_dir) / "telnyx_campaign.json", {})
    number = reserve_number(gate, key, phone, body, now, lane="cold", state_dir=gateway.config.state_dir)
    if not number:
        return "deferred", ""
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key, now=now,
                                  timezone_name=str(zone), queue_if_unavailable=False, program=True)
    except SMSError as exc:
        if isinstance(exc, SMSApprovalHeld):                         # v8.2.14: held for the operator; the draft carries the text
            complete(gateway, key, phone, error=exc, success_time=gateway.clock())
            return "held_approval", number
        if RELEASE_LOCAL_REFUSALS and not isinstance(exc, ProviderError):     # v6.8: refused here, never sent: free the phone+body key
            release(key, gateway.config.state_dir)
        else:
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
    if row["kind"] != "listing":                                     # v8.2.2: short, plain cold copy (40002)
        body = cold_body(gateway, phone, body, _deal_for(row), name=row.get("name") or "", followup=bool(parent))
        if not body:
            return "held"
    if not parent and landline_first_text(gateway, phone, now):
        return "skipped"
    from engine import number_screen                                # v8.1.1: every program text, follow-ups included
    if number_screen.SCREEN and (why := number_screen.check(gateway, phone, now, reply=bool(parent) and texted_us(gateway, phone))):
        return "skipped" if number_screen.permanent(why) else "deferred"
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
    why = []
    number = reserve_number(gate, key, phone, with_notice, now, lane="followup" if parent else "cold",
                            parent=parent, state_dir=gateway.config.state_dir, spacing=rng.uniform(.1, .8),
                            track_contact=True, market=row, why=why)
    if not number:
        # v6.5: a held contact (retired sticky number, its own cap, a pool-wide body cap) never stops the rest of the batch
        return "held" if set(why) & HOLD_REASONS else "deferred"
    if not parent and row["kind"] == "listing":
        fields = {k: row[k] for k in ("city", "market", "zip", "agent_name", "listing_id", "url", "description",
                                      "ask", "dom", "beds", "sqft", "rehab", "facts", "underwriting",
                                      "assignment_target") if row.get(k) is not None}
        deal_id = deal_ledger.upsert(row["street"], row["state"], now, agent_phone=phone,
                                     agent_email=row.get("email") or "", **fields)
        bind(phone, deal_id, "seller", row.get("email") or phone)
    try:
        result = gateway.send_sms(contact=contact, body=body, from_number=number, idempotency_key=key,
                                  now=now, timezone_name=zone, queue_if_unavailable=False, program=True,
                                  deal=_deal_for(row))
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        if isinstance(exc, SMSApprovalHeld):                         # v8.2.14: held for the operator, never re-dispatched
            if not parent:
                mark(key, "held_approval", now)
            return "held_approval"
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
    attempts = min(limit, budget)
    prev_limit = getattr(_DESK_SCAN_CTX, "desk_limit", None)
    _DESK_SCAN_CTX.desk_limit = max(10, attempts * 3)
    try:
        fresh, bumps = _program_rows(now, gateway)
    finally:
        _DESK_SCAN_CTX.desk_limit = prev_limit
    suppressed_set = gateway.ledger.suppressed_phones()
    if VOIP_PERMANENT_V80:
        fresh = [
            entry for entry in fresh
            if (p := deal_ledger.digits(entry[0].get("phone") or entry[0].get("phone10")))
            and p not in suppressed_set
            and not _is_cached_non_mobile(p, now, gateway.config.state_dir)
        ]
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


def send_reply(gateway, message, body, *, key, sleep=time.sleep, deal=None):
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
    from engine import number_screen                                # v8.1.1: a non-mobile texter is answered by e-mail, never a 40021
    if number_screen.SCREEN and number_screen.check(gateway, phone, gateway.clock(), reply=True):
        return "email_only", None
    # A short wait for the campaign token is independent of the cold sender's quiet hours and counters.
    deadline = time.monotonic() + REPLY_SLOT_WAIT_SECONDS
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
            if RELEASE_LOCAL_REFUSALS and reservation and reservation["status"] in ("sent", "delivered", "accepted", "queued", "sending"):
                # v6.8: this answer already went (an old inbound re-opened by a redraft): done, never a 5-minute wait that
                # holds the serial retry worker and every reply behind it.
                return reservation["status"], None
            if (reservation and reservation["status"] in ("reserved", *(RELEASABLE if RELEASE_LOCAL_REFUSALS else ()))
                    and not gateway.ledger.outbound_status(key)):
                # v6.8: a reply key a local gate refused earlier (status rejected / failed, nothing at the provider) is freed too;
                # it held every retry of that inbound for the whole slot wait ("reply budget slot temporarily busy").
                # Recover a crash between the campaign reservation and the gateway reservation.
                # 2026-12-12: the DELETE kept "AND status='reserved'", so a 'rejected' / 'failed' row was never freed and every retry of
                # that reply waited out the slot and failed ("reply budget slot temporarily busy") for good (two buyers).
                con.execute("DELETE FROM desk_sms WHERE id=? AND status=?", (key, reservation["status"]))
                con.execute("DELETE FROM desk_sms_attempt WHERE id=?", (key,))
        if time.monotonic() >= deadline:
            raise RuntimeError("SMS reply budget slot temporarily busy")
        sleep(.3)
    try:
        result = gateway.send_sms(to=phone, body=body, from_number=number, idempotency_key=key,
                                  now=now, reply_to=message, queue_if_unavailable=False, deal=deal)
    except SMSError as exc:
        complete(gateway, key, phone, error=exc, success_time=gateway.clock())
        if isinstance(exc, ProviderError) and set(exc.codes) & LANDLINE:
            return "suppressed", None
        if isinstance(exc, SMSApprovalHeld):                         # v8.2.14: the reply waits as a draft for the operator
            return "held_approval", exc.draft_id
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


def configured_numbers():
    configured = os.getenv("TELNYX_FROM_NUMBERS") or os.getenv("SMS_FROM_NUMBER", "")
    return sorted({deal_ledger.digits(n) for n in configured.split(",")} - {""})


def pool_status(now, *, state_dir=None, gate=None):
    """v6.5: every configured or assigned number (last 4 digits only) with its area code, campaign assignment, sending day, today's
    cold-lane segments against its ramp cap, brake state and spam strikes in 24 h, plus the pool's total against the brand cap."""
    gate = gate if gate is not None else desk_state.read(Path(state_dir or root()) / "telnyx_campaign.json", {})
    assigned = {deal_ledger.digits(n) for n in gate.get("assigned_numbers", ())} - {""}
    live = set(pool_numbers(gate))
    cap, _ = campaign_limits(gate)
    per_number = int(os.getenv("SMS_SENDER_DAILY_CAP", "1000"))
    day = now.astimezone(ET).date().isoformat()
    rows = []
    with db(state_dir) as con:
        total = int(con.execute("SELECT COALESCE(SUM(parts),0) FROM desk_sms WHERE day=? AND " + LIVE_STATUSES_SQL, (day,)).fetchone()[0])
        for number in sorted(set(configured_numbers()) | assigned):
            brake = carrier_brake(con, number, now)
            rows.append({
                "number": last4(number), "area_code": area_code(number), "assigned": number in assigned,
                "configured": number in configured_numbers(), "in_pool": number in live,
                "sending_day": sending_day(con, number, day), "used_today": cold_used(con, number, day),
                "cap": min(per_number, ramp_cap(con, number, day)) if RAMP and not ramp_exempt(number) else per_number,
                "ramp_exempt": ramp_exempt(number),
                "brake": "throttled" if brake["throttled"] else "cold held (2+ spam strikes in 24 h)" if spam_hold(con, number, now)
                else f"ok ({brake['strikes']} strikes in last {brake['attempts']})",
                "spam_strikes_24h": spam_strikes(con, number, now, window=timedelta(hours=24)),
            })
    return {"numbers": rows, "pool_used_today": total, "brand_cap": cap, "day": day}


def pool_lines(now, *, state_dir=None):
    st = pool_status(now, state_dir=state_dir)
    out = [f"TEXT NUMBERS: pool {st['pool_used_today']} / {st['brand_cap']} segments today (brand cap, shared by every number)"]
    for r in st["numbers"]:
        out.append(f"  {r['number']} ({r['area_code']}) assigned {'yes' if r['assigned'] else 'NO'}"
                   f"{'' if r['configured'] else ' (not configured)'} | day {r['sending_day']} | {r['used_today']} / {r['cap']} cold"
                   f"{' (established: no ramp, brand cap)' if r.get('ramp_exempt') else ''}"
                   f" | brake {r['brake']} | spam strikes 24 h {r['spam_strikes_24h']}")
    if not st["numbers"]:
        out.append("  no number configured (TELNYX_FROM_NUMBERS / SMS_FROM_NUMBER)")
    return out


# -- v6.8: integrity check and repair of the SMS ledger ---------------------------------------------------------------------------------
SERVICE = "autonomous-sms"
STOP_TABLES = ("dnc",)                 # stop / suppression rows: a repair that would lose one is refused


def db_path(path=None) -> Path:
    return Path(path) if path else root() / "sms_compliance.db"


def quick_check(path) -> list[str]:
    """PRAGMA quick_check on a read-only connection: ["ok"] for a sound file, else SQLite's own findings (or the open error)."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=30)
        try:
            return [str(r[0]) for r in con.execute("PRAGMA quick_check")]
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        return [f"{type(exc).__name__}: {exc}"]


# 2026-12-12: the ledger is also open in the sender, the disposition tick and the capacity loop. A repair that replaces the file under any
# of them leaves that process writing to the old inode / WAL (the Dec 11 3:28 PM "disk I/O error" -> "malformed" pattern), so a repair
# waits for all of them.
LEDGER_SERVICES = (SERVICE, "wholesale-autopilot", "wholesale-disposition", "wholesale-orchestrator")


def open_holders(path) -> list[int]:
    """v7.3: the pids (other than ours) that hold the ledger or its WAL open, read from /proc (Linux). Replacing a SQLite file and deleting its
    -wal / -shm while another process has it open is a documented way to corrupt it (sqlite.org/howtocorrupt.html 2.4); the ledger was
    found malformed twice on Dec 11-12. No /proc = [] (the systemd check still applies)."""
    targets = {str(Path(path).resolve()) + ext for ext in ("", "-wal", "-shm")}
    holders = []
    proc = Path("/proc")
    if not proc.is_dir():
        return holders
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit() or int(pid_dir.name) == os.getpid():
            continue
        try:
            for fd in (pid_dir / "fd").iterdir():
                try:
                    if os.readlink(fd) in targets:
                        holders.append(int(pid_dir.name))
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return sorted(holders)


def service_running() -> bool:
    """True when systemd says any service that opens the SMS ledger is active (no systemctl = False)."""
    import subprocess
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", *LEDGER_SERVICES], timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _salvage_rows(src, table: str):
    """Every readable row of one table: the whole table at once, else rowid ranges (a damaged page loses only its own rows)."""
    import sqlite3
    q = '"' + table.replace('"', '""') + '"'
    try:
        return list(src.execute(f"SELECT * FROM {q}"))
    except sqlite3.DatabaseError:
        pass
    rows = []
    try:
        hi = src.execute(f"SELECT max(rowid) FROM {q}").fetchone()[0] or 0
    except sqlite3.DatabaseError:
        hi = 1_000_000
    step, lo = 200, 0
    while lo <= hi:
        try:
            rows += list(src.execute(f"SELECT * FROM {q} WHERE rowid BETWEEN ? AND ?", (lo, lo + step - 1)))
        except sqlite3.DatabaseError:
            for rid in range(lo, lo + step):
                try:
                    rows += list(src.execute(f"SELECT * FROM {q} WHERE rowid = ?", (rid,)))
                except sqlite3.DatabaseError:
                    continue
        lo += step
    return rows


def _count(con, table: str) -> int:
    import sqlite3
    try:
        return int(con.execute('SELECT count(*) FROM "' + table.replace('"', '""') + '"').fetchone()[0])
    except sqlite3.DatabaseError:
        return -1


def repair(path=None, *, force: bool = False, now: datetime | None = None) -> dict:
    """Rebuild a damaged SMS ledger: copy it aside to <name>.corrupt.<utc>, rebuild with iterdump (else table-by-table salvage), verify
    PRAGMA quick_check and that every readable stop / DNC row survived, then replace atomically (WAL on). Refuses while the service
    runs unless force. -> counts and the copy's path."""
    import contextlib
    import shutil
    import sqlite3
    path = db_path(path)
    now = now or datetime.now(timezone.utc)
    if not path.exists():
        return {"ok": False, "error": f"no database at {path}"}
    if service_running() and not force:
        return {"ok": False, "error": "a service that opens the SMS ledger is running: sudo systemctl stop " + " ".join(LEDGER_SERVICES)
                + " first (or --force)"}
    if holders := open_holders(path):                  # v7.3: never, even with --force: a live writer on the old file corrupts the new one
        return {"ok": False, "error": f"{len(holders)} process(es) still hold the ledger open (pids {holders[:8]}): stop them first "
                "(sudo systemctl stop " + " ".join(LEDGER_SERVICES) + "); nothing replaced"}
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    aside = path.with_name(f"{path.name}.corrupt.{stamp}")
    shutil.copy2(path, aside)
    for ext in ("-wal", "-shm"):
        side = Path(str(path) + ext)
        if side.exists():
            shutil.copy2(side, Path(str(aside) + ext))
    src = sqlite3.connect(f"file:{aside}?mode=ro", uri=True, timeout=30)
    tmp = path.with_name(f"{path.name}.rebuild.{stamp}")
    before: dict = {}
    try:
        try:
            tables = [(n, sql) for n, sql in src.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        except sqlite3.DatabaseError:
            tables = []
        if not tables:                                          # the schema itself is unreadable: never replace with an empty file
            return {"ok": False, "error": "schema unreadable: restore from a backup (nothing replaced)", "corrupt_copy": str(aside)}
        for name, _ in tables:
            before[name] = len(_salvage_rows(src, name)) if name in STOP_TABLES else _count(src, name)
        result: dict = {}
        for method in ("iterdump", "salvage"):
            tmp.unlink(missing_ok=True)
            dst = sqlite3.connect(tmp)
            try:
                if method == "iterdump":
                    try:
                        dst.executescript("\n".join(src.iterdump()))
                    except sqlite3.DatabaseError:
                        continue
                else:
                    for name, sql in tables:
                        if not sql:
                            continue
                        dst.execute(sql)
                        rows = _salvage_rows(src, name)
                        if rows:
                            marks = ",".join("?" * len(rows[0]))
                            dst.executemany('INSERT OR IGNORE INTO "' + name.replace('"', '""') + f'" VALUES ({marks})', rows)
                    try:
                        extra = list(src.execute("SELECT sql FROM sqlite_master WHERE type IN ('index','trigger','view') AND sql IS NOT NULL"))
                    except sqlite3.DatabaseError:
                        extra = []
                    for (sql,) in extra:
                        with contextlib.suppress(sqlite3.DatabaseError):
                            dst.execute(sql)
                    dst.commit()
                dst.execute("PRAGMA journal_mode=WAL")
                dst.commit()
                after = {name: _count(dst, name) for name, _ in tables}
            finally:
                dst.close()
            check = quick_check(tmp)
            lost = [t for t in STOP_TABLES if before.get(t, 0) > 0 and after.get(t, 0) < before.get(t, 0)]
            result = {"method": method, "check": check, "lost": lost, "after": after}
            if check == ["ok"] and not lost:
                break
    finally:
        src.close()
    if not result or result["check"] != ["ok"] or result["lost"]:
        tmp.unlink(missing_ok=True)
        why = ("no rebuild succeeded" if not result else "rebuilt copy failed quick_check" if result["check"] != ["ok"]
               else f"stop rows would be lost: {result['lost']}")
        return {"ok": False, "error": why, "corrupt_copy": str(aside), "method": (result or {}).get("method", "")}
    method, after = result["method"], result["after"]
    os.replace(tmp, path)
    for ext in ("-wal", "-shm"):
        Path(str(path) + ext).unlink(missing_ok=True)
    return {"ok": True, "method": method, "corrupt_copy": str(aside), "tables": after, "stop_rows": {t: after.get(t, 0) for t in STOP_TABLES}}


def main(argv=None):
    import argparse
    import sys
    parser = argparse.ArgumentParser(prog="python -m engine.sms_transport")
    parser.add_argument("--pool-status", action="store_true", help="each pool number (last 4 digits) with its cap, brake and strikes")
    parser.add_argument("--integrity", action="store_true", help="PRAGMA quick_check on the SMS ledger (exit 1 when damaged)")
    parser.add_argument("--repair", action="store_true", help="rebuild a damaged SMS ledger (keeps a .corrupt copy and every stop row)")
    parser.add_argument("--force", action="store_true", help="--repair even while the SMS service runs")
    parser.add_argument("--db", default="", help="the database file (default: the SMS ledger)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    now = datetime.now(timezone.utc)
    if args.integrity:
        result = quick_check(db_path(args.db or None))
        print(json.dumps({"db": str(db_path(args.db or None)), "quick_check": result}) if args.json else "\n".join(result))
        return 0 if result == ["ok"] else 1
    if args.repair:
        out = repair(args.db or None, force=args.force, now=now)
        print(json.dumps(out, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in out.items()))
        return 0 if out.get("ok") else 1
    if args.pool_status or not argv:
        if args.json:
            print(json.dumps(pool_status(now), indent=2))
        else:
            print("\n".join(pool_lines(now)))
        return 0
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
