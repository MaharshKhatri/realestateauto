"""v5.6 item 9: "off the market" marks a deal DEAD unless "back on" comes before it."""
import pytest

from engine import deal_ledger
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture


@pytest.mark.parametrize("text", ["We're taking it off the market.", "It is off the market", "Seller pulled it off the market today."])
def test_off_the_market_is_dead(text):
    assert deal_ledger.DEAD.search(text)


@pytest.mark.parametrize("text", ["It came back on the market after being off the market.", "Back on and off the market twice, still available.",
                                  "It's back on the market.", "Still available."])
def test_back_on_is_live(text):
    assert not deal_ledger.DEAD.search(text)


@pytest.mark.parametrize("text", ["already sold", "It has sold.", "no longer available", "Listing withdrawn", "The deal is dead."])
def test_existing_dead_words_still_work(text):
    assert deal_ledger.DEAD.search(text)


def test_sms_off_the_market_marks_the_deal_dead(live):  # noqa: F811
    key = seller_deal()
    live.inbound("The seller is taking it off the market.")
    assert deal_ledger.doc()["deals"][key]["stage"] == "DEAD"
    key2 = seller_deal()
    assert key2 == key


def test_sms_back_on_the_market_stays_live(live):  # noqa: F811
    key = seller_deal()
    live.inbound("It was off the market for a week but it's back on the market now. Back on and off the market is done.")
    assert deal_ledger.doc()["deals"][key]["stage"] != "DEAD"
