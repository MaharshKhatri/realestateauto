"""v6.2c-3 (a): when the AI budget stops a reply, its price-free template goes out by itself through the normal gates (delay, send-time
re-checks), so no reply waits on the operator. Numbers, the seller's floor, our-price questions, written-offer requests and human-only
threads stay with the operator (queued + one [AI-BUDGET] alert). Invented names and streets only."""
from __future__ import annotations

import pytest

from test_ai_negotiator import ai, pending, run, setup  # noqa: F401  (fixtures re-exported)
from test_auto_negotiator import MON_10, hub  # noqa: F401
from test_v62_never_silent import alerts  # noqa: F401

from engine import anthropic_client as ac


@pytest.fixture()
def spent(ai):  # noqa: F811
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)      # the negotiator's daily share is gone


def test_a_budget_stop_schedules_the_price_free_template_by_itself(ai, alerts, spent):  # noqa: F811
    api, io = setup(ai, "Yes, it is still available. Let me know if you have questions.")
    out = run(ai, io)
    assert out.get("ai_budget_auto") == 1 and not api.calls
    rows = list(pending(ai).values())
    assert len(rows) == 1 and rows[0]["numbers"] == [] and "$" not in rows[0]["body"]
    assert not ai.hub.an.load_approvals()["items"] and not alerts            # nothing waits on the operator
    assert io.sent == []                                                     # it goes after the normal 12-25 minute delay


def test_a_template_that_names_a_number_is_held_for_the_operator(ai, alerts, spent, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ai.mod, "fallback_core", lambda c, v: "Hi Pat,\n\nWould 85k cash work for the seller?")
    api, io = setup(ai, "Yes, it is still available. Let me know if you have questions.")
    out = run(ai, io)
    assert out.get("ai_budget_held") == 1 and not pending(ai) and io.sent == []
    assert len(ai.hub.an.load_approvals()["items"]) == 1 and len(alerts) == 1


def test_shadow_mode_still_holds(ai, alerts, spent):  # noqa: F811
    ai.hub.an.set_llm_mode("shadow")
    api, io = setup(ai, "Yes, it is still available. Let me know if you have questions.")
    out = run(ai, io)
    assert out.get("ai_budget_held") == 1 and not pending(ai) and len(alerts) == 1


def test_the_gate_reasons(ai):  # noqa: F811
    from types import SimpleNamespace

    from engine import auto_negotiator as an
    mod = ai.mod
    c = SimpleNamespace(mode="price_free_live", inb=SimpleNamespace(folder="inbox"), key="k", st={}, track="seller_agent",
                        core="Yes it is available.")
    v = an.Verdict if False else SimpleNamespace(scenario="AUTO_QUAL")
    assert mod.budget_auto_block(c, v, "Hi Pat,\n\nIs it vacant or occupied?") == ""
    assert "number" in mod.budget_auto_block(c, v, "Hi Pat,\n\nWould 85k work?")
    assert mod.budget_auto_block(SimpleNamespace(**{**vars(c), "core": "Please send a written offer."}), v, "Hi Pat,\n\nThanks.") == ""   # _deliver routes it
    assert "human-only" in mod.budget_auto_block(SimpleNamespace(**{**vars(c), "st": {"ai_human_only": {"k": "x"}}}), v, "Hi Pat,\n\nThanks.")
    assert "Spam" in mod.budget_auto_block(SimpleNamespace(**{**vars(c), "inb": SimpleNamespace(folder="spam")}), v, "Hi Pat,\n\nThanks.")
    assert "operator" in mod.budget_auto_block(c, SimpleNamespace(scenario="PRICE_FLOOR"), "Hi Pat,\n\nThanks.")
    assert "llm_mode" in mod.budget_auto_block(SimpleNamespace(**{**vars(c), "mode": "shadow"}), v, "Hi Pat,\n\nThanks.")


def test_the_attachment_template_asks_for_a_recorded_video_not_a_visit():
    from engine import auto_negotiator as an, human_copy as hc, walkthrough_policy as wp
    body = an.compose("ATTACHMENT_RECEIVED", state="OH", first="Pat", street="12 Example St")
    assert "recorded phone video" in body and "walk the property" not in body
    assert not hc.lint(body) and not wp.problems(body)
