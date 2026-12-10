"""v5.8 item 4: replies through Claude (reply_brain), then hard gates: clean first-name greeting, no re-ask, no walkthrough day/time without a
booked walker, never a walkthrough ask in answer to a counter / number / condition report."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import anthropic_client as ac, auto_negotiator as an, reply_brain as rb, walkthroughs

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
WALK_GUIDE = "Hi <<< Quinn Example >>>,\n\nWould Tuesday at 2 PM work for a walkthrough?"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ac, "api_key", lambda: "")


@pytest.mark.parametrize("raw,name", [("<<< Quinn Example >>>", "Quinn"), ("Example, Quinn", "Quinn"), ("QUINN EXAMPLE", "Quinn"),
                                      ('"Kathy Ng"', "Kathy"), ("Dr. Pat Lee", "Pat"), ("Keller Williams Realty", ""),
                                      ("The Smith Team", ""), ("info", ""), ("Sales Office", ""), ("J", ""), ("agent@x.com", "")])
def test_first_names(raw, name):
    assert rb.clean_name(raw) == name
    assert an.first_name(raw) == (name or "there")


def test_the_signature_wins_over_the_display_name():
    body = "Seller wants 95k.\n\nThanks,\nKathy\nExample Realty"
    assert rb.first_name(display="<<< Kathleen Ng >>>", signature_body=body, stored="Kathleen Ng") == "Kathy"
    assert rb.first_name(display="Keller Williams Realty", stored="") == ""


@pytest.mark.parametrize("display", ["<<< Quinn Example >>>", "Keller Williams Realty", "<<<", "*** ***", ">>> Office <<<"])
def test_hi_angle_brackets_is_never_produced(display):
    name = rb.first_name(display=display)
    body, _src, _fixed = rb.write(guide=WALK_GUIDE, inbound="Is it still available?", now=NOW, name=name, use_model=False)
    assert not body.startswith("Hi <") and "<<<" not in body
    assert body.startswith("Hi Quinn,") or body.startswith("Hi there,")


@pytest.mark.parametrize("inbound", ["They countered at 150", "Roof is 20 years old, furnace is newer. Seller would take $88k."])
def test_a_counter_or_condition_report_is_never_answered_with_a_walkthrough_ask(inbound):
    body, _src, fixed = rb.write(guide="Hi Pat,\n\nThanks. Could we walk it Thursday so I can firm up a number?", inbound=inbound,
                                 now=NOW, name="Pat", use_model=False)
    assert not rb.asks_walkthrough(body) and not rb.offers_walk_time(body)
    assert "number" in body and fixed


def test_no_walk_time_without_a_booked_walker_and_yes_with_one():
    guide = "Hi Pat,\n\nThanks for the photos. Would Thursday at 2 PM work for a walkthrough?"
    body, _src, fixed = rb.write(guide=guide, inbound="Photos attached.", now=NOW, name="Pat", use_model=False)
    assert "Thursday" not in body and "walk_time_without_walker" in fixed
    walkthroughs.upsert("deal1", NOW, slot=(NOW + timedelta(days=1)).isoformat(), walker="w@b.test", walker_name="Sam",
                        status="confirmed")
    body, _src, fixed = rb.write(guide=guide, inbound="Photos attached.", deal={"id": "deal1"}, now=NOW, name="Pat", use_model=False)
    assert "Thursday at 2 PM" in body and not fixed
    video = "Hi Pat,\n\nWould Tuesday at 2 PM work for a video walkthrough?"            # v6.2c-2: a live video call is never offered
    out = rb.write(guide=video, inbound="Video works.", now=NOW, name="Pat", use_model=False)[0]
    assert "Tuesday at 2 PM" not in out and "recorded phone video" in out


def test_no_re_ask_of_a_fact_the_thread_gave():
    guide = "Hi Pat,\n\nThanks. Is it vacant or occupied?"
    body, _src, fixed = rb.write(guide=guide, inbound="It's vacant and the roof is 5 years old.", now=NOW, name="Pat", use_model=False)
    assert "vacant or occupied" not in body and any(f.startswith("reasks") for f in fixed)


def test_the_claude_draft_is_used_and_gated(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "sk-ant-test")
    calls = []

    def fake_call(model, **kw):
        calls.append((model, kw["job"]))
        return ac.Result(text="", data={"body": "Hi <<< Quinn >>>,\n\nThanks for the counter at 150. Could we walk it Friday at 10 AM?"},
                         stop_reason="end_turn", usage={}, cost=0.0, model=model, request_id="r", raw={})
    monkeypatch.setattr(ac, "call", fake_call)
    body, src, _fixed = rb.write(guide="Hi Quinn,\n\nThanks for the counter at 150.", inbound="They countered at 150", now=NOW,
                                 name="Quinn")
    assert calls and calls[0] == (ac.SONNET, "reply_brain")
    assert src == "rules" and body.startswith("Hi Quinn,") and "Friday" not in body          # the model draft failed a gate


def test_a_clean_claude_draft_goes_out_as_written(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "sk-ant-test")
    monkeypatch.setattr(ac, "call", lambda model, **kw: ac.Result(
        text="", data={"body": "Thanks for the update on the roof. What does the seller need to net on an as-is cash close?"},
        stop_reason="end_turn", usage={}, cost=0.0, model=model, request_id="r", raw={}))
    body, src, _ = rb.write(guide="Hi Pat,\n\nThanks.", inbound="Roof is new.", now=NOW, name="Pat")
    assert src == "model" and body == "Hi Pat,\n\nThanks for the update on the roof. What does the seller need to net on an as-is cash close?"


def test_the_model_may_not_add_a_number(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "sk-ant-test")
    monkeypatch.setattr(ac, "call", lambda model, **kw: ac.Result(text="", data={"body": "I can do $90,000 cash."}, stop_reason="end_turn",
                                                                  usage={}, cost=0.0, model=model, request_id="r", raw={}))
    body, src, _ = rb.write(guide="Hi Pat,\n\nThanks, what does the seller need to net?", inbound="Make an offer.", now=NOW, name="Pat")
    assert src == "rules" and "$90,000" not in body


def test_an_api_failure_falls_back_to_the_gated_rules(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "sk-ant-test")

    def boom(*a, **k):
        raise ac.ApiError("down", status=500, kind="http", retryable=True)
    monkeypatch.setattr(ac, "call", boom)
    body, src, _ = rb.write(guide=WALK_GUIDE, inbound="Hi", now=NOW, name="Quinn")
    assert src == "rules" and body.startswith("Hi Quinn,")


def test_the_sms_chooser_applies_the_same_gates():
    from engine import sms_negotiator as neg
    reply = neg.Reply(("Thanks. Could we walk it Thursday at 2 PM?", "Thanks for the number. I'll come back to you with my answer in writing."), "d")
    assert neg._choose(reply, [], {}, NOW, inbound="They countered at 150", deal={"id": "d", "city": "Dayton", "state": "OH"}) \
        == "Thanks for the number. I'll come back to you with my answer in writing."
