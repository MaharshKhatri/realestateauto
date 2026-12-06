"""engine/ai_negotiator.py: the single-call LLM negotiator built to the operator's spec: the pricing ladder, the facts, validators V1-V14, routing by llm_mode, escalation packets,
send-time rechecks, modes and the CLI. No network: a scripted fake Anthropic transport and the fake Gmail from test_auto_negotiator. Every name, address, street and figure is invented."""
from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_auto_negotiator import ET, MON_10, FakeIO, hub, inb, seed        # noqa: F401  (the `hub` fixture is re-exported on purpose)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import replay_golden as rg                                                  # noqa: E402

from engine import anthropic_client as ac                                  # noqa: E402
from engine import negotiator_spec as spec                                 # noqa: E402

KEY = "sk-ant-api03-TESTKEY-0000000000000000"
STREET = "14 Example St"
UTC = timezone.utc
D = rg.make_decision
GOOD = "Hi Pat,\n\nThanks for getting back to me. Is it vacant or occupied, and what would the seller need to net?"
ITEM = {"id": "X1", "to": "agent@brokerage.example.com", "street": STREET, "state": "MI", "zip": "48200", "city": "Exampleville", "ask": 100000, "arv": 200000, "rehab_all_in": 40000,
        "arv_verified": True, "comps": rg.COMPS, "negotiable": {"beds": 3, "baths": 1.0, "sqft": 1100, "year_built": 1925, "dom": 90}}
# buyer max = floor_1000(0.70 x 200,000 - 40,000) = 100,000 ; opening = min(85,000 ; 90,000) = 85,000 ; ceiling = min(92,000 ; ask 100,000) = 92,000


def resp(payload, *, stop="end_turn", model=ac.SONNET, usage=None):
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": stop,
            "content": [{"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload)}],
            "usage": usage or {"input_tokens": 1500, "output_tokens": 220, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
    return 200, {"request-id": "req"}, json.dumps(body).encode()


@pytest.fixture()
def ai(hub, monkeypatch, tmp_path):                                              # noqa: F811
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("AI_MEMORY_PATH", str(tmp_path / "memory.md"))
    monkeypatch.setenv("READY_TO_SIGN_DIR", str(tmp_path / "rts"))               # a test never writes packets into the real data folder
    from engine import ai_negotiator
    monkeypatch.setattr(ai_negotiator, "TRANSPORT", None)
    monkeypatch.setattr(ai_negotiator, "STRICT_DIGITS", False)
    monkeypatch.setattr(ai_negotiator, "EXPOSE_NUMBERS_TO_MODEL", False)
    monkeypatch.setattr(hub.na.hc, "operator", lambda: {"name": "Maharsh", "first": "Maharsh", "company": "Maharsh Khatri", "phone": "732-555-0100", "email": "operator@example.com",
                                                        "postal": "25 Test Way, Edison, NJ 08817"})
    hub.an.set_mode("full_autonomous")
    hub.an.set_llm_mode("price_free_live")
    return type("AI", (), {"mod": ai_negotiator, "hub": hub, "tmp": tmp_path, "set": staticmethod(lambda api: setattr(ai_negotiator, "TRANSPORT", api))})


def setup(ai_, text="Yes it is still available. Make me an offer.", script=None, *, state="MI", street=STREET, mailbox="pool3", track="deal", folder="inbox", uid=1, item=None, **seed_kw):
    seed(ai_.hub, state=state, street=street, account=mailbox, track=track, **seed_kw)
    api = rg.Scripted(script or (lambda f, q: D("ASK_FACTS", GOOD)))
    ai_.set(api)
    io = FakeIO(ai_.hub, {(mailbox, folder): [inb(ai_.hub, text, mailbox=mailbox, folder=folder, uid=uid, subject=f"Re: {street}")]})
    io.item = {**ITEM, "state": state, "street": street, **(item or {})}
    return api, io


def run(ai_, io, *, queue=None, partners=None, now=MON_10, rng=None):
    na = ai_.hub.na
    return ai_.hub.an.run_once(now, io=io, st_main=na.load_state(), queue=queue if queue is not None else [io.item], partners=partners or [], rng=rng or random.Random(3))


def pending(ai_):
    return ai_.hub.an.load_state().get("ai_pending", {})


def events(ai_):
    return ai_.hub.an.load_state().get("ai_events", [])


def failed_codes(ai_):
    return [g["code"] for g in llm_log(ai_)[-1]["gates"] if not g["ok"]]


def llm_log(ai_):
    p = ai_.mod.log_path()
    return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


def ctx_for(ai_, io=None, text="Yes available.", *, item=None, state="MI", track="seller_agent", st=None, now=MON_10, sender_name="Pat Agent"):
    """A Ctx for the validator pipeline without running the whole engine."""
    seed(ai_.hub, state=state, street=STREET)
    st_main = ai_.hub.na.load_state()
    idx = ai_.hub.an.build_index(st_main, [], [])
    m = inb(ai_.hub, text, name=sender_name, subject=f"Re: {STREET}")
    rec = idx.relate(m)
    io = io or FakeIO(ai_.hub, {})
    it = {**ITEM, "state": state, **(item or {})}
    return ai_.mod.Ctx(inb=m, rec=rec, item=it, key=ai_.hub.an.thread_key(rec, m), track=track, state=state, street=STREET, core=ai_.hub.an.core_text(text), st=st if st is not None else {},
                       st_main=st_main, now=now, io=io)


# ---------------------------------------------------------------------------------------------------------------------------------
# the spec, copied exactly
# ---------------------------------------------------------------------------------------------------------------------------------
def test_the_static_text_matches_the_operators_spec_when_the_spec_is_present():
    path = ROOT / "data" / "overnight_drops" / "negotiator_llm_spec_v1.md"
    if not path.exists():
        pytest.skip("the spec file is git-ignored and not on this machine")
    text = path.read_text()
    prompt = text.split("## 3. System prompt", 1)[1].split("## 4. User message", 1)[0].split("\n", 1)[1].strip("\n")
    assert spec.SPEC_SYSTEM_PROMPT == prompt and spec.SYSTEM_PROMPT.startswith(prompt)
    schema = json.loads(text.split("## 5. DECISION_SCHEMA", 1)[1].split("```json\n", 1)[1].split("```", 1)[0])
    assert spec.DECISION_SCHEMA == schema
    for line in spec.COPY_LINES.values():
        assert line in text


def test_the_prompt_addendum_is_appended_after_the_verbatim_spec_text_and_states_the_rules_the_code_checks(ai):
    sp = spec.SYSTEM_PROMPT
    assert sp == spec.SPEC_SYSTEM_PROMPT + "\n\n" + spec.PROMPT_ADDENDUM and sp.endswith("do not guess.") and spec.PROMPT_ADDENDUM.startswith("LENGTH AND FORM")
    add = spec.PROMPT_ADDENDUM
    for needle in ('"Hi <first name>," alone on the first line', "at most 4 sentences and 150 words", "reach out", "price-free: use no placeholder that stands for money", "OFFER_BACKUP", "KILL_AND_PIVOT",
                   "copy.unrepresented_line word for word", "choose ESCALATE_REVIEW"):
        assert needle in add, needle
    from engine import human_copy as hc
    assert "reach out" in hc.FORBIDDEN                                                                    # the phrase the addendum names is one the linter refuses
    assert ai.mod.ACTION_PLACEHOLDERS["BUYER_REPLY"] == set() and "{OPENING}" not in ai.mod.ACTION_PLACEHOLDERS["OFFER_BACKUP"]


def test_the_schema_has_the_defs_and_every_action_and_placeholder_the_code_knows(ai):
    assert "$defs" in spec.DECISION_SCHEMA and "intent" in spec.DECISION_SCHEMA["$defs"]
    assert set(ai.mod.ALL_ACTIONS) == {"SEND_PRICE_FREE_REPLY", "ASK_FACTS", "ASK_SELLER_NET", "SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER", "ACCEPT_AND_ESCALATE", "OFFER_BACKUP",
                                       "KILL_AND_PIVOT", "ESCALATE_CALL_REQUIRED", "ESCALATE_THIN_DEAL", "ESCALATE_REVIEW", "BUYER_REPLY", "WAIT_NO_REPLY", "STOP_NO_REPLY"}
    assert set(ai.mod.PLACEHOLDERS) == {"{OPENING}", "{CEILING}", "{RESTATE_LAST}", "{THEIR_NUMBER}", "{ARV_LOW}", "{ARV_HIGH}", "{REHAB}", "{COMP_1}", "{COMP_2}", "{COMP_3}", "{CLOSE_DAYS}"}


# ---------------------------------------------------------------------------------------------------------------------------------
# the pricing ladder
# ---------------------------------------------------------------------------------------------------------------------------------
def rec(**over):
    return {"arv": 200000, "arv_verified": True, "comps": rg.COMPS, "rehab_all_in": 40000, "ask": 100000, "state": "MI", **over}


def test_the_ladder_formulas_buyer_max_opening_and_ceiling(ai):
    lad = ai.mod.price_ladder(rec())
    assert (lad.buyer_max, lad.opening, lad.ceiling) == (100000, 85000, 92000) and lad.numbers_allowed and not lad.lowball_guard and not lad.dead
    lad = ai.mod.price_ladder(rec(arv=201234, rehab_all_in=41234))                      # 0.70 x 201,234 - 41,234 = 99,629.8 -> 99,000 ; opening floor_500(84,000) ; ceiling floor_500(91,000)
    assert lad.buyer_max == 99000 and lad.opening == 84000 and lad.ceiling == 91000


def test_the_opening_rounds_down_to_500_not_1000(ai):
    lad = ai.mod.price_ladder(rec(ask=95000, arv=400000, rehab_all_in=40000))          # buyer max 240,000: the 90%-of-ask cap (85,500) binds
    assert lad.opening == 85500 and lad.ceiling == 95000
    assert ai.mod.price_ladder(rec(ask=95001, arv=400000, rehab_all_in=40000)).opening == 85500


def test_a_cash_buyer_max_can_only_lower_the_buyer_max(ai):
    assert ai.mod.price_ladder(rec(cash_buyer_max=80000)).buyer_max == 80000
    assert ai.mod.price_ladder(rec(cash_buyer_max=500000)).buyer_max == 100000
    assert ai.mod.price_ladder(rec(cash_buyer_max=0)).buyer_max == 100000                 # unset


def test_the_opening_is_capped_at_90_percent_of_the_ask_and_nothing_exceeds_the_ask(ai):
    lad = ai.mod.price_ladder(rec(ask=80000))
    assert lad.opening == 72000 and lad.ceiling == 80000
    lad = ai.mod.price_ladder(rec(ask=90000))
    assert lad.ceiling == 90000 and lad.opening == 81000
    lad = ai.mod.price_ladder(rec(ask=60000))
    assert lad.ceiling == 60000 and lad.opening == 54000


def test_the_operator_ceiling_lowers_the_ceiling_and_the_opening_never_exceeds_it(ai):
    lad = ai.mod.price_ladder(rec(operator_ceiling=70000))
    assert lad.ceiling == 70000 and lad.opening == 70000 and lad.buyer_max == 100000
    lad = ai.mod.price_ladder(rec(operator_ceiling=90000))
    assert lad.ceiling == 90000 and lad.opening == 85000


def test_the_lowball_guard_is_below_50_percent_of_the_ask_and_equal_is_not_below(ai):
    assert ai.mod.price_ladder(rec(ask=120000, arv=150000, rehab_all_in=40000)).lowball_guard            # buyer max 65,000 -> opening 50,000 < 60,000
    lad = ai.mod.price_ladder(rec(ask=170000, arv=200000, rehab_all_in=40000))                          # opening 85,000 == 50% of 170,000
    assert lad.opening == 85000 and not lad.lowball_guard
    assert ai.mod.price_ladder(rec(ask=170002, arv=200000, rehab_all_in=40000)).lowball_guard


@pytest.mark.parametrize("over", [{"arv_verified": False}, {"arv_verified": None}, {"comps": rg.COMPS[:2]}, {"comps": []}, {"rehab_all_in": None}, {"rehab_all_in": "n/a"}, {"ask": 0}, {"arv": 0}])
def test_numbers_exist_only_with_a_verified_arv_three_comps_a_rehab_and_an_ask(ai, over):
    lad = ai.mod.price_ladder(rec(**over))
    assert not lad.numbers_allowed and lad.why and lad.opening == 0 and lad.ceiling == 0


def test_the_underwriters_rehab_field_name_is_read_too(ai):
    inputs = ai.mod.ladder_inputs({"arv": 200000, "rehab": 40000, "ask": 100000, "arv_verified": True, "comps": rg.COMPS}, "MI")
    assert ai.mod.price_ladder(inputs).buyer_max == 100000
    assert ai.mod.ladder_inputs({"rehab_all_in": 10, "rehab": 99}, "MI")["rehab_all_in"] == 10 and ai.mod.ladder_inputs({"rehab_all_in": 0, "rehab": 99}, "MI")["rehab_all_in"] == 0


def test_the_operators_own_flag_replaces_the_three_comps_but_not_the_verified_arv(ai):
    assert ai.mod.price_ladder(rec(comps=[], operator_verified=True)).numbers_allowed
    assert not ai.mod.price_ladder(rec(comps=[], operator_verified=True, arv_verified=False)).numbers_allowed
    assert not ai.mod.price_ladder(rec(comps=rg.COMPS, arv_verified="yes")).numbers_allowed          # only the boolean true counts


def test_a_dead_ladder_when_the_buyer_max_or_ceiling_is_unusable(ai):
    assert ai.mod.price_ladder(rec(arv=60000, rehab_all_in=45000)).dead
    assert ai.mod.price_ladder(rec(operator_ceiling=4000)).dead


def test_seller_net_is_grossed_up_by_the_states_cost_share(ai):
    pe = ai.mod.price_equivalent
    assert pe(181000, "seller_net", "TX") == 193583 and pe(100000, "seller_net", "ZZ") == round(100000 / 0.93)
    assert pe(100000, "seller_net", "MI") == round(100000 / (1 - 0.0786)) and pe(100000, "seller_net", "mi") == pe(100000, "seller_net", "MI")
    assert pe(181000, "seller_floor_or_counter", "TX") == 181000                          # a price is already a price
    assert ai.mod.SELLER_COST_PCT == {"default": 0.07, "TX": 0.065, "IN": 0.065, "OH": 0.069, "MI": 0.0786, "WI": 0.068, "TN": 0.0687}


@pytest.mark.parametrize("number,gap", [(70000, "le_ceiling"), (92000, "le_ceiling"), (92001, "between"), (100000, "between"), (100001, "over_buyer_max"), (250000, "over_buyer_max")])
def test_gap_classes_at_the_boundaries(ai, number, gap):
    assert ai.mod.price_ladder(rec(), number, "seller_floor_or_counter").gap == gap


def test_a_net_that_grosses_up_over_the_ceiling_changes_class(ai):
    assert ai.mod.price_ladder(rec(), 85000, "seller_floor_or_counter").gap == "le_ceiling"
    assert ai.mod.price_ladder(rec(), 85000, "seller_net").gap == "between"               # 85,000 / (1 - 0.0786) = 92,262


def test_ladder_invariants_hold_over_random_inputs(ai):
    rnd = random.Random(5)
    for _ in range(500):
        r = rec(arv=rnd.randrange(60_000, 900_000, 1000), rehab_all_in=rnd.randrange(0, 200_000, 500), ask=rnd.randrange(40_000, 900_000, 500),
                cash_buyer_max=rnd.choice([None, rnd.randrange(30_000, 600_000, 1000)]), operator_ceiling=rnd.choice([None, rnd.randrange(20_000, 500_000, 1000)]))
        lad = ai.mod.price_ladder(r)
        if lad.dead:
            continue
        assert lad.opening <= lad.ceiling <= r["ask"] and lad.opening <= 0.9 * r["ask"] and lad.opening % 500 == 0 and lad.ceiling % 500 == 0 and lad.buyer_max % 1000 == 0
        assert lad.ceiling <= lad.buyer_max - 8000 + 500 and lad.buyer_max <= 0.7 * r["arv"] - r["rehab_all_in"] + 1e-6
        if r["operator_ceiling"]:
            assert lad.ceiling <= r["operator_ceiling"]


def test_floor_to_is_exact_on_the_boundary(ai):
    assert ai.mod.floor_to(85000, 500) == 85000 and ai.mod.floor_to(84999.99, 500) == 84500 and ai.mod.floor_to(99999, 1000) == 99000 and ai.mod.floor_to(0.7 * 200000 - 40000, 1000) == 100000


def test_the_numbers_in_a_message_are_read_the_way_the_spec_says(ai):
    m = ai.mod.money_candidates
    assert m("the seller needs $181K net") == {181000} and m("we need 181,000") == {181000} and m("about 1.2 million") == {1200000} and m("firm at 190") == {190000}
    assert m("469.9 and not a penny less") == {469900} and m("$85000 cash") == {85000}
    assert m("call 313-555-0142, built in 1925, 3 beds, 2 baths, 1,100 sq ft, license # 0897105, MI 48204") == set()
    assert m("the 4,000 sq ft house, listed since 2026, zip 48204-1234, MLS 2026123456, lic# 123456") == set()
    assert m("closing in 30 days with 10% down") == set()


# ---------------------------------------------------------------------------------------------------------------------------------
# validators V1-V14
# ---------------------------------------------------------------------------------------------------------------------------------
def facts_for(ai_, **kw):
    c = ctx_for(ai_, **kw)
    facts, lad, pre = ai_.mod.build_deal_facts(c)
    return c, facts, lad


def test_v1_schema(ai):
    ok = D("ASK_FACTS", GOOD)
    assert ai.mod.v1_schema(ok)[0]
    bad_enum = json.loads(json.dumps(ok))
    bad_enum["decision"]["action"] = "SEND_MONEY"
    missing = json.loads(json.dumps(ok))
    del missing["reply"]
    extra = json.loads(json.dumps(ok))
    extra["surprise"] = 1
    nested_extra = json.loads(json.dumps(ok))
    nested_extra["read"]["x"] = 1
    bad_type = json.loads(json.dumps(ok))
    bad_type["decision"]["confidence"] = "high"
    bad_intent = json.loads(json.dumps(ok))
    bad_intent["read"]["primary_intent"] = "VIBES"
    bad_num = json.loads(json.dumps(ok))
    bad_num["read"]["their_number"] = "ninety"
    for broken in (bad_enum, missing, extra, nested_extra, bad_type, bad_intent, bad_num, [], "x", None):
        assert not ai.mod.v1_schema(broken)[0]
    num = json.loads(json.dumps(ok))
    num["read"]["their_number"] = 85000
    assert ai.mod.v1_schema(num)[0]


def test_v2_action_and_tag(ai):
    c, facts, _ = facts_for(ai)
    assert ai.mod.v2_action(D("ASK_FACTS", GOOD), facts)[0]
    assert not ai.mod.v2_action(D("ASK_FACTS", GOOD, tag="REVIEW"), facts)[0]                           # tag does not match
    assert not ai.mod.v2_action(D("ESCALATE_REVIEW", "", tag="NONE"), facts)[0]
    assert ai.mod.v2_action(D("ESCALATE_REVIEW", ""), facts)[0] and ai.mod.v2_action(D("ESCALATE_CALL_REQUIRED", ""), facts)[0]
    assert not ai.mod.v2_action(D("ASK_FACTS", GOOD, send=False), facts)[0]                             # a reply action with send false
    assert not ai.mod.v2_action(D("ASK_FACTS", "", send=True), facts)[0]
    narrow = {**facts, "allowed_actions": ["WAIT_NO_REPLY"]}
    assert not ai.mod.v2_action(D("ASK_FACTS", GOOD), narrow)[0]
    assert ai.mod.v2_action(D("WAIT_NO_REPLY", "", send=False), narrow)[0]


@pytest.mark.parametrize("conf,action,ok", [(0.70, "ASK_FACTS", True), (0.69, "ASK_FACTS", False), (0.69, "WAIT_NO_REPLY", True), (0.1, "STOP_NO_REPLY", True), (1.0, "ASK_FACTS", True),
                                            (1.01, "ASK_FACTS", False), (-0.1, "ASK_FACTS", False), (0.5, "ESCALATE_REVIEW", True), (0.0, "ESCALATE_REVIEW", True), (0.5, "ESCALATE_CALL_REQUIRED", False), (0.5, "ACCEPT_AND_ESCALATE", False)])
def test_v3_confidence(ai, conf, action, ok):
    assert ai.mod.v3_confidence(D(action, GOOD if action == "ASK_FACTS" else "", confidence=conf))[0] is ok


@pytest.mark.parametrize("body", ["Hi Pat,\n\nMy number is $90,000.", "Hi Pat,\n\nAbout 90k works.", "Hi Pat,\n\nAbout 1.2m.", "Hi Pat,\n\nNinety thousand is my number.", "Hi Pat,\n\nA few grand off.",
                                  "Hi Pat,\n\nThe comp sold for 181 in September.", "Hi Pat,\n\nIt was built in 1925.", "Hi Pat,\n\nAbout 70% of the value.", "Hi Pat,\n\nSeventy percent of ARV.",
                                  "Hi Pat,\n\nA 1,000 deposit.", "Hi Pat,\n\nOne million for it.", "Hi Pat,\n\nTwo hundred fifty works."])
def test_v4_refuses_every_dollar_figure_in_every_form(ai, body):
    assert not ai.mod.v4_number_firewall(body, house_number_="14")[0], body


def test_v4_refuses_a_dollar_sign_even_with_a_small_number(ai):
    assert not ai.mod.v4_number_firewall("Hi Pat,\n\nMy offer is $65 per foot.", house_number_="14")[0]
    assert not ai.mod.v4_number_firewall("Hi Pat,\n\nMy offer is $ sixty-five.", house_number_="14")[0]


def test_v4_allows_placeholders_small_counts_and_the_house_number(ai):
    v4 = ai.mod.v4_number_firewall
    assert v4("Hi Pat,\n\nMy offer is {OPENING}, with {CLOSE_DAYS}, based on {COMP_1} and {COMP_2}.", house_number_="14")[0]
    assert v4("Hi Pat,\n\nA quick 5-minute video, and 10 business days to inspect.", house_number_="14")[0]
    assert v4("Hi Pat,\n\nThanks for 4357 W Philadelphia St.", house_number_="4357")[0]
    assert not v4("Hi Pat,\n\nThanks for 4357 and 4358.", house_number_="4357")[0]
    assert not v4("Hi Pat,\n\nA quick 5-minute video.", house_number_="14", strict=True)[0]            # the spec's literal reading
    assert v4("Hi Pat,\n\nThanks for 14 Example St.", house_number_="14", strict=True)[0]


def test_v4_strict_digits_is_a_module_toggle(ai, monkeypatch):
    monkeypatch.setattr(ai.mod, "STRICT_DIGITS", True)
    assert not ai.mod.v4_number_firewall("Hi Pat,\n\nA 5-minute video.")[0]


def test_v5_placeholders(ai):
    c, facts, _ = facts_for(ai)
    v5 = ai.mod.v5_placeholders
    assert v5(D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING} cash, as-is."), facts)[0]
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\nMy offer is {CEILING}."), facts)[0]                            # {CEILING} only with best and final
    assert not v5(D("SEND_BEST_AND_FINAL", "Hi Pat,\n\nBest and final is {OPENING}."), facts)[0]
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\nMy offer is cash."), facts)[0]                                 # SEND_OPENING without {OPENING}
    assert not v5(D("SEND_BEST_AND_FINAL", "Hi Pat,\n\nBest and final is firm."), facts)[0]
    assert not v5(D("ASK_FACTS", "Hi Pat,\n\nMy offer is {OPENING}."), facts)[0]                               # a number placeholder in a price-free action
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING} {BOGUS}."), facts)[0]
    assert not v5(D("RESTATE_LAST_NUMBER", "Hi Pat,\n\nMy {RESTATE_LAST} stands."), facts)[0]                  # nothing sent before
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} and {COMP_1}.", ), {**facts, "comps": []})[0]       # no comps on file
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} and {COMP_4}."), facts)[0]
    mismatch = D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}.")
    mismatch["reply"]["placeholders_used"] = []
    assert not v5(mismatch, facts)[0]
    assert not v5(D("KILL_AND_PIVOT", "Hi Pat,\n\nYour {THEIR_NUMBER} is too high."), facts, their_verified=False)[0]
    assert v5(D("KILL_AND_PIVOT", "Hi Pat,\n\nYour {THEIR_NUMBER} is too high."), {**facts, "pricing": {**facts["pricing"], "placeholders_available": [*facts["pricing"]["placeholders_available"], "{THEIR_NUMBER}"]}},
              their_verified=True)[0]
    unavailable = {**facts, "pricing": {**facts["pricing"], "placeholders_available": ["{CLOSE_DAYS}"]}}
    assert not v5(D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}."), unavailable)[0]
    sent = {**facts, "ladder": {**facts["ladder"], "numbers_sent": 1}}
    assert v5(D("RESTATE_LAST_NUMBER", "Hi Pat,\n\nMy {RESTATE_LAST} stands."), {**sent, "pricing": {**sent["pricing"], "placeholders_available": ["{RESTATE_LAST}", "{CLOSE_DAYS}"]}})[0]


def test_v5_each_rule_alone(ai):
    c, facts, _ = facts_for(ai)
    v5 = ai.mod.v5_placeholders
    everything = ["{CLOSE_DAYS}", "{OPENING}", "{CEILING}", "{ARV_LOW}", "{ARV_HIGH}", "{REHAB}", "{RESTATE_LAST}", "{THEIR_NUMBER}", "{COMP_1}", "{COMP_2}", "{COMP_3}", "{BOGUS}"]
    open_ = {**facts, "pricing": {**facts["pricing"], "placeholders_available": everything}}
    assert not v5(D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING} and {OPENING}."), open_)[0] and "only with SEND_OPENING" in v5(D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING} and {OPENING}."), open_)[2]
    assert "only with SEND_BEST_AND_FINAL" in v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} and {CEILING}."), open_)[2]
    assert "no number was sent before" in v5(D("RESTATE_LAST_NUMBER", "Hi Pat,\n\n{RESTATE_LAST}."), open_)[2]                     # nothing sent: only the explicit rule is left
    assert "not a known placeholder" in v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} {BOGUS}."), open_)[2]
    assert "not allowed with ASK_FACTS" in v5(D("ASK_FACTS", "Hi Pat,\n\n{ARV_LOW} to {ARV_HIGH}."), open_)[2]                     # only the per-action table forbids it
    assert "not allowed with SEND_OPENING" in v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} {RESTATE_LAST}."), {**open_, "ladder": {**open_["ladder"], "numbers_sent": 1}})[2]
    assert "only 0 comps are on file" in v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} {COMP_2}."), {**open_, "comps": []})[2]
    narrow = {**facts, "pricing": {**facts["pricing"], "placeholders_available": ["{CLOSE_DAYS}"]}}
    assert "not in placeholders_available" in v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING}."), narrow)[2]
    assert v5(D("SEND_OPENING", "Hi Pat,\n\n{OPENING} with {ARV_LOW}, {REHAB}, {COMP_1} and {CLOSE_DAYS}."), open_)[0]
    assert v5(D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING} with {COMP_3}."), open_)[0]


def test_v6_their_number_must_be_in_their_message_and_plausible(ai):
    v6 = ai.mod.v6_their_number
    d = D("ASK_FACTS", GOOD, their_number=181000, kind="seller_net", quote="needs $181K net")
    assert v6(d, "The seller needs $181K net.", 150000)[0]
    assert not v6(d, "The seller needs more than that.", 150000)[0]                                          # hallucinated number
    assert not v6(D("ASK_FACTS", GOOD, their_number=150000, kind="seller_net", quote="needs $181K net"), "The seller needs $181K net.", 150000)[0]
    assert not v6(D("ASK_FACTS", GOOD, their_number=181000, kind="seller_net", quote="not in the message"), "The seller needs $181K net.", 150000)[0]
    assert not v6(D("ASK_FACTS", GOOD, their_number=181000, kind="seller_net", quote=""), "The seller needs $181K net.", 150000)[0]
    assert not v6(D("ASK_FACTS", GOOD, their_number=181000, kind="none", quote="$181K"), "The seller needs $181K net.", 150000)[0]
    unclear = D("ESCALATE_REVIEW", "", their_number=181000, kind="unclear", quote="$181K")
    assert v6(unclear, "The seller needs $181K net.", 150000)[0]                                          # honest: price or net, cannot tell
    der, _ls = _derived(ai, unclear)
    assert der.their_number is None and der.their_price is None and der.ladder.gap == "none"           # and an unclear number can never drive a price
    assert v6(D("ASK_FACTS", GOOD, their_number=190000, kind="seller_floor_or_counter", quote="firm at 190"), "The seller is firm at 190.", 150000)[0]      # bare 190 = 190,000
    assert v6(D("ASK_FACTS", GOOD), "anything")[0]                                                           # no number claimed
    big = D("ASK_FACTS", GOOD, their_number=20000000, kind="seller_floor_or_counter", quote="20 Million")
    assert v6(big, "Over 20 Million in sales", None)[0] and not v6(big, "Over 20 Million in sales", 100000)[0]  # implausible next to the ask
    low = D("ASK_FACTS", GOOD, their_number=15000, kind="seller_floor_or_counter", quote="15,000")
    assert not v6(low, "HOA is 15,000 a year", 100000)[0]


def _derived(ai_, d, ls=None, **over):
    ls = ls or ai_.mod.thread_ladder({}, "k", {})
    return ai_.mod.rederive(d, ai_.mod.ladder_inputs({**ITEM, **over}, "MI"), ls), ls


def test_v7_opening_rules(ai):
    d = D("SEND_OPENING", "Hi Pat,\n\n{OPENING}.")
    der, ls = _derived(ai, d)
    assert ai.mod.v7_ladder(d, der, ls)[0]
    der_low, ls = _derived(ai, d, ask=120000, arv=150000)                                                  # lowball guard
    assert not ai.mod.v7_ladder(d, der_low, ls)[0]
    ls2 = {**ls, "opening_sent": True, "numbers_sent": [85000]}
    assert not ai.mod.v7_ladder(d, der, ls2)[0]                                                              # an opening was already sent
    d_unver = D("SEND_OPENING", "Hi Pat,\n\n{OPENING}.")
    der_un, ls = _derived(ai, d_unver, arv_verified=False)
    assert not ai.mod.v7_ladder(d_unver, der_un, ls)[0]


def test_v7_best_and_final_rules_two_numbers_never_lower_never_above_ceiling(ai):
    d = D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING}.", their_number=96000, kind="seller_floor_or_counter", quote="x")
    der, ls = _derived(ai, d)
    assert ai.mod.v7_ladder(d, der, ls)[0]
    base = ai.mod.thread_ladder({}, "k", {})
    assert not ai.mod.v7_ladder(d, der, {**base, "best_final_sent": True, "numbers_sent": [85000, 92000]})[0]          # already sent
    assert not ai.mod.v7_ladder(d, der, {**base, "numbers_sent": [85000, 88000]})[0]                                  # a third number
    assert not ai.mod.v7_ladder(d, der, {**base, "numbers_sent": [95000]})[0]                                         # lower than one already sent (92,000 < 95,000)
    der_cap, _ = _derived(ai, d, operator_ceiling=80000)
    assert ai.mod.v7_ladder(d, der_cap, {**base, "numbers_sent": [85000]})[1] == "V7" and not ai.mod.v7_ladder(d, der_cap, {**base, "numbers_sent": [85000]})[0]
    assert not ai.mod.v7_ladder(d, der_cap, base, rendered_numbers=[95000])[0]                                       # a rendered number above the ceiling
    assert not ai.mod.v7_ladder(d, der, base, rendered_numbers=[101000])[0]                                           # above the list price


def test_v7_best_and_final_once_each_rule_alone(ai):
    d = D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING}.", their_number=96000, kind="seller_floor_or_counter", quote="x")
    der, ls = _derived(ai, d)
    one = {**ls, "best_final_sent": True, "numbers_sent": [92000]}                                   # one number sent, flag set: only the once-only rule fires
    assert "already sent" in ai.mod.v7_ladder(d, der, one)[2]
    three = {**ls, "numbers_sent": [80000, 81000]}                                                   # two sent, no flag: only the two-number rule fires
    assert "more than 2 numbers" in ai.mod.v7_ladder(d, der, three)[2]
    lower = {**ls, "numbers_sent": [95000]}
    assert "lower than one already sent" in ai.mod.v7_ladder(d, der, lower)[2]


def test_v7_a_number_they_accepted_must_exist_for_any_action_and_only_their_counter_or_our_number_can_be_accepted_without_a_ladder(ai):
    ask_facts = D("ASK_FACTS", GOOD, kind="accepts_our_number")
    der, ls = _derived(ai, ask_facts)
    assert "accept" in ai.mod.v7_ladder(ask_facts, der, ls)[2]
    acc = D("ACCEPT_AND_ESCALATE", "", their_number=70000, kind="seller_floor_or_counter", quote="x")
    der2, ls2 = _derived(ai, acc, arv_verified=False)                                                # no verified ladder: a counter cannot be checked
    ok, code, detail = ai.mod.v7_ladder(acc, der2, ls2)
    assert not ok and "cannot verify" in detail
    der3, ls3 = _derived(ai, acc)
    assert ai.mod.v7_ladder(acc, der3, ls3)[0]


def test_a_list_price_an_other_buyers_offer_or_a_rent_is_never_their_number(ai):
    for kind in ("list_price_quoted", "other_buyer_offer", "rent_fee_or_other", "unclear", "none"):
        d = D("KILL_AND_PIVOT", "Hi Pat,\n\nThanks.", their_number=130000, kind=kind, quote="x", intent="AVAILABLE")
        der, ls = _derived(ai, d)
        assert der.their_number is None and der.ladder.gap == "none" and der.their_price is None, kind
        assert not ai.mod.v7_ladder(d, der, ls)[0]                                                    # so it can not justify a pivot either


def test_a_v7_acceptance_of_a_counter_priced_at_their_number_in_the_allowed_case_and_a_between_is_not_an_accept(ai):
    acc = D("ACCEPT_AND_ESCALATE", "", their_number=92001, kind="seller_floor_or_counter", quote="x")
    der, ls = _derived(ai, acc)
    assert der.ladder.gap == "between" and not ai.mod.v7_ladder(acc, der, ls)[0]


def test_v7_a_counter_over_the_buyer_max_gets_a_pivot_and_within_the_ceiling_an_accept_at_their_number(ai):
    over = D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING}.", their_number=130000, kind="seller_floor_or_counter", quote="x")
    der, ls = _derived(ai, over)
    assert not ai.mod.v7_ladder(over, der, ls)[0]
    within = D("SEND_BEST_AND_FINAL", "Hi Pat,\n\n{CEILING}.", their_number=70000, kind="seller_floor_or_counter", quote="x")
    der2, ls = _derived(ai, within)
    assert not ai.mod.v7_ladder(within, der2, ls)[0]                                                           # never raise toward the ceiling when they asked for less
    acc = D("ACCEPT_AND_ESCALATE", "", their_number=70000, kind="seller_floor_or_counter", quote="x")
    assert ai.mod.v7_ladder(acc, der2, ls)[0] and der2.their_price == 70000
    acc_bad = D("ACCEPT_AND_ESCALATE", "", their_number=96000, kind="seller_floor_or_counter", quote="x")
    der3, ls = _derived(ai, acc_bad)
    assert not ai.mod.v7_ladder(acc_bad, der3, ls)[0]                                                          # 96,000 is between: not an accept
    kill = D("KILL_AND_PIVOT", "Hi Pat,\n\nThanks.", their_number=130000, kind="seller_floor_or_counter", quote="x")
    assert ai.mod.v7_ladder(kill, der, ls)[0]
    assert not ai.mod.v7_ladder(D("KILL_AND_PIVOT", "Hi Pat,\n\nThanks.", their_number=70000, kind="seller_floor_or_counter", quote="x"), der2, ls)[0]
    gone = D("KILL_AND_PIVOT", "Hi Pat,\n\nThanks.", intent="NOT_AVAILABLE")
    assert ai.mod.v7_ladder(gone, _derived(ai, gone)[0], ls)[0]                                              # a sold house: a polite pivot, no figure needed
    vague = D("KILL_AND_PIVOT", "Hi Pat,\n\nThanks.", intent="AVAILABLE")
    assert not ai.mod.v7_ladder(vague, _derived(ai, vague)[0], ls)[0]


def test_v7_an_acceptance_of_a_number_we_never_sent_is_refused_and_one_we_sent_prices_at_that_number(ai):
    acc = D("ACCEPT_AND_ESCALATE", "", their_number=70000, kind="accepts_our_number", quote="x")
    der, ls = _derived(ai, acc)
    assert not ai.mod.v7_ladder(acc, der, ls)[0]
    ls_sent = {**ls, "numbers_sent": [85000]}
    acc2 = D("ACCEPT_AND_ESCALATE", "", kind="accepts_our_number")
    der2, _ = _derived(ai, acc2, ls=ls_sent)
    assert der2.their_number == 85000 and der2.their_price == 85000 and ai.mod.v7_ladder(acc2, der2, ls_sent)[0]
    der3, _ = _derived(ai, acc2, ls=ls_sent, arv_verified=False)                                               # an offer the operator sent by hand, no verified ladder
    assert der3.their_price == 85000 and ai.mod.v7_ladder(acc2, der3, ls_sent)[0]


def test_v7_thin_deal_and_ask_net_and_restate(ai):
    thin = D("ESCALATE_THIN_DEAL", "", their_number=96000, kind="seller_floor_or_counter", quote="x")
    der, ls = _derived(ai, thin)
    assert not ai.mod.v7_ladder(thin, der, ls)[0]
    assert ai.mod.v7_ladder(thin, der, {**ls, "best_final_sent": True, "numbers_sent": [92000]})[0]
    net = D("ASK_SELLER_NET", GOOD)
    assert ai.mod.v7_ladder(net, der, ls)[0] and not ai.mod.v7_ladder(net, der, {**ls, "asked_net": True})[0]
    rest = D("RESTATE_LAST_NUMBER", "Hi Pat,\n\n{RESTATE_LAST}.")
    assert not ai.mod.v7_ladder(rest, der, ls)[0] and ai.mod.v7_ladder(rest, der, {**ls, "numbers_sent": [85000]})[0]


def test_v8_state_gate(ai):
    c = ctx_for(ai)
    v8 = ai.mod.v8_state_gate
    body = ai.hub.an.with_footer("Hi Pat,\n\nThanks. Is it vacant?", state="MI", account=c.io.account("pool3"))
    assert v8(body, "MI", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]
    nj = v8(body, "NJ", c.rec, c.item, "seller_agent", action="ASK_FACTS")
    assert not nj[0] and "blocked" in nj[2]
    tx_priced = v8(body, "TX", c.rec, c.item, "seller_agent", action="SEND_OPENING", priced=True)
    assert not tx_priced[0] and "price-free-only" in tx_priced[2]
    assert v8(body, "TX", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]
    plain = "Hi Pat,\n\nThanks.\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Test Way, Edison, NJ 08817\nIf you'd rather not hear from me, reply \"no more\"."
    assert not v8(plain, "IN", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]                         # Indiana's sentence + legal name missing
    assert v8(ai.hub.an.with_footer("Hi Pat,\n\nThanks.", state="IN", account=c.io.account("pool3")), "IN", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]
    assert not v8(body, "FL", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]                          # FL needs attorney_cleared
    assert v8(body, "FL", c.rec, {**c.item, "attorney_cleared": True}, "seller_agent", action="ASK_FACTS")[0]
    mi_words = v8("Hi Pat,\n\nI am a full-time investor.\n\nThanks,\nMaharsh", "MI", c.rec, c.item, "seller_agent", action="ASK_FACTS")
    assert not mi_words[0]
    assert v8("anything", "ZZ", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0] is False                  # a state with no entry is refused


def test_v8_michigan_deal_counter_stops_ready_to_sign_and_everything_else(ai):
    from engine import mi_deal_counter
    c = ctx_for(ai)
    for i in range(4):
        mi_deal_counter.record(f"deal {i}", kind="assignment")
    assert not ai.mod.v8_state_gate("", "MI", c.rec, c.item, "seller_agent", action="ACCEPT_AND_ESCALATE")[0]
    body = ai.hub.an.with_footer("Hi Pat,\n\nThanks.", state="MI", account=c.io.account("pool3"))
    assert not ai.mod.v8_state_gate(body, "MI", c.rec, c.item, "seller_agent", action="ASK_FACTS")[0]
    assert ai.mod.v8_state_gate("", "TX", c.rec, c.item, "seller_agent", action="ACCEPT_AND_ESCALATE")[0]


def test_v8_packet_lines_for_every_state(ai):
    for st, line in ai.mod.STATE_PACKET.items():
        assert ai.mod.v8_packet(st, line)[0] and not ai.mod.v8_packet(st, "nothing here")[0]
    assert ai.mod.v8_packet("MI", "MI counter: 1 of 4")[0] and not ai.mod.v8_packet("MI", "x")[0]
    assert ai.mod.v8_packet("NC", "x")[0]


@pytest.mark.parametrize("raw,why", [
    ("Hi Pat,\n\nCall me on 313-555-0142.", "phone"), ("Hi Pat,\n\nSee https://example.com/x.", "link"), ("Hi Pat,\n\nWrite to me@example.com.", "email"), ("Thanks, is it vacant?", "greeting"),
    ("Hi Pat,\n\nOne. Two. Three. Four. Five.", "5 sentences"), ("Hi Pat,\n\n" + "word " * 151, "151 words"), ("Hi Pat,\n\nThanks — is it vacant?", "em-dash"),
    ("Hi Pat,\n\nI hope this finds you well, is it vacant?", "stock phrase"), ("Hi Pat,\n\nI missed class so is it vacant?", "personal word"), ("Hi Pat,\n\nMy exam is soon.", "personal word"),
    ("Hi Pat,\n\nI'll stop by the house.", "attendance")])
def test_v9_copy_rules(ai, raw, why):
    final = ai.hub.an.with_footer(raw, state="MI", account=FakeIO(ai.hub, {}).account("pool3"))
    assert not ai.mod.v9_copy(raw, final)[0], why


def test_v9_accepts_the_greeting_alone_or_leading_the_first_sentence_and_counts_after_it(ai):
    one = "Hi Pat, thanks for confirming it's available. What does the seller need to net?"
    assert ai.mod.v9_copy(one, one)[0] and ai.mod.strip_greeting(one).startswith("thanks") and ai.mod.sentences_above_signoff(one) == 2 and ai.mod.word_count(one) == 12
    assert ai.mod.sentences_above_signoff("Hi there,\n\nOne. Two? Three!") == 3
    assert ai.mod.sentences_above_signoff("Hi Dr. Pat,\n\nOne. Two. Three. Four.") == 4 and ai.mod.v9_copy("Hi Dr. Pat,\n\nOne. Two. Three. Four.", "Hi Dr. Pat,\n\nOne. Two. Three. Four.")[0]
    assert not ai.mod.v9_copy("Thanks Pat, is it vacant?", "Thanks Pat, is it vacant?")[0]
    assert not ai.mod.v9_copy("Pat, Hi there is it vacant?", "x")[0]
    assert ai.mod.split_greeting(one) == "Hi Pat,\n\nthanks for confirming it's available. What does the seller need to net?"
    assert ai.mod.split_greeting("Hi Pat,\n\nAlready alone.") == "Hi Pat,\n\nAlready alone." and ai.mod.split_greeting("Hello there, ok.").startswith("Hello there,\n\n")
    d = D("ASK_FACTS", one)
    assert ai.mod.render(d, {"{CLOSE_DAYS}": "x"})[0].startswith("Hi Pat,\n\nthanks")


def test_the_unrepresented_line_is_appended_when_they_raise_representation_and_the_model_left_it_out(ai):
    c, facts, _ = facts_for(ai)
    line = facts["copy"]["unrepresented_line"]
    ensure = ai.mod.ensure_required_lines
    for msg in ("Please reach out to a buyer's agent.", "The seller wants buyers represented.", "Are you an agent or a realtor?", "do you have your own agent?", "you need a buyers agent"):
        out, added = ensure("Hi Pat,\n\nThanks.", msg, facts)
        assert added == ["unrepresented_line"] and out.endswith(line), msg
    assert ensure("Hi Pat,\n\nI'm an unrepresented buyer, no commission asked.", "buyer's agent?", facts) == ("Hi Pat,\n\nI'm an unrepresented buyer, no commission asked.", [])
    assert ensure("Hi Pat,\n\nThanks.", "Yes it is available.", facts) == ("Hi Pat,\n\nThanks.", [])
    assert ensure("Hi Pat,\n\nThanks.", "buyer's agent", {**facts, "track": "buyer_partner"}) == ("Hi Pat,\n\nThanks.", [])
    api, io = setup(ai, "Thanks, but the seller would like you to reach out to a buyer's agent.", lambda f, q: D("SEND_PRICE_FREE_REPLY", "Hi Pat,\n\nUnderstood. Is it vacant?"))
    run(ai, io)
    (p,) = pending(ai).values()
    assert p["body"].endswith(line) and failed_codes(ai) == [] and line not in p["raw_body"]
    assert llm_log(ai)[-1]["appended"] == ["unrepresented_line"]
    c2, f2, _ = facts_for(ai)
    v = ai.mod.validate(D("SEND_PRICE_FREE_REPLY", "Hi Pat,\n\nUnderstood. Is it vacant?"), f2, "Please use a buyer's agent.", c=c2)
    assert v.ok and v.appended == ["unrepresented_line"] and v.rendered.endswith(line)


def test_v9_passes_a_clean_note_and_guards_buyers(ai):
    io = FakeIO(ai.hub, {})
    raw = "Hi Pat,\n\nThanks for getting back to me. Is it vacant? What would the seller need to net?"
    assert ai.mod.v9_copy(raw, ai.hub.an.with_footer(raw, state="MI", account=io.account("pool3")))[0]
    assert ai.mod.v9_copy("Hi there,\n\nThanks. Is it vacant?", "Hi there,\n\nThanks. Is it vacant?")[0]
    buyer = "Hi Sam,\n\nI like 14 Example St for your box."
    assert not ai.mod.v9_copy(buyer, buyer, track="buyer_partner", street=STREET)[0]
    assert not ai.mod.v9_copy("Hi Sam,\n\nWe can assign it to you.", "Hi Sam,\n\nWe can assign it to you.", track="buyer_partner")[0]
    assert ai.mod.v9_copy("Hi Pat,\n\nOne. Two. Three. Four.", "Hi Pat,\n\nOne. Two. Three. Four.")[0]                  # exactly 4 sentences
    assert ai.mod.v9_copy("Hi Pat,\n\n" + "word " * 150, "Hi Pat,\n\n" + "word " * 150)[0]                              # 90 words after the greeting
    assert not ai.mod.v9_copy("Hi Pat,\n\n" + "word " * 151, "Hi Pat,\n\n" + "word " * 151)[0]
    assert ai.mod.v9_copy("Hi Pat, " + "word " * 150, "Hi Pat, " + "word " * 150)[0] and not ai.mod.v9_copy("Hi Pat, " + "word " * 151, "Hi Pat, " + "word " * 151)[0]


@pytest.mark.parametrize("body", ["proof of funds is attached", "Funds are ready", "funds available", "cash on hand", "I'm a cash buyer", "I am pre-approved", "my lender will confirm", "my partners are ready",
                                  "my team will visit", "our investors agree", "I accept", "this is binding", "the seller is under contract with me", "contract attached", "I'll come by", "stop by Tuesday",
                                  "we can drive by", "I'll be there in person", "I'm a licensed agent", "licensed broker", "referral fee", "a commission split", "guarantee a quick close", "my crew can start",
                                  "my buyers list"])
def test_v10_every_forbidden_claim(ai, body):
    assert not ai.mod.v10_claims(f"Hi Pat,\n\n{body}.")[0], body


def test_v10_allows_the_non_binding_disclosure_but_not_the_bare_word(ai):
    assert ai.mod.v10_claims("This is a non-binding as-is offer subject to a written purchase agreement, inspection, and review.")[0]
    assert ai.mod.v10_claims("Hi Pat,\n\nThanks for the update. Is it vacant?")[0]
    assert not ai.mod.v10_claims("This offer is binding.")[0] and not ai.mod.v10_claims("A BINDING agreement.")[0]


def test_v10_assignment_wording_only_in_answer_to_the_other_side_and_the_models_own_flags(ai):
    body = "Hi Pat,\n\nMy written agreement may be assigned to another investor before closing."
    d = D("SEND_PRICE_FREE_REPLY", body, intent="ASKS_WHOLESALER_OR_ASSIGNMENT")                       # the model's own claim about intent never opens the door
    assert not ai.mod.v10_assignment(body, "Yes it is available.", d)[0] and not ai.mod.v10_assignment(body, "Please send an offer.", d)[0]
    for asked in ("Are you a wholesaler?", "No assignments.", "Will you assign this?", "who are you?", "Are you an agent or the buyer?", "Cash only, no double close.", "no flippers"):
        assert ai.mod.v10_assignment(body, asked, d)[0], asked
    assert ai.mod.v10_assignment("Hi Pat,\n\nThanks, is it vacant?", "anything", d)[0]
    ok = D("ASK_FACTS", GOOD)
    assert ai.mod.v10_self_check(ok)[0]
    for flag in ("claims_funds_partner_or_team", "promises_visit_call_or_contract"):
        bad = json.loads(json.dumps(ok))
        bad["self_check"][flag] = True
        assert not ai.mod.v10_self_check(bad)[0]


def test_v11_recipient(ai):
    c = ctx_for(ai)
    assert ai.mod.v11_recipient(c.inb, c.rec, c.st_main, "seller_agent", "seller_agent")[0]
    assert not ai.mod.v11_recipient(c.inb, None, c.st_main, "seller_agent", "seller_agent")[0]
    assert not ai.mod.v11_recipient(c.inb, c.rec, c.st_main, "buyer_partner", "seller_agent")[0]
    assert not ai.mod.v11_recipient(c.inb, c.rec, c.st_main, "seller_agent", "buyer_partner")[0]
    assert ai.mod.v11_recipient(c.inb, c.rec, c.st_main, "buyer_partner", "buyer_partner")[0]
    stopped = {**c.st_main, "do_not_contact": [c.inb.sender]}
    assert not ai.mod.v11_recipient(c.inb, c.rec, stopped, "seller_agent", "seller_agent")[0]


def test_v12_pace_turns_and_four_hour_gap(ai):
    na = ai.hub.na
    now = MON_10
    assert ai.mod.v12_pace({}, "k", now)[0]
    assert ai.mod.v12_pace({"ai_turns": {"k": 3}}, "k", now)[0]
    assert not ai.mod.v12_pace({"ai_turns": {"k": 4}}, "k", now)[0]
    last = lambda hours: {"ai_last_send": {"k": na.utc_iso(now - timedelta(hours=hours))}}                    # noqa: E731
    assert not ai.mod.v12_pace(last(3.9), "k", now)[0] and ai.mod.v12_pace(last(4.0), "k", now)[0] and ai.mod.v12_pace(last(4.1), "k", now)[0]
    assert ai.mod.MAX_AUTO_TURNS_PER_THREAD == 4 and ai.mod.MIN_HOURS_BETWEEN_AUTO_SENDS == 4 and ai.mod.DELAY_MINUTES == (12.0, 25.0)


def test_v13_budget(ai):
    assert ai.mod.v13_budget(MON_10)[0]
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)
    ok, code, detail = ai.mod.v13_budget(MON_10)
    assert not ok and "negotiator's daily share" in detail


def test_v13_the_whole_daily_cap_and_the_sprint_cap_each_alone(ai):
    ac.settle(ac.reserve(ac.SONNET, "misc", "seed", 0.01, MON_10), 5.45)                          # another group's spend: the negotiator's own share is untouched
    ok, code, detail = ai.mod.v13_budget(MON_10)
    assert not ok and "daily API cap" in detail and ac.spent(MON_10, group="negotiator")["day"] == 0


def test_v13_the_sprint_cap(ai):
    for i in range(18):
        ac.settle(ac.reserve(ac.SONNET, "misc", "seed", 0.01, MON_10 - timedelta(days=i + 1)), 4.90)
    ac.settle(ac.reserve(ac.SONNET, "misc", "seed", 0.01, MON_10 - timedelta(days=30)), 3.75)
    ok, code, detail = ai.mod.v13_budget(MON_10)
    assert not ok and "sprint cap" in detail


def test_v14_log_line_has_decision_facts_hash_body_gates_usage_and_cost_but_never_the_key(ai):
    api, io = setup(ai)
    run(ai, io)
    (e,) = llm_log(ai)
    assert set(e) >= {"decision", "facts_hash", "rendered_body", "gates", "usage", "cost_usd", "model", "llm_mode"} and e["decision"]["decision"]["action"] == "ASK_FACTS"
    assert {g["code"] for g in e["gates"]} >= {"V1", "V2", "V3", "V4", "V5", "V6", "V7", "V8", "V9", "V10", "V11", "V12"} and e["cost_usd"] > 0 and len(e["facts_hash"]) == 16
    assert KEY not in ai.mod.log_path().read_text() and (ai.mod.log_path().stat().st_mode & 0o777) == 0o600
    assert ai.mod.v14_log({"k": f"leak {KEY}"})[0] and KEY not in ai.mod.log_path().read_text()


# ---------------------------------------------------------------------------------------------------------------------------------
# the facts and allowed actions
# ---------------------------------------------------------------------------------------------------------------------------------
def test_facts_follow_the_spec_and_hide_our_numbers_from_the_model_by_default(ai):
    c, facts, lad = facts_for(ai)
    assert set(facts) >= {"facts_version", "thread_key", "mailbox", "track", "agent_first_name", "property", "listing", "pricing", "comps", "ladder", "state_rules", "copy", "history_flags", "allowed_actions"}
    assert facts["property"]["house_number"] == "14" and facts["agent_first_name"] == "Pat" and facts["listing"]["ask"] == 100000
    p = facts["pricing"]
    assert p["numbers_allowed"] and p["arv_verified"] and p["gap_class"] == "none" and not {"buyer_max", "opening", "ceiling", "rehab", "arv_low", "arv_high", "last_number_sent"} & set(p)
    assert "{OPENING}" in p["placeholders_available"] and "{COMP_3}" in p["placeholders_available"] and "{RESTATE_LAST}" not in p["placeholders_available"]
    assert [x["placeholder"] for x in facts["comps"]] == ["{COMP_1}", "{COMP_2}", "{COMP_3}"] and facts["copy"]["close_days_text"].startswith("21 to 30 days")
    blob = json.dumps(facts)
    for secret in ("200000", "40000", "85000", "92000"):
        assert secret not in blob
    assert facts["state_rules"]["priced_auto"] and not facts["state_rules"]["price_free_only"] and facts["state_rules"]["deal_cap"]["operating_max"] == 4


def test_facts_expose_the_numbers_only_when_the_toggle_says_so(ai, monkeypatch):
    monkeypatch.setattr(ai.mod, "EXPOSE_NUMBERS_TO_MODEL", True)
    _, facts, _ = facts_for(ai)
    p = facts["pricing"]
    assert (p["buyer_max"], p["opening"], p["ceiling"], p["rehab"]) == (100000, 85000, 92000, 40000) and p["arv_low"] <= 200000 <= p["arv_high"]


def test_a_net_in_their_words_is_grossed_up_before_the_gap_class_is_computed(ai):
    _, as_net, _ = facts_for(ai, text="The seller needs to net $85,000.")                         # 85,000 / (1 - 0.0786) = 92,262: just over the ceiling
    assert as_net["pricing"]["gap_class"] == "between" and "ACCEPT_AND_ESCALATE" not in as_net["allowed_actions"] and "SEND_BEST_AND_FINAL" in as_net["allowed_actions"]
    _, as_price, _ = facts_for(ai, text="The seller will take $85,000.")
    assert as_price["pricing"]["gap_class"] == "le_ceiling" and "ACCEPT_AND_ESCALATE" in as_price["allowed_actions"]
    assert ai.mod.pre_number("Seller wants $85,000 net of commission", 100000) == (85000, "seller_net") and ai.mod.pre_number("Seller wants $85,000", 100000) == (85000, "seller_floor_or_counter")
    assert ai.mod.pre_number("between $85,000 and $90,000", 100000) == (None, "none") and ai.mod.pre_number("asking $100,000", 100000) == (None, "none")


def test_allowed_actions_follow_state_ladder_and_history(ai):
    _, f, _ = facts_for(ai)
    a = set(f["allowed_actions"])
    assert {"SEND_OPENING", "SEND_BEST_AND_FINAL", "ASK_SELLER_NET", "ASK_FACTS", "SEND_PRICE_FREE_REPLY", "KILL_AND_PIVOT", "ACCEPT_AND_ESCALATE", "OFFER_BACKUP", "ESCALATE_CALL_REQUIRED",
            "ESCALATE_REVIEW", "WAIT_NO_REPLY", "STOP_NO_REPLY"} <= a and "BUYER_REPLY" not in a and "RESTATE_LAST_NUMBER" not in a and "ESCALATE_THIN_DEAL" not in a
    _, f2, _ = facts_for(ai, item={"ask": 120000, "arv": 150000})                                  # lowball guard: no opening
    assert "SEND_OPENING" not in f2["allowed_actions"] and "ASK_SELLER_NET" in f2["allowed_actions"]
    _, f3, _ = facts_for(ai, item={"arv_verified": False})
    assert not {"SEND_OPENING", "SEND_BEST_AND_FINAL"} & set(f3["allowed_actions"]) and f3["pricing"]["numbers_allowed"] is False and f3["pricing"]["placeholders_available"] == ["{CLOSE_DAYS}"]
    _, f4, _ = facts_for(ai, state="TX")                                                           # price-free-only state: no priced action, no number placeholder
    assert not {"SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER"} & set(f4["allowed_actions"]) and f4["pricing"]["placeholders_available"] == ["{CLOSE_DAYS}"] and f4["comps"] == []
    _, f5, _ = facts_for(ai, item={"numbers_sent": [85000], "asked_net_before": True})
    assert "RESTATE_LAST_NUMBER" in f5["allowed_actions"] and "ASK_SELLER_NET" not in f5["allowed_actions"] and "{RESTATE_LAST}" in f5["pricing"]["placeholders_available"]
    _, f6, _ = facts_for(ai, item={"numbers_sent": [85000, 92000]})
    assert not {"SEND_OPENING", "SEND_BEST_AND_FINAL"} & set(f6["allowed_actions"])                   # two numbers already
    _, f7, _ = facts_for(ai, text="The seller needs $140,000.")                                       # over the buyer max: pivot only
    assert f7["pricing"]["gap_class"] == "over_buyer_max" and not {"SEND_OPENING", "SEND_BEST_AND_FINAL", "ACCEPT_AND_ESCALATE"} & set(f7["allowed_actions"]) and "KILL_AND_PIVOT" in f7["allowed_actions"]
    _, f8, _ = facts_for(ai, text="The seller will take $70,000.")                                    # within the ceiling: accept, no counter
    assert f8["pricing"]["gap_class"] == "le_ceiling" and "ACCEPT_AND_ESCALATE" in f8["allowed_actions"] and "SEND_BEST_AND_FINAL" not in f8["allowed_actions"]
    _, f9, _ = facts_for(ai, text="The seller needs $96,000.")                                        # between: best and final, no accept
    assert f9["pricing"]["gap_class"] == "between" and "SEND_BEST_AND_FINAL" in f9["allowed_actions"] and "ACCEPT_AND_ESCALATE" not in f9["allowed_actions"]
    _, f10, _ = facts_for(ai, track="buyer_partner")
    assert f10["allowed_actions"] == ["ESCALATE_REVIEW", "ESCALATE_CALL_REQUIRED", "BUYER_REPLY", "WAIT_NO_REPLY", "STOP_NO_REPLY"] or set(f10["allowed_actions"]) == {"BUYER_REPLY", "ESCALATE_CALL_REQUIRED", "ESCALATE_REVIEW", "WAIT_NO_REPLY", "STOP_NO_REPLY"}


# ---------------------------------------------------------------------------------------------------------------------------------
# the request the model gets
# ---------------------------------------------------------------------------------------------------------------------------------
def test_one_sonnet_call_per_reply_with_the_specs_request_shape(ai):
    api, io = setup(ai)
    run(ai, io)
    assert len(api.calls) == 1
    req = api.calls[0]
    assert req["model"] == "claude-sonnet-5-5" and req["max_tokens"] == 3000
    assert req["output_config"]["effort"] == "medium" and req["output_config"]["format"] == {"type": "json_schema", "schema": spec.DECISION_SCHEMA}
    assert req["system"][0]["text"] == spec.SYSTEM_PROMPT and req["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert req["fallbacks"] == "default" and "temperature" not in req and "thinking" not in req and "top_p" not in req and req["messages"][-1]["role"] == "user"
    text = req["messages"][0]["content"]
    assert text.startswith("DEAL_FACTS:\n") and "\n\nTHREAD (oldest first):\n" in text and "\n\nNEW_MESSAGE (from Pat Agent, 2026-11-30 09:58) ET:\n" in text.replace("ET):", ") ET:") or "NEW_MESSAGE (from Pat Agent," in text
    assert [e["job"] for e in json.loads(ac.ledger_path().read_text())["events"]] == ["negotiate"] and json.loads(ac.ledger_path().read_text())["events"][0]["group"] == "negotiator"


def test_the_model_never_sees_our_numbers_phones_or_emails(ai):
    api, io = setup(ai, "Yes available. The office line is 313-555-0142 and my e-mail is agent@brokerage.example.com. Make an offer.")
    run(ai, io)
    blob = json.dumps(api.calls)
    for secret in ("200000", "40000", "85000", "92000", "313-555-0142", "agent@brokerage.example.com", "brokerage.example"):
        assert secret not in blob, secret
    assert "<phone>" in blob and "<email>" in blob


def test_strategy_memory_reaches_the_system_prompt_redacted_and_capped(ai):
    (ai.tmp / "memory.md").write_text("Tactic: ask for the video first. Contact agent@brokerage.example.com 313-555-0142. " + "x" * 9000)
    api, io = setup(ai)
    run(ai, io)
    system = json.dumps(api.calls[0]["system"])
    assert "ask for the video first" in system and "agent@brokerage.example.com" not in system and "313-555-0142" not in system and len(system) < 16000
    assert all(b["cache_control"]["ttl"] == "1h" for b in api.calls[0]["system"])


# ---------------------------------------------------------------------------------------------------------------------------------
# modes: shadow / price_free_live / priced_live
# ---------------------------------------------------------------------------------------------------------------------------------
def test_shadow_mode_queues_the_draft_and_sends_nothing(ai):
    ai.hub.an.set_llm_mode("shadow")
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("ai_shadow") == 1 and pending(ai) == {} and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert item["status"] == "pending" and "Is it vacant or occupied" in item["body"] and item["llm"]["action"] == "ASK_FACTS" and "llm_mode is shadow" in item["llm"]["why_not_automatic"]
    assert [s for s, b in io.selfmail if s.startswith("[APPROVE-REPLY") and "AI decision: action=ASK_FACTS" in b]


def test_price_free_live_schedules_a_price_free_reply_12_to_25_minutes_out_and_sends_it_from_the_owning_mailbox(ai):
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("ai_scheduled") == 1 and io.sent == [] and ai.hub.an.load_approvals()["items"] == []
    (key, p), = pending(ai).items()
    assert 12 <= (ai.hub.na.parse_iso(p["send_after"]) - MON_10.astimezone(UTC)).total_seconds() / 60 <= 25
    assert run(ai, io, now=MON_10 + timedelta(minutes=5))["auto_sent"] == 0
    out = run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert out["ai_sent"] == 1 and len(io.sent) == 1
    box, msg = io.sent[0]
    body = msg.get_content()
    assert box == "pool3" and msg["In-Reply-To"] == "<m1@brokerage.example.com>" and msg["Subject"] == f"Re: {STREET}" and "Is it vacant or occupied" in body and "no more" not in body
    st = ai.hub.an.load_state()
    assert st["ai_turns"] and st["pending"] == {} and not pending(ai) and st["ai_last_send"]
    log = json.loads(ai.hub.na.LOG_PATH.read_text())["sends"][-1]
    assert log["auto"] is True and log["scenario"] == "AI_ASK_FACTS" and [e["action"] for e in events(ai)] == ["reply_scheduled", "sent"]


def test_a_priced_draft_waits_for_the_operator_in_price_free_live_and_goes_out_in_priced_live(ai):
    opening = lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nThanks for getting back to me. Based on the repairs it needs, my written offer is {OPENING} cash and as-is.", intent="AVAILABLE")   # noqa: E731
    api, io = setup(ai, script=opening)
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and pending(ai) == {} and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "$85,000" in item["body"] and "non-binding as-is offer subject to a written purchase agreement, inspection, and review" in item["body"] and "{OPENING}" not in item["body"]
    assert "a number goes out by itself only in priced_live" in item["llm"]["why_not_automatic"]
    ai.hub.an.set_llm_mode("priced_live")
    api2, io2 = setup(ai, script=opening, street="9 Demo Ct", uid=7, mailbox="pool3")
    out = run(ai, io2)
    assert out.get("ai_scheduled") == 1
    (p,) = pending(ai).values()
    assert p["numbers"] == [85000] and "$85,000" in p["body"] and "{OPENING}" not in p["body"] and "{OPENING}" in p["raw_body"]
    run(ai, io2, now=MON_10 + timedelta(minutes=30))
    assert len(io2.sent) == 1 and "$85,000" in io2.sent[0][1].get_content() and "non-binding as-is offer subject to a written purchase agreement" in io2.sent[0][1].get_content()
    ls = ai.hub.an.load_state()["ai_ladder"]
    (v,) = ls.values()
    assert v["numbers_sent"] == [85000] and v["opening_sent"] is True and not v.get("best_final_sent")


def test_priced_live_never_sends_a_number_outside_the_priced_states(ai):
    ai.hub.an.set_llm_mode("priced_live")
    api, io = setup(ai, state="AL", street="3 Demo Ct", script=lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}."))
    out = run(ai, io)                                                                                  # AL may auto-send price-free replies only: the priced draft waits for the operator
    assert io.sent == [] and pending(ai) == {} and out.get("ai_queued") == 1 and failed_codes(ai) == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "$85,000" in item["body"] and "a number goes out by itself only in priced_live mode and in MI / OH / IN / TN" in item["llm"]["why_not_automatic"]
    assert ai.mod.auto_decision("priced_live", "AL", {}, True)[0] is False and ai.mod.auto_decision("priced_live", "MI", {}, True)[0] is True


def test_a_price_free_only_state_has_no_priced_action_and_a_priced_draft_there_is_refused(ai):
    api, io = setup(ai, state="TX", street="3 Demo Ct", script=lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}."))
    assert run(ai, io).get("ai_queued") == 1 and io.sent == [] and pending(ai) == {} and failed_codes(ai)[0] == "V2"


def test_auto_decision_matrix(ai):
    ad = ai.mod.auto_decision
    for mode in ("off", "shadow"):
        assert not ad(mode, "MI", {}, False)[0]
    for st in ("MI", "OH", "IN", "TN", "TX", "AL", "WI", "MS", "NC"):
        assert ad("price_free_live", st, {}, False)[0], st
    for st in ("NJ", "PA", "FL", "KS", "GA", "ZZ", ""):
        assert not ad("price_free_live", st, {}, False)[0], st
    assert ad("price_free_live", "FL", {"attorney_cleared": True}, False)[0] and ad("price_free_live", "KS", {"attorney_cleared": True}, False)[0]
    assert not ad("price_free_live", "GA", {"attorney_cleared": True}, False)[0]
    assert not ad("price_free_live", "MI", {}, True)[0]
    for st in ("MI", "OH", "IN", "TN"):
        assert ad("priced_live", st, {}, True)[0]
    for st in ("TX", "AL", "WI", "MS", "NC"):
        assert not ad("priced_live", st, {}, True)[0] and ad("priced_live", st, {}, False)[0]
    assert not ad("priced_live", "FL", {"attorney_cleared": True}, True)[0]


def test_a_second_priced_message_in_the_same_thread_waits_four_hours_and_the_third_number_never_exists(ai):
    ai.hub.an.set_llm_mode("priced_live")
    script = lambda f, q: (D("SEND_OPENING", "Hi Pat,\n\nMy written offer is {OPENING} cash and as-is.") if "{OPENING}" in f["pricing"]["placeholders_available"] and "SEND_OPENING" in f["allowed_actions"]
                           else D("SEND_BEST_AND_FINAL", "Hi Pat,\n\nI've gone back over my numbers carefully and my best and final is {CEILING}.", intent="STATES_THEIR_NUMBER",
                                  their_number=96000, kind="seller_floor_or_counter", quote="needs $96,000"))                                           # noqa: E731
    api, io = setup(ai, script=script)
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "The seller needs $96,000.", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(minutes=45)).astimezone(UTC)))
    out = run(ai, io, now=MON_10 + timedelta(hours=1))                                              # 30 minutes after our send: inside the 4-hour gap
    assert out.get("ai_queued") == 1 and len(io.sent) == 1 and not pending(ai)
    ai.hub.an.load_approvals()
    st = ai.hub.an.load_state()
    st["processed"] = [m for m in st["processed"] if m != "<m2@brokerage.example.com>"]
    ai.hub.an.save_state(st)
    out = run(ai, io, now=MON_10 + timedelta(hours=5))
    assert out.get("ai_scheduled") == 1
    run(ai, io, now=MON_10 + timedelta(hours=5, minutes=30))
    assert len(io.sent) == 2 and "$92,000" in io.sent[1][1].get_content()
    ls = list(ai.hub.an.load_state()["ai_ladder"].values())[0]
    assert ls["numbers_sent"] == [85000, 92000] and ls["opening_sent"] and ls["best_final_sent"] and 96000 in ls["their_numbers"]
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "The seller needs $96,000 and that is final.", uid=3, subject=f"Re: {STREET}", when=(MON_10 + timedelta(hours=10)).astimezone(UTC)))
    st = ai.hub.an.load_state()
    run(ai, io, now=MON_10 + timedelta(hours=10, minutes=5))
    _, facts, _ = facts_for(ai, item={"numbers_sent": [85000, 92000]})
    assert not {"SEND_OPENING", "SEND_BEST_AND_FINAL"} & set(facts["allowed_actions"])


# ---------------------------------------------------------------------------------------------------------------------------------
# the hard stops, before and around the model
# ---------------------------------------------------------------------------------------------------------------------------------
def test_an_opt_out_gets_no_reply_and_no_model_call(ai):
    api, io = setup(ai, "Please stop emailing me.")
    out = run(ai, io)
    assert out.get("ai_stopped") == 1 and pending(ai) == {} and io.sent == [] and api.calls == []


def test_a_bare_thank_you_is_a_wait_with_no_model_call_and_a_longer_one_is_read_by_the_model(ai):
    api, io = setup(ai, "Thanks!")
    assert run(ai, io).get("ai_courtesy") == 1 and api.calls == []
    api2, io2 = setup(ai, "Thank you so much for the update, I appreciate it. Have a great week!", lambda f, q: D("WAIT_NO_REPLY", "", send=False, confidence=0.95), street="9 Demo Ct", uid=5)
    assert run(ai, io2).get("ai_courtesy") == 1 and len(api2.calls) == 1 and pending(ai) == {} and io2.sent == []


def test_a_stopped_or_bounced_sender_is_never_answered(ai):
    st = ai.hub.na.load_state()
    st["do_not_contact"] = ["agent@brokerage.example.com"]
    ai.hub.na.save_state(st)
    api, io = setup(ai)
    run(ai, io)
    assert io.sent == [] and pending(ai) == {} and api.calls == []


def test_a_reply_found_in_spam_or_on_a_human_only_thread_or_after_the_turn_limit_goes_to_the_operator_with_no_model_call(ai):
    api, io = setup(ai, folder="spam")
    assert run(ai, io).get("ai_queued") == 1 and api.calls == [] and ai.hub.an.load_approvals()["items"][0]["status"] == "pending"
    api2, io2 = setup(ai, street="9 Demo Ct", uid=2)
    key = ai.hub.na.normalize_street("9 Demo Ct")
    st = ai.hub.an.load_state()
    st["ai_human_only"] = {key: "x"}
    st["ai_turns"] = {}
    ai.hub.an.save_state(st)
    assert run(ai, io2).get("ai_queued") == 1 and api2.calls == []
    api3, io3 = setup(ai, street="3 Sample Ave", uid=3)
    key3 = ai.hub.na.normalize_street("3 Sample Ave")
    st = ai.hub.an.load_state()
    st["ai_turns"] = {key3: 4}
    ai.hub.an.save_state(st)
    assert run(ai, io3).get("ai_queued") == 1 and api3.calls == [] and io3.sent == []
    api4, io4 = setup(ai, street="5 Demo Rd", uid=4)
    key4 = ai.hub.na.normalize_street("5 Demo Rd")
    st = ai.hub.an.load_state()
    st["ai_turns"] = {key4: 1}
    st["ai_last_send"] = {key4: ai.hub.na.utc_iso(MON_10 - timedelta(hours=2))}
    ai.hub.an.save_state(st)
    assert run(ai, io4).get("ai_queued") == 1 and api4.calls == []                                   # inside the 4-hour gap


def test_a_stop_by_the_model_blocks_the_sender_and_alerts_when_it_is_hostile(ai):
    api, io = setup(ai, "My attorney will be in touch about this conduct.", lambda f, q: D("STOP_NO_REPLY", "", intent="OPT_OUT_OR_HOSTILE", tone="hostile", send=False))
    out = run(ai, io)
    assert out.get("ai_stopped") == 1 and io.sent == [] and pending(ai) == {}
    assert any(s.startswith("[STOPPED]") for s, _ in io.selfmail) and "agent@brokerage.example.com" in ai.hub.na.load_state()["do_not_contact"]


@pytest.mark.parametrize("fail", ["nokey", "budget", "overloaded", "refusal", "truncated", "bad_json"])
def test_any_api_failure_falls_back_to_the_operators_queue_and_sends_nothing(ai, monkeypatch, fail):
    def script(f, q):
        if fail == "overloaded":
            return 529, {}, json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}).encode()
        if fail == "refusal":
            return resp(D("ASK_FACTS", GOOD), stop="refusal")
        if fail == "truncated":
            return resp(D("ASK_FACTS", GOOD), stop="max_tokens")
        if fail == "bad_json":
            return resp("not json at all")
        return D("ASK_FACTS", GOOD)
    api, io = setup(ai, script=script)
    if fail == "nokey":
        monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    if fail == "budget":
        ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)
    monkeypatch.setattr(ac.time, "sleep", lambda s: None)
    out = run(ai, io)
    if fail == "nokey":
        assert out.get("queued_shadow") == 1                                                          # no key: the engine is not even available, the template waits like shadow mode
    else:
        assert out.get("ai_fallback") == 1
        (item,) = ai.hub.an.load_approvals()["items"]
        assert "AI unavailable" in " ".join(item["reasons"])
        if fail == "budget":
            assert "AI unavailable (budget)" in " ".join(item["reasons"]) and api.calls == []         # the V13 pre-check stops it before the client is even asked
    assert io.sent == [] and pending(ai) == {}


def test_a_budget_cap_mails_one_warning_a_day(ai):
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)
    api, io = setup(ai)
    run(ai, io)
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Any news?", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(minutes=1)).astimezone(UTC)))
    run(ai, io, now=MON_10 + timedelta(minutes=2))
    assert len([s for s, _ in io.selfmail if s.startswith("[AUTOPILOT-WARN]")]) == 1 and api.calls == []


def test_a_schema_miss_is_retried_once_then_goes_to_the_operator(ai):
    answers = iter([{"hello": 1}, D("ASK_FACTS", GOOD)])
    api, io = setup(ai, script=lambda f, q: next(answers))
    assert run(ai, io).get("ai_scheduled") == 1 and len(api.calls) == 2
    api2, io2 = setup(ai, script=lambda f, q: {"hello": 1}, street="9 Demo Ct", uid=4)
    assert run(ai, io2).get("ai_fallback") == 1 and len(api2.calls) == 2 and io2.sent == []


def test_the_assign_line_goes_out_when_asked_and_is_refused_when_nobody_asked(ai):
    line = lambda f, q: D("SEND_PRICE_FREE_REPLY", f"Hi Pat,\n\n{f['copy']['assign_line']} Is it vacant?", intent="ASKS_WHOLESALER_OR_ASSIGNMENT")      # noqa: E731
    api, io = setup(ai, "Are you a wholesaler? Will you assign?", line)
    assert run(ai, io).get("ai_scheduled") == 1 and failed_codes(ai) == []
    api2, io2 = setup(ai, "Yes it is available.", line, street="9 Demo Ct", uid=3)
    assert run(ai, io2).get("ai_queued") == 1 and failed_codes(ai) == ["V10"]


def test_a_validator_failure_queues_the_template_with_a_review_alert_and_never_a_draft_with_placeholders(ai):
    api, io = setup(ai, script=lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}. My max is $99,000."))
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and pending(ai) == {} and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "{OPENING}" not in item["body"] and "$99,000" not in item["body"] and "refused by validators" in " ".join(item["reasons"])
    (subj, body), = [m for m in io.selfmail if m[0].startswith("[REVIEW]")]
    assert "V4" in body and "DECISION JSON" in body and f"--approvals send {item['id']}" in body and STREET in subj


# ---------------------------------------------------------------------------------------------------------------------------------
# escalations
# ---------------------------------------------------------------------------------------------------------------------------------
def accept_script(number=70000, kind="seller_floor_or_counter", quote="will take $70,000"):
    return lambda f, q: D("ACCEPT_AND_ESCALATE", "", intent="STATES_THEIR_NUMBER", their_number=number, kind=kind, quote=quote)


def test_ready_to_sign_packet_prices_at_their_number_and_carries_the_class_break_facts(ai):
    api, io = setup(ai, "The seller will take $70,000. Please send the contract. My cell is 313-555-0142.", accept_script())
    partners = [{"to": "buyer@example.com", "state": "MI", "contact_name": "Sam Buyer", "company": "Sam Buyer LLC", "market": "Exampleville", "evidence": {"fit_score": 9}}]
    out = run(ai, io, partners=partners)
    assert out.get("ai_escalated") == 1 and io.sent == [] and pending(ai) == {}
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert subj == f"[READY-TO-SIGN] {STREET}, Exampleville MI: $70,000 (pool3)"
    for needle in ("The seller will take $70,000. Please send the contract.", "PRICE: $70,000", "ASK: $100,000", "ARV: $200,000", "REHAB: $40,000", "BUYER MAX: $100,000", "FEE IF ASSIGNED AT BUYER MAX: $30,000",
                   "21 Sample Rd $148,000 (2026-09, 0.4 mi)", "TERMS TO WRITE", "$500 refundable EMD under $150,000 or $1,000 at $150,000+", "within 3 business days of the Effective Date",
                   "10-business-day inspection contingency", "MI counter: 0 of 4", "engine.mi_deal_counter --record",
                   "TOP BUYERS ON FILE: Sam Buyer, Sam Buyer LLC (Exampleville)", ai.mod.HOLDING_REPLY):
        assert needle in text, needle
    assert "$92,000" not in text and "$70,000" in text                                                    # priced at THEIR number, never raised toward the ceiling
    assert "deposit after attorney review" not in text                                                    # the Dec 2026 deposit policy replaced it
    key = ai.hub.na.normalize_street(STREET)
    assert key in ai.hub.an.load_state()["ai_human_only"]
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Hello? Any word?", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(hours=1)).astimezone(UTC)))
    calls = len(api.calls)
    assert run(ai, io, now=MON_10 + timedelta(hours=1, minutes=5)).get("ai_queued") == 1 and len(api.calls) == calls


def test_a_seller_net_acceptance_is_grossed_up_in_the_packet(ai):
    api, io = setup(ai, "The seller needs to net $70,000.", accept_script(70000, "seller_net", "needs to net $70,000"))
    run(ai, io)
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert "$75,971" in subj and "a net of $70,000 grossed up for MI seller costs" in text and "FEE IF ASSIGNED AT BUYER MAX: $24,029" in text


@pytest.mark.parametrize("state,line", [("OH", "R.C. 5301.95"), ("IN", "This solicitation is not from a licensed real estate professional."), ("WI", "710.13"), ("AL", "8-42-2"), ("TX", "1101.0045")])
def test_ready_to_sign_carries_the_states_packet_line(ai, state, line):
    api, io = setup(ai, "The seller will take $70,000. Send the contract.", accept_script(), state=state, street="22 Sample Ave")
    run(ai, io)
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert line in text and "PACKET CHECK FAILED" not in text


def test_ready_to_sign_in_michigan_at_the_deal_limit_becomes_a_review_not_a_signature_packet(ai):
    from engine import mi_deal_counter
    for i in range(4):
        mi_deal_counter.record(f"deal {i}", kind="assignment")
    api, io = setup(ai, "The seller will take $70,000. Send the contract.", accept_script())
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and not [s for s, _ in io.selfmail if s.startswith("[READY-TO-SIGN]")]
    (subj, body), = [m for m in io.selfmail if m[0].startswith("[REVIEW]")]
    assert "principal-deal limit" in body


def test_a_call_request_gets_a_call_required_packet_with_phone_dnc_check_script_and_no_phone_in_any_reply(ai):
    api, io = setup(ai, "Can you call me to go over it? My cell is (313) 555-0142.", lambda f, q: D("ESCALATE_CALL_REQUIRED", "", intent="ASKS_FOR_CALL", call=True, questions=["can you call me"]))
    out = run(ai, io)
    assert out.get("ai_escalated") == 1 and io.sent == [] and pending(ai) == {}
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[CALL-REQUIRED]")]
    assert "(313) 555-0142" in text and "DNC CHECK: not on the internal do-not-contact list" in text and text.count("\n1. Open") == 1 and "5. Close" in text and "Can you call me" in text
    assert "732-555-0100" not in text
    run(ai, io, now=MON_10 + timedelta(minutes=40))
    assert io.sent == []
    st = ai.hub.na.load_state()
    st["do_not_contact"] = ["313-555-0142"]
    assert "ON YOUR DO-NOT-CONTACT LIST" in ai.mod.dnc_note("(313) 555-0142", st) and "ON YOUR" not in ai.mod.dnc_note("(313) 555-0199", st) and "no phone found" == ai.mod.dnc_note("")


def test_thin_deal_and_review_packets(ai):
    ls_item = {"numbers_sent": [85000, 92000], "asked_net_before": True}
    thin = lambda f, q: D("ESCALATE_THIN_DEAL", "", intent="STATES_THEIR_NUMBER", their_number=96000, kind="seller_floor_or_counter", quote="needs $96,000")    # noqa: E731
    seed(ai.hub, street=STREET)
    st = ai.hub.an.load_state()
    st["ai_ladder"] = {ai.hub.na.normalize_street(STREET): {"numbers_sent": [85000, 92000], "opening_sent": True, "best_final_sent": True}}
    ai.hub.an.save_state(st)
    api = rg.Scripted(thin)
    ai.set(api)
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "The seller needs $96,000.", subject=f"Re: {STREET}")]})
    io.item = {**ITEM, **ls_item}
    out = run(ai, io)
    assert out.get("ai_escalated") == 1
    (subj, body), = [m for m in io.selfmail if m[0].startswith("[THIN-DEAL]")]
    assert subj == f"[THIN-DEAL] {STREET}: their $96,000 (price-equivalent $96,000) vs ceiling $92,000; fee $4,000 if a buyer pays $100,000" and "nothing more goes by itself" in body
    api2, io2 = setup(ai, "A wholesaler has a contract on it.", lambda f, q: D("ESCALATE_REVIEW", "", confidence=0.8, reasoning="another wholesaler"), street="9 Demo Ct", uid=2)
    assert run(ai, io2).get("ai_escalated") == 1 and any(s.startswith("[REVIEW]") for s, _ in io2.selfmail) and io2.sent == []


def test_a_model_decision_with_low_confidence_becomes_a_review(ai):
    api, io = setup(ai, script=lambda f, q: D("ASK_FACTS", GOOD, confidence=0.5))
    assert run(ai, io).get("ai_queued") == 1 and io.sent == [] and any(s.startswith("[REVIEW]") for s, _ in io.selfmail) and failed_codes(ai) == ["V3"]


def buyer_io(ai_, text, uid, street="Detroit buyers"):
    seed(ai_.hub, to="sam@buyer.example.com", street=street, track="partner", company="Sam Buyer LLC", state="MI")
    return FakeIO(ai_.hub, {("pool3", "inbox"): [inb(ai_.hub, text, sender="sam@buyer.example.com", name="Sam Buyer", subject=f"Re: {street}", uid=uid)]})


def test_a_buyer_gets_a_buy_box_question_with_no_street_and_no_number(ai):
    ai.set(rg.Scripted(lambda f, q: D("BUYER_REPLY", "Hi Sam,\n\nThanks for the note. Which areas and price range do you buy in, what rehab level, and how fast can you close?", intent="BUYER_BUY_BOX", track="buyer_partner")))
    io = buyer_io(ai, "I buy in 48227.", 9)
    assert run(ai, io, queue=[]).get("ai_scheduled") == 1
    run(ai, io, queue=[], now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1 and "14 Example" not in io.sent[0][1].get_content() and "$" not in io.sent[0][1].get_content()


def test_a_buyer_reply_that_names_a_street_or_assigns_is_refused_by_the_copy_gate(ai):
    ai.set(rg.Scripted(lambda f, q: D("BUYER_REPLY", "Hi Sam,\n\nI have 14 Example St for your box.", track="buyer_partner")))
    io = buyer_io(ai, "I buy in 48228.", 10, street="Cleveland buyers")
    assert run(ai, io, queue=[]).get("ai_queued") == 1 and io.sent == [] and "V9" in failed_codes(ai)
    ai.set(rg.Scripted(lambda f, q: D("BUYER_REPLY", "Hi Sam,\n\nWe can assign a contract to you.", track="buyer_partner")))
    io2 = buyer_io(ai, "I buy in 48229.", 11, street="Akron buyers")
    assert run(ai, io2, queue=[]).get("ai_queued") == 1 and io2.sent == [] and "V9" in failed_codes(ai)


def test_the_buyer_thread_cannot_be_read_as_a_seller_thread(ai):
    ai.set(rg.Scripted(lambda f, q: D("ASK_FACTS", GOOD, track="seller_agent")))
    io = buyer_io(ai, "I buy in 48227.", 12)
    run(ai, io, queue=[])
    assert io.sent == [] and pending(ai) == {} and "V2" in failed_codes(ai)                              # ASK_FACTS is not an allowed action on a buyer thread
    ai.set(rg.Scripted(lambda f, q: D("BUYER_REPLY", "Hi Sam,\n\nWhich areas do you buy in?", track="seller_agent")))
    io2 = buyer_io(ai, "I buy in 48228.", 13, street="Toledo buyers")
    run(ai, io2, queue=[])
    assert io2.sent == [] and pending(ai) == {} and "V11" in failed_codes(ai)


def test_an_attachment_alerts_the_operator_and_routes_a_short_acknowledgement_like_any_other_reply(ai):
    from engine.auto_negotiator import Attachment
    seed(ai.hub, street=STREET)
    api = rg.Scripted(None)
    ai.set(api)
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "Attached is the seller's disclosure.", subject=f"Re: {STREET}", attachments=[Attachment("disclosure.pdf", "application/pdf", 90_000)])]})
    out = run(ai, io, queue=[{**ITEM}])
    assert out.get("ai_scheduled") == 1 and any(s.startswith("[ATTACHMENT]") for s, _ in io.selfmail) and api.calls == []
    (p,) = pending(ai).values()
    assert "going through the attachment" in p["body"]
    ai.hub.an.set_llm_mode("shadow")
    seed(ai.hub, street="9 Demo Ct")
    io2 = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "Attached.", subject="Re: 9 Demo Ct", uid=3, attachments=[Attachment("x.pdf", "application/pdf", 90_000)])]})
    assert run(ai, io2, queue=[]).get("ai_shadow") == 1 and io2.sent == []


# ---------------------------------------------------------------------------------------------------------------------------------
# send-time rechecks
# ---------------------------------------------------------------------------------------------------------------------------------
def test_a_newer_reply_replaces_the_pending_answer_and_one_that_lands_between_read_and_send_cancels_it(ai):
    api, io = setup(ai)
    run(ai, io)
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "One more thing: the seller prefers January.", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(minutes=10)).astimezone(UTC)))
    run(ai, io, now=MON_10 + timedelta(minutes=12))
    (p,) = pending(ai).values()                                                  # ONE pending answer per thread: it now answers their newest message
    assert io.sent == [] and p["message_id"] == "<m2@brokerage.example.com>"
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Wait, disregard that.", uid=3, subject=f"Re: {STREET}", when=(MON_10 + timedelta(minutes=20)).astimezone(UTC)))
    st = ai.hub.an.load_state()
    (pp,) = st["ai_pending"].values()
    pp["send_after"] = (MON_10 + timedelta(minutes=21)).astimezone(UTC).isoformat().replace("+00:00", "Z")
    ai.hub.an.save_state(st)
    out = {}
    idx = ai.hub.an.build_index(ai.hub.na.load_state(), [], [])
    ai.mod.send_due(MON_10 + timedelta(minutes=25), io=io, st=ai.hub.an.load_state(), st_main=ai.hub.na.load_state(), idx=idx, out=out)
    assert io.sent == [] and out.get("cancelled") == 1 and ai.hub.an.load_approvals()["items"]


def test_an_operator_answer_sent_by_hand_drops_the_scheduled_send(ai):
    api, io = setup(ai)
    run(ai, io)
    io.sent_msgs["pool3"] = [(MON_10.astimezone(UTC) + timedelta(minutes=5), ["agent@brokerage.example.com"], f"Re: {STREET}")]
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and pending(ai) == {}


def test_the_send_waits_for_the_window_and_never_goes_out_at_night(ai):
    api, io = setup(ai)
    run(ai, io)
    run(ai, io, now=MON_10.replace(hour=22, minute=0))
    assert io.sent == [] and pending(ai)
    run(ai, io, now=(MON_10 + timedelta(days=1)).replace(hour=8, minute=45))
    assert len(io.sent) == 1


def test_a_mode_change_after_scheduling_cancels_the_send_to_the_approval_queue(ai):
    api, io = setup(ai)
    run(ai, io)
    ai.hub.an.set_llm_mode("shadow")
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and pending(ai) == {} and ai.hub.an.load_approvals()["items"]
    assert "engine's mode changed" in " ".join(ai.hub.an.load_approvals()["items"][0]["reasons"])


def test_a_pending_draft_that_now_breaks_a_wall_is_cancelled_at_send_time(ai):
    api, io = setup(ai)
    run(ai, io)
    st = ai.hub.an.load_state()
    (p,) = st["ai_pending"].values()
    p["raw_body"] = "Hi Pat,\n\nProof of funds is attached."
    p["body"] = p["raw_body"]
    ai.hub.an.save_state(st)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and "refused at send time" in " ".join(ai.hub.an.load_approvals()["items"][0]["reasons"])


def test_the_claim_before_smtp_counts_a_turn_and_a_failed_send_rolls_the_claim_back_and_goes_to_the_operator(ai):
    ai.hub.an.set_llm_mode("priced_live")
    api, io = setup(ai, script=lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy written offer is {OPENING} cash and as-is."))
    run(ai, io)
    io.fail_send = True
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    st = ai.hub.an.load_state()
    key = ai.hub.na.normalize_street(STREET)
    assert io.sent == [] and not any(st.get("ai_turns", {}).values()) and not st.get("ai_ladder", {}).get(key, {}).get("numbers_sent") and not st.get("ai_last_send", {}).get(key)
    assert ai.hub.an.load_approvals()["items"] and "SMTP failed" in " ".join(ai.hub.an.load_approvals()["items"][0]["reasons"])      # a failed SMTP is never retried blindly
    api2, io2 = setup(ai, script=lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy written offer is {OPENING} cash and as-is."), street="9 Demo Ct", uid=8)
    run(ai, io2)
    run(ai, io2, now=MON_10 + timedelta(minutes=30))
    st = ai.hub.an.load_state()
    key2 = ai.hub.na.normalize_street("9 Demo Ct")
    assert st["ai_turns"][key2] == 1 and st["ai_ladder"][key2]["numbers_sent"] == [85000] and st["ai_last_send"][key2]


def test_a_bounce_braked_mailbox_may_still_answer_a_live_thread_but_a_google_block_may_not(ai):
    api, io = setup(ai, mailbox="pool2")
    na = ai.hub.na
    orig = na.pause_active
    na.pause_active = lambda st_, now, acct=None: {"why": "hard bounces 1/19 (5.3%) in 7 days is over 4%"}
    try:
        run(ai, io)
        run(ai, io, now=MON_10 + timedelta(minutes=30))
        assert len(io.sent) == 1
        api2, io2 = setup(ai, mailbox="pool2", street="9 Elm St", uid=7)
        na.pause_active = lambda st_, now, acct=None: {"why": "Gmail block 5.7.1 unsolicited: paused 7 days"}
        run(ai, io2)
        run(ai, io2, now=MON_10 + timedelta(minutes=30))
        assert io2.sent == []
    finally:
        na.pause_active = orig


def test_blocked_states_never_get_a_send(ai):
    api, io = setup(ai, state="NJ")
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == []


def test_a_backup_reply_schedules_one_code_written_seven_day_checkin_that_goes_out_once_only_if_nobody_wrote(ai):
    api, io = setup(ai, "It is under contract right now.", lambda f, q: D("OFFER_BACKUP", "Hi Pat,\n\nThanks for letting me know. I'd be glad to be the backup if it falls through.", intent="UNDER_CONTRACT_OR_PENDING"))
    run(ai, io)
    (fu,) = ai.hub.an.load_state()["ai_followups"].values()
    due = ai.hub.na.parse_iso(fu["due"]).astimezone(ET)
    assert (due.date() - MON_10.date()).days == 7 and (due.hour, due.minute) == (10, 30)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1
    out = run(ai, io, now=MON_10 + timedelta(days=7, hours=1))
    assert out.get("ai_followups") == 1 and len(io.sent) == 2 and "Checking back" in io.sent[1][1].get_content() and "$" not in io.sent[1][1].get_content()
    run(ai, io, now=MON_10 + timedelta(days=8))
    assert len(io.sent) == 2 and not ai.hub.an.load_state()["ai_followups"]


def test_the_backup_checkin_is_dropped_when_the_agent_wrote_again_first(ai):
    api, io = setup(ai, "It is under contract right now.", lambda f, q: D("OFFER_BACKUP", "Hi Pat,\n\nThanks for letting me know. I'd be glad to be the backup.", intent="UNDER_CONTRACT_OR_PENDING"))
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Update: it fell through, it is available.", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(days=3)).astimezone(UTC)))
    n = len(io.sent)
    run(ai, io, now=MON_10 + timedelta(days=7, hours=1))
    assert not any("Checking back" in m.get_content() for _, m in io.sent[n:])


def test_the_evening_digest_goes_once_a_day_after_645pm(ai):
    api, io = setup(ai)
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert not [s for s, _ in io.selfmail if s.startswith("[AI-DIGEST]")]
    evening = MON_10.replace(hour=18, minute=50)
    assert run(ai, io, now=evening).get("digest") == 1
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[AI-DIGEST]")]
    assert "PROGRESSED" in text and "API spend today" in text and "sent 1" in text and "Mode: price_free_live" in text
    assert run(ai, io, now=evening + timedelta(minutes=10)).get("digest") is None


def test_the_module_defaults_are_the_safe_ones():
    from engine import ai_negotiator as m
    assert m.EXPOSE_NUMBERS_TO_MODEL is False and m.STRICT_DIGITS is False and m.EFFORT == "medium" and m.MAX_TOKENS == 3000 and m.SYSTEM_TTL == "1h" and m.LLM_MODEL == "claude-sonnet-5-5"
    assert (m.OPEN_GAP, m.CEIL_GAP, m.ROUND_TO) == (15_000, 8_000, 500) and m.BUYER_MAX_ARV_RATIO == 0.70 and m.LOWBALL_FLOOR == 0.50 and m.MAX_OPEN_TO_ASK == 0.90 and m.MIN_COMPS == 3
    assert m.PRICED_AUTO_STATES == {"MI", "OH", "IN", "TN"} and m.PRICE_FREE_AUTO_STATES == {"TX", "AL", "WI", "MS", "NC"} and m.MIN_CONFIDENCE == 0.70 and m.MAX_NUMBERS_PER_THREAD == 2


def test_the_send_time_pace_recheck_cancels_a_pending_draft_that_now_sits_inside_the_four_hour_gap(ai):
    api, io = setup(ai)
    run(ai, io)
    st = ai.hub.an.load_state()
    key = ai.hub.na.normalize_street(STREET)
    st["ai_last_send"] = {key: ai.hub.na.utc_iso(MON_10 + timedelta(minutes=20))}
    ai.hub.an.save_state(st)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and pending(ai) == {} and "less than 4 hours" in " ".join(ai.hub.an.load_approvals()["items"][0]["reasons"])


# ---------------------------------------------------------------------------------------------------------------------------------
# 2026-11-28 (operator): the numbers stay out of the model's payload; every escalation / review leaves ONE approvals row and ONE packet e-mail
# ---------------------------------------------------------------------------------------------------------------------------------
HIDDEN_KEYS = {"buyer_max", "opening", "ceiling", "arv", "arv_low", "arv_high", "rehab", "rehab_all_in", "cash_buyer_max", "operator_ceiling", "last_number_sent"}


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


def test_the_flag_that_hides_our_numbers_from_the_model_is_off_by_default_and_the_live_payload_has_neither_their_keys_nor_their_values(ai, monkeypatch):
    from engine import ai_negotiator as live
    assert live.EXPOSE_NUMBERS_TO_MODEL is False                                          # the module default, read without the fixture's patch
    item = {"arv": 237000, "rehab_all_in": 41000, "cash_buyer_max": 123456, "operator_ceiling": 97500, "ask": 111000, "numbers_sent": [88500]}
    api, io = setup(ai, "Yes it is available. Make me an offer.", item=item)
    run(ai, io)
    assert len(api.calls) == 1
    req = api.calls[0]
    text = req["messages"][0]["content"]
    facts = json.loads(text.split("DEAL_FACTS:\n", 1)[1].split("\n\nTHREAD", 1)[0])
    assert not HIDDEN_KEYS & set(_keys(facts)) and not HIDDEN_KEYS & set(_keys(req))                    # no key, at any depth, anywhere in the request
    lad = ai.mod.price_ladder(ai.mod.ladder_inputs({**ITEM, **item}, "MI"))
    blob = json.dumps(req)
    for number in (237000, 41000, 123456, 97500, lad.buyer_max, lad.opening, lad.ceiling, 88500):
        assert str(number) not in blob, number
    assert facts["pricing"]["numbers_allowed"] and facts["pricing"]["number_sent_before"] is True
    monkeypatch.setattr(ai.mod, "EXPOSE_NUMBERS_TO_MODEL", True)
    c = ctx_for(ai, item=item)
    shown, _, _ = ai.mod.build_deal_facts(c)
    assert {"buyer_max", "opening", "ceiling", "rehab"} <= set(shown["pricing"])                      # the toggle still gives the spec's DEAL_FACTS


def row_for(ai_, scenario=None):
    rows = ai_.hub.an.load_approvals()["items"]
    return [r for r in rows if scenario is None or r["scenario"] == scenario]


def test_a_model_review_leaves_one_review_row_with_the_fallback_draft_and_one_packet_and_the_cli_handles_it(ai, monkeypatch, capsys):
    from test_auto_negotiator import cli
    api, io = setup(ai, "The seller wants $96,000 for this one.", lambda f, q: D("ESCALATE_REVIEW", "", confidence=0.8, reasoning="unclear whose number this is"))
    assert run(ai, io).get("ai_escalated") == 1
    (r,) = row_for(ai)
    assert r["scenario"] == "REVIEW" and r["kind"] == "review" and r["status"] == "pending" and "The seller wants $96,000" in r["their"] and "decision" in r["llm"] and "ESCALATE_REVIEW" in r["llm"]["decision"]
    assert "thank you for the number" in r["body"].lower() and r["body"].startswith("Hi Pat,")                            # the deterministic PRICE_FLOOR template, never the model's text
    packets = [m for m in io.selfmail if m[0].startswith("[REVIEW]")]
    assert len(packets) == 1 and not [m for m in io.selfmail if m[0].startswith("[APPROVE-REPLY")]       # one packet e-mail, one row, no second alert
    assert f"--approvals send {r['id']}" in packets[0][1] and "DECISION JSON" in packets[0][1]
    assert cli(ai.hub, monkeypatch, io, "--approvals", "reject", str(r["id"])) == 0 and row_for(ai)[0]["status"] == "rejected"


def test_a_review_without_any_deterministic_draft_is_an_empty_row_the_operator_can_edit_and_send_refuses_it(ai, monkeypatch, capsys):
    from test_auto_negotiator import cli
    # a REVIEW whose scenario has no template: a courtesy close of more than 25 characters reaches the model, which asks for a review
    api, io = setup(ai, "Thank you so much for the update, I appreciate it. Have a great week!", lambda f, q: D("ESCALATE_REVIEW", "", confidence=0.8), street="9 Demo Ct", uid=4)
    assert run(ai, io).get("ai_escalated") == 1
    (r,) = [x for x in row_for(ai, "REVIEW") if x["street"] == "9 Demo Ct"]
    assert r["body"] == "" and r["status"] == "pending"
    assert f"has NO draft" in [m for m in io.selfmail if m[0].startswith("[REVIEW]") and "9 Demo Ct" in m[0]][0][1]
    with pytest.raises(SystemExit) as e:
        cli(ai.hub, monkeypatch, io, "--approvals", "send", str(r["id"]))
    assert "no reply drafted" in str(e.value)
    assert cli(ai.hub, monkeypatch, io, "--approvals", "edit", str(r["id"])) == 0 and (ai.hub.na.DROPS / "approvals" / f"{r['id']}.txt").read_text() == ""
    bf = ai.tmp / "body.txt"
    bf.write_text("Hi Pat,\n\nThanks for the update.")
    assert cli(ai.hub, monkeypatch, io, "--approvals", "edit", str(r["id"]), "--body-file", str(bf)) == 0
    assert "Thanks for the update." in [x for x in row_for(ai, "REVIEW") if x["id"] == r["id"]][0]["body"]
    assert cli(ai.hub, monkeypatch, io, "--approvals", "reprocess", str(r["id"])) == 0 and [x for x in row_for(ai) if x["id"] == r["id"]][0]["status"] == "superseded"


def test_a_validator_failure_with_no_usable_draft_leaves_a_review_row_and_one_packet(ai):
    api, io = setup(ai, "The seller wants $96,000 net.", lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy offer is {OPENING}. My max is $99,000."))
    assert run(ai, io).get("ai_queued") == 1
    (r,) = row_for(ai)
    assert r["scenario"] == "REVIEW" and r["kind"] == "review" and "$99,000" not in r["body"] and "{OPENING}" not in r["body"] and "V4" in r["llm"]["decision"]
    assert len([m for m in io.selfmail if m[0].startswith("[REVIEW]")]) == 1 and not [m for m in io.selfmail if m[0].startswith("[APPROVE-REPLY")]


@pytest.mark.parametrize("tag,script,text", [
    ("READY-TO-SIGN", lambda f, q: D("ACCEPT_AND_ESCALATE", "", intent="STATES_THEIR_NUMBER", their_number=70000, kind="seller_floor_or_counter", quote="will take $70,000"), "The seller will take $70,000."),
    ("CALL-REQUIRED", lambda f, q: D("ESCALATE_CALL_REQUIRED", "", intent="ASKS_FOR_CALL", call=True), "Can you call me? My cell is (313) 555-0142."),
])
def test_ready_to_sign_and_call_required_leave_one_draftless_escalation_row_that_reject_acknowledges(ai, monkeypatch, tag, script, text):
    from test_auto_negotiator import cli
    api, io = setup(ai, text, script)
    assert run(ai, io).get("ai_escalated") == 1
    (r,) = row_for(ai)
    assert r["scenario"] == tag and r["kind"] == "escalation" and r["body"] == "" and r["status"] == "pending" and r["message_id"] == "<m1@brokerage.example.com>"
    packets = [m for m in io.selfmail if m[0].startswith(f"[{tag}]")]
    assert len(packets) == 1 and not [m for m in io.selfmail if m[0].startswith("[APPROVE-REPLY")] and f"--approvals reject {r['id']}" in packets[0][1]
    with pytest.raises(SystemExit) as e:
        cli(ai.hub, monkeypatch, io, "--approvals", "send", str(r["id"]))
    assert "is an escalation" in str(e.value) and io.sent == []
    assert cli(ai.hub, monkeypatch, io, "--approvals", "reject", str(r["id"])) == 0
    assert row_for(ai)[0]["status"] == "rejected" and row_for(ai)[0]["note"] == "acknowledged by the operator"


def test_a_thin_deal_leaves_an_escalation_row_and_a_second_pass_never_doubles_the_row_or_the_packet(ai):
    seed(ai.hub, street=STREET)
    st = ai.hub.an.load_state()
    st["ai_ladder"] = {ai.hub.na.normalize_street(STREET): {"numbers_sent": [85000, 92000], "opening_sent": True, "best_final_sent": True}}
    ai.hub.an.save_state(st)
    ai.set(rg.Scripted(lambda f, q: D("ESCALATE_THIN_DEAL", "", intent="STATES_THEIR_NUMBER", their_number=96000, kind="seller_floor_or_counter", quote="needs $96,000")))
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "The seller needs $96,000.", subject=f"Re: {STREET}")]})
    io.item = {**ITEM, "numbers_sent": [85000, 92000], "asked_net_before": True}
    assert run(ai, io).get("ai_escalated") == 1
    (r,) = row_for(ai)
    assert r["scenario"] == "THIN-DEAL" and r["kind"] == "escalation"
    # the same message read again (a second poller, a lost processed list): the row exists, so no second row and no second packet
    st = ai.hub.an.load_state()
    st["processed"] = []
    st["ai_human_only"] = {}
    ai.hub.an.save_state(st)
    run(ai, io, now=MON_10 + timedelta(minutes=1))
    assert len(row_for(ai)) == 1 and len([m for m in io.selfmail if m[0].startswith("[THIN-DEAL]")]) == 1
    assert "escalation_deduped" in [e["action"] for e in events(ai)]


def test_a_superseded_review_row_can_be_raised_again_after_reprocess(ai, monkeypatch):
    from test_auto_negotiator import cli
    api, io = setup(ai, "The seller wants $96,000.", lambda f, q: D("ESCALATE_REVIEW", "", confidence=0.8))
    run(ai, io)
    (r,) = row_for(ai)
    assert cli(ai.hub, monkeypatch, io, "--approvals", "reprocess", str(r["id"])) == 0
    run(ai, io, now=MON_10 + timedelta(minutes=1))
    assert [x["status"] for x in row_for(ai)] == ["superseded", "pending"]


def test_the_negotiator_has_one_send_path_and_gives_the_model_no_tools_and_no_phone_path():
    import inspect
    from engine import ai_negotiator
    src = inspect.getsource(ai_negotiator)
    assert "io.send(" not in src and "smtplib" not in src and ".send_smtp" not in src
    assert "tools=" not in src.replace("tools=None", "") and "tool_choice" not in src and "temperature" not in src and "top_p" not in src and "budget_tokens" not in src
    assert src.count("an.send_reply(") == 2                                                              # the reply and the 7-day check-in, both through every gate
    assert "allow_phone=True" not in src and "phone_ok=True" not in src


# ---------------------------------------------------------------------------------------------------------------------------------
# the control file, the CLI, scheduled manual replies
# ---------------------------------------------------------------------------------------------------------------------------------
def test_llm_mode_defaults_to_shadow_and_round_trips_without_touching_the_mode(ai, hub):
    from engine import auto_negotiator as an
    na = hub.na
    na.atomic_write_json(an.control_path(), {"enabled": True, "mode": "full_autonomous"})
    assert an.control()["llm_mode"] == "shadow" and an.control()["llm_mode_set"] is False
    for m in ("off", "price_free_live", "priced_live", "shadow"):
        assert an.set_llm_mode(m)["llm_mode"] == m and an.control()["llm_mode"] == m and an.control()["mode"] == "full_autonomous"
    an.set_llm_mode("priced_live")
    an.set_mode("live")
    assert an.control()["llm_mode"] == "priced_live" and an.control()["mode"] == "live"                  # set_mode keeps the llm_mode
    na.atomic_write_json(an.control_path(), {"mode": "full_autonomous", "llm_mode": "yolo"})
    assert an.control()["llm_mode"] == "shadow"
    with pytest.raises(ValueError):
        an.set_llm_mode("yolo")


def test_llm_mode_off_skips_the_engine_so_the_template_waits_like_shadow_mode(ai):
    ai.hub.an.set_llm_mode("off")
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("queued_shadow") == 1 and api.calls == [] and io.sent == [] and not ai.mod.available()


def test_the_cli_llm_mode_command(ai, monkeypatch, capsys):
    mh = ai.hub.mh
    assert mh.main(["--llm-mode", "status"]) == 0 and "PRICE-FREE LIVE" in capsys.readouterr().out
    assert mh.main(["--llm-mode", "shadow"]) == 0 and ai.hub.an.control()["llm_mode"] == "shadow"
    assert mh.main(["--llm-mode", "priced_live"]) == 0 and ai.hub.an.control()["llm_mode"] == "priced_live"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert mh.main(["--llm-mode", "price_free_live"]) == 1 and ai.hub.an.control()["llm_mode"] == "priced_live"           # live modes need the key
    assert mh.main(["--llm-mode", "off"]) == 0 and ai.hub.an.control()["llm_mode"] == "off"
    ai.hub.an.set_mode("shadow_approval")
    assert mh.main(["--llm-mode", "shadow"]) == 0 and "runs only while the control mode is full_autonomous" in capsys.readouterr().out
    assert KEY not in capsys.readouterr().out


def test_the_cli_refuses_full_autonomous_without_a_key_or_when_the_live_check_fails_and_maps_it_to_price_free_live(ai, monkeypatch, capsys):
    ai.hub.an.set_mode("shadow_approval")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 1 and ai.hub.an.control()["mode"] == "shadow_approval"
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    bad = (401, {}, json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}).encode())
    monkeypatch.setattr(ac, "https_transport", lambda *a, **k: bad)
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 1 and ai.hub.an.control()["mode"] == "shadow_approval"
    assert KEY not in capsys.readouterr().out
    seen = []

    def ok(url, headers, body, timeout):
        seen.append(json.loads(body))
        return 200, {}, json.dumps({"type": "message", "model": ac.SONNET, "stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 20, "output_tokens": 4}}).encode()
    monkeypatch.setattr(ac, "https_transport", ok)
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 0 and seen[0]["model"] == ac.SONNET
    assert ai.hub.an.control()["mode"] == "full_autonomous" and ai.hub.an.control()["llm_mode"] == "price_free_live"
    ai.hub.an.set_mode("shadow_approval")
    ai.hub.an.set_llm_mode("shadow")                                                                  # an explicit choice is never overwritten
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 0 and ai.hub.an.control()["llm_mode"] == "shadow"


def test_reprocess_puts_a_queued_message_back_through_the_engine(ai):
    ai.hub.an.set_llm_mode("shadow")
    api, io = setup(ai)
    run(ai, io)
    (item,) = ai.hub.an.load_approvals()["items"]
    assert ai.hub.mh.main(["--approvals", "reprocess", str(item["id"])]) == 0
    assert ai.hub.an.load_approvals()["items"][0]["status"] == "superseded" and item["message_id"] not in ai.hub.an.load_state()["processed"]
    ai.hub.an.set_llm_mode("price_free_live")
    assert run(ai, io).get("ai_scheduled") == 1


def sched_setup(ai_, mailbox="pool2"):
    seed(ai_.hub, to="mira@iconrex.example.com", street="2545 Fullerton St", account=mailbox, state="MI")
    m = inb(ai_.hub, "Yes it is back on the market. Happy to schedule a walkthrough next week.", sender="mira@iconrex.example.com", name="Mira N", mailbox=mailbox, uid=17628,
            subject="Re: 2545 Fullerton St", when=datetime(2026, 11, 27, 20, 0, tzinfo=ET).astimezone(UTC))
    return m, FakeIO(ai_.hub, {(mailbox, "inbox"): [m]})


def test_a_scheduled_manual_reply_waits_for_its_time_then_goes_out_once_from_the_owning_mailbox(ai):
    ai.hub.an.set_mode("shadow_approval")
    m, io = sched_setup(ai)
    body = ai.hub.mh.finalize_body("Hi Mira,\n\nYes, a 5-minute video walkthrough Tuesday or Wednesday works.", state="MI", account=io.account("pool2"))
    when = datetime(2026, 11, 28, 8, 5, tzinfo=ET)
    entry = ai.hub.an.schedule_reply(m, body, when.astimezone(UTC))
    assert entry["id"] == 1 and ai.hub.an.schedule_reply(m, body, when.astimezone(UTC))["id"] == 1
    early = ai.hub.an.run_once(datetime(2026, 11, 28, 7, 0, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io.sent == [] and early["scheduled_sent"] == 0
    out = ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert out["scheduled_sent"] == 1 and len(io.sent) == 1 and io.sent[0][0] == "pool2" and [s for s, _ in io.selfmail if s.startswith("[SCHEDULED-SENT]")]
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 20, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert len(io.sent) == 1 and ai.hub.an.load_state()["scheduled"] == []


def test_a_scheduled_reply_is_held_when_the_agent_wrote_again_first_and_never_slips_past_do_not_contact(ai):
    ai.hub.an.set_mode("shadow_approval")
    m, io = sched_setup(ai)
    sig = "\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Test Way, Edison, NJ 08817\nIf you'd rather not hear from me, reply \"no more\"."
    ai.hub.an.schedule_reply(m, "Hi Mira,\n\nYes please." + sig, datetime(2026, 11, 28, 8, 5, tzinfo=ET).astimezone(UTC))
    io.mail[("pool2", "inbox")].append(inb(ai.hub, "Sorry, new info: the seller changed the terms.", sender="mira@iconrex.example.com", mailbox="pool2", uid=17630, subject="Re: 2545 Fullerton St",
                                           when=datetime(2026, 11, 28, 7, 30, tzinfo=ET).astimezone(UTC)))
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io.sent == [] and [s for s, _ in io.selfmail if s.startswith("[SCHEDULED-HELD]")]
    m2, io2 = sched_setup(ai)
    ai.hub.an.schedule_reply(m2, "Hi Mira,\n\nYes." + sig, datetime(2026, 11, 28, 8, 5, tzinfo=ET).astimezone(UTC))
    st = ai.hub.na.load_state()
    st["do_not_contact"] = ["@iconrex.example.com"]
    ai.hub.na.save_state(st)
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io2, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io2.sent == []


def test_modes_round_trip_and_full_autonomous_is_a_real_mode(ai):
    assert ai.hub.an.control()["mode"] == "full_autonomous"
    for mode in ("live", "shadow_approval", "full_autonomous"):
        assert ai.hub.an.set_mode(mode)["mode"] == mode and ai.hub.an.control()["mode"] == mode
    with pytest.raises(ValueError):
        ai.hub.an.set_mode("yolo")


def test_the_send_gate_itself_refuses_a_phone_number_in_an_automatic_reply_unless_the_code_allowed_it(ai):
    seed(ai.hub)
    st = ai.hub.na.load_state()
    idx = ai.hub.an.build_index(st, [], [])
    io = FakeIO(ai.hub, {})
    m = inb(ai.hub, "Yes available.", subject=f"Re: {STREET}")
    body = ai.hub.an.with_footer("Hi Pat,\n\nThanks. Call me on 313-555-0142 whenever.", state="MI", account=io.account("pool3"))
    res = ai.hub.an.send_reply(m, body, io=io, st=st, idx=idx, now=MON_10, auto=True, dry_run=True, state="MI")
    assert not res.ok and any("phone number" in p for p in res.problems)


# -- 2026-11-29: owner-occupied sellers (DEAL_FACTS.listing.owner_occupied + the one-time move-out question) -----------------------------------
OWNER_RAW = {"audit": {"raw": {"details": [{"category": "Private Data", "text": ["Occupant Type: Owner", "Possession: At Close"]}]}}}
TENANT_RAW = {"audit": {"raw": {"details": [{"category": "Private Data", "text": ["Occupant Type: Tenant"]}]}}}


def test_deal_facts_say_when_the_seller_lives_there_and_only_then(ai):
    _, owner, _ = facts_for(ai, item=OWNER_RAW)
    assert owner["listing"]["owner_occupied"] is True and owner["listing"]["occupancy"] == "owner_occupied"
    _, tenant, _ = facts_for(ai, item=TENANT_RAW)
    assert tenant["listing"]["owner_occupied"] is False and tenant["listing"]["occupancy"] != "owner_occupied"
    _, plain, _ = facts_for(ai)
    assert plain["listing"]["owner_occupied"] is False
    _, flagged, _ = facts_for(ai, item={"owner_occupied": True})
    assert flagged["listing"]["owner_occupied"] is True                                                    # the operator's own flag works too


def test_the_owner_occupied_flag_adds_no_number_to_what_the_model_sees(ai):
    _, owner, _ = facts_for(ai, item=OWNER_RAW)
    _, plain, _ = facts_for(ai)
    strip = lambda f: {k: v for k, v in f.items() if k not in ("listing", "thread_key")}                    # noqa: E731
    assert strip(owner) == strip(plain)
    assert set(owner["listing"]) - set(plain["listing"]) == set()                                           # the same keys: only the values differ
    for secret in ("200000", "40000", "85000", "92000"):
        assert secret not in json.dumps(owner)


def test_the_prompt_addendum_asks_once_about_move_out_timing_and_the_spec_text_is_untouched(ai):
    sp = spec.SYSTEM_PROMPT
    assert "listing.owner_occupied is true" in sp and "move-out or possession timing" in sp and "Do not ask again" in sp
    assert sp.endswith("do not guess.") and sp == spec.SPEC_SYSTEM_PROMPT + "\n\n" + spec.PROMPT_ADDENDUM        # the operator's verbatim spec is unchanged
    assert "owner_occupied" not in spec.SPEC_SYSTEM_PROMPT


# -- 2026-11-29: the contract + statutory packet that rides with every [READY-TO-SIGN] ---------------------------------------------------------
def test_ready_to_sign_builds_the_packet_and_puts_its_summary_in_the_email_without_leaking_the_ceiling(ai):
    api, io = setup(ai, "The seller will take $70,000. Please send the contract.", accept_script())
    run(ai, io)
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert "PACKET BUILT (drafts only, nothing signed or sent)" in text and "psa_draft.md" in text and "disclosure_MI.md: deliver it to the seller BEFORE" in text
    assert "Net if assigned" in text and "no-LLC double close" in text and "$92,000" not in text and io.sent == []             # nothing was sent to the seller
    folders = list((ai.tmp / "rts").iterdir())
    assert len(folders) == 1 and {f.name for f in folders[0].iterdir()} == {"psa_draft.md", "disclosure_MI.md", "analysis.md", "summary.txt"}
    assert "$70,000" in (folders[0] / "psa_draft.md").read_text() and "NOT SIGNED" in (folders[0] / "psa_draft.md").read_text()


def test_a_packet_that_cannot_be_built_never_stops_the_alert(ai, monkeypatch):
    import contract_packet_builder as cpb
    monkeypatch.setattr(cpb, "build_packet", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    api, io = setup(ai, "The seller will take $70,000. Please send the contract.", accept_script())
    out = run(ai, io)
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert out.get("ai_escalated") == 1 and "PACKET NOT BUILT (OSError)" in text and "PRICE: $70,000" in text


def test_an_owner_occupied_accept_tells_the_operator_to_agree_the_move_out_timing(ai):
    api, io = setup(ai, "The seller will take $70,000. Please send the contract.", accept_script(), item=OWNER_RAW)
    run(ai, io)
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert "The seller lives there: agree the move-out timing before you sign." in text
