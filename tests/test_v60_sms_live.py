"""v6.0 item 8 / v6.1 item 4 through the live Telnyx webhook: a bare "No" sends nothing; a dead thread's positive text reopens it."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine import deal_ledger, desk_state  # noqa: E402
from test_v52_autonomous_sms import live, seller_deal  # noqa: E402,F401 - fixture


def test_a_bare_no_is_a_pass_and_nothing_is_sent(live):  # noqa: F811
    key = seller_deal()
    live.inbound("No")
    assert live.sent == []
    deal = deal_ledger.doc()["deals"][key]
    assert deal.get("sms_pass_at") and deal["passes"]


def test_a_positive_text_reopens_a_dead_thread(live):  # noqa: F811
    key = seller_deal()
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key].update(stage="DEAD", priority=9)
    live.inbound("See if we can get the $54k")
    assert deal_ledger.doc()["deals"][key]["stage"] != "DEAD"
