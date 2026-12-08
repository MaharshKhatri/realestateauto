"""Regression coverage for the v4.1 production fixes."""
import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import anthropic_client as ac, anthropic_dispo_brain as brain, buyer_sourcing as sourcing
from engine import closing_packet, deal_ledger, desk_inbound, desk_state, dispo_research, email_verifier as ev
from engine import free_lead_sourcing as fls, human_copy, outreach_policy as policy, priority_directives as pd, sms_transport
from scripts import capacity_orchestrator as orchestrator, desk_cli, enrich_buyers

NOW = datetime(2026,12,7,17,tzinfo=timezone.utc)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for name in ("DESK_STATE_DIR","NATIONAL_AUTOPILOT_STATE_DIR","CEO_STATE_DIR","SMS_STATE_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    return tmp_path


def test_dynamic_city_search_and_blitz_share_the_scoped_market(isolated,monkeypatch):
    deal_ledger.upsert("1 Example St","OR",NOW,city="Example Metro",market="Example Metro, OR",zip="97201",priority=0)
    calls=[]
    def search(kind,target,now,*,limit):
        calls.append(target)
        return [{"name":"Example Buyer","company":"Sample Holdings LLC","role":"Cash buyer","state":target["state"],
                 "city":target["city"],"zip":target["zips"][0],"source_url":"https://buyers.example.org/box"}],0,"model"
    monkeypatch.setattr(dispo_research,"search",search)
    targets=sourcing.search_targets()
    assert sourcing.search_market_keys(["san","antonio","detroit"],targets)==["san_antonio","detroit"]
    assert {"san_antonio","example_metro"} <= set(sourcing.search_market_keys(None,targets))
    assert pd.policy_scope({"market":"Example Metro, OR","zip":"97201"})==("example_metro",("97201",),"ok")
    for keys,city,state,z in [(["san","antonio"],"San Antonio","TX","78210"),(["example metro"],"Example Metro","OR","97201")]:
        rows=sourcing.discover_repeat_buyers(keys,zips=[z],now=NOW,web_fallback=True)
        assert calls[-1]["city"]==city and calls[-1]["state"]==state
        assert rows[0]["zips"]==[z] and rows[0]["source"]=="public_business_search" and not rows[0].get("purchases")
        assert sourcing.last_report()["sources"][0]["returned"]==1
    assert not sourcing.discover_repeat_buyers(["san antonio"],now=NOW,dry=True,web_fallback=True)
    assert len(calls)==2


def test_primary_and_last_pool_have_same_identity_and_fresh_footer(monkeypatch):
    from engine.auto_negotiator import _na
    na=_na()
    monkeypatch.setattr(na.mail,"primary_credentials",lambda:("primary@example.test","test"))
    monkeypatch.setenv("MAIL_FOOTER_ADDRESS","101 New Way, Example, IN 46201")
    for account in (None,na.Account("pool31","pool31@example.test","test")):
        msg,_=na.build_message("buyer@example.test","Question","Test body",account=account)
        assert msg["From"].addresses[0].display_name=="Maharsh Khatri"
        assert msg["From"].addresses[0].addr_spec==(account.user if account else "primary@example.test")
    assert human_copy.operator()["postal"]=="101 New Way, Example, IN 46201"
    body="Hi Pat,\nIs 4 Example St available?\n(4) Could we use a double close?\n"+fls.OHIO_NOTE+"\nThanks,\nMaharsh\nMaharsh Khatri, 9 Old St, Example, OH 43201\nNo more emails"
    final=policy.seller_copy(na.clean_footer(body),"OH",touch_one=True)
    assert "101 New Way" in final and "9 Old St" not in final and "double close" not in final and fls.OHIO_NOTE not in final
    assert policy.seller_copy(final,"IN",touch_one=True).startswith(policy.HEADER)


def test_provider_order_explicit_zero_and_unmetered_campaignkit(isolated,monkeypatch):
    from engine import desk_alerts
    cache={}
    monkeypatch.setattr(fls,"_store",lambda k,v:cache.update({k:v}))
    monkeypatch.setattr(fls,"_cached",lambda k,**kw:cache.get(k))
    called=[]
    def answer(name):
        def fn(email,key):
            called.append(name)
            if name=="campaignkit":
                return ev.Answer(ev.SAFE,"valid")
            raise AssertionError("zero-credit provider was called")
        return fn
    monkeypatch.setattr(ev,"PROVIDERS",[(name,env,answer(name)) for name,env,_ in ev.PROVIDERS])
    monkeypatch.setenv("EMAIL_VERIFY_ORDER","myemailverifier, campaignkit, emailable")
    for name,key,_ in ev.PROVIDERS:
        monkeypatch.setenv(key,name)
        if name!="campaignkit":
            ev.note_balance(name,name,0)
    assert ev.verify("buyer@example.test",isolated/"checks.db")["provider"]=="campaignkit"
    assert called==["campaignkit"]
    alerts=[]
    monkeypatch.setattr(desk_alerts,"emit",lambda *a:alerts.append(a))
    credits={"configured":["myemailverifier","campaignkit"],"myemailverifier":0,"campaignkit":"active (balance unavailable)","known_total":0}
    orchestrator.credit_alert({},credits,NOW)
    assert not alerts
    orchestrator.credit_alert({},dict(credits,campaignkit=0),NOW)
    assert len(alerts)==1


def test_late_2026_state_boundaries_and_disclosures():
    from engine import send_state_gate
    for state in ("DE","CT","OR"):
        assert not policy.seller_allowed(state,NOW)
        assert "blocked state" in send_state_gate.blocked_reason(state,send_state_gate.LISTING_INQUIRY,"Available?",today=NOW.date())
    matrix=policy.matrix()
    assert "nonwaivable_21_day_cancellation" in matrix["transaction_controls"]["DE"]
    assert "maximum_90_day_term" in matrix["transaction_controls"]["CT"]
    assert "precontract_assignment_disclosure_to_seller" in matrix["transaction_controls"]["MD"]
    assert "solicited_off_market_contract_appraisal_right" in matrix["transaction_controls"]["WA"]
    assert not policy.seller_allowed("RI",date(2027,1,1)) and policy.seller_allowed("RI",date(2026,12,31))


def test_triage_is_haiku_and_ocr_and_comps_are_sonnet(monkeypatch, tmp_path):
    from engine import ai_negotiator
    monkeypatch.setattr(ac,"api_key",lambda:"test-only")
    monkeypatch.setattr(dispo_research.requests,"get",lambda *a,**kw:SimpleNamespace(
        raise_for_status=lambda:None,json=lambda:{"data":[{"id":ac.SONNET},{"id":ac.HAIKU}]}))
    dispo_research.model_for.cache_clear()
    seen=[]
    def call(model,**kw):
        seen.append((kw["job"],model))
        return SimpleNamespace(data={"intent":"deal_reply","quote":"invented","facts":{"occupancy":"It is vacant","photos_available":"invented"}},
                               text="image transcript",raw={"content":[]},model=model,cost=0)
    monkeypatch.setattr(ac,"call",call)
    result=desk_inbound.triage("It is vacant","Property question",NOW)
    assert result=={"intent":"deal_reply","quote":"","facts":{"occupancy":"It is vacant"}}
    from PIL import Image
    photo = tmp_path / "inbound.png"
    Image.new("RGB", (10, 10)).save(photo)
    assert desk_inbound.media_analyzer.analyze(photo, NOW)["type"] == ".png"
    assert seen == [("inbound_triage", ac.HAIKU), ("inbound_media", ac.SONNET)]
    assert dispo_research.model_for("research")==ai_negotiator.LLM_MODEL==ac.SONNET
    dispo_research.model_for.cache_clear()


def test_redacted_cma_releases_only_address_and_comp_economics():
    deal={"street":"19 Sample St","market":"Detroit, MI","agent_name":"Taylor Agent","brokerage":"Sample Realty",
          "cma_summary":"Three sold comps averaged $180,000.\nListed by Taylor Agent, Sample Realty, 313.555.0101, taylor@example.test. MLS #9876543.\nUnknown Broker LLC | Listing ID AB12345."}
    for booking in (False,True):
        text=policy.buyer_release(deal,booking=booking)
        assert deal["street"] in text and "$180,000" in text
        for secret in ("Taylor","Realty","9876543","AB12345","313.555","@","Unknown Broker"):
            assert secret not in text
        with pytest.raises(ValueError):
            policy.anti_circumvention_guard(text,deal,{})
        assert policy.anti_circumvention_guard(text,deal,{"anti_circumvention_confirmed":True,"confirmation_message_id":"<yes>"})


def test_passwordless_sudo_precedes_prompt_fallback():
    script=(Path(__file__).resolve().parents[1]/"deploy/install_disposition.sh").read_text()
    assert "sudo -n true || sudo -v" in script.splitlines()[:14]


def test_closing_packet_default_and_exclusion_for_existing_unsigned_draft(isolated,monkeypatch):
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts,"emit",lambda *a:True)
    deal={"id":"sample","street":"22 Sample St","city":"San Antonio","state":"TX","zip":"78210",
          "seller_name":"Sample Seller","facts":{"price_floor":60000}}
    buyer={"qualified":True,"legal_name":"Example Buyer","funding_evidence_id":"<emd>","confirmation_message_id":"<commit>","committed_price":75000}
    folder=Path(closing_packet.generate(deal,buyer,NOW))
    opening=folder/"escrow_email.txt"
    assert "orders@closedtitle.com" in opening.read_text() and "buyer-funded" in opening.read_text()
    opening.write_text("To: myclosing@blueprinttitle.com\nHello Blueprint Title,\nExisting operator edits.\n")
    closing_packet.generate(dict(deal,title_company="Blueprint Title",title_email="myclosing@blueprinttitle.com"),buyer,NOW)
    assert "Existing operator edits." in opening.read_text() and "blueprint" not in opening.read_text().lower()
    assert closing_packet.title_route({"title_company":"Other Escrow","title_email":"other@example.test"})==("Other Escrow","other@example.test")


def test_seed_merges_buy_boxes_links_email_stop_and_applies_one_time_correction(isolated,monkeypatch):
    from contextlib import nullcontext
    removed=[]
    stopped=set()
    na=SimpleNamespace(file_lock=lambda *_:nullcontext(),load_state=lambda:{},
                       cmd_undnc=lambda args:removed.append(args.undnc),
                       suppress_global=lambda st,addresses,phones,**kw:stopped.update([*addresses,*phones]))
    monkeypatch.setattr(desk_cli.auto_negotiator,"_na",lambda:na)
    monkeypatch.setattr(ev,"verify",lambda *_:{"verdict":ev.SAFE})
    email="acquisitions@example.test"
    blocked="+12125550142"
    brain.merge_contacts([{"email":email,"do_not_contact":True,"box":"existing notes","zips":["46201"]},
                          {"email":"stop@example.test","phone":blocked}])
    sms_transport.bind(blocked,"old","buyer","linked@example.test")
    data={"buyers":[{"email":email,"market":"Indianapolis, IN","box":"No one-bed units","zips":["46222"],
                     "allowed_zips":["46222"],"min_unit_beds":2,"multifamily_only":True}],
          "correct_false_email_opt_out":[email],"stop_phones":[blocked]}
    for _ in range(2):
        desk_cli.seed(data,NOW)
    assert removed==[email] and stopped=={"stop@example.test","linked@example.test",blocked} and sms_transport.ledger().is_suppressed(blocked)
    row=next(r for r in brain.registry() if r["email"]==email)
    assert row["zips"]==["46201","46222"] and "existing notes" in row["box"] and row["box"].count("No one-bed units")==1
    assert not row.get("do_not_contact")
    assert not deal_ledger.fits_buyer({"zip":"46222","unit_beds":[1,2]},row)
    assert deal_ledger.fits_buyer({"zip":"46222","unit_beds":[2,3]},row)
