"""v6.2 step 3b: a greeting is a real first name or "Hi there,", never "Hi my buying partner," / a role word / a template brace."""
from __future__ import annotations

import pytest

from engine import human_copy, walkthroughs


@pytest.mark.parametrize("text", ["Hi my buying partner, I have an early lead.", "Hi Buyer,\n\nThanks.", "Hello agent, quick one.",
                                  "Hi <<< Pat Example >>>,", "Hi {first},", "Hi Partner!"])
def test_bad_greetings_are_refused_by_the_lint(text):
    assert human_copy.greeting_problem(text)
    assert any("greeting" in p for p in human_copy.lint(text, sms=True))


@pytest.mark.parametrize("text", ["Hi Pat, thanks.", "Hi there,\n\nThanks.", "Hello Smith Group Team,", "No greeting here, my buying partner will walk it."])
def test_good_greetings_pass(text):
    assert not human_copy.greeting_problem(text)


def test_walkthrough_names_never_turn_a_company_or_role_into_a_greeting():
    assert walkthroughs._first("Example Capital LLC") == ""
    assert walkthroughs._first("my buying partner") == ""
    assert walkthroughs._first("pat example") == "Pat"
    assert walkthroughs._hi("Example Homes Inc") == "Hi there,"
    assert walkthroughs._hi("Pat Example") == "Hi Pat,"
    text = walkthroughs.WALKER_TEXT.format(first="", when="Monday at 2:30 PM", start="2:30 PM", end="3:00 PM")
    assert text.startswith("My buying partner will walk it") and "partner partner" not in text


def test_the_sms_reservation_point_refuses_a_role_greeting(tmp_path):
    from test_sms_gateway import NOW, FakeProvider, config_for, permitted_contact

    from engine.sms_gateway import SMSGateway, SMSPermissionError
    gw = SMSGateway(config_for(tmp_path), primary=FakeProvider(), clock=lambda: NOW)
    gw.ledger.upsert_contact(permitted_contact(), now=NOW)
    with pytest.raises(SMSPermissionError, match="greeting"):
        gw.send_sms(contact=permitted_contact(), body="Hi my buying partner, I have an early lead in Example City.", idempotency_key="g1", now=NOW)
