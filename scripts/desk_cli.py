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
    na=auto_negotiator._na()
    with na.file_lock("desk-seed"):
        for spec in data.get("deals",[]):
            deal_ledger.upsert(now=now,**spec)
        from engine import email_verifier
        buyers=data.get("buyers",[])
        for buyer in buyers:
            if email:=buyer.get("email"):
                buyer["email_verdict"]=email_verifier.verify(email)["verdict"]
                buyer["channel"]="email" if buyer["email_verdict"]=="SAFE_TO_EMAIL" else "sms" if buyer.get("phone") else "hold"
        brain.merge_contacts(buyers)
        # Apply new buy-box restrictions to pitches that were queued before this import.
        rules = {key: row for row in brain.registry() for key in
                 (str(row.get("email") or "").strip().lower(), deal_ledger.digits(row.get("phone"))) if key}
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for deal in doc["deals"].values():
                for dest, buyer in deal.get("buyers", {}).items():
                    rule = rules.get(dest.lower()) or rules.get(deal_ledger.digits(dest)) or {}
                    if rule.get("signed_assignable_only"):
                        buyer["signed_deals_only"] = True
                    if rule.get("max_price"):
                        buyer["max_price"] = rule["max_price"]
        stops = [address.strip().lower() for address in data.get("stop", [])]
        if stops:
            # The shared suppression ledger publishes the stop to every sender, including queued rows.
            na.suppress_global(na.load_state(),addresses=stops,reason="operator stop-list import",now=now)
            from scripts import import_research_pack as packs
            from engine import priority_directives as pd
            with packs.registry_file_lock():
                reg=packs.load_registry(pd.registry_path())
                for row in reg["buyers"]:
                    if row.get("email","").lower() in stops:
                        row["do_not_contact"]=True
                packs.write_private_json(pd.registry_path(),reg)
        brain.update_directives(deal_ledger.doc()["deals"].values())
    return {"deals":len(data.get("deals",[])),"buyers":len(data.get("buyers",[])),"stops":len(stops)}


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
