"""v8.2.13: one buyer teaser per buyer address a day across deals (Dec 17-18: five "Still buying in Dayton?" e-mails to one buyer,
one per Dayton deal, from three mailboxes). Signed-deal contract pitches are not teasers and are not capped here."""
from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 12, 18, 19, tzinfo=timezone.utc)
BUYER = "kyle@buyerco.example.test"


def _deals(kind="metro_pitch", status="sent", hours_ago=3, to=BUYER):
    return {"k1": {"actions": {"a1": {"kind": kind, "to": to, "status": status,
                                      "updated": (NOW - timedelta(hours=hours_ago)).isoformat()}}},
            "k2": {"actions": {"a2": {"kind": "pitch", "to": to, "status": "pending"}}}}


def test_a_teaser_sent_today_on_another_deal_holds_the_next_one():
    from engine import desk_dispatch
    assert desk_dispatch.teased_recently(_deals(), BUYER, NOW)
    assert desk_dispatch.teased_recently(_deals(kind="pitch", status="reserved"), BUYER, NOW)


def test_yesterdays_teaser_other_buyers_and_unsent_rows_do_not_count():
    from engine import desk_dispatch
    assert not desk_dispatch.teased_recently(_deals(hours_ago=25), BUYER, NOW)
    assert not desk_dispatch.teased_recently(_deals(to="other@buyerco.example.test"), BUYER, NOW)
    assert not desk_dispatch.teased_recently(_deals(status="skipped"), BUYER, NOW)
    assert not desk_dispatch.teased_recently(_deals(kind="address_and_window"), BUYER, NOW)


def test_a_sent_teaser_with_no_readable_time_counts_as_today():
    from engine import desk_dispatch
    deals = {"k1": {"actions": {"a1": {"kind": "pitch", "to": BUYER, "status": "sent", "updated": "garbage"}}}}
    assert desk_dispatch.teased_recently(deals, BUYER, NOW)
