from datetime import datetime, timezone
from unittest.mock import patch

from engine import buyer_targets as bt

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def test_stale_or_withdrawn_confirmation_never_starts_another_blast():
    with patch.object(bt, "CONFIRMED_NEEDS_COMMITMENT", True):
        for price in (None, 0, -1, "NaN", "inf", 55000):
            buyer = dict(anti_circumvention_confirmed=True, committed_price=price, withdrawn=price == 55000)
            deal = dict(stage="UNDER_CONTRACT", status="buyer_confirmed", buyers={"one": buyer},
                        buyer_hunt_done_at="old", human_only=True, accepted_at="yesterday")
            for _ in range(2):
                assert not bt.mark_hunt(deal, NOW)
                assert deal["status"] == "buyer_unconfirmed_review"
                assert deal["human_only"] and deal["stage"] == "UNDER_CONTRACT"
                assert "buyer_hunt_done_at" not in deal and "buyer_hunt_at" not in deal
            buyer.update(committed_price="$56,000", withdrawn=False)
            assert not bt.mark_hunt(deal, NOW)
            assert deal["status"] == "buyer_confirmed"


def test_closed_deals_are_unchanged():
    for stage in bt.CLOSED:
        deal = dict(stage=stage, status="buyer_confirmed", buyer_hunt_at="old")
        before = deal.copy()
        assert not bt.mark_hunt(deal, NOW)
        assert deal == before
