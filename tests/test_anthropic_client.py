"""engine/anthropic_client.py: the stdlib Messages API client and its spend ledger. No network: a fake transport answers; every key, address and number is invented."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from engine import anthropic_client as ac

ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 11, 30, 12, 0, tzinfo=ET)
KEY = "sk-ant-api03-TESTKEY-0000000000000000"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    return tmp_path


def reply(payload, *, usage=None, stop="end_turn", model=ac.SONNET, status=200):
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": stop,
            "content": [{"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload)}],
            "usage": usage or {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
    return status, {"request-id": "req_1"}, json.dumps(body).encode()


class Fake:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, json.loads(body)))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def go(fake, **kw):
    kw.setdefault("system", "sys")
    kw.setdefault("messages", [{"role": "user", "content": "hi"}])
    kw.setdefault("max_tokens", 500)
    kw.setdefault("group", "negotiator")
    kw.setdefault("job", "t")
    return ac.call(kw.pop("model", ac.SONNET), transport=fake, now=kw.pop("now", NOON), sleep=lambda s: None, **kw)


def test_request_shape_follows_the_current_api_no_removed_parameters():
    fake = Fake(reply({"a": 1}))
    go(fake, schema={"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"], "additionalProperties": False}, effort="low",
       system=[ac.cached("rules")], tools=None)
    url, headers, body = fake.calls[0]
    assert url == "https://api.anthropic.com/v1/messages" and headers["x-api-key"] == KEY and headers["anthropic-version"] == "2023-06-01"
    for removed in ("temperature", "top_p", "top_k", "tool_choice", "thinking", "budget_tokens"):
        assert removed not in body, removed
    assert body["output_config"]["effort"] == "low" and body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][-1]["role"] == "user"                      # no assistant prefill (removed on these models)
    assert "tools" not in body


def test_a_structured_answer_is_parsed_and_costed_from_real_usage():
    fake = Fake(reply({"a": 1}, usage={"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 0}))
    res = go(fake, schema={"type": "object"})
    assert res.data == {"a": 1} and res.cost == pytest.approx(2.00 + 1.00 + 0.10)             # input + output + cache read at $0.10 / MTok
    assert ac.spent(NOON)["day"] == pytest.approx(res.cost)


@pytest.mark.parametrize("model,usage,expected", [
    (ac.HAIKU, {"input_tokens": 50_000, "output_tokens": 50_000}, 0.005 + 0.025),
    (ac.SONNET, {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}, 2.00 + 10.00 + 2.50),
    (ac.OPUS, {"input_tokens": 500_000, "output_tokens": 100_000, "cache_read_input_tokens": 500_000}, 2.00 + 2.00 + 0.10),
    (ac.HAIKU, {"input_tokens": 200_000, "output_tokens": 0}, 0.50 * 0.2),                   # above 100K prompt tokens Haiku 5.5 is $0.50 / $2.50
    (ac.HAIKU, {"input_tokens": 1_000_000, "output_tokens": 1_000_000}, 0.50 + 2.50),
])
def test_cost_math(model, usage, expected):
    assert ac.actual_cost(model, usage) == pytest.approx(expected)


def test_an_unknown_model_is_refused_before_any_money_moves():
    with pytest.raises(ac.ApiError) as e:
        go(Fake(reply("x")), model="claude-mystery-9")
    assert e.value.kind == "no_price" and ac.spent(NOON)["sprint"] == 0


def test_no_key_means_no_call_and_no_spend(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    fake = Fake(reply("x"))
    with pytest.raises(ac.NoKey):
        go(fake)
    assert fake.calls == [] and ac.spent(NOON)["sprint"] == 0


def test_the_key_is_read_from_the_env_file_and_never_printed(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    env = tmp_path / ".env"
    env.write_text(f"OTHER=1\nANTHROPIC_API_KEY='{KEY}'\n")
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(env))
    assert ac.api_key() == KEY and ac.has_key()
    fake = Fake(reply({}, status=401) if False else (401, {}, json.dumps({"type": "error", "error": {"type": "authentication_error", "message": f"bad key {KEY}"}}).encode()))
    with pytest.raises(ac.ApiError) as e:
        go(fake)
    assert KEY not in str(e.value) and "sk-ant-***" in str(e.value) or "***" in str(e.value)


def test_daily_cap_is_enforced_with_a_worst_case_reservation():
    # one huge-output request cannot start when its worst case would cross the $5.50 day
    with pytest.raises(ac.BudgetExceeded) as e:
        go(Fake(reply("x")), model=ac.OPUS, max_tokens=300_000, group="brain")
    assert e.value.kind == "daily_cap"
    assert ac.spent(NOON)["sprint"] == 0 and _open() == {}


def _open():
    return json.loads(ac.ledger_path().read_text())["open"] if ac.ledger_path().exists() else {}


def test_group_caps_split_the_daily_budget():
    fake = Fake(reply("x", usage={"input_tokens": 10, "output_tokens": 10}))
    for _ in range(3):                                                  # 3 x $0.70 of the brain's $2.25 share
        ac.settle(ac.reserve(ac.SONNET, "brain", "seed", 0.01, NOON), 0.70)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "brain", "x", 0.2, NOON)
    assert e.value.kind == "group_cap"
    ac.reserve(ac.SONNET, "negotiator", "x", 0.2, NOON)                 # the other group still has room
    assert fake.calls == []


def test_sprint_cap_92_dollars():
    d1 = NOON
    for i in range(18):                                                 # 18 days x $4.90 = $88.20 booked
        day = d1 - timedelta(days=i + 1)
        ac.settle(ac.reserve(ac.SONNET, "misc", "seed", 0.01, day), 4.90)
    assert ac.spent(NOON)["sprint"] == pytest.approx(88.2)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "misc", "x", 4.2, NOON)
    assert e.value.kind == "sprint_cap"
    with pytest.raises(ac.BudgetExceeded,match="daily cap"):
        ac.reserve(ac.SONNET, "misc", "x", 3.7, NOON)
    ac.reserve(ac.SONNET,"misc","x",0.1,NOON)


def test_nothing_runs_after_the_sprint_cutoff_dec_17_630pm_et():
    before = datetime(2026, 12, 17, 18, 29, tzinfo=ET)
    after = datetime(2026, 12, 17, 18, 30, tzinfo=ET)
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "x", 0.01, before), 0.0)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "negotiator", "x", 0.01, after)
    assert e.value.kind == "expired"
    assert ac.budget_report(after)["credit_expires_et"].startswith("2026-12-17T18:30")


def test_a_crashed_process_reservation_is_booked_not_forgotten():
    rid = ac.reserve(ac.SONNET, "negotiator", "x", 0.40, NOON)
    later = NOON + timedelta(minutes=30)
    ac.reserve(ac.SONNET, "negotiator", "y", 0.01, later)
    raw = json.loads(ac.ledger_path().read_text())
    assert rid not in raw["open"] and any(e.get("note", "").startswith("reservation expired") and e["cost"] == 0.40 for e in raw["events"])


@pytest.mark.parametrize("stop,kind", [("refusal", "refusal"), ("max_tokens", "truncated")])
def test_a_refusal_or_a_truncated_answer_is_an_error_never_a_result(stop, kind):
    with pytest.raises(ac.ApiError) as e:
        go(Fake(reply("partial", stop=stop)))
    assert e.value.kind == kind
    assert ac.spent(NOON)["day"] > 0                                    # the tokens were really used and are booked


def test_invalid_json_under_a_schema_is_discarded():
    with pytest.raises(ac.ApiError) as e:
        go(Fake(reply("not json at all")), schema={"type": "object"})
    assert e.value.kind == "bad_schema"


def test_http_errors_release_the_reservation_and_report_retryability():
    err = (400, {}, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}}).encode())
    with pytest.raises(ac.ApiError) as e:
        go(Fake(err))
    assert e.value.status == 400 and not e.value.retryable and ac.spent(NOON)["sprint"] == 0 and _open() == {}


def test_429_is_retried_then_succeeds():
    busy = (429, {"retry-after": "1"}, json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}}).encode())
    fake = Fake(busy, reply({"ok": True}))
    res = go(fake, schema={"type": "object"})
    assert len(fake.calls) == 2 and res.data == {"ok": True}


def test_a_timeout_after_sending_stays_booked_at_the_worst_case():
    fake = Fake(TimeoutError("read"))
    with pytest.raises(ac.ApiError) as e:
        go(fake, max_tokens=1000)
    assert e.value.kind == "network" and len(fake.calls) == 3 and ac.spent(NOON)["sprint"] > 0


def test_ping_is_one_cheap_call():
    out = None
    import engine.anthropic_client as mod
    orig = mod.https_transport
    mod.https_transport = Fake(reply("OK", model=ac.HAIKU, usage={"input_tokens": 20, "output_tokens": 5}))
    try:
        out = ac.ping()
    finally:
        mod.https_transport = orig
    assert out["ok"] and out["reply"] == "OK" and out["cost_usd"] < 0.001


def test_set_anthropic_key_writes_one_line_keeps_the_rest_and_locks_the_file(tmp_path, monkeypatch):
    import importlib.util
    import stat
    spec = importlib.util.spec_from_file_location("set_key", "scripts/set_anthropic_key.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text("DB_SYNC_KEY=abc\nANTHROPIC_API_KEY=old\nSMTP_USER=x@example.com\n")
    mod.write_key(KEY, env)
    text = env.read_text()
    assert text.count("ANTHROPIC_API_KEY=") == 1 and f"ANTHROPIC_API_KEY={KEY}" in text and "DB_SYNC_KEY=abc" in text and "SMTP_USER=x@example.com" in text
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_set_anthropic_key_refuses_something_that_is_not_a_key(monkeypatch, capsys, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("set_key2", "scripts/set_anthropic_key.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setattr(mod.getpass, "getpass", lambda prompt="": "hunter2")
    assert mod.main([]) == 1 and not (tmp_path / ".env").exists()


# ---------------------------------------------------------------------------------------------------------------------------------
# 2026-11-28: 1-hour cache TTL, prices by cache TTL, batch pricing, the server-side fallback, no sampling parameters anywhere, no retired model ids
# ---------------------------------------------------------------------------------------------------------------------------------
FORBIDDEN_KEYS = ("temperature", "top_p", "top_k", "budget_tokens", "thinking", "tool_choice", "prefill")


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def test_cached_blocks_default_to_five_minutes_and_take_a_one_hour_ttl():
    assert ac.cached("x") == {"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}
    assert ac.cached("x", ttl="1h") == {"type": "text", "text": "x", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
    assert ac.cached("x", ttl="5m")["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
    with pytest.raises(ValueError):
        ac.cached("x", ttl="2h")


@pytest.mark.parametrize("model", [ac.HAIKU, ac.SONNET, ac.OPUS])
@pytest.mark.parametrize("schema,effort,tools,system", [(None, None, None, "sys"), ({"type": "object"}, "medium", None, [ac.cached("s", ttl="1h")]), (None, "low", [{"name": "x"}], [ac.cached("s")]),
                                                         ({"type": "object"}, "high", None, "")])
def test_no_request_body_ever_carries_a_sampling_thinking_prefill_or_forced_tool_parameter(model, schema, effort, tools, system):
    for fb in (False, True):
        body = ac.build_body(model, system, [{"role": "user", "content": "hi"}], max_tokens=100, schema=schema, effort=effort, tools=tools, fallbacks=fb)
        keys = set(_walk_keys(body))
        assert not keys & set(FORBIDDEN_KEYS), keys & set(FORBIDDEN_KEYS)
        assert body["messages"][-1]["role"] == "user"                                      # never an assistant prefill


@pytest.mark.parametrize("model", [ac.HAIKU, ac.SONNET, ac.OPUS])
def test_every_body_sent_by_call_and_ping_is_clean(model, monkeypatch):
    fake = Fake(reply({"a": 1}, model=model))
    go(fake, model=model, schema={"type": "object"}, effort="medium", system=[ac.cached("rules", ttl="1h")])
    monkeypatch.setattr(ac, "https_transport", Fake(reply("OK", model=ac.HAIKU, usage={"input_tokens": 20, "output_tokens": 5})))
    ac.ping()
    ac.ping(ac.SONNET)
    bodies = [c[2] for c in fake.calls] + [c[2] for c in ac.https_transport.calls]
    assert len(bodies) == 3
    for body in bodies:
        assert not set(_walk_keys(body)) & set(FORBIDDEN_KEYS) and body["messages"][-1]["role"] == "user"


def test_the_one_hour_ttl_reaches_the_wire_and_the_reservation_uses_the_one_hour_write_rate():
    fake = Fake(reply({"a": 1}))
    go(fake, system=[ac.cached("rules", ttl="1h")], schema={"type": "object"}, max_tokens=1000)
    assert fake.calls[0][2]["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert ac.worst_case(ac.SONNET, 30000, 1000, one_hour=True) > ac.worst_case(ac.SONNET, 30000, 1000)
    assert ac.worst_case(ac.SONNET, 30000, 1000, one_hour=True) == pytest.approx(((30000 / 1.5 + 500) * 4.00 + 1000 * 10.0) / 1e6, abs=1e-6)
    assert ac.has_1h_cache({"system": [ac.cached("x", ttl="1h")]}) and not ac.has_1h_cache({"system": [ac.cached("x")]}) and not ac.has_1h_cache({"a": [{"b": 1}]})
    seen = {}

    def spy(url, headers, body, timeout):
        seen.update(json.loads(ac.ledger_path().read_text())["open"])
        return reply({"a": 1})
    go(spy, system=[ac.cached("r" * 30000, ttl="1h")], max_tokens=1000)
    (o,) = seen.values()
    go(spy, system=[ac.cached("r" * 30000)], max_tokens=1000)
    assert o["reserve"] > ac.worst_case(ac.SONNET, 30000, 1000)                               # the 1-hour block reserved at $4.00 / MTok, not $2.50


OPERATOR_RATES = {ac.SONNET: (2.00, 10.00, 0.10, 2.50, 4.00), ac.HAIKU: (0.10, 0.50, 0.01, 0.125, 0.20), ac.OPUS: (4.00, 20.00, 0.20, 5.00, 8.00)}


@pytest.mark.parametrize("model", [ac.HAIKU, ac.SONNET, ac.OPUS])
def test_the_ledger_prices_are_at_least_the_operators_november_rates_for_every_token_class(model):
    p_in, p_out, p_read, w5, w1 = OPERATOR_RATES[model]
    n = 50_000                                                                              # under 100K prompt tokens (above it Haiku 5.5 is 5x)
    one = lambda **u: ac.actual_cost(model, u) * 1e6 / n                                    # noqa: E731  (USD per MTok)
    assert one(input_tokens=n) == pytest.approx(p_in)
    assert one(output_tokens=n) == pytest.approx(p_out)
    assert one(cache_read_input_tokens=n) >= p_read - 1e-9
    assert one(cache_creation_input_tokens=n, cache_creation={"ephemeral_5m_input_tokens": n, "ephemeral_1h_input_tokens": 0}) == pytest.approx(w5)
    assert one(cache_creation_input_tokens=n, cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": n}) == pytest.approx(w1)
    assert ac.WRITE_1H[model] == w1 and ac.PRICES[model][3] == w5


def test_cache_writes_are_booked_by_the_ttl_breakdown_the_unaccounted_rest_at_the_dearer_rate_and_a_1h_request_without_a_breakdown_at_1h():
    u = {"cache_creation_input_tokens": 2_000_000, "cache_creation": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 500_000}}
    assert ac.actual_cost(ac.SONNET, u) == pytest.approx(1 * 2.50 + 0.5 * 4.00 + 0.5 * 4.00)      # the 500K the breakdown does not explain is booked at 1 h
    plain = {"cache_creation_input_tokens": 1_000_000}
    assert ac.actual_cost(ac.SONNET, plain) == pytest.approx(2.50) and ac.actual_cost(ac.SONNET, plain, assume_1h=True) == pytest.approx(4.00)
    long_h = {"input_tokens": 200_000, "cache_creation_input_tokens": 100_000, "cache_creation": {"ephemeral_1h_input_tokens": 100_000}}
    assert ac.actual_cost(ac.HAIKU, long_h) == pytest.approx((200_000 * 0.50 + 100_000 * 1.00) / 1e6)       # above 100K prompt tokens Haiku 5.5 is 5x


def test_a_real_call_books_the_breakdown_into_the_ledger():
    usage = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 3000,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 3000}}
    res = go(Fake(reply({"a": 1}, usage=usage)), schema={"type": "object"}, system=[ac.cached("x", ttl="1h")])
    assert res.cost == pytest.approx((1000 * 2.0 + 100 * 10.0 + 3000 * 4.0) / 1e6)
    ev = json.loads(ac.ledger_path().read_text())["events"][-1]
    assert ev["usage"]["cache_creation"]["ephemeral_1h_input_tokens"] == 3000


def test_batch_pricing_is_half_and_the_helpers_reserve_and_book_through_the_same_ledger():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
    for m in (ac.HAIKU, ac.SONNET, ac.OPUS):
        assert ac.actual_cost(m, u, batch=True) == pytest.approx(0.5 * ac.actual_cost(m, u))
        assert ac.worst_case(m, 90000, 2000, batch=True) == pytest.approx(0.5 * ac.worst_case(m, 90000, 2000), abs=1e-6)
    rid = ac.reserve_batch(ac.SONNET, "brain", "batch-job", 60000, 1500, n=10, now=NOON)
    assert ac.spent(NOON, group="brain")["day"] == pytest.approx(10 * ac.worst_case(ac.SONNET, 60000, 1500, batch=True), abs=1e-4)
    cost = ac.book_batch(rid, ac.SONNET, [{"input_tokens": 1000, "output_tokens": 200}] * 10)
    assert cost == pytest.approx(10 * (1000 * 2.0 + 200 * 10.0) / 1e6 * 0.5) and ac.spent(NOON, group="brain")["day"] == pytest.approx(cost, abs=1e-4)
    rid2 = ac.reserve_batch(ac.SONNET, "brain", "batch-job", 60000, 1500, now=NOON)
    ac.settle(rid2, None)
    assert ac.spent(NOON, group="brain")["day"] == pytest.approx(cost, abs=1e-4)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve_batch(ac.OPUS, "brain", "huge", 1_000_000, 100_000, n=20, now=NOON)           # batch reservations obey the same caps


def test_the_batch_body_never_carries_the_fallback_field():
    assert "fallbacks" not in ac.build_body(ac.SONNET, "s", [{"role": "user", "content": "x"}], max_tokens=10)


@pytest.mark.parametrize("model,expect", [(ac.SONNET, True), (ac.OPUS, True), (ac.HAIKU, False)])
def test_the_server_side_fallback_goes_only_to_sonnet_and_opus_never_haiku(model, expect):
    fake = Fake(reply({"a": 1}, model=model))
    go(fake, model=model, schema={"type": "object"})
    _, headers, body = fake.calls[0]
    assert (body.get("fallbacks") == "default") is expect and (headers.get("anthropic-beta") == "server-side-fallback-2026-07-01") is expect
    assert ("anthropic-beta" in headers) is expect and ("fallbacks" in body) is expect
    assert ac.uses_fallbacks(model) is expect
    assert ac.build_body(model, "s", [{"role": "user", "content": "x"}], max_tokens=10, fallbacks=True).get("fallbacks", None) == ("default" if expect else None)


def test_the_fallback_can_be_switched_off_by_the_module_constant(monkeypatch):
    monkeypatch.setattr(ac, "FALLBACKS_ENABLED", False)
    fake = Fake(reply("x"))
    go(fake)
    assert "fallbacks" not in fake.calls[0][2] and "anthropic-beta" not in fake.calls[0][1]


@pytest.fixture()
def _fb_reset():
    ac._fallbacks_rejected = False
    yield
    ac._fallbacks_rejected = False


def _err(msg, status=400):
    return status, {}, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": msg}}).encode()


@pytest.mark.parametrize("msg", ["fallbacks: Extra inputs are not permitted", "unknown beta: server-side-fallback-2026-07-01", "Unknown field fallbacks"])
def test_a_400_about_the_fallback_field_retries_once_without_it_and_remembers(_fb_reset, msg):
    fake = Fake(_err(msg), reply({"a": 1}))
    res = go(fake, schema={"type": "object"})
    assert res.data == {"a": 1} and len(fake.calls) == 2
    assert "fallbacks" in fake.calls[0][2] and "anthropic-beta" in fake.calls[0][1]
    assert "fallbacks" not in fake.calls[1][2] and "anthropic-beta" not in fake.calls[1][1] and ac._fallbacks_rejected is True
    fake2 = Fake(reply({"a": 2}))
    go(fake2, schema={"type": "object"})
    assert "fallbacks" not in fake2.calls[0][2]                                              # remembered for the process
    assert ac.spent(NOON)["sprint"] > 0 and _open() == {}


def test_the_fallback_retry_happens_once_and_an_unrelated_400_never_retries(_fb_reset):
    fake = Fake(_err("fallbacks: Extra inputs are not permitted"), _err("fallbacks: Extra inputs are not permitted"))
    with pytest.raises(ac.ApiError) as e:
        go(fake)
    assert e.value.status == 400 and len(fake.calls) == 2 and _open() == {}
    ac._fallbacks_rejected = False
    fake2 = Fake(_err("max_tokens: must be greater than 0"))
    with pytest.raises(ac.ApiError):
        go(fake2)
    assert len(fake2.calls) == 1 and ac._fallbacks_rejected is False


def test_a_response_served_by_another_model_is_booked_at_the_surcharge(_fb_reset):
    other = reply({"a": 1}, model="fallback-model-x", usage={"input_tokens": 1_000_000, "output_tokens": 0})
    res = go(Fake(other), schema={"type": "object"})
    assert res.cost == pytest.approx(2.00 * ac.FALLBACK_COST_MULT) and res.model == "fallback-model-x"


def test_only_the_three_current_model_ids_appear_anywhere_in_tracked_files():
    import re
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    allowed = {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}
    pat = re.compile(r"claude-(?:instant|\d|(?:sonnet|opus|haiku|fable|mythos)-\d)[0-9a-z.-]*")
    files = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True).stdout.splitlines()
    bad = []
    for f in files:
        p = root / f
        if f.endswith("test_anthropic_client.py") or not p.is_file() or p.suffix.lower() in {".png", ".jpg", ".pdf", ".ico", ".xz", ".enc", ".gif", ".svg", ".woff", ".woff2"}:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for m in pat.finditer(text):
            tok = m.group(0).rstrip(".-")
            if tok not in allowed:
                bad.append(f"{f}: {tok}")
    assert not bad, bad[:10]


# -- image blocks are reserved at an image-token estimate, never at their base64 characters (2026-11-28) ------------------------------------
def _image_message(n_bytes: int) -> list[dict]:
    import base64
    data = base64.standard_b64encode(b"\xff" * n_bytes).decode("ascii")
    return [{"role": "user", "content": [{"type": "text", "text": "Describe the house."},
                                         {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}]}]


def test_request_chars_counts_an_image_as_about_1600_tokens_not_its_base64():
    body = ac.build_body(ac.SONNET, "sys", _image_message(500_000), max_tokens=500)
    assert len(json.dumps(body)) > 600_000                                  # the base64 alone is ~667,000 characters
    est = ac.request_chars(body)
    assert est < 10_000                                                      # 1,600 tokens x 1.5 characters + a few hundred of JSON
    assert est == pytest.approx(ac.IMAGE_TOKENS_RESERVED * ac.CHARS_PER_TOKEN, abs=600)
    twice = _image_message(1000)
    twice[0]["content"].append(twice[0]["content"][1])
    assert ac.request_chars(ac.build_body(ac.SONNET, "sys", twice, max_tokens=5)) - ac.request_chars(ac.build_body(ac.SONNET, "sys", _image_message(1000), max_tokens=5)) == \
        pytest.approx(ac.IMAGE_TOKENS_RESERVED * ac.CHARS_PER_TOKEN, abs=40)
    assert ac.request_chars({"a": "text only"}) == len(json.dumps({"a": "text only"}))      # text is counted as sent


def test_a_500kb_image_reserves_the_image_token_estimate(tmp_path):
    seen = {}

    def transport(url, headers, body, timeout):
        led = json.loads(ac.ledger_path().read_text())
        seen["reserve"] = list(led["open"].values())[0]["reserve"]
        return reply({"ok": True}, usage={"input_tokens": 2000, "output_tokens": 100})
    go(transport, messages=_image_message(500_000), max_tokens=500)
    expected = ac.worst_case(ac.SONNET, ac.request_chars(ac.build_body(ac.SONNET, "sys", _image_message(500_000), max_tokens=500)), 500)
    naive = ac.worst_case(ac.SONNET, 667_000, 500)                           # what counting the base64 as text used to reserve
    assert seen["reserve"] == pytest.approx(expected, abs=1e-4)             # (the live request also carries the fallbacks field)
    assert seen["reserve"] < 0.02 and naive > 0.5


def test_the_image_estimate_is_the_documented_1600_tokens():
    assert ac.IMAGE_TOKENS_RESERVED == 1_600
    one = ac.request_chars(ac.build_body(ac.SONNET, "s", _image_message(2000), max_tokens=5))
    none = ac.request_chars(ac.build_body(ac.SONNET, "s", [{"role": "user", "content": [{"type": "text", "text": "Describe the house."}]}], max_tokens=5))
    assert one - none == pytest.approx(1600 * 1.5, abs=60)
