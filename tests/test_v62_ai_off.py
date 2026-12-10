"""v6.2 step 7: when the AI credit ends (2026-12-17 6:30 PM ET) the desk runs on code alone: refill -> comps ARV -> the code ladder ->
Touch 1 -> a reply -> a template draft, with every AI call failing the test. Also the MI / AL buy-box teaser. Invented streets and names."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from test_refill_integration_1203 import env, row, wire  # noqa: F401  (no network, scratch queues)

ET = ZoneInfo("America/New_York")
AFTER = datetime(2026, 12, 18, 10, 0, tzinfo=ET)          # a Friday after the credit cutoff
BEFORE = datetime(2026, 12, 15, 10, 0, tzinfo=ET)


@pytest.fixture()
def no_ai(monkeypatch):
    from engine import anthropic_client as ac
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-0000000000")
    monkeypatch.delenv("AI_ALLOW_PURCHASED_BALANCE", raising=False)
    monkeypatch.setattr(ac, "call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AI call after the cutoff")))
    return ac


def test_ai_live_ends_at_the_cutoff_even_with_a_key(no_ai, monkeypatch):
    ac = no_ai
    assert ac.ai_live(BEFORE) and not ac.ai_live(AFTER)
    from engine import ai_negotiator
    monkeypatch.setattr(ai_negotiator, "llm_mode", lambda: "price_free_live")
    assert ai_negotiator.available(BEFORE) and not ai_negotiator.available(AFTER)
    monkeypatch.setenv("AI_ALLOW_PURCHASED_BALANCE", "1")
    assert ac.ai_live(AFTER)


def test_refill_comps_ladder_touch1_reply_draft_with_ai_off(env, no_ai, monkeypatch):  # noqa: F811
    fls, na = env.fls, env.na
    from engine import auto_negotiator as an
    from engine import offer_ladder
    pol = fls.normalize_policy(env.raw)
    m = pol["markets"]["columbus"]
    rows_by_zip = {m["zips"][0]: [row("columbus", n) for n in range(1, 4)]}
    w = wire(env, monkeypatch, rows_by_zip)
    counts = fls.refill(AFTER, target_depth=150, max_new=3, live=False, dry=True)
    assert counts["errors"] == 0 and w.built, counts
    item = w.built[0]
    uw = item["underwriting"]
    assert uw["arv_source"] in fls.ARV_METHODS and uw["arv"] > 0                         # priced from sold comps, no model
    ladder = offer_ladder.compute({"buyer_max": uw.get("buyer_max") or 120_000, "ask": item["ask"]}, item, key="ai-off-test")
    assert ladder.rungs and ladder.ceiling <= item["ask"]                                # the code-only ladder
    assert "$" not in item["body"] and na.copy_problems(na.clean_footer(item["body"])) == []
    inb = an.Inbound(mailbox="primary", folder="inbox", uid=1, message_id="<r@x>", sender=item["to"], sender_name="Test Agent",
                     subject="Re: " + item["subject"], date=AFTER, text="Yes it's still available. What can you offer?")
    verdict = an.classify(inb, state=item["state"])
    draft = an.compose(verdict.scenario, state=item["state"], first="Test", street=item["street"])
    assert draft and "$" not in draft                                                     # the deterministic, price-free template


def test_the_teaser_band_is_rounded_outward_to_25k(env):  # noqa: F811
    fls = env.fls
    assert fls.band_25k({"price_min": 50_000, "price_max": 230_000}) == "$50K-$250K"
    assert fls.band_25k({"price_min": 60_000, "price_max": 225_000}) == "$50K-$225K"


@pytest.mark.parametrize("state", ["MI", "AL"])
def test_the_buy_box_teaser_passes_the_state_gate_and_the_partner_gates(env, state):  # noqa: F811
    from engine import send_state_gate as sg
    fls, na = env.fls, env.na
    b = {"to": "quinn@sampleholdings-example.com", "state": state, "market": "Detroit" if state == "MI" else "Birmingham",
         "contact_name": "Quinn Sample", "company": "Sample Holdings LLC"}
    item = fls.build_partner_item(b, source="test", now=AFTER)
    body = item["body"]
    band = fls.band_allowed(state)                               # both are no_property_marketing today: no price at all
    assert ("$" in body) is band and "rehab level" in body and "around " + b["market"] in body
    if band:
        assert fls.band_25k() in body
    assert sg.blocked_reason(state, sg.BUYER_MARKETING, na.clean_footer(body), na.state_rules()) is None
    assert na.partner_copy_problems(na.clean_footer(body), b["company"]) == []
