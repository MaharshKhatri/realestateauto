"""v8.2.17: the 2026-12-19 scoped repair. Classification errors seen live, a human-required stop, the 12 conversation-quality rules,
buyer check-in eligibility, the 5 / 8 / 10 minute reply tiers, the recipient-local cold window, the fleet ceiling and the lead reserve.
Every name, street and address here is invented; nothing is sent."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from engine import auto_negotiator as an
from engine import buyer_relationships as br
from engine import conversation_quality as cq
from engine import reply_sla, supply

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)


def _inb(text: str, *, sender: str = "pat.example@example.test", subject: str = "Re: 12 Example St") -> an.Inbound:
    return an.Inbound(mailbox="pool7", folder="inbox", uid=1, message_id="<m1@example.test>", sender=sender, sender_name="Pat Example",
                      subject=subject, date=NOW, text=text)


# -- classification errors seen live ---------------------------------------------------------------------------------------------------
def test_a_loan_contingency_question_is_not_under_contract():
    v = an.classify(_inb("Is your offer contingent on a loan, or cash? The seller won't allow assignment or an entity transfer."))
    assert v.scenario != "UNDER_CONTRACT"


def test_asking_for_off_market_options_is_not_off_the_market():
    v = an.classify(_inb("Thanks. Do you have any off-market options or other houses in that area?"))
    assert v.scenario != "UNDER_CONTRACT"


def test_a_real_contract_is_still_under_contract():
    assert an.classify(_inb("Sorry, it is under contract now.")).scenario == "UNDER_CONTRACT"


def test_a_mutual_release_from_title_is_administrative_not_a_proof_of_funds_request():
    v = an.classify(_inb("Please sign the attached mutual release form so we can process the earnest money refund from escrow."))
    assert v.scenario == "TITLE_ADMIN" and not v.auto_ok
    assert an.TEMPLATES["TITLE_ADMIN"]("Pat", "12 Example St", "OH") == ""


def test_an_explicit_proof_of_funds_ask_is_still_pof():
    assert an.classify(_inb("Can you send proof of funds before the seller reviews the offer?")).scenario == "POF_REQUEST"


# -- 7. a request for a person stops automation --------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "If you would like to have a conversation, give me a call. Unfortunately the AI mix you are using concerns me.",
    "Are you a bot? I'd rather talk to a real person.",
    "This automated email stuff is frustrating. Call me.",
    "I already told you the roof age, again?",
])
def test_human_required_reads_objections_calls_and_frustration(text):
    assert cq.human_required(text)


@pytest.mark.parametrize("text", ["Still available, send your best offer.", "Roof is 8 years old, furnace 2019."])
def test_ordinary_replies_are_not_human_required(text):
    assert not cq.human_required(text)


def test_mark_human_required_holds_the_thread_and_puts_the_sender_on_operator_only(monkeypatch):
    from engine import send_lockdown
    added: list[tuple[str, str]] = []
    monkeypatch.setattr(send_lockdown, "load_operator_only", lambda: {"emails": set(), "phones": set(), "domains": set()})
    monkeypatch.setattr(send_lockdown, "edit_operator_only", lambda action, value: added.append((action, value)) or {})
    mailed: list[str] = []

    class IO:
        def mail_self(self, subject, body):
            mailed.append(subject)

    st: dict = {}
    inb = _inb("Give me a call. Unfortunately the AI you are using concerns me.")
    why = an.mark_human_required(st, {"street": "12 Example St", "state": "MI"}, inb, inb.text, NOW, io=IO())
    assert why
    assert st["ai_human_only"]
    assert added == [("add", "pat.example@example.test")]
    assert len(mailed) == 1 and mailed[0].startswith("[HUMAN-REQUIRED]")
    an.mark_human_required(st, {"street": "12 Example St", "state": "MI"}, inb, inb.text, NOW, io=IO())
    assert len(mailed) == 1                                       # one alert per thread, ever


def test_a_signature_call_line_is_not_a_request_for_a_call(monkeypatch):
    from engine import send_lockdown
    monkeypatch.setattr(send_lockdown, "edit_operator_only", lambda *a: pytest.fail("must not add"))
    inb = _inb("Still available.\n\nThanks,\nPat Example\nCall me: 555-010-0000")
    assert not an.mark_human_required({}, {"street": "12 Example St"}, inb, inb.text, NOW)


# -- the 12 conversation-quality rules ---------------------------------------------------------------------------------------------
def _t(*pairs):
    return [cq.Msg(text, ours) for ours, text in pairs]


THREAD = _t((True, "Is 12 Example St still available, and is it vacant?"), (False, "Yes, still available. It is vacant."))


def test_rule1_a_partial_read_never_sends():
    assert "conversation_not_fully_read" in cq.review("What are the roof and furnace ages?", THREAD, history_complete=False).problems


def test_rule2_never_reasks_occupancy_they_answered():
    assert "repeats_our_question" in cq.review("Is the house vacant or occupied?", THREAD, history_complete=True).problems


def test_rule3_no_property_questions_while_they_wait_on_our_number():
    th = _t((True, "What would the seller need to net?"), (False, "We are waiting on your offer. What is your price?"))
    assert "asks_info_while_they_wait_on_us" in cq.review("How old is the roof?", th, history_complete=True).problems


def test_rule4_promises_are_tracked_with_a_deadline():
    st: dict = {}
    assert cq.record_promises(st, "k", "I'll get back to you by Monday.", NOW) == 1
    assert cq.open_promises(st, NOW)


def test_rule5_no_promise_the_workflow_cannot_deliver():
    r = cq.review("What are the roof and furnace ages? I'll send my offer tomorrow.", THREAD, history_complete=True)
    assert "undeliverable_promise" in r.problems


def test_rule6_questions_are_bundled_and_concise():
    many = "Roof age? Furnace age? Water heater age? Taxes? Liens?"
    assert "not_concise" in cq.review(many, THREAD, history_complete=True).problems


def test_rule7_a_call_request_anywhere_in_the_thread_stops_the_draft():
    th = _t((False, "Can we talk by phone?"), (True, "Sure."), (False, "Still available."))
    assert "human_required" in cq.review("What are the roof and furnace ages?", th, history_complete=True).problems


def test_rule8_never_claims_a_personal_review_or_visit():
    assert "claims_personal_review" in cq.review("I've reviewed the comps. What are the roof and furnace ages?", THREAD,
                                                 history_complete=True).problems


def test_rule9_a_tentative_statement_is_not_made_a_fact():
    th = _t((True, "Is the seller flexible?"), (False, "I think the seller might take less, not sure."))
    assert "tentative_made_fact" in cq.review("Great, since the seller confirmed a lower price, what are the roof and furnace ages?",
                                              th, history_complete=True).problems


def test_rule10_no_acknowledgment_only_reply_to_beat_the_clock():
    r = cq.review("Thanks for the update!", THREAD, history_complete=True)
    assert "acknowledgment_only" in r.problems and not r.ok


def test_rule11_no_third_automated_message_without_progress():
    th = _t((False, "Still available."), (True, "Roof age?"), (True, "Furnace age?"))
    th[-1].automated = th[-2].automated = True
    assert "no_progress" in cq.review("What are the water heater and roof ages?", th, history_complete=True).problems


def test_a_good_bundled_question_passes():
    r = cq.review("Thanks, Pat. What are the roof, furnace and water heater ages?", THREAD, history_complete=True)
    assert r.ok, r.problems


def test_rule12_the_routine_lane_refuses_prices_and_title_admin():
    from engine import routine_replies as rr
    base = {"status": "pending", "scenario": "AMBIGUOUS", "body": "What are the roof and furnace ages?", "mode": "shadow"}
    assert rr.routine_problem({**base, "scenario": "TITLE_ADMIN"}, approval_lane=True)
    assert rr.routine_problem({**base, "body": "My offer is $55,000. What are the roof ages?"}, approval_lane=True)


# -- buyer check-ins: full eligibility --------------------------------------------------------------------------------------------
def test_checkin_refused_for_listing_agent_operator_only_and_held(monkeypatch):
    from engine import listing_agents, send_lockdown
    monkeypatch.setattr(listing_agents, "is_listing_agent", lambda c: c == "agent@example.test")
    monkeypatch.setattr(send_lockdown, "email_block", lambda addrs, primary: "operator-only" if addrs == ["oo@example.test"] else "")
    assert br.checkin_block("agent@example.test", NOW, set()) == "listing_agent"
    assert br.checkin_block("oo@example.test", NOW, set()).startswith("lockdown")
    assert br.checkin_block("held@example.test", NOW, {"held@example.test"})
    assert br.checkin_block("any@example.test", NOW, {"*"})                      # unreadable ledger = hold all
    assert br.checkin_block("ok@example.test", NOW, set()) == ""


def test_checkin_fails_closed_when_the_stop_list_cannot_be_read(monkeypatch):
    from engine import listing_agents, send_lockdown
    monkeypatch.setattr(listing_agents, "is_listing_agent", lambda c: False)

    def boom(*a, **k):
        raise OSError("unreadable")
    monkeypatch.setattr(send_lockdown, "email_block", boom)
    assert br.checkin_block("ok@example.test", NOW, set()) == "lockdown_unreadable"


def test_buyer_pitch_staging_switch(monkeypatch):
    from engine import anthropic_dispo_brain as db
    monkeypatch.setenv("BUYER_PITCH_STAGING", "off")
    assert not db.pitch_staging_on()
    monkeypatch.setenv("BUYER_PITCH_STAGING", "on")
    assert db.pitch_staging_on()
    monkeypatch.setenv("DISPO_PITCH_ENABLED", "0")          # PR #48's name holds it too
    assert not db.pitch_staging_on()
    monkeypatch.setattr(db.desk_state, "edit", lambda *a, **k: (_ for _ in ()).throw(AssertionError("staged")))
    assert db._stage_metro("d1", [{"email": "b@example.test"}], "body", NOW) == 0
    assert db.pitch({"priority": 0}, [{"email": "b@example.test"}], NOW) == 0


# -- 5 / 8 / 10 minute tiers --------------------------------------------------------------------------------------------------------
def test_reply_tiers_warn_escalate_breach_once_each(monkeypatch, tmp_path):
    doc: dict = {}
    monkeypatch.setattr(reply_sla, "_load", lambda: doc)
    monkeypatch.setattr(reply_sla, "_save", lambda d, now: None)
    sent: list[str] = []
    emit = lambda kind, entity, body: sent.append(kind)                          # noqa: E731

    def item(i, mins, **kw):
        return {"id": i, "message_id": f"<{i}@example.test>", "status": "pending", "scenario": "AMBIGUOUS",
                "date": (NOW - timedelta(minutes=mins)).isoformat(), **kw}
    items = [item(1, 6), item(2, 9), item(3, 11), item(4, 12, scenario="OPT_OUT"), item(5, 30, status="sent")]
    got = reply_sla.approval_tiers(NOW, emit=emit, approvals=items)
    assert got == {"sla_warn": 1, "sla_escalated": 1, "sla_breached": 1}
    assert sent == ["REPLY-SLA-ESCALATE", "REPLY-SLA-BREACH"]
    again = reply_sla.approval_tiers(NOW, emit=emit, approvals=items)
    assert again == {"sla_warn": 0, "sla_escalated": 0, "sla_breached": 0} and len(sent) == 2


def test_tier_alert_kinds_are_registered():
    from engine import desk_alerts
    assert {"REPLY-SLA-ESCALATE", "REPLY-SLA-BREACH"} <= desk_alerts.TYPES


# -- outbound window, fleet ceiling, reserve -----------------------------------------------------------------------------------------
@pytest.fixture()
def na(monkeypatch):
    m = an._na()
    monkeypatch.setattr(m, "COLD_WINDOW_MODE", "recipient_local")
    return m


def _et(h, mnt=0, day=21):                                       # Mon 2026-12-21
    return datetime(2026, 12, day, h, mnt, tzinfo=ET)


def test_recipient_local_window_opens_6am_local_and_closes_10pm_local(na):
    oh, tx = {"state": "OH"}, {"state": "TX"}
    assert na.earliest_et(oh, _et(12)) == _et(6)
    assert na.earliest_et(tx, _et(12)) == _et(7)                 # 6 AM Central
    assert na.latest_et(oh, _et(12)) == _et(22)
    assert na.latest_et(tx, _et(12)) == _et(22)                  # 10 PM Central = 11 PM ET, held to the 10 PM Eastern envelope
    assert na.cold_window(_et(6, 30), 11)[0]
    assert not na.cold_window(_et(5, 59), 11)[0]
    assert not na.cold_window(_et(22, 1), 11)[0]


def test_recipient_local_window_keeps_sunday_closed(na):
    assert not na.cold_window(_et(12, day=20), 11)[0]             # Sunday 2026-12-20


def test_default_mode_is_unchanged(monkeypatch):
    m = an._na()
    monkeypatch.setattr(m, "COLD_WINDOW_MODE", "")
    assert not m.cold_window(_et(7), 11)[0]
    assert m.latest_et({"state": "OH"}, _et(12)) is None


def test_fleet_daily_max_defaults_to_400():
    assert an._na().FLEET_DAILY_MAX == 400


def test_supply_reserve_sets_the_target_and_flags_low(monkeypatch):
    import inspect
    assert '"SUPPLY_RESERVE_TARGET", "1200"' in inspect.getsource(supply)   # production default (tests run with 0)
    monkeypatch.setattr(supply, "RESERVE", 1200)
    assert supply.target(100) >= 1200
    assert supply.summary(900, 100)["low"]
    assert not supply.summary(1300, 100)["low"]
