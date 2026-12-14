"""v7.6 regression suite: DNC release, 11-mailbox polish, Live Conversation Mode, stuck-reply & greeting fixes,
budget/free-provider routing, supply < 2.5d trigger, FB/InvestorLift buyer intake, and Skipify CLI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import types

import pytest


ET = timezone(timedelta(hours=-5))
NOW = datetime(2026, 12, 14, 14, 0, tzinfo=ET)


def _seed_dnc(registered: list[str], covered_areas: tuple[str, ...] = ("205", "313", "513", "614", "937")) -> None:
    from engine import national_dnc
    national_dnc.load(registered, NOW.date(), area_codes=covered_areas)


def test_rescrub_hand_send_unlocks_clear_keeps_registered_and_unscrubbed(tmp_path, monkeypatch):
    from engine import free_lead_sourcing as fls, sms_transport
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    _seed_dnc(["6145550199"])
    monkeypatch.setattr(sms_transport, "mode", lambda: "a2p_live")

    hand_rows = [
        {"kind": "listing", "phone": "+16145550101", "street": "101 Maple St", "state": "OH", "hand_send": "national_dnc_unscrubbed"},
        {"kind": "listing", "phone": "+16145550199", "street": "102 Maple St", "state": "OH", "hand_send": "national_dnc_unscrubbed"},
        {"kind": "listing", "phone": "+12165550102", "street": "103 Maple St", "state": "OH", "hand_send": "national_dnc_unscrubbed"},
        {"kind": "buyer", "phone": "+16145550103", "street": "", "state": "OH", "hand_send": "national_dnc_unscrubbed"},
    ]
    q_path = fls.sms_queue_path()
    q_path.parent.mkdir(parents=True, exist_ok=True)
    q_path.write_text(json.dumps({"rows": hand_rows}), encoding="utf-8")

    res = fls.rescrub_hand_send(NOW, area_codes=["614", "937", "513", "313", "205"])
    assert res["released"] == 1
    assert res["registered"] == 1
    assert res["skipped_area"] == 1
    saved = json.loads(q_path.read_text(encoding="utf-8"))["rows"]
    by_phone = {r["phone"]: r for r in saved}
    assert by_phone["+16145550101"].get("pool") is True and "hand_send" not in by_phone["+16145550101"]
    assert by_phone["+16145550199"]["hand_send"] == "national_dnc_registered" and by_phone["+16145550199"]["status"] == "stopped"
    assert by_phone["+12165550102"]["hand_send"] == "national_dnc_unscrubbed"
    assert by_phone["+16145550103"]["hand_send"] == "national_dnc_unscrubbed"


def test_eleven_mailbox_display_names_plain_signatures_and_graceful_sendas(tmp_path):
    from core import mail
    from engine import human_copy as hc

    assert mail.sender_address("maharsh@khatriacquisitions.com") == "Maharsh Khatri <maharsh@khatriacquisitions.com>"

    cases = [
        ("maharsh@khatriacquisitions.com", "Managing Partner | Khatri Acquisitions"),
        ("acquisitions@khatriacquisitions.com", "Acquisitions | Khatri Acquisitions"),
        ("maharsh@khatriinvestments.com", "Acquisitions | Khatri Investments"),
        ("acquisitions@khatriinvestments.com", "Acquisitions Team | Khatri Investments"),
        ("maharsh@khatrimidwest.com", "Acquisitions | Khatri Midwest"),
        ("acquisitions@khatrimidwest.com", "Acquisitions Team | Khatri Midwest"),
        ("pool1@gmail.com", "Maharsh Khatri | Khatri Acquisitions"),
    ]
    for addr, title in cases:
        body = hc.apply_mailbox_signature(
            "Hi Pat,\n\nAre you still considering a cash offer on 100 Elm St?\n\n"
            "Maharsh Khatri, 25 Hillcrest Ave, Montclair, NJ 07042. Reply stop to opt out.",
            addr,
            cold=True,
        )
        assert "Maharsh Khatri" in body
        assert title in body
        assert "Direct: (732) 630-9417" in body
        assert "http" not in body.lower() and "<img" not in body.lower()
        assert body.count("Maharsh Khatri") <= 2

    tok = tmp_path / "token.json"
    tok.write_text('{"scopes": ["https://www.googleapis.com/auth/calendar.events"]}', encoding="utf-8")
    res = mail.sync_gmail_sendas(["khatrimaharsh@gmail.com"], token_path=tok)
    assert res["status"] == "skipped" and "gmail_settings_basic" in res["reason"]


def test_live_session_mode_reserve_and_polling_cadence():
    from engine import ai_negotiator, auto_negotiator, contract_blast, routine_replies, sms_gateway, sms_negotiator
    from scripts import national_autopilot as na

    assert na.AUTO_NEG_EVERY == timedelta(seconds=60)
    assert contract_blast.REPLY_RESERVE == 8
    assert contract_blast.RESERVE_UNTIL_HOUR == 18
    assert contract_blast.reserve_active(NOW) is True
    assert contract_blast.reserve_active(NOW.replace(hour=17, minute=30)) is True
    assert contract_blast.reserve_active(NOW.replace(hour=18, minute=0)) is False
    assert auto_negotiator.P0_P1_FAST_LANE is True
    assert routine_replies.LIVE_FAST_LANE is True
    assert ai_negotiator.LIVE_SESSION_MODE is True
    delay = sms_gateway._reply_delay(live_session=True)
    assert 60 <= delay <= 120
    assert sms_negotiator._is_live_sms([{"direction": "out", "at": NOW - timedelta(minutes=8)}], NOW) is True


def test_safety_guards_greeting_parser_and_buyer_reply_fixes(monkeypatch):
    from engine import ai_negotiator, anthropic_dispo_brain as brain, human_copy as hc, reply_brain as rb, sms_negotiator as sn, text_rules

    assert text_rules.is_reaction("👍") is True
    assert text_rules.is_reaction("Loved “Are you open to an offer?”") is True
    assert text_rules.is_reaction("Ok it empty now") is False

    assert rb.clean_name("Associate Broker") == ""
    assert rb.clean_name("Thanks, Cindy, Associate Broker") == ""
    assert rb.clean_name("Cindy Cindy") == "Cindy"
    assert rb.bare_signature_name("Thanks!\nCindy Smith\nAssociate Broker\nExample Realty") == "Cindy"
    assert hc.first_name("Associate Broker") == "there"

    ok_json, _code, msg_json = ai_negotiator.v9_copy('{"reply": "hi"}', '{"reply": "hi"}')
    assert not ok_json and "raw JSON" in msg_json
    assert ai_negotiator.V10_CLAIMS.search("I am calling you now about 100 Oak St.") is not None
    assert hc.contains_raw_json('{"reply": "hi"}') is True

    from engine import anthropic_client as ac, llm_router
    monkeypatch.setattr(ac, "api_key", lambda: "test-key")
    monkeypatch.setattr(llm_router, "call", lambda *a, **kw: types.SimpleNamespace(text='{"reply": "Calling you now."}', ok=True))
    reply_json = types.SimpleNamespace(
        options=['{"reply": "Calling you now."}'], counter=None, offer_price=None,
        terms=False, packet_email=False, confirm_booking=False, request_booking=False,
        walkthrough_confirmed=False, emailed=False, nudge=False,
    )
    chosen = sn._choose(reply_json, [], {}, NOW, inbound="Are you open to an offer?", deal={"street": "100 Oak Ave", "state": "OH"})
    assert chosen is None or (isinstance(chosen, str) and "{" not in chosen and "calling you now" not in chosen.lower())

    snippet = sn._buyer_fact_snippet({"arv": 185000, "rehab": 35000, "buyer_price": 115000}, "Repairs? Arv?")
    assert "185" in snippet and "35" in snippet

    allen_options = sn._safe_context_fallback(
        {"street": "100 Oak Ave", "state": "OH"},
        {},
        "Ok it empty now",
        [],
        {},
        False,
        NOW,
    )
    assert allen_options and ("empty" in allen_options[0].lower() or "vacant" in allen_options[0].lower()) and "?" in allen_options[0]


def test_budget_cutoff_and_free_provider_routing(monkeypatch):
    from engine import ai_negotiator, anthropic_client as ac, llm_router as lr

    assert ac.CREDITS_EXPIRE == datetime(2026, 12, 17, 18, 30, tzinfo=ac.ET)
    assert ac.CYCLE_START_DAY == 17
    monkeypatch.setenv("AI_MODEL_POLICY", "normal")
    monkeypatch.setenv("AI_DAILY_CAP_USD", "5")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    steps = lr.steps("classify", job="classify", deal=None, priced=False, legacy=())
    assert steps[0][0] == "gemini_free" and steps[1][0] == "groq"

    monkeypatch.setattr(ac, "budget_mode", lambda *a, **k: "normal")
    ok, _code, _reason = ai_negotiator.v13_budget(NOW)
    assert ok is True


def test_supply_trigger_under_2_5_days_and_duet_person_name(monkeypatch):
    from engine import free_lead_sourcing as fls
    from scripts import capacity_orchestrator as co, import_research_pack as irp

    assert co.REFILL_TRIGGER_DAYS == 2.5
    monkeypatch.setattr(co, "ceiling", lambda st, when: 296)
    monkeypatch.setattr(co, "hungry_blitz", lambda now: None)
    plan = co.decide(NOW, {}, eligible=353, st={})
    assert plan["action"] == "refill" and plan["urgent_refill"] is True

    assert irp.person_name("Glover Agency - Pat Agent") == "Pat Agent"
    assert irp.person_name("The Sample Team") == ""
    assert irp.person_name("Pat") == ""
    assert hasattr(fls, "dup_skip_zips")


def test_facebook_and_investorlift_buyer_intake_and_skipify(tmp_path, monkeypatch):
    from agents.enrichment import skiptrace_pipeline as sp
    from engine import buyer_intake, deal_ledger

    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    _seed_dnc(["6145550999"])

    deal_ledger.path().write_text(
        '{"deals": {"deal_market_sample": {"id": "deal_market_sample", "street": "700 Market Ave", "city": "Columbus", "state": "OH", '
        '"zip": "43211", "stage": "UNDER_CONTRACT", "buyer_price": 120000, "beds": 3, "baths": 1, "agent_name": "Alex Agent", '
        '"agent_email": "agent@example.com", "sms_walkthrough_slot": "2026-12-15T14:00:00-05:00"}}}',
        encoding="utf-8",
    )

    sec_inb = types.SimpleNamespace(
        mailbox="primary", folder="inbox", uid=1, message_id="<sec1@fb>", sender="security@facebookmail.com",
        sender_name="Facebook", reply_to="", subject="123456 is your Facebook confirmation code",
        text="Enter this code to confirm your account.", date=NOW, references=[], in_reply_to="",
    )
    assert buyer_intake.detect_source(sec_inb) is None

    fb_inb = types.SimpleNamespace(
        mailbox="primary", folder="inbox", uid=2, message_id="<fb1@fb>", sender="notification@facebookmail.com",
        sender_name="Facebook Marketplace", reply_to="taylor.buyer@example.org",
        subject="New Marketplace message about Columbus off-market property",
        text="Buyer: Taylor Buyer\nEmail: taylor.buyer@example.org\nPhone: (614) 555-0144\n"
             "Hi, is the Columbus house available? Can I confirm a walkthrough Tuesday at 2 PM?",
        date=NOW, references=[], in_reply_to="",
    )
    acct = types.SimpleNamespace(id="primary", email="khatrimaharsh@gmail.com", user="khatrimaharsh@gmail.com", sender_name="Maharsh Khatri")
    io = types.SimpleNamespace(own_addresses=lambda: ["khatrimaharsh@gmail.com"])
    st: dict = {"scheduled_next": 1, "scheduled": []}
    out: dict = {}
    assert buyer_intake.process_inbound(fb_inb, acct=acct, st=st, st_main={}, io=io, now=NOW, out=out) is True
    assert out["buyer_intake"] == 1 and len(st["scheduled"]) == 1
    reply = st["scheduled"][0]
    assert "Confirmed" in reply["body"] and "700 Market" not in reply["body"]
    assert "Direct: (732) 630-9417" in reply["body"]
    assert deal_ledger.doc()["deals"]["deal_market_sample"]["buyers"]["taylor.buyer@example.org"]["source"] == "facebook"

    csv_out, n = sp.skipify_export(city="Columbus", limit=60, out_path=tmp_path / "out.csv")
    assert n == 1 and "700 Market Ave" in csv_out.read_text(encoding="utf-8")

    res_csv = tmp_path / "skipify_res.csv"
    res_csv.write_text(
        "Full Name,Property Address,Property City,Property State,Property Zip,Phone 1,Phone 1 Type,Phone 2,Email 1\n"
        "Jordan Owner,700 Market Ave,Columbus,OH,43211,6145550111,mobile,6145550999,jordan@example.org\n",
        encoding="utf-8",
    )
    imp = sp.skipify_import(res_csv, tag="Market")
    assert imp["rows"] == 1 and imp["dnc_clear"] == 1 and imp["dnc_blocked"] == 1 and imp["deals_matched"] == 1
