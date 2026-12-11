"""v7.2 live fixes (Dec 11 audit): redraft truncation and spend, SMS counters, tenant answers, tapback reactions, [SMS-REPLY] dedupe,
auto-close words, admin / signed deals off the money sheet and approvals, greetings, the inspection-clock EMD, the signed-vs-accepted
digest, the AI override expiry and self-alerts off the send cap. Streets, names and numbers are invented."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import anthropic_client as ac
from engine import buyer_first, buyer_targets, deal_ledger, money_sheet, offer_ladder, redraft, sms_negotiator, sms_reply_digest, text_rules

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)


# -- 1. redraft: enough tokens, low effort, stop after two cut-off drafts ------------------------------------------------------------
def test_redraft_call_gets_minimum_tokens_and_low_effort(monkeypatch):
    seen = {}

    def fake_call(**kw):
        seen.update(kw)
        return "ok"

    from engine import llm_router
    monkeypatch.setattr(llm_router, "call", fake_call)
    redraft.call(system="s", user="u", model="m", group="g", max_tokens=400)
    assert seen["max_tokens"] >= redraft.MIN_TEXT_TOKENS and seen["effort"] == "low"
    redraft.call(system="s", user="u", model="m", group="g", max_tokens=1200, schema={"type": "object"})
    assert seen["max_tokens"] >= redraft.MIN_SCHEMA_TOKENS


def test_redraft_stops_after_two_truncations(monkeypatch):
    monkeypatch.setattr(redraft, "enabled", lambda now=None: True)
    calls = []

    def attempt(model, reasons, i):
        calls.append(model)
        raise ac.ApiError("cut", kind="truncated")

    out = redraft.run(first_reasons=["x"], attempt=attempt, check=lambda d: [], model_ids=["haiku", "haiku", "sonnet"])
    assert calls == ["haiku", "haiku"] and "truncated" in out.error


# -- 2. AI spend: texts by source --------------------------------------------------------------------------------------------------
def test_ai_spend_lines_count_texts(monkeypatch):
    from engine import ai_spend, telemetry
    rows = [{"channel": "sms", "source": "ai", "event_ts": NOW.isoformat()},
            {"channel": "sms", "source": "template", "event_ts": NOW.isoformat()},
            {"channel": "email", "source": "ai", "event_ts": NOW.isoformat()}]
    monkeypatch.setattr(telemetry, "reply_outcomes_since", lambda since, path=None: rows)
    counts = ai_spend._sms_sources(NOW)
    assert counts["ai"] == 1 and counts["template"] == 1 and counts["none"] == 0
    text = "\n".join(ai_spend.lines(NOW))
    assert "texts today: ai 1" in text and "e-mail replies today" in text


# -- 3. tenant / lease answers -----------------------------------------------------------------------------------------------------
def test_rent_figure_from_their_words_is_allowed_but_not_a_new_price():
    evidence = ["Will you honor the tenant's $850/mo lease?"]
    assert sms_negotiator.rent_echo("Yes, the $850/mo lease carries over at closing.", evidence) == {850.0}
    assert sms_negotiator.rent_echo("Yes, and I can pay $900 per month rent.", evidence) == set()
    assert sms_negotiator.rent_echo("I can offer $85,000.", evidence) == set()


# -- 4. tapback reactions ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ['Liked “No rush, take your time”', 'Loved "Thanks, I have the seller\'s contract number"',
                                  'Reacted 👍 to “Sounds good”', 'Emphasized “See you then”'])
def test_reactions_are_not_replies(text):
    assert text_rules.is_reaction(text)
    assert not deal_ledger.binding_request(text)


def test_real_words_are_not_reactions():
    assert not text_rules.is_reaction("Liked it, thanks")
    assert not text_rules.is_reaction('Liked “ok”\nWhat is your best number?')
    assert text_rules.strip_reactions('Liked “ok”\nWhat is your best number?') == "What is your best number?"


def test_binding_request_still_fires_on_real_words():
    assert deal_ledger.binding_request("Please sign the purchase agreement today")


# -- 5. [SMS-REPLY] digest dedupe --------------------------------------------------------------------------------------------------
def test_digest_reports_each_text_once(monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sms_reply_digest, "ENABLED", True)
    sent = []
    emit = lambda s, b: sent.append(s) or True                       # noqa: E731
    first = sms_reply_digest.notify("SMS from ...1234", "body", "ok thanks", NOW, emit=emit, key="evt-1")
    again = sms_reply_digest.notify("SMS from ...1234", "body", "ok thanks", NOW + timedelta(minutes=5), emit=emit, key="evt-1")
    assert first in ("queued", "flushed") and again == "duplicate"
    # the same text queued twice without a key is kept once
    assert sms_reply_digest.notify("SMS from ...1234", "body", "ok thanks", NOW, emit=emit) == "duplicate"
    assert sms_reply_digest.flush(NOW + timedelta(hours=1), force=True, emit=emit) >= 0
    assert len(sent) <= 1


# -- 6. auto-close words -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["I sold it yesterday", "We already sold the house", "It sold yesterday, sorry"])
def test_sold_words_close_the_deal(text):
    assert deal_ledger._DEAD_WORDS.search(text)


@pytest.mark.parametrize("text", ["It sold for 120k in 2019", "comps: 12 Example St sold for 90k", "Will it sell fast?"])
def test_sold_history_is_not_dead(text):
    assert not deal_ledger._DEAD_WORDS.search(text)


def test_conditional_no_wholesalers():
    assert offer_ladder.NO_WHOLESALER.search("Are you a wholesaler? If so sellers not interested.")
    assert offer_ladder.NO_WHOLESALER.search("If you're a wholesaler the seller is not interested")
    assert not offer_ladder.NO_WHOLESALER.search("Are you a wholesaler?")


# -- 7. admin / signed threads, greetings ------------------------------------------------------------------------------------------
def test_admin_threads_and_alert_quiet():
    assert deal_ledger.admin_thread({"street": "Open title: 14 Example Ave"})
    assert deal_ledger.admin_thread({"street": "Quick template review for TX, MI"})
    assert not deal_ledger.admin_thread({"street": "14 Example Ave"})
    assert not deal_ledger.admin_thread({})
    assert deal_ledger.alert_quiet({"street": "14 Example Ave", "stage": "UNDER_CONTRACT"}) == "under_contract"
    assert deal_ledger.alert_quiet({"street": "14 Example Ave", "no_wholesalers": True}) == "no_wholesalers"
    assert deal_ledger.alert_quiet({"street": "14 Example Ave", "stage": "DEAD"}) == "dead"
    # a seller acceptance still needs the written agreement: its [APPROVE-CONTRACT] stays
    assert deal_ledger.alert_quiet({"street": "14 Example Ave", "accepted_at": NOW.isoformat(), "stage": "FLOOR_CONFIRMED"}) == ""


def test_route_written_is_quiet_on_signed_and_admin_deals():
    from engine import offer_letter
    text = "Please send me your offer in writing"
    assert offer_letter.route_written({"street": "14 Example Ave", "stage": "UNDER_CONTRACT"}, text, 90000, NOW) == ""
    assert offer_letter.route_written({"street": "Open title: 14 Example Ave"}, text, 90000, NOW) == ""


def test_money_sheet_skips_admin_signed_and_no_wholesaler_deals():
    recent = (NOW - timedelta(hours=2)).isoformat()
    base = {"last_seller_at": recent, "stage": "FLOOR_CONFIRMED", "facts": {"price_floor": 90000}, "agent_name": "Pat Example"}
    doc = {"deals": {"a": {**base, "street": "Open title: 14 Example Ave"},
                     "b": {**base, "street": "15 Example Ave", "stage": "UNDER_CONTRACT"},
                     "c": {**base, "street": "16 Example Ave", "no_wholesalers": True},
                     "d": {**base, "street": "17 Example Ave", "accepted_at": recent}}}
    assert money_sheet.rows(NOW, doc) == []


@pytest.mark.parametrize("name,want", [("The Young Team", "there"), ("The", "there"), ("Pat Example", "Pat"), ("", "there")])
def test_greeting_never_says_hi_the(name, want):
    assert money_sheet.greeting_name(name) == want


# -- 8. inspection clock EMD and the signed / accepted digest --------------------------------------------------------------------
def test_deal_emd_reads_the_agreed_amount():
    assert buyer_first.deal_emd("k", {"facts": {"emd_amount": 500}})[0] == 500
    amount, source = buyer_first.deal_emd("k", {"accepted_price": 90000})
    assert amount > 0 and "policy" in source


def test_signed_vs_accepted():
    assert buyer_targets.signed({"stage": "UNDER_CONTRACT"})
    assert buyer_targets.signed({"id": "x1"}, {"x1": 5})
    assert not buyer_targets.signed({"stage": "FLOOR_CONFIRMED", "accepted_at": NOW.isoformat(), "status": "BUYER_HUNT"})
    assert buyer_targets.under_contract({"stage": "FLOOR_CONFIRMED", "status": "BUYER_HUNT"})   # buyer hunting unchanged


# -- 9. the AI override expires by itself ------------------------------------------------------------------------------------------
def test_override_expiry(monkeypatch):
    monkeypatch.setattr(ac, "POLICY_PIN", None)
    monkeypatch.setenv("AI_MODEL_POLICY", "normal")
    monkeypatch.setenv("AI_DAILY_CAP_USD", "10")
    monkeypatch.setenv("AI_OVERRIDE_UNTIL", "2026-12-16")
    monkeypatch.setattr(ac, "override_expired", lambda now=None: False)
    assert ac.model_policy() == "normal" and ac.cycle_daily_ceiling() == 10.0
    monkeypatch.setattr(ac, "override_expired", lambda now=None: True)
    assert ac.model_policy() == "lean" and ac.cycle_daily_ceiling() == ac.CYCLE_DAILY_CAP_USD


def test_override_expired_reads_the_date(monkeypatch):
    real = ac.__dict__["override_expired"]
    monkeypatch.setenv("AI_OVERRIDE_UNTIL", "2026-12-16")
    assert not real(datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    assert real(datetime(2026, 12, 16, 12, tzinfo=timezone.utc))
    monkeypatch.delenv("AI_OVERRIDE_UNTIL")
    assert not real(datetime(2027, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setenv("AI_OVERRIDE_UNTIL", "not a date")
    assert not real(datetime(2027, 1, 1, tzinfo=timezone.utc))


# -- 10. self-alerts never count against a mailbox's cap ---------------------------------------------------------------------------
def test_counts_external(monkeypatch):
    import scripts.national_autopilot as na
    monkeypatch.setattr(na, "_internal_addresses", lambda: {"me@example.com", "pool1@example.com", "ops@example.com"})
    assert na.counts_external(["agent@realty.example"], "14 Example Ave", "me@example.com")
    assert not na.counts_external(["me@example.com"], "anything", "me@example.com")
    assert not na.counts_external(["ops@example.com"], "[UNANSWERED] 3 replies waiting", "me@example.com")
    assert not na.counts_external(["agent@realty.example"], "[CALL-NOW] 14 Example Ave", "me@example.com")
    assert na.counts_external(["pool1@example.com", "agent@realty.example"], "Re: 14 Example Ave", "me@example.com")
