"""v8.1b: the desk reads the ledger and Gmail Sent before it says anything about a written offer.

2026-12-16: an agent texted the address to e-mail the offer to, and the SMS desk answered twice that the written offer "will follow" while
two offer e-mails typed in Gmail were already in that inbox. Every name, street and address below is invented."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_ledger as dl, desk_state, offer_ladder, offer_letter, sms_negotiator as neg, written_offer
from test_v52_autonomous_sms import NOW, SELLER, live, seller_deal  # noqa: F401 - fixture

UTC = timezone.utc
AGENT = "pat.sample@example-realty.test"
STREET = "123 Sample Grove Rd"
STALE = "Thanks. I'm running the sold comps now and the written offer will follow. Anything the listing doesn't show?"


def _cache(rows):
    path = desk_state.directory() / "sent_mailbox_cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pool1": {"messages": rows}}))


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    return tmp_path


def test_the_ledger_flag_counts_as_a_written_offer(state):
    deal = {"street": STREET, "agent_email": AGENT, "written_offer_sent": True, "written_offer_sent_at": "2026-12-16T18:05:00+00:00",
            "last_cash_offer": 51_500}
    out = offer_letter.written_offer_out(deal)
    assert out["source"] == "ledger" and out["price"] == 51_500 and out["to"] == AGENT
    assert offer_letter.written_offer_out({"street": STREET, "agent_email": AGENT}) == {}


def test_a_hand_typed_offer_in_gmail_sent_counts_even_to_the_address_they_texted(state):
    deal = {"street": STREET, "agent_email": "old.address@example-realty.test"}
    _cache([["2026-12-16T17:00:00+00:00", ["pat@another-brokerage.test"], "Written offer and proof of funds - 123 Sample Grove Rd", "<a@x>"],
            ["2026-12-16T17:30:00+00:00", ["pat@another-brokerage.test"], "Re: 77 Other St", "<b@x>"]])
    assert offer_letter.written_offer_out(deal) == {}                              # not to an address on this deal
    out = offer_letter.written_offer_out(deal, emails=["pat@another-brokerage.test"])
    assert out["source"] == "gmail_sent" and out["to"] == "pat@another-brokerage.test"
    _cache([["2026-12-16T17:00:00+00:00", [AGENT], "Cash offer on 99 Sample Grove Rd", "<a@x>"],     # another house number
            ["2026-12-16T17:00:00+00:00", [AGENT], "[ALERT] offer 123 Sample Grove", "<c@x>"],      # our own alert
            ["2026-12-16T17:00:00+00:00", [AGENT], "Question about 123 Sample Grove Rd", "<d@x>"]])  # no offer in the subject
    assert offer_letter.written_offer_out({"street": STREET, "agent_email": AGENT}) == {}


def test_a_desk_letter_counts_and_the_latest_wins(state):
    deal = {"street": STREET, "agent_email": AGENT,
            "offer_letters_sent": {"a": {"recipient": AGENT, "price": 48_000, "sent_at": "2026-12-15T15:00:00+00:00"},
                                   "b": {"recipient": AGENT, "price": 51_500, "sent_at": "2026-12-16T15:00:00+00:00"}}}
    out = offer_letter.written_offer_out(deal)
    assert out["source"] == "letter" and out["price"] == 51_500


@pytest.mark.parametrize("text", [
    "Thanks. I'm running the sold comps now and the written offer will follow.",
    "No written offer went to that address yet.",
    "I haven't sent the offer over yet, I will shortly.",
    "I'll email the written offer to you today.",
    "The offer is coming shortly.",
    "We did not send the LOI yet.",
])
def test_claims_that_the_offer_is_not_out_are_recognized(text):
    assert offer_letter.NOT_SENT_CLAIM.search(text)


def test_the_already_out_line_is_not_a_not_sent_claim():
    line = offer_letter.already_out_sms({"price": 51_500, "to": AGENT, "at": datetime(2026, 12, 16, 18, tzinfo=UTC)})
    assert line == f"The written $51,500 cash offer is already in your inbox at {AGENT}, sent Dec 16. Let me know what the seller thinks."
    assert not offer_letter.NOT_SENT_CLAIM.search(line)
    assert not offer_letter.NOT_SENT_CLAIM.search(offer_letter.already_out_email("Pat", STREET))
    assert not offer_ladder.FUNDS_CLAIM.search(line)


def test_a_formal_request_on_a_deal_with_the_offer_out_raises_no_alert_and_no_underwrite(state, monkeypatch):
    from engine import desk_alerts
    alerts, launches = [], []
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: alerts.append(a))
    monkeypatch.setattr(written_offer, "LAUNCH", launches.append)
    deal = {"id": "d1", "street": STREET, "agent_email": AGENT, "written_offer_sent": True}
    assert offer_letter.route_written(deal, f"Please send the written offer to {AGENT}", None, NOW) == "already_sent"
    assert alerts == [] and launches == []
    monkeypatch.setattr(offer_letter, "WRITTEN_OFFER_OUT", False)           # the old code started an underwrite / alert
    assert offer_letter.route_written(deal, f"Please send the written offer to {AGENT}", None, NOW) != "already_sent"


def test_no_second_letter_at_or_under_the_number_already_in_writing(state, monkeypatch):
    monkeypatch.setattr(dl, "ceiling", lambda deal: 60_000)
    monkeypatch.setattr(dl, "buyer_first_block", lambda deal, price: "")
    monkeypatch.setattr(offer_ladder, "compute", lambda deal, *a, **k: type("L", (), {"ok": False})())
    deal = {"street": STREET, "agent_email": AGENT, "written_offer_sent": True, "last_cash_offer": 51_500}
    text = "Can you send the written offer to my email?"
    assert offer_letter.ineligible_reason(deal, text, 51_500) == "written_offer_already_sent"
    assert offer_letter.ineligible_reason(deal, text, 55_000) == ""             # a raise after a counter is the ladder's call
    monkeypatch.setattr(offer_letter, "WRITTEN_OFFER_OUT", False)
    assert offer_letter.ineligible_reason(deal, text, 51_500) == ""


def test_the_sms_gate_refuses_will_follow_once_the_offer_is_out(state):
    full = {"id": "d1", "street": STREET, "agent_email": AGENT, "written_offer_sent": True, "last_cash_offer": 51_500,
            "city": "Memphis", "state": "TN"}
    draft = neg.Reply((STALE,), "d1")
    sent = neg._choose(draft, [], {}, NOW, inbound=f"Send it to {AGENT}", deal={"city": "Memphis", "state": "TN"}, full_deal=full)
    assert sent != STALE and "will follow" not in (sent or "")
    assert neg._choose(draft, [], {}, NOW, inbound=f"Send it to {AGENT}", deal={"city": "Memphis", "state": "TN"},
                       full_deal={**full, "written_offer_sent": False}) == STALE


def test_the_email_self_audit_blocks_it_too(state):
    deal = {"street": STREET, "agent_email": AGENT, "written_offer_sent": True}
    assert any("already in their inbox" in p for p in offer_ladder.self_audit(
        "Thanks. The written offer will follow later today.", deal=deal, price_check=False, record=False))
    assert not any("already in their inbox" in p for p in offer_ladder.self_audit(
        "Thanks. The written offer will follow later today.", deal={"street": STREET}, price_check=False, record=False))


def test_an_agent_texting_an_address_hears_the_offer_is_already_in_their_inbox(live):
    key = seller_deal(agent_email=AGENT, written_offer_sent=True, written_offer_sent_at="2026-12-08T14:00:00+00:00",
                      last_cash_offer=51_500)
    live.inbound(f"Please send me the written offer at {AGENT} so I can present it.")
    texts = [row["text"] for row in live.sent]
    assert texts and "already in your inbox" in texts[-1] and "will follow" not in texts[-1]
    assert not (dl.doc()["deals"][key].get("offer_letters") or {})                 # no second letter
