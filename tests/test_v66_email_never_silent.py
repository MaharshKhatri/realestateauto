"""v6.6 Part D helpers: real materials only, the backup line only under contract, the next step from the memory, one live property."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from engine import conversation as cv

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
AGENT = "pat.example@gmail.com"


def msg(text="", attachments=()):
    return SimpleNamespace(property_attachments=list(attachments), text=text)


def test_materials_only_when_they_really_sent_some():
    assert cv.media_in(msg(attachments=["kitchen.jpg"]), "see attached")
    assert cv.media_in(msg(), "Photos are on Zillow.")
    assert not cv.media_in(msg(), "I'll send photos on Zillow later.")
    assert not cv.media_in(msg(), "Do you have photos on Zillow?")
    assert not cv.media_in(msg(), "The seller is thinking it over.")


def test_the_backup_line_only_when_their_own_words_say_under_contract():
    assert cv.says_under_contract("It's under contract right now.")
    assert not cv.says_under_contract("Still available, make an offer.")
    footer = "Thanks.\n\nThis e-mail does not create a binding contract until a written contract is signed by the parties."
    assert not cv.says_under_contract(footer)


def test_next_step_walks_the_slots_then_wraps_up():
    assert cv.next_step(AGENT, "14 Example St", T0) == "Is it vacant or tenant-occupied right now?"
    assert cv.next_step(AGENT, "14 Example St", T0, known={"occupancy"}) == "Do you know the rough ages of the roof, furnace and water heater?"
    assert cv.next_step(AGENT, "14 Example St", T0, known={"occupancy", "systems", "photos", "price_floor"}) == ""
    assert "running my numbers" in cv.WRAP_UP


def test_a_slot_asked_twice_is_never_the_next_step():
    for h in (0, 80):
        cv.record(AGENT, channel="email", direction="out", kind="reply", text="Hi Pat,\n\nIs it vacant or tenant-occupied right now?",
                  street="14 Example St", ts=T0 + timedelta(hours=h), mailbox="pool1", message_id=f"<o{h}@x>")
    assert "vacant" not in cv.next_step(AGENT, "14 Example St", T0 + timedelta(days=10))


def test_single_live_property_and_never_a_guess_between_two():
    cv.outbound_email(AGENT, "Hi Pat, is 14 Example St available?", kind="touch1", mailbox="pool1", street="14 Example St", now=T0, message_id="<a@x>")
    assert cv.single_live_property(AGENT, T0 + timedelta(days=1)) == "14 example st"
    cv.outbound_email(AGENT, "Hi Pat, is 9 Demo Ct available?", kind="touch1", mailbox="pool1", street="9 Demo Ct", now=T0 + timedelta(hours=2), message_id="<b@x>")
    assert cv.single_live_property(AGENT, T0 + timedelta(days=1)) == ""
    assert cv.single_live_property(AGENT, T0 + timedelta(days=30)) == ""


def test_esign_notice_is_recognized_only_from_the_platforms():
    assert cv.esign_notice("notifications@mail.dotloop.com", "Please review and sign: 14 Example St")
    assert cv.esign_notice("dse@docusign.net", "Complete with DocuSign", "Pat Example sent you a document to review and sign.")
    assert not cv.esign_notice("pat@example.com", "Please review and sign")
    assert not cv.esign_notice("notifications@mail.dotloop.com", "Weekly summary")


def test_the_prop_key_is_the_same_from_street_or_canonical():
    assert cv.prop_key("14 Example Street") == cv.prop_key("", "OH|franklin|14 example st|") == "14 example st"
