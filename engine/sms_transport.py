"""Manual and Telnyx transports share identities, explicit consent, opt-outs and reservations."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from engine import deal_ledger, desk_alerts, desk_state, free_lead_sourcing as sourcing, outreach_policy
from engine.sms_gateway import OPT_OUT_TEXT, ComplianceLedger, SMSGateway, SMSGatewayConfig, SMSError, TelnyxProvider

SCHEMA = """CREATE TABLE IF NOT EXISTS phone_entities(phone TEXT,deal TEXT,role TEXT,contact TEXT,
PRIMARY KEY(phone,deal,role));
CREATE TABLE IF NOT EXISTS desk_sms(id TEXT PRIMARY KEY,phone TEXT,from_number TEXT,day TEXT,at REAL,parts INTEGER,status TEXT,provider_id TEXT);
CREATE TABLE IF NOT EXISTS manual_notices(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS desk_incoming(id TEXT PRIMARY KEY,phone TEXT,body TEXT,received TEXT,status TEXT);"""
LANDLINE = {"30006","21614","40013"}
ET = ZoneInfo("America/New_York")


def mode():
    value = os.getenv("SMS_TRANSPORT_MODE","copy_paste_queue")
    if value not in ("copy_paste_queue","a2p_live"):
        raise ValueError("unknown SMS_TRANSPORT_MODE")
    return value


def root():
    from pathlib import Path
    return Path(os.getenv("SMS_STATE_DIR") or desk_state.directory())


def db():
    return desk_state.database("sms_compliance.db",SCHEMA,root=root())


def ledger():
    return ComplianceLedger(root() / "sms_compliance.db")


def bind(phone, deal, role, contact):
    phone = deal_ledger.digits(phone)
    if not phone or not deal:
        return
    with db() as con:
        con.execute("INSERT OR REPLACE INTO phone_entities VALUES (?,?,?,?)",(phone,deal,role,contact))


def ingest(phone, text, event, now):
    phone = deal_ledger.digits(phone)
    if not phone or not event:
        return False
    if re.fullmatch(r"\s*(?:stop|stopall|unsubscribe|cancel|end|quit|revoke|opt out)[.!\s]*",text,re.I):
        ledger().suppress(phone,reason="recipient opt out",source="inbound",now=now)
        from engine.auto_negotiator import _na
        na = _na()
        na.suppress_global(na.load_state(),phones=[phone],reason="sms_opt_out",now=now)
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
    code = {str(e.get("code")) for e in payload.get("errors",[]) if isinstance(e,dict)}
    for dest in payload.get("to") or []:
        phone = deal_ledger.digits(dest.get("phone_number"))
        if phone and code & LANDLINE:
            gateway.ledger.suppress(phone,reason="carrier: invalid or landline",source="telnyx")
        with desk_state.database("sms_compliance.db",SCHEMA,root=gateway.config.state_dir) as con:
            con.execute("UPDATE desk_sms SET status=? WHERE provider_id=? AND phone=?",
                        (dest.get("status") or "unknown",payload.get("id"),phone))
    return True


def enqueue_action(deal, action, now):
    phone = deal_ledger.digits(action["to"])
    if not phone:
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


def row_id(row):
    return row.get("id") or hashlib.sha256((str(row.get("phone10"))+"|"+str(row.get("street"))+"|"+str(row.get("added"))).encode()).hexdigest()[:24]


def copy_for(row,now):
    phone = deal_ledger.digits(row.get("phone") or row.get("phone10"))
    if not phone:
        return None
    book = ledger()
    contact = book.get_contact(phone)
    if not contact or not contact.sms_permitted or not contact.consent_source or book.is_suppressed(phone):
        return None
    if not outreach_policy.open_now({"timezone":contact.timezone},now):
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
    if book.needs_opt_out_notice(phone,now=now,idempotency_key=row_id(row)) and OPT_OUT_TEXT not in body:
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
    if deal_id:
        from engine.desk_dispatch import finish
        finish(deal_id,key,status,provider_id or "manual-"+key,"sms",now)


def reserve_number(gate, key, phone, text, now):
    # Unknown carrier consumes the T-Mobile allowance as well. All approved numbers share the brand quota.
    ns = [deal_ledger.digits(n) for n in os.getenv("TELNYX_FROM_NUMBERS","").split(",")]
    numbers = sorted(set(ns) & set(gate.get("assigned_numbers",[])) - {""})
    cap = min(int(os.getenv("TELNYX_BRAND_DAILY_CAP") or gate.get("daily_cap") or 0),
              int(os.getenv("TELNYX_TMOBILE_DAILY_CAP") or gate.get("tmobile_daily_cap") or 0))
    mps = float(os.getenv("TELNYX_CAMPAIGN_MPS") or gate.get("mps") or 0)
    per_number = int(os.getenv("SMS_SENDER_DAILY_CAP", "500"))
    if not (gate.get("provisioned") and numbers and cap>0 and mps>0):
        return None
    units = len(text.encode("utf-16-le"))//2
    parts = 1 if units<=70 else math.ceil(units/67)
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM desk_sms WHERE id=?",(key,)).fetchone():
            return None
        day = now.astimezone(ET).date().isoformat()
        rows = con.execute("SELECT from_number,SUM(parts) n,MAX(at+parts/?) ready FROM desk_sms WHERE day=? AND status!='rejected' GROUP BY from_number",(mps,day)).fetchall()
        usage = {r["from_number"]:r["n"] for r in rows}
        if sum(usage.values())+parts>cap or any(r["ready"]>now.timestamp() for r in rows):
            return None
        chosen = min(numbers,key=lambda n:(usage.get(n,0),n))
        if usage.get(chosen,0)+parts>per_number:
            return None
        con.execute("INSERT INTO desk_sms VALUES(?,?,?,?,?,?,'reserved','')",(key,phone,chosen,day,now.timestamp(),parts))
        return chosen


def tick(now, *, limit=10):
    rows = pending(now)
    if mode()=="copy_paste_queue":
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
    cfg = replace(SMSGatewayConfig.from_env(),state_dir=root())
    if not cfg.telnyx_api_key or not cfg.telnyx_messaging_profile_id:
        return {"mode":mode(),"held":"Telnyx credentials or profile missing"}
    gw = SMSGateway(cfg,primary=TelnyxProvider(api_key=cfg.telnyx_api_key,messaging_profile_id=cfg.telnyx_messaging_profile_id))
    gate = desk_state.read(root()/"telnyx_campaign.json",{})
    sent = 0
    for row,(phone,text) in rows[:limit]:
        key = row_id(row)
        number = reserve_number(gate,key,phone,text,now)
        if not number:
            continue
        try:
            result = gw.send_sms(to=phone,body=text,from_number=number,idempotency_key=key,now=now,queue_if_unavailable=False)
        except SMSError as exc:
            if getattr(exc,"status_code",0) in (401,402,403):
                desk_alerts.emit("API_OR_AUTH_EXHAUSTED","telnyx","Telnyx rejected the campaign credentials or balance.")
            status = "rejected" if getattr(exc,"accepted",False) is False else "unknown"
            with db() as con:
                if status=="rejected":
                    con.execute("DELETE FROM desk_sms WHERE id=?",(key,))
                else:
                    con.execute("UPDATE desk_sms SET status='unknown' WHERE id=?",(key,))
            continue
        with db() as con:
            con.execute("UPDATE desk_sms SET status=?,provider_id=? WHERE id=?",(result.status,result.message_id or "",key))
        if result.status in ("sent","accepted","duplicate"):
            mark(key,"sent",now,result.message_id or "")
            sent += 1
    return {"mode":mode(),"sent":sent}
