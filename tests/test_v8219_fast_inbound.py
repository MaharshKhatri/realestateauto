"""v8.2.19: the isolated inbound fast path -- dedupe, Sent reconciliation, suppression, escalation, latency."""
from __future__ import annotations

import ast
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import fast_inbound as fi

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


class Clock:
    """A deterministic monotonic clock: only the test advances it."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def msg(i=1, *, mailbox="primary", sender="seller@example.com", subject="Re: 12 Oak St", thread="T1",
        received=None, message_id=None):
    return fi.InboundMessage(mailbox=mailbox, message_id=message_id or f"<m{i}@mail.example>", thread_id=thread,
                             sender=sender, subject=subject, received_at=received or (NOW - timedelta(minutes=1)))


def build(tmp_path: Path, clock=None, *, budget=30.0, sent=None, suppressed=None, human_only=None):
    clock = clock or Clock()
    state = {"dedupe": fi.JsonDedupe(tmp_path / "seen.json"), "clock": clock}
    engine = fi.FastInbound(
        dedupe=state["dedupe"], sent=sent or fi.SentIndex(),
        suppressed=suppressed or (lambda address: "opt_out" if address.endswith("@suppressed.test") else None),
        human_only=human_only or (lambda thread: "operator asked to handle it" if thread == "T-HUMAN" else None),
        budget_seconds=budget, monotonic=clock)
    return engine, state


def test_the_same_message_seen_in_two_mailboxes_is_handled_once(tmp_path):
    engine, state = build(tmp_path)
    first, second = msg(1, mailbox="primary"), msg(1, mailbox="pool-2")
    out = engine.process([first, second], NOW)
    assert [d.action for d in out] == ["needs_approval", "already_seen"]

    restarted = fi.FastInbound(dedupe=fi.JsonDedupe(tmp_path / "seen.json"), sent=fi.SentIndex(),
                               suppressed=lambda a: None, human_only=lambda t: None, monotonic=state["clock"])
    again = restarted.process([msg(1, mailbox="primary")], NOW)
    assert again[0].action == "already_seen"                      # durability survives a restart


def test_processing_the_same_batch_twice_is_idempotent(tmp_path):
    engine, state = build(tmp_path)
    batch = [msg(1), msg(2), msg(3)]
    once = engine.process(batch, NOW)
    twice = engine.process(batch, NOW)
    assert [d.action for d in once] == ["needs_approval"] * 3
    assert [d.action for d in twice] == ["already_seen"] * 3


def test_a_suppressed_sender_and_a_human_only_thread_are_both_enforced(tmp_path):
    engine, state = build(tmp_path)
    out = engine.process([msg(1, sender="pat@suppressed.test"), msg(2, thread="T-HUMAN")], NOW)
    assert [d.action for d in out] == ["suppressed", "human_only"]
    assert "opt_out" in out[0].reason and "human-only" in out[1].reason


def test_sent_in_another_mailbox_reconciles_both_by_reply_id_and_by_subject(tmp_path):
    sent = fi.SentIndex.from_rows([
        {"mailbox": "pool-2", "to": "seller@example.com", "subject": "Re: 12 Oak St", "in_reply_to": "<m1@mail.example>"},
        {"mailbox": "pool-3", "to": "other@example.com", "subject": "Re: 99 Elm St", "message_id": "<x@mail.example>"},
    ])
    engine, state = build(tmp_path, sent=sent)
    out = engine.process([msg(1), msg(9, sender="other@example.com", subject="RE:  99 elm st", message_id="<m9@mail.example>"),
                          msg(10, sender="new@example.com", subject="Re: 99 Elm St")], NOW)
    assert [d.action for d in out] == ["already_answered", "already_answered", "needs_approval"]


def test_escalation_fires_at_exactly_five_eight_and_ten_minutes(tmp_path):
    engine, state = build(tmp_path)
    out = engine.process([msg(i, received=NOW - timedelta(minutes=m))
                          for i, m in enumerate((4.9, 5, 7.9, 8, 9.9, 10), start=1)], NOW)
    assert [d.escalation for d in out] == [None, 5, 5, 8, 8, 10]
    assert [d.action for d in out] == ["needs_approval"] * 6
    assert out[5].age_minutes == 10.0          # minutes, not seconds


def test_a_message_without_a_usable_time_is_not_given_an_escalation(tmp_path):
    engine, state = build(tmp_path)
    out = engine.process([fi.InboundMessage(mailbox="primary", message_id="<x@mail.example>", thread_id="T1",
                                            sender="seller@example.com", received_at=None)], NOW)
    assert out[0].action == "needs_approval" and out[0].escalation is None and out[0].age_minutes is None


def test_the_pass_is_bounded_and_defers_the_remainder_untouched(tmp_path):
    clock = Clock()
    engine, state = build(tmp_path, clock, budget=25.0)
    real_process = engine.process
    batch = [msg(i) for i in range(1, 7)]

    original = engine._decide

    def spend(message, now):                                     # each decision costs 6 simulated seconds
        decision = original(message, now)
        clock.advance(6.0)
        return decision

    engine._decide = spend                                        # noqa: SLF001 - measuring the bound, not the logic
    out = real_process(batch, NOW)
    # 0,6,12,18,24 seconds are inside the 25 s budget; the sixth would start at 30 s and is deferred.
    assert [d.action for d in out] == ["needs_approval"] * 5 + ["deferred_budget"]
    assert state["dedupe"].seen(batch[5].key()) is False          # deferred mail is not remembered as handled


def test_this_module_can_never_send_and_calls_no_model(tmp_path):
    assert fi.AUTO_SEND_ACTIONS == frozenset()
    assert not ({"send", "reply", "auto_reply", "forward"} & fi.ACTIONS)
    tree = ast.parse(inspect.getsource(fi))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"smtplib", "anthropic", "openai", "requests", "httpx", "imaplib", "socket"})
    assert "def send" not in inspect.getsource(fi)
    engine, state = build(tmp_path)
    assert {d.action for d in engine.process([msg(1), msg(2, sender="p@suppressed.test")], NOW)} <= fi.ACTIONS


def test_a_mailbox_failure_is_isolated_and_the_sweep_continues(tmp_path):
    clock = Clock()
    called = []
    mailboxes = [f"box{i}" for i in range(1, 5)]

    def fetch(mailbox):
        clock.advance(2.0)
        if mailbox == "box2":
            raise OSError("authentication failed")
        return [msg(1, mailbox=mailbox)]

    result = fi.sweep(mailboxes, fetch, now=NOW, on_batch=lambda m, b: called.append((m, clock())),
                      monotonic=clock)
    assert result["failed"] == ["box2"] and result["checked"] == 3
    assert [m for m, _ in called] == ["box1", "box3", "box4"]
    assert result["states"]["box2"].ok is False and result["states"]["box2"].error == "OSError"
    assert all(result["states"][m].ok is True for m in ("box1", "box3", "box4"))


def test_inline_handover_detects_a_reply_before_the_slow_mailboxes_are_reached(tmp_path):
    """Deterministic latency benchmark: eleven mailboxes, six simulated seconds each.

    Handing each batch over as it arrives means the third mailbox is decided at 18 s. Deciding only after
    the sweep returns means every mailbox waits the full 66 s -- past the 60 s polling target. Both numbers
    are simulated, not measured against a live server.
    """
    clock = Clock()
    mailboxes = [f"box{i}" for i in range(1, 12)]
    inline: list[float] = []
    batched: list[float] = []

    def fetch(mailbox):
        clock.advance(6.0)
        return [msg(1, mailbox=mailbox)]

    sweep_inline = fi.sweep(mailboxes, fetch, now=NOW,
                            on_batch=lambda m, b: inline.append(clock()), monotonic=clock)
    clock.t = 0.0
    held = []
    sweep_batched = fi.sweep(mailboxes, fetch, now=NOW, on_batch=lambda m, b: held.append(b), monotonic=clock)
    batched.append(clock())

    assert inline[:3] == [6.0, 12.0, 18.0] and inline[-1] == 66.0
    assert sweep_inline["elapsed"] == 66.0 and sweep_batched["elapsed"] == 66.0
    assert batched == [66.0] and len(held) == 11
    assert inline[2] < fi.POLL_TARGET_SECONDS < batched[0]   # the third mailbox meets 60 s only when handed over inline


def test_a_sweep_budget_leaves_unreached_mailboxes_still_due(tmp_path):
    clock = Clock()

    def fetch(mailbox):
        clock.advance(6.0)
        return [msg(1, mailbox=mailbox)]

    result = fi.sweep([f"box{i}" for i in range(1, 5)], fetch, now=NOW, budget_seconds=10.0, monotonic=clock)
    assert result["deferred"] == ["box3", "box4"]      # box2 starts at 6 s, inside the 10 s budget
    assert result["states"]["box1"].ok is True and result["states"]["box2"].ok is True
    assert result["states"]["box3"].last_attempt is None
