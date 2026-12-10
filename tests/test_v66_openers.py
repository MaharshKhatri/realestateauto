"""v6.6 Part F: openers that respect people's time, and Touch 2 / 3 only to a person who never replied anywhere."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from engine import conversation as cv
from engine import free_lead_sourcing as fls

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
C = {"agent_name": "Pat Example", "street": "14 Example St", "city": "Columbus", "state": "OH", "zip": "43205"}


def above_signoff(body: str) -> str:
    return body.split("\nThanks,")[0]


@pytest.mark.parametrize("extra", [{}, {"photo_count": 12}, {"property_class": "land"}, {"description": "Estate sale, probate approval required."}])
def test_touch1_is_two_sentences_with_one_question_and_no_price_ask(extra):
    body = fls.touch1_listing_body({**C, **extra})
    top = above_signoff(body).split("\n\n", 1)[1]
    assert top.count("?") == 1 and len(re.findall(r"[.?!](?:\s|$)", top)) == 2, top
    low = top.lower()
    assert "price" not in low and "$" not in top and "in mind" not in low and "(1)" not in top


def test_no_photo_ask_when_the_listing_shows_five_or_more():
    assert "photos" in fls.touch1_listing_body({**C, "photo_count": 2})
    assert "photos" not in above_signoff(fls.touch1_listing_body({**C, "photo_count": 5}))


def test_indiana_lines_are_unchanged():
    body = fls.touch1_listing_body({**C, "state": "IN", "city": "Indianapolis", "zip": "46201"})
    assert body.startswith("This solicitation is not from a licensed real estate professional.")


def test_photo_count_reads_the_payload_before_the_strip():
    assert fls.photo_count({"alt_photos": "http://a/1.jpg, http://a/2.jpg", "primary_photo": "http://a/0.jpg"}) == 3
    assert fls.photo_count({"raw": {"photos": [{"href": "x"}] * 7}}) == 7
    assert fls.photo_count({}) == 0


def _touch(to, kind, at, street="14 Example St"):
    cv.record(to, channel="email", direction="out", kind=kind, text="Hi Pat,\n\nIs 14 Example St still available?", mailbox="pool1",
              street=street, ts=at, message_id=f"<{kind}-{at.isoformat()}-{street}@x>")


def test_touch2_and_touch3_only_to_a_person_who_never_replied_anywhere():
    agent = "pat.example@gmail.com"
    _touch(agent, "touch1", T0, street="9 Demo Ct")
    cv.record(agent, channel="email", direction="in", text="Not that one, sorry.", ts=T0 + timedelta(hours=2), street="9 Demo Ct",
              mailbox="pool4", message_id="<r@y>")
    cv.record(agent, channel="email", direction="out", kind="reply", text="Hi Pat,\n\nUnderstood, thanks.", ts=T0 + timedelta(hours=3),
              street="9 Demo Ct", mailbox="pool4", message_id="<r2@x>")
    _touch(agent, "touch1", T0 + timedelta(days=20))
    for kind in ("touch2", "touch3"):
        d = cv.may_send(agent, "email", kind, "Hi Pat,\n\nIs 14 Example St still available?", "14 Example St", T0 + timedelta(days=25))
        assert not d and d.reason == f"{kind}_after_reply"
    fresh = "lee.sample@example.com"
    _touch(fresh, "touch1", T0)
    assert cv.may_send(fresh, "email", "touch2", "Hi Lee, just floating this back. Is 14 Example St still available?", "14 Example St",
                       T0 + timedelta(days=3)).ok


def test_the_cold_cap_ends_the_sequence():
    agent = "kim.test@example.com"
    for i, kind in enumerate(("touch1", "touch2", "touch3")):
        _touch(agent, kind, T0 + timedelta(days=3 * i))
    d = cv.may_send(agent, "email", "touch4", "Hi Kim, last note on 14 Example St?", "14 Example St", T0 + timedelta(days=12))
    assert not d and d.reason == "cold_cap"


def test_an_unreadable_mailbox_means_no_touch2_from_the_sender(monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import national_autopilot as na
    rec = {"to": "lee.sample@example.com", "street": "14 Example St", "timestamp": T0.isoformat(), "account": "pool1"}
    why = na.touch2_skip_reason(rec, ctx=None, queue=[], inbound_by_acct={"pool1": []}, unreadable={"pool7": "TimeoutError"}, sent=None,
                                own=set(), our_mids=set(), statuses={}, now=T0 + timedelta(days=3))
    assert why and why.startswith("cannot tell: mailbox pool7")
