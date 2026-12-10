"""v6.7 (operator 2026-12-10): agents complained that our e-mails and texts asked for interior photos / a video already on Zillow and
Realtor.com. When the listing already shows photos, no automated message asks for photos or a video; a question the listing doesn't
answer goes instead (motivation and timeline, the seller's net, system ages / foundation / plumbing / electrical, occupancy, offers)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from engine import listing_media as lm

LISTED = {"street": "14 Example St", "state": "OH", "ask": 120000, "agent_name": "Pat Example", "photo_count": 24}
OFF_MARKET = {"street": "14 Example St", "state": "OH", "track": "inbound"}
NOW = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)


# -- detection --------------------------------------------------------------------------------------------------------------------------------
def test_a_counted_photo_set_means_the_photos_are_online():
    assert lm.listing_has_photos({"photo_count": 24})
    assert lm.listing_has_photos({"photo_count": 3})
    assert not lm.listing_has_photos({"photo_count": 2, "ask": 1, "agent_name": "x"})   # a thin listing: asking is fair


def test_an_active_listing_with_no_photo_count_is_presumed_online():
    assert lm.listing_has_photos({"ask": 99000, "agent_email": "pat@brokerage.example"})
    assert lm.listing_has_photos({"mls_number": "22600000"})
    assert lm.listing_has_photos({"listing_url": "https://www.realtor.com/x"})


def test_off_market_and_partner_threads_keep_the_ask():
    assert not lm.listing_has_photos(OFF_MARKET)
    assert not lm.listing_has_photos({"track": "partner", "ask": 1, "agent_name": "x"})
    assert not lm.listing_has_photos({})
    assert not lm.listing_has_photos(None)


def test_an_explicit_flag_wins():
    assert not lm.listing_has_photos({"photos_online": False, "photo_count": 30})
    assert lm.listing_has_photos({"photos_external": True})
    assert lm.listing_has_photos({"facts": {"photos_external": True}})


@pytest.mark.parametrize("text", [
    "Could you send a short recorded phone video of each room plus the roof, furnace, water heater and basement?",
    "Could the seller share a few interior photos?",
    "Do you have any interior photos?",
    "Any pictures of the basement?",
    "A short recorded phone video of each room is the easiest way for me to see it.",
    "Thanks. Could you send a few interior photos or a short recorded video, and the seller's timeline?",
    "Is it vacant or occupied, and could the seller send a short recorded phone video of each room?",
])
def test_photo_and_video_requests_are_detected(text):
    assert lm.asks_for_media(text)


@pytest.mark.parametrize("text", [
    "Thanks for sending those photos, that helps.",
    "I've already gone through the listing photos.",
    "I saw the new roof in the listing photos.",
    "What's driving the sale, and what timeline does the seller have in mind?",
])
def test_statements_and_thanks_are_not_requests(text):
    assert not lm.asks_for_media(text)


# -- the scrub ----------------------------------------------------------------------------------------------------------------------------------
def test_the_scrub_replaces_a_video_ask_with_a_meaningful_question_and_keeps_the_signature():
    body = ("Hi Pat,\n\nThanks for getting back to me. Could you send a short recorded phone video of each room plus the roof, furnace, "
            "water heater and basement? That's all I need.\n\nThanks,\nMaharsh")
    out = lm.strip_media_asks(body)
    assert not lm.asks_for_media(out)
    assert "That's all I need" not in out
    assert "timeline" in out and out.startswith("Hi Pat,") and out.endswith("Thanks,\nMaharsh")
    assert out.count("?") == 1


def test_the_scrub_keeps_the_other_half_of_a_two_part_question():
    out = lm.strip_media_asks("Is it vacant or occupied, and could the seller send a short recorded phone video of each room?")
    assert out == "Is it vacant or occupied?"


def test_the_scrub_skips_questions_already_known_or_asked():
    q = lm.meaningful_question(["timeline", "price_floor"])
    assert "roof" in q and "photo" not in q.lower()
    assert lm.meaningful_question(["timeline", "price_floor", "systems", "occupancy", "offers"]) == ""
    assert "net" in lm.meaningful_question([], already="What timeline does the seller have?")


def test_meaningful_questions_never_name_photos_so_zero_reask_cannot_refuse_them():
    for _slot, q in lm.MEANINGFUL:
        assert not lm.asks_for_media(q) and "photo" not in q.lower() and "video" not in q.lower()


def test_an_unchanged_body_comes_back_as_is():
    body = "Hi Pat,\n\nThanks. Is it vacant?"
    assert lm.strip_media_asks(body) is body


# -- every writer -------------------------------------------------------------------------------------------------------------------------------
def test_walkthrough_line_asks_no_video_when_photos_are_online():
    from engine import walkthrough_policy as wp
    online = wp.line(LISTED, has_buyer=False)
    assert not lm.asks_for_media(online) and "listing photos" in online and "?" in online
    assert wp.line(OFF_MARKET, has_buyer=False) == wp.VIDEO_ONLY_LINE
    with_buyer = wp.line(LISTED, has_buyer=True)
    assert "lockbox" in with_buyer and not lm.asks_for_media(with_buyer)
    assert not wp.problems(online) and not wp.problems(with_buyer)


def test_reply_templates_ask_motivation_not_photos_on_a_listed_house():
    from engine import reply_templates as rt
    facts = {"state": "OH", "first": "Pat", "deal": LISTED, "facts": {}, "history_in": ["Yes it's still available"], "has_buyer": False}
    body = rt.match("STILL_AVAILABLE", facts)
    assert body and not lm.asks_for_media(body)
    assert "timeline" in body and "vacant or occupied" in body
    walk = rt.match("WALKTHROUGH", {**facts, "history_in": ["Do you want to see it?"]})
    assert walk and not lm.asks_for_media(walk)


def test_reply_templates_still_ask_on_an_off_market_house():
    from engine import reply_templates as rt
    facts = {"state": "OH", "first": "Pat", "deal": OFF_MARKET, "facts": {}, "history_in": ["Yes it's still available"], "has_buyer": False}
    assert lm.asks_for_media(rt.match("STILL_AVAILABLE", facts))


def test_reply_templates_never_re_ask_timeline_once_known():
    from engine import reply_templates as rt
    facts = {"state": "OH", "first": "Pat", "deal": LISTED, "facts": {"timeline": "30 days"}, "history_in": ["Still available"], "has_buyer": False}
    body = rt.match("STILL_AVAILABLE", facts)
    assert body and "timeline" not in body and not lm.asks_for_media(body)


def test_the_auto_negotiator_templates(monkeypatch):
    from engine import auto_negotiator as an
    monkeypatch.setattr(lm, "for_street", lambda street, state="", *extra: True)
    for scenario in ("AUTO_QUAL", "PRICE_FLOOR", "ATTACHMENT_RECEIVED", "PRICE_REQUEST"):
        body = an.compose(scenario, state="OH", first="Pat", street="14 Example St")
        assert body and not lm.asks_for_media(body), scenario
    mi = an.compose("AUTO_QUAL", state="MI", first="Pat", street="14 Example St")
    assert "end of December" in mi and "offers" in mi
    monkeypatch.setattr(lm, "for_street", lambda street, state="", *extra: False)
    assert lm.asks_for_media(an.compose("AUTO_QUAL", state="OH", first="Pat", street="14 Example St"))


def test_the_send_time_net_scrubs_an_automatic_reply(monkeypatch):
    from engine import auto_negotiator as an
    monkeypatch.setattr(lm, "for_street", lambda street, state="", *extra: True)
    body = "Hi Pat,\n\nThanks. Could you send a few interior photos?\n\nThanks,\nMaharsh"
    out = an.scrub_media_asks(body, {"street": "14 Example St", "state": "OH"}, None, "OH")
    assert not lm.asks_for_media(out) and out.endswith("Thanks,\nMaharsh") and "?" in out
    monkeypatch.setattr(lm, "for_street", lambda street, state="", *extra: False)
    assert an.scrub_media_asks(body, {"street": "14 Example St"}, None, "OH") == body


def test_conversation_next_step_skips_photos_when_online():
    from engine import conversation as cv
    q = cv.next_step("e:pat@brokerage.example", "14 Example St", NOW, known=["occupancy"], photos_online=True)
    assert q and not lm.asks_for_media(q) and "timeline" in q
    q_off = cv.next_step("e:pat@brokerage.example", "14 Example St", NOW, known=["occupancy", "systems"], photos_online=False)
    assert lm.asks_for_media(q_off)


def test_written_offer_notes_drop_the_video_ask_when_online():
    from engine import sms_copy, written_offer as wo
    assert not lm.asks_for_media(wo.reply_body("Pat", photos_online=True))
    assert lm.asks_for_media(wo.reply_body("Pat"))
    sms = wo.sms_body(photos_online=True)
    assert not lm.asks_for_media(sms) and sms_copy.segments(sms) <= 2


def test_sms_fallback_texts_drop_the_photo_ask_when_online():
    from engine import text_rules
    for text in text_rules.fallback_texts(LISTED, "Yes it's available"):
        assert not lm.asks_for_media(text)
    assert any(lm.asks_for_media(t) for t in text_rules.fallback_texts(OFF_MARKET, "Yes it's available"))


def test_salvage_showing_answer_and_ceo_question_respect_the_listing():
    from engine import ceo_negotiator as ceo, salvage
    assert not lm.asks_for_media(salvage.ONLINE_SHOWING)
    src = open(ceo.__file__).read()
    assert "listing_media.listing_has_photos(deal)" in src


def test_touch1_and_touch2_never_ask_for_photos_on_a_listed_house():
    from engine import free_lead_sourcing as fls
    import scripts.national_autopilot as na
    body = fls.touch1_listing_body({"agent_name": "Pat Example", "street": "14 Example St", "city": "Columbus", "state": "OH", "zip": "43205",
                                    "ask": 99000, "agent_email": "pat@brokerage.example"})
    assert not lm.asks_for_media(body)
    assert "photo" not in na.TOUCH2_TEXT.lower()


def test_the_sniper_fallback_opener_asks_condition_not_photos():
    from scripts import bom_price_drop_sniper as sn
    assert not lm.asks_for_media(sn.opener_body("Pat", "14 Example St", "Detroit", ["DROP10"], "Thanks,\nMaharsh"))


def test_the_ai_prompts_forbid_asking_for_what_the_listing_shows():
    from engine import negotiator_spec, reply_brain
    assert "photos_online" in negotiator_spec.PROMPT_ADDENDUM and "never ask for photos or a video" in negotiator_spec.PROMPT_ADDENDUM
    assert "Never ask for anything the listing already shows" in reply_brain.INSTRUCTIONS
    assert negotiator_spec.SYSTEM_PROMPT.endswith(negotiator_spec.PROMPT_ADDENDUM)


def test_reply_brain_gate_repairs_a_model_photo_ask_on_a_listed_house():
    from engine import reply_brain
    body, fixed = reply_brain.gate("Hi Pat,\n\nThanks for confirming. Could you send a few interior photos?", inbound="Yes, still available.",
                                   facts={}, deal=LISTED, now=NOW, name="Pat")
    assert "asks_for_photos_already_online" in fixed and not lm.asks_for_media(body)


def test_the_invariants_hold_on_the_new_copy():
    """No price, no in-person attendance, no live walkthrough, lint-clean."""
    from engine import human_copy as hc, walkthrough_policy as wp, written_offer as wo
    texts = [lm.online_line([]), lm.online_line([], has_buyer=True), wo.REPLY_LINE_ONLINE, wo.SMS_LINE_ONLINE, *(q for _s, q in lm.MEANINGFUL)]
    for t in texts:
        assert "$" not in t
        assert not wp.problems(t), t
        assert not hc.attendance_words(t) if hasattr(hc, "attendance_words") else True


def test_a_refused_photo_ask_text_on_a_listed_house_still_gets_a_legitimate_text_out(monkeypatch):
    """The photo rule only refuses a text that asks for photos the listing shows; a legitimate answer still goes (never silence)."""
    from datetime import UTC, datetime
    from engine import anthropic_client as ac, desk_alerts, sms_negotiator as sn
    seen = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: seen.append(kind) or True)
    monkeypatch.setattr(ac, "api_key", lambda: "")
    deal = {"id": "d67", "state": "OH", "street": "14 Example St", "mls_id": "MLS123", "list_price": 120000}
    reply = sn.Reply(("Could you send me some interior photos or a short video of the house?",), "d67")
    out = sn._choose(reply, [], {}, datetime(2026, 12, 10, 17, tzinfo=UTC), inbound="Yes it's still available.", deal=deal, full_deal=deal)
    assert out and not lm.asks_for_media(out)
    assert "SMS-STUCK" not in seen
    plain = sn.Reply(("Thanks. Is it vacant or occupied, and what's the seller's timeline?",), "d67")
    assert sn._choose(plain, [], {}, datetime(2026, 12, 10, 17, tzinfo=UTC), inbound="Yes it's still available.", deal=deal, full_deal=deal) == plain.options[0]
