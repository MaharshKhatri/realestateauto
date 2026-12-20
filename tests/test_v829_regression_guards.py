"""v8.2.17: regression guards for the safety rules the desk depends on.

These are deliberately narrow, deterministic assertions on the production
guards themselves, so a refactor cannot quietly drop one:

* suppression (global do-not-contact by address and by whole domain);
* duplicate prevention (one source message answered once per mailbox);
* human-only handling (an operator takeover holds every mode);
* price ceilings (cold mail stops at the reply headroom, replies continue);
* disabled pitch staging (either switch holds buyer pitches);
* restart safety (an alert keeps one Message-ID and is never doubled);
* administrative reply restrictions (the narrow approval lane refuses money,
  terms and sensitive scenarios);
* individual mailbox caps (a capped mailbox is skipped, replies still go).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


# -- suppression -------------------------------------------------------------------------------------
def test_a_stop_request_suppresses_the_address_and_the_whole_domain():
    import scripts.national_autopilot as na

    st: dict = {}
    added = na.suppress_global(st, addresses=["pat@example.com"], domains=["blocked.example"],
                               reason="stop", now=NOW, save=False)
    assert added == 2
    assert na.is_suppressed(st, "pat@example.com") is True
    assert na.is_suppressed(st, "anyone@blocked.example") is True
    assert na.is_suppressed(st, "unrelated@example.com") is False
    assert na.suppress_global(st, addresses=["pat@example.com"], reason="stop", now=NOW, save=False) == 0


def test_a_domain_stop_request_does_not_silence_a_lookalike_domain():
    import scripts.national_autopilot as na

    st: dict = {}
    na.suppress_global(st, domains=["example.com"], reason="complaint", now=NOW, save=False)
    assert na.is_suppressed(st, "seller@example.com") is True
    assert na.is_suppressed(st, "seller@notexample.com") is False


# -- duplicate prevention ----------------------------------------------------------------------------
def _inbound(message_id: str = "<src@example.com>", mailbox: str = "primary"):
    return SimpleNamespace(message_id=message_id, sender="pat@example.com", mailbox=mailbox)


def test_a_sent_row_holds_the_same_source_message_from_being_answered_again(monkeypatch):
    from engine import auto_negotiator as an

    na = an._na()
    monkeypatch.setattr(na, "outbox_load", lambda: {"intents": []})
    monkeypatch.setattr(na, "read_json", lambda path, default: {"sends": [{
        "in_reply_to": "<src@example.com>", "account": "primary", "status": "sent",
        "to": "pat@example.com", "timestamp": (NOW - timedelta(hours=1)).isoformat(),
    }]})
    why = an.already_answered(_inbound(), NOW)
    assert "never sent twice" in why and "send log" in why


def test_another_mailbox_an_expired_window_and_a_failed_send_do_not_hold_the_answer(monkeypatch):
    from engine import auto_negotiator as an

    na = an._na()
    monkeypatch.setattr(na, "outbox_load", lambda: {"intents": []})
    rows = [
        {"in_reply_to": "<src@example.com>", "account": "pool9", "status": "sent",
         "to": "pat@example.com", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
        {"in_reply_to": "<src@example.com>", "account": "primary", "status": "sent",
         "to": "pat@example.com", "timestamp": (NOW - timedelta(hours=73)).isoformat()},
        {"in_reply_to": "<src@example.com>", "account": "primary", "status": "failed",
         "to": "pat@example.com", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
    ]
    monkeypatch.setattr(na, "read_json", lambda path, default: {"sends": rows})
    assert an.already_answered(_inbound(), NOW) == ""


def test_an_unreadable_record_holds_the_send_instead_of_repeating_it(monkeypatch):
    from engine import auto_negotiator as an

    na = an._na()

    def broken():
        raise OSError("disk gone")

    monkeypatch.setattr(na, "outbox_load", broken)
    why = an.already_answered(_inbound(), NOW)
    assert "unreadable" in why and "held" in why


# -- human-only handling -----------------------------------------------------------------------------
def test_an_operator_takeover_holds_the_thread_in_every_mode():
    from engine import ai_negotiator as ain

    st: dict = {}
    ain.mark_human_only(st, "primary:pat@example.com", NOW)
    assert ain.human_only_hit(st, "primary:pat@example.com") == "primary:pat@example.com"
    assert ain.human_only_hit(st, "someone-else") == ""


def test_a_takeover_on_the_canonical_property_holds_reworded_threads():
    from engine import ai_negotiator as ain

    st: dict = {}
    ain.mark_human_only(st, "prop-2229", NOW)
    assert ain.human_only_hit(st, "other-thread", {"canonical_property_id": "prop-2229"}) == "prop-2229"


# -- price ceilings ----------------------------------------------------------------------------------
def test_cold_mail_stops_at_the_reply_headroom_and_replies_can_still_go(monkeypatch):
    from engine import throughput

    monkeypatch.setattr(throughput, "enabled", lambda: True)
    monkeypatch.setattr(throughput, "gmail_ceiling", lambda: 300)
    monkeypatch.setattr(throughput, "reply_reserve", lambda: 70)
    assert throughput.cold_ceiling_reached(229) is False
    assert throughput.cold_ceiling_reached(230) is True
    assert throughput.cold_ceiling_reached(10_000) is True


def test_the_ceiling_does_not_block_anything_when_the_rule_is_off(monkeypatch):
    from engine import throughput

    monkeypatch.setattr(throughput, "enabled", lambda: False)
    assert throughput.cold_ceiling_reached(10_000) is False


# -- disabled pitch staging --------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["0", "off", "false", "no", "OFF"])
def test_either_pitch_switch_holds_buyer_pitch_staging(monkeypatch, value):
    from engine import anthropic_dispo_brain as brain

    monkeypatch.delenv("BUYER_PITCH_STAGING", raising=False)
    monkeypatch.setenv("DISPO_PITCH_ENABLED", value)
    assert brain.pitch_staging_on() is False

    monkeypatch.delenv("DISPO_PITCH_ENABLED", raising=False)
    monkeypatch.setenv("BUYER_PITCH_STAGING", value)
    assert brain.pitch_staging_on() is False


def test_pitch_staging_is_on_only_when_both_switches_allow_it(monkeypatch):
    from engine import anthropic_dispo_brain as brain

    monkeypatch.delenv("BUYER_PITCH_STAGING", raising=False)
    monkeypatch.delenv("DISPO_PITCH_ENABLED", raising=False)
    assert brain.pitch_staging_on() is True
    monkeypatch.setenv("BUYER_PITCH_STAGING", "on")
    monkeypatch.setenv("DISPO_PITCH_ENABLED", "1")
    assert brain.pitch_staging_on() is True


def test_a_held_pitch_stage_returns_before_touching_a_deal(monkeypatch):
    from engine import anthropic_dispo_brain as brain

    monkeypatch.setenv("BUYER_PITCH_STAGING", "off")
    assert brain.pitch({"id": "x", "priority": 0, "stage": "READY"}, [], NOW) == 0


# -- restart safety ----------------------------------------------------------------------------------
def test_an_alert_keeps_one_message_id_when_a_send_certainly_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    from engine import desk_alerts

    seen: list[str] = []

    def fail_once(kind, body, mid):
        seen.append(mid)
        raise UnicodeError("cannot encode the body")

    with pytest.raises(UnicodeError):
        desk_alerts.emit("SYSTEM-CRITICAL", "smtp down", "body", deliver=fail_once)
    assert desk_alerts.emit("SYSTEM-CRITICAL", "smtp down", "body", deliver=lambda k, b, mid: seen.append(mid)) is True
    assert len(seen) == 2 and seen[0] == seen[1], "a retry after a certain failure reuses the reserved Message-ID"


def test_an_ambiguous_alert_send_is_never_doubled_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    from engine import desk_alerts

    calls: list[str] = []

    def ambiguous(kind, body, mid):
        calls.append(mid)
        raise ValueError("the line dropped while the message was going out")

    with pytest.raises(ValueError):
        desk_alerts.emit("SYSTEM-CRITICAL", "smtp down", "body", deliver=ambiguous)
    assert desk_alerts.emit("SYSTEM-CRITICAL", "smtp down", "body", deliver=lambda k, b, mid: calls.append(mid)) is False
    assert len(calls) == 1, "a send in doubt must never be retried by a later run"


# -- administrative reply restrictions ---------------------------------------------------------------
def _routine_item(**overrides):
    item = {
        "status": "pending", "kind": "reply", "mode": "shadow", "track": "seller", "folder": "inbox",
        "state": "OH", "scenario": "ROUTINE", "buy_box_reply": False,
        "their": "Here is the signed release.", "body": "Thanks, is the property still available?",
    }
    item.update(overrides)
    return item


def test_the_administrative_lane_allows_a_plain_status_question():
    from engine import routine_replies as rr

    assert rr.routine_problem(_routine_item(), approval_lane=True) is None


@pytest.mark.parametrize("scenario", ["TITLE_ADMIN", "OPT_OUT", "PRICE_FLOOR", "PRICE_REQUEST", "POF_REQUEST",
                                      "NO_ASSIGNMENTS", "UNDER_CONTRACT", "TITLE_LIEN", "STATE_HOLD"])
def test_the_administrative_lane_never_takes_a_sensitive_scenario(scenario):
    from engine import routine_replies as rr

    assert rr.routine_problem(_routine_item(scenario=scenario), approval_lane=True) == "not an administrative reply"


@pytest.mark.parametrize("body", ["Thanks, the price is $10,000.", "Thanks, call 614-555-0100.", "Thanks, 12 days."])
def test_the_administrative_lane_refuses_a_number_or_a_dollar_amount(body):
    from engine import routine_replies as rr

    assert rr.routine_problem(_routine_item(body=body), approval_lane=True) == "not an administrative reply"


def test_the_administrative_lane_does_not_override_shadow_approval():
    from engine import routine_replies as rr

    assert rr.routine_problem(_routine_item(), approval_lane=False) == "not a waiting draft"


# -- individual mailbox caps -------------------------------------------------------------------------
def _mailbox_pool(monkeypatch):
    from engine import sender_pool as sp

    monkeypatch.setenv("TEST_SMTP_PW", "abcdefghijklmnop")
    primary = sp.Account(id="primary", email="desk@example.com", password_env="TEST_SMTP_PW",
                         daily_cap=10, role="primary")
    pool1 = sp.Account(id="pool1", email="p1@example.com", password_env="TEST_SMTP_PW", daily_cap=2)
    pool2 = sp.Account(id="pool2", email="p2@example.com", password_env="TEST_SMTP_PW", daily_cap=2)
    return sp, [primary, pool1, pool2], primary


def test_a_mailbox_at_its_own_daily_cap_is_skipped(monkeypatch):
    sp, accounts, primary = _mailbox_pool(monkeypatch)
    state: dict = {"rr": "", "days": {}, "tripped": {}}
    sp._bump(state, "primary", "sent", NOW, 10)          # the primary is capped too: only the pools have room
    sp._bump(state, "pool1", "sent", NOW, 1)
    sp._bump(state, "pool2", "sent", NOW, 2)
    chosen = sp._choose(state, accounts, primary, "opener", None, NOW, set(), False)
    assert chosen is not None and chosen.id == "pool1"


def test_every_cold_mailbox_capped_means_no_capacity_unless_primary_overflow(monkeypatch):
    sp, accounts, primary = _mailbox_pool(monkeypatch)
    state: dict = {"rr": "", "days": {}, "tripped": {}}
    sp._bump(state, "primary", "sent", NOW, 10)
    sp._bump(state, "pool1", "sent", NOW, 2)
    sp._bump(state, "pool2", "sent", NOW, 2)
    assert sp._choose(state, accounts, primary, "opener", None, NOW, set(), False) is None
    overflow = sp._choose(state, accounts, primary, "opener", None, NOW, set(), True)
    assert overflow is not None and overflow.id == "primary"


def test_a_reply_is_not_held_by_a_mailbox_cap(monkeypatch):
    sp, accounts, primary = _mailbox_pool(monkeypatch)
    state: dict = {"rr": "", "days": {}, "tripped": {}}
    for account in accounts:
        sp._bump(state, account.id, "sent", NOW, account.daily_cap)
    chosen = sp._choose(state, accounts, primary, "reply", None, NOW, set(), False)
    assert chosen is not None and chosen.id == "primary"
