"""100% virtual operation (operator 2026-11-18): Maharsh never walks, drives to, meets at or attends a property.

1. A banned-phrase list (the operator's examples plus every first-person variant: I'll / I will / I'm / I am / we're / we
   are / we'll / we will + walk / meet / visit / tour / be there / stop by / drive / come see / on site) is applied to the
   OUTPUT of every template that mentions a walkthrough: the launchpad rows and page, the reply negotiator's walkthrough
   and showing answers, the agent opener / Touch 2 / nudge, the partner teaser / memo / JV hold, the call brief, the call
   block script, the battle cards, the virtual inspector's requests and the contract documents.
2. The standard virtual language appears where a walkthrough is mentioned: to a listing agent "a local partner investor or
   a third-party field inspector" (or "my local acquisition partner" only when the vault has a verified partner that walks
   properties) and a short recorded phone video (never FaceTime, v6.2c-2); to a buyer "Our walkthrough window is confirmed for <day
   and time>. Let me know if you or your contractor can walk it on-site during that slot."
3. A source-level scan of every string in the code base, with a small allowlist file (virtual_mode_allowlist.txt), so a
   future template cannot bring the phrases back.
"""
from __future__ import annotations

import ast
import html
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from core.config import settings
from db.models import JVPartner
from engine import agent_outreach as ao
from engine import autopilot
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gcal_sync as gs
from engine import human_copy as hc
from engine import partner_blast as pb
from engine import reply_negotiator as rn
from engine import virtual_inspector as vi
from scripts import sms_launchpad as sl
from tests.factories import add_contact, make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gcal import agent_lead
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, _partner, _world
from tests.test_partner_waterfall import _agree, _our_offer
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture
from tests.test_sms_launchpad_1118 import _buyer, _NoParcel, _NoUW

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 20, 9, 0)

# -- 1. the banned phrases ----------------------------------------------------------------------------------------------
_SUBJECTS = r"(?:I['’]ll|I will|I['’]m|I am|we['’]re|we are|we['’]ll|we will)"
_VERBS = (r"(?:walk(?:ing|ed)?|meet(?:ing)?|visit(?:ing)?|tour(?:ing)?|be there|stop(?:ping)? by|driv(?:e|ing)|come see|"
          r"(?:be )?on[- ]?site)")
BANNED = [
    # every first-person variant (up to two filler words: "I'll personally go walk it")
    re.compile(rf"(?i)\b{_SUBJECTS}\s+(?:\w+\s+){{0,2}}?{_VERBS}\b(?!\s+away)"
               r"(?!\s+(?:you\s+)?through\s+(?:the\s+|both\s+|my\s+|our\s+)?(?:numbers|math|figures|both|options|offer|terms))"),
    # the operator's own examples
    re.compile(r"(?i)\bmeet you (?:there|at)\b"),
    re.compile(r"(?i)\bsee you (?:at|there|on|then|tomorrow|thursday|friday|monday|tuesday|wednesday)\b"),
    re.compile(r"(?i)\bmy walk-?through\b"),
    re.compile(r"(?i)\bwalk it with you\b"),
    re.compile(r"(?i)\bwalking it\b"),
    re.compile(r"(?i)\b(?:stop|swing|drop) by\b"),
    re.compile(r"(?i)\bcome see it\b"),
    re.compile(r"(?i)\bdrive by\b"),
    re.compile(r"(?i)\b(?:be|am|are) on[- ]?site\b"),
]
BAD_EXAMPLES_EXTRA = [
    # first-person variants the first pass missed (2026-11-19 review)
    "I can swing by 12 Oak St this week.", "Can I come take a look this week?", "I can walk it", "We can meet there",
    "I can be there Thursday", "I walked it", "I toured it", "we visited the house", "I went by Tuesday",
    "I'll do the walkthrough Thursday", "I'll go there", "I'll attend the walkthrough", "I'm heading over Thursday",
    "I'd be happy to be there Thursday", "I plan to visit the property", "I'd love to see it in person",
    "I want to tour the house", "happy to meet you at the property"]
# ordinary negotiation / process copy that must NOT read as attendance
NEGOTIATION_EXAMPLES = [
    "we'll meet in the middle", "I'll meet your number", "I'm meeting with my lender Friday", "I'll visit the county site",
    "I'll be there for you", "I'll walk through the process", "I'll walk you through the paperwork",
    "I'll walk through the LOI", "we'll walk through the next steps", "I'm meeting the attorney", "I'll be in touch",
    "happy to meet your deadline", "I can meet your price", "I can go over the numbers", "I'll go over the offer",
    "Our walkthrough window is confirmed for Thursday at 2:00 PM."]
BAD_EXAMPLES = ["I'll meet you there", "See you at 2", "I'm walking it", "we're walking it Thursday", "I'll stop by",
                "I'll come see it", "I'll be there", "my walkthrough", "I'll walk through it", "walk it with you",
                "we'll be on site", "I will visit the house", "I am touring it Friday", "we are driving out to see it",
                "I'll personally go walk it", "we will meet at the property"]
GOOD_EXAMPLES = [hc.buyer_walk_line("Thursday at 2:00 PM"), hc.walk_sentence(), hc.agent_showing_line(),
                 hc.walk_sentence(True), "I'll walk through the numbers with you", "What does the seller need to walk away with?",
                 "I'm tied up in meetings and property reviews most of the day", "Could you send a 3-minute video walk-through?",
                 "the seller can send a short recorded phone video of each room"]


def hits(*texts: str | None) -> list[str]:
    """Every banned phrase in the texts (HTML entities decoded)."""
    out = []
    for t in texts:
        t = html.unescape(str(t or ""))
        for rx in BANNED:
            out += [m.group(0) for m in rx.finditer(t)]
    return out


def assert_virtual(*texts: str | None) -> None:
    found = hits(*texts)
    assert not found, f"physical-attendance wording: {found}"


def test_the_banned_list_catches_the_known_phrases_and_passes_the_standard_wording():
    for bad in BAD_EXAMPLES:
        assert hits(bad), bad
        assert hc.attendance_words(bad), f"human_copy.ATTENDANCE_RE misses {bad!r}"      # the runtime guard agrees
    for good in GOOD_EXAMPLES:
        assert not hits(good), (good, hits(good))
        assert hc.attendance_words(good) is None, (good, hc.attendance_words(good))
    # every subject x verb pair
    for subj in ("I'll", "I will", "I'm", "I am", "we're", "we are", "we'll", "we will"):
        for verb in ("walk it", "walking it", "meet you", "visit it", "tour it", "be there", "stop by", "drive out",
                     "come see it", "be on site"):
            sentence = f"{subj} {verb}."
            assert hits(sentence) and hc.attendance_words(sentence), sentence


def test_the_runtime_guard_catches_first_person_variants_and_ignores_ordinary_negotiation_copy():
    for bad in BAD_EXAMPLES_EXTRA:
        assert hc.attendance_words(bad), f"misses {bad!r}"
    for good in NEGOTIATION_EXAMPLES:
        assert hc.attendance_words(good) is None, (good, hc.attendance_words(good))


def test_lint_flags_physical_attendance_so_ai_written_copy_is_rejected():
    assert any("physical-attendance" in p for p in hc.lint("Hi Pat,\n\nI'll meet you there Thursday.\n\nThanks,\nJordan"))
    assert not hc.lint("Hi Pat,\n\n" + hc.agent_showing_line() + "\n\nThanks,\nJordan")


# -- 2. the standard phrases --------------------------------------------------------------------------------------------
def test_the_standard_language_is_exactly_the_operators_wording():
    assert hc.WALKER == "a local partner investor or a third-party field inspector"
    assert hc.VERIFIED_WALKER == "my local acquisition partner"
    assert "short recorded phone video of each room" in hc.walk_clause() and "FaceTime" not in hc.walk_clause()   # v6.2c-2
    assert hc.walk_clause().startswith("a local partner investor or a third-party field inspector can walk it during the "
                                       "inspection period")
    assert hc.walk_clause(True).startswith("my local acquisition partner will walk the property")
    assert hc.buyer_walk_line("Thursday at 2:00 PM") == (
        "Our walkthrough window is confirmed for Thursday at 2:00 PM. Let me know if you or your contractor can walk it "
        "on-site during that slot.")
    assert "WeGoLook" in hc.FIELD_INSPECTION_FALLBACK and "arranged for this deal" in hc.FIELD_INSPECTION_FALLBACK


# -- the launchpad ------------------------------------------------------------------------------------------------------
@pytest.fixture()
def fees(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "dynamic_fee": True})


def test_launchpad_buyer_texts_and_checkins_use_the_buyer_wording(live, fees):
    db = live
    _world(db)
    ld = _our_offer(db)
    ld.property.raw_json = {**(ld.property.raw_json or {}), "mls_number": "22632788"}
    dl.set_partner_fees(db, ld.id, default=20_000)
    dl.set_walkthrough(db, ld.id, "Thu 2026-11-19 14:00", "Pat Example", "2026-11-18 16:22")
    _buyer(db, "a@x.example", "(732) 555-0111")
    _buyer(db, "c@x.example", "(732) 555-0113", nda_signed=1, pitched_leads=[str(ld.id)])
    from engine import lead_seed
    lead_seed.upsert_lead(db, {"address": "13 White Oak Dr", "city": "Lodi", "county": "Bergen", "state": "NJ",
                               "zip": "07644", "list_price": 530000, "mls_number": "22600001", "agent_name": "John DeNobile",
                               "agent_phone": "(973) 668-1079", "human_only": True}, gis=_NoParcel(), underwriter=_NoUW())
    db.commit()
    rows = sl.build_rows(db, datetime(2026, 11, 19, 9, 20, tzinfo=ET), agents_window="9:15-10:00 AM")
    buyers = [r for r in rows if r.section == "buyers"]
    assert len(buyers) == 2 and any(r.section == "agents" for r in rows)
    line = hc.buyer_walk_line("Thursday at 2:00 PM")
    for r in rows:
        assert_virtual(r.text, r.note, r.deal, r.tier)
        assert len(r.text) <= 480 and "STOP" not in r.text
    for r in buyers:
        assert line in r.text, r.text                       # first text and check-in alike
    assert any("Checking in" in r.text for r in buyers) and any("Checking in" not in r.text for r in buyers)
    assert_virtual(sl.render(rows, datetime(2026, 11, 19, 9, 20), "9:15-10:00 AM"))


def _launchpad_setup(db):
    _world(db)
    ld = _our_offer(db)
    dl.set_partner_fees(db, ld.id, default=20_000)
    _buyer(db, "a@x.example", "(732) 555-0111")
    db.commit()
    return ld


def _launchpad_rows(db, ld, when, confirmed, now=datetime(2026, 11, 19, 9, 20, tzinfo=ET)):
    dl.set_walkthrough(db, ld.id, when, "Pat Example", confirmed)
    db.commit()
    return [r for r in sl.build_rows(db, now) if r.section == "buyers"]


def test_an_unconfirmed_walkthrough_is_penciled_in_never_called_confirmed(live, fees):
    ld = _launchpad_setup(live)
    rows = _launchpad_rows(live, ld, "Thu 2026-11-19 14:00", None)
    assert len(rows) == 1
    text = rows[0].text
    assert "confirmed" not in text.lower() and hc.buyer_walk_tentative_line("Thursday at 2:00 PM") in text
    assert "penciled in for Thursday at 2:00 PM; I'll confirm once the agent does" in text and len(text) <= 480
    assert_virtual(text)
    # the same record once the agent confirmed it says so
    confirmed = _launchpad_rows(live, ld, "Thu 2026-11-19 14:00", "2026-11-19 08:05")[0].text
    assert hc.buyer_walk_line("Thursday at 2:00 PM") in confirmed and "penciled" not in confirmed


def test_a_past_walkthrough_is_never_texted_to_a_buyer(live, fees):
    ld = _launchpad_setup(live)
    for confirmed in ("2026-11-17 10:00", None):
        text = _launchpad_rows(live, ld, "Mon 2026-11-16 14:00", confirmed)[0].text
        assert "walk" not in text.lower() and "confirmed" not in text.lower() and "Monday" not in text
    today = date(2026, 11, 19)
    assert sl._walk_words({"when": "Mon 2026-11-16 14:00", "confirmed": "x"}, today) == ""
    assert sl._tentative_words({"when": "Mon 2026-11-16 14:00"}, today) == ""
    assert sl._walk_words({"when": "garbage", "confirmed": "x"}, today) == ""
    # today still counts ("today or later")
    assert sl._walk_words({"when": "Thu 2026-11-19 08:00", "confirmed": "x"}, today) == "Thursday at 8:00 AM"


def test_launchpad_builders_say_nothing_about_a_walkthrough_when_there_is_none():
    text = sl.build_text("Will", "2-family", "Asbury Park", "Monmouth", 480_000, 60_000, 700_000, "Maharsh")
    assert "walk" not in text.lower() and len(text) <= 480
    with_walk = sl.build_text("Will", "2-family", "Asbury Park", "Monmouth", 480_000, 60_000, 700_000, "Maharsh",
                              "Thursday at 2:00 PM")
    assert hc.buyer_walk_line("Thursday at 2:00 PM") in with_walk and len(with_walk) <= 480 and "STOP" not in with_walk
    check = sl._checkin("Will", "14 Example Ave", "Thursday at 2:00 PM", "Maharsh")
    assert hc.buyer_walk_line("Thursday at 2:00 PM") in check and len(check) <= 480
    assert "walk" not in sl._checkin("Will", "14 Example Ave", "", "Maharsh").lower()
    for t in (text, with_walk, check):
        assert_virtual(t)
    # a walkthrough time from a CONFIRMED record becomes "<Day> at <time>"; an unconfirmed one is never "confirmed"
    today = date(2026, 11, 19)
    assert sl._walk_words({"when": "Thu 2026-11-19 14:00", "confirmed": "2026-11-18 16:22"}, today) == "Thursday at 2:00 PM"
    assert sl._walk_words({"when": "Thu 2026-11-19 14:00", "confirmed": None}, today) == ""


# -- the reply negotiator -----------------------------------------------------------------------------------------------
TENANT_NOTICE = ("Hi,\nI'm around. I just need 24 hours notice for the tenants to let us in. I\nhave a few appts on my "
                 "calendar but I'm sure we can work it out.")


def test_walkthrough_answers_name_the_walker_never_the_operator(db, operator):
    lead = listed(db)
    lead.offer_amount = 300_000
    db.flush()
    for text in (TENANT_NOTICE, "Hello,\nAny time this week.  Sorry for the delay in responding to you.\nConnie"):
        an = rn.analyze(db, lead, text, now=NOW)
        assert an.kind == "walkthrough_logistics"
        assert_virtual(an.reply_text, an.sms_text, *an.actions)
        assert "walkthrough" in an.reply_text and hc.WALKER in an.reply_text and "on-site" in an.reply_text
        assert hc.VERIFIED_WALKER not in an.reply_text
    # a partner in the vault who walks properties and has a verified proof of funds is named instead
    db.add(JVPartner(entity_name="Shore Rehab LLC", status="ACTIVE_PARTNER", pof_verified=True, will_walk_properties=True,
                     target_counties=[]))
    db.flush()
    an = rn.analyze(db, lead, TENANT_NOTICE, now=NOW)
    assert hc.VERIFIED_WALKER in an.reply_text and hc.WALKER not in an.reply_text
    assert_virtual(an.reply_text)


def test_an_accepted_number_asks_for_one_walkthrough_done_by_the_walker(db, operator):
    lead = listed(db)
    an = rn.analyze(db, lead, "Seller would take 280k, not a penny less.", now=NOW)
    assert an.verdict == "GREEN" and "walkthrough" in an.reply_text, an.reply_text
    assert hc.WALKER in an.reply_text
    assert_virtual(an.reply_text, an.sms_text)


def test_a_showing_question_is_answered_with_photos_and_the_walker(live, monkeypatch, operator):
    from engine import preflight
    db = live
    lead = listed(db)
    issue = ("condo / townhouse unit valued against other units' recorded sales without living area: ask the agent for "
             "recent sales of same-size units in the building before quoting")
    monkeypatch.setattr(preflight, "check", lambda lead, today=None: preflight.Preflight(status="VERIFY", issues=[issue]))
    an = rn.analyze(db, lead, "Yes, it is still available. Are you interested in seeing it?")
    assert an.kind == "fact_check"
    assert "a few photos or a short video would help first" in an.reply_text and hc.WALKER in an.reply_text
    assert_virtual(an.reply_text, an.sms_text)


# -- the agent e-mails --------------------------------------------------------------------------------------------------
def test_agent_opener_touch2_nudge_and_showing_answers(live, operator):
    db = live
    lead = listed(db)
    db.commit()
    opener = ao.build_opener(lead)
    nudge = autopilot.followup_packet(lead, opener)
    touch2 = ao.build_packet(lead, session=db, generate_loi=False, reply_flags={"AVAILABLE"})
    showing = ao.build_packet(lead, session=db, generate_loi=False, reply_flags={"AVAILABLE", "ASKS_SHOWING"})
    for p in (opener, nudge, touch2, showing):
        assert_virtual(p.subject, p.email_body, p.sms_text, "\n".join(p.phone_script or []))
    assert "walk" not in opener.email_body.lower()
    assert hc.agent_showing_line() in showing.email_body and hc.WALKER in showing.email_body
    assert not hc.lint(showing.email_body), hc.lint(showing.email_body)
    # the ask-first note answers the same question the same way
    import engine.offer_math as om
    real_prices, real_firm = ao.offer_prices, om.firm_offer
    try:
        ao.offer_prices = lambda *a, **k: (None, None)
        om.firm_offer = lambda *a, **k: om.FirmOffer("ask_first", final=300000, buyer_max=305000, ask=380000, opening=290000,
                                                    reasons=["the gap"])
        ask_first = ao.build_packet(lead, generate_loi=False, session=db, reply_flags={"AVAILABLE", "ASKS_SHOWING"})
    finally:
        ao.offer_prices, om.firm_offer = real_prices, real_firm
    assert ask_first.kind == "ask_first" and hc.WALKER in ask_first.email_body
    assert_virtual(ask_first.email_body, ask_first.sms_text)


def test_a_verified_partner_is_named_only_when_the_vault_has_one(live, operator):
    db = live
    lead = listed(db)
    assert vi.verified_walker(db, lead) is False and vi.verified_walker(None, lead) is False
    db.add(JVPartner(entity_name="Walker LLC", status="ACTIVE_PARTNER", pof_verified=True, will_walk_properties=False,
                     target_counties=[]))
    db.flush()
    assert vi.verified_walker(db, lead) is False                      # a partner who won't walk is not "my partner who walks"
    db.add(JVPartner(entity_name="Walker Two LLC", status="ACTIVE_PARTNER", pof_verified=True, will_walk_properties=True,
                     target_counties=[], velocity_score=99))
    db.flush()
    assert vi.verified_walker(db, lead) is True
    showing = ao.build_packet(lead, session=db, generate_loi=False, reply_flags={"AVAILABLE", "ASKS_SHOWING"})
    assert hc.VERIFIED_WALKER in showing.email_body and hc.WALKER not in showing.email_body
    assert_virtual(showing.email_body)


def test_a_partner_with_no_verified_proof_of_funds_is_never_named_even_if_he_will_walk(live, operator):
    db = live
    lead = listed(db)
    db.add(JVPartner(entity_name="Walker No POF LLC", status="ACTIVE_PARTNER", pof_verified=False,
                     will_walk_properties=True, target_counties=[], velocity_score=99))
    db.flush()
    assert vi.verified_walker(db, lead) is False                       # CFA: no "my partner" claim without proof of funds
    showing = ao.build_packet(lead, session=db, generate_loi=False, reply_flags={"AVAILABLE", "ASKS_SHOWING"})
    assert hc.WALKER in showing.email_body and hc.VERIFIED_WALKER not in showing.email_body
    assert_virtual(showing.email_body)


# -- partners and buyers ------------------------------------------------------------------------------------------------
def test_partner_teaser_memo_and_jv_hold(live, monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "teaser_economics": True,
                                                     "economics_gate": True, "dynamic_fee": True})
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": True})
    monkeypatch.setattr(pb, "qualifies", lambda econ: True)      # the fixture house is under the $45K gate; copy is tested here
    db = live
    _world(db)
    ld = _our_offer(db)
    spec = pb.auto_spec(ld, "pof")
    assert_virtual(spec["buyer_body"], spec["agent_body"], spec["subject"])
    from db.models import FirmOutbox, Interaction
    db.add(Interaction(lead_id=ld.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=SAT - timedelta(days=2)))
    t, row = _partner(db)
    t.data_json = {**(t.data_json or {}), "nda_signed": 1, "pitched_leads": [ld.id]}
    db.commit()
    assert fo.handle_reply(db, _agree(t, row), t.id, SAT)
    db.commit()
    memos = db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).all()
    for m in memos:
        assert_virtual(m.subject, m.body)
    # a signed partner who wants to walk it gets the held JV agreement (the walkthrough window is the operator's to confirm,
    # the partner or their contractor walks it on-site)
    from engine import contracts
    pdf = tmp_path / "jv.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr(contracts, "generate_partner_buyout_agreement_pdf", lambda *a, **k: pdf)
    mail = SimpleNamespace(message_id="<walk@p>", subject="Re: deals", from_email=t.email,
                           text="I'd like to walk it Thursday, POF attached.", in_reply_to=row.message_id,
                           references=[row.message_id], received=SAT)
    r = fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    assert r.intent == "partner_deal_match"
    held = db.query(FirmOutbox).filter(FirmOutbox.key.like("jvdoc:%")).one()
    assert_virtual(held.subject, held.body)
    assert "confirm our walkthrough window with the listing agent" in held.body
    assert "Let me know if you or your contractor can walk it on-site during that slot." in held.body


def test_buyer_and_seller_invites_and_virtual_requests(db, operator):
    from engine import disposition as dp
    lead = listed(db)
    msgs = vi.request_messages("1 Test St, Newark", "seller")
    for text in msgs.values():
        assert_virtual(text)
    assert "recorded phone video" in msgs["sms_owner"] and "recorded phone video" in msgs["email"]      # v6.2c-2: never FaceTime
    assert "FaceTime" not in msgs["sms_owner"] + msgs["email"]
    assert_virtual(vi.request_messages("1 Test St, Newark", "agent")["sms_agent"])
    # remote disposition: the access request to the agent / seller and the invite to a matched buyer
    assert_virtual(dp.access_request(lead, "seller"), dp.access_request(lead, "agent"))


# -- scripts and contracts ----------------------------------------------------------------------------------------------
def test_call_brief_block_script_and_battle_cards_say_who_walks_it(db, operator, monkeypatch):
    from db.models import Interaction
    from engine import call_sheet as cs
    from engine import preflight
    from engine.scripts import build_battle_card, render_markdown
    lead, agent = agent_lead(db, list_price=340_000)
    sent, call = datetime(2026, 11, 3, 14, 16), datetime(2026, 11, 3, 17, 15)
    db.add(Interaction(lead_id=lead.id, contact_id=agent.id, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT",
                       occurred_at=sent, next_followup_at=call, debrief_json={"packet": {"kind": "fact_check"}}))
    lead.next_followup_at = call
    db.flush()
    monkeypatch.setattr(preflight, "check", lambda lead, today=None: preflight.Preflight(status="GO"))
    [d] = gs.followup_events(db, lead, datetime(2026, 11, 3, 14, 20))
    brief = d.body["description"]
    assert '7) "Do you want to see it?": "Photos or a short video first, please. ' + hc.walk_sentence() in brief
    assert_virtual(brief)
    block = "\n".join(cs.block_script("A", db))
    assert hc.walk_sentence() in block and "My partner" not in block
    assert_virtual(block)
    # battle cards: A (sheriff-sale homeowner) and D (listing agent)
    a_card = build_battle_card(make_lead(db, absentee=False))
    d_lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=380000)
    add_contact(db, d_lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="9735550100", email="pat@broker.test")
    d_card = build_battle_card(d_lead)
    for card in (a_card, d_card):
        see = next(o for o in card.objections if o.key == "see_it")
        assert hc.walk_sentence() in see.response and "I work remotely" in see.response
        assert_virtual(render_markdown(card), *[o.response for o in card.objections])


def test_contract_documents_never_say_the_operator_attends(db, tmp_path):
    from engine import contracts as c
    from engine.contracts import build_deal_sheet, generate, to_markdown
    lead = make_lead(db, vacant=True, year_built=1950)
    lead.occupancy_status, lead.occupancy_confirmed_at = "VACANT", datetime.now()
    add_contact(db, lead, name="Quinn Sample")
    texts = [generate(db, lead, kind, out_root=tmp_path).paths[0].read_text() for kind in ("loi", "psa")]
    texts.append(to_markdown(c.build_jv(lead)))
    texts.append(to_markdown(build_deal_sheet(lead)))
    for t in texts:
        assert_virtual(t)
    from pypdf import PdfReader
    p = c.generate_partner_buyout_agreement_pdf("14 Example Ave, Asbury Park", "Monmouth", "NJ", "", None, 470_000, 20_000,
                                                490_000, out_dir=tmp_path)
    jv = " ".join(PdfReader(str(p)).pages[0].extract_text().split())
    assert "walkthrough of the Property (by Funding Principal or its contractor)" in jv
    assert_virtual(jv)


# -- 3. the source-level scan -------------------------------------------------------------------------------------------
SCAN_DIRS = ("engine", "scripts", "agents", "web", "swarm", "core", "db")


def _allowlist() -> list[tuple[str, str, str]]:
    out = []
    for line in (ROOT / "tests" / "virtual_mode_allowlist.txt").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        path, text, reason = (line.split("\t") + ["", ""])[:3]
        assert path and text and reason.strip(), f"allowlist line needs a path, an exact text and a reason: {line!r}"
        assert len(text) >= 15, f"allowlist text is too short to be specific (it would blanket-allow a file): {line!r}"
        out.append((path.strip(), text, reason.strip()))
    return out


def _py_strings(path: Path):
    """Every string constant in a module (docstrings left out: they are not templates), as (line, text)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body \
                and isinstance(node.body[0], ast.Expr) and isinstance(getattr(node.body[0], "value", None), ast.Constant):
            docs.add(id(node.body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            yield node.lineno, node.value


def _yaml_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _yaml_strings(k)
            yield from _yaml_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _yaml_strings(v)


def _sources():
    """(repo-relative path, line, text) for every string the code base can say."""
    for d in SCAN_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            rel = str(path.relative_to(ROOT))
            for line, text in _py_strings(path):
                yield rel, line, text
    for rel in ("site/index.html", "site/buyers.html", "site/site.js"):
        path = ROOT / rel
        if path.exists():
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                yield rel, n, line
    import yaml
    for path in sorted((ROOT / "config").rglob("*.yaml")):
        if "sources" in path.parts:
            continue
        for text in _yaml_strings(yaml.safe_load(path.read_text(encoding="utf-8"))):
            yield str(path.relative_to(ROOT)), 0, text
    for path in sorted((ROOT / ".claude" / "commands").glob("*.md")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            yield str(path.relative_to(ROOT)), n, line


def _flagged():
    for rel, line, text in _sources():
        flat = " ".join(text.split())
        if hits(flat) or hc.attendance_words(flat):
            yield rel, line, flat


def test_no_template_in_the_code_base_says_the_operator_attends_a_property():
    allow = _allowlist()
    bad = [(rel, line, flat[:140]) for rel, line, flat in _flagged()
           if not any(rel == p and t in flat for p, t, _ in allow)]
    assert not bad, "physical-attendance wording (the operator works 100% remotely; fix the template or list the line in " \
                    f"tests/virtual_mode_allowlist.txt with a reason): {bad}"


def test_every_allowlist_entry_still_matches_something():
    flagged = list(_flagged())
    stale = [(p, t) for p, t, _ in _allowlist() if not any(rel == p and t in flat for rel, _, flat in flagged)]
    assert not stale, f"stale allowlist entries: {stale}"


def test_the_buyer_and_agent_standard_lines_are_the_only_walkthrough_templates_in_the_copy_modules():
    """The launchpad, the JV hold and the negotiator build their walkthrough sentences from human_copy (one wording)."""
    launchpad = (ROOT / "scripts" / "sms_launchpad.py").read_text()
    assert launchpad.count("hc.buyer_walk_line(") == 2 and "walking it" not in launchpad.lower()
    outbox = (ROOT / "engine" / "firm_outbox.py").read_text()
    assert "Let me know if you or " in outbox and "can walk it on-site during that slot" in outbox
    for rel in ("engine/agent_outreach.py", "engine/reply_negotiator.py", "engine/gcal_sync.py", "engine/call_sheet.py",
                "engine/scripts.py"):
        text = (ROOT / rel).read_text()
        assert "can be walked" not in text and "My partner can walk" not in text and "My partner walks" not in text, rel
