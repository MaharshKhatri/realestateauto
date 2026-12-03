"""engine/reply_negotiator.py: parsing agent replies, the traffic light against the buyer-implied numbers, the human
reply, proof-of-funds and risk handling, and what gets recorded."""
from __future__ import annotations

from datetime import datetime

import pytest

from core.config import settings
from db.models import CashBuyer, Interaction, JVPartner
from engine import human_copy as hc
from engine import reply_negotiator as rn
from tests.factories import add_contact, make_lead

QUANT = {"model": "quant", "buyer_max": 302000, "buyer_max_solve": 302000, "buyer_max_alpha": 338500, "binding": "min_roi",
         "mao_walkaway": 292000, "mao_target": 278800, "opening_offer": 245300, "fee_target": 20000, "min_fee": 10000,
         "alpha_effective": 0.724, "alpha": {"alpha": 0.797, "level": "town", "n": 20, "q25": 0.85, "name": "EDISON TWP"},
         "buyer": {"purchase_price": 302000, "rehab": 60000, "rehab_contingency": 6000, "buyer_closing": 4530,
                   "taxes_held": 5000, "carry": 2100, "capital_cost": 24000, "resale_net": 467000,
                   "total_investment": 403630, "profit": 60555, "roi": 0.15, "holding_months": 6}}


@pytest.fixture()
def operator(monkeypatch):
    for k, v in {"name": "Jordan Operator", "company_name": "Garden State Home Buyers LLC", "phone": "908-555-0100",
                 "email": "jordan@example.test", "mailing_address": "PO Box 10, Edison, NJ 08817"}.items():
        monkeypatch.setitem(settings()["operator"], k, v)


def listed(db, **kw):
    kw.setdefault("assumptions", {"quant": QUANT, "arv_before_tax_drag": 500000, "frfpa_applies": False})
    lead = make_lead(db, sheriff_days=None, upset=None, stale_listing=True, list_price=380000, **kw)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="9735550100", email="pat@broker.test",
                company="Garden Realty")
    v = lead.property.current_valuation
    v.mao_conservative, v.mao_aggressive, v.anchor_offer, v.target_assignment_fee = 278800, 292000, 245300, 20000
    db.flush()
    return lead


# -- parsing ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, counter, intents", [
    ("Seller would take 355k, not a penny less.", 355000, {"COUNTER"}),
    ("They countered at $355,000. Taxes are $9,800. Built 1925, 1,400 sqft.", 355000, {"COUNTER"}),
    ("Honestly they're looking for something in the mid 300s", 350000, {"COUNTER"}),
    ("its in the low 400s, high 200s won't do it", 425000, {"COUNTER"}),
    ("Your offer of $228,800 is way too low. Seller wants 310", 310000, {"COUNTER", "REJECT"}),
    ("Rent is $2,100 a month, tenants are month to month. Seller needs 30 days. Payoff is $190,000; they'd take 265k.",
     265000, {"COUNTER", "TENANTS"}),
    ("$1.2M is the number, firm.", 1200000, {"COUNTER"}),
    ("Owner wants 275,000 net. The HOA is $300/mo.", 275000, {"COUNTER"}),
    ("Yes it's still available, no offers yet. What's your number?", None, {"AVAILABLE"}),
    ("Still active, bring me an offer.", None, {"AVAILABLE"}),
    ("Not under contract yet - send me your best offer with proof of funds", None, {"AVAILABLE", "POF_REQUEST"}),
    ("Sorry, we went under contract last week.", None, {"UNDER_CONTRACT"}),
    ("It's no longer available, accepted an offer Monday.", None, {"UNDER_CONTRACT"}),
    ("We have multiple offers, highest and best by Friday 5pm. FYI there's an underground oil tank and it's tenant occupied.",
     None, {"HIGHEST_AND_BEST", "OIL_TANK", "TENANTS"}),
    ("Accepted! Send over the contract.", None, {"ACCEPT"}),
    ("That works for the seller, send the paperwork.", None, {"ACCEPT"}),
    ("Please remove me from your list", None, {"OPT_OUT"}),
    ("STOP", None, {"OPT_OUT"}),
    ("Not interested, way too low.", None, {"REJECT"}),
    ("The house needs a new CO and the seller is the estate executor. Who are you with?", None, {"CO", "ESTATE", "QUESTION"}),
    ("Bank has to approve it, it's a short sale.", None, {"SHORT_SALE"}),
    ("Can you send proof of funds and your POF letter?", None, {"POF_REQUEST"}),
    ("Good morning, we just arip'd it. Feel free to show for backup.", None, {"BACKUP"}),   # backup wins
    ("It's ARIP right now, attorney review in progress.", None, {"UNDER_CONTRACT"}),
    ("Hi Maharsh,\nThe home is still available!\nAre you interested in a tour?", None, {"AVAILABLE", "ASKS_SHOWING"}),
    ("Good morning.\nThe asking price is $549k.", None, set()),
    ("They want maximum return as per the condition of the house, asking is 395\nMake an offer", None, {"AVAILABLE"}),
    ("Asking is 395 firm.", 395000, {"COUNTER"}),
])
def test_parse_reply(text, counter, intents):
    p = rn.parse_reply(text)
    assert p.counter_amount == counter
    assert intents <= p.intents, (p.intents, p.notes)


def test_parse_ignores_phones_years_and_units():
    p = rn.parse_reply("Call me at (973) 555-0100 or 201-555-0199. Built in 1925, 1,400 sqft, taxes 9,800. 10 day inspection.")
    assert p.amounts == [] and p.counter_amount is None and p.intents == {"CALL_ME"}   # "call me" is read, numbers aren't
    assert rn.parse_reply("highest and best by Friday 5pm").deadline == "by Friday 5pm"


# -- traffic light -------------------------------------------------------------------------------------
def test_green_when_counter_is_under_the_walkaway(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller would take 285k if you can close fast.", now=datetime(2026, 10, 20, 9, 0))
    assert a.verdict == "GREEN" and a.headline.startswith("ACCEPT & LOCK UP NOW") and a.numbers["fee_at_counter"] == 17000
    assert a.numbers["counter"] == 285000 and a.numbers["buyer_roi_at_max"] >= 0.15 - 1e-6
    assert "$285,000 works." in a.reply_text and "--- Offer Summary ---" in a.reply_text and "PO Box 10" in a.reply_text
    assert "designated purchasing entity" in a.reply_text and "$0 brokerage fee owed by the Buyer" in a.reply_text
    assert a.style == [] and hc.word_count(hc.split_signature(a.reply_text)[0]) < 90
    assert "STOP" not in a.sms_text and a.stage_to == "NEGOTIATING" and a.followup_at is not None
    assert any("written offer" in x for x in a.actions) and any("rider" in x for x in a.actions)


def test_yellow_counters_with_the_cost_math(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller countered at $305,000.")
    # 2026-11-03: one move only, and it is the best and final (buyer max 302K - the $5K minimum fee)
    assert a.verdict == "YELLOW" and a.headline.startswith("BEST AND FINAL AT $297,000")
    assert a.numbers["our_counter"] == 297000 and a.numbers["fee_at_our_counter"] == 5000
    # 2026-11-14 (FIX 4): no repair / tax math in the answer, just the one move
    assert "of work" not in a.reply_text and "in taxes" not in a.reply_text and "best and final is $297,000" in a.reply_text
    assert "gone back over my numbers carefully" in a.reply_text
    assert a.style == [] and a.followup_at.hour == 10


def test_red_holds_and_sets_the_drip(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "They want 360k, not budging.", now=datetime(2026, 10, 20, 9, 0))
    assert a.verdict == "RED" and a.headline == "HOLD FIRM AT $297,000 / SET 14-DAY DRIP"
    assert "$297,000" in a.reply_text and a.followup_at.date().isoformat() == "2026-11-03" and a.style == []
    # we never named a price and our final is 78% of the $380K ask: a "no" gets no number, just a 30-day check-in
    cold = rn.analyze(db, lead, "Not interested.", now=datetime(2026, 10, 20, 9, 0))
    assert cold.verdict == "RED" and "$" not in cold.reply_text.split("---")[0] and cold.followup_at.date().isoformat() == "2026-11-19"
    lead.offer_amount = 285_000                          # after a written offer, the ceiling is on the record
    reject = rn.analyze(db, lead, "Not interested, too low.", now=datetime(2026, 10, 20, 9, 0))
    assert reject.verdict == "RED" and "$297,000" in reject.reply_text and reject.followup_at.date().isoformat() == "2026-11-03"


def test_far_apart_counter_names_no_number(db, operator):
    """2026-11-03: a ceiling far under their number reads as a lowball. Under 80% of it we say we're too far apart."""
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller wants 400k firm.", now=datetime(2026, 10, 20, 9, 0))      # 297K = 74% of 400K
    body = a.reply_text.split("---")[0]
    assert a.verdict == "RED" and "TOO FAR APART" in a.headline and "$297,000" not in a.reply_text
    assert "My as-is cash numbers don't reach $400,000 right now" in body and "please keep me in mind" in body
    assert a.followup_at.date().isoformat() == "2026-11-19"
    from engine import human_copy as hc
    assert hc.lint(a.reply_text) == []


def test_full_price_is_their_number(db, operator):
    """2026-11-05: Edison answered "what would the seller need to net?" with "Full price" on 114 Example Ave, and the desk
    read it as a question. "Full price" is their number: the ask, stated plainly."""
    from engine import agent_outreach as ao
    lead = listed(db)
    ask = float(ao.listing_gap(lead)["list_price"])
    a = rn.analyze(db, lead, "Full price\n\nSent from my iPhone", now=datetime(2026, 10, 20, 9, 0))
    assert a.parsed.counter_amount == ask and a.parsed.counter_explicit and "COUNTER" in a.parsed.intents
    assert a.verdict in ("RED", "YELLOW") and a.headline and "ANSWER THEM" not in a.headline
    assert not rn.full_price_asked("Below asking price is fine with them") and not rn.full_price_asked("What's the asking price?")
    assert rn.full_price_asked("Seller wants full asking") and rn.full_price_asked("They're firm on list price")


def test_at_least_asking_is_their_number(db, operator):
    """2026-11-09: Suzanne answered "what would the seller need to net?" on 8 Specimen Dr with "They would want at least asking
    $375,000", and the desk found no number (the list price quoted back was dropped). "At least asking" is the ask."""
    from engine import agent_outreach as ao
    lead = listed(db)
    ask = float(ao.listing_gap(lead)["list_price"])
    a = rn.analyze(db, lead, "They would want at least asking $375,000", now=datetime(2026, 10, 20, 9, 0))
    assert a.parsed.counter_amount == ask and a.parsed.counter_explicit and "COUNTER" in a.parsed.intents
    for yes in ("Seller wants asking.", "Nothing less than asking", "no less than the asking price", "at least list price"):
        assert rn.full_price_asked(yes), yes
    for no in ("What's the asking price?", "Below asking is fine", "needs listing photos", "at least 30 days to close"):
        assert not rn.full_price_asked(no), no


def test_near_asking_is_their_number_approximately(db, operator):
    """2026-11-07: Nicole answered "what would the seller need to net?" on 5 Demo Rd with "It is near asking price", and
    the desk drafted "answer them, then ask for a number" again. Their number is about the ask, never stated plainly."""
    from engine import agent_outreach as ao
    lead = listed(db)
    ask = float(ao.listing_gap(lead)["list_price"])
    a = rn.analyze(db, lead, "It is near asking price\n\nNicole Sample\nREALTOR\u00ae", now=datetime(2026, 10, 20, 9, 0))
    assert a.parsed.counter_amount == ask and not a.parsed.counter_explicit and "COUNTER" in a.parsed.intents
    assert a.headline and "ANSWER THEM" not in a.headline
    for no in ("Offers are nowhere near asking", "Is it near asking price?", "We're not close to asking", "close to accepting"):
        assert not rn.near_ask_asked(no), no
    for yes in ("Seller wants close to asking.", "Around list price", "near full price", "just under asking"):
        assert rn.near_ask_asked(yes), yes


def test_their_number_above_an_unsure_final_gets_facts_not_a_ceiling(db, operator, monkeypatch):
    """2026-11-05: "Full price" on 114 Example Ave was drafted as "hold at $499K" while the call sheet said agree to
    nothing (no living area on record). With our own number unsure, nothing goes in writing: ask for the fact."""
    from core.config import settings
    from engine import offer_math
    lead = listed(db)
    monkeypatch.setitem(settings(), "firm", {**dict(settings().get("firm") or {}), "enforce": True})
    monkeypatch.setattr(offer_math, "certainty_issues", lambda lead, session=None, today=None:
                        ["the living area isn't on record"])
    for text in ("Seller wants 340k firm.", "Seller wants 310k."):          # 297K final: hold range, best-and-final range
        a = rn.analyze(db, lead, text, now=datetime(2026, 10, 20, 9, 0))
        body = a.reply_text.split("---")[0]
        assert "FACTS FIRST" in a.headline and "$297,000" not in a.reply_text and "best and final" not in body.lower()
        assert "square footage" in body and a.numbers.get("our_counter") is None
        from engine import human_copy as hc
        assert hc.lint(a.reply_text) == []
    # Far apart stays the plain "too far apart" note; a sure number keeps the hold.
    assert "TOO FAR APART" in rn.analyze(db, lead, "Seller wants 400k firm.", now=datetime(2026, 10, 20, 9, 0)).headline
    monkeypatch.setattr(offer_math, "certainty_issues", lambda lead, session=None, today=None: [])
    assert "HOLD FIRM" in rn.analyze(db, lead, "Seller wants 340k firm.", now=datetime(2026, 10, 20, 9, 0)).headline


def test_risk_buffers_move_the_numbers_and_add_language(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller would take 285k. Heads up: there is an underground oil tank and it's tenant occupied, "
                             "and the town will want a new CO.")
    # tank $3.5K (the offer's terms make the seller remove a found tank), tenants $9K, CO $1.5K
    assert a.numbers["risk_buffer"] == 3500 + 9000 + 1500 and a.numbers["adjusted_walkaway"] == 297000 - 14000
    assert a.verdict == "YELLOW"                     # 285K is above the buffered walk-away (283,000)
    assert "tank sweep" in a.reply_text and "46:8-19" in a.reply_text and "5:70-2.3" in a.reply_text
    assert any("TENANT" in x for x in a.actions) and a.style == []


def test_bidding_war_never_goes_above_the_walkaway(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "We have multiple offers, highest and best by noon tomorrow.")
    assert a.verdict == "YELLOW" and a.headline == "BEST AND FINAL AT $297,000" and "best and final is $297,000" in a.reply_text
    lead.offer_amount = 300000          # we somehow offered more than the walk-away before: hold there, never raise
    a2 = rn.analyze(db, lead, "Highest and best please.")
    assert a2.numbers["our_counter"] == 300000


def test_available_hands_off_to_touch_two(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "Yes still available, what's your offer?")
    assert a.verdict == "GREEN" and a.headline.startswith("SEND THE OFFER NOW") and "--- Offer Summary ---" in a.reply_text
    assert "$292,000" in a.reply_text and a.stage_to == "CONTACTED" and a.style == []      # buyer max 302K - $10K


def test_under_contract_and_question_and_accept(db, operator):
    lead = listed(db)
    uc = rn.analyze(db, lead, "Sorry, we're already in attorney review.", now=datetime(2026, 10, 20, 9, 0))
    assert uc.verdict == "INFO" and "under contract" in uc.headline and uc.followup_at.date().isoformat() == "2026-12-04"
    assert "congratulations" in uc.reply_text and "$" not in hc.split_signature(uc.reply_text)[0] and uc.style == []
    q = rn.analyze(db, lead, "Who are you with?")
    assert q.verdict == "INFO" and "investor buying for myself" in q.reply_text and q.style == []
    lead.offer_amount = 245300
    ok = rn.analyze(db, lead, "Seller accepted your offer, send the contract.")
    assert ok.verdict == "GREEN" and ok.headline.startswith("THEY ACCEPTED $245,300") and ok.numbers["fee_at_counter"] == 56700


def test_pof_request_with_and_without_a_partner(db, operator):
    lead = listed(db)
    b = CashBuyer(entity_key="M1", entity_name="MATCH LLC", contact_name="Casey Match", phone="9085550177")
    db.add(b)
    db.flush()
    from db.models import BuyerMatch
    db.add(BuyerMatch(lead_id=lead.id, buyer_id=b.id, score=90, rank=1))
    db.flush()
    db.refresh(lead)
    a = rn.analyze(db, lead, "Can you send proof of funds?")
    # 2026-11-09: no verified partner = no letter is promised (the old draft said one was coming); facts first instead.
    # 2026-11-10: and no volunteered weakness: the true process (POF at contract, confirmed in attorney review), never
    # a fund, group or partner that doesn't exist
    assert a.headline == "PROOF OF FUNDS AT CONTRACT: FACTS FIRST" and a.partner["partner"] is None
    assert any("Casey Match" in x and "#/partners" in x for x in a.actions)
    assert "comes with the signed contract" in a.reply_text and "attorney review" in a.reply_text
    for never in ("don't have", "no proof", "together", "partner provides", "investment group", "our fund"):
        assert never not in a.reply_text.lower()
    assert a.style == []
    p = JVPartner(entity_name="RIVER HOMES LLC", contact_name="Sam Rivera", status="ACTIVE_PARTNER", pof_verified=True,
                  pof_share_ok=True, pof_document_path="/x/pof.pdf", target_counties=["Essex"], min_price=100000,
                  max_price=900000, max_rehab="HEAVY", velocity_score=10)
    db.add(p)
    db.flush()
    a2 = rn.analyze(db, lead, "Send POF please, seller would take 288k")
    assert a2.verdict == "GREEN" and a2.partner["partner"]["name"] == "Sam Rivera"
    assert any("Attach the proof of funds" in x for x in a2.actions)


def test_gates_block_prices(db, operator):
    blocked = listed(db, verdict="EQUITY_RESCUE_REFERRAL")
    a = rn.analyze(db, blocked, "Seller wants 250k")
    assert a.verdict == "INFO" and a.headline.startswith("REFER") and "$" not in hc.split_signature(a.reply_text)[0]
    covered = listed(db, assumptions={"quant": QUANT, "frfpa_applies": True, "frfpa_floor": 328000})
    c = rn.analyze(db, covered, "They'd take 300k")
    assert c.verdict == "INFO" and "FRFPA FLOOR" in c.headline and "$" not in hc.split_signature(c.reply_text)[0]
    bare = make_lead(db, sheriff_days=None, upset=None, verdict=None, stale_listing=True)
    add_contact(db, bare, contact_type="LISTING_AGENT", name="Pat Agent", phone="9735550100", email="pat@broker.test")
    u = rn.analyze(db, bare, "Seller wants 250k")
    assert u.headline == "UNDERWRITE FIRST" and u.verdict == "INFO"


def test_record_writes_interaction_counter_stage_and_opt_out(db, operator):
    lead = listed(db)
    a, inter = rn.analyze_and_record(db, lead, "Seller countered at $305,000.", now=datetime(2026, 10, 20, 9, 0))
    assert inter.outcome == "AGENT_REPLIED" and inter.channel == "email_in" and inter.contact_id
    assert lead.last_counter_amount == 305000 and lead.status_stage == "NEGOTIATING"
    assert lead.next_followup_at == a.followup_at and inter.debrief_json["verdict"] == "YELLOW"
    assert db.query(Interaction).filter_by(lead_id=lead.id, outcome="AGENT_REPLIED").count() == 1
    out, _ = rn.analyze_and_record(db, lead, "Please remove me from your list.")
    agent = next(c for c in lead.contacts if c.contact_type == "LISTING_AGENT")
    assert out.headline == "OPTED OUT" and out.reply_text == "" and agent.dnc_status == "dnc"


def test_every_reply_passes_the_human_copy_lint(db, operator):
    lead = listed(db)
    for text in ("Seller would take 285k", "Seller countered at $305,000.", "They want 400k.", "still available",
                 "multiple offers, highest and best", "accepted, send contract", "we're under contract", "who are you?",
                 "send proof of funds", "not interested", "285k but there's an oil tank and tenants"):
        a = rn.analyze(db, lead, text)
        assert a.style == [], (text, a.style)
        head = hc.split_signature(a.reply_text)[0]
        limit = 110 if a.headline.startswith("SEND THE OFFER NOW") else 90     # Touch 2 reuses the outreach packet
        assert hc.word_count(head) < limit, (text, hc.word_count(head))
        for phrase in ("drive by", "door-knock", "stop by", "cash buyer", "postpone the sale", "stop the foreclosure"):
            assert phrase not in a.reply_text.lower()
        assert hc.lint(a.sms_text, sms=True) == [] or a.sms_text == ""


@pytest.mark.parametrize("text, ack", [
    ("Sounds good! Thank you!\n\nGet Outlook for Android", True), ("Thanks!\nJennifer", True), ("Will do, thanks", True),
    ("Thank you so much", True), ("Sounds good, what's your number?", False), ("Thanks, seller wants 340", False),
    ("Thanks. It is still available.", False), ("Sounds good. Send it over", False)])
def test_a_plain_thank_you_is_recognized(text, ack):
    """2026-11-04: "Sounds good! Thank you!" after our backup note became a 📞 call event and "waiting on you"."""
    assert rn.is_ack(text) is ack


@pytest.mark.parametrize("text, counter", [
    ("Prob 550", 550000), ("550", 550000), ("Around 480", 480000), ("maybe 425 if it closes fast", 425000),
    ("about 30 days", None), ("Probably 3 bedrooms", None)])
def test_a_hedged_short_number_is_thousands_but_not_stated_plainly(text, counter):
    """2026-11-04: Juliet's "Prob 550" (ask $575K) was dropped as $550, and the reply asked her for a number again."""
    p = rn.parse_reply(text)
    assert p.counter_amount == counter
    if counter:
        assert p.counter_explicit is False             # a guess: a priced answer to it waits for the operator


@pytest.mark.parametrize("text, ok", [
    ("Sure, you can absolutely", True), ("Yes please do\nGeri", True), ("Of course!", True), ("That's fine, thanks", True),
    ("Sure, but the seller wants 300", False), ("Yes, is your offer coming?", False), ("Still available", False)])
def test_a_yes_to_our_check_in(text, ok):
    """2026-11-04: Geri's "Sure, you can absolutely" to "mind if I check back in about 30 days?" was read as available."""
    assert rn.is_checkin_ok(text) is ok


def test_the_answer_greets_the_person_who_wrote(db):
    """2026-11-04: Jacqui handed the thread to her colleague Geri; the answer to Geri opened "Hi Jacqueline"."""
    lead = listed(db)
    geri = add_contact(db, lead, contact_type="LISTING_AGENT", name="Geri Colleague", email="geri@broker.test",
                       company="Garden Realty")
    db.flush()
    assert rn.analyze(db, lead, "Seller wants 300k").reply_text.startswith("Hi Pat")
    assert rn.analyze(db, lead, "Seller wants 300k", agent=geri).reply_text.startswith("Hi Geri")


def test_what_is_your_max_gets_the_best_and_final(db):
    """2026-11-04: Juliet asked "What is your max?" and the draft asked for the seller's number again."""
    lead = listed(db)
    a = rn.analyze(db, lead, "What is your max?")
    final = a.numbers["adjusted_walkaway"]
    assert a.headline.startswith("THEY ASKED YOUR MAX") and f"${final:,.0f}" in a.reply_text
    assert "what would the seller" not in a.reply_text.lower()


def test_so_no_is_a_no():
    """2026-11-04: "We had 2 offers over 5 so no." was read as a question to answer."""
    assert "REJECT" in rn.parse_reply("We had 2 offers over 5 so no.").intents
    assert "REJECT" in rn.parse_reply("Seller countered at 500 so no").intents
    assert "REJECT" not in rn.parse_reply("Still available, so no rush on your end").intents


def test_withdrawn_is_off_the_market_not_under_contract():
    """2026-11-05: "The house was withdrawn" got "congratulations on getting it under contract"."""
    p = rn.parse_reply("The house was withdrawn")
    assert "EXPIRED" in p.intents and "UNDER_CONTRACT" not in p.intents


def test_sold_as_is_is_the_condition_not_a_sale():
    """2026-11-06: "However, it is sold as is." read as SOLD, and the desk congratulated the agent on a contract."""
    text = ("The listing price is 525,000. The sellers are willing negotiate. Given the comps, they are willing to "
            "negotiate now lower than 510,000.\nThe roof, deck (trex) and water heater are about 3 years old. The "
            "bathroom upstairs is not operational. However, it is sold as is.")
    p = rn.parse_reply(text)
    assert "UNDER_CONTRACT" not in p.intents and p.counter_amount == 510000 and not p.counter_explicit
    for sold in ("Sorry, it sold last week.", "It's already sold.", "We sold it."):
        assert "UNDER_CONTRACT" in rn.parse_reply(sold).intents, sold
    for as_is in ("Being sold as-is.", "Property sold strictly as is", "sold in as is condition"):
        assert "UNDER_CONTRACT" not in rn.parse_reply(as_is).intents, as_is


def test_just_started_review_is_under_contract():
    # 2026-11-06, 23 Demo Dr: "Just started review" answers our "or already in attorney review?"
    assert rn.parse_reply("Just started review\n\nTom Minkina\nKeller Williams Realty").intents == {"UNDER_CONTRACT"}
    assert "UNDER_CONTRACT" in rn.parse_reply("Currently in review").intents
    # ...but our offer being reviewed by the seller is not a contract
    assert "UNDER_CONTRACT" not in rn.parse_reply("Your offer is in review with the seller").intents
    assert "UNDER_CONTRACT" not in rn.parse_reply("I'll review your offer with the seller").intents


def test_nothing_the_seller_would_consider_is_a_no():
    # 2026-11-06, 73 Dummy Ave (typo kept, line break mid-sentence)
    text = ("Called you, but no answer.\n\nI am in no position to speak on the seller's behalf regarding their\n"
            "flexibility on price. You're welcome to make an offer like any other buyer.\nBased on this conversation, "
            "I anticipate it not being anyhting the seller\nwould consider.")
    assert "REJECT" in rn.parse_reply(text).intents
    assert "REJECT" in rn.parse_reply("The seller won't even consider anything under asking").intents
    assert "REJECT" not in rn.parse_reply("Yes, still available. The seller would consider offers").intents


def test_back_on_the_market_is_available_not_under_contract():
    # 2026-11-06, 37 Specimen Ave: the desk congratulated the agent on a contract that had fallen through a month ago
    for text in ("I was under contract a little over a month ago, but it's back on the market.\n\nNecker Jean",
                 "I said it's back on the market. It WAS under contract."):
        intents = rn.parse_reply(text).intents
        assert "AVAILABLE" in intents and "UNDER_CONTRACT" not in intents
    assert rn.parse_reply("It's under contract.").intents == {"UNDER_CONTRACT"}
    assert "UNDER_CONTRACT" in rn.parse_reply("It is now under contract again").intents


def test_escrow_too_low_is_a_deposit_point_not_a_no():
    # 2026-11-11, 14 Example Ave: read as a REJECT and answered "my ceiling is $X ... if the seller's thinking changes"
    text = ("Good morning. We are currently working with the tenant to vacate the home.\nWe may need a later closing date. "
            "TBD. Also, the escrow amount is too low.\nIf you are interested in negotiating these 2 items, we can move on "
            "to\nnegotiating the price. Please let me know.")
    assert "REJECT" not in rn.parse_reply(text).intents
    assert "REJECT" not in rn.parse_reply("Your deposit is too low").intents
    assert "REJECT" in rn.parse_reply("Your offer is too low.").intents
    assert "REJECT" in rn.parse_reply("The deposit is fine but the price is too low").intents


def test_signed_offer_finishing_attorney_review_is_under_contract():
    # 2026-11-10, 90-92 Demo Ave: read as an unclassified question
    text = ("Hello, How are you. Right now we have a signed offer. The owner is working on items on his end so that we "
            "can complete attorney review.")
    intents = rn.parse_reply(text).intents
    assert "UNDER_CONTRACT" in intents and "AVAILABLE" not in intents
    assert "UNDER_CONTRACT" not in rn.parse_reply("Please send a signed offer and I'll present it").intents


def test_a_number_youre_looking_to_come_in_at_asks_for_our_offer():
    # 2026-11-10, 56 N Mock St: the agent asked for our backup number and the reply sat as an unclassified question
    text = ("Ok I understand but I can't reach out to you if I don't know a number you're looking to come in at. "
            "When you do know please let me know")
    assert "AVAILABLE" in rn.parse_reply(text).intents
    assert "AVAILABLE" in rn.parse_reply("What's the price you'd be comfortable with?").intents


def test_back_on_the_market_alone_is_available():
    # 2026-11-10, 64 Specimen St: no contract word at all, so the reply sat as an unclassified question
    text = ("Hi Maharsh,\n\nThanks for checking in. The property at 64 Specimen St is currently back on\nthe market. "
            "Last buyer fell thru\n\nBest,")
    assert rn.parse_reply(text).intents == {"AVAILABLE"}
    assert rn.parse_reply("Our buyer fell through last week").intents == {"AVAILABLE"}
    for text in ("It's under contract. If it comes back on the market I'll let you know.",
                 "We are in attorney review. I'll reach out if the deal falls through."):
        intents = rn.parse_reply(text).intents
        assert "UNDER_CONTRACT" in intents and "AVAILABLE" not in intents


def test_multiple_offers_get_no_written_number_until_ours_is_firm(db, operator, monkeypatch):
    """2026-11-06, 4 Placeholder Ter: "We do have a few offers" was drafted as a written best and final ($370,000) on a house
    with no living area on record and an ask-first reach. Facts (or the seller's number) first, never a guess in writing."""
    from core.config import settings
    from engine import offer_math
    from engine import human_copy as hc
    lead = listed(db)
    text = "Yes it is still available. We do have a few offers and are expecting another offer."
    monkeypatch.setitem(settings(), "firm", {**dict(settings().get("firm") or {}), "enforce": True})
    monkeypatch.setattr(offer_math, "certainty_issues", lambda lead, session=None, today=None:
                        ["the living area isn't on record"])
    a = rn.analyze(db, lead, text, now=datetime(2026, 10, 20, 9, 0))
    body = a.reply_text.split("---")[0]
    assert "FACTS FIRST" in a.headline and "$297,000" not in a.reply_text and "best and final" not in body.lower()
    assert "square footage" in body and a.numbers.get("our_counter") is None and hc.lint(a.reply_text) == []
    # No doubts, but an ask-first house: ask the seller's number instead of naming ours.
    monkeypatch.setattr(offer_math, "certainty_issues", lambda lead, session=None, today=None: [])
    real = offer_math.firm_offer
    monkeypatch.setattr(offer_math, "firm_offer", lambda lead, session=None, **kw:
                        offer_math.FirmOffer(**{**real(lead, session).__dict__, "tier": "ask_first"}))
    a = rn.analyze(db, lead, text, now=datetime(2026, 10, 20, 9, 0))
    assert "FACTS FIRST" in a.headline and "net" in a.reply_text.split("---")[0] and "$297,000" not in a.reply_text
    # A firm number keeps the written best and final.
    monkeypatch.setattr(offer_math, "firm_offer", lambda lead, session=None, **kw:
                        offer_math.FirmOffer(**{**real(lead, session).__dict__, "tier": "firm"}))
    assert "BEST AND FINAL AT" in rn.analyze(db, lead, text, now=datetime(2026, 10, 20, 9, 0)).headline


def test_available_typos_still_read_as_available():
    # 2026-11-06, 49 Mock Ct: "It is still aviilable" waited as an open question
    for text in ("It is still aviilable\n\nBeverly Lyons", "Yes it's availble", "still avaliable"):
        assert "AVAILABLE" in rn.parse_reply(text).intents, text
    assert "AVAILABLE" not in rn.parse_reply("That is avoidable").intents



def test_a_call_request_is_answered_in_writing_by_itself(db, operator):
    """2026-11-09 (the operator: "do not leave leads stalled waiting for me to make phone calls"): Bren's "Please call
    me to discuss" and Pat's voicemail note sat for four days with no draft. Now they get a written answer the desk
    sends by itself; an agent who won't negotiate by e-mail is asked for a call window instead."""
    from engine import gmail_autopilot as gm
    lead = listed(db)
    a = rn.analyze(db, lead, "Please call me to discuss 347-564-7131")
    assert a.headline == "CALL REQUEST: ANSWERED IN WRITING" and a.headline.startswith(gm.SAFE_NO_PRICE)
    assert "bottom line" in a.reply_text and "$" not in a.reply_text.split("---")[0]
    b = rn.analyze(db, lead, "Please call me. You have not seen the property. I don't negotiate via email of people "
                             "I have not had discussions with.")
    assert b.headline == "CALL REQUEST: ANSWERED IN WRITING" and "good window" in b.reply_text


def test_value_opinion_is_not_a_counter_and_hypothetical_contract_is_not_a_contract():
    # 2026-11-09, 63 Fixture Ave: the agent disputed our fixed-up value ("more like $645,000 vs $670,000") and said the
    # seller can't "take her house off the market by going into contract if" it won't close smoothly
    text = ("I don't agree with the amount you believe the property will be worth once you've fixed it up.  I believe "
            "it would be more like $645,000 give or take vs $670,000.  Also, the comparable listings you noted aren't "
            "really applicable.\nThe Seller doesn't have the ability to take her house off the market by going into "
            "contract if the transaction isn't going to close smoothly and within a short timeframe.")
    p = rn.parse_reply(text)
    assert p.counter_amount is None and p.amounts == []
    assert "COUNTER" not in p.intents and "UNDER_CONTRACT" not in p.intents
    # a value in one sentence never hides the seller's number in the next
    q = rn.parse_reply("It's worth 600 fixed up. Seller wants 450.")
    assert q.counter_amount == 450000 and q.counter_explicit
    assert rn.parse_reply("The comps support 500. We'd take 480.").counter_amount == 480000
    # a real contract still reads as one, a condition after it doesn't change that
    assert "UNDER_CONTRACT" in rn.parse_reply("It is under contract, if that falls through I'll let you know").intents


def test_tenants_out_before_closing_is_not_a_tenant_risk():
    # 2026-11-09, 14 Example Ave: "Tenants will be out before closing" = delivered vacant (no $9K tenant buffer)
    p = rn.parse_reply("I don't know his bottom line. It has a newer furnace and water heater. Tenants will be out "
                       "before closing")
    assert "TENANTS" not in p.intents
    assert "TENANTS" in rn.parse_reply("The house is tenant occupied, lease ends in June").intents


def test_available_about_credits_is_not_the_house_being_available():
    # 2026-11-09, 63 Fixture Ave: "the sale is completely as is with no repairs or credits available for the buyer"
    p = rn.parse_reply("I spoke with the Seller's attorney and he advised that you or a partner will need to see the "
                       "house in person. Also the sale is completely as is with no repairs or credits available for "
                       "the buyer. Let me know your thoughts.")
    assert "AVAILABLE" not in p.intents
    assert "AVAILABLE" in rn.parse_reply("No credits available. It is available.").intents
    assert "AVAILABLE" in rn.parse_reply("Yes, still available, no credits available though").intents
    assert "AVAILABLE" in rn.parse_reply("Hello, it is available at this time.").intents


def test_another_listings_price_is_not_their_number():
    """2026-11-10, 910-912 Example Ave: "Still Available ..., I have another one 9 Placeholder Ave Franklin Twp $500,000"
    had read as a $500,000 counter on this house."""
    p = rn.parse_reply("Hi,\n\nIt is [STATUS].Still Available 1 Test St, I have another one 9\nSample AveFranklin Twp $500,000.")
    assert p.intents == {"AVAILABLE"} and p.counter_amount is None
    q = rn.parse_reply("Seller wants 450. I also have another one at 12 Oak St for 399k.")
    assert q.counter_amount == 450000
    r = rn.parse_reply("We have another offer at 520, best by Friday.")
    assert r.counter_amount == 520000                      # a competing offer still counts


def test_under_contract_answer_claims_a_number_only_when_one_was_sent(db, operator):
    """2026-11-10, 29 W Example St: "my number is still good" went to an agent who never got a number from us."""
    lead = listed(db)
    a = rn.analyze(db, lead, "Sellers just accepted an offer.")
    assert "number is still good" not in a.reply_text and "offer in writing the same day" in a.reply_text
    lead.offer_amount = 245300
    b = rn.analyze(db, lead, "Sellers just accepted an offer.")
    assert "my number is still good" in b.reply_text


def test_offer_of_other_listings_is_taken_up(db, operator):
    """2026-11-11, 58 W Example St: "This probably wont work then. Price is firm. but might have some other things for you"
    got only "mind if I check back in about 30 days?". An agent offering more houses gets a yes, send them."""
    text = "This probably wont work then. Price is firm. but might have some other things for you"
    assert "OTHER_LISTINGS" in rn.parse_reply(text).intents
    for t in ("I'll keep you in mind if anything comes up", "I have a few other listings that need work",
              "I might have something else for you next month"):
        assert "OTHER_LISTINGS" in rn.parse_reply(t).intents, t
    for t in ("We have other offers on it", "I have a few others interested", "Other buyers are looking at it",
              "Still available"):
        assert "OTHER_LISTINGS" not in rn.parse_reply(t).intents, t
    a = rn.analyze(db, listed(db), text, now=datetime(2026, 10, 20, 9, 0))
    body = a.reply_text.split("---")[0]
    assert a.verdict == "RED" and "please send me the others" in body and hc.lint(a.reply_text) == []
    assert any("VIP" in x for x in a.actions)


def test_talk_to_you_soon_is_a_yes_to_our_check_in():
    """2026-11-11, 25 Specimen Blvd Ave: "Sure. Talk to you soon." after our "mind if I check back in about 30 days?" sat
    waiting as a question."""
    assert rn.is_checkin_ok("Sure. Talk to you soon.") and rn.is_checkin_ok("Talk soon!")
    assert not rn.is_checkin_ok("Talk to you about the price soon?") and not rn.is_checkin_ok("Sure, they want 290")


def test_passed_on_your_offer_is_forwarding_not_a_no(db, operator):
    """2026-11-12, 27 Demo Ave: "I did pass on your offer. Prior to responding my client requests proof of funds."
    read as REJECT (the bare "pass") and the desk answered "my ceiling is $X" instead of the proof-of-funds answer."""
    text = "I did pass on your offer. Prior to responding my client requests proof of funds."
    p = rn.parse_reply(text)
    assert "REJECT" not in p.intents and "POF_REQUEST" in p.intents
    for t in ("I passed it along to the seller.", "I'll pass it on to my client and get back to you",
              "I passed your offer along", "We have already passed on your offer, the seller is reviewing it"):
        assert "REJECT" not in rn.parse_reply(t).intents, t
    for t in ("We'll pass.", "The seller will pass on this one", "I'll pass, thanks", "Pass. Too low."):
        assert "REJECT" in rn.parse_reply(t).intents, t
    a = rn.analyze(db, listed(db), text)
    assert "ceiling" not in a.reply_text.lower() and "comes with the signed contract" in a.reply_text


def test_accepted_the_offer_next_to_under_contract_is_another_buyers_offer():
    """2026-11-13, 86-88 N Demo St: "THEY ACCEPTED $481,600: LOCK UP NOW" was another buyer's accepted offer."""
    p = rn.parse_reply("The seller accepted the offer of $481,600 and we are under contract.")
    assert "ACCEPT" not in p.intents and "UNDER_CONTRACT" in p.intents
    assert "ACCEPT" in rn.parse_reply("Seller accepted your offer! We're under contract once you sign.").intents
    assert "ACCEPT" in rn.parse_reply("Seller accepted your offer!").intents


def test_tenant_occupied_answers_give_two_options(db, operator):
    """2026-11-14 (14 Example Ave): a tenant-occupied house gets both structures in writing, vacant at our number or the
    lease assumed for less; the body stays three sentences and the lint stays clean."""
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller would take 285k. It is tenant occupied, lease through June.",
                   now=datetime(2026, 10, 20, 9, 0))
    assert rn.tenant_in_place_price(285000) == 267000            # 6% (17,100) beats the $15K minimum
    assert rn.tenant_in_place_price(200000) == 185000            # the $15K minimum
    assert "Two options: $285,000 with the property delivered vacant at closing, or $267,000" in a.reply_text
    assert a.style == []
    plain = rn.analyze(db, listed(db), "Seller would take 285k if you can close fast.", now=datetime(2026, 10, 20, 9, 0))
    assert "Two options" not in plain.reply_text


@pytest.mark.parametrize("text", [
    "no, this will not work, thank you.",
    "He Feel it is not offer he is looking. Thanks",
    "I don't believe this would be a suitable property for a flipper as the seller is not looking for a sale to a flipper.",
    "He would not go much below that.",
])
def test_the_noes_the_audit_found(text):
    """2026-11-14 forensic audit: these four replies were noes, but read as plain replies (left as 'dropped')."""
    assert "REJECT" in rn.parse_reply(text).intents


def test_accepted_with_nothing_of_ours_in_writing_is_never_our_number(db, operator):
    """2026-11-15, 75 Example Hwy: "We're actually in a Rental Lease or the people are gonna be buying them ... it's already
    been discussed and accepted" was the agent's deal with a tenant-buyer, not an acceptance of an offer we never sent;
    the desk had headlined "THEY ACCEPTED $370,000: LOCK UP NOW" from the opening offer."""
    text = ("We're actually in a Rental Lease or the people are gonna be buying them and it's the weekend so I haven't "
            "changed anything so I get the actual papers tomorrow but it's already been discussed and accepted")
    p = rn.parse_reply(text)
    assert "UNDER_CONTRACT" in p.intents and "ACCEPT" not in p.intents
    lead = listed(db)
    assert lead.offer_amount is None
    a = rn.analyze(db, lead, "Great news, the seller accepted.")
    assert not a.headline.startswith("THEY ACCEPTED") and "let's get it signed" not in a.reply_text
    lead.offer_amount = 245300
    ok = rn.analyze(db, lead, "Great news, the seller accepted.")
    assert ok.headline.startswith("THEY ACCEPTED $245,300")


def test_being_sold_for_this_price_is_the_listing_not_a_sale():
    """2026-11-16, 37 Example Pkwy: "still available ... it's being sold for this price currently" had read as SOLD."""
    text = ("The house is still available\nThe seller has started the process - its being sold for this price currently "
            "when he finishes the subdivision if he doesn't decide to build he will be selling the lots and house will "
            "be torn down and price will reflect the cost for subdivision along with demo.")
    intents = rn.parse_reply(text).intents
    assert "AVAILABLE" in intents and "UNDER_CONTRACT" not in intents
    assert "UNDER_CONTRACT" in rn.parse_reply("Sorry, it sold last week.").intents
    assert "UNDER_CONTRACT" not in rn.parse_reply("It will be sold as is, still available.").intents


def test_an_offer_the_seller_turned_down_is_not_their_number():
    """2026-11-16, 81 Mock Ln: "She has had two offers under $640,000 that she did not accept" had read as a $640K counter."""
    text = ("It is really difficult to say what she is willing to accept. If you would share with me your best offer, I "
            "can write it up and present on your behalf. She has had two offers iunder $640,000 that she did not accept.")
    p = rn.parse_reply(text)
    assert p.counter_amount is None and "COUNTER" not in p.intents
    assert rn.parse_reply("Seller countered at $640,000.").counter_amount == 640000
    assert rn.parse_reply("We got an offer of $500,000 that was rejected; she wants $560,000.").counter_amount == 560000


def test_get_the_property_sold_is_a_goal_not_a_sale():
    """2026-11-16, 41 Example Pkwy S: "we have had offers, just not enough to get the property sold" was congratulated as
    under contract."""
    text = ("Regarding price, we have had offers, just not enough to get the property sold. There isnt a time press. "
            "By chance are you a Realtor?")
    assert "UNDER_CONTRACT" not in rn.parse_reply(text).intents
    assert "UNDER_CONTRACT" in rn.parse_reply("The house sold last week, sorry.").intents
    assert "UNDER_CONTRACT" in rn.parse_reply("We tried to get it sold for months; it finally sold Friday.").intents


def test_not_officially_under_contract_is_still_available():
    """2026-11-16, 33 Fixture Ln: "The home is not officially under contract yet ... still technically available" was
    congratulated as a contract."""
    text = ("The home is not officially under contract yet. We are currently reviewing offers and negotiating terms, so "
            "it is still technically available.")
    p = rn.parse_reply(text)
    assert "UNDER_CONTRACT" not in p.intents and "AVAILABLE" in p.intents
    assert "UNDER_CONTRACT" in rn.parse_reply("We are officially under contract as of today.").intents
