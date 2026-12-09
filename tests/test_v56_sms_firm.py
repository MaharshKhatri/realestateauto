"""v5.6 item 6: in the SMS negotiator a firm / too-low answer never gets a number the seller side already turned down; the
reply asks what the seller needs to net (once), and the rejected number is recorded on the deal."""
from engine import deal_ledger, desk_state, sms_negotiator
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture


def offered(key, price):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key]["sms_counters"] = {"evt0": price}


def test_firm_answer_records_the_rejection_and_asks_for_the_net(live):  # noqa: F811
    key = seller_deal()
    offered(key, 40000)
    live.inbound("That's too low, the seller is firm at list price.")
    deal = deal_ledger.doc()["deals"][key]
    assert 40000 in deal_ledger.rejected_prices(deal)
    text = live.sent[-1]["text"]
    assert "$" not in text and "40,000" not in text
    assert "net" in text and text == sms_negotiator.SELLER_NET_ASK


def test_a_rejected_number_is_never_offered_again(live):  # noqa: F811
    key = seller_deal()
    offered(key, 40000)
    live.inbound("No, that's too low. Firm.")
    live.inbound("What can you pay?")
    assert all("$40,000" not in row["text"] for row in live.sent)


def test_firm_with_a_known_net_does_not_ask_again(live):  # noqa: F811
    key = seller_deal(facts={"price_floor": 85000})
    offered(key, 40000)
    live.inbound("Seller is firm, no less than asking.")
    text = live.sent[-1]["text"]
    assert "net" not in text and "$" not in text and "backup" in text
