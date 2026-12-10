"""v6.8 AI redraft loop, reply outcomes, the 10-minute reply SLA and the daily [SELF-HEAL].

No real API: SMS redrafts patch engine.llm_router.call, e-mail redrafts use the scripted fake transport from test_ai_negotiator. Every
name, street, number and address is invented ("12 Example Ave", "Pat Example")."""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_ai_negotiator import D, GOOD, MON_10, ai, llm_log, run, setup          # noqa: F401  (the `ai` fixture is re-exported on purpose)
from test_auto_negotiator import hub                                     # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import anthropic_client as ac                                # noqa: E402
from engine import llm_router, redraft, reply_sla, telemetry, unanswered  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)                            # noon Eastern


@pytest.fixture()
def tel(monkeypatch, tmp_path):
    monkeypatch.setenv("WHOLESALE_TELEMETRY_DB", str(tmp_path / "tel.sqlite"))


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("WHOLESALE_TELEMETRY_DB", str(tmp_path / "tel.sqlite"))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "desk"))
    return tmp_path


class _Res:
    def __init__(self, text):
        self.text, self.data, self.model, self.provider, self.usage, self.cost = text, None, "m", "anthropic", {}, 0.0


@pytest.fixture()
def sms(monkeypatch, scratch):
    from engine import sms_negotiator
    monkeypatch.setattr(ac, "api_key", lambda: "k")
    monkeypatch.setattr(ac, "ai_window", lambda now=None: True)
    calls: list[dict] = []
    answers: list = []

    def fake(**kw):
        calls.append(kw)
        nxt = answers.pop(0) if answers else ""
        if isinstance(nxt, Exception):
            raise nxt
        return _Res(nxt)

    monkeypatch.setattr(llm_router, "call", fake)
    return type("S", (), {"mod": sms_negotiator, "calls": calls, "answers": answers})


BAD = "I'll swing by the house Thursday to see it."
FIXED = "Thanks. Is 12 Example Ave vacant or occupied right now?"


def _choose(s, first=BAD):
    s.answers.insert(0, first)                       # the first model call writes the draft, then any redrafts
    reply = s.mod.Reply((first,), "d1")
    return s.mod._choose(reply, [], {}, NOW, inbound="Got your note about 12 Example Ave.", deal={"id": "d1"})


def _outcomes():
    return telemetry.reply_outcomes_since(NOW - timedelta(days=1))


# -- the shared loop ---------------------------------------------------------------------------------------------------------------------
def test_redraft_routes_through_the_reply_bucket_and_never_calls_the_client_directly():
    assert llm_router.JOB_ROUTE["redraft"] == "reply" and redraft.JOB == "redraft"
    assert ac.bucket("disposition", "redraft") == "reply"
    src = (ROOT / "engine" / "redraft.py").read_text()
    assert "ac.call(" not in src and "llm_router.call(" in src


def test_run_stops_at_the_first_draft_that_passes_and_feeds_back_the_last_reasons(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "k")
    monkeypatch.setattr(ac, "ai_window", lambda now=None: True)
    seen = []
    drafts = iter(["bad one", "bad two", "good"])

    def attempt(model, notes, i):
        seen.append((model, notes))
        return next(drafts)

    out = redraft.run(first_reasons=["meeting proposed"], attempt=attempt, check=lambda c: [] if c == "good" else [f"refused {c}"], now=NOW)
    assert out.ok and out.text == "good" and out.attempts == 3
    assert [m for m, _ in seen] == [ac.HAIKU, ac.HAIKU, ac.SONNET]
    assert "meeting proposed" in seen[0][1] and "refused bad two" in seen[2][1]


def test_run_ends_on_budget_and_api_errors_and_when_disabled(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "k")
    monkeypatch.setattr(ac, "ai_window", lambda now=None: True)

    def broke(*_):
        raise ac.BudgetExceeded("cap")

    out = redraft.run(first_reasons=["x"], attempt=broke, check=lambda c: [], now=NOW)
    assert not out.ok and out.error.startswith("budget") and out.attempts == 1
    out = redraft.run(first_reasons=["x"], attempt=lambda *a: (_ for _ in ()).throw(OSError("down")), check=lambda c: [], now=NOW)
    assert out.error.startswith("api")
    monkeypatch.setattr(ac, "api_key", lambda: "")
    out = redraft.run(first_reasons=["x"], attempt=lambda *a: "good", check=lambda c: [], now=NOW)
    assert out.error == "disabled" and out.attempts == 0


def test_a_check_that_crashes_refuses_the_draft(monkeypatch):
    monkeypatch.setattr(ac, "api_key", lambda: "k")
    monkeypatch.setattr(ac, "ai_window", lambda now=None: True)
    out = redraft.run(first_reasons=["x"], attempt=lambda *a: "draft", check=lambda c: 1 / 0, now=NOW, model_ids=("h",))
    assert not out.ok and any("check error" in r for r in out.reasons)


def test_reason_codes_are_short_classes_never_text():
    assert redraft.reason_code("V9: em-dash in the body") == "email_v9"
    assert redraft.reason_code("proposes an in-person meeting") == "in_person"
    assert redraft.reason_code("greeting problem: Hi partner") == "greeting"
    assert redraft.codes(["repeat of a text already sent", "same text twice", ""]) == ["repeat"]


# -- SMS ---------------------------------------------------------------------------------------------------------------------------------
def test_an_sms_draft_the_gates_refuse_is_rewritten_by_the_model_and_recorded_as_ai_redraft(sms):
    sms.answers.append(FIXED)
    out = _choose(sms)
    assert out and "vacant or occupied" in str(out)
    first, call = sms.calls
    assert first["job"] == "sms_negotiator"
    assert call["job"] == "redraft" and call["force_provider"] == "anthropic" and call["force_model"] == ac.HAIKU
    assert "previous draft was refused" in call["messages"][0]["content"]
    rows = _outcomes()
    assert [r["source"] for r in rows] == ["ai_redraft"] and rows[0]["attempts"] == 1 and "in_person" in rows[0]["reasons"]
    assert "12 Example" not in json.dumps(rows)


def test_a_clean_first_draft_needs_no_redraft(sms):
    out = _choose(sms, first=FIXED)
    assert out and [c["job"] for c in sms.calls] == ["sms_negotiator"] and [r["source"] for r in _outcomes()] == ["ai"]


def test_three_refused_redrafts_fall_back_to_the_templates(sms):
    sms.answers.extend([BAD, BAD, BAD])
    out = _choose(sms)
    reds = [c for c in sms.calls if c["job"] == "redraft"]
    assert len(reds) == 3 and [c["force_model"] for c in reds] == [ac.HAIKU, ac.HAIKU, ac.SONNET]
    assert out is None or "swing by" not in str(out)
    assert _outcomes()[0]["source"] in {"template", "human", "none"}


def test_a_budget_stop_ends_the_redraft_after_one_try(sms):
    sms.answers.append(ac.BudgetExceeded("cap"))
    _choose(sms)
    assert [c["job"] for c in sms.calls] == ["sms_negotiator", "redraft"] and _outcomes()[0]["source"] != "ai_redraft"


def test_the_switch_off_means_no_redraft(sms, monkeypatch):
    monkeypatch.setattr(sms.mod, "REDRAFT", False)
    _choose(sms)
    assert [c["job"] for c in sms.calls] == ["sms_negotiator"]


# -- e-mail ------------------------------------------------------------------------------------------------------------------------------
def _email_script(bad_always=False):
    def script(facts, req):
        user = json.dumps(req.get("messages"))
        if "REFUSED DRAFT BODY" in user and not bad_always:
            return D("ASK_FACTS", GOOD)
        return D("ASK_FACTS", "Hi Pat,\n\nFunds are ready. Is it vacant?")   # a funds claim: V10 refuses it
    return script


def test_an_email_decision_the_validators_refuse_is_redrafted_and_scheduled(ai, tel):
    api, io = setup(ai, script=_email_script())
    out = run(ai, io)
    assert out.get("ai_scheduled") == 1
    reds = [json.dumps(r.get("messages")) for r in api.calls if "REFUSED DRAFT BODY" in json.dumps(r.get("messages"))]
    assert len(reds) == 1 and "V10" in reds[0]
    assert any(e.get("redraft_attempt") == 1 for e in llm_log(ai))
    rows = [r for r in telemetry.reply_outcomes_since(MON_10 - timedelta(days=1)) if r["channel"] == "email"]
    assert rows and rows[-1]["source"] == "ai_redraft"


def test_an_email_redraft_runs_once_per_message_then_the_fallback_follows(ai, tel):
    api, io = setup(ai, script=_email_script(bad_always=True))
    out = run(ai, io)
    assert out.get("ai_scheduled") != 1 or not any("Funds are ready" in json.dumps(p) for p in ai.hub.an.load_state().get("ai_pending", {}).values())
    first = sum("REFUSED DRAFT BODY" in json.dumps(r.get("messages")) for r in api.calls)
    assert first == 3
    st = ai.hub.an.load_state()
    assert ai.mod._redraft_allowed(st, next(iter(st["redraft_runs"])), MON_10) is False


def test_unfixable_codes_are_never_redrafted(ai, scratch):
    st = {}
    assert ai.mod._redraft_allowed(st, "<m@x>", NOW)
    ai.mod._note_redraft_run(st, "<m@x>", NOW)
    assert not ai.mod._redraft_allowed(st, "<m@x>", NOW)
    st["redraft_grants"] = {"<m@x>": 1}
    assert ai.mod._redraft_allowed(st, "<m@x>", NOW)
    assert {"V11", "V12", "V13", "V14"} <= ai.mod.REDRAFT_UNFIXABLE


# -- stuck rate, self-heal ---------------------------------------------------------------------------------------------------------------
def test_stuck_line_and_self_heal_once_a_day(scratch):
    assert "no replies recorded" in redraft.stuck_line(NOW)
    for i in range(4):
        redraft.record("sms", "human", attempts=3, reasons=["proposes an in-person meeting"], key=f"k{i}", now=NOW - timedelta(minutes=i))
    redraft.record("sms", "ai", key="ok", now=NOW)
    redraft.record("sms", "ai", key="ok", now=NOW)                                   # the same outcome twice is one row
    line = redraft.stuck_line(NOW)
    assert "80.0%" in line and "4 of 5" in line and "ai 1" in line
    sent = []
    assert redraft.self_heal(NOW, emit=lambda *a: sent.append(a)) == 1
    (kind, entity, body), = sent
    assert kind == "SELF-HEAL" and "in_person: 4" in body and "Example" not in body
    assert redraft.self_heal(NOW + timedelta(hours=2), emit=lambda *a: sent.append(a)) == 0 and len(sent) == 1


# -- the 10-minute SLA -------------------------------------------------------------------------------------------------------------------
def test_email_sla_redrives_once_then_alerts_once(scratch):
    ctl = {"llm_mode": "price_free_live", "enabled": True}
    t0 = NOW
    st = {"decisions": {"<m1@x>": {"what": "ai_blocked", "ts": t0.isoformat()},
                        "<m2@x>": {"what": "ai_scheduled", "ts": t0.isoformat()}}}
    alerts = []
    emit = lambda *a: alerts.append(a)                                                    # noqa: E731

    def tick(at):
        return reply_sla.email_tick(at, emit=emit, state=st, control=ctl, approvals=[])

    assert tick(t0 + timedelta(minutes=5)) == {"email_redriven": 0, "email_missed": 0}
    assert tick(t0 + timedelta(minutes=11))["email_redriven"] == 1 and reply_sla.grants() == {"<m1@x>": 1}
    assert tick(t0 + timedelta(minutes=15))["email_missed"] == 0
    assert tick(t0 + timedelta(minutes=22))["email_missed"] == 1
    assert tick(t0 + timedelta(minutes=40))["email_missed"] == 0
    (kind, entity, body), = alerts
    assert kind == "SLA-MISS" and "<m1@x>" in body


def test_email_sla_skips_shadow_mode_and_escalations(scratch):
    st = {"decisions": {"<m1@x>": {"what": "ai_queued", "ts": NOW.isoformat()}}}
    shadow = reply_sla.email_tick(NOW + timedelta(minutes=30), emit=lambda *a: None, state=st, control={"llm_mode": "shadow"}, approvals=[])
    assert shadow == {"email_redriven": 0, "email_missed": 0}
    esc = reply_sla.email_tick(NOW + timedelta(minutes=30), emit=lambda *a: None, state=st, control={"llm_mode": "priced_live"},
                               approvals=[{"message_id": "<m1@x>", "kind": "escalation"}])
    assert esc == {"email_redriven": 0, "email_missed": 0}


def _sms_db(path: Path, received: datetime, status: str) -> None:
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE inbound (provider TEXT, event_id TEXT, from_phone TEXT, to_phone TEXT, received_at TEXT,
                         handoff_status TEXT, text TEXT);
                         CREATE TABLE sms_history (id TEXT, phone TEXT, at TEXT);
                         CREATE TABLE outbound (idempotency_key TEXT, status TEXT);
                         CREATE TABLE dnc (phone TEXT);""")
    con.execute("INSERT INTO inbound VALUES ('telnyx','e1','+15555550142','+15555550100',?,?,?)",
                (received.isoformat(), status, "Is it still a cash offer?"))
    con.commit()
    con.close()


def test_sms_sla_alerts_once_for_an_unfinished_handoff(scratch, monkeypatch):
    from engine import sms_gateway
    monkeypatch.setattr(sms_gateway, "redraft_stuck", lambda *a, **k: 0)
    db = scratch / "sms.db"
    _sms_db(db, NOW - timedelta(minutes=25), "failed")
    alerts = []
    out = reply_sla.sms_tick(NOW, emit=lambda *a: alerts.append(a), ledger=object(), db_path=db)
    assert out["sms_missed"] == 1 and alerts[0][0] == "SLA-MISS" and "...0142" in alerts[0][2] and "+1555" not in alerts[0][2]
    assert reply_sla.sms_tick(NOW + timedelta(minutes=10), emit=lambda *a: alerts.append(a), ledger=object(), db_path=db)["sms_missed"] == 0


def test_sms_sla_waits_for_a_fresh_inbound(scratch, monkeypatch):
    from engine import sms_gateway
    monkeypatch.setattr(sms_gateway, "redraft_stuck", lambda *a, **k: 0)
    db = scratch / "sms.db"
    _sms_db(db, NOW - timedelta(minutes=12), "failed")
    assert reply_sla.sms_tick(NOW, emit=lambda *a: None, ledger=object(), db_path=db)["sms_missed"] == 0


def test_the_sla_runs_only_in_reply_hours_and_rides_the_unanswered_hook(scratch, monkeypatch):
    night = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)                     # 10 PM Eastern
    called = []
    monkeypatch.setattr(reply_sla, "sms_tick", lambda *a, **k: called.append("sms") or {})
    monkeypatch.setattr(reply_sla, "email_tick", lambda *a, **k: called.append("email") or {})
    assert reply_sla.tick(night) == {} and called == []
    reply_sla.tick(NOW, emit=lambda *a: None)
    assert called == ["sms", "email"]
    assert unanswered.RUNNER_HOOKS["unanswered"] is unanswered.hook


def test_sla_and_self_heal_alerts_go_out_immediately():
    from engine import desk_alerts
    assert {"SLA-MISS", "SELF-HEAL"} <= set(desk_alerts.IMMEDIATE)


def test_no_engine_module_calls_the_client_directly_outside_the_router():
    hits = [p.name for p in (ROOT / "engine").glob("*.py") if p.name != "llm_router.py" and re.search(r"\bac\.call\(", p.read_text())]
    assert hits == []
