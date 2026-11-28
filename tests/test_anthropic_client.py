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
    # one huge-output request cannot start when its worst case would cross the $4.50 day
    with pytest.raises(ac.BudgetExceeded) as e:
        go(Fake(reply("x")), model=ac.OPUS, max_tokens=240_000, group="brain")
    assert e.value.kind == "daily_cap"
    assert ac.spent(NOON)["sprint"] == 0 and _open() == {}


def _open():
    return json.loads(ac.ledger_path().read_text())["open"] if ac.ledger_path().exists() else {}


def test_group_caps_split_the_daily_budget():
    fake = Fake(reply("x", usage={"input_tokens": 10, "output_tokens": 10}))
    for _ in range(3):                                                  # 3 x $1.00 of the brain's $1.75 share
        ac.settle(ac.reserve(ac.SONNET, "brain", "seed", 0.01, NOON), 0.60)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "brain", "x", 0.2, NOON)
    assert e.value.kind == "group_cap"
    ac.reserve(ac.SONNET, "negotiator", "x", 0.2, NOON)                 # the other group still has room
    assert fake.calls == []


def test_sprint_cap_85_dollars():
    d1 = NOON
    for i in range(18):                                                 # 18 days x $4.50 = $81 booked
        day = d1 - timedelta(days=i + 1)
        ac.settle(ac.reserve(ac.SONNET, "misc", "seed", 0.01, day), 4.50)
    assert ac.spent(NOON)["sprint"] == pytest.approx(81.0)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "misc", "x", 4.2, NOON)
    assert e.value.kind == "sprint_cap"
    ac.reserve(ac.SONNET, "misc", "x", 3.9, NOON)


def test_nothing_runs_after_the_credit_expires_dec_17_7pm_et():
    before = datetime(2026, 12, 17, 18, 59, tzinfo=ET)
    after = datetime(2026, 12, 17, 19, 0, tzinfo=ET)
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "x", 0.01, before), 0.0)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.SONNET, "negotiator", "x", 0.01, after)
    assert e.value.kind == "expired"
    assert ac.budget_report(after)["credit_expires_et"].startswith("2026-12-17T19:00")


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
