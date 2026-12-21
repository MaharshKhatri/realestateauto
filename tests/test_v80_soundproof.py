"""v8.0 ('Soundproof Autonomous Core') regression tests across all 7 workstreams."""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

NOW = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)  # 11:00 AM ET


def _iso_past(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def _seed_deals(tmp_path: Path, monkeypatch, deals: dict) -> Path:
    from engine import deal_ledger, desk_state
    p = tmp_path / "deals_ledger.json"
    p.write_text(json.dumps({"deals": deals}), encoding="utf-8")
    monkeypatch.setattr(deal_ledger, "path", lambda: p)
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path)
    return p


def test_voip_deadlock_filtered_before_slice_and_40021_permanently_skipped(tmp_path: Path, monkeypatch):
    from engine import carrier_lookup, deal_ledger, free_lead_sourcing as fls, sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig

    sdir = tmp_path / "sms_state"
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sms_transport, "root", lambda: sdir)
    monkeypatch.setattr(fls, "sms_queue_path", lambda: sdir / "sms_queue.json")
    deals_data = {
        "d_uc": {
            "id": "d_uc", "street": "2229 Example Ave", "city": "Columbus", "state": "OH", "zip": "43211",
            "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat(), "buyer_price": 103000, "arv": 157500, "rehab": 12500,
            "underwriting": {"flip_max": 120000}, "actions": {
                f"contract-v{i}": {"id": f"contract-v{i}", "kind": "pitch", "to": f"614555010{i}", "status": "pending", "trigger": f"shortlist:{NOW.isoformat()}"}
                for i in range(4)
            },
            "buyers": {f"614555010{i}": {"contact": f"614555010{i}"} for i in range(4)},
        }
    }
    _seed_deals(tmp_path, monkeypatch, deals_data)
    q_rows = [
        {"id": f"contract-v{i}", "deal_id": "d_uc", "phone": f"614555010{i}", "phone10": f"614555010{i}",
         "state": "OH", "city": "Columbus", "zip": "43211", "kind": "pitch",
         "text": f"Columbus OH under contract buyer deal item {i}.", "timezone": "America/New_York"}
        for i in range(4)
    ]
    (sdir / "sms_queue.json").write_text(json.dumps({"rows": q_rows}), encoding="utf-8")
    (sdir / "telnyx_campaign.json").write_text(
        json.dumps({"provisioned": True, "brand_daily_cap": 250, "tmobile_daily_cap": 250, "assigned_numbers": ["+16145550000"], "mps": 10}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", "+16145550000")
    monkeypatch.setenv("SMS_FROM_NUMBER", "+16145550000")

    # Cache indices 0 and 1 as voip, indices 2 and 3 as mobile
    carrier_lookup.record("6145550100", "voip", now=NOW, state_dir=sdir)
    carrier_lookup.record("6145550101", "voip", now=NOW, state_dir=sdir)
    carrier_lookup.record("6145550102", "mobile", now=NOW, state_dir=sdir)
    carrier_lookup.record("6145550103", "mobile", now=NOW, state_dir=sdir)

    sent_to: list[str] = []

    class FakePrimary:
        def send_sms(self, *, to, from_number, body, idempotency_key):
            sent_to.append(deal_ledger.digits(to))
            return SimpleNamespace(provider="telnyx", message_id="msg-" + idempotency_key, status="sent")

    clk = [NOW]

    def _adv_sleep(s: float) -> None:
        clk[0] = clk[0] + timedelta(seconds=float(s) + 0.05)

    gw = SMSGateway(SMSGatewayConfig(state_dir=sdir, default_from_number="+16145550000", recipient_daily_cap=10, sender_daily_cap=250),
                    primary=FakePrimary(), clock=lambda: clk[0])
    for i in range(4):
        p = f"+1614555010{i}"
        with gw.ledger._db() as con:
            con.execute("INSERT OR REPLACE INTO consent(phone, sms_permitted, consent_source, timezone, updated_at) VALUES (?,?,?,?,?)",
                        (p, 1, "seed", "America/New_York", NOW.isoformat()))
    monkeypatch.setattr(sms_transport, "campaign_limits", lambda gate: (250, 10))
    monkeypatch.setattr(sms_transport, "DESK_PITCHES_LIVE", True)
    monkeypatch.setattr(sms_transport, "_closed_thread_streets", lambda: set())

    rep = sms_transport._live_tick(NOW, gw, limit=2, sleep=_adv_sleep)
    assert rep["sent"] == 2
    assert set(sent_to) == {"+16145550102", "+16145550103"}

    # Telnyx 40021 webhook/complete permanently suppresses, records voip, and marks ledger skipped_voip
    sms_transport.delivery({
        "data": {
            "event_type": "message.finalized",
            "payload": {
                "id": "msg-x",
                "from": {"phone_number": "+16145550000"},
                "to": [{"phone_number": "+16145550102", "status": "delivery_failed"}],
                "errors": [{"code": "40021"}],
            },
        }
    }, gw)
    assert gw.ledger.is_suppressed("6145550102")
    assert carrier_lookup.cached("6145550102", NOW, sdir) == "voip"
    saved = deal_ledger.doc()["deals"]["d_uc"]["actions"]["contract-v2"]
    assert saved["status"] == "skipped_voip"


def test_desk_pitch_rows_loads_ledger_once_and_breaks_at_desk_limit(tmp_path: Path, monkeypatch):
    from engine import carrier_lookup, deal_ledger, free_lead_sourcing as fls, sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig

    sdir = tmp_path / "sms_state"
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sms_transport, "root", lambda: sdir)
    monkeypatch.setattr(fls, "sms_queue_path", lambda: sdir / "sms_queue.json")

    actions = {
        f"p-{i}": {"id": f"p-{i}", "kind": "pitch", "to": f"6145552{i:03d}", "status": "pending", "trigger": f"shortlist:{NOW.isoformat()}"}
        for i in range(40)
    }
    _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {"id": "d_uc", "street": "2229 Example Ave", "city": "Columbus", "state": "OH", "zip": "43211",
                 "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat(), "buyer_price": 103000, "arv": 157500, "rehab": 12500,
                 "underwriting": {"flip_max": 120000}, "actions": actions, "buyers": {f"6145552{i:03d}": {"contact": f"6145552{i:03d}"} for i in range(40)}}
    })
    q_rows = [
        {"id": f"p-{i}", "deal_id": "d_uc", "phone": f"6145552{i:03d}", "phone10": f"6145552{i:03d}",
         "state": "OH", "city": "Columbus", "zip": "43211", "kind": "pitch",
         "text": f"Columbus OH cash buyer deal #{i}.", "timezone": "America/New_York"}
        for i in range(40)
    ]
    (sdir / "sms_queue.json").write_text(json.dumps({"rows": q_rows}), encoding="utf-8")

    gw = SMSGateway(SMSGatewayConfig(state_dir=sdir))
    for i in range(40):
        with gw.ledger._db() as con:
            con.execute("INSERT OR REPLACE INTO consent(phone, sms_permitted, consent_source, timezone, updated_at) VALUES (?,?,?,?,?)",
                        (f"+16145552{i:03d}", 1, "seed", "America/New_York", NOW.isoformat()))
        carrier_lookup.record(f"6145552{i:03d}", "mobile", now=NOW, state_dir=sdir)

    orig_doc = deal_ledger.doc
    calls = {"n": 0}

    def counted_doc():
        calls["n"] += 1
        return orig_doc()

    monkeypatch.setattr(deal_ledger, "doc", counted_doc)
    monkeypatch.setattr(sms_transport, "_closed_thread_streets", lambda: set())
    fresh, _bumps = sms_transport._program_rows(NOW, gw, desk_limit=6)
    assert len(fresh) == 6
    assert calls["n"] <= 2


def test_cold_sms_spillover_releases_capacity_when_mobile_buyers_under_10(tmp_path: Path, monkeypatch):
    from engine import free_lead_sourcing as fls, sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig

    sdir = tmp_path / "sms_state"
    sdir.mkdir(parents=True, exist_ok=True)
    _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {"id": "d_uc", "street": "100 Sample St", "city": "Columbus", "state": "OH", "stage": "UNDER_CONTRACT", "accepted_at": NOW.isoformat()}
    })
    (sdir / "telnyx_campaign.json").write_text(json.dumps({"brand_daily_cap": 250, "tmobile_daily_cap": 250}), encoding="utf-8")
    monkeypatch.setattr(sms_transport, "root", lambda: sdir)
    monkeypatch.setattr(sms_transport, "DESK_PITCHES_LIVE", True)
    monkeypatch.setattr(sms_transport, "campaign_limits", lambda c: (250, 250))
    monkeypatch.setattr(sms_transport, "_desk_pitch_rows", lambda nw, cool, att, ds: [
        ({"phone": "+16145559002", "state": "OH", "kind": "buyer", "deal_id": "d_uc"}, "buyer-q", "UC deal msg", "America/New_York", None)
    ])
    monkeypatch.setattr(fls, "sms_queue_rows", lambda pending_only=False: [
        {"phone": "+16145559001", "state": "OH", "city": "Columbus", "zip": "43211", "street": "99 Cold Rd",
         "agent_name": "Jordan Example", "kind": "listing", "pool": "telnyx", "timezone": "America/New_York", "hand_send": None}
    ])
    gw = SMSGateway(SMSGatewayConfig(state_dir=sdir))
    for p in ("+16145559001", "+16145559002"):
        with gw.ledger._db() as con:
            con.execute("INSERT OR REPLACE INTO consent(phone, sms_permitted, consent_source, timezone, updated_at) VALUES (?,?,?,?,?)",
                        (p, 1, "seed", "America/New_York", NOW.isoformat()))
    fresh, _ = sms_transport._program_rows(NOW, gw)
    keys = [r[1] for r in fresh]
    assert keys[0] == "buyer-q"
    assert len(keys) == 2  # cold seller listing released behind the <10 mobile buyer pitch


def test_spam_filter_junk_greetings_zip_dedup_and_stale_lock_ttl(tmp_path: Path, monkeypatch):
    from engine import anthropic_dispo_brain, human_copy, reply_brain, sms_copy, text_rules
    from scripts import capacity_orchestrator

    assert text_rules.is_non_re_spam("Hi! Open enrollment for PPO health insurance ends Friday, reply STOP")
    assert text_rules.is_non_re_spam("Check your 2027 Medicare Advantage coverage options today")
    assert not text_rules.is_non_re_spam("Seller wants $95,000 for 2229 Hamilton Ave listing")

    assert sms_copy.buyer_market({"market": "Columbus, OH", "zips": ["43207", "43207"]}) == "Columbus 43207"
    for junk in ("Image", "Sent", "Maharsh", "Khatri", "Unverified", "Associate", "Broker", "Realtor", "Team", "Office", "LLC", "Inc"):
        assert human_copy.first_name(junk, fallback="there") == "there"
        assert reply_brain.clean_name(junk) == ""
        assert sms_copy.first_name({"name": junk}) == ""
        assert human_copy.sanitize_greeting(f"Hi {junk},\n\nChecking in.") == "Hi there,\n\nChecking in."

    src_brain = (ROOT / "engine" / "anthropic_dispo_brain.py").read_text(encoding="utf-8")
    assert "coordinating a possible local investment opportunity" not in src_brain

    lock = tmp_path / ".sms-refill.lock"
    lock.write_text("stale", encoding="utf-8")
    stale_ts = (NOW - timedelta(minutes=35)).timestamp()
    os.utime(lock, (stale_ts, stale_ts))
    assert capacity_orchestrator._clear_stale_sms_lock(lock, NOW) is True
    assert not lock.exists()


def test_v3_calibration_already_answered_attribution_and_ban_robotic_fallback():
    from engine import ai_negotiator, ai_spend, auto_negotiator, reply_brain

    assert "opus" in ai_spend.SOURCES

    # Safe non-binding clarification passes V3 at 0.58; binding priced offer requires >= 0.70
    non_binding = {
        "decision": {"action": "SEND_PRICE_FREE_REPLY", "confidence": 0.58, "escalation_tag": "NONE", "reasoning_short": "clarify"},
        "reply": {"send": True, "body": "Hi Jordan,\n\nIs the basement dry and are mechanicals updated?"},
    }
    priced_offer = {
        "decision": {"action": "SEND_OPENING", "confidence": 0.65, "escalation_tag": "NONE", "reasoning_short": "offer"},
        "reply": {"send": True, "body": "Hi Jordan,\n\nI could offer {OPENING} cash as-is."},
    }
    assert ai_negotiator.v3_confidence(non_binding)[0] is True
    assert ai_negotiator.v3_confidence(priced_offer)[0] is False
    priced_offer["decision"]["confidence"] = 0.72
    assert ai_negotiator.v3_confidence(priced_offer)[0] is True

    inb = auto_negotiator.Inbound(
        mailbox="primary", folder="inbox", uid=1, message_id="<m1@x>", sender="a@example.com",
        sender_name="Jordan Example", subject="Re: 100 Main St", date=NOW, text="What is your offer?"
    )
    payload = ai_negotiator.user_payload(
        {"answered_facts": {"occupancy": "vacant", "price_floor": 75000},
         "listing": {"photos_online": True},
         "state_rules": {"state": "MI", "price_free_only": False, "buyer_marketing": "buy_box_only"}},
        [{"from": "them", "date": "2026-12-15 10:00 ET", "text": "Vacant, seller needs $75k"}],
        inb,
        "What is your offer?",
    )
    assert "ALREADY_ANSWERED_IN_THREAD" in payload
    assert "occupancy=vacant" in payload
    assert "STATE_RULES" in payload and "MI / buy_box_only" in payload

    assert "where the seller lands" not in ai_negotiator.safe_next_step("What is your offer? I do not see an offer.")
    assert "where the seller lands" not in ai_negotiator.safe_next_step("Please send proof of funds and a written offer.")
    assert callable(reply_brain.write)


def test_stale_pitch_reap_unstarves_blast_and_active_deal_exempts_cold_cap(tmp_path: Path, monkeypatch):
    from engine import buyer_shortlist, conversation, deal_ledger

    monkeypatch.setattr(conversation, "ENABLED", True)

    _seed_deals(tmp_path, monkeypatch, {
        "d_uc": {
            "id": "d_uc", "street": "2229 Hamilton Ave", "city": "Columbus", "state": "OH", "zip": "43211",
            "stage": "UNDER_CONTRACT", "accepted_at": _iso_past(10),
            "shortlist": {"buyers": [{"id": "b@example.com", "points": 90}], "blast_attempted": ["b@example.com"]},
            "shortlist_blast_at": _iso_past(6),
            "actions": {
                "stale-1": {"id": "stale-1", "kind": "pitch", "to": "b@example.com", "status": "pending", "trigger": f"shortlist:{_iso_past(5)}"},
            },
        }
    })
    d = deal_ledger.doc()["deals"]["d_uc"]
    assert buyer_shortlist.blast_due_for(d, NOW) is True
    assert d["actions"]["stale-1"]["status"] == "expired"
    assert "b@example.com" not in d["shortlist"]["blast_attempted"]

    # Active UNDER_CONTRACT deal exempts buyer_pitch from cold_cap
    convo_db = tmp_path / "convo.db"
    monkeypatch.setattr(conversation, "db_path", lambda: convo_db)
    for i in range(4):
        conversation.record("buyer1@example.com", channel="email", direction="out", kind="buyer_pitch",
                            street=f"Other Deal {i}", text=f"Deal {i}", ts=NOW - timedelta(days=10 + i), automated=True)
    dec_uc = conversation.may_send("buyer1@example.com", "email", "buyer_pitch",
                                   "Columbus OH deal under contract.", "2229 Hamilton Ave", now=NOW)
    assert dec_uc.ok is True
    dec_cold = conversation.may_send("buyer1@example.com", "email", "buyer_pitch",
                                     "Random cold pitch.", "999 Unknown Rd", now=NOW)
    assert dec_cold.ok is False and dec_cold.reason == "cold_cap"


def test_rental_viability_passes_section8_while_blocking_negative_spread():
    from engine import deal_underwriting as du

    fullerton = {
        "street": "2545 Fullerton St", "city": "Detroit", "state": "MI", "zip": "48238",
        "buyer_price": 49000, "facts": {"price_floor": 41000, "monthly_rent": 1250},
        "underwriting": {"flip_max": 32800, "rental_max": 58000, "hud_fmr": 1250, "net_spread": 8000},
    }
    ok_f, why_f = du.is_viable_for_buyer_blast(fullerton)
    assert ok_f is True and why_f == "rental_viable"

    haverhill = {
        "street": "3709 Haverhill St", "city": "Detroit", "state": "MI", "zip": "48224",
        "status": "BUYER_HUNT", "buyer_price": 43000, "expected_spread": -12000,
        "facts": {"price_floor": 55000},
        "underwriting": {"flip_max": 50000, "rental_max": 48000, "net_spread": -5000},
    }
    ok_h, why_h = du.is_viable_for_buyer_blast(haverhill)
    assert ok_h is False and why_h == "negative_spread"


def test_hamilton_canonical_lock_and_multi_property_portfolio_gold_guard(tmp_path: Path, monkeypatch):
    from engine import contract_blast, deal_ledger, dispo_launch, sms_negotiator

    monkeypatch.setattr(dispo_launch, "dispo_dir", lambda: tmp_path / "dispo")
    drifted = {
        "id": "290edd3f", "street": "2229 Hamilton Ave", "city": "Columbus", "state": "OH", "zip": "43211",
        "stage": "UNDER_CONTRACT", "beds": 3, "baths": 1, "sqft": 1200, "buyer_price": 110000,
        "contract_price": 95000, "arv": 157500, "rehab": 12500, "facts": {"price_floor": 95000},
    }
    sms_text = sms_negotiator.under_contract_buyer_pitch(drifted, terms=True)
    assert "$103,000" in sms_text and "$110,000" not in sms_text
    cb_sms = contract_blast.sms_body(drifted, NOW)
    assert "$103,000" in cb_sms and "$110,000" not in cb_sms
    pack = dispo_launch.build_launch_pack(drifted, deal_key="290edd3f", now=NOW, write_files=True)
    sheet = (tmp_path / "dispo" / "2229_hamilton_ave_columbus_oh_43211_sheet.html").read_text(encoding="utf-8")
    assert "$103,000" in sheet and "2 bd / 1 ba" in sheet and "Columbus, OH" in pack["market"]

    # Multi-property floor guard (> 2.5x ask)
    pg_deal = {"id": "m1", "street": "1316 Maryland Ave", "state": "OH", "ask": 139000, "stage": "INQUIRY", "facts": {}, "buyers": {}}
    deal_ledger.apply_message(pg_deal, who="agent@example.com", role="seller",
                              text="The owner will take $789,000 for the whole package.", message_id="<pg-1>", now=NOW)
    assert "price_floor" not in pg_deal["facts"]
    assert pg_deal["facts"]["portfolio_price_floor"] == 789000
    assert pg_deal.get("portfolio_gold") is True
    assert "PORTFOLIO_GOLD" in pg_deal.get("tags", [])


def test_salvage_wall_cap_single_queue_load_and_watchdog_invariants(tmp_path: Path, monkeypatch):
    from engine import conversation, salvage, watchdog_invariants

    # Single queue load & wall cap
    load_calls = {"n": 0}
    monkeypatch.setattr(salvage, "_build_email_ctx", lambda: (load_calls.__setitem__("n", load_calls["n"] + 1) or {"na": None, "st": {}, "io": None, "idx": None}))
    monkeypatch.setattr(conversation, "may_send", lambda *a, **kw: conversation.Decision(True, "ok"))
    monkeypatch.setattr(salvage, "sent_today", lambda now: 0)
    monkeypatch.setattr(salvage, "_cached_email_blocked", lambda t, ctx: "")

    rows = [
        salvage.Thread(person=f"e:{i}@x.com", prop=f"{i} main st", contact=f"e:{i}@x.com", channel="email",
                       mailbox="primary", first_name="Pat", verdict="SALVAGE", score=90 - i, text=f"Hi Pat,\n\nQuick question {i}?",
                       events=[{"direction": "in", "contact": f"e:{i}@x.com", "channel": "email", "mailbox": "primary",
                                "_ts": NOW - timedelta(hours=3), "message_id": f"<m{i}>", "facts": {}, "questions": [], "asked": [],
                                "numbers": [], "status": "", "annoyed": False, "kind": "", "automated": False, "text": "Hi"}],
                       state="OH")
        for i in range(5)
    ]

    # Trigger 120s/wall cap after first simulated slow send
    def slow_deliver(_t, _now):
        time.sleep(0.03)
        return ""

    monkeypatch.setattr(conversation, "mark_salvaged", lambda *a, **kw: None)
    rep = salvage.send(rows, NOW, limit=10, deliver=slow_deliver, sleep=lambda _s: None, max_seconds=0.02)
    assert len(rep["sent"]) == 1 and rep["rolled"] == 4
    assert salvage.HOOK_MAX_SENDS == 10 and salvage.HOOK_WALL_SECONDS == 120.0

    # Hourly invariant alarms
    orch_p = tmp_path / "orchestrator_status.json"
    orch_p.write_text(json.dumps({"supply": {"days": 1.1, "eligible": 90}, "last_refill": {"provider": "robots"}}), encoding="utf-8")
    sms_db = tmp_path / "sms_compliance.db"
    import sqlite3
    con = sqlite3.connect(sms_db)
    con.execute("CREATE TABLE desk_sms(id TEXT, phone TEXT, from_number TEXT, day TEXT, at REAL, parts INTEGER, status TEXT, provider_id TEXT)")
    con.execute("INSERT INTO desk_sms VALUES ('s1', '6145550101', '+1', '2026-12-15', 0, 2, 'sent', 'p1')")
    con.commit()
    con.close()
    noon_now = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)  # 1:00 PM ET
    probs = watchdog_invariants.evaluate_hourly_invariants(
        noon_now,
        root=tmp_path,
        orchestrator_path=orch_p,
        sms_db_path=sms_db,
        spend_summary={"replies_by_source": {"rules": 6, "sonnet": 4}, "model_policy": "normal", "today_usd": 2.0, "daily_cap_usd": 10.0},
    )
    keys = {k for k, _ in probs}
    assert {"sms-low-noon", "rules-overuse", "supply-low-1d5"} <= keys


def test_detroit_leaderboard_feeder_and_live_vm_smoke_test(tmp_path: Path, monkeypatch):
    import enrich_buyers as eb
    import live_vm_smoke_test as smoke

    csv_p = tmp_path / "buyer_leaderboard_20261215.csv"
    with csv_p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["rank", "entity", "buys", "median", "min", "max", "top_zips", "focus_zips", "latest_buy",
                    "mailing_city", "mailing_state", "nj_flag", "bulk_buys", "dual_side_blight",
                    "dual_parcels", "dual_tickets", "dual_dollars", "name_variants"])
        w.writerow([1, "Motor City Holdings LLC", 5, 42000, 28000, 65000, "48205:3; 48227:2", "48205,48227", "2026-11-20",
                    "Detroit", "MI", "NO", 0, "NO", 0, 0, 0, 1])
    reg_p = tmp_path / "verified_buyers.json"
    reg_p.write_text(json.dumps({"buyers": []}), encoding="utf-8")
    monkeypatch.setattr(eb.irp, "run_lock", lambda **kw: __import__("contextlib").nullcontext())
    monkeypatch.setattr(eb, "registry_lock", lambda **kw: __import__("contextlib").nullcontext())
    res = eb.sync_detroit_leaderboard_buyers(NOW, csv_path=csv_p, registry_path=reg_p)
    assert res["added"] == 1
    assert json.loads(reg_p.read_text())["buyers"][0]["name"] == "Motor City Holdings LLC"

    # Smoke script invariants pass cleanly when sub-checks succeed and fail when ai_attribution fails
    ok_ai, info_ai = smoke._check_ai_attribution()
    assert ok_ai is True and info_ai["opus_in_sources"] is True and info_ai["reply_brain_propagates_src"] is True
    ok_ham, info_ham = smoke._check_hamilton_canonical()
    assert info_ham["buyer_price"] == 103000 and info_ham["beds"] == 2


def test_workstream5_gemini_grounded_discovery_and_open_data_feeder(tmp_path: Path, monkeypatch):
    from engine import anthropic_client as ac, contact_enrichment as ce, free_lead_sourcing as fls, listing_waterfall as lw, llm_router

    # 1. Paid Tier 1 Gemini Search Grounding upstream discovery
    monkeypatch.setattr(ac, "gemini_paid_tier1", lambda: True)
    monkeypatch.setattr(ac, "gemini_paid_room", lambda _now=None: 8.5)
    monkeypatch.setenv("GEMINI_API_KEY", "offline-test-key")
    monkeypatch.setattr(fls, "_cached", lambda *_a, **_kw: None)
    monkeypatch.setattr(fls, "_store", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        llm_router,
        "gemini_search_grounding",
        lambda *a, **kw: {
            "text": json.dumps([
                {
                    "street": "1412 Linden Ave", "city": "Columbus", "state": "OH", "zip": "43211",
                    "ask": 95000, "beds": 3, "baths": 1, "sqft": 1150, "year_built": 1950,
                    "dom": 92, "price_cut": True, "url": "https://example.com/1412-linden",
                    "agent_name": "Jane Doe", "agent_email": "jane@example.com",
                    "agent_phone": "6145559999", "brokerage": "Central Ohio Realty",
                    "description": "Handyman special fixer upper",
                }
            ])
        },
    )
    stats: dict[str, int] = {}
    found = lw.gemini_grounded_listings(
        {"key": "columbus", "label": "Columbus, OH", "state": "OH", "county_fips": "39049", "county": "Franklin"},
        {"price_min": 30000, "price_max": 220000, "min_dom": 45},
        zip_code="43211",
        now=NOW,
        limit=5,
        stats=stats,
    )
    assert len(found) == 1
    assert found[0]["zip"] == "43211" and found[0]["ask"] == 95000
    assert found[0]["raw"]["source"] == "gemini_grounded_waterfall"
    assert stats["waterfall_gemini_raw"] == 1

    # 2. Midwest open-data off-market distress feeder ($0 API keys)
    det_csv = tmp_path / "detroit_distress.csv"
    with det_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["address", "zip", "owner_kind", "owner_name", "track", "market_value", "floor_area", "year_built", "parcel_id", "reasons"])
        w.writerow(["4100 Chalmers St", "48215", "LLC", "Motor City Fixers LLC", "REHAB", "52000", "1100", "1942", "21055511", "tax_delinquent"])

    fake_ctx = SimpleNamespace(street_seen=lambda _cand: False)
    monkeypatch.setattr(fls, "_context", lambda _live=True: fake_ctx)
    monkeypatch.setattr(fls, "_seen_sets", lambda _ctx: {"streets": set(), "emails": set(), "mailed": set(), "phones_stop": set(), "bounced": set(), "dnc": set()})
    monkeypatch.setattr(fls, "_hold_lists", lambda: {"deal_hold": [], "deal_skip": [], "partner_hold": [], "partner_skip": []})
    monkeypatch.setattr(fls, "buyer_density", lambda refresh=False: {"48215": 12})
    monkeypatch.setattr(ce, "find_company_contact", lambda *_a, **_kw: {"email": "deals@motorcityfixers.example", "phone": "3135558888", "source": "direct_httpx"})
    monkeypatch.setattr(fls, "verify_email", lambda _e: fls.SAFE)
    monkeypatch.setattr(fls, "gated_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(fls, "eligible_refusal", lambda _why: True)
    appended: list[dict] = []
    monkeypatch.setattr(fls, "append_items", lambda items, queue="deals", hold=False: (appended.extend(items) or {"added": len(items)}))

    rep = fls.ingest_open_data_distress_supply(
        NOW,
        max_new=5,
        run_engines=False,
        csv_overrides={"detroit": det_csv, "cleveland": tmp_path / "no_cle.csv", "indy": tmp_path / "no_indy.csv"},
    )
    assert rep["ingested"] == 1 and rep["detroit"] == 1 and rep["errors"] == []
    assert appended and appended[0]["zip"] == "48215"
