"""The 24/7 capacity orchestrator, the /desk page, ops-mail routing and the phone-push filter (2026-12-04)."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import capacity_orchestrator as co  # noqa: E402

from engine import push_notify  # noqa: E402

na = co.na


@pytest.fixture
def world(tmp_path, monkeypatch):
    accounts = [na.Account("primary", "o@gmail.com", "pw", True), na.Account("pool5", "seat@seats.example.test", "pw")]
    monkeypatch.setattr(na, "load_accounts", lambda: accounts)
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 20 if a.primary else 9)
    monkeypatch.setattr(na, "pause_active", lambda st, now, acct="primary": None)
    monkeypatch.setattr(co, "DIRECTIVES_PATH", tmp_path / "priority_directives.json")
    monkeypatch.setattr(co, "ROOT", tmp_path)
    monkeypatch.setattr(co, "STATUS_PATH", tmp_path / "state" / "orchestrator_status.json")   # v8.2.18: never the real status file
    (tmp_path / "state").mkdir()
    return tmp_path


def at(hour, minute=0, day=4):
    return datetime(2026, 12, day, hour, minute, tzinfo=co.ET)


def test_shifts():
    assert [co.shift(at(h, m)) for h, m in ((20, 0), (3, 0), (7, 59), (8, 15), (8, 30), (19, 29), (19, 45))] == \
        ["DAY", "NIGHT", "NIGHT", "DAY", "DAY", "DAY", "DAY"]


def test_refill_targets_follow_day_and_night_capacity(world, monkeypatch):
    assert co.night_target({}, at(22)) == 600
    monkeypatch.setattr(na,"account_cap",lambda a,st,now:200 if a.primary else 110)
    assert co.night_target({},at(22)) == 930          # v6.2c-2: 3 sending days of fresh leads (3 x 310; was 2.5 x = 775)
    assert co.next_send_day(at(22,day=5)).weekday() == 0


@pytest.mark.parametrize("at_time",[(9,0),(19,45),(8,15),(23,0)])
def test_understock_never_idles_even_when_one_source_is_cooling_down(world,at_time):
    now=at(*at_time)
    status={}
    co._record_refill(status,{"appended":0,"provider":"rate_limited"},now)
    plan=co.decide(now,status,eligible=1,st={})
    assert plan["action"]=="refill"
    assert plan["target"] >= 200
    assert co.decide(at(9),{},eligible=600,st={})["action"]=="idle"


def test_a_blitz_uses_the_directive_runner_and_falls_back_while_it_has_no_run_flag(monkeypatch):
    calls = []

    def fake(args, seconds):
        calls.append(args)
        return {"step": args[0], "exit": 2 if args[:2] == ["-m", "engine.priority_directives"] else 0}

    monkeypatch.setattr(co, "_run", fake)
    assert len(co.blitz_round("columbus")) == 3 and calls[0] == ["-m", "engine.priority_directives", "--run"]
    calls.clear()
    monkeypatch.setattr(co, "_run", lambda args, seconds: calls.append(args) or {"step": args[0], "exit": 0})
    assert len(co.blitz_round("columbus")) == 1 and len(calls) == 1


def test_a_hungry_buyer_blitz_goes_before_seller_sourcing_and_never_starves_it(world):
    co.DIRECTIVES_PATH.write_text(json.dumps({"directives": [{"type": "P1_BUYER_BLITZ", "market": "Columbus, OH", "zip": "43206"}]}))
    (world / "state" / "verified_buyers.json").write_text(json.dumps({"buyers": [{"email": "b@x.test", "box": "43206", "market": "Columbus"}] * 3}))
    plan = co.decide(at(11), {}, eligible=0, st={})
    assert (plan["mode"], plan["action"], plan["blitz"]["matched"]) == ("P1_BUYER_BLITZ", "buyer_blitz", 3)
    between = co.decide(at(11), {"last_blitz_at": na.utc_iso(at(10, 30))}, eligible=0, st={})
    assert (between["action"], between["mode"], between["blitz"]["matched"]) == ("refill", "P3_TOP_UP", 3)
    (world / "state" / "verified_buyers.json").write_text(json.dumps({"buyers": [{"email": "b@x.test", "box": "43206"}] * 5}))
    assert co.decide(at(11), {}, eligible=0, st={})["action"] == "refill"                                 # enough buyers now
    co.DIRECTIVES_PATH.write_text(json.dumps([{"type": "P1_BUYER_BLITZ", "zip": "43206", "status": "done"}]))
    assert co.blitz_directives(json.loads(co.DIRECTIVES_PATH.read_text())) == []


def test_low_verifier_credits_mail_one_ops_note_a_day(world, monkeypatch):
    sent = []
    monkeypatch.setattr(na, "mail_self", lambda s, b: sent.append(s))
    status = {}
    assert co.credit_alert(status, {"emailable": 60.0, "millionverifier": 0.0, "known_total": 60.0}, at(9))
    assert not co.credit_alert(status, {"known_total": 60.0}, at(12))
    assert not co.credit_alert({}, {"known_total": 500.0}, at(9))
    assert sent == []


def test_ops_mail_goes_to_the_ops_mailbox_from_that_mailbox(monkeypatch):
    accounts = [na.Account("primary", "me@gmail.com", "pw", True), na.Account("pool6", "ops@seats.example.test", "pw2")]
    monkeypatch.setattr(na, "load_accounts", lambda: accounts)
    monkeypatch.setenv("OPS_MAIL_TO", "ops@seats.example.test")
    sent = []
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: sent.append((msg["From"], msg["To"], account.id if account else "primary")))
    na.mail_self("[AUTOPILOT-WARN] test", "body")
    assert sent == []


def test_the_watchdog_signs_in_as_the_ops_mailbox_when_it_has_its_password(monkeypatch):
    from core import mail

    monkeypatch.setenv("SMTP_USER", "me@example.test")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "primary")
    monkeypatch.setenv("POOL_SMTP_6_USER", "ops@seats.example.test")
    monkeypatch.setenv("POOL_SMTP_6_PASS", "ab cd")
    monkeypatch.setenv("OPS_MAIL_TO", "ops@seats.example.test")
    assert mail.ops_credentials() == ("ops@seats.example.test", "abcd", "ops@seats.example.test")
    monkeypatch.setenv("OPS_MAIL_TO", "other@example.test")
    assert mail.ops_credentials() == ("me@example.test", "primary", "other@example.test")
    monkeypatch.delenv("OPS_MAIL_TO")
    assert mail.ops_credentials() == ("me@example.test", "primary", "me@example.test")


def test_phone_pushes_are_limited_to_the_three_kinds(monkeypatch):
    monkeypatch.setenv("WHOLESALE_PUSH_ONLY", "ready_to_sign,call_required,10dlc")
    assert push_notify.allowed("ready_to_sign") and push_notify.allowed("10dlc") and push_notify.allowed("call_required")
    assert not push_notify.allowed(None) and not push_notify.allowed("hot_reply")
    monkeypatch.delenv("WHOLESALE_PUSH_ONLY")
    assert push_notify.allowed(None)


def test_the_push_filter_is_read_from_the_env_file_in_a_process_that_never_loaded_it(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "load_dotenv", lambda *a: os.environ.setdefault("WHOLESALE_PUSH_ONLY", "10dlc"))
    monkeypatch.setenv("WHOLESALE_PUSH_ONLY", "x")        # so monkeypatch removes what the stand-in adds
    monkeypatch.delenv("WHOLESALE_PUSH_ONLY")
    assert not push_notify.allowed(None) and push_notify.allowed("10dlc")


def test_high_spread_needs_ten_thousand_between_buyer_max_and_their_price():
    from engine import ai_negotiator as ai

    ladder = ai.Ladder(True, "", buyer_max=120_000, ask=125_000.0)
    assert ai.high_spread(ai.Derived(ladder, their_price=100_000))
    assert not ai.high_spread(ai.Derived(ladder, their_price=115_000))
    assert not ai.high_spread(ai.Derived(ai.Ladder(False, "", buyer_max=0)))


def test_the_verifier_order_can_be_set_to_mev_campaignkit_emailable(monkeypatch):
    from engine import email_verifier as ev

    monkeypatch.setenv("EMAIL_VERIFY_ORDER", "myemailverifier,campaignkit,emailable")
    assert [n for n, _e, _f in ev.providers()] == [ev.MEV, "campaignkit", "emailable", "millionverifier"]
    monkeypatch.delenv("EMAIL_VERIFY_ORDER")
    assert ev.providers() == ev.PROVIDERS


def test_desk_needs_the_token_and_shows_no_full_phone_or_email(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from engine import desk

    token = "t" * 40
    monkeypatch.setenv("DESK_TOKEN", token)
    fake = {"now": at(9), "mode": "P2_SEND", "shift": "DAY", "orch": {"eligible": 12, "target": 154}, "boxes": [], "recent_sent": [],
            "received": [], "pending": [{"id": 1, "scenario": "PRICE_FLOOR", "street": "123 Oak St", "mailbox": "pool1"}], "pending_count": 1,
            "active": [], "sms": {"campaign": {"status": "MNO_PENDING"}, "inbound": [("2026-12-04T09:00:00+00:00", "+15550001234", "hi <b>")],
                                  "outbound": {}, "queued": 0}, "queue": 5, "partners": 1, "held": 2, "buyers": 3}
    monkeypatch.setattr(desk, "snapshot", lambda now=None: fake)
    app = FastAPI()
    desk.install_desk(app)
    client = TestClient(app)
    assert client.get("/desk").status_code == 401 and client.get("/desk?token=wrong").status_code == 401
    ok = client.get(f"/desk?token={token}")
    assert ok.status_code == 200 and "…1234" in ok.text and "5550001234" not in ok.text and "&lt;b&gt;" in ok.text
    assert ok.headers["cache-control"] == "no-store"
    assert client.get("/desk", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    monkeypatch.setenv("DESK_TOKEN", "short")
    assert client.get("/desk?token=short").status_code == 401



@pytest.mark.parametrize("research_down", [False, True])
def test_refill_counts_verified_inbox_appends_when_free_sources_add_zero(monkeypatch, research_down):
    from contextlib import nullcontext
    from engine import anthropic_dispo_brain as brain, free_lead_sourcing as fls, research_inbox
    monkeypatch.setattr(fls, "_refill_lock", lambda: nullcontext(True))
    monkeypatch.setattr(fls, "_context", lambda live: object())
    monkeypatch.setattr(fls, "refill", lambda *a, **k: {"appended":0, "eligible_after":22})
    def research(now):
        if research_down:
            raise TimeoutError("search unavailable")
        return {"staged":5}  # staged candidates are not appends
    monkeypatch.setattr(brain, "refill_market", research)
    monkeypatch.setattr(research_inbox, "process_inbox", lambda *a, **k: {"appended_deals":2, "appended_partners":1})
    monkeypatch.setattr(fls, "eligible_depth", lambda *args: 24)
    monkeypatch.setattr(fls, "rerank", lambda now: {"reranked":0})
    now = datetime(2026,12,7,12,tzinfo=co.ET)
    counts = co.refill_once(now,440,40,300)
    status = {}
    co._record_refill(status,counts,now)
    assert (counts["appended_deals"], counts["appended_partners"], counts["appended"], counts["eligible_after"]) == (2,1,3,24)
    assert status["last_refill"]["appended"] == 3 and "refill_wait_until" not in status
    assert ("deep_research_error" in counts) == research_down


def test_v60_a_metro_under_its_buyer_target_gets_a_quick_round_every_cycle(world, monkeypatch):
    import enrich_buyers
    # This scheduling test must not fetch live Detroit records or write the real registry.
    monkeypatch.setattr(enrich_buyers, "sync_detroit_leaderboard_buyers", lambda *a, **kw: {})
    calls = []
    monkeypatch.setattr(co, "_run", lambda args, seconds: calls.append((args, seconds)) or {"step": args[0], "exit": 0})
    monkeypatch.setattr(co, "metro_shortfall", lambda now: [{"metro": "Columbus", "state": "OH", "have": 3, "target": 10, "hunting": []}])
    monkeypatch.setattr(co, "eligible_now", lambda now, target: 10_000)
    monkeypatch.setattr(co, "partners_now", lambda now, target=co.PARTNER_TARGET: 10_000)
    from engine import sms_transport
    monkeypatch.setattr(sms_transport, "mode", lambda: "off")
    monkeypatch.setattr(co, "verifier_credits", lambda: {})
    out = co.tick(at(11))
    assert out["metro_targets"][0]["metro"] == "Columbus"
    assert len(calls) == 3 and "--markets" in calls[0][0] and "columbus" in calls[0][0]
    assert all(seconds <= 300 for _a, seconds in calls)                 # short enough to repeat every cycle
    co.tick(at(11, 10))
    assert len(calls) == 6
