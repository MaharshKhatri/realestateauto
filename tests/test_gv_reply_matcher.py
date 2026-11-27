"""Google Voice text-reply attribution (engine/gv_reply_matcher.py): parsing the relay mail, attributing a text to a house, and the numbers-only store.
All names, numbers and streets are invented."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import gv_reply_matcher as gv

REC = {"joy@kingexample.com": {"street": "1043 Seymour Ave", "name": "Joy Marshall", "track": "deal"},
       "sam@otherbrokers.example.com": {"street": "22 Oak Ct", "name": "Sam Rivera", "track": "deal"},
       "buyer@fundco.example.com": {"street": "Fund Co", "name": "Pat Buyer", "track": "partner"}}
KEY = lambda s: " ".join(__import__("re").findall(r"[a-z0-9]+", str(s).lower()))          # noqa: E731


# -- numbers ------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,want", [("(614) 555-0142", "6145550142"), ("+1 614-555-0142", "6145550142"), ("16145550142", "6145550142"), ("614.555.0142", "6145550142"),
                                      ("555-0142", None), ("1234567890", None), ("", None), (None, None), ("(114) 555-0142", None)])
def test_norm_phone(raw, want):
    assert gv.norm_phone(raw) == want


def test_fmt_phone():
    assert gv.fmt_phone("6145550142") == "(614) 555-0142" and gv.fmt_phone("") == ""


# -- the relay mail ---------------------------------------------------------------------------------------------------------------
RELAY = "12125550001.16145550142.AbCdEf123@txt.voice.google.com"


def test_the_relay_address_holds_both_numbers_and_the_one_in_the_subject_is_the_texters():
    assert gv.is_relay(RELAY) and gv.is_relay("voice-noreply@google.com") and not gv.is_relay("joy@kingexample.com") and not gv.is_relay("x@evil.example.com")
    assert gv.relay_numbers(RELAY) == ["2125550001", "6145550142"]
    assert gv.relay_phone(RELAY, "New text message from (614) 555-0142") == "6145550142"
    assert gv.relay_phone(RELAY, "New text message from (212) 555-0001") == "2125550001"       # the subject decides: it names the sender
    assert gv.relay_phone(RELAY, "New text message from Joy Marshall") == "6145550142"           # a contact name: the second number is theirs
    assert gv.relay_phone("voice-noreply@google.com", "New voicemail from (513) 555-0188") == "5135550188"
    assert gv.relay_phone("joy@kingexample.com", "hello") is None


@pytest.mark.parametrize("sender,subject,want", [
    (RELAY, "New text message from (614) 555-0142", "text"), (RELAY, "New text message from Joy Marshall", "text"), (RELAY, "Joy Marshall", "text"),
    ("voice-noreply@google.com", "New voicemail from (513) 555-0188", "voicemail"), ("voice-noreply@google.com", "Missed call from (513) 555-0188", "missed_call"),
    ("voice-noreply@google.com", "Your Google Voice account", None), ("joy@kingexample.com", "New text message from Joy", None),
    ("spoof@txt.voice.google.com.evil.example.com", "New text message from x", None)])
def test_kind(sender, subject, want):
    assert gv.kind(sender, subject) == want


def test_the_contact_name_comes_from_the_from_header_and_a_bare_number_is_no_name():
    assert gv.display_name(f'"Joy Marshall" <{RELAY}>') == "Joy Marshall" and gv.display_name(f"Joy Marshall <{RELAY}>") == "Joy Marshall"
    assert gv.display_name(f"(614) 555-0142 <{RELAY}>") == "" and gv.display_name(f"<{RELAY}>") == "" and gv.display_name(RELAY) == ""


def test_strip_voice_keeps_only_their_words():
    body = ("Yes it is still available. Call me tomorrow.\n\nYOUR ACCOUNT\nhttps://voice.google.com\nHelp Center\n\nGoogle LLC\n1600 Amphitheatre Pkwy")
    assert gv.strip_voice(body) == "Yes it is still available. Call me tomorrow."
    assert gv.strip_voice("Hello\nhttps://voice.google.com/messages\nthere\n\nTo respond to this text message, reply to this email or visit Google Voice.") == "Hello\nthere"
    assert gv.strip_voice("Transcript: Hi it's Joy about Seymour, call me. (87% confidence)\nPlay message\nhttps://voice.google.com/x") == "Hi it's Joy about Seymour, call me."
    assert gv.strip_voice("") == "" and gv.strip_voice(None) == ""


# -- who is it ----------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("a,b,ok", [("Joy Marshall", "Joy Marshall", True), ("Joy A. Marshall", "Joy Marshall", True), ("joy marshall", "JOY MARSHALL", True),
                                    ("Joy", "Joy Marshall", False), ("Joy Marshall", "Joy Smith", False), ("", "Joy Marshall", False), ("Marshall", "Joy Marshall", False)])
def test_a_name_is_an_identity_only_with_a_first_and_a_last_name(a, b, ok):
    assert gv.full_name_match(a, b) is ok


@pytest.mark.parametrize("text,street,ok", [
    ("is 1043 Seymour still there", "1043 Seymour Ave", True), ("1043 seymour ave please", "1043 Seymour Ave", True), ("about 1043 N Seymour", "1043 N Seymour St", True),
    ("10430 Seymour", "1043 Seymour Ave", False), ("Seymour 1043", "1043 Seymour Ave", False), ("I have 1043 other things on Seymour", "1043 Seymour Ave", False),
    ("22 Oak Ct is sold", "22 Oak Ct", True), ("", "22 Oak Ct", False), ("anything", "", False), ("Oak 22", "22 Oak Ct", False),
    ("hello Fund Co how are you", "Fund Co", False), ("Investor LLC here", "Investor LLC", False), ("Lot Seymour Ave", "Lot Seymour Ave", False)])
def test_street_mentioned_needs_the_house_number_next_to_the_street_word(text, street, ok):
    assert gv.street_mentioned(text, street) is ok


def test_a_known_number_wins_and_nothing_else_is_consulted():
    book = {"6145550142": [{"street_key": "22 oak ct", "street": "22 Oak Ct", "to": "sam@otherbrokers.example.com", "name": "Sam Rivera"}]}
    a = gv.attribute(phone="6145550142", name="Joy Marshall", text="about 1043 Seymour", phone_book=book, recipients=REC, normalize=KEY)
    assert a.how == "phone" and [m["street"] for m in a.matches] == ["22 Oak Ct"]


def test_the_contact_name_attributes_when_the_number_is_new_and_a_first_name_alone_does_not():
    a = gv.attribute(phone="6145550142", name="Joy Marshall", text="yes available", phone_book={}, recipients=REC, normalize=KEY)
    assert a.how == "name" and [m["to"] for m in a.matches] == ["joy@kingexample.com"] and a.attributed
    b = gv.attribute(phone="6145550142", name="Joy", text="yes available", phone_book={}, recipients=REC, normalize=KEY)
    assert not b.attributed and b.how == ""


def test_the_text_attributes_by_the_house_it_names_or_the_full_name_it_signs_with_and_never_a_partner_house():
    a = gv.attribute(phone="6145550142", name="", text="Hi, yes 1043 Seymour is still available", phone_book={}, recipients=REC, normalize=KEY)
    assert a.how == "text" and [m["street"] for m in a.matches] == ["1043 Seymour Ave"]
    b = gv.attribute(phone="6145550142", name="", text="This is Joy Marshall with King. Call me", phone_book={}, recipients=REC, normalize=KEY)
    assert b.how == "text" and [m["to"] for m in b.matches] == ["joy@kingexample.com"]
    c = gv.attribute(phone="6145550142", name="", text="about Fund Co please", phone_book={}, recipients=REC, normalize=KEY)
    assert not c.attributed                                                         # a partner's "street" is not a house


def test_two_agents_behind_one_number_are_both_returned_so_both_bumps_stay_quiet():
    book = {"6145550142": [{"street_key": "1043 seymour ave", "street": "1043 Seymour Ave", "to": "joy@kingexample.com"},
                           {"street_key": "22 oak ct", "street": "22 Oak Ct", "to": "sam@otherbrokers.example.com"}]}
    a = gv.attribute(phone="6145550142", name="", text="hi", phone_book=book, recipients=REC, normalize=KEY)
    assert len(a.matches) == 2 and a.how == "phone"


def test_nothing_matches_means_unattributed():
    a = gv.attribute(phone="3125559999", name="", text="who is this", phone_book={}, recipients=REC, normalize=KEY)
    assert not a.attributed and a.phone == "3125559999"


# -- the store ---------------------------------------------------------------------------------------------------------------------
NOW = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)


def test_link_is_idempotent_validates_and_the_book_adds_partner_phones(tmp_path):
    store = gv.load(tmp_path / "gv.json")
    assert store == {"phones": {}, "events": [], "ignored": [], "alerted": {}}
    assert gv.link(store, "(614) 555-0142", street_key="1043 seymour ave", street="1043 Seymour Ave", to="Joy@KingExample.com") is True
    assert gv.link(store, "614-555-0142", street_key="1043 seymour ave", street="1043 Seymour Ave", to="joy@kingexample.com") is False
    with pytest.raises(ValueError):
        gv.link(store, "555-0142", street_key="x", street="x", to="x@y.example.com")
    book = gv.book_from(store, [{"phone": "(513) 555-0188", "to": "Pat@FundCo.example.com", "name": "Pat Buyer"}, {"phone": "", "to": "x@y.example.com"}])
    assert set(book) == {"6145550142", "5135550188"} and book["5135550188"][0]["partner"] == "1" and book["5135550188"][0]["to"] == "pat@fundco.example.com"
    gv.save(tmp_path / "gv.json", store)
    assert gv.load(tmp_path / "gv.json")["phones"]["6145550142"][0]["to"] == "joy@kingexample.com"


def test_events_are_recorded_once_per_message_id_and_hold_no_message_text(tmp_path):
    store = gv.load(tmp_path / "gv.json")
    m = [{"street_key": "1043 seymour ave", "street": "1043 Seymour Ave", "to": "joy@kingexample.com", "name": "Joy Marshall"}]
    assert gv.record(store, mid="<m1>", ts=NOW, phone="6145550142", kind_="text", how="name", matches=m) is True
    assert gv.record(store, mid="<m1>", ts=NOW, phone="6145550142", kind_="text", how="name", matches=m) is False
    gv.save(tmp_path / "gv.json", store)
    raw = (tmp_path / "gv.json").read_text()
    assert "Joy Marshall" not in raw and "still available" not in raw and "<m1>" in raw                  # numbers, street keys, ids: no names, no words
    for i in range(700):
        gv.record(store, mid=f"<x{i}>", ts=NOW, phone=None, kind_="text", how="none", matches=[])
    gv.save(tmp_path / "gv.json", store)
    assert len(gv.load(tmp_path / "gv.json")["events"]) == gv.KEEP_EVENTS


def test_responded_counts_texts_and_voicemails_after_the_send_for_that_house_or_agent_only():
    sent = NOW - timedelta(days=4)
    ev = lambda **k: {"ts": (NOW).strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": "text", "matches": [{"street_key": "1043 seymour ave", "to": "joy@kingexample.com"}], **k}   # noqa: E731
    assert gv.responded([ev()], street_key="1043 seymour ave", to="other@x.example.com", since=sent) is True            # same house
    assert gv.responded([ev()], street_key="9 other st", to="joy@kingexample.com", since=sent) is True                  # same agent, another house
    assert gv.responded([ev()], street_key="9 other st", to="other@x.example.com", since=sent) is False
    assert gv.responded([ev(kind="voicemail")], street_key="1043 seymour ave", to="", since=sent) is True
    assert gv.responded([ev(kind="missed_call")], street_key="1043 seymour ave", to="", since=sent) is False             # a missed call is not an answer
    assert gv.responded([ev()], street_key="1043 seymour ave", to="", since=NOW + timedelta(hours=1)) is False           # before our e-mail does not count
    assert gv.responded([ev(ts="garbage")], street_key="1043 seymour ave", to="", since=sent) is False
    assert gv.responded([], street_key="1043 seymour ave", to="", since=sent) is False


# -- personal numbers and the alert cooldown -----------------------------------------------------------------------------------------
def test_an_ignored_number_is_validated_idempotent_and_survives_a_save(tmp_path):
    store = gv.load(tmp_path / "gv.json")
    assert gv.ignore(store, "(646) 599-4311") is True and gv.ignore(store, "646-599-4311") is False
    with pytest.raises(ValueError):
        gv.ignore(store, "123")
    gv.save(tmp_path / "gv.json", store)
    again = gv.load(tmp_path / "gv.json")
    assert gv.is_ignored(again, "6465994311") and not gv.is_ignored(again, "6145550142") and not gv.is_ignored(again, None)


def test_an_unattributed_number_alerts_once_per_six_hours(tmp_path):
    store = gv.load(tmp_path / "gv.json")
    t0 = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
    assert gv.alert_due(store, "6465994311", t0) is True
    assert gv.alert_due(store, "6465994311", t0 + timedelta(hours=5, minutes=59)) is False
    assert gv.alert_due(store, "6465994311", t0 + timedelta(hours=6)) is True
    assert gv.alert_due(store, "7322133540", t0 + timedelta(minutes=1)) is True                              # another number has its own clock
    assert gv.alert_due(store, None, t0) is True
    gv.save(tmp_path / "gv.json", store)
    assert "6465994311" in gv.load(tmp_path / "gv.json")["alerted"]
