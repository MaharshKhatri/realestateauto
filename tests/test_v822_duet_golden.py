"""v8.2.2: the Duet training packs (Dec 12-15) as a regression corpus.

The 54 cases are the operator's own reviewed conversations, anonymized. The
deterministic gates (tapback silence, opt-out) are scored here offline; the
model-behaviour cases stay in the corpus for the live golden replay.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "golden" / "duet_packs_dec12_15.json"
KEYS = {"id", "channel", "stage", "thread", "expected_gate", "must_include",
        "must_not_include", "expected_next_step"}


def cases():
    return json.loads(FIXTURE.read_text())["cases"]


def by_gate(gate):
    return [c for c in cases() if c["expected_gate"] == gate]


def test_corpus_shape():
    items = cases()
    assert len(items) == 54
    assert len({c["id"] for c in items}) == 54
    for c in items:
        assert KEYS <= set(c), c["id"]
        assert c["channel"] in {"sms", "email"}, c["id"]
        assert c["thread"] and all(t["role"] in {"us", "them", "seller", "agent", "buyer"} and t["text"] for t in c["thread"]), c["id"]
        assert isinstance(c["must_include"], list) and isinstance(c["must_not_include"], list)


def test_corpus_carries_no_real_contacts():
    phone = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
    email = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
    street = re.compile(r"\b\d{1,6}\s+([A-Z][a-z]+)\s+(St|Ave|Rd|Dr|Ln|Ct|Blvd|Way|Pl|Ter)\b")
    for c in cases():
        text = " ".join(t["text"] for t in c["thread"]) + " " + str(c.get("expected_reply") or "")
        assert not phone.search(text), c["id"]
        assert not email.search(text), c["id"]
        for m in street.finditer(text):
            assert m.group(1) in {"Example", "Sample"}, (c["id"], m.group(0))


def test_expected_replies_respect_their_own_bans():
    for c in cases():
        reply = c.get("expected_reply")
        if not reply:
            continue
        for banned in c["must_not_include"]:
            assert banned.lower() not in reply.lower(), (c["id"], banned)


@pytest.mark.parametrize("case", by_gate("no_reply_to_tapback"), ids=lambda c: c["id"])
def test_tapback_gets_no_reply(case):
    from engine import text_rules

    last = case["thread"][-1]["text"]
    assert text_rules.is_reaction(last)
    assert case.get("expected_reply") is None


@pytest.mark.parametrize("case", by_gate("honor_opt_out"), ids=lambda c: c["id"])
def test_opt_out_is_a_stop(case):
    from engine.sms_gateway import classify_inbound_text

    first = next(t["text"] for t in case["thread"] if t["role"] != "us")
    assert classify_inbound_text(first) == "stop"
