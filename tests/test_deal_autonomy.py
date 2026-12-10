from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from engine import anthropic_dispo_brain as brain, closing_packet, deal_ledger as dl, deal_underwriting, desk_alerts
from engine import desk_dispatch, desk_inbound, desk_state, outreach_policy, sms_transport

NOW = datetime(2026,12,7,15,tzinfo=timezone.utc)
BUYER = "buyer@example.test"
SELLER = "agent@example.test"


@pytest.fixture
def deal(tmp_path,monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMS_STATE_DIR",str(tmp_path))
    return {"id":"abc", "street":"12 Sample St","city":"Detroit","market":"Detroit, MI","zip":"48204","state":"MI",
            "stage":"WALKTHROUGH_OPEN","priority":0,"notice_hours":12,"facts":{"price_floor":50000},
            "agent_email":SELLER,"agent_name":"Agent Stone","agent_phone":"+13135550122","cma_summary":"Three sold comps averaged $105,000.",
            "seller_thread":{"mailbox":"pool13","message_id":"<original>","sender":SELLER,"subject":"12 Sample St"},
            "buyers":{BUYER:{"contact":BUYER,"qualified":True}}}


def write(d,who,role,body,mid,reply=None):
    dl.apply_message(d,who=who,role=role,text=body,message_id=mid,now=NOW,
              thread={"sender":who,"mailbox":"pool13","message_id":mid,"in_reply_to":reply,"references":[],"subject":"Project in 48204"})


def test_written_consent_thread_and_both_booking_threads(deal):
    write(deal,BUYER,"buyer","Please send the OM and the address.","<1>")
    first = next(iter(deal["actions"].values()))
    assert first["kind"]=="terms" and "50/50" in first["body"] and deal["street"] not in first["body"]
    b=deal["buyers"][BUYER]
    b["terms_sent_id"]="<out>"
    write(deal,BUYER,"buyer","Confirmed","<wrong>","<elsewhere>")
    assert not b.get("anti_circumvention_confirmed")
    write(deal,BUYER,"buyer","Agreed","<2>","<out>")
    release=list(deal["actions"].values())[-1]
    assert b["confirmation_message_id"]=="<2>" and deal["street"] in release["body"] and deal["cma_summary"] in release["body"]
    write(deal,BUYER,"buyer","Today at 11am","<3>")
    assert not b.get("pending_slot")
    write(deal,BUYER,"buyer","Tuesday at 2pm","<4>")
    req=list(deal["actions"].values())[-1]
    assert req["to"]==SELLER and req["thread"]["message_id"]=="<original>"
    b["booking_requested_id"]="<request>"
    write(deal,SELLER,"seller","Confirmed","<5>","<elsewhere>")
    assert not b.get("booked_slot")
    write(deal,SELLER,"seller","Confirmed","<6>","<request>")
    assert deal["stage"]=="WALKTHROUGH_BOOKED" and list(deal["actions"].values())[-1]["to"]==BUYER
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard("Call the agent at 313-555-0122",deal,b)


@pytest.mark.parametrize("text",["12 Sample Street","Meet Agent Stone","Email agent@example.test","Call 313.555.0122"])
def test_protected_identity(deal,text):
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard(text,deal,{})


def test_three_confirmed_qualified_backups_required(deal):
    deal["stage"]="WALKTHROUGH_BOOKED"
    for n in range(3):
        deal["buyers"][str(n)]={"qualified":True,"anti_circumvention_confirmed":True}
    assert desk_dispatch.engaged(deal)==3
    assert brain.pitch(deal,[{"market":"Detroit","email":"new@example.test","email_verdict":"SAFE_TO_EMAIL"}],NOW)==0
    deal["buyers"]["2"]["withdrawn"]=True
    assert desk_dispatch.engaged(deal)==2


@pytest.mark.parametrize("txt,out",[("lowest is $62k; rented for $950 month to month",62000),
                                  ("rent is $1,100/mo",None),("seller will take $82,000",82000)])
def test_facts_separate_rent_and_seller_floor(txt,out):
    assert dl.facts(txt).get("price_floor")==out


def test_full_fact_memory_and_copy():
    known=dl.facts("Vacant. Photos on listing. HVAC works. Land contract.")
    for q in ("Is it occupied?","Can you share photos?","What about the HVAC?","Any title issues?"):
        assert dl.repeated_question(q,known)
    assert outreach_policy.copy_error("Hi ,\nThanks")
    assert outreach_policy.clean("“Yes”—today")=='"Yes"-today'


def test_underwriting_requires_dated_sold_evidence_and_zip_rent(deal):
    deal.update(unit_beds=[3,3],sqft=1700,rehab=30000,ask=60000,dom=80)
    comps=[{"address":f"{i} Example St","sold_price":str(100000+i*1000),"sale_date":"2026-10-05","zip":"48204","sqft":"1780","source_url":f"https://example.test/{i}"} for i in range(3)]
    hud={"level":"zip","rents":{"3":1250}}
    value=deal_underwriting.underwrite(deal,comps,hud,NOW)
    assert value["arv"]==101000 and value["flip_max"]==40700 and value["monthly_rent"]==2500
    assert value["dscr_max"]>0 and value["rental_max"]>0 and (value["dom"],value["ask"])==(80,60000)
    assert deal_underwriting.underwrite(deal,comps[:2],{"level":"msa","rents":{"3":1250}},NOW)["arv"] is None


def test_emd_and_packet_are_unsigned_and_one_alert(deal,tmp_path,monkeypatch):
    deal.update(state="TX",seller_name="A Seller",title_company="Example Escrow",title_email="title@example.test")
    b={"qualified":True,"legal_name":"B Buyer","committed_price":68000,"confirmation_message_id":"<c>","funding_evidence_id":"<f>"}
    assert not closing_packet.eligible(deal,{**b,"funding_evidence_id":""})
    assert not closing_packet.eligible({**deal,"operator_emd":1001},b)
    delivered=[]
    monkeypatch.setattr(desk_alerts,"emit",lambda *args:delivered.append(args))
    folder=closing_packet.generate(deal,b,NOW)
    assert folder and (tmp_path/"ready_to_sign"/"abc"/"escrow_email.txt").exists()
    assert delivered[0][0]=="MONEY_OR_CONTRACT_REQUIRED"


def test_silence_and_permanent_deduplication(deal,monkeypatch):
    sent=[]
    send=lambda *_:sent.append(1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _:desk_alerts.emit("SYSTEM_FAILURE","worker","Recovery failed.",deliver=send),range(10)))
    assert len(sent)==1 and not desk_alerts.emit("BRAIN","worker","Routine.",deliver=send)
    monkeypatch.setenv("SMS_TRANSPORT_MODE","a2p_live")
    assert not desk_alerts.emit("MANUAL_SMS_BATCH","batch","new",deliver=send)


def test_phone_map_ambiguous_no_cross_deal_release(deal):
    dl.upsert(deal["street"],deal["state"],NOW)
    phone="+13135550125"
    for street in ("12 Sample St","14 Sample St"):
        key=dl.upsert(street,"MI",NOW)
        sms_transport.bind(phone,key,"buyer",phone)
    assert not sms_transport.ingest(phone,"Confirmed","<sms>",NOW)
    assert all(not d["buyers"] for d in dl.doc()["deals"].values())


def test_number_rotation_never_exceeds_campaign_or_reuses_id(deal,monkeypatch):
    numbers=["+13135550122","+13135550123"]
    monkeypatch.setenv("TELNYX_FROM_NUMBERS",",".join(numbers))
    gate={"provisioned":True,"assigned_numbers":numbers,"daily_cap":20,"tmobile_daily_cap":2,"mps":2}
    assert sms_transport.reserve_number(gate,"k","dst","Test",NOW)==numbers[0]
    assert not sms_transport.reserve_number(gate,"k","dst","Test",NOW+timedelta(seconds=1))
    # v6.5 sticky sender: "dst" already heard from numbers[0], so its next text stays on numbers[0] and never rotates to numbers[1]
    assert sms_transport.reserve_number(gate,"k2","dst","Test",NOW+timedelta(seconds=1))==numbers[0]
    assert not sms_transport.reserve_number(gate,"k3","dst","Test",NOW+timedelta(seconds=2))
