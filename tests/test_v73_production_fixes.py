"""v7.3 (2026-12-12 VM audit): one regression test per production fix. Every case is invented (no live street, name, phone or e-mail)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import (ai_spend, buy_box, carrier_lookup, conversation as cv, deal_ledger, desk_dispatch, llm_router, offer_ladder, pof,
                    sqlite_safe, telemetry, text_rules)

UTC = timezone.utc
T0 = datetime(2026, 12, 4, 15, tzinfo=UTC)


# -- 40021: the Telnyx profile is mobile-only, so a VoIP number is skipped before the first text (never stop-listed) ----------------------
def test_voip_is_skipped_on_a_mobile_only_profile(monkeypatch):
    monkeypatch.delenv("SMS_MOBILE_ONLY", raising=False)
    monkeypatch.delenv("SMS_LOOKUP_SKIP_TYPES", raising=False)
    assert carrier_lookup.is_landline("voip") and carrier_lookup.is_landline("fixed line")
    assert not carrier_lookup.is_landline("mobile") and not carrier_lookup.is_landline("")
    assert carrier_lookup.is_fixed("fixed line") and not carrier_lookup.is_fixed("voip")   # only fixed lines go on the stop list


# -- Reveal $103K: a buyer price is checked against our contract price, never the seller-side ceiling ----------------------------------
def test_a_buyer_price_above_our_contract_passes_the_buyer_audit(monkeypatch):
    from engine import dispo_ladder
    deal = {"id": "d1", "stage": "UNDER_CONTRACT", "underwriting": {"flex_buyer_max": 101500}}
    monkeypatch.setattr(dispo_ladder, "contract_price", lambda d: 95000)
    assert offer_ladder.buyer_audit("It's $103,000 all-in. Want it?", deal=deal) == []
    assert offer_ladder.buyer_audit("It's $95,500 all-in.", deal=deal)                    # under contract + the fee floor


def test_a_seller_phone_is_never_buyer_side():
    deal = {"agent_phone": "(614) 555-0100", "buyers": {"6145550100": {}, "6145550111": {}}}
    assert not offer_ladder.buyer_side(deal, phone="614-555-0100")
    assert offer_ladder.buyer_side(deal, phone="614-555-0111")


# -- Emoji / tapback: no reply --------------------------------------------------------------------------------------------------------
def test_a_bare_question_mark_is_not_a_reaction():
    assert text_rules.is_reaction('Liked "Is it still available?"')
    assert not text_rules.is_reaction("?")


# -- "meet you" when the agent meets OUR buyer is not the operator attending ----------------------------------------------------------
def test_third_party_meeting_is_not_attendance():
    assert not text_rules.in_person_match("My buyer will meet you there at 2 on Tuesday.")
    assert text_rules.in_person_match("I'll meet you there at 2 on Tuesday.")


# -- Michigan: never "my cash buyer" / "lining up a buyer" on an automated e-mail -------------------------------------------------------
def test_michigan_forbids_lining_up_a_cash_buyer():
    from engine import send_state_gate as g
    for phrase in ("my cash buyer", "lining up my cash buyer", "lining up a cash buyer", "lining up a buyer"):
        assert g.blocked_reason("MI", "listing_inquiry", f"Hi Pat, I'm {phrase} for it. Is it still available?")
    assert g.blocked_reason("MI", "listing_inquiry", "Hi Pat, is it still available?") is None


def test_buyer_teasers_no_longer_say_lining_up():
    root = Path(__file__).resolve().parents[1] / "engine"
    for name in ("anthropic_dispo_brain.py", "free_lead_sourcing.py"):
        assert "lining up a" not in (root / name).read_text().lower()


# -- Env split: the service file is read when .env lacks a key; the earliest override end wins ------------------------------------------
def test_env_setting_reads_the_service_file(tmp_path, monkeypatch):
    from engine import anthropic_client as ac
    svc = tmp_path / "svc.env"
    svc.write_text("GROQ_API_KEY=gsk_example\nAI_OVERRIDE_UNTIL=2026-12-16T18:30\n")
    dotenv = tmp_path / ".env"
    dotenv.write_text("AI_OVERRIDE_UNTIL=2026-12-20T18:30\n")
    monkeypatch.setenv("WHOLESALE_SERVICE_ENV_FILE", str(svc))
    monkeypatch.setattr(ac, "env_path", lambda: dotenv)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("AI_OVERRIDE_UNTIL", raising=False)
    assert ac.env_setting("GROQ_API_KEY") == "gsk_example"
    assert ac.override_expired(datetime(2026, 12, 17, 12, tzinfo=UTC))                   # the earlier (service file) end applies
    assert not ac.override_expired(datetime(2026, 12, 15, 12, tzinfo=UTC))


# -- SQLite ledger: no raw descriptor to a live database; WAL + synchronous=NORMAL + 30 s busy wait --------------------------------------
def test_ensure_private_never_reopens_an_existing_database(tmp_path, monkeypatch):
    import os
    db = tmp_path / "x.db"
    sqlite_safe.ensure_private(db)
    assert db.exists() and (db.stat().st_mode & 0o777) == 0o600
    opened = []
    monkeypatch.setattr(os, "open", lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(AssertionError("os.open on a live db")))
    sqlite_safe.ensure_private(db)
    assert opened == []


def test_desk_state_database_never_calls_os_close(tmp_path, monkeypatch):
    import os
    from engine import desk_state
    monkeypatch.setattr(os, "close", lambda fd: (_ for _ in ()).throw(AssertionError("os.close on a database descriptor")))
    with desk_state.database("t.db", "CREATE TABLE IF NOT EXISTS t (a)", root=tmp_path) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1                       # NORMAL
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_sms_ledger_pragmas_and_checkpoint(tmp_path, monkeypatch):
    import os
    from engine import sms_gateway
    monkeypatch.setattr(os, "close", lambda fd: (_ for _ in ()).throw(AssertionError("os.close on the ledger")))
    led = sms_gateway.ComplianceLedger(tmp_path / "sms.db")
    con = led._connect()
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        con.close()
    assert sms_gateway.checkpoint_ledger(led)


def test_repair_refuses_while_another_process_holds_the_ledger(tmp_path, monkeypatch):
    from engine import sms_transport
    db = tmp_path / "sms.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(sms_transport, "open_holders", lambda p: [4242])
    out = sms_transport.repair(db, force=True)
    assert not out.get("ok", False) or out.get("refused")


# -- Reply tokens >= 700 -----------------------------------------------------------------------------------------------------------------
def test_reply_drafts_get_at_least_700_tokens():
    assert llm_router.tokens("reply", 200) >= 700


# -- Direct answers: identity / lease questions never get the seller-net dodge ------------------------------------------------------------
@pytest.mark.parametrize("q", ["Will you keep the tenant?", "Would you honor the lease?", "Can the tenants stay?", "Will the lease transfer?"])
def test_lease_questions_get_a_straight_answer(q):
    texts = text_rules.fallback_texts({}, q)
    assert texts and text_rules.LEASE_LINE in texts[0]
    assert not any("net" in t.lower() for t in texts)


def test_identity_question_never_gets_the_net_question():
    texts = text_rules.fallback_texts({}, "So you are not the buyer? Who is buying?")
    assert texts and not any("need to net" in t.lower() for t in texts)


def test_a_direct_answer_counts_as_the_closing_action():
    from engine import sms_negotiator
    assert sms_negotiator._answers_direct(text_rules.LEASE_LINE, "Will you keep the tenant?")
    assert not sms_negotiator._answers_direct("Thanks.", "Will you keep the tenant?")


# -- Telemetry: one outcome per message (no double counts) -------------------------------------------------------------------------------
def test_final_outcomes_keeps_the_answered_row():
    rows = [{"dedupe_key": "m1:human", "source": "human", "event_ts": "1"}, {"dedupe_key": "m1:template", "source": "template", "event_ts": "2"},
            {"dedupe_key": "m2:none", "source": "none", "event_ts": "1"}]
    out = telemetry.final_outcomes(rows)
    assert len(out) == 2 and {r["source"] for r in out} == {"template", "none"}


def test_email_reply_sources_count_rules_and_manual():
    assert {"rules", "manual"} <= set(ai_spend.SOURCES)


# -- Buyer hunts: verified buyers pass the cold cap per deal, unknown facts are not mismatches, ZIP area is a preference --------------------
def test_verified_buyer_is_a_safe_address_or_a_real_buyer(monkeypatch):
    from engine import buyer_first, listing_agents
    monkeypatch.setattr(buyer_first, "real_buyer", lambda b: False)
    monkeypatch.setattr(listing_agents, "is_listing_agent", lambda c: c == "agent@example-realty.com")
    assert desk_dispatch._verified_buyer({"email": "b@example.com", "email_verdict": "SAFE_TO_EMAIL"})
    assert not desk_dispatch._verified_buyer({"email": "b@example.com", "email_verdict": "INVALID"})
    assert not desk_dispatch._verified_buyer({"email": "b@example.com"})
    assert not desk_dispatch._verified_buyer({"email": "agent@example-realty.com", "email_verdict": "SAFE_TO_EMAIL"})


def test_fits_buyer_on_a_hunt(monkeypatch):
    from engine import dispo_ladder
    monkeypatch.setattr(dispo_ladder, "contract_price", lambda d: 40000)
    deal = {"zip": "48238", "facts": {"price_floor": 90000}}
    buyer = {"allowed_zips": ["48235"], "max_price": 60000, "min_unit_beds": 3}
    assert not deal_ledger.fits_buyer(deal, buyer)                                         # outside the list, over their cap
    assert deal_ledger.fits_buyer(deal, buyer, hunt=True)                                  # same ZIP area, our price $41K, beds unknown
    assert not deal_ledger.fits_buyer({**deal, "zip": "43211"}, buyer, hunt=True)          # another area entirely


def test_buyer_hunt_pitch_counts_the_cold_cap_per_property(monkeypatch):
    monkeypatch.setattr(cv, "ENABLED", True)
    who = "buyer.example@gmail.com"
    for i, st in enumerate(("1 Example St", "2 Example St", "3 Example St")):
        cv.record(who, channel="email", direction="out", kind="buyer_pitch", text=f"Hi Sam,\n\nA deal at {st}, want it?",
                  mailbox="pool3", street=st, ts=T0 + timedelta(days=3 * i), message_id=f"<p{i}@x>")
    when = T0 + timedelta(days=12)
    body = "Hi Sam,\n\nI have a house under contract in Detroit, a 3 bed. Reply Confirmed for the details."
    assert not cv.may_send(who, "email", "buyer_pitch", body, "9 Example St", when, mailbox="pool3")
    assert cv.may_send(who, "email", "buyer_hunt_pitch", body, "9 Example St", when, mailbox="pool3")


# -- "No Cleveland": a place named only to be excluded never matches --------------------------------------------------------------------
def test_no_cleveland_is_an_exclusion():
    box = buy_box.parse("Akron only. No Cleveland.", known_metros=["Akron, OH", "Cleveland, OH"])
    assert box["excluded_metros"] == ["Cleveland"] and box["metros"] == ["Akron, OH"]
    assert buy_box.parse("We buy in Cleveland and Akron", known_metros=["Cleveland, OH"])["metros"] == ["Cleveland, OH"]
    assert not buy_box.excluded_places("No, Cleveland is fine", ["Cleveland"])


def test_matching_skips_an_excluded_metro(monkeypatch):
    from engine import anthropic_dispo_brain as brain
    monkeypatch.setattr(deal_ledger, "fits_buyer", lambda d, b, **k: True)
    deals = [{"id": "c1", "city": "Cleveland", "state": "OH", "zip": "44105"}, {"id": "a1", "city": "Akron", "state": "OH", "zip": "44305"}]
    got = brain.matching_buyer_deals(deals, {}, "Akron please. No Cleveland.", contact="b@example.com", state="OH")
    assert [d["id"] for d in got] == ["a1"]


# -- Hamilton: a conditional lender approval is described as exactly that ----------------------------------------------------------------
def test_conditional_lender_approval_wording():
    deal = {"facts": {"funding_approval": {"kind": "conditional_lender_approval", "sent_on": "2026-12-09"}}}
    line = pof.agent_answer(deal)
    assert "conditional" in line and "not cash on deposit" in line
    assert not offer_ladder.FUNDS_CLAIM.search(line)
    from engine import ai_negotiator, outreach_policy
    assert not ai_negotiator.V10_CLAIMS.search(line) and not outreach_policy.FINANCIAL.search(line)
    assert pof.agent_answer({}) == pof.AGENT_REPLY


# -- Net spread = buyer ceiling - offer - buyer-paid fees >= $1,000, on every rung and every stated number --------------------------------
def _uw(**kw):
    base = {"id": "", "state": "IN", "ask": 160000, "underwriting": {"flex_buyer_max": 128000, "ceiling_evidence": "comps"}}
    base.update(kw)
    return base


def test_net_spread_rule_on_rungs_and_drafts():
    deal = _uw(facts={"buyer_pays_closing": True, "buyer_paid_fees": 1500})
    lad = offer_ladder.compute(deal)
    fees = offer_ladder.buyer_paid_fees(deal)
    assert fees == 2250 + 1500
    assert all(offer_ladder.net_spread(lad.buyer_max + fees, r, fees) >= offer_ladder.FEE_FLOOR for r in lad.rungs)
    problems = offer_ladder.self_audit("My number is $126,000 cash. Does that work?", deal=deal, record=False)
    assert any("net spread" in p for p in problems)


def test_retail_remodel_gets_no_number_without_a_bid():
    assert not offer_ladder.compute(_uw(retail=True)).ok


# -- Unanswered scan: our own alerts are excluded server-side --------------------------------------------------------------------------
def test_scoped_search_excludes_our_own_senders():
    from engine.auto_negotiator import imap_scoped_search
    seen = []

    class Gmail:
        capabilities = ("X-GM-EXT-1",)

        def uid(self, *args):
            seen.append(args)
            return "OK", [b"1 2"]

    imap_scoped_search(Gmail(), 3, "01-Dec-2026", tail=True, exclude_from=("ops@example.com", "bad addr"))
    assert seen and seen[0][3] == '"newer_than:3d -from:ops@example.com"'
