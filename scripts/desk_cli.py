#!/usr/bin/env python3
"""Inspect the live fleet, deal state and manual text queue, and import a deployment seed."""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.config import load_dotenv
from engine import anthropic_dispo_brain as brain, auto_negotiator, deal_ledger, desk_state, sms_transport
from scripts import operator_digest


def seed(data,now):
    if route := data.get("preferred_closing_partner"):
        from engine.closing_packet import PREFERRED_TITLE
        if (route.get("name"), route.get("email")) != PREFERRED_TITLE:
            raise ValueError("Deployment seed and installed closing partner differ")
    na=auto_negotiator._na()
    with na.file_lock("desk-seed"):
        for spec in data.get("deals",[]):
            deal_ledger.upsert(now=now,**spec)
        from engine import email_verifier
        buyers=data.get("buyers",[])
        for buyer in buyers:
            if buyer.get("allowed_zips") and not buyer.get("zips"):
                buyer["zips"] = list(buyer["allowed_zips"])
            if email:=buyer.get("email"):
                buyer["email_verdict"]=email_verifier.verify(email)["verdict"]
                buyer["channel"]="email" if buyer["email_verdict"]=="SAFE_TO_EMAIL" else "sms" if buyer.get("phone") else "hold"
        brain.merge_contacts(buyers, operator_seed=True)
        from engine import priority_directives as pd
        from scripts import import_research_pack as packs
        # Apply a reported false email opt-out once. A subsequent genuine STOP survives every redeploy.
        for email in data.get("correct_false_email_opt_out", []):
            email = email.strip().lower()
            if email not in {str(b.get("email") or "").lower() for b in buyers}:
                raise ValueError("Opt-out correction must identify an imported buyer")
            with desk_state.edit(desk_state.directory() / "email_optout_corrections.json", {}) as applied:
                if email in applied:
                    continue
                na.cmd_undnc(argparse.Namespace(undnc=email))
                with packs.registry_file_lock():
                    registry = packs.load_registry(pd.registry_path())
                    for row in registry["buyers"]:
                        if str(row.get("email") or "").lower() == email:
                            row.pop("do_not_contact", None)
                            if str(row.get("status") or "").upper() == "OPT_OUT":
                                row.pop("status")
                    packs.write_private_json(pd.registry_path(), registry)
                applied[email] = now.isoformat()
        # Apply new buy-box restrictions to pitches that were queued before this import.
        rules = {key: row for row in brain.registry() for key in
                 (str(row.get("email") or "").strip().lower(), deal_ledger.digits(row.get("phone"))) if key}
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for deal in doc["deals"].values():
                for dest, buyer in deal.get("buyers", {}).items():
                    rule = rules.get(dest.lower()) or rules.get(deal_ledger.digits(dest)) or {}
                    if rule.get("signed_assignable_only"):
                        buyer["signed_deals_only"] = True
                    for field in ("allowed_zips", "excluded_zips", "excluded_neighborhoods", "multifamily_only", "min_unit_beds"):
                        if rule.get(field):
                            buyer[field] = rule[field]
                    if rule.get("max_price"):
                        buyer["max_price"] = rule["max_price"]
        stops = {address.strip().lower() for address in data.get("stop", [])}
        phones = {deal_ledger.digits(p) for p in data.get("stop_phones", [])}
        if "" in phones:
            raise ValueError("Invalid suppression phone")
        if phones:
            book = sms_transport.ledger()
            for phone in phones:
                book.suppress(phone, reason="explicit STOP", source="operator_seed", now=now)
                with sms_transport.db() as con:
                    stops.update(row["contact"].lower() for row in con.execute(
                        "SELECT contact FROM phone_entities WHERE phone=?", (phone,)) if "@" in (row["contact"] or ""))
        if stops or phones:
            with packs.registry_file_lock():
                reg = packs.load_registry(pd.registry_path())
                for row in reg["buyers"]:
                    address = str(row.get("email") or "").lower()
                    if address in stops or deal_ledger.digits(row.get("phone")) in phones:
                        row["do_not_contact"] = True
                        if address:
                            stops.add(address)
                packs.write_private_json(pd.registry_path(), reg)
            na.suppress_global(na.load_state(), addresses=sorted(stops), phones=sorted(phones),
                               reason="operator stop-list import", now=now)
        brain.update_directives(deal_ledger.doc()["deals"].values())
    return {"deals":len(data.get("deals",[])),"buyers":len(data.get("buyers",[])),"stops":len(stops), "stop_phones":len(phones)}


def main(argv=None):
    load_dotenv()
    ap=argparse.ArgumentParser()
    ap.add_argument("command",choices=("status","health","approvals","sms-next","sms-mark-sent","deals","seed","closed"))
    ap.add_argument("id",nargs="?")
    args=ap.parse_args(argv)
    now=datetime.now(timezone.utc)
    if args.command=="seed":
        result=seed(json.load(sys.stdin),now)
    elif args.command=="closed":
        from engine import bandit_optimizer
        with desk_state.edit(deal_ledger.path(),{"deals":{}}) as doc:
            d=doc["deals"][args.id]
            d.update(stage="ASSIGNED_CLOSED",priority=9)
            bandit_optimizer.log("closed",d,d.get("attribution_root") or args.id,args.id,now)
        result={"closed":args.id}
    elif args.command=="deals":
        result=deal_ledger.doc()["deals"]
    elif args.command=="approvals":
        result=[r for r in auto_negotiator.load_approvals().get("items",[]) if r.get("status")=="pending"]
    elif args.command=="sms-next":
        result=[{"id":sms_transport.row_id(r),"to":p,"text":t} for r,(p,t) in sms_transport.pending(now)] if sms_transport.mode()=="copy_paste_queue" else []
    elif args.command=="sms-mark-sent":
        if not args.id or sms_transport.mode()!="copy_paste_queue":
            ap.error("sms-mark-sent requires a queue id and manual transport")
        sms_transport.mark(args.id,"sent",now)
        result={"marked":args.id}
    else:
        result=operator_digest.collect(now,write=True)
        if args.command=="health":
            result={k:result[k] for k in ("mailboxes","remaining_slots","telnyx")}
    print(json.dumps(result,default=str,indent=2))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
