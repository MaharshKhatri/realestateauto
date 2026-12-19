"""v8.2.15 (2026-12-19 deploy review): the weekend watch finds a deal by key or by its one live street (a DEAD row with the same street
words was making every run report it missing), and a verified-facts-only deal's contract e-mail and text state no deposit term, no
second closing line and no doubled period, and the text carries the verified lines instead of the "asking $X" pitch.

Every street, name and figure here is invented.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

from engine import contract_blast, deal_ledger as dl, verified_copy

NOW = datetime(2026, 12, 19, 15, tzinfo=timezone.utc)
LINES = ["Prior kitchen stove fire, disclosed.", "Buyers verify every fact independently.",
         "Showings by confirmed appointment only.", "Closing December 30."]
GUARDED = {"street": "4410 Example Ave", "state": "OH", "city": "Exampleton", "zip": "45999", "buyer_price": 88_500,
           "stage": "UNDER_CONTRACT", "contract_executed": True, "verified_copy_only": True, "verified_lines": LINES,
           "contract_urgency": {"closing_date": "2026-12-30"}}
PLAIN = {**{k: v for k, v in GUARDED.items() if k not in ("verified_copy_only", "verified_lines")}, "street": "12 Other St"}


def _watch():
    spec = importlib.util.spec_from_file_location("deal_watch", Path(__file__).resolve().parents[1] / "scripts" / "deal_watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_watch_skips_a_dead_row_with_the_same_street_words(monkeypatch):
    watch = _watch()
    dead = {"street": "Open title: 4410 Example Ave", "stage": "DEAD"}
    monkeypatch.setattr(dl, "doc", lambda: {"deals": {"live": GUARDED, "dead": dead}})
    assert watch._deal_for("4410 Example")[0] == "live"
    assert watch._deal_for("4410 Example", "live")[0] == "live"               # an exact key wins
    assert watch._deal_for("4410 Example", "dead")[:2] == (None, None)        # v8.2.16: a key on a DEAD row fails closed
    monkeypatch.setattr(dl, "doc", lambda: {"deals": {"a": GUARDED, "b": dict(GUARDED)}})
    assert watch._deal_for("4410 Example")[:2] == (None, None)                # two live matches stay ambiguous


def test_guarded_contract_copy_states_no_deposit_and_one_closing_line(monkeypatch):
    monkeypatch.setattr(verified_copy, "ENABLED", True)
    monkeypatch.setattr(contract_blast, "ENABLED", True)
    for text in (contract_blast.urgency_line(GUARDED, NOW), contract_blast.urgency_short(GUARDED, NOW)):
        assert "deposit" not in text.lower() and "closing" not in text.lower()
    body = contract_blast.email_body(GUARDED, 88_500, NOW, footer=False)
    assert ".." not in body and "deposit" not in body.lower() and body.lower().count("closing") == 1
    assert "Prior kitchen stove fire, disclosed." in body and verified_copy.problems(body, GUARDED) == []
    text = contract_blast.sms_body(GUARDED, NOW)
    assert "asking" not in text.lower() and "deposit" not in text.lower() and ".." not in text
    assert all(line in text for line in LINES) and verified_copy.problems(text, GUARDED) == []


def test_an_unguarded_deal_keeps_its_deposit_term(monkeypatch):
    monkeypatch.setattr(verified_copy, "ENABLED", True)
    monkeypatch.setattr(contract_blast, "ENABLED", True)
    assert "deposit" in contract_blast.urgency_line(PLAIN, NOW)
    assert "Closing is set for" in contract_blast.urgency_line(PLAIN, NOW)
