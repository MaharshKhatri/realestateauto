"""v6.6 Part B: may_send, the one gate, against invented threads modeled on the 2026-12-09 audit."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import conversation as cv

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
AGENT = "pat.example@gmail.com"
ST = "14 Example St"


def out(body, *, kind="touch1", at=T0, mailbox="pool7", street=ST, to=AGENT, mid=None):
    cv.record(to, channel="email", direction="out", kind=kind, text=body, mailbox=mailbox, street=street, ts=at,
              message_id=mid or f"<{kind}-{at.isoformat()}-{street}@x>")


def inn(text, *, at, mailbox="pool7", street=ST, frm=AGENT, mid=None, name=""):
    cv.record(frm, channel="email", direction="in", text=text, mailbox=mailbox, street=street, ts=at,
              message_id=mid or f"<in-{at.isoformat()}@y>", display_name=name)


TOUCH1 = "Hi Pat,\n\nI'm an individual investor interested in 14 Example St. Is it still available? What price does the seller have in mind?"


def test_the_55k_thread_never_asks_the_net_again_and_never_sends_the_backup_line():
    out(TOUCH1)
    inn("Hi Maharsh, my seller would sell the property for 55,000. Roof is newer.", at=T0 + timedelta(hours=5))
    d = cv.may_send(AGENT, "email", "reply", "Hi Pat,\n\nThanks. What would the seller need to net on an as-is cash close?", ST,
                    T0 + timedelta(hours=6), mailbox="pool7")
    assert not d and d.reason == "reask:price_floor"
    out("Hi Pat,\n\nThanks, I'm running the numbers.", kind="reply", at=T0 + timedelta(hours=6))
    d = cv.may_send(AGENT, "email", "warm_followup", "Hi Pat,\n\nPlease keep me in mind as a cash backup if the current contract falls through.",
                    ST, T0 + timedelta(days=5), mailbox="pool7")
    assert not d and d.reason in ("generic:backup", "backup_on_open_thread")


def test_a_reply_in_another_mailbox_stops_the_bump_from_the_first():
    out(TOUCH1, mailbox="pool7")
    inn("It's available and vacant.", at=T0 + timedelta(hours=30), mailbox="pool3")
    d = cv.may_send(AGENT, "email", "touch2", "Hi Pat, just floating this back to the top. Is 14 Example St still available?", ST,
                    T0 + timedelta(hours=73), mailbox="pool7")
    assert not d and d.reason == "ball_with_them"


def test_an_sms_reply_from_the_same_agent_stops_the_email_touch2():
    out(TOUCH1)
    cv.link(AGENT, "(614) 555-0142")
    cv.record("6145550142", channel="sms", direction="in", text="Still available, call me", ts=T0 + timedelta(hours=20))
    d = cv.may_send(AGENT, "email", "touch2", "Hi Pat, just floating this back. Is it still available?", ST, T0 + timedelta(hours=73), mailbox="pool7")
    assert not d and d.reason == "ball_with_them"


def test_a_phone_in_their_signature_links_the_text_thread():
    out(TOUCH1)
    inn("It's vacant.\n\nThanks,\nPat Example\nExample Realty\n(614) 555-0177", at=T0 + timedelta(hours=3))
    out("Hi Pat,\n\nThanks. Do you know the rough ages of the roof, furnace and water heater?", kind="reply", at=T0 + timedelta(hours=4))
    cv.record("614-555-0177", channel="sms", direction="in", text="Roof is 10 years", ts=T0 + timedelta(hours=8))
    assert cv.person_state(AGENT).ball == "them"


def test_an_office_phone_never_merges_two_agents():
    cv.link("a@example-realty.com", "6145550100")
    cv.link("b@example-realty.com", "6145550100")
    a, b = cv.person_state("a@example-realty.com"), cv.person_state("b@example-realty.com")
    assert a.person != b.person


def test_four_listings_one_agent_get_one_sequence_not_four():
    for i, street in enumerate(("1 Example St", "2 Example St", "3 Example St")):
        out(TOUCH1.replace("14 Example St", street), street=street, at=T0 + timedelta(days=i * 4))
    d = cv.may_send(AGENT, "email", "touch1", "Hi Pat,\n\nIs 4 Example St still available?", "4 Example St", T0 + timedelta(days=13), mailbox="pool7")
    assert not d and d.reason in ("cold_cap", "one_live_thread")


def test_a_second_listing_waits_while_the_first_is_live():
    out(TOUCH1, street="1 Example St")
    d = cv.may_send(AGENT, "email", "touch1", "Hi Pat,\n\nIs 2 Example St still available?", "2 Example St", T0 + timedelta(days=2), mailbox="pool7")
    assert not d and d.reason == "one_live_thread"


def test_annoyed_gets_one_salvage_and_nothing_else():
    out(TOUCH1)
    inn("I've been receiving so many of these type emails.", at=T0 + timedelta(days=1))
    assert cv.may_send(AGENT, "email", "reply", "Hi Pat,\n\nUnderstood.", ST, T0 + timedelta(days=1, hours=1), mailbox="pool7").reason == "annoyed"
    assert cv.may_send(AGENT, "email", "salvage", "Hi Pat,\n\nSorry for the extra emails on 14 Example St, that's on me.", ST,
                       T0 + timedelta(days=1, hours=1), mailbox="pool7")
    cv.mark_salvaged(AGENT, "SALVAGE", ST)
    assert cv.may_send(AGENT, "email", "salvage", "Hi Pat,\n\nSorry again.", ST, T0 + timedelta(days=2), mailbox="pool7").reason in ("annoyed", "salvage_once")


def test_hi_there_is_refused_when_we_know_their_name():
    out(TOUCH1)
    inn("Yes it's available.\n\nThanks,\nKristy", at=T0 + timedelta(hours=2))
    d = cv.may_send(AGENT, "email", "reply", "Hi there,\n\nThanks for confirming. Is it vacant or occupied?", ST, T0 + timedelta(hours=3), mailbox="pool7")
    assert not d and d.reason == "greeting_hi_there"
    assert cv.best_first_name(AGENT) == "Kristy"


def test_the_same_offer_after_too_far_apart_is_refused():
    out(TOUCH1)
    inn("Seller needs to be at $92,000.", at=T0 + timedelta(hours=2))
    out("Hi Pat,\n\nI could offer $79,500 cash as-is.", kind="reply", at=T0 + timedelta(hours=3))
    inn("Thanks for the offer. $79,500 is too far apart. You'll need to come up.", at=T0 + timedelta(hours=5))
    d = cv.may_send(AGENT, "email", "reply", "Hi Pat,\n\nMy number is still $79,500 cash as-is.", ST, T0 + timedelta(hours=6), mailbox="pool7")
    assert not d and d.reason == "repeat_number:79500"


def test_an_identical_body_is_never_sent_twice_in_a_week():
    out(TOUCH1)
    inn("Aren't they all?", at=T0 + timedelta(hours=1))
    body = "Hi Pat,\n\nThanks for the details. Is the seller open to an as-is cash offer?"
    out(body, kind="reply", at=T0 + timedelta(hours=2))
    inn("If it will get them close to what they want.", at=T0 + timedelta(hours=3))
    d = cv.may_send(AGENT, "email", "reply", body, ST, T0 + timedelta(hours=4), mailbox="pool7")
    assert not d and d.reason in ("duplicate_body", "reask:offer_open")


def test_answer_first_refuses_a_draft_that_ignores_their_question():
    out(TOUCH1)
    inn("Do you have a phone number I can reach you at?", at=T0 + timedelta(hours=1))
    d = cv.may_send(AGENT, "email", "reply", "Hi Pat,\n\nThanks for the details.", ST, T0 + timedelta(hours=2), mailbox="pool7")
    assert not d and d.reason == "unanswered_question:phone"
    assert cv.may_send(AGENT, "email", "reply", "Hi Pat,\n\nE-mail or text is fastest for me.", ST, T0 + timedelta(hours=2), mailbox="pool7")


def test_cold_cap_three_touches_to_someone_who_never_replied():
    out(TOUCH1)
    out("Hi Pat, just floating this back to the top. Is 14 Example St still available?", kind="touch2", at=T0 + timedelta(days=3))
    out("Hi Pat,\n\nI'll close my file for now.", kind="touch3", at=T0 + timedelta(days=6))
    d = cv.may_send(AGENT, "email", "touch3", "Hi Pat,\n\nAnything new?", ST, T0 + timedelta(days=10), mailbox="pool7")
    assert not d and d.reason == "cold_cap"


def test_warm_cadence_72h_then_14_days_then_stop():
    out(TOUCH1)
    inn("It's vacant.", at=T0 + timedelta(hours=1))
    out("Hi Pat,\n\nThanks. Do you know the rough ages of the roof, furnace and water heater?", kind="reply", at=T0 + timedelta(hours=2))
    bump = "Hi Pat,\n\nI'm still working through my numbers on 14 Example St."
    assert cv.may_send(AGENT, "email", "warm_followup", bump, ST, T0 + timedelta(hours=40), mailbox="pool7").reason == "warm_wait_72h"
    assert cv.may_send(AGENT, "email", "warm_followup", bump, ST, T0 + timedelta(hours=80), mailbox="pool7")
    out(bump, kind="warm_followup", at=T0 + timedelta(hours=80))
    assert cv.may_send(AGENT, "email", "warm_followup", bump + " Ok?", ST, T0 + timedelta(days=8), mailbox="pool7").reason == "warm_quiet_14d"
    out(bump + " Still there?", kind="warm_followup", at=T0 + timedelta(days=20))
    assert cv.may_send(AGENT, "email", "warm_followup", bump + " Hello?", ST, T0 + timedelta(days=40), mailbox="pool7").reason == "warm_done"


def test_sticky_mailbox_and_its_fallback():
    out(TOUCH1, mailbox="pool7")
    assert cv.may_send(AGENT, "email", "touch2", "Hi Pat, is 14 Example St still available?", ST, T0 + timedelta(days=4),
                       mailbox="pool2").reason == "not_owner_mailbox:pool7"
    assert cv.may_send(AGENT, "email", "touch2", "Hi Pat, is 14 Example St still available?", ST, T0 + timedelta(days=4),
                       mailbox="pool2", healthy_mailboxes={"pool2", "pool3"})


def test_one_channel_a_day():
    out(TOUCH1, at=T0)
    cv.link(AGENT, "6145550142")
    d = cv.may_send("6145550142", "sms", "touch2", "Pat, is 14 Example St still available?", ST, T0 + timedelta(hours=2))
    assert not d and d.reason in ("one_channel_a_day", "daily_cap")


def test_reask_after_72_hours_once_never_a_third_time():
    out(TOUCH1)
    q = "Hi Pat,\n\nIs it vacant or occupied?"
    out(q, kind="touch2", at=T0 + timedelta(days=3))
    assert cv.may_send(AGENT, "email", "touch3", "Hi Pat,\n\nIs it vacant or tenant-occupied?", ST, T0 + timedelta(days=4),
                       mailbox="pool7").reason in ("reask_too_soon:occupancy", "cold_cap")


def test_the_store_fails_closed(monkeypatch):
    def broken(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(cv, "connect", broken)
    d = cv.may_send(AGENT, "email", "touch1", "Hi Pat", ST, T0, mailbox="pool7")
    assert not d and d.reason == "conversation_store_unreadable"
    assert cv.record(AGENT, channel="email", direction="out", text="x") is False        # recording never raises


def test_events_are_append_only():
    out(TOUCH1)
    with cv.connect() as con:
        with pytest.raises(Exception):
            con.execute("UPDATE events SET kind='x'")
        with pytest.raises(Exception):
            con.execute("DELETE FROM events")


def test_no_message_text_is_stored():
    out(TOUCH1)
    inn("Seller would sell for 55,000, tenant in place, call Pat at (614) 555-0177", at=T0 + timedelta(hours=1))
    with cv.connect() as con:
        blob = " ".join(str(v) for r in con.execute("SELECT * FROM events") for v in tuple(r))
    assert "tenant in place" not in blob and "555-0177" not in blob and "would sell" not in blob


def test_backfill_is_idempotent():
    sends = [{"to": AGENT, "timestamp": T0.isoformat(), "_ts": T0, "kind": "touch1", "account": "pool7", "street": ST, "message_id": "<a@x>"}]
    sms = [{"id": 7, "phone": "6145550142", "body": "it's vacant", "at": (T0 + timedelta(hours=1)).isoformat(), "direction": "in"}]
    first = cv.backfill(30, sends=sends, sms_rows=sms, mail=[], now=T0 + timedelta(days=1))
    second = cv.backfill(30, sends=sends, sms_rows=sms, mail=[], now=T0 + timedelta(days=1))
    assert first["added"] == 2 and second["added"] == 0
    assert cv.backfill(30, sends=sends, sms_rows=sms, mail=[], dry_run=True)["sends"] == 1
