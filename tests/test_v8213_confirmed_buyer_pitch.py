"""v8.2.13: a buyer who already confirmed a live deal never gets the generic "closest matches ... Reply Confirmed" pitch again
(Dec 18: it went twice after the address had been sent). Their message is about that deal: it waits for an answer about it."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import anthropic_dispo_brain as brain, deal_ledger

NOW = datetime(2026, 12, 18, 19, tzinfo=timezone.utc)
BUYER = "buyer@fundco.example.test"


def deal(i, *, confirmed=False):
    row = {"id": f"d{i}", "street": f"{i}0 Elm St", "city": "Columbus", "state": "OH", "zip": "43211", "beds": "3", "ask": 99500,
           "stage": "UNDER_CONTRACT" if confirmed else "FLOOR_CONFIRMED", "priority": 1,
           "last_seller_at": (NOW - timedelta(days=1)).isoformat(), "facts": {"occupancy": "unknown"}, "buyers": {}}
    if confirmed:
        row["buyers"][BUYER] = {"anti_circumvention_confirmed": True, "confirmation_message_id": "<confirm-1>", "qualified": True}
    return row


class Inb:
    sender, sender_name, in_reply_to, references, subject = BUYER, "Ali", "", (), "Re: Columbus"

    def __init__(self, mid):
        self.message_id = mid


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    deals = {d["id"]: d for d in (deal(1, confirmed=True), deal(2))}
    file = tmp_path / "deals_ledger.json"
    file.write_text(json.dumps({"deals": deals}))
    monkeypatch.setattr(deal_ledger, "path", lambda: file)
    monkeypatch.setattr(brain, "registry", lambda: [])
    from engine import ai_negotiator, photo_packer
    monkeypatch.setattr(ai_negotiator, "state_info", lambda st, d=None: {"buyer_marketing": "allowed"})
    monkeypatch.setattr(photo_packer, "build", lambda *a, **k: [])
    return deals


@pytest.mark.parametrize("text", ["What's the occupancy and can I get photos?", "Is the address confirmed for the walkthrough?",
                                  "Send me the photos please."])
def test_a_confirmed_buyer_asking_about_the_deal_gets_no_generic_pitch(ledger, text):
    assert brain.confirmed_on_live_deal(BUYER)
    assert brain.buyer_packet_reply(Inb("<later-2>"), {"state": "OH"}, {}, text, NOW, "Ali") is None
    assert brain.buyer_packet_reply(Inb("<later-3>"), {"state": "OH"}, {}, text, NOW, "Ali", fallback=True) is None


def test_asking_for_other_deals_never_repitches_the_confirmed_one(ledger):
    out = brain.buyer_packet_reply(Inb("<later-4>"), {"state": "OH"}, {}, "What deals do you have?", NOW, "Ali", fallback=True)
    assert out is not None and "d1" not in out[2] + out[3]


def test_the_confirmation_message_itself_still_releases_the_details(ledger):
    out = brain.buyer_packet_reply(Inb("<confirm-1>"), {"state": "OH"}, {}, "Confirmed", NOW, "Ali")
    assert out[0].startswith("Hi Ali,") and "Thanks for confirming" in out[0] and "closest matches" not in out[0]


def test_switch_off_restores_the_old_pitch(ledger, monkeypatch):
    monkeypatch.setattr(brain, "CONFIRMED_NO_GENERIC", False)
    out = brain.buyer_packet_reply(Inb("<later-5>"), {"state": "OH"}, {}, "Send me the photos please.", NOW, "Ali", fallback=True)
    assert out is not None and "closest matches" in out[0]
