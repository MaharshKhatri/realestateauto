"""v6.2 step 3c: walkthrough dates. "Monday the 14th at 2:30" is Dec 14 at 2:30 PM (it had been stored as Dec 10, our proposed day), a weekday
that disagrees with the date keeps the date and is flagged, nothing in the past is stored, and a walkthrough is confirmed only when they wrote a
day and a time AND said yes. Invented streets and names."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from engine import deal_ledger, walkthroughs

ET = ZoneInfo("America/New_York")
REF = datetime(2026, 12, 9, 15, 0, tzinfo=ET)                  # Wednesday Dec 9


@pytest.mark.parametrize("text,want,flag", [
    ("Monday the 14th at 2:30", datetime(2026, 12, 14, 14, 30, tzinfo=ET), ""),
    ("Yes, Monday the 14th at 2:30 works", datetime(2026, 12, 14, 14, 30, tzinfo=ET), ""),
    ("Tuesday the 14th at 2:30pm", datetime(2026, 12, 14, 14, 30, tzinfo=ET), "weekday_mismatch"),
    ("Dec 14 at 2:30pm", datetime(2026, 12, 14, 14, 30, tzinfo=ET), ""),
    ("12/14 at noon", datetime(2026, 12, 14, 12, 0, tzinfo=ET), ""),
    ("Thursday at 1pm", datetime(2026, 12, 10, 13, 0, tzinfo=ET), ""),
    ("tomorrow at 10am", datetime(2026, 12, 10, 10, 0, tzinfo=ET), ""),
])
def test_day_and_time_are_read_together(text, want, flag):
    when, f = deal_ledger.parse_day_time(text, REF, ET)
    assert when == want and f == flag


@pytest.mark.parametrize("text", ["yes", "Monday works", "at 2:30", "today at 9am", "2026-12-01 at 2pm"])
def test_no_day_no_time_or_the_past_is_never_a_slot(text):
    assert deal_ledger.slot(text, REF, ET) is None


@pytest.mark.parametrize("text,confirmed", [
    ("Yes, Monday the 14th at 2:30 works", True),
    ("Monday the 14th at 2:30", False),                       # their proposal, no yes
    ("Yes", False),                                            # a yes with no day and time
    ("Can we do Monday the 14th at 2:30?", False),
    ("Sorry, Monday the 14th at 2:30 doesn't work", False),
])
def test_confirmed_needs_their_day_time_and_a_yes(text, confirmed):
    assert bool(deal_ledger.confirmed_slot(text, REF, ET)) is confirmed


def test_a_time_with_a_named_day_never_lands_on_our_proposed_day():
    ours = datetime(2026, 12, 10, 13, 0, tzinfo=ET)
    assert walkthroughs._when_named_day("Monday the 14th at 2:30")
    assert not walkthroughs._when_named_day("could we make it 2:30?")
    assert walkthroughs._alt_time("could we make it 2:30?", ours) == datetime(2026, 12, 10, 14, 30, tzinfo=ET)
