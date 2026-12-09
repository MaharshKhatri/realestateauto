"""v5.6 item 21: a buyer who sends a buy box gets the top two matching deals, warm ones (the seller is talking) first, redacted (no street, ZIP,
agent or exact price) with the "Confirmed" ask; never "I don't have a deal today"."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from engine import anthropic_dispo_brain as brain, deal_ledger, sms_negotiator

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


def deal(i, *, warm, zipcode="48205", ask=62000):
    return {"id": f"d{i}", "street": f"{i}0 Elm St", "city": "Detroit", "state": "MI", "zip": zipcode, "beds": "3", "ask": ask,
            "stage": "FLOOR_CONFIRMED" if warm else "INQUIRY", "priority": 1,
            "last_seller_at": (NOW - timedelta(days=2 if warm else 40)).isoformat(), "facts": {"occupancy": "vacant"}}


def test_warm_deals_rank_first():
    deals = [deal(1, warm=False), deal(2, warm=True), deal(3, warm=False), deal(4, warm=True)]
    ranked = brain.matching_buyer_deals(deals, {"max_price": 100000}, "Detroit 48205 up to 100k")
    assert [d["id"] for d in ranked][:2] == ["d2", "d4"]
    assert deal_ledger.is_warm(deal(2, warm=True), NOW) and not deal_ledger.is_warm(deal(1, warm=False), NOW)


def test_the_sms_teaser_has_no_zip_and_no_exact_price():
    t = sms_negotiator._teaser(deal(1, warm=True))
    assert "48205" not in t and "$62,000" not in t and "$50K-$75K" in t and "Elm" not in t


@pytest.mark.parametrize("text", ["I don't have a deal today.", "Sorry, I don't have anything that fits right now.", "No deals today, will keep you posted.",
                                  "Nothing right now."])
def test_never_tell_a_buyer_we_have_no_deal(text):
    assert sms_negotiator.NO_DEAL.search(text)


def test_the_email_pitch_lists_two_redacted_matches_with_the_confirmed_ask(tmp_path, monkeypatch):
    deals = {d["id"]: d for d in (deal(1, warm=False), deal(2, warm=True), deal(3, warm=True))}
    file = tmp_path / "deals_ledger.json"
    file.write_text(json.dumps({"deals": deals}))
    monkeypatch.setattr(deal_ledger, "path", lambda: file)
    monkeypatch.setattr(brain, "registry", lambda: [])
    from engine import ai_negotiator, photo_packer
    monkeypatch.setattr(ai_negotiator, "state_info", lambda st, d=None: {"buyer_marketing": "allowed"})
    monkeypatch.setattr(photo_packer, "build", lambda *a, **k: [])

    class Inb:
        sender, sender_name, message_id, in_reply_to, references, subject = "buyer@fundco.example.test", "Pat", "<b1>", "", (), "Re: Detroit"

    out = brain.buyer_packet_reply(Inb(), {"state": "MI"}, {}, "My buy box: Detroit 48205, up to 100k, 3 beds", NOW, "Pat")
    body = out[0]
    assert body.startswith("Hi Pat,") and "closest matches" in body and 'Reply "Confirmed"' in body
    assert "48205" not in body and "Elm" not in body and "$62,000" not in body
    assert sorted(out[2]) == ["d2", "d3"]                                     # the two warm deals, terms asked on both
    assert not re.search(r"don'?t have", body, re.I)
