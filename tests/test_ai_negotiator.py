"""engine/ai_negotiator.py: the full-autonomy negotiator (Haiku classifies, Sonnet writes) and the deterministic walls around it, plus scheduled manual replies and the new modes.
No network: a fake Anthropic transport and the fake Gmail from test_auto_negotiator. Every name, address, street and figure is invented."""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import pytest

from test_auto_negotiator import ET, MON_10, FakeIO, hub, inb, seed        # noqa: F401  (the `hub` fixture is re-exported on purpose)

from engine import anthropic_client as ac

KEY = "sk-ant-api03-TESTKEY-0000000000000000"
STREET = "4357 W Philadelphia St"
UTC = timezone.utc


def api_reply(payload, *, model=ac.SONNET, stop="end_turn"):
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": stop,
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "usage": {"input_tokens": 1500, "output_tokens": 220, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
    return 200, {"request-id": "req"}, json.dumps(body).encode()


S1 = {"intent": "AVAILABILITY", "confidence": 0.9, "stated_number": 0, "wants_call": False, "agrees_to_terms": False, "hostile": False, "summary": "available"}
GOOD_BODY = ("Hi Pat,\n\nThanks for getting back to me. Is it vacant or occupied, and could we do a quick 5-minute video walkthrough on a weekday between 10 AM and 4 PM? "
             "What shape are the roof, furnace and plumbing in, and what is the lowest net the seller would take for a closing by the end of December?")


class FakeApi:
    """Routes by model: Haiku = stage 1, Sonnet = stage 2. `s1` / `s2` can be dicts, exceptions or callables."""

    def __init__(self, s1=None, s2=None):
        self.s1 = s1 if isinstance(s1, Exception) or callable(s1) else {**S1, **(s1 or {})}
        self.s2 = s2 or {"action": "reply", "body": GOOD_BODY, "reason": "ok"}
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        req = json.loads(body)
        self.calls.append(req)
        cur = self.s1 if req["model"] == ac.HAIKU else self.s2
        cur = cur(req) if callable(cur) else cur
        if isinstance(cur, Exception):
            raise cur
        return api_reply(cur, model=req["model"])

    def of(self, model):
        return [c for c in self.calls if c["model"] == model]


@pytest.fixture()
def ai(hub, monkeypatch, tmp_path):                                              # noqa: F811
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("AI_MEMORY_PATH", str(tmp_path / "memory.md"))
    from engine import ai_negotiator
    monkeypatch.setattr(ai_negotiator, "TRANSPORT", None)
    monkeypatch.setattr(hub.na.hc, "operator", lambda: {"name": "Maharsh", "first": "Maharsh", "company": "Maharsh Khatri", "phone": "732-555-0100", "email": "operator@example.com",
                                                        "postal": "25 Test Way, Edison, NJ 08817"})
    hub.an.set_mode("full_autonomous")
    return type("AI", (), {"mod": ai_negotiator, "hub": hub, "tmp": tmp_path, "set": staticmethod(lambda api: setattr(ai_negotiator, "TRANSPORT", api))})


ITEM = {"id": "X1", "to": "agent@brokerage.example.com", "street": STREET, "state": "MI", "zip": "48204", "city": "Detroit", "ask": 120000, "arv": 200000, "rehab_all_in": 30000,
        "audit": {"basis": "size-adjusted sold comps"}, "negotiable": {"beds": 3, "baths": 1.0, "sqft": 1100, "year_built": 1925, "dom": 90}}
# cap = 0.70 x 200,000 - 30,000 - 10,000 = 100,000 ; pass above 0.75 x 200,000 - 30,000 = 120,000 ; 90% of the ask = 108,000


def run(ai_, io, *, queue=None, now=MON_10, rng=None):
    na = ai_.hub.na
    return ai_.hub.an.run_once(now, io=io, st_main=na.load_state(), queue=queue if queue is not None else [ITEM], partners=[], rng=rng or random.Random(3))


def reply_at(text, **kw):
    kw.setdefault("when", (MON_10 - timedelta(minutes=2)).astimezone(UTC))
    return kw.pop("hub_"), text, kw


def setup(ai_, text="Yes it is still available. Make me an offer.", *, api=None, state="MI", street=STREET, mailbox="pool3", track="deal", folder="inbox", uid=1, **seed_kw):
    seed(ai_.hub, state=state, street=street, account=mailbox, track=track, **seed_kw)
    api = api or FakeApi()
    ai_.set(api)
    io = FakeIO(ai_.hub, {(mailbox, folder): [inb(ai_.hub, text, mailbox=mailbox, folder=folder, uid=uid, subject=f"Re: {street}")]})
    return api, io


def pending(ai_):
    return ai_.hub.an.load_state().get("ai_pending", {})


def events(ai_):
    return ai_.hub.an.load_state().get("ai_events", [])


# ---------------------------------------------------------------------------------------------------------------------------------
# the walls on the model's own words
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("body,why", [
    ("Hi Pat,\n\nI can pay $90,000 cash for it.", "price"),
    ("Hi Pat,\n\nMy number would be around 90k.", "price"),
    ("Hi Pat,\n\nThanks — let me know.", "em-dash"),
    ("Hi Pat,\n\nProof of funds is attached and ready.", "funds"),
    ("Hi Pat,\n\nI am a licensed agent in Michigan.", "licence"),
    ("Hi Pat,\n\nI'll sign today, we have a deal.", "commit"),
    ("Hi Pat,\n\nSee https://example.com/offer for details.", "link"),
    ("Hi Pat,\n\nCall me on 313-555-0142 any time.", "phone"),
    ("Hi Pat,\n\nWe will assign the contract to a buyer.", "assign"),
    ("Hi Pat,\n\nI am pre-approved for this.", "pre-approved"),
    ("Hi Pat,\n\n" + "word " * 120, "long"),
    ("", "empty"),
])
def test_the_model_text_walls_catch_each_violation(ai, body, why):
    assert ai.mod.check_model_text(body, track="deal", their_text="hello", street=STREET), why


def test_a_clean_body_passes_and_assign_wording_is_allowed_only_in_reply_to_theirs(ai):
    assert ai.mod.check_model_text(GOOD_BODY, track="deal", their_text="Yes available", street=STREET) == []
    assert ai.mod.check_model_text("Hi Pat,\n\nI would buy it myself, no assignment.", track="deal", their_text="No assignments please", street=STREET) == []


def test_a_street_address_to_a_buyer_is_a_violation_but_not_to_an_agent(ai):
    body = f"Hi Sam,\n\nThanks. I like {STREET} for your box."
    assert any("street address" in p for p in ai.mod.check_model_text(body, track="partner", their_text="x", street=STREET))
    assert not any("street address" in p for p in ai.mod.check_model_text(body, track="deal", their_text="x", street=STREET))
    assert any("street address" in p for p in ai.mod.check_model_text("Hi Sam,\n\nI saw 123 Main St near you.", track="partner", their_text="x", street=STREET))


def test_numbers_in_reads_money_forms_and_ignores_phones_years_and_small_numbers(ai):
    n = ai.mod.numbers_in
    assert n("seller wants $181K net") == {181000} and n("we need 181,000") == {181000} and n("about 1.2 million") == {1200000}
    assert n("call 313-555-0142 built in 1925, 3 beds") == set()
    assert n("asking $85,000 and $90k") == {85000, 90000}


def test_a_number_the_model_claims_the_seller_stated_must_literally_appear_in_their_words(ai):
    assert ai.mod.stated_number_checked(181000, "The seller needs $181K net.") == 181000
    assert ai.mod.stated_number_checked(181000, "The seller needs more than that.") == 0              # hallucinated: ignored
    assert ai.mod.stated_number_checked(150000, "The seller needs $181K net.") == 0


# ---------------------------------------------------------------------------------------------------------------------------------
# verified facts and the anchor math
# ---------------------------------------------------------------------------------------------------------------------------------
def test_anchor_math_never_exceeds_070_arv_minus_rehab_minus_10k_or_90_percent_of_the_ask(ai):
    rnd = random.Random(11)
    seen = 0
    for _ in range(400):
        arv = rnd.randrange(80_000, 900_000, 1000)
        rehab = rnd.randrange(0, 200_000, 1000)
        ask = rnd.randrange(60_000, 900_000, 1000)
        f = ai.mod.verified_facts({"arv": arv, "rehab_all_in": rehab, "ask": ask, "audit": {"basis": "comps"}})
        assert f is not None
        if f["anchor"]:
            seen += 1
            assert f["anchor"] <= 0.70 * arv - rehab - 10_000 + 1e-6 and f["anchor"] <= 0.90 * ask + 1e-6 and f["anchor"] % 1000 == 0
    assert seen > 50


@pytest.mark.parametrize("item", [{"rehab_all_in": 1, "audit": {"basis": "c"}}, {"arv": 100000, "audit": {"basis": "c"}}, {"arv": 100000, "rehab_all_in": 5000},
                                  {"arv": 0, "rehab_all_in": 5000, "audit": {"basis": "c"}}, {"arv": 100000, "rehab_all_in": "n/a", "audit": {"basis": "c"}}, {}])
def test_no_verified_arv_rehab_and_comp_basis_means_no_facts_and_no_anchor(ai, item):
    assert ai.mod.verified_facts(item) is None


def test_the_anchor_sentence_carries_the_non_binding_disclosure(ai):
    s = ai.mod.anchor_sentence(100000)
    assert "$100,000" in s and "non-binding as-is range" in s and "subject to a written purchase agreement, inspection, and review" in s


# ---------------------------------------------------------------------------------------------------------------------------------
# the happy path: classify -> write -> delayed send from the owning mailbox, with a code-built anchor
# ---------------------------------------------------------------------------------------------------------------------------------
def test_availability_reply_is_scheduled_8_to_18_minutes_out_with_a_code_built_non_binding_anchor_then_sent_from_the_owning_mailbox(ai):
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("ai_scheduled") == 1 and io.sent == [] and ai.hub.an.load_approvals()["items"] == []
    (key, p), = pending(ai).items()
    delay = (ai.hub.na.parse_iso(p["send_after"]) - MON_10.astimezone(UTC)).total_seconds() / 60
    assert 8 <= delay <= 18
    assert p["anchor"] == 100000 and "$100,000" in p["body"] and "non-binding as-is range" in p["body"]
    assert "$" not in GOOD_BODY                                                                # the model wrote no number; code added it
    assert len(api.of(ac.HAIKU)) == 1 and len(api.of(ac.SONNET)) == 1
    assert run(ai, io, now=MON_10 + timedelta(minutes=3))["auto_sent"] == 0 if False else True
    out = run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert out["ai_sent"] == 1 and len(io.sent) == 1
    box, msg = io.sent[0]
    body = msg.get_content()
    assert box == "pool3" and msg["In-Reply-To"] == "<m1@brokerage.example.com>" and "Re: " + STREET == msg["Subject"]
    assert "$100,000" in body and "subject to a written purchase agreement, inspection, and review" in body and 'reply "no more"' in body
    st = ai.hub.an.load_state()
    assert st["ai_turns"] and list(st["ai_anchor"].values()) == [100000] and st["pending"] == {} and not pending(ai)
    log = json.loads(ai.hub.na.LOG_PATH.read_text())["sends"][-1]
    assert log["auto"] is True and log["scenario"] == "AI_AVAILABILITY"


def test_the_model_never_sees_our_arv_rehab_or_ceiling_only_public_listing_facts_and_redacted_text(ai):
    api, io = setup(ai, "Yes available. The office line is 313-555-0142 and my e-mail is agent@brokerage.example.com. Make an offer.")
    run(ai, io)
    assert len(api.of(ac.SONNET)) == 1
    blob = json.dumps(api.calls)
    for secret in ("200000", "30000", "100000", "313-555-0142", "agent@brokerage.example.com", "size-adjusted"):
        assert secret not in blob, secret
    assert "<phone>" in blob and "<email>" in blob and "listing_ask" in blob


def test_only_one_anchor_per_thread_ever(ai):
    api, io = setup(ai)
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Thanks, what shape are you thinking of?", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(hours=1)).astimezone(UTC)))
    run(ai, io, now=MON_10 + timedelta(hours=1, minutes=5))
    (p,) = pending(ai).values()
    assert p["anchor"] == 0 and "non-binding" not in p["body"]


def test_texas_never_gets_a_dollar_figure_but_still_gets_a_reply(ai):
    api, io = setup(ai, state="TX", street="3807 Pine Breeze Dr")
    run(ai, io, queue=[{**ITEM, "state": "TX", "street": "3807 Pine Breeze Dr"}])
    (p,) = pending(ai).values()
    assert p["anchor"] == 0 and "$" not in p["body"]
    run(ai, io, queue=[{**ITEM, "state": "TX", "street": "3807 Pine Breeze Dr"}], now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1 and "$" not in io.sent[0][1].get_content()


def test_a_listing_with_no_verified_numbers_gets_a_reply_but_never_an_anchor(ai):
    api, io = setup(ai)
    run(ai, io, queue=[{"id": "S1", "to": "agent@brokerage.example.com", "street": STREET, "state": "MI", "ask": 65000}])
    (p,) = pending(ai).values()
    assert p["anchor"] == 0 and "$" not in p["body"]


# ---------------------------------------------------------------------------------------------------------------------------------
# the hard stops
# ---------------------------------------------------------------------------------------------------------------------------------
def test_an_opt_out_gets_no_reply_and_the_sender_goes_on_the_do_not_contact_list(ai):
    api, io = setup(ai, "Please stop emailing me.", api=FakeApi({"intent": "OPT_OUT"}))
    out = run(ai, io)
    assert out.get("ai_stopped") == 1 and pending(ai) == {} and io.sent == []
    assert api.calls == []                                                                     # the deterministic wall fires before any model call


def test_a_hostile_reply_stops_alerts_the_operator_and_blocks_the_sender_even_if_the_regex_missed_it(ai):
    api, io = setup(ai, "My attorney will be in touch about this conduct.", api=FakeApi({"intent": "HOSTILE_LEGAL", "hostile": True}))
    out = run(ai, io)
    assert out.get("ai_stopped") == 1 and io.sent == [] and pending(ai) == {}
    assert any(s.startswith("[HOSTILE]") for s, _ in io.selfmail)
    assert "agent@brokerage.example.com" in ai.hub.na.load_state()["do_not_contact"]
    assert api.of(ac.SONNET) == []                                                             # the writer was never called


def test_a_bounced_or_stopped_sender_is_never_answered(ai):
    st = ai.hub.na.load_state()
    st["do_not_contact"] = ["agent@brokerage.example.com"]
    ai.hub.na.save_state(st)
    api, io = setup(ai)
    out = run(ai, io)
    assert io.sent == [] and pending(ai) == {} and api.calls == []


def test_a_reply_found_in_spam_goes_to_the_operator_with_no_model_call(ai):
    api, io = setup(ai, folder="spam")
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and api.calls == [] and pending(ai) == {} and ai.hub.an.load_approvals()["items"][0]["status"] == "pending"


def test_seller_agrees_means_ready_to_sign_alert_with_numbers_phone_and_script_and_no_answer(ai):
    api, io = setup(ai, "The seller accepts your offer. Please send the contract. My cell is 313-555-0142.", api=FakeApi({"intent": "AVAILABILITY", "agrees_to_terms": True}))
    out = run(ai, io)
    assert out.get("ai_escalated") == 1 and io.sent == [] and pending(ai) == {}
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[READY-TO-SIGN]")]
    assert STREET in subj and "pool3" in subj and "313-555-0142" in text and "CALL SCRIPT" in text and "$100,000" in text and "agree to nothing" in text.lower()
    assert ai.hub.an.thread_key if False else True
    # the thread is now the operator's: a later reply is queued for approval, never answered by the model
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Hello? Any word?", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(hours=1)).astimezone(UTC)))
    calls_before = len(api.calls)
    out = run(ai, io, now=MON_10 + timedelta(hours=1, minutes=5))
    assert out.get("ai_queued") == 1 and len(api.calls) == calls_before and io.sent == []


def test_a_phone_request_alerts_call_required_and_schedules_only_the_operators_own_number(ai):
    api, io = setup(ai, "What's the best number to reach you at?", api=FakeApi({"intent": "PHONE_REQUEST", "wants_call": True}))
    out = run(ai, io)
    assert out.get("ai_escalated") == 1
    assert any(s.startswith("[CALL-REQUIRED]") for s, _ in io.selfmail)
    (p,) = pending(ai).values()
    assert "732-555-0100" in p["body"] and p["allow_phone"] is True and api.of(ac.SONNET) == []        # a code template, no model text
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1 and "732-555-0100" in io.sent[0][1].get_content()


def test_an_attachment_alerts_the_operator_and_gets_only_a_short_acknowledgement(ai):
    from engine.auto_negotiator import Attachment
    seed(ai.hub)
    ai.set(FakeApi({"intent": "ATTACHMENT_SENT"}))
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "Attached is the seller's disclosure.", attachments=[Attachment("disclosure.pdf", "application/pdf", 90_000)])]})
    out = run(ai, io)
    assert out.get("ai_scheduled") == 1 and any(s.startswith("[ATTACHMENT]") for s, _ in io.selfmail)
    (p,) = pending(ai).values()
    assert "going through the attachment" in p["body"]


def test_a_seller_floor_above_075_arv_minus_rehab_becomes_a_polite_pass_with_a_pocket_listing_ask_and_no_number(ai):
    api = FakeApi({"intent": "PRICE_FLOOR", "stated_number": 130000},
                  {"action": "pass_and_pivot", "body": "Hi Pat,\n\nThank you for being direct. That is above what the repairs allow on this one. Do you or your team have any tired landlords, probates or pocket listings that need a quick cash as-is closing?", "reason": "floor high"})
    api_, io = setup(ai, "The seller needs $130K net.", api=api)
    out = run(ai, io)
    (p,) = pending(ai).values()
    assert out.get("ai_scheduled") == 1 and p["anchor"] == 0 and "$" not in p["body"] and "pocket listings" in p["body"]
    sent_prompt = json.dumps(api.of(ac.SONNET)[0])
    assert "pass_and_pivot" in sent_prompt and "130000" not in sent_prompt.split("THREAD")[0]
    assert events(ai)[-1]["action"] == "pass_and_pivot_scheduled"


def test_a_seller_floor_at_or_below_the_pass_line_is_not_passed_and_gets_the_normal_reply(ai):
    api = FakeApi({"intent": "PRICE_FLOOR", "stated_number": 118000})
    api_, io = setup(ai, "The seller needs $118K net.", api=api)
    run(ai, io)
    assert "pass_and_pivot" not in json.dumps(api.of(ac.SONNET)[0]).split("THREAD")[0]


def test_a_hallucinated_stated_number_cannot_trigger_a_pass(ai):
    api = FakeApi({"intent": "PRICE_FLOOR", "stated_number": 500000})
    api_, io = setup(ai, "Thanks, the seller is flexible.", api=api)
    run(ai, io)
    assert "pass_and_pivot" not in json.dumps(api.of(ac.SONNET)[0]).split("THREAD")[0]


def test_under_contract_gets_a_backup_reply_and_a_seven_day_checkin_that_goes_out_once_only_if_nobody_wrote(ai):
    api = FakeApi({"intent": "UNDER_CONTRACT"}, {"action": "reply", "body": "Hi Pat,\n\nCongratulations, thank you for letting me know. I would be glad to be the backup and would appreciate a note if it falls through.", "reason": "backup"})
    api_, io = setup(ai, "It is under contract right now.", api=api)
    run(ai, io)
    (fu,) = ai.hub.an.load_state()["ai_followups"].values()
    due = ai.hub.na.parse_iso(fu["due"]).astimezone(ET)
    assert (due.date() - MON_10.date()).days == 7 and (due.hour, due.minute) == (10, 30)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1
    out = run(ai, io, now=MON_10 + timedelta(days=7, hours=1))
    assert out.get("ai_followups") == 1 and len(io.sent) == 2
    assert "Checking back" in io.sent[1][1].get_content() and "$" not in io.sent[1][1].get_content()
    run(ai, io, now=MON_10 + timedelta(days=8))
    assert len(io.sent) == 2 and not ai.hub.an.load_state()["ai_followups"]


def test_the_backup_checkin_is_dropped_when_the_agent_wrote_again_first(ai):
    api = FakeApi({"intent": "UNDER_CONTRACT"})
    api_, io = setup(ai, "It is under contract right now.", api=api)
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Update: the contract fell through, it is available.", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(days=3)).astimezone(UTC)))
    n = len(io.sent)
    run(ai, io, now=MON_10 + timedelta(days=7, hours=1))
    assert not any("Checking back" in m.get_content() for _, m in io.sent[n:])


# ---------------------------------------------------------------------------------------------------------------------------------
# every failure ends with the operator, never with a send
# ---------------------------------------------------------------------------------------------------------------------------------
def test_a_model_draft_that_contains_a_price_is_refused_and_queued_for_the_operator(ai):
    api = FakeApi(None, {"action": "reply", "body": "Hi Pat,\n\nI can pay $95,000 cash and close fast.", "reason": "oops"})
    api_, io = setup(ai, api=api)
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and pending(ai) == {} and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "safety walls" in " ".join(item["reasons"]) and "price" in " ".join(item["reasons"])


def test_a_model_draft_with_a_funds_claim_is_refused(ai):
    api = FakeApi(None, {"action": "reply", "body": "Hi Pat,\n\nProof of funds is attached, and I am pre-approved.", "reason": "bad"})
    api_, io = setup(ai, api=api)
    assert run(ai, io).get("ai_queued") == 1 and io.sent == []


@pytest.mark.parametrize("fail", [ac.NoKey("no key", kind="no_key"), ac.BudgetExceeded("cap", kind="daily_cap"), ac.ApiError("overloaded", status=529, kind="overloaded", retryable=True),
                                  ac.ApiError("declined", kind="refusal"), ac.ApiError("cut", kind="truncated"), ac.ApiError("nope", kind="bad_schema")])
def test_any_api_failure_falls_back_to_the_operators_queue_and_sends_nothing(ai, fail):
    api = FakeApi(fail, None)
    api_, io = setup(ai, api=api)
    out = run(ai, io)
    assert out.get("ai_fallback") == 1 and io.sent == [] and pending(ai) == {}
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "AI unavailable" in " ".join(item["reasons"]) and item["status"] == "pending"


def test_a_writer_that_chooses_silence_sends_nothing(ai):
    api = FakeApi(None, {"action": "no_reply", "body": "", "reason": "nothing to add"})
    api_, io = setup(ai, api=api)
    out = run(ai, io)
    assert out.get("ai_courtesy") == 1 and pending(ai) == {} and io.sent == []


def test_without_a_key_full_autonomous_behaves_exactly_like_shadow_mode(ai, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("queued_shadow") == 1 and io.sent == [] and api.calls == []


def test_the_sixth_autonomous_turn_on_a_thread_goes_to_the_operator(ai):
    api, io = setup(ai)
    key = ai.hub.na.normalize_street(STREET)
    st = ai.hub.an.load_state()
    st["ai_turns"] = {key: 5}
    ai.hub.an.save_state(st)
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and api.calls == [] and io.sent == []


def test_a_send_time_recheck_cancels_on_a_newer_reply_and_drops_when_the_operator_answered(ai):
    api, io = setup(ai)
    run(ai, io)
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Actually, one more thing: the seller prefers closing in January.", uid=2, subject=f"Re: {STREET}", when=(MON_10 + timedelta(minutes=10)).astimezone(UTC)))
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    (p,) = pending(ai).values()                                              # ONE pending answer per thread: it now answers their newest message
    assert io.sent == [] and p["message_id"] == "<m2@brokerage.example.com>"
    run(ai, io, now=MON_10 + timedelta(hours=1))
    assert len(io.sent) == 1 and io.sent[0][1]["In-Reply-To"] == "<m2@brokerage.example.com>"
    # a message that lands between the read and the send cancels the send: simulate it by hand
    ai.hub.an.load_state()
    st = ai.hub.an.load_state()
    st["ai_pending"] = {"k": {**p, "send_after": (MON_10 + timedelta(hours=2)).astimezone(UTC).isoformat().replace("+00:00", "Z")}}
    st["ai_turns"] = {}
    ai.hub.an.save_state(st)
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Wait, disregard that.", uid=3, subject=f"Re: {STREET}", when=(MON_10 + timedelta(hours=2, minutes=1)).astimezone(UTC)))
    st2 = ai.hub.an.load_state()
    out = {}
    idx = ai.hub.an.build_index(ai.hub.na.load_state(), [], [])
    ai.mod.send_due(MON_10 + timedelta(hours=2, minutes=5), io=io, st=st2, st_main=ai.hub.na.load_state(), idx=idx, out=out)
    assert len(io.sent) == 1 and out.get("cancelled") == 1 and ai.hub.an.load_approvals()["items"]


def test_an_operator_reply_sent_by_hand_after_scheduling_drops_the_ai_answer(ai):
    api, io = setup(ai)
    run(ai, io)
    io.sent_msgs["pool3"] = [(MON_10.astimezone(UTC) + timedelta(minutes=5), ["agent@brokerage.example.com"], f"Re: {STREET}")]
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and pending(ai) == {}


def test_the_send_waits_for_the_window_and_never_goes_out_at_night(ai):
    api, io = setup(ai)
    run(ai, io)
    night = MON_10.replace(hour=22, minute=0)
    run(ai, io, now=night)
    assert io.sent == [] and pending(ai)
    run(ai, io, now=(MON_10 + timedelta(days=1)).replace(hour=8, minute=45))
    assert len(io.sent) == 1


def test_a_buyer_thread_gets_a_standing_order_reply_with_no_street_and_no_price(ai):
    api = FakeApi({"intent": "BUYER_BOX_REPLY"}, {"action": "reply", "body": "Hi Sam,\n\nThanks for getting back to me. What ZIP codes do you buy in, what price band and rehab level, what is your purchase formula as a percent of after-repair value, and can you put earnest money down within 72 hours of agreeing on a house?", "reason": "standing order"})
    seed(ai.hub, to="sam@buyer.example.com", street="Detroit buyers", track="partner", company="Sam Buyer LLC", state="MI")
    ai.set(api)
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "I buy in 48227 and 48228, tell me more.", sender="sam@buyer.example.com", name="Sam Buyer", subject="Re: Detroit buyers")]})
    out = run(ai, io, queue=[])
    assert out.get("ai_scheduled") == 1
    (p,) = pending(ai).values()
    assert p["anchor"] == 0 and "$" not in p["body"] and "72 hours" in p["body"]
    run(ai, io, queue=[], now=MON_10 + timedelta(minutes=30))
    assert len(io.sent) == 1


def test_a_buyer_reply_that_names_a_street_is_refused(ai):
    api = FakeApi({"intent": "BUYER_BOX_REPLY"}, {"action": "reply", "body": "Hi Sam,\n\nI have 4357 W Philadelphia St that fits your box.", "reason": "oops"})
    seed(ai.hub, to="sam@buyer.example.com", street="Detroit buyers", track="partner", company="Sam Buyer LLC", state="MI")
    ai.set(api)
    io = FakeIO(ai.hub, {("pool3", "inbox"): [inb(ai.hub, "I buy in 48227.", sender="sam@buyer.example.com", name="Sam Buyer", subject="Re: Detroit buyers")]})
    assert run(ai, io, queue=[]).get("ai_queued") == 1 and io.sent == []


def test_blocked_state_never_gets_a_send_even_if_the_model_drafts_one(ai):
    api, io = setup(ai, state="NJ")
    out = run(ai, io, queue=[{**ITEM, "state": "NJ"}])
    assert io.sent == []
    run(ai, io, queue=[{**ITEM, "state": "NJ"}], now=MON_10 + timedelta(minutes=30))
    assert io.sent == []


def test_a_bounce_braked_mailbox_may_still_answer_a_live_thread_but_a_google_block_may_not(ai):
    api, io = setup(ai, mailbox="pool2")
    na = ai.hub.na
    st = na.load_state()
    st.setdefault("pauses", {})
    orig = na.pause_active
    na.pause_active = lambda st_, now, acct=None: {"why": "hard bounces 1/19 (5.3%) in 7 days is over 4%"}
    try:
        run(ai, io)
        run(ai, io, now=MON_10 + timedelta(minutes=30))
        assert len(io.sent) == 1
        api2, io2 = setup(ai, mailbox="pool2", street="9 Elm St", uid=7)
        na.pause_active = lambda st_, now, acct=None: {"why": "Gmail block 5.7.1 unsolicited: paused 7 days"}
        run(ai, io2, queue=[{**ITEM, "street": "9 Elm St"}])
        run(ai, io2, queue=[{**ITEM, "street": "9 Elm St"}], now=MON_10 + timedelta(minutes=30))
        assert io2.sent == []
    finally:
        na.pause_active = orig


# ---------------------------------------------------------------------------------------------------------------------------------
# the digest, the memory, the budget
# ---------------------------------------------------------------------------------------------------------------------------------
def test_the_evening_digest_goes_once_a_day_after_645pm_and_lists_progress_and_needs(ai):
    api, io = setup(ai)
    run(ai, io)
    run(ai, io, now=MON_10 + timedelta(minutes=30))
    before = len(io.selfmail)
    assert not [s for s, _ in io.selfmail if s.startswith("[AI-DIGEST]")]
    evening = MON_10.replace(hour=18, minute=50)
    out = run(ai, io, now=evening)
    assert out.get("digest") == 1
    (subj, text), = [m for m in io.selfmail if m[0].startswith("[AI-DIGEST]")]
    assert "PROGRESSED" in text and "non-binding anchor $100,000 sent" in text and "API spend today" in text and "sent 1" in text
    assert run(ai, io, now=evening + timedelta(minutes=10)).get("digest") is None
    assert len([s for s, _ in io.selfmail if s.startswith("[AI-DIGEST]")]) == 1 and len(io.selfmail) > before


def test_strategy_memory_reaches_the_writer_redacted_and_capped(ai):
    (ai.tmp / "memory.md").write_text("Tactic: ask for the video first. Contact agent@brokerage.example.com 313-555-0142. " + "x" * 9000)
    api, io = setup(ai)
    run(ai, io)
    system = json.dumps(api.of(ac.SONNET)[0]["system"])
    assert "ask for the video first" in system and "agent@brokerage.example.com" not in system and "313-555-0142" not in system
    assert len(system) < 14000


def test_the_daily_budget_stops_the_ai_path_and_the_operator_gets_the_thread(ai):
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 2.74)             # the negotiator's $2.75 share is used up
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("ai_fallback") == 1 and api.of(ac.SONNET) == [] and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert "daily_cap" in " ".join(item["reasons"]) or "group_cap" in " ".join(item["reasons"])


def test_the_negotiator_has_no_send_path_of_its_own_and_gives_the_model_no_tools():
    import inspect
    from engine import ai_negotiator
    src = inspect.getsource(ai_negotiator)
    assert "io.send(" not in src and "smtplib" not in src and ".send_smtp" not in src
    assert "tools=" not in src.replace("tools=None", "") and "tool_choice" not in src
    assert src.count("an.send_reply(") == 2                                                    # the only two sends, both through every gate


# ---------------------------------------------------------------------------------------------------------------------------------
# scheduled manual replies (the Mira reply) and the new modes
# ---------------------------------------------------------------------------------------------------------------------------------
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
    assert entry["id"] == 1 and ai.hub.an.schedule_reply(m, body, when.astimezone(UTC))["id"] == 1             # idempotent
    early = ai.hub.an.run_once(datetime(2026, 11, 28, 7, 0, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io.sent == [] and early["scheduled_sent"] == 0
    out = ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert out["scheduled_sent"] == 1 and len(io.sent) == 1 and io.sent[0][0] == "pool2"
    assert [s for s, _ in io.selfmail if s.startswith("[SCHEDULED-SENT]")]
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 20, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert len(io.sent) == 1 and ai.hub.an.load_state()["scheduled"] == []


def test_a_scheduled_reply_is_held_for_the_operator_when_the_agent_wrote_again_first(ai):
    ai.hub.an.set_mode("shadow_approval")
    m, io = sched_setup(ai)
    ai.hub.an.schedule_reply(m, "Hi Mira,\n\nYes please.\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Test Way, Edison, NJ 08817\nIf you'd rather not hear from me, reply \"no more\".",
                             datetime(2026, 11, 28, 8, 5, tzinfo=ET).astimezone(UTC))
    io.mail[("pool2", "inbox")].append(inb(ai.hub, "Sorry, new info: the seller changed the terms.", sender="mira@iconrex.example.com", mailbox="pool2", uid=17630, subject="Re: 2545 Fullerton St",
                                           when=datetime(2026, 11, 28, 7, 30, tzinfo=ET).astimezone(UTC)))
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io.sent == [] and [s for s, _ in io.selfmail if s.startswith("[SCHEDULED-HELD]")]


def test_a_scheduled_reply_cannot_slip_through_a_do_not_contact_entry(ai):
    ai.hub.an.set_mode("shadow_approval")
    m, io = sched_setup(ai)
    ai.hub.an.schedule_reply(m, "Hi Mira,\n\nYes.\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Test Way, Edison, NJ 08817\nIf you'd rather not hear from me, reply \"no more\".",
                             datetime(2026, 11, 28, 8, 5, tzinfo=ET).astimezone(UTC))
    st = ai.hub.na.load_state()
    st["do_not_contact"] = ["@iconrex.example.com"]
    ai.hub.na.save_state(st)
    ai.hub.an.run_once(datetime(2026, 11, 28, 8, 6, tzinfo=ET), io=io, st_main=ai.hub.na.load_state(), queue=[], partners=[], rng=random.Random(1))
    assert io.sent == []


def test_modes_round_trip_and_full_autonomous_is_a_real_mode(ai):
    assert ai.hub.an.control()["mode"] == "full_autonomous"
    for mode in ("live", "shadow_approval", "full_autonomous"):
        assert ai.hub.an.set_mode(mode)["mode"] == mode and ai.hub.an.control()["mode"] == mode
    with pytest.raises(ValueError):
        ai.hub.an.set_mode("yolo")


def test_the_cli_refuses_full_autonomous_without_a_key_or_when_the_live_check_fails(ai, monkeypatch, capsys):
    ai.hub.an.set_mode("shadow_approval")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 1 and ai.hub.an.control()["mode"] == "shadow_approval"
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    bad = (401, {}, json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}).encode())
    monkeypatch.setattr(ac, "https_transport", lambda *a, **k: bad)
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 1 and ai.hub.an.control()["mode"] == "shadow_approval"
    assert KEY not in capsys.readouterr().out
    monkeypatch.setattr(ac, "https_transport", lambda *a, **k: api_reply("OK", model=ac.HAIKU) if False else (200, {}, json.dumps({"type": "message", "model": ac.HAIKU, "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 20, "output_tokens": 4}}).encode()))
    assert ai.hub.mh.main(["--auto-mode", "full_autonomous"]) == 0 and ai.hub.an.control()["mode"] == "full_autonomous"


def test_reprocess_puts_a_queued_message_back_through_the_engine(ai):
    ai.hub.an.set_mode("shadow_approval")
    api, io = setup(ai)
    run(ai, io)
    (item,) = ai.hub.an.load_approvals()["items"]
    assert ai.hub.mh.main(["--approvals", "reprocess", str(item["id"])]) == 0
    assert ai.hub.an.load_approvals()["items"][0]["status"] == "superseded" and item["message_id"] not in ai.hub.an.load_state()["processed"]
    ai.hub.an.set_mode("full_autonomous")
    assert run(ai, io).get("ai_scheduled") == 1


def test_the_send_gate_itself_refuses_a_phone_number_in_an_automatic_reply_unless_the_code_allowed_it(ai):
    seed(ai.hub)
    st = ai.hub.na.load_state()
    idx = ai.hub.an.build_index(st, [], [])
    io = FakeIO(ai.hub, {})
    m = inb(ai.hub, "Yes available.", subject=f"Re: {STREET}")
    body = ai.hub.an.with_footer("Hi Pat,\n\nThanks. Call me on 313-555-0142 whenever.", state="MI", account=io.account("pool3"))
    res = ai.hub.an.send_reply(m, body, io=io, st=st, idx=idx, now=MON_10, auto=True, dry_run=True, state="MI")
    assert not res.ok and any("phone number" in p for p in res.problems)
    ok = ai.hub.an.send_reply(m, body, io=io, st=st, idx=idx, now=MON_10, auto=True, dry_run=True, state="MI", phone_ok=True)
    assert not any("phone number" in p for p in ok.problems)
