"""v5.6 item 7: identity answers say we are an investor buying as a principal who closes through a local title company, and a
license question gets "I'm not a licensed agent; I'm buying for myself or an investment partner." No "local partners" claim."""
from types import SimpleNamespace

import pytest

from engine import sms_negotiator
from test_v52_autonomous_sms import NOW, live, seller_deal  # noqa: F401 - fixture


def test_location_question_gets_the_principal_line(live):  # noqa: F811
    seller_deal()
    live.inbound("Are you located in Detroit?")
    text = live.sent[-1]["text"]
    assert "I'm an investor buying as a principal and I close through a local title company." in text
    assert "local partners" not in text


def test_license_question_gets_the_not_licensed_line(live):  # noqa: F811
    seller_deal()
    live.inbound("Is your partner licensed? Are you a licensed agent?")
    text = live.sent[-1]["text"]
    assert "I'm not a licensed agent; I'm buying for myself or an investment partner." in text
    assert "verify my partner's license" not in text


@pytest.mark.parametrize("draft", [
    "I work with local partners and title in Detroit. Would Thursday at 2 PM work?",
    "I'll verify my partner's license status before the walkthrough. Would Thursday at 2 PM work?",
])
def test_a_model_draft_claiming_local_partners_is_refused(monkeypatch, draft):
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")
    monkeypatch.setattr(sms_negotiator.ac, "call", lambda *a, **k: SimpleNamespace(text=draft))
    fallback = "Would Thursday at 2 PM work to walk it?"
    reply = sms_negotiator.Reply((fallback,))
    assert sms_negotiator._choose(reply, [], {}, NOW, inbound="Are you local?", deal={"city": "Detroit"}) == fallback
