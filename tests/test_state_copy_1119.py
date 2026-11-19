"""State-aware seller copy (2026-11-19, audit M-P1-6 / M-P1-7 / M-P1-9 / M-P1-3 and the operator ceiling).

* FL / TX / GA / OH / IN / PA / NY agents never read NJ attorney-review wording in the negotiator's answers;
* a state's mandatory disclosure sentence survives `human_copy.seller_guard`, and collapsing a price range never moves it up;
* a live re-value keeps the operator's ARV / rehab and the AI ARV cap;
* `operator_max_offer` is a hard ceiling on every price the negotiator drafts.

All numbers are invented test numbers."""
from __future__ import annotations

from datetime import datetime

import pytest

from core import states as cs
from db.models import Valuation
from engine import deal_locks as dl
from engine import human_copy as hc
from engine import reply_negotiator as rn
from engine import state_rules as sr
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

NOW = datetime(2026, 11, 19, 12, 0)
PLACE = {"municipality": "X", "mun_code": None, "property_class": None, "assessed_total": None}
HOUSES = {
    "FL": {**PLACE, "county": "Hillsborough", "city": "Tampa", "zip_code": "33602", "state_code": "FL"},
    "TX": {**PLACE, "county": "Harris", "city": "Houston", "zip_code": "77002", "state_code": "TX"},
    "GA": {**PLACE, "county": "Fulton", "city": "Atlanta", "zip_code": "30301", "state_code": "GA"},
    "OH": {**PLACE, "county": "Franklin", "city": "Columbus", "zip_code": "43215", "state_code": "OH"},
    "IN": {**PLACE, "county": "Marion", "city": "Indianapolis", "zip_code": "46204", "state_code": "IN"},
    "PA": {**PLACE, "county": "Lehigh", "city": "Allentown", "zip_code": "18101", "state_code": "PA"},
    "NY": {**PLACE, "county": "Westchester", "city": "Mount Vernon", "zip_code": "10550", "state_code": "NY"},
}
NO_NJ = ("attorney-review rider", "attorney review", "N.J.", "NJDEP", "NJ rules", "NJ foreclosure", "start review")


def _reply(db, state, text, **kw):
    lead = listed(db, **HOUSES[state])
    lead.offer_amount = kw.pop("offer", lead.offer_amount)
    db.flush()
    return rn.analyze(db, lead, text, now=NOW)


# -- the helpers ------------------------------------------------------------------------------------------------------
def test_new_jersey_wording_is_unchanged():
    assert cs.contract_paper_words("NJ") == ("on your contract with a short attorney-review rider, so the seller's attorney "
                                              "can start review")
    assert cs.deposit_terms("NJ") == "paid after attorney review" and cs.deposit_terms(None) == "paid after attorney review"
    assert cs.named_before_words("NJ") == "before attorney review ends" == cs.named_before_words(None)
    assert cs.pof_confirm_words("NJ") == "the seller's attorney confirms it during attorney review"
    assert cs.fall_out_words("NJ") == "review or inspection" and cs.walk_after_words("NJ") == "once attorney review ends"
    assert cs.attorney_review_applies("NJ") and cs.attorney_review_applies("NY") and not cs.attorney_review_applies("PA")


@pytest.mark.parametrize("state", ["FL", "TX", "GA", "OH", "IN", "PA"])
def test_states_without_attorney_review_never_get_new_jersey_words(state):
    assert not cs.attorney_review_applies(state)
    words = " | ".join([cs.contract_paper_words(state), cs.contract_paper_action(state), cs.walk_after_words(state),
                        cs.coordinate_question(state), cs.fall_out_words(state), cs.fall_out_actions_words(state),
                        cs.pof_confirm_words(state), cs.named_before_words(state), cs.deposit_terms(state),
                        cs.ask_first_terms(state), cs.occupancy_rules_words(state)])
    assert "attorney review" not in words.replace("no attorney-review period", "")
    assert "rider" not in words.replace("no NJ attorney-review rider", "") and "NJ " not in words.replace("no NJ ", "")
    if state != "PA":
        p = sr.profile(state)
        assert f"{p.inspection_days}-day inspection period" in cs.contract_paper_words(state)


def test_the_florida_contract_words_name_the_far_bar_as_is_contract_and_its_seven_day_inspection():
    assert cs.contract_paper_words("FL") == "on the FAR/BAR As-Is contract with a 7-day inspection period"
    assert "refundable" in cs.deposit_terms("FL") and "7-day inspection period" in cs.deposit_terms("FL")
    assert "NJ foreclosure-rescue" not in cs.occupancy_rules_words("FL")
    assert cs.occupancy_rules_words("NJ") == "NJ foreclosure-rescue rules"
    assert cs.ask_first_terms("NJ") == "attorney review and an inspection period."
    assert "attorney review" not in cs.ask_first_terms("FL").replace("no attorney-review period", "")


def test_who_is_buying_lines_say_before_attorney_review_only_in_new_jersey():
    for fn in (hc.investor_disclosure, hc.conversational_disclosure):
        arg = "Acme LLC"
        assert "before attorney review ends" in fn(arg) and "before attorney review ends" in fn(arg, "NJ")
        for st in ("FL", "TX", "OH", "IN", "NY"):
            assert "attorney review" not in fn(arg, st) and "before the contract is signed" in fn(arg, st)


def test_the_deal_lock_disclosures_follow_the_house_state(db, operator):  # noqa: F811
    nj = listed(db)
    fl = listed(db, **HOUSES["FL"])
    for fn in (dl.disclosure, dl.short_disclosure):
        assert "attorney review ends" in fn(db, nj.id, "Acme LLC")
        assert "attorney review" not in fn(db, fl.id, "Acme LLC")
    assert hc.lead_state_of(db, fl.id) == "FL" and hc.lead_state_of(None, 1) is None


# -- the negotiator's answers, house by house ------------------------------------------------------------------------
@pytest.mark.parametrize("state", list(HOUSES))
def test_an_accepted_number_names_the_states_own_paper_not_new_jersey_review(db, operator, state):  # noqa: F811
    an = _reply(db, state, "Seller would take 285k.")
    assert an.verdict == "GREEN", an.headline
    text = an.reply_text
    for bad in NO_NJ:
        assert bad not in text, (state, bad)
    if state in ("FL", "TX", "GA", "OH", "IN"):
        assert f"{sr.profile(state).inspection_days}-day inspection period" in text
    for a in an.actions:
        assert "attorney-review rider" not in a and "once attorney review ends" not in a, a


def test_the_new_jersey_accept_text_is_exactly_what_it_was(db, operator):  # noqa: F811
    an = rn.analyze(db, listed(db), "Seller would take 285k.", now=NOW)
    assert ("I'll send the written offer at that number today, on your contract with a short attorney-review rider, so the "
            "seller's attorney can start review.") in an.reply_text
    lead = listed(db)
    lead.offer_amount = 285000
    db.flush()
    an = rn.analyze(db, lead, "Accepted! Send over the contract.", now=NOW)
    assert "on your contract with a short attorney-review rider so attorney review can start." in an.reply_text
    assert "Which attorney is the seller using, so ours can coordinate?" in an.reply_text


@pytest.mark.parametrize("state", ["FL", "TX", "GA", "OH", "IN", "PA"])
def test_they_accepted_asks_which_title_company_not_which_attorney(db, operator, state):  # noqa: F811
    lead = listed(db, **HOUSES[state])
    lead.offer_amount = 285000
    db.flush()
    an = rn.analyze(db, lead, "Accepted! Send over the contract.", now=NOW)
    assert an.verdict == "GREEN" and "Which attorney is the seller using" not in an.reply_text
    assert ("closing attorney" if state == "GA" else "title company") in an.reply_text
    for bad in NO_NJ:
        assert bad not in an.reply_text, (state, bad)


@pytest.mark.parametrize("state", ["FL", "TX", "GA", "OH", "IN", "PA"])
def test_under_contract_and_proof_of_funds_answers_use_the_states_inspection_period(db, operator, state):  # noqa: F811
    uc = _reply(db, state, "Sorry, we went under contract last week.")
    assert "falls out in the inspection period" in uc.reply_text and "review or inspection" not in uc.reply_text
    assert "attorney review" not in " ".join(uc.actions)
    pof = _reply(db, state, "Can you send proof of funds?")
    assert "seller's attorney confirms it during attorney review" not in pof.reply_text
    assert "the seller's side can confirm it during" in pof.reply_text


def test_proof_of_funds_on_a_written_offer_and_the_send_branch_are_state_aware(db, operator):  # noqa: F811
    on_table = _reply(db, "FL", "Please send proof of funds.", offer=285000)
    assert "attorney review" not in on_table.reply_text and "285,000" in on_table.reply_text
    nj = rn.analyze(db, listed(db), "Please send proof of funds.", now=NOW)
    assert "attorney review" in nj.reply_text                            # NJ unchanged


@pytest.mark.parametrize("state", ["FL", "TX", "GA", "OH", "IN", "PA"])
def test_the_deposit_answer_has_no_attorney_review_outside_new_jersey(db, operator, state):  # noqa: F811
    an = _reply(db, state, "Who is the buyer and what is the deposit?")
    assert "the deposit is $" in an.reply_text and "attorney review" not in an.reply_text
    assert "refundable" in an.reply_text or "inspection" in an.reply_text
    nj = rn.analyze(db, listed(db), "Who is the buyer and what is the deposit?", now=NOW)
    assert "paid after attorney review" in nj.reply_text and "named before attorney review ends" in nj.reply_text


def test_pennsylvania_deposit_names_a_joint_venture_entity_not_a_designee(db, operator):  # noqa: F811
    an = _reply(db, "PA", "Who is the buyer and what is the deposit?")
    assert "joint-venture entity I'm a member of" in an.reply_text and "designated purchasing entity" not in an.reply_text


def test_risk_lines_outside_new_jersey_name_the_parties_where_no_attorney_step_exists():
    for st in ("FL", "TX", "PA"):
        lines = " ".join(rn._risk_lines({"OIL_TANK", "CO"}, st))
        assert "attorneys" not in lines and "the buyer and seller agree" in lines
    assert "the attorneys agree an escrow holdback" in " ".join(rn._risk_lines({"OIL_TANK"}, "NY"))


# -- seller_guard: mandatory disclosures and ranges -------------------------------------------------------------------
def test_the_texas_equitable_interest_line_survives_the_seller_guard_while_other_assign_words_do_not():
    from engine.state_rules import TX_EQUITABLE_LINE
    text = (f"I may assign the contract to another investor. {TX_EQUITABLE_LINE} The assignment rider is short.")
    out = hc.seller_guard(text)
    assert TX_EQUITABLE_LINE in out and "intends to assign this contract or resell that interest" in out
    assert "assignment rider" not in out and "I may assign the contract" not in out
    line = cs.contract_terms_line("TX")
    assert hc.seller_guard(line) == line                                    # the whole terms sentence, disclosure included
    assert hc.seller_guard("\n".join(cs.follow_terms("TX"))) == "\n".join(cs.follow_terms("TX"))


@pytest.mark.parametrize("state", ["TX", "OH", "IN"])
def test_every_mandatory_state_disclosure_is_left_exactly_as_written(state):
    line = sr.disclosure_line(state)
    assert line and line in hc.mandatory_disclosures()
    assert hc.seller_guard(f"My offer is firm. {line} Thanks.") == f"My offer is firm. {line} Thanks."


@pytest.mark.parametrize("text, expect", [
    ("My number is $465,000-$475,000.", "around $465,000"),
    ("Somewhere $495,700 to $500,700 works.", "around $495,000"),
    ("Anywhere $497,000-$499,000.", "around $497,000"),               # the old $5K-rounded midpoint was $500,000, above the top
    ("It is $410,000 - $412,000 cash.", "around $410,000"),
])
def test_collapsing_a_range_never_moves_the_price_above_its_low_end(text, expect):
    out = hc.single_figure(text)
    assert expect in out
    import re
    from engine.human_copy import _amount
    lo = _amount(re.search(r"\$\s?[\d,]+", text).group(0).replace("$", "").strip())
    n = _amount(re.search(r"around \$([\d,]+)", out).group(1))
    assert n <= lo
    assert hc.seller_guard(text).count("around") == 1


# -- operator_max_offer is a hard ceiling ---------------------------------------------------------------------------
def test_deal_numbers_never_exceed_the_operators_ceiling(db, operator):  # noqa: F811
    lead = listed(db)
    base = rn.deal_numbers(lead)
    assert base["mao_walkaway"] > 250000 and base["operator_max_offer"] is None
    lead.property.raw_json = {**(lead.property.raw_json or {}), "operator_max_offer": 250000}
    db.flush()
    capped = rn.deal_numbers(lead)
    assert capped["operator_max_offer"] == 250000
    assert capped["mao_walkaway"] <= 250000 and capped["opening_offer"] <= 250000 and capped["mao_target"] <= 250000
    assert rn.operator_ceiling(lead) == 250000 and rn.operator_ceiling(None) is None


def test_a_counter_above_the_ceiling_is_never_accepted_even_if_the_pricing_layer_returns_a_higher_walk_away(
        db, operator, monkeypatch):  # noqa: F811
    lead = listed(db)
    lead.property.raw_json = {**(lead.property.raw_json or {}), "operator_max_offer": 250000}
    db.flush()
    real = rn.deal_numbers
    monkeypatch.setattr(rn, "deal_numbers", lambda ld: {**real(ld), "mao_walkaway": 292000.0, "operator_max_offer": None})
    an = rn.analyze(db, lead, "Seller would take 255k.", now=NOW)
    assert an.verdict == "YELLOW", an.headline                           # 255k is above the 250k ceiling: best and final only
    assert an.numbers["adjusted_walkaway"] <= 250000
    assert "$250,000" in an.reply_text and "$292" not in an.reply_text and "works." not in an.reply_text
    assert "$255,000 works" not in an.reply_text
    # under the ceiling it is still an accept
    ok = rn.analyze(db, lead, "Seller would take 245k.", now=NOW)
    assert ok.verdict == "GREEN"


def test_a_hold_answer_states_the_ceiling_not_the_uncapped_walk_away(db, operator, monkeypatch):  # noqa: F811
    lead = listed(db)
    lead.property.raw_json = {**(lead.property.raw_json or {}), "operator_max_offer": 250000}
    lead.offer_amount = 200000
    db.flush()
    real = rn.deal_numbers
    monkeypatch.setattr(rn, "deal_numbers", lambda ld: {**real(ld), "mao_walkaway": 292000.0, "operator_max_offer": None})
    an = rn.analyze(db, lead, "We have multiple offers, highest and best by Friday.", now=NOW)
    assert "$292" not in an.reply_text and an.numbers["adjusted_walkaway"] <= 250000


# -- M-P1-9: a live re-value keeps the operator's numbers and the AI ARV cap ------------------------------------------------
class FakeUnderwriter:
    """Underwriter.underwrite with the comps pull replaced by a fixed result (no network)."""

    def __new__(cls, arv: float = 520000.0):
        from core.config import settings
        from engine.comps import ValueResult
        from engine.underwriter import Underwriter

        class _U(Underwriter):
            def __init__(self):
                self.cfg, self._equalized = dict(settings().deal), None

            def value(self, prop):
                return ValueResult(arv, 0.8 * arv, "test", notes=["fixed"]), 1500, True

            def equalized_value(self, prop):
                return None
        return _U()


def _fresh_house(db, **raw):
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, verdict=None, stale_listing=True, list_price=500000)
    lead.property.raw_json = {**(lead.property.raw_json or {}), **raw}
    db.flush()
    return lead.property


def test_a_live_revalue_puts_the_operators_arv_and_rehab_back_on_the_new_valuation(db):
    prop = _fresh_house(db, operator_arv=410000, operator_rehab=33000)
    val = FakeUnderwriter().underwrite(db, prop)
    a = val.assumptions_json
    assert a["arv_from_operator"] == 410000 and a["rehab_from_operator"] == 33000 and val.est_repair_cost == 33000
    assert val.is_current and prop.current_valuation.id == val.id
    assert val.arv_estimate <= 410000 < 520000                     # not the comps' 520K


def test_a_live_revalue_keeps_the_ai_arv_cap_and_never_prices_above_it(db):
    prop = _fresh_house(db)
    db.add(Valuation(property=prop, arv_estimate=500000, as_is_value=400000, est_repair_cost=50000, is_current=True,
                     assumptions_json={"arv_before_tax_drag": 500000, "ai_arv_cap": 380000}))
    db.flush()
    val = FakeUnderwriter().underwrite(db, prop)
    a = val.assumptions_json
    assert a["ai_arv_cap"] == 380000 and a["ai_arv_capped_from"] > 380000 and val.arv_estimate <= 380000


def test_a_live_revalue_without_operator_numbers_or_a_cap_is_untouched(db):
    prop = _fresh_house(db)
    val = FakeUnderwriter().underwrite(db, prop)
    a = val.assumptions_json
    assert "arv_from_operator" not in a and "ai_arv_cap" not in a and "repriced_from" not in a
