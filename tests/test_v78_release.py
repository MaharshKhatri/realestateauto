"""Regression suite for v7.8 Conversion Engine (Tracks 1-3)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


NOW = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)


def _seed_deals(tmp_path: Path, monkeypatch, deals: dict) -> Path:
    from engine import deal_ledger, desk_state

    desk = tmp_path / "desk"
    desk.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DESK_STATE_DIR", str(desk))
    monkeypatch.setattr(desk_state, "directory", lambda: desk, raising=False)
    monkeypatch.setattr(deal_ledger, "path", lambda: desk / "deals.json", raising=False)
    (desk / "deals.json").write_text(json.dumps({"deals": deals}), encoding="utf-8")
    return desk


def _set_sms_consent(ledger, phone: str, permitted: int, source: str = "seed") -> None:
    with ledger._db() as db:
        db.execute(
            "INSERT INTO consent(phone, sms_permitted, consent_source, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(phone) DO UPDATE SET sms_permitted=excluded.sms_permitted, consent_source=excluded.consent_source, updated_at=excluded.updated_at",
            (phone, permitted, source, NOW.isoformat()),
        )


# -- Track 1: Buyer Blast Starvation, 24h Shortlist Clearing, 1-Page HTML Deal Sheet -----------------------------------------
def test_buyer_shortlist_clears_all_buyers_in_first_wave_and_safe_uc_copy(tmp_path: Path, monkeypatch):
    from engine import anthropic_dispo_brain as brain, buyer_shortlist, kill_switches

    deals = {
        "d_uc": {
            "id": "d_uc", "street": "123 Sample St", "city": "Columbus", "state": "OH", "zip": "43211",
            "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat(), "contract_price": 95000,
            "buyer_price": 107000, "arv": 175000, "rehab": 28000, "hud_fmr": 1520, "actions": {},
            "underwriting": {"flip_max": 130000},
        },
        "d_hunt": {
            "id": "d_hunt", "street": "456 Demo Ave", "city": "Detroit", "state": "MI", "zip": "48238",
            "stage": "WALKTHROUGH_OPEN", "status": "BUYER_HUNT", "buyer_hunt_at": NOW.isoformat(),
            "buyer_price": 45000, "arv": 110000, "rehab": 40000, "actions": {},
            "underwriting": {"flip_max": 80000},
        },
    }
    _seed_deals(tmp_path, monkeypatch, deals)
    reg = [
        {"phone": f"+16145550{i:03d}", "email": f"buyer{i}@example.com", "name": f"Buyer {i}",
         "metros": ["Columbus, OH", "Detroit, MI"], "sms_permitted": True, "score": 80 - (i % 20)}
        for i in range(30)
    ]
    monkeypatch.setattr(brain, "registry", lambda: reg)
    monkeypatch.setattr(brain, "metro_blast_block", lambda *a, **kw: "")
    monkeypatch.setattr(kill_switches, "enabled", lambda *a, **kw: True)
    monkeypatch.setattr(buyer_shortlist, "pool", lambda ds, rg, nw: [{**b, "id": b["email"]} for b in (rg if rg is not None else reg)])
    monkeypatch.setattr(buyer_shortlist, "rank", lambda d, p, nw, size=None, hunt=False: [
        {"id": b["email"], "points": 85 - (idx % 20), "reasons": ["fit"], "channel": "email"}
        for idx, b in enumerate(p[: (len(p) if size is None else (buyer_shortlist.SHORTLIST_SIZE if size == 0 else size))])
    ])
    monkeypatch.setattr(buyer_shortlist, "score", lambda b, d, nw: (85, ["fit"]))

    uc_rows = buyer_shortlist.refresh("d_uc", NOW)["buyers"]
    hunt_rows = buyer_shortlist.refresh("d_hunt", NOW)["buyers"]
    assert len(uc_rows) == 30
    assert len(hunt_rows) == 25

    staged_uc = buyer_shortlist.blast("d_uc", NOW)
    staged_hunt = buyer_shortlist.blast("d_hunt", NOW)
    assert staged_uc == 30
    assert staged_hunt == 25
    assert buyer_shortlist.blast("d_uc", NOW + timedelta(minutes=5)) == 0

    assert buyer_shortlist.safe_for_buyer("Columbus OH under contract at $107,000, ARV $175,000, HUD $1,520/mo", deals["d_uc"]) is True
    assert buyer_shortlist.safe_for_buyer("Columbus 43211 under contract at $107,000", deals["d_uc"]) is False


def test_sms_transport_ranks_buyer_pitches_first_and_holds_cold_seller_for_150_cap(tmp_path: Path, monkeypatch):
    from engine import free_lead_sourcing as fls, sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig

    _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {"id": "d_uc", "street": "123 Sample St", "city": "Columbus", "state": "OH", "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat()}
    })
    sdir = tmp_path / "sms_state"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "telnyx_campaign.json").write_text(json.dumps({"brand_daily_cap": 250, "tmobile_daily_cap": 250}), encoding="utf-8")
    monkeypatch.setattr(sms_transport, "root", lambda: sdir)
    monkeypatch.setattr(sms_transport, "DESK_PITCHES_LIVE", True)
    monkeypatch.setattr(sms_transport, "_desk_pitch_rows", lambda nw, cool, att, ds: [
        ({"phone": "+16145559002", "state": "OH", "kind": "buyer", "deal_id": "d_uc"}, "buyer-q", "UC deal msg", "America/New_York", None)
    ])
    monkeypatch.setattr(fls, "sms_queue_rows", lambda pending_only=False: [
        {"phone": "+16145559001", "state": "OH", "city": "Columbus", "zip": "43211", "street": "99 Cold Rd",
         "kind": "listing", "pool": "telnyx", "timezone": "America/New_York"}
    ])
    monkeypatch.setattr(sms_transport, "campaign_limits", lambda camp: (250, 250))
    gw = SMSGateway(SMSGatewayConfig(state_dir=sdir, recipient_daily_cap=10, sender_daily_cap=1000))
    _set_sms_consent(gw.ledger, "+16145559001", 1, "seed")
    with sms_transport.db(sdir) as con:
        day_str = NOW.astimezone(sms_transport.ET).date().isoformat()
        for i in range(105):
            con.execute(
                "INSERT INTO desk_sms(id,phone,from_number,day,at,parts,status,provider_id) VALUES (?,?,?,?,?,?,?,?)",
                (f"c{i}", f"+16145551{i:03d}", "+16145550000", day_str, NOW.timestamp() - 600, 1, "sent", f"pid-{i}"),
            )
            con.execute(
                "INSERT INTO desk_sms_attempt(id,lane,parent,errors) VALUES (?,?,?,?)",
                (f"c{i}", "cold", f"cold-{i}", ""),
            )
    fresh, _hand = sms_transport._program_rows(NOW, gw)
    keys = [row[1] for row in fresh]
    assert "buyer-q" in keys
    assert all(k == "buyer-q" for k in keys)


def test_dispo_launch_generates_self_contained_html_deal_sheet(tmp_path: Path, monkeypatch):
    from engine import dispo_launch

    monkeypatch.setattr(dispo_launch, "dispo_dir", lambda: tmp_path / "dispo")
    deal = {
        "id": "d_uc", "street": "2229 Example Ave", "city": "Columbus", "state": "OH", "zip": "43211",
        "stage": "UNDER_CONTRACT", "contract_price": 95000, "buyer_price": 107000,
        "arv": 175000, "rehab": 28000, "beds": 3, "baths": 1.5, "sqft": 1320,
        "underwriting": {"hud_fmr": 1520, "hud_safmr_by_br": {"3br": 1520}, "flood": {"zone": "X", "high_risk": False}},
    }
    pack = dispo_launch.build_launch_pack(deal, now=NOW)
    html_path = Path(pack["files"]["html"])
    assert html_path.exists()
    html = html_path.read_text(encoding="utf-8")
    assert "$107,000" in html and "$175,000" in html and "1,520" in html and "Zone X" in html


# -- Track 2: 5 Live Copy & SMS Leaks ---------------------------------------------------------------------------------------
def test_indiana_disclosure_placed_below_signature_above_canspam(tmp_path: Path, monkeypatch):
    from engine import free_lead_sourcing as fls, human_copy as hc, send_state_gate as sg

    _seed_deals(tmp_path, monkeypatch, {})
    item = {
        "street": "101 Sample St", "city": "Indianapolis", "state": "IN", "zip": "46201",
        "agent_name": "Jordan Example", "ask": 120000, "dom": 60,
    }
    body = fls.touch1_listing_body(item)
    in_line = "This solicitation is not from a licensed real estate professional"
    assert in_line in body
    assert not body.lstrip().startswith(in_line)
    op = hc.operator()
    thanks_pos = body.find("Thanks,")
    in_pos = body.find(in_line)
    canspam_pos = max(body.rfind(op.get("postal") or ""), body.rfind("email you again"))
    assert thanks_pos != -1 and canspam_pos != -1 and thanks_pos < in_pos < canspam_pos
    assert sg.blocked_reason("IN", sg.LISTING_INQUIRY, body) is None
    assert "What price does the seller have in mind" not in body


def test_touch3_conversion_copy():
    from scripts import national_autopilot as na

    item = na.touch2_item(
        {"to": "agent@example.com", "street": "101 Sample St", "state": "OH", "agent_name": "Jordan"},
        {"body": "Hi Jordan,\n\nQuick question.\n\nThanks,\nMaharsh\n"},
        stage=3,
    )
    assert "14-day all-cash close" in item["body"] and "asking price" in item["body"]


def test_under_contract_buyer_sms_and_all_deals_optin(tmp_path: Path, monkeypatch):
    from engine import contract_blast, deal_ledger, sms_negotiator
    from engine.sms_gateway import InboundMessage, SMSGateway, SMSGatewayConfig

    sdir = tmp_path / "gw"
    sdir.mkdir(parents=True, exist_ok=True)
    gw = SMSGateway(SMSGatewayConfig(state_dir=sdir, recipient_daily_cap=10, sender_daily_cap=1000))
    _set_sms_consent(gw.ledger, "+16145550111", 1, "seed")
    _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {"id": "d_uc", "street": "123 Sample St", "city": "Columbus", "state": "OH", "zip": "43211",
                 "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat(), "contract_price": 95000,
                 "buyer_price": 107000, "arv": 175000, "rehab": 28000, "hud_fmr": 1520, "buyers": {}}
    })
    sms = sms_negotiator.under_contract_buyer_pitch(deal_ledger.doc()["deals"]["d_uc"])
    assert "under contract" in sms.lower() and "$107,000" in sms and "$175k" in sms and "1,520" in sms
    assert "early lead" not in sms.lower() and "reply yes" not in sms.lower()

    c_sms = contract_blast.sms_body(deal_ledger.doc()["deals"]["d_uc"], NOW)
    assert "under contract" in c_sms.lower() and "$107,000" in c_sms and "$175k" in c_sms and "early lead" not in c_sms.lower()

    _set_sms_consent(gw.ledger, "+13175550154", 0, "cold_list")
    res = gw.ledger.record_inbound(
        InboundMessage("telnyx", "ev-optin-1", "msg-optin-1", "+13175550154", "+16145550000", "Just send all deals to me", NOW)
    )
    assert res.suppressed is False
    with gw.ledger._db() as con:
        row = con.execute("SELECT sms_permitted, consent_source FROM consent WHERE phone='+13175550154'").fetchone()
    assert row is not None and row[0] == 1 and row[1] == "inbound_buyer_request"


def test_uncontracted_mls_anti_circumvention_guard():
    from engine import outreach_policy, photo_packer

    deal = {
        "id": "d_hunt", "street": "4040 Secret Rd", "city": "Columbus", "state": "OH", "zip": "43211",
        "stage": "WALKTHROUGH_OPEN", "status": "BUYER_HUNT", "beds": 3, "baths": 2, "sqft": 1450,
        "buyer_price": 105000, "arv": 165000, "rehab": 20000,
    }
    teaser = photo_packer.summary(deal)
    assert "43211" not in teaser and "1,450" not in teaser and "1450" not in teaser and "4040 Secret Rd" not in teaser
    with pytest.raises(ValueError, match="uncontracted MLS"):
        outreach_policy.anti_circumvention_guard("Off market 3bd 2ba 1,450 sqft in 43211", deal)


def test_walkthrough_agent_never_ghosted_on_dead_deal(tmp_path: Path, monkeypatch):
    from engine import auto_negotiator, sms_negotiator
    from engine.sms_gateway import InboundMessage
    from scripts import national_autopilot as na

    _seed_deals(tmp_path, monkeypatch, {
        "d_dead": {
            "id": "d_dead", "street": "2515 Demo St", "city": "Fort Wayne", "state": "IN",
            "stage": "DEAD", "agent_name": "Alex Agent", "agent_phone": "+12605550126",
            "sms_walkthrough_slot": (NOW + timedelta(days=1)).isoformat(), "actions": {},
        }
    })
    msg = InboundMessage("telnyx", "ev-w1", "m-w1", "+12605550126", "+12605550000", "Are we still walking Thursday at 2pm?", NOW)
    reply, _facts = sms_negotiator._seller(msg, "d_dead", ())
    assert reply is not None and "release" in reply.options[0].lower()

    acct = na.Account(id="pool1", user="me@example.com", password="pw")
    monkeypatch.setattr(na, "reply_window_open", lambda *a, **kw: True)
    monkeypatch.setattr(na, "account_cap", lambda *a, **kw: 28)
    inb = auto_negotiator.Inbound("pool1", "INBOX", 1, "<w@example.com>", "Alex Agent", "alex@example.com", "Re: 2515 Demo St", NOW, "Still walking Thursday?", "", ())
    rec = {"street": "2515 Demo St", "state": "IN", "track": "deal", "status": "dead"}
    io = SimpleNamespace(
        account=lambda mb: acct,
        sent_messages=lambda mb: [], own_addresses=lambda: {"me@example.com"},
        thread_messages=lambda mb, i: [],
    )
    st = {"accounts": {"pool1": {}}, "sends": []}
    res = auto_negotiator.check_reply(
        inb,
        "Hi Alex,\n\nThanks for checking in on 2515 Demo St. We decided to pass on this one for now, so please feel free to release that walkthrough slot. Appreciate your time!\n\nThis solicitation is not from a licensed real estate professional or real estate broker; it is an offer to purchase real property on behalf of an investor.\n\nMaharsh Khatri\nAcquisitions",
        rec=rec, io=io, st=st, now=NOW, auto=True, state="IN", scenario="WALKTHROUGH_COURTESY",
    )
    assert not any("marked dead" in p for p in res.problems)


# -- Track 3: Comps Clamp, 1.6x Vision Gate, Creative/Novation Pivot, Salvage Drain, AGENT_NETWORK, Gemini Lookups ---------
def test_comps_outlier_clamp_and_vision_gate_before_buyer_hunt(tmp_path: Path, monkeypatch):
    from engine import buyer_targets, deal_underwriting, llm_router

    deal = {
        "id": "d_detroit", "street": "4249 Example St", "city": "Detroit", "state": "MI", "zip": "48238",
        "ask": 50000, "arv": 110000, "rehab": 55000,
        "facts": {"price_floor": 50000, "monthly_rent": 3100.0},
    }
    hud = {"fmr": 1550}
    comp_rows = [
        {"address": f"{100+i} Nearby St", "sale_date": "2026-11-15", "sold_price": p, "zip": "48238", "source_url": "https://example.com/c"}
        for i, p in enumerate((98000, 105000, 112000, 115000, 310000))
    ]
    uw = deal_underwriting.underwrite(deal, comp_rows, hud, NOW)
    assert uw["monthly_rent"] <= 2325.0
    assert (uw.get("flex_buyer_max") or 0) <= 105000

    _seed_deals(tmp_path, monkeypatch, {
        "d_out": {
            "id": "d_out", "street": "4249 Example St", "city": "Detroit", "state": "MI",
            "ask": None, "facts": {"price_floor": 50000}, "buyer_max": 214000,
        }
    })
    monkeypatch.setattr(llm_router, "call", lambda **kw: SimpleNamespace(data={"ok": False, "reason": "outlier"}))
    assert buyer_targets.hunt_trigger(
        {"id": "d_out", "ask": None, "facts": {"price_floor": 50000}, "buyer_max": 214000}
    ) == ""


def test_creative_novation_pivot_and_agent_network_checkin(tmp_path: Path, monkeypatch):
    from engine import agent_network, ai_negotiator, deal_ledger, sms_negotiator
    from engine.sms_gateway import InboundMessage

    desk = _seed_deals(tmp_path, monkeypatch, {
        "d_firm": {
            "id": "d_firm", "street": "702 Example Ct", "city": "Dayton", "state": "OH",
            "stage": "FLOOR_CONFIRMED", "agent_name": "Jordan Agent", "agent_email": "jordan@example.com",
            "agent_phone": "+19375550133", "last_seller_at": NOW.isoformat(),
            "facts": {"price_floor": 179900}, "buyer_max": 115000, "actions": {},
        }
    })
    monkeypatch.setattr(agent_network, "network_path", lambda: desk / "agent_network.json")
    msg = InboundMessage("telnyx", "ev-f1", "m-f1", "+19375550133", "+19375550000", "Seller is firm at $179,900 full list price", NOW)
    rep, _ = sms_negotiator._seller(msg, "d_firm", ())
    assert rep is not None
    txt = rep.options[0]
    assert "seller financing" in txt.lower() and "novation" in txt.lower()
    assert ai_negotiator.v10_claims(txt)[0] and ai_negotiator.v10_assignment(txt, msg.text)[0]
    assert deal_ledger.doc()["deals"]["d_firm"].get("creative_pivot_sent_at")

    msg2 = InboundMessage("telnyx", "ev-f2", "m-f2", "+19375550133", "+19375550000", "Still firm at full list price, no terms", NOW + timedelta(minutes=5))
    rep2, _ = sms_negotiator._seller(msg2, "d_firm", ())
    assert rep2 is not None and "backup" in rep2.options[0].lower()
    due_early = agent_network.due_checkins(NOW + timedelta(days=5))
    due_21d = agent_network.due_checkins(NOW + timedelta(days=22))
    assert len(due_early) == 0 and len(due_21d) == 1
    assert "Hi Jordan," in agent_network.compose_checkin(due_21d[0])


def test_salvage_drain_bypasses_cold_cap_and_avoids_bare_ack(tmp_path: Path, monkeypatch):
    from engine import auto_negotiator, conversation, offer_ladder, salvage
    from scripts import national_autopilot as na

    _seed_deals(tmp_path, monkeypatch, {})
    monkeypatch.setattr(conversation, "next_step", lambda *a, **kw: "I'm running the sold comps now and will send you a written number.")
    monkeypatch.setattr("engine.listing_media.for_street", lambda *a, **kw: False)
    t_role = salvage.Thread(
        person="p1", prop="5017 demo rd", contact="e:agent@example.com", channel="email",
        mailbox="pool4", first_name="Associate",
        events=[{"direction": "in", "_ts": NOW.isoformat(), "text": "It is vacant", "facts": ["occupancy"], "questions": [], "numbers": []}],
        deal={"state": "OH"}, state="OH",
    )
    body = salvage.compose(t_role, NOW)
    assert "Hi Associate" not in body and body.startswith("Hi there,")
    assert not offer_ladder.bare_ack(body)
    assert t_role.address == "agent@example.com"

    t_name = salvage.Thread(
        person="p2", prop="5018 demo rd", contact="e:jordan@example.com", channel="email",
        mailbox="pool4", first_name="Jordan Example, Associate",
        events=[{"direction": "in", "_ts": NOW.isoformat(), "text": "It is vacant", "facts": ["occupancy"], "questions": [], "numbers": []}],
        deal={"state": "OH"}, state="OH",
    )
    assert salvage.compose(t_name, NOW).startswith("Hi Jordan,")

    acct = na.Account(id="pool4", user="pool4@example.com", password="pw")
    monkeypatch.setattr(na, "daily_cap_block", lambda *a, **kw: "pool4 24-hour cap reached (29/28)")
    monkeypatch.setattr(auto_negotiator, "thread_audit", lambda *a, **kw: ([], []))
    monkeypatch.setattr(na, "reply_window_open", lambda *a, **kw: True)
    io = SimpleNamespace(
        account=lambda mb: acct,
        sent_messages=lambda mb: [], own_addresses=lambda: {"pool4@example.com"},
        thread_messages=lambda mb, i: [],
    )
    inb = auto_negotiator.Inbound("pool4", "INBOX", 1, "<s@example.com>", "Jordan", "agent@example.com", "Re: 5017 Demo Rd", NOW, "It is vacant", "", ())
    rec = {"street": "5017 Demo Rd", "state": "OH", "track": "deal"}
    res = auto_negotiator.check_reply(
        inb, body + "\n\nMaharsh Khatri", rec=rec, io=io,
        st={"accounts": {"pool4": {}}, "sends": []},
        now=NOW, auto=True, state="OH", scenario="SALVAGE", price_ok=False,
    )
    assert not any("24-hour cap" in p for p in res.problems), res.problems


def test_gemini_contact_lookups_cap_at_least_15():
    from engine import free_lead_sourcing as fls, quant_pricing as qp

    assert qp.pilot_knob("queue.contact_lookups_per_refill") == 15
    assert fls.DEFAULT_CONTACT_LOOKUPS >= 15
    assert fls.contact_lookup_cap() >= 15


def test_autopilot_agent_network_checkin_sender_and_buyer_reserve(tmp_path: Path, monkeypatch):
    from engine import agent_network
    from scripts import national_autopilot as na

    desk = _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {"id": "d_uc", "street": "100 Sample St", "city": "Columbus", "state": "OH",
                 "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat(),
                 "shortlist": {"buyers": [{"id": "b1@example.com"}]}, "actions": {}},
    })
    monkeypatch.setattr(agent_network, "network_path", lambda: desk / "agent_network.json")
    agent_network.tag_agent({
        "id": "d_old", "street": "99 Old Rd", "city": "Dayton", "state": "OH",
        "agent_name": "Dana Example", "agent_email": "dana@example.com", "last_seller_at": NOW.isoformat(),
    }, reason="polite_pass", now=NOW)

    acct = na.Account(id="primary", user="primary@example.com", password="pw")
    sent_msgs: list = []
    saved: list = []
    monkeypatch.setattr(na, "load_state", lambda: {"accounts": {}, "sends": [
        {"timestamp": NOW.isoformat(), "status": "sent", "kind": "cold"} for _ in range(15)
    ]})
    monkeypatch.setattr(na, "save_state", lambda st: saved.append(st))
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "pause_active", lambda *a, **kw: None)
    monkeypatch.setattr(na, "account_cap", lambda *a, **kw: 20)
    monkeypatch.setattr(na, "suppression_reason", lambda *a, **kw: None)
    monkeypatch.setattr(na, "state_block", lambda *a, **kw: None)
    monkeypatch.setattr(na, "send_smtp", lambda msg, a=None: sent_msgs.append(msg))

    assert na._has_active_buyer_shortlists() is True
    assert na._seller_cold_held_for_buyers(na.load_state(), NOW) is True

    res = na.send_agent_network_checkins(NOW + timedelta(days=22))
    assert res["sent"] == 1 and len(sent_msgs) == 1 and len(saved) == 1
    assert agent_network.due_checkins(NOW + timedelta(days=23)) == []
