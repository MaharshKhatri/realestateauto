"""v6.2c-2 item 1 (operator 2026-12-10): never offer or agree to a live walkthrough, FaceTime included. Ask for a recorded video, or offer
that our cash buyer walks it on the lockbox (only when a cash buyer in that metro is on file)."""
from __future__ import annotations

import pytest

from engine import human_copy as hc
from engine import walkthrough_policy as wp


@pytest.mark.parametrize("text", [
    "Could we do a quick FaceTime walk of it?",
    "Happy to hop on a Face Time this afternoon.",
    "Would Tuesday at 2 PM work for a video walkthrough?",
    "Sure, a video call tomorrow works.",
    "Let's do a live walkthrough on Zoom.",
    "A Zoom call works for me.",
    "Could you give me a live video tour?",
    "Can you walk me through it on video?",
])
def test_every_live_form_is_refused_by_the_shared_lint(text):
    assert wp.live_words(text)
    assert any("live-walkthrough" in p for p in hc.lint(f"Hi Pat,\n\n{text}"))


@pytest.mark.parametrize("text", [
    wp.VIDEO_ONLY_LINE, wp.VIDEO_OR_BUYER_LINE, wp.VIDEO_THANKS,
    "Could you send a 3-minute video walk-through?",
    "A recorded video walkthrough is perfect.",
    "Is there a virtual tour link on the listing?",
    "I'll walk through the numbers with you.",
])
def test_recorded_video_and_the_lockbox_buyer_are_fine(text):
    assert not wp.live_words(text), text


def test_the_buyer_walk_is_offered_only_with_a_cash_buyer_on_file():
    assert wp.line(has_buyer=True) == wp.VIDEO_OR_BUYER_LINE and "lockbox" in wp.VIDEO_OR_BUYER_LINE
    assert wp.line(has_buyer=False) == wp.VIDEO_ONLY_LINE and "buyer" not in wp.VIDEO_ONLY_LINE
    for line in (wp.VIDEO_ONLY_LINE, wp.VIDEO_OR_BUYER_LINE):
        assert "?" in line and "recorded phone video" in line and not hc.attendance_words(line)


def test_every_standard_copy_helper_follows_the_rule():
    from engine import walkthroughs as wt
    for text in (hc.walk_clause(), hc.walk_sentence(), hc.agent_showing_line(), wt.VIDEO_ASK, wt.BUYER_ASK, wt.VIDEO_ONLY, wt.VIDEO_THANKS,
                 wt.RESCUE.format(day="Thursday")):
        assert not wp.live_words(text) and "FaceTime" not in text, text


def test_the_sms_reservation_point_refuses_a_live_walkthrough_text():
    import inspect

    from engine import sms_gateway
    src = inspect.getsource(sms_gateway)
    assert "walkthrough_policy.problems(body)" in src


def test_the_reply_brain_replaces_a_live_video_time_with_the_recorded_video_line():
    from datetime import datetime, timezone

    from engine import reply_brain as rb
    now = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    out = rb.write(guide="Hi Pat,\n\nCould we FaceTime Tuesday at 2 PM?", inbound="Sure.", now=now, name="Pat", use_model=False)[0]
    assert "FaceTime" not in out and "recorded phone video" in out
