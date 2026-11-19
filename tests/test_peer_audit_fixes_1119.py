"""Fixes from the overnight session's re-check of 1fac8c7 (2026-11-19)."""
from __future__ import annotations

from engine import cold_guard
from engine import human_copy as hc


def test_a_recipients_policy_bounce_is_not_googles_block():
    for rcpt in ("550 5.7.1 Rejected by Mimecast: spam content detected", "550 5.7.1 Rejected: sender reputation",
                 "550 5.7.1 Message blocked by our corporate filter policy"):
        assert not cold_guard.google_own_block(rcpt), rcpt
    policy = "550 5.7.1 Message blocked by our corporate filter policy"
    google = "550 5.7.1 Our system has detected that this message is likely unsolicited mail"
    assert cold_guard.google_own_block(google) and not cold_guard.google_own_block(policy)
    assert cold_guard.google_own_block("421 4.7.28 Gmail has detected an unusual rate") and cold_guard.google_own_block("550 5.4.5 daily limit")


def test_ordinary_negotiation_replies_are_not_attendance_but_meeting_at_the_house_is():
    for ok in ("I can meet at $395,000", "I can meet them halfway", "we can meet at 395,000 if closing is fast",
               "happy to meet your deadline", "I can meet you at $395,000", "I'll meet you on price",
               "I can meet the seller halfway", "I can meet at 395k"):
        assert not hc.attendance_words(ok), ok
    for bad in ("I'll meet you there at 2", "I'll meet the seller at the house", "I can meet at 2pm Thursday",
                "I can meet at 400 Main St", "I can meet at 395 Oak Ave", "I can meet you at 400"):
        assert hc.attendance_words(bad), bad


def test_pa_gets_no_automatic_partner_note():
    from engine import partner_blast as pb
    from core.states import assignable
    assert not assignable("PA") and assignable("NJ")
    assert "assignable" in open(pb.__file__).read().split("def auto_spec")[1].split("def ")[0]
