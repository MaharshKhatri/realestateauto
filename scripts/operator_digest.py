#!/usr/bin/env python3
"""Refresh the fleet and deal telemetry read by the operator's desk."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from engine import anthropic_client, auto_negotiator, deal_ledger, desk_state
from engine.auto_negotiator import _na


def collect(now, *, write=False):
    na = _na()
    state = na.load_state()
    fleet = []
    for a in na.load_accounts():
        box = na.acct_state(state,a.id)
        count = na.sent_in_last(state,now,account=a.id)
        limit = na.account_cap(a,state,now)
        paused = na.pause_active(state,now,a.id)
        fleet.append({"id":a.id,"first_send_date":box.get("first_send"),"age_days":na.account_day(state,a,now),
                      "domain":a.user.rpartition("@")[2],"daily_cap":limit,"used_24h":count,
                      "hard_bounces_7d":na.hard_bounces_in(state,now,168,a.id),"paused":bool(paused),
                      "remaining":0 if paused else max(0,limit-count)})
    deals = deal_ledger.doc()["deals"]
    from engine.desk_dispatch import engaged
    digest={"updated_at":now.isoformat(),"mailboxes":fleet,"remaining_slots":sum(x["remaining"] for x in fleet),
            "refill":desk_state.read(desk_state.directory()/"orchestrator_status.json",{}),
            "deals":[{"id":key,"street":d["street"],"priority":d.get("priority"),"stage":d["stage"],
                      "ev":d.get("ev"),"qualified_engaged":engaged(d)} for key,d in deals.items()],
            "pending_approvals":sum(r.get("status")=="pending" for r in auto_negotiator.load_approvals().get("items",[])),
            "budget":anthropic_client.budget_report(now),"telnyx":desk_state.read(desk_state.directory()/"telnyx_campaign.json",{})}
    if write:
        for name,value in (("telemetry.json",digest),("mailbox_health.json",{"updated_at":now.isoformat(),"mailboxes":fleet})):
            path=desk_state.directory()/name
            with desk_state.lock(path.with_suffix(".lock")):
                desk_state.atomic(path,json.dumps(value,indent=2,default=str))
    return digest


if __name__=="__main__":
    from core.config import load_dotenv
    load_dotenv()
    print(json.dumps(collect(datetime.now(timezone.utc),write=True),indent=2,default=str))
