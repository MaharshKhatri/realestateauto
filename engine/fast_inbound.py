"""v8.2.19: an inbound fast path that bounds reply-detection latency on its own.

Why this exists: `scripts/national_autopilot.py` reads every inbox as one step inside a single cycle
(`one_cycle`: sniper, auto-negotiation, `tick_poll`, watchdog, outbox, follow-ups, sends, drains, hooks).
Measured live, that cycle takes 12-14 minutes, so a reply that arrives just after a poll waits most of a
cycle before it is even seen -- `POLL_EVERY` (120 s, 60 s on the VM) only decides when the *next* poll is
due, and the loop cannot come back sooner than the cycle it is inside. The poll itself is also serial over
every mailbox, with a second Spam pass and per-message body fetches.

This module is deliberately isolated: no IMAP connection, no SMTP, no model call, no state file of the
sender. It is the decision layer a runner can drive on a short timer of its own. It classifies inbound
mail and enforces suppression, human-only threads, deduplication and Sent reconciliation, and it never
sends anything: `AUTO_SEND_ACTIONS` is empty, so every reply still waits for a human. Latency here is
bounded by `budget_seconds`; when the budget runs out the rest is deferred untouched, never dropped.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

ESCALATION_MINUTES = (5, 8, 10)         # the operator's escalation ladder: 5, 8 and 10 minutes unanswered
DEFAULT_BUDGET_SECONDS = 30.0           # one pass over a batch stops here; the remainder is deferred
POLL_TARGET_SECONDS = 60.0              # the operator's stated inbox-polling target

# The fast path can classify, but it cannot send. Nothing below is ever an outbound action, and this set is
# empty on purpose: keeping it a module constant makes "no unrestricted automated replies" checkable.
AUTO_SEND_ACTIONS: frozenset[str] = frozenset()

ACTIONS = frozenset({
    "already_seen",        # a durable dedupe hit: this message was already handled
    "already_answered",    # our own Sent (any mailbox) already carries a reply
    "suppressed",          # the sender address or domain is suppressed
    "human_only",          # the thread is flagged human-only: only the operator answers
    "needs_approval",      # a draft/answer awaits the operator; never sent by this module
    "deferred_budget",     # not looked at: the pass ran out of time, so it stays unhandled for the next one
})
AWAITING_ACTIONS = frozenset({"needs_approval"})


@dataclass(frozen=True)
class InboundMessage:
    """One inbound mail, classified from headers alone wherever possible."""
    mailbox: str
    message_id: str
    thread_id: str
    sender: str
    subject: str = ""
    received_at: datetime | None = None
    uid: str = ""

    def key(self) -> str:
        """A stable identity: the internet Message-ID when present, else the mailbox and UID."""
        mid = (self.message_id or "").strip()
        if mid:
            return mid
        return f"{self.mailbox}:{self.uid or self.subject}:{self.sender}"


@dataclass(frozen=True)
class Decision:
    mailbox: str
    message_id: str
    thread_id: str
    sender: str
    action: str
    reason: str
    escalation: int | None = None
    age_minutes: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"mailbox": self.mailbox, "message_id": self.message_id, "thread_id": self.thread_id,
                "sender": self.sender, "action": self.action, "reason": self.reason,
                "escalation": self.escalation, "age_minutes": self.age_minutes}


def normalize_subject(subject: str) -> str:
    """Reply and forward prefixes removed, case and spacing flattened: the same subject compares equal."""
    text = str(subject or "")
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"(?i)^\s*(re|fw|fwd)\s*(\[\d+\])?\s*:\s*", "", text)
    return re.sub(r"\s+", " ", text).strip().lower()


class JsonDedupe:
    """A durable dedupe set: one small JSON file, replaced atomically, so a restart remembers what was handled."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._seen: set[str] = set()
        self._seen = self._load()

    def _load(self):
        from engine import desk_state
        values = desk_state.read(self.path, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError("invalid inbound dedupe state")
        return set(values)

    def claim(self, key):
        from engine import desk_state
        with desk_state.lock(self.path.with_name(self.path.name + ".lock")):
            current = self._load()
            if key in current:
                self._seen = current
                return False
            current.add(key)
            desk_state.atomic(self.path, json.dumps(sorted(current)))
            self._seen = current
            return True

    def seen(self, key: str) -> bool:
        return key in self._seen

    def remember(self, key: str) -> None:
        self.claim(key)


class SentIndex:
    """Our own Sent, from every mailbox: what we already answered, whoever sent it."""

    def __init__(self, *, reply_to_ids: Iterable[str] = (), pairs: Iterable[tuple[str, str]] = ()):
        self._reply_to_ids = {str(x).strip() for x in reply_to_ids if str(x).strip()}
        self._pairs = {(str(a).lower().strip(), normalize_subject(s)) for a, s in pairs}

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]]) -> "SentIndex":
        ids: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        for row in rows:
            for field_name in ("in_reply_to", "references"):
                for token in str(row.get(field_name) or "").replace(",", " ").split():
                    if token.startswith("<") or "@" in token:
                        ids.add(token.strip())
            to = str(row.get("to") or "").lower().strip()
            if to:
                pairs.add((to, normalize_subject(str(row.get("subject") or ""))))
        return cls(reply_to_ids=ids, pairs=pairs)

    def answered(self, message: InboundMessage) -> bool:
        mid = (message.message_id or "").strip()
        if mid and mid in self._reply_to_ids:
            return True
        return (message.sender.lower().strip(), normalize_subject(message.subject)) in self._pairs


Suppressed = Callable[[str], str | None]
HumanOnly = Callable[[str], str | None]


class FastInbound:
    """Classify a batch of inbound mail within a bounded time, durably and idempotently, never sending."""

    def __init__(self, *, dedupe: JsonDedupe, sent: SentIndex, suppressed: Suppressed,
                 human_only: HumanOnly, budget_seconds: float = DEFAULT_BUDGET_SECONDS,
                 monotonic: Callable[[], float] = time.monotonic):
        self.dedupe = dedupe
        self.sent = sent
        self.suppressed = suppressed
        self.human_only = human_only
        self.budget_seconds = float(budget_seconds)
        self.monotonic = monotonic

    def process(self, messages: Sequence[InboundMessage], now: datetime) -> list[Decision]:
        """One bounded pass. A message is remembered only after its decision is made, so a deferred or
        crashed pass never loses mail; calling twice with the same batch answers `already_seen` twice over."""
        started = self.monotonic()
        decisions: list[Decision] = []
        for position, message in enumerate(messages):
            if self.monotonic() - started > self.budget_seconds:
                decisions.extend(self._deferred(message) for message in messages[position:])
                break
            decisions.append(self._decide(message, now))
        return decisions

    def _deferred(self, message: InboundMessage) -> Decision:
        return Decision(message.mailbox, message.message_id, message.thread_id, message.sender,
                        "deferred_budget", "the pass ran out of its time budget: this message stays unhandled")

    def _decide(self, message: InboundMessage, now: datetime) -> Decision:
        key = message.key()
        if self.dedupe.seen(key):
            return Decision(message.mailbox, message.message_id, message.thread_id, message.sender,
                            "already_seen", "this message was already handled")

        action, reason = self._classify(message)
        escalation, age = self._escalation(message, now) if action in AWAITING_ACTIONS else (None, None)
        if not self.dedupe.claim(key):
            return Decision(message.mailbox, message.message_id, message.thread_id, message.sender,
                            "already_seen", "another worker handled this message")
        return Decision(message.mailbox, message.message_id, message.thread_id, message.sender,
                        action, reason, escalation=escalation, age_minutes=age)

    def _classify(self, message: InboundMessage) -> tuple[str, str]:
        hit = self.suppressed(message.sender)
        if hit:
            return "suppressed", f"the sender is suppressed ({hit})"
        thread = self.human_only(message.thread_id)
        if thread:
            return "human_only", f"the thread is human-only ({thread})"
        if self.sent.answered(message):
            return "already_answered", "our own Sent already carries a reply to this message"
        return "needs_approval", "every reply awaits the operator: this path never sends"

    @staticmethod
    def _escalation(message: InboundMessage, now: datetime) -> tuple[int | None, float | None]:
        if message.received_at is None or message.received_at.tzinfo is None or message.received_at > now:
            return None, None
        age = (now - message.received_at).total_seconds() / 60.0
        level = None
        for step in ESCALATION_MINUTES:
            if age >= step:
                level = step
        return level, round(age, 3)


@dataclass
class MailboxPollState:
    """One mailbox's own poll health: a failure here never touches another mailbox's schedule."""
    mailbox: str
    ok: bool | None = None
    last_ok: datetime | None = None
    last_attempt: datetime | None = None
    error: str = ""
    checked: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def sweep(mailboxes: Sequence[str], fetch: Callable[[str], Sequence[InboundMessage]], *,
          now: datetime, on_batch: Callable[[str, Sequence[InboundMessage]], None] | None = None,
          states: dict[str, MailboxPollState] | None = None, budget_seconds: float | None = None,
          monotonic: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Poll each mailbox independently and hand its batch over as soon as it arrives.

    `on_batch` runs per mailbox rather than after the whole sweep, so detection for the first mailbox does
    not wait on the eleventh. A failure is recorded on that mailbox alone and the sweep continues. With a
    budget, mailboxes not reached keep their previous state and are reported as deferred, still due.
    """
    states = states if states is not None else {m: MailboxPollState(m) for m in mailboxes}
    started = monotonic()
    failed: list[str] = []
    deferred: list[str] = []
    checked = 0
    # Oldest attempt first, including missed mailboxes after an exhausted sweep.
    mailboxes = sorted(mailboxes, key=lambda m: states[m].last_attempt.timestamp()
                       if m in states and states[m].last_attempt else float("-inf"))
    for position, mailbox in enumerate(mailboxes):
        state = states.setdefault(mailbox, MailboxPollState(mailbox))
        if budget_seconds is not None and monotonic() - started > budget_seconds:
            deferred.extend(mailboxes[position:])
            break
        state.last_attempt = now
        try:
            batch = list(fetch(mailbox))
            if on_batch is not None:
                on_batch(mailbox, batch)
        except Exception as exc:                                     # noqa: BLE001 - one bad mailbox never stops the rest
            state.ok = False
            state.error = type(exc).__name__
            failed.append(mailbox)
            continue
        state.ok = True
        state.error = ""
        state.last_ok = now
        state.checked = len(batch)
        checked += len(batch)
    return {"elapsed": monotonic() - started, "failed": failed, "deferred": deferred,
            "checked": checked, "states": states}
