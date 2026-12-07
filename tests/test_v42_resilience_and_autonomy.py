"""Targeted tests for Phases 2 & 3: resilient sourcing waterfall, verifier failover,
per-mailbox Sent fallback, Tier-1 autonomous discovery replies, separate warm-followup
budget, and unified operator alert routing.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

ET = ZoneInfo("America/New_York")


def test_barred_states_and_dlba_demolition_blocked():
    from engine import listing_waterfall as lw

    for st in ("OR", "CT", "DE", "PA", "IL", "VA", "SC", "OK", "IA", "KY", "NE", "RI", "MO", "NJ"):
        assert lw.is_barred_or_garbage({"state": st, "street": "123 Main St"})
    assert lw.is_barred_or_garbage({"state": "MI", "street": "100 Oak St", "description": "Sold by DLBA scheduled for demolition"})
    assert lw.is_barred_or_garbage({"state": "OH", "street": "200 Elm St", "description": "Vacant lot only, buildable lot"})
    assert lw.is_barred_or_garbage({"state": "OH", "street": "200 Elm St", "description": "Needs roof and furnace work, sold as-is"}) is None


def test_circuit_breaker_trips_and_recovers():
    from engine import listing_waterfall as lw

    lw.reset_circuits()
    assert lw.circuit_open("firecrawl") is None
    lw.record_provider_failure("firecrawl", 402)
    assert lw.circuit_open("firecrawl") == "http_402"
    lw.record_provider_success("firecrawl")
    assert lw.circuit_open("firecrawl") is None

    for _ in range(3):
        lw.record_provider_failure("tavily", 503, "upstream_503")
    assert lw.circuit_open("tavily") is not None
    lw.reset_circuits()


def test_redfin_markdown_parsers_extract_listings_details_and_sold():
    from engine import listing_waterfall as lw

    market = {"key": "cincinnati", "label": "Cincinnati", "state": "OH", "county": "Hamilton", "county_fips": "39061", "zips": ["45205"]}
    search_md = (
        "$145,000\n"
        "3 beds 2 baths 1,450 sq ft\n"
        "Estate sale fixer upper, needs roof and plumbing work, price reduced.\n"
        "[1234 Oak Ave, Cincinnati, OH 45205](https://www.redfin.com/OH/Cincinnati/1234-Oak-Ave-45205/home/99112233)\n"
    )
    rows = lw._parse_redfin_search_markdown(search_md, market, min_dom=45)
    assert len(rows) == 1
    assert rows[0]["street"] == "1234 Oak Ave"
    assert rows[0]["ask"] == 145000
    assert rows[0]["price_cut"] is True

    detail_md = (
        "Built 1928 • Listed 64 days\n"
        "Listed by Jane Doe•Example Realty LLC\n"
        "•jane.doe@examplerealty.test (agent)\n"
        "Listing agent: Jane Doe (513-555-0199)\n"
    )
    det = lw._parse_redfin_detail_markdown(detail_md)
    assert det["agent_name"] == "Jane Doe"
    assert det["broker_name"] == "Example Realty LLC"
    assert det["agent_email"] == "jane.doe@examplerealty.test"
    assert det["year_built"] == 1928
    assert det["dom"] == 64

    sold_md = (
        "SOLD OCT 12, 2026\n"
        "$210,000 Last sold price\n"
        "3 beds 2 baths 1,500 sq ft\n"
        "Completely renovated kitchen and baths.\n"
        "[1200 Oak Ave, Cincinnati, OH 45205](https://www.redfin.com/OH/Cincinnati/1200-Oak-Ave-45205/home/11223344)\n"
    )
    sold = lw._parse_redfin_sold_markdown(sold_md, "45205")
    assert len(sold) == 1
    assert sold[0]["sold_price"] == 210000
    assert sold[0]["sold_date"] == "2026-10-12"
    assert sold[0]["evidence"] == "renovation words"


def test_context_falls_back_on_single_mailbox_timeout(tmp_path, monkeypatch):
    from engine import free_lead_sourcing as fls

    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path))
    na = fls._na()
    accts = [na.Account("primary", "p@example.com", "pw", True), na.Account("pool2", "p2@example.com", "pw")]
    monkeypatch.setattr(na, "load_accounts", lambda: accts)
    monkeypatch.setattr(na, "load_state", lambda: {"sends": [], "do_not_contact": [], "bounced": {}, "skipped": {}, "attempts": {}, "backoff": {}})

    # First run succeeds for both -> populates sent_index_cache.json
    idx1 = na.SentIndex(to={"a@example.com"}, subjects=["100 main st"])
    idx2 = na.SentIndex(to={"b@example.com"}, subjects=["200 elm st"])
    monkeypatch.setattr(na, "sent_index_for", lambda a, now: idx1 if a.id == "primary" else idx2)
    monkeypatch.setattr(na.Context, "build", classmethod(lambda cls, st, sent, **kw: SimpleNamespace(st=st, sent=sent)))
    ctx_ok = fls._context(True)
    assert "b@example.com" in ctx_ok.sent.to

    # Second run: pool2 raises TimeoutError, primary succeeds -> does NOT raise SentUnreadable!
    def flaky(a, now):
        if a.id == "pool2":
            raise TimeoutError("IMAP read timed out")
        return idx1

    monkeypatch.setattr(na, "sent_index_for", flaky)
    monkeypatch.setattr(fls.time, "sleep", lambda s: None)
    ctx_partial = fls._context(True)
    assert "a@example.com" in ctx_partial.sent.to
    assert "b@example.com" in ctx_partial.sent.to


def test_verifier_skips_not_enough_credits_provider(tmp_path, monkeypatch):
    from engine import email_verifier as ev, free_lead_sourcing as fls

    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "cache.db"))
    monkeypatch.setenv("MEV_API_KEY", "mev-key")
    monkeypatch.setenv("EMAILABLE_API_KEY", "em-key")
    monkeypatch.setenv("EMAIL_VERIFY_ORDER", "myemailverifier,emailable")
    monkeypatch.delenv("CAMPAIGNKIT_API_KEY", raising=False)
    monkeypatch.delenv("MILLIONVERIFIER_API_KEY", raising=False)
    fls.reset_run_state()

    calls = []

    def fake_send(name, method, url, **kw):
        calls.append(name)
        if name == "myemailverifier":
            return SimpleNamespace(status_code=200, json=lambda: {"status": "error", "error": "unauthorized", "message": "You do not have enough credits."})
        return SimpleNamespace(status_code=200, json=lambda: {"state": "deliverable", "accept_all": False, "disposable": False})

    monkeypatch.setattr(ev, "_send", fake_send)
    res1 = ev.verify("agent1@example.com", cache_path=tmp_path / "ev.db")
    assert res1["verdict"] == ev.SAFE and res1["provider"] == "emailable"
    assert calls == ["myemailverifier", "emailable"]

    # Subsequent call skips myemailverifier completely via zero_balance cache
    calls.clear()
    res2 = ev.verify("agent2@example.com", cache_path=tmp_path / "ev.db")
    assert res2["verdict"] == ev.SAFE and res2["provider"] == "emailable"
    assert calls == ["emailable"]


def test_orchestrator_no_90m_lockout_when_eligible_under_50():
    import capacity_orchestrator as co

    now = datetime(2026, 12, 7, 15, 0, tzinfo=ET)
    status = {"eligible": 0}
    co._record_refill(status, {"appended": 0, "eligible_after": 0}, now)
    assert "refill_wait_until" not in status

    status2 = {"eligible": 120}
    co._record_refill(status2, {"appended": 0, "eligible_after": 120}, now)
    assert "refill_wait_until" in status2


def test_tier1_autonomous_discovery_allows_nonbinding_and_blocks_binding():
    from engine import anthropic_dispo_brain as brain

    now = datetime(2026, 12, 7, 14, 0, tzinfo=ET)
    ok, why = brain.is_tier1_autonomous_reply(
        "Sorry no wholesalers or assignments. Lockbox is 1234 if you want to look.",
        brain.tier1_reframe_draft("Pat", "123 Oak St", their_text="no wholesalers"),
        confidence=0.90,
        state="OH",
        now=now,
    )
    assert ok and why == "tier1_ok"

    # Low confidence blocked
    ok_low, _ = brain.is_tier1_autonomous_reply(
        "It's vacant.", "Hi Pat,\n\nThanks, what is the roof age?", confidence=0.80, state="OH", now=now
    )
    assert not ok_low

    # Binding price / EMD / PSA blocked
    ok_price, _ = brain.is_tier1_autonomous_reply(
        "What can you offer?", "Hi Pat,\n\nI accept at $85,000 and will wire EMD today.", confidence=0.95, state="OH", now=now
    )
    assert not ok_price

    # Legal / title / STOP blocked
    ok_title, _ = brain.is_tier1_autonomous_reply(
        "There is a probate title defect and active lien.", "Hi Pat,\n\nWhat is the seller net?", confidence=0.95, state="OH", now=now
    )
    assert not ok_title
    ok_stop, _ = brain.is_tier1_autonomous_reply(
        "Remove me from your list.", "Hi Pat,\n\nIs it vacant?", confidence=0.95, state="OH", now=now
    )
    assert not ok_stop


def test_warm_followup_separate_budget_and_zero_cold_cap_impact(tmp_path, monkeypatch):
    import national_autopilot as na

    now = datetime(2026, 12, 7, 14, 0, tzinfo=ET)
    acct = na.Account("pool1", "p1@example.com", "pw", False)
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "pause_active", lambda st, now, account="primary": None)
    monkeypatch.setattr(na, "suppression_reason", lambda to, now: None)
    monkeypatch.setattr(na, "backoff_until", lambda st, to, now: None)
    monkeypatch.setattr(na, "load_thread_status", lambda: {})
    monkeypatch.setattr(na, "LOG_PATH", tmp_path / "chat3.json")

    st = {
        "sends": [
            {
                "timestamp": (now - timedelta(hours=54)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": "agent@example.com",
                "subject": "Re: 123 Oak St",
                "street": "123 Oak St",
                "state": "OH",
                "account": "pool1",
                "kind": "reply",
                "wave": "reply",
                "status": "sent",
                "message_id": "<m1@example.com>",
                "track": "deal",
            }
        ],
        "bounced": {},
        "do_not_contact": [],
    }
    picked = na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json")
    assert picked is not None
    item, chosen_acct = picked
    assert chosen_acct.id == "pool1" and item["kind"] == "warm_followup"

    # Simulate 2 warm followups already sent in the last 24h -> max 2 per thread AND 24h counter == 2
    st["sends"].extend([
        {
            "timestamp": (now - timedelta(hours=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": "agent@example.com", "subject": "Re: 123 Oak St", "street": "123 Oak St", "state": "OH",
            "account": "pool1", "kind": "warm_followup", "wave": "warm", "warm": True, "status": "sent", "message_id": "<wf1@x>",
        },
        {
            "timestamp": (now - timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": "agent@example.com", "subject": "Re: 123 Oak St", "street": "123 Oak St", "state": "OH",
            "account": "pool1", "kind": "warm_followup", "wave": "warm", "warm": True, "status": "sent", "message_id": "<wf2@x>",
        },
    ])
    assert na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json") is None
    # Warm follow-ups NEVER consume fresh cold slots!
    assert na.sent_in_last(st, now, account="pool1", log_path=tmp_path / "chat3.json") == 0
    assert na.warm_followup_used(st, now, account="pool1", log_path=tmp_path / "chat3.json") == 2


def test_operator_alerts_route_to_primary_not_pool6(monkeypatch):
    import national_autopilot as na

    accounts = [na.Account("primary", "khatrimaharsh@gmail.com", "pw", True), na.Account("pool6", "acquisitions@khatriacquisitions.com", "pw2")]
    monkeypatch.setattr(na, "load_accounts", lambda: accounts)
    monkeypatch.setenv("OPS_MAIL_TO", "acquisitions@khatriacquisitions.com")
    monkeypatch.delenv("OPERATOR_ALERT_EMAIL", raising=False)
    sent = []
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: sent.append((msg["To"], msg["Subject"])))

    for subj in (
        "[APPROVE-REPLY #99] PRICE_FLOOR: 123 Oak St (pool2)",
        "[CALL-NOW] OH: Pat Agent",
        "[OPS] Refill alert",
        "[AUTOPILOT-DAILY] Mon Dec 7: 0 partner + 32 deal sends",
    ):
        na.mail_self(subj, "body")

    assert [to for to, _ in sent] == ["khatrimaharsh@gmail.com"] * 4


def test_underwrite_allows_rental_brrrr_and_flip_spread_over_5k():
    from engine import free_lead_sourcing as fls

    class _FakeSold:
        def value(self, subject, market, *, today):
            return {
                "arv": 170_000.0,
                "method": "renovated_comps",
                "radius": 0.5,
                "caps": [],
                "notes": ["ok"],
                "comps_used": [],
            }

    base = {
        "street": "212 Red Oak Rd",
        "city": "Birmingham",
        "state": "AL",
        "zip": "35206",
        "market": "birmingham",
        "ask": 110_000.0,
        "beds": 3,
        "sqft": 1250,
        "lat": 33.58,
        "lon": -86.72,
        "description": "Tenant occupied starter home needing updates.",
    }
    # Rental / Section 8 / BRRRR with FMR $1,490 passes with >= $5K spread
    st_rent, uw_rent = fls._underwrite(base, {"parcel": {}, "fmr": {"rents": {"3": 1490}}}, sold=_FakeSold(), today=datetime(2026, 12, 7).date())
    assert st_rent == "ok" and uw_rent["viable"] is True and uw_rent["wholesale_spread"] >= 5000

    # Flipper spread >= $5K and >= 50% reach of ask without FMR passes
    st_flip, uw_flip = fls._underwrite({**base, "ask": 110_000.0}, {"parcel": {}}, sold=_FakeSold(), today=datetime(2026, 12, 7).date())
    assert st_flip == "ok" and uw_flip["viable"] is True and uw_flip["outreach_exit"] == "flip_spread"

    # Overpriced retail ask above ARV stays rejected
    st_bad, uw_bad = fls._underwrite({**base, "ask": 190_000.0}, {"parcel": {}}, sold=_FakeSold(), today=datetime(2026, 12, 7).date())
    assert st_bad == "not_viable" and uw_bad["viable"] is False


def test_manual_operator_reply_blocks_stale_auto_reply(tmp_path, monkeypatch):
    from engine import anthropic_dispo_brain as brain, auto_negotiator as an
    import national_autopilot as na

    now = datetime(2026, 12, 7, 15, 0, tzinfo=ET)
    inb_old = an.Inbound(
        mailbox="primary", folder="inbox", uid=10, message_id="<in1@x>", references=(),
        sender="seller@example.com", sender_name="Seller", subject="Re: 1023 Springdale St",
        date=now - timedelta(hours=2), text="Is that your offer?",
    )

    class _FakeIO:
        def account(self, mb):
            return na.Account("primary", "khatrimaharsh@gmail.com", "pw", True)
        def own_addresses(self):
            return ["khatrimaharsh@gmail.com"]
        def sent_messages(self, mb):
            # Manual reply sent AFTER inb_old.date
            return [(now - timedelta(hours=1), frozenset({"seller@example.com"}), "Re: 1023 Springdale St", "<manual@x>")]
        def fetch(self, mb, folder, days):
            return [inb_old]

    io = _FakeIO()
    st_main = {"paused": {}, "sends": [], "do_not_contact": [], "bounced": {}}
    body = "Thanks for getting back to me. Is the house vacant right now?"
    res = an.check_reply(inb_old, body, rec={"street": "1023 Springdale St", "state": "TN"}, io=io, st=st_main, now=now, auto=True, state="TN")
    assert not res.ok and any("already answered" in p for p in res.problems) and not res.retry

    # Tier-1 triage marks such a pending approval superseded and sends 0 replies
    approvals_file = tmp_path / "approvals.json"
    monkeypatch.setattr(an, "approvals_path", lambda: approvals_file)
    approvals_file.write_text(json.dumps({
        "next_id": 2,
        "items": [{
            "id": 1, "status": "pending", "mailbox": "primary", "folder": "inbox", "uid": 10,
            "message_id": "<in1@x>", "from": "seller@example.com", "from_name": "Seller",
            "subject": "Re: 1023 Springdale St", "street": "1023 Springdale St", "state": "TN",
            "track": "deal", "scenario": "CEO_ASK_MEDIA", "their": "The property",
            "body": body, "date": (now - timedelta(hours=2)).isoformat(),
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(an, "control", lambda: {"enabled": True, "mode": "full_autonomous"})
    monkeypatch.setattr(na, "reply_window_open", lambda *a, **k: True)
    triage = brain.triage_and_release_tier1_approvals(now, io=io, st_main=st_main, idx=an.build_index(st_main, [], []))
    assert triage["sent"] == 0 and triage["superseded"] == 1
    saved = json.loads(approvals_file.read_text(encoding="utf-8"))
    assert saved["items"][0]["status"] == "superseded"
