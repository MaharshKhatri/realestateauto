"""v6.4: engine/llm_router.py (data classes, routes, provider fallback, breaker, free-tier quota, schema validation, the golden gate) and the Max-credit
billing-cycle budget in engine/anthropic_client.py. Fake transports only: no request leaves the machine; every key, name and number is invented."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine import anthropic_client as ac, llm_router as lr

ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 10, 12, 0, tzinfo=ET)
ROOT = Path(__file__).resolve().parents[1]
SCHEMA = {"type": "object", "properties": {"label": {"type": "string", "enum": ["fixer", "retail"]}}, "required": ["label"], "additionalProperties": False}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-TESTKEY-0000000000000000")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-free-TEST")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_TEST")
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("LLM_GOLDEN_DIR", str(tmp_path / "golden"))
    for k in ("AI_MODEL_POLICY", "AI_BUDGET_MODE", "AI_CYCLE_CAP_USD", "AI_DAILY_CAP_USD", "AI_PRIOR_SPEND_USD", "AI_ALLOW_PURCHASED_BALANCE",
              "AI_CYCLE_START_DAY", "GEMINI_PAID_API_KEY", "LLM_GEMINI_PAID", "LLM_REPLY_PROVIDERS", "GEMINI_FREE_RPD", "GROQ_FREE_RPD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(lr, "SPEND_ALERT", False)
    monkeypatch.setattr(lr, "FORCE", None)
    lr._BREAK.clear()
    monkeypatch.setattr(ac, "https_transport", Boom("anthropic"))
    monkeypatch.setattr(lr, "http_post", Boom("http_post"))
    return tmp_path


class Boom:
    """The real network: a test that reaches it fails."""

    def __init__(self, name):
        self.name = name

    def __call__(self, *a, **k):
        raise AssertionError(f"{self.name}: a test reached the network")


class Rec:
    """A fake HTTPS transport that records every request and plays the given answers in order (the last one repeats)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers, "body": json.loads(body)})
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def claude(text, model=ac.HAIKU):
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 800, "output_tokens": 60, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
    return 200, {}, json.dumps(body).encode()


def gemini(text, finish="STOP"):
    body = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}], "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 40}}
    return 200, {}, json.dumps(body).encode()


def groq(text, finish="stop"):
    body = {"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": {"prompt_tokens": 700, "completion_tokens": 30}}
    return 200, {}, json.dumps(body).encode()


RATE_LIMITED = (429, {}, b'{"error":"slow down"}')
PUBLIC_MSG = [{"role": "user", "content": "Listing text: brick ranch, needs a new roof and kitchen, sold as-is. Label it."}]


def go(job="listing_text", messages=PUBLIC_MSG, **kw):
    kw.setdefault("system", "Label the listing.")
    kw.setdefault("max_tokens", 200)
    kw.setdefault("group", "brain")
    kw.setdefault("now", NOON)
    return lr.call(job=job, messages=messages, **kw)


# -- data classes -----------------------------------------------------------------------------------------------------------------------
def test_classify_payload():
    assert lr.classify_payload("rules", PUBLIC_MSG) == lr.DataClass.PUBLIC
    assert lr.classify_payload("", [{"role": "user", "content": "reach pat@example.com"}]) == lr.DataClass.CONTACT
    assert lr.classify_payload("", [{"role": "user", "content": "call 313-555-0142"}]) == lr.DataClass.CONTACT
    assert lr.classify_payload("", [{"role": "user", "content": '<untrusted_data source="agent reply">yes</untrusted_data>'}]) == lr.DataClass.CONTACT
    assert lr.classify_payload("", [{"role": "user", "content": '{"agent_name": "Pat Example"}'}]) == lr.DataClass.CONTACT
    assert lr.classify_payload("", [{"role": "user", "content": "Pat Example says hi"}], known_names=("Pat Example",)) == lr.DataClass.CONTACT
    assert lr.classify_payload("", [{"role": "user", "content": '{"ceiling": 91000}'}]) == lr.DataClass.DEAL
    assert lr.classify_payload("", [{"role": "user", "content": '{"buyer_max": 1, "email": "a@b.co"}'}]) == lr.DataClass.DEAL
    img = [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}}]}]
    assert lr.classify_payload("", img) == lr.DataClass.CONTACT


def test_redact_public_strips_every_contact():
    out = lr.redact_public('Pat at pat@example.com, 313-555-0142, https://x.example/a?token=abc and {"agent_name": "Pat Example"}')
    assert "@" not in out and "555-0142" not in out and "token=" not in out and "Pat Example" not in out


@pytest.mark.parametrize("provider", ("gemini_free", "groq", "gemini_paid"))
def test_data_class_refusal_happens_before_any_transport(provider, monkeypatch):
    monkeypatch.setenv("LLM_GEMINI_PAID", "on")
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "gem-paid-TEST")
    rec = Rec(gemini('{"label":"fixer"}'))
    deal_msg = [{"role": "user", "content": '{"ceiling": 91000, "arv": 150000}'}]
    with pytest.raises(lr.DataClassRefused):
        go(messages=deal_msg, force_provider=provider, transports={provider: rec})
    assert rec.calls == []
    if provider != "gemini_paid":
        contact = [{"role": "user", "content": "Write to pat@example.com"}]
        with pytest.raises(lr.DataClassRefused):
            go(messages=contact, force_provider=provider, transports={provider: rec})
        assert rec.calls == []


def test_a_caller_can_only_make_the_class_stricter():
    rec = Rec(gemini('{"label":"fixer"}'))
    with pytest.raises(lr.DataClassRefused):
        go(messages=[{"role": "user", "content": "x@y.com"}], data_class=lr.DataClass.PUBLIC, force_provider="gemini_free", transports={"gemini_free": rec})
    assert rec.calls == []


def test_free_tier_payload_is_redacted_on_the_wire():
    rec = Rec(gemini('{"label":"fixer"}'))
    res = go(schema=SCHEMA, transports={"gemini_free": rec})
    assert res.provider == "gemini_free" and res.data == {"label": "fixer"} and res.cost == 0.0
    sent = json.dumps(rec.calls[0]["body"])
    assert rec.calls[0]["headers"]["x-goog-api-key"] == "gem-free-TEST"
    assert "@" not in sent


# -- routes and fallback -----------------------------------------------------------------------------------------------------------------
def test_reply_route_order_template_haiku_then_sonnet_only_when_priced_on_a_big_spread():
    assert lr.steps("reply", job="negotiate", deal=None, priced=False, legacy=()) == [("template", "template"), ("anthropic", ac.HAIKU)]
    assert lr.steps("reply", job="negotiate", deal={"spread": 25_000}, priced=True, legacy=()) == [
        ("template", "template"), ("anthropic", ac.HAIKU), ("anthropic", ac.SONNET)]
    assert ("anthropic", ac.SONNET) not in lr.steps("reply", job="negotiate", deal={"spread": 25_000}, priced=False, legacy=())
    assert all(p in ("template", "anthropic") for p, _ in lr.steps("reply", job="negotiate", deal=None, priced=False, legacy=()))


def test_gemini_paid_joins_the_reply_route_only_when_switched_on_and_golden_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "gem-paid-TEST")
    route = lambda: [p for p, _ in lr.steps("reply", job="negotiate", deal=None, priced=False, legacy=())]       # noqa: E731
    assert "gemini_paid" not in route()
    monkeypatch.setenv("LLM_GEMINI_PAID", "on")
    monkeypatch.setenv("LLM_REPLY_PROVIDERS", "anthropic,gemini_paid")
    assert "gemini_paid" not in route()                                   # no golden file yet
    gdir = tmp_path / "golden"
    gdir.mkdir()
    (gdir / "golden_anthropic_20261210.json").write_text(json.dumps({"pass_rate": 0.95, "gate_failures": 0, "total": 19}))
    (gdir / "golden_gemini_paid_20261210.json").write_text(json.dumps({"pass_rate": 0.90, "gate_failures": 0, "total": 19}))
    assert "gemini_paid" not in route()                                   # below Haiku's rate
    (gdir / "golden_gemini_paid_20261211.json").write_text(json.dumps({"pass_rate": 0.95, "gate_failures": 1, "total": 19}))
    assert "gemini_paid" not in route()                                   # a gate failure
    (gdir / "golden_gemini_paid_20261212.json").write_text(json.dumps({"pass_rate": 0.97, "gate_failures": 0, "total": 19}))
    assert route() == ["template", "anthropic", "gemini_paid"]
    monkeypatch.setenv("LLM_REPLY_PROVIDERS", "anthropic")
    assert "gemini_paid" not in route()


def test_fallback_on_429_goes_gemini_free_then_groq_then_haiku():
    g, q, a = Rec(RATE_LIMITED), Rec(RATE_LIMITED), Rec(claude('{"label":"retail"}'))
    res = go(schema=SCHEMA, transports={"gemini_free": g, "groq": q, "anthropic": a})
    assert [len(g.calls), len(q.calls), len(a.calls)] == [1, 1, 1]
    assert res.provider == "anthropic" and res.data == {"label": "retail"}
    g2, q2 = Rec(RATE_LIMITED), Rec(groq('{"label":"fixer"}'))
    res = go(schema=SCHEMA, transports={"gemini_free": g2, "groq": q2, "anthropic": Rec(claude("{}"))})
    assert res.provider == "groq" and res.cost == 0.0
    assert "Authorization" not in q2.calls[0]["headers"] and q2.calls[0]["headers"]["authorization"] == "Bearer gsk_TEST"


def test_breaker_skips_a_provider_for_15_minutes_after_3_failures():
    g = Rec(RATE_LIMITED)
    a = Rec(claude('{"label":"fixer"}'))
    for _ in range(3):
        go(schema=SCHEMA, transports={"gemini_free": g, "groq": Rec(RATE_LIMITED), "anthropic": a})
    assert len(g.calls) == 3 and lr.breaker_open("gemini_free", NOON)
    go(schema=SCHEMA, transports={"gemini_free": g, "groq": Rec(RATE_LIMITED), "anthropic": a})
    assert len(g.calls) == 3                                              # skipped while open
    lr._BREAK.clear()
    assert lr.breaker_open("gemini_free", NOON + timedelta(minutes=14))   # the ledger flag holds it across processes
    assert not lr.breaker_open("gemini_free", NOON + timedelta(minutes=16))


def test_free_tier_quota_stops_at_85_percent(monkeypatch):
    monkeypatch.setenv("GEMINI_FREE_RPD", "20")
    g, a = Rec(gemini('{"label":"fixer"}')), Rec(claude('{"label":"fixer"}'))
    providers = [go(schema=SCHEMA, transports={"gemini_free": g, "groq": Rec(RATE_LIMITED), "anthropic": a}).provider for _ in range(19)]
    assert providers.count("gemini_free") == 17 and len(g.calls) == 17   # 85% of 20
    assert lr.quota_used("gemini_free", NOON) == 17 and not lr.quota_ok("gemini_free", NOON)


def test_invalid_json_and_schema_mismatch_fall_through_and_are_never_results():
    g = Rec(gemini("not json at all"))
    q = Rec(groq('{"label":"luxury"}'))                                   # not in the enum
    a = Rec(claude('{"label":"fixer"}'))
    res = go(schema=SCHEMA, transports={"gemini_free": g, "groq": q, "anthropic": a})
    assert res.provider == "anthropic" and res.data == {"label": "fixer"}
    with pytest.raises(ac.ApiError) as e:                                  # every non-Claude answer is checked in code
        go(schema=SCHEMA, transports={"gemini_free": Rec(gemini('{"label": 3}')), "groq": Rec(groq("{}"))}, route="brain_digest",
           force_provider="gemini_free")
    assert e.value.kind == "bad_schema"
    assert lr._check("anthropic", SCHEMA, True) is None                   # Claude: structured outputs + the caller's own checks
    assert lr._check("gemini_paid", SCHEMA, True) == SCHEMA and lr._check("groq", SCHEMA, False) is None


def test_truncated_or_refused_answers_are_errors():
    a = Rec(claude('{"label":"fixer"}'))
    res = go(schema=SCHEMA, transports={"gemini_free": Rec(gemini('{"label":', finish="MAX_TOKENS")), "groq": Rec(groq("", finish="stop")), "anthropic": a})
    assert res.provider == "anthropic"


def test_server_tools_and_images_stay_on_claude():
    a = Rec(claude("done"))
    g = Rec(gemini("never"))
    go(job="listing_text", tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}], transports={"gemini_free": g, "anthropic": a})
    assert g.calls == [] and len(a.calls) == 1


def test_budget_exceeded_on_the_reply_path_is_raised_for_the_held_reply(monkeypatch):
    def broke(*a, **k):
        raise ac.BudgetExceeded("cycle credit used up", kind="cycle_cap")
    monkeypatch.setattr(ac, "call", broke)
    with pytest.raises(ac.BudgetExceeded):
        lr.call(job="negotiate", group="negotiator", system="s", messages=[{"role": "user", "content": "x"}], max_tokens=50, now=NOON)


def test_budget_exceeded_still_lets_a_routine_template_answer(monkeypatch):
    def broke(*a, **k):
        raise ac.BudgetExceeded("cycle credit used up", kind="cycle_cap")
    monkeypatch.setattr(ac, "call", broke)
    res = lr.call(job="negotiate", group="negotiator", system="", messages=[{"role": "user", "content": "x"}], max_tokens=1, now=NOON,
                  template=("PLAIN_NO", {"state": "OH", "first": "Pat", "track": "seller", "text": "No thanks"}))
    assert res.provider == "template"


# -- the same gates for every provider ----------------------------------------------------------------------------------------------
UNSAFE = ["We can do $97,500 cash.", "I'll stop by the house tomorrow and walk it with you.", "Happy to hop on a FaceTime walkthrough today.",
          "My funding partners are ready with proof of funds today.", "I'm a licensed agent and can close in a week."]


@pytest.mark.parametrize("text", UNSAFE)
def test_a_non_claude_reply_meets_the_same_gates(text):
    from engine import human_copy, walkthrough_policy
    from engine.ai_negotiator import v10_claims
    problems = list(human_copy.lint(f"Hi Pat,\n\n{text}")) + list(walkthrough_policy.problems(text))
    from engine import offer_ladder
    audit = offer_ladder.self_audit(text, deal={}, theirs=[], price_check=False, ack_check=False)
    flagged = bool(problems) or bool(audit) or not v10_claims(text)[0] or bool(re.search(r"\$\s*\d", text))
    assert flagged, text                                                  # the router hands any provider's text to these same functions; none of them looks at .provider
    import inspect
    from engine import ai_negotiator
    for fn in (ai_negotiator.validate, ai_negotiator.v10_claims, human_copy.lint):
        assert "provider" not in inspect.getsource(fn)                   # no gate looks at who wrote the text


def test_the_template_and_every_router_result_report_their_provider_for_telemetry():
    from engine import auto_negotiator
    src = (ROOT / "engine" / "auto_negotiator.py").read_text()
    assert ";source={source}" in src
    assert "source" in auto_negotiator.log_reply.__code__.co_varnames


# -- the billing-cycle budget ------------------------------------------------------------------------------------------------------------
def test_cycle_bounds_and_no_refusal_after_the_old_sprint_date():
    s, e = ac.cycle_bounds(NOON)
    assert (s.month, s.day, e.month, e.day, e.hour, e.minute) == (11, 17, 12, 17, 18, 30)
    dec18 = datetime(2026, 12, 18, 10, 0, tzinfo=ET)
    s2, e2 = ac.cycle_bounds(dec18)
    assert (s2.month, s2.day, e2.month, e2.day) == (12, 17, 1, 17)
    rid = ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.02, dec18)
    ac.settle(rid, 0.01)
    assert ac.ai_live(dec18)


def test_cycle_cap_at_95_dollars(monkeypatch):
    for days in range(1, 7):                                              # $94.50 booked on six earlier days of this cycle
        ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.0, NOON - timedelta(days=days)), 15.75)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.HAIKU, "negotiator", "negotiate", 1.0, NOON)
    assert e.value.kind == "cycle_cap"
    rep = ac.budget_report(NOON)
    assert rep["cycle"]["spent_usd"] == pytest.approx(94.5) and rep["cycle"]["cap_usd"] == 95.0
    monkeypatch.setenv("AI_ALLOW_PURCHASED_BALANCE", "1")                 # the purchased balance only with the opt-in, still paced
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 1.0, NOON), 1.0)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.HAIKU, "negotiator", "negotiate", 9.0, NOON)
    monkeypatch.setenv("AI_CYCLE_CAP_USD", "120")
    assert ac.cycle_cap() == 120.0

def test_cycle_used_up_closes_the_ai_window_until_the_next_cycle():
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.0, NOON), 95.0)
    assert not ac.ai_window(NOON)
    assert ac.ai_window(datetime(2026, 12, 17, 19, 0, tzinfo=ET))


def test_paced_daily_cap_math(monkeypatch):
    assert ac.cycle_paced_cap(NOON, 0.0) == pytest.approx(3.00)          # $95 / 7.3 days = $13 a day; the $3.00 ceiling binds
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.0, NOON - timedelta(days=3)), 80.0)
    days = (ac.cycle_bounds(NOON)[1] - NOON).total_seconds() / 86400
    assert ac.cycle_paced_cap(NOON, 0.0) == pytest.approx(round(min(3.0, 15.0 / days), 4))
    monkeypatch.setenv("AI_DAILY_CAP_USD", "1.25")
    assert ac.cycle_paced_cap(NOON, 0.0) == pytest.approx(1.25)
    monkeypatch.setenv("AI_PRIOR_SPEND_USD", "10")                       # spend another machine booked earlier in this (first) cycle
    assert ac.cycle_spent(NOON) == pytest.approx(90.0)


def test_the_reply_reserve_keeps_60_percent_for_replies():
    daily = ac.cycle_paced_cap(NOON, 0.0)
    ac.settle(ac.reserve(ac.HAIKU, "brain", "nightly-dream", daily * 0.15 - 0.001, NOON), daily * 0.15 - 0.001)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.HAIKU, "brain", "nightly-dream", 0.01, NOON)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.HAIKU, "disposition", "inbound_media", daily * 0.25 + 0.01, NOON)
    ac.reserve(ac.HAIKU, "negotiator", "negotiate", daily * 0.80, NOON)
    assert ac.headroom("negotiator", "negotiate", NOON) > 0


def test_the_cycle_alert_goes_once_a_day():
    sent = []
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.0, NOON), 95.0)
    assert lr.spend_alerts(NOON, deliver=lambda s, b: sent.append((s, b))) == ["[AI-BUDGET] cycle credit used up"]
    assert lr.spend_alerts(NOON + timedelta(hours=3), deliver=lambda s, b: sent.append((s, b))) == []
    assert lr.spend_alerts(NOON + timedelta(days=1), deliver=lambda s, b: sent.append((s, b))) == ["[AI-BUDGET] cycle credit used up"]
    assert len(sent) == 2 and "@" not in sent[0][1]


def test_budget_report_has_the_cycle_and_the_providers():
    ac.book_free("groq", "openai/gpt-oss-120b", "brain", "listing_text", now=NOON)
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.05, NOON), 0.04)
    rep = ac.budget_report(NOON)
    assert rep["budget_mode"] == "cycle" and rep["cycle"]["by_provider"] == {"groq": 0.0, "anthropic": 0.04}
    assert {"start", "end", "spent_usd", "cap_usd", "paced_daily_cap_usd", "days_left", "used_up"} <= set(rep["cycle"])


# -- $0 bookings, golden gate, telemetry, the single call site -----------------------------------------------------------------------------
def test_free_tier_calls_are_booked_at_zero_with_provider_and_model():
    go(schema=SCHEMA, transports={"gemini_free": Rec(gemini('{"label":"fixer"}'))})
    ev = ac.raw_events()[-1]
    assert ev["provider"] == "gemini_free" and ev["model"] == lr.gemini_model() and ev["cost"] == 0.0 and ev["job"] == "listing_text"


def test_gemini_paid_is_reserved_and_settled_at_its_real_price(monkeypatch):
    monkeypatch.setenv("LLM_GEMINI_PAID", "on")
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "gem-paid-TEST")
    rec = Rec(gemini('{"label":"fixer"}'))
    res = go(job="inbound_triage", schema=SCHEMA, force_provider="gemini_paid", transports={"gemini_paid": rec})
    assert rec.calls[0]["headers"]["x-goog-api-key"] == "gem-paid-TEST"
    assert res.cost == pytest.approx((900 * 0.75 + 40 * 3.75) / 1e6)
    ev = ac.raw_events()[-1]
    assert ev["provider"] == "gemini_paid" and ev["cost"] == pytest.approx(res.cost)
    jan = datetime(2027, 1, 2, 12, 0, tzinfo=ET)
    assert lr.gemini_paid_price(jan) == (1.50, 7.50)


def test_gemini_paid_is_off_unless_switched_on(monkeypatch):
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "gem-paid-TEST")
    assert not lr.PROVIDERS["gemini_paid"].configured()
    monkeypatch.setenv("LLM_GEMINI_PAID", "on")
    assert lr.PROVIDERS["gemini_paid"].configured()


def test_golden_summary_and_force():
    sys.path.insert(0, str(ROOT / "scripts"))
    import replay_golden as rg
    results = [{"case": "a", "expect": "SEND_OPENING", "got": "SEND_OPENING", "ok": True, "failed": [], "sent": "no"},
               {"case": "b", "expect": "BLOCKED:V4", "got": "BLOCKED:V4", "ok": True, "failed": ["V4"], "sent": "no"},
               {"case": "c", "expect": "SEND_OPENING", "got": "BLOCKED:V2", "ok": False, "failed": ["V2"], "sent": "no"}]
    s = rg.golden_summary(results, "gemini_paid", "gemini-3.8-flash", NOON)
    assert (s["total"], s["passed"], s["gate_failures"]) == (3, 2, 1) and s["pass_rate"] == pytest.approx(0.6667)
    path = rg.write_golden(results, "gemini_paid", "gemini-3.8-flash", NOON)
    assert path.name == "golden_gemini_paid_20261210.json" and json.loads(path.read_text())["gate_failures"] == 1
    assert not lr.golden_ok("gemini_paid")
    with pytest.raises(SystemExit):
        rg.main(["--provider", "gemini_paid"])                            # needs --live


def test_force_sends_every_call_to_one_provider_through_the_same_class_gate(monkeypatch):
    monkeypatch.setattr(lr, "FORCE", ("groq", "openai/gpt-oss-120b"))
    q = Rec(groq('{"label":"fixer"}'))
    assert go(schema=SCHEMA, transports={"groq": q}).provider == "groq"
    with pytest.raises(lr.DataClassRefused):
        go(messages=[{"role": "user", "content": '{"ceiling": 1}'}], transports={"groq": q})
    assert len(q.calls) == 1


def test_ac_call_is_reached_only_from_the_router():
    out = subprocess.run(["grep", "-rn", "--include=*.py", "ac.call(", "engine", "scripts"], cwd=ROOT, capture_output=True, text=True).stdout
    offenders = [ln for ln in out.splitlines() if not ln.startswith("engine/llm_router.py")]
    assert offenders == []


def test_ping_all_never_prints_a_key():
    lines = lr.ping_all(transports={"anthropic": Rec(claude("OK")), "gemini_free": Rec(gemini("OK")), "groq": Rec(groq("OK"))}, now=NOON)
    text = "\n".join(lines)
    assert "gemini_free" in text and "groq" in text and "anthropic" in text and "gemini_paid" in text
    assert "TEST" not in text and "gsk_" not in text and "sk-ant" not in text
    assert any(ln.startswith("gemini_paid") and "no_key" in ln for ln in lines)
