"""v8.3.7 release regressions: dependency parity, shared Sent reads, and the capital stack in buyer matching.

Each test is offline and synthetic. Nothing here sends, calls a provider or reads a real mailbox.
"""
from __future__ import annotations

import threading
import time
import tomllib
from pathlib import Path

import pytest

from engine import auto_negotiator as an
from engine import property_buyer_matcher as pbm

ROOT = Path(__file__).resolve().parents[1]


def _requirement_names(text: str) -> set[str]:
    names: set[str] = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name = line
        for sep in ("[", ">", "<", "=", "!", "~", " "):
            name = name.split(sep, 1)[0]
        names.add(name.strip().lower())
    return {n for n in names if n}


def test_requirements_txt_declares_every_runtime_dependency():
    """A requirements-only install must contain every package pyproject installs: PyNaCl and httplib2 were missing and broke an
    import (engine/sms_gateway.py) and two test modules at collection."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = _requirement_names((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    required = _requirement_names("\n".join(project["dependencies"]))
    missing = sorted(required - declared)
    assert not missing, f"requirements.txt is missing runtime dependencies: {missing}"
    for name in ("pynacl", "google-auth-httplib2", "google-api-python-client", "cryptography", "dnspython", "pypdf"):
        assert name in declared, name


def _bare_io(monkeypatch):
    """A GmailIO with no network: account lookup and the one row reader are stubbed."""
    io = object.__new__(an.GmailIO)
    io.accounts = {"primary": object()}
    io.sent_cache_fallback = set()
    io._sent_read_cache = {}
    io._sent_read_locks = {}
    io._sent_read_lock = threading.Lock()
    return io


def test_one_sent_read_per_mailbox_is_shared_by_every_caller(monkeypatch):
    io = _bare_io(monkeypatch)
    calls = []

    def read(mailbox, acct, days):
        calls.append((mailbox, days))
        return [(an.datetime.now(an.timezone.utc), frozenset({"agent@x.example.com"}), "Re: 1 Oak St", "<m@x>")]

    monkeypatch.setattr(io, "_read_sent_rows", read)
    first = io.sent_messages("primary")
    second = io.sent_messages("primary")
    assert first == second and len(calls) == 1                 # the second caller reused the reading
    third = io.sent_messages("primary", days=9)
    assert len(calls) == 2 and calls[-1] == ("primary", 9)      # a different window is its own read
    first.clear()
    assert io.sent_messages("primary")                       # a caller mutating its copy never corrupts the cache


def test_concurrent_reply_checks_single_flight_one_sent_read(monkeypatch):
    io = _bare_io(monkeypatch)
    calls = []

    def read(mailbox, acct, days):
        calls.append(mailbox)
        time.sleep(0.05)                                        # a real IMAP read is slow: everyone else must wait for it
        return [(an.datetime.now(an.timezone.utc), frozenset({"agent@x.example.com"}), "Re: 1 Oak St", "<m@x>")]

    monkeypatch.setattr(io, "_read_sent_rows", read)
    threads = [threading.Thread(target=io.sent_messages, args=("primary",)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["primary"]                                 # 8 checks, one IMAP read (the old code read 8 times)


def test_a_failed_sent_read_is_never_cached(monkeypatch):
    io = _bare_io(monkeypatch)
    calls = []

    def boom(mailbox, acct, days):
        calls.append(days)
        raise OSError("IMAP unavailable")

    monkeypatch.setattr(io, "_read_sent_rows", boom)
    for _ in range(2):
        with pytest.raises(OSError):
            io.sent_messages("primary", days=4)
    assert calls == [4, 4]                                     # "can't tell" is retried, never memoized as an answer


BJ = {
    "email": "beverson@swisspmg.com",
    "name": "BJ Everson",
    "market": "Columbus, OH",
    "active_requirement": True,
    "requirements": [{
        "id": "bj-everson-columbus-duplex-20261222",
        "status": "active",
        "market": "Columbus, OH",
        "state": "OH",
        "property_type": "duplex",
        "units": 2,
        "all_in": True,
        "max_all_in_usd": 300000,
        "min_dscr_post_refi": 1.20,
    }],
}

PROPERTY = {
    "city": "Columbus", "state": "OH", "zip": "43207", "property_type": "duplex", "units": 2,
    "purchase_price": 200000, "rehab": 60000, "arv": 360000, "monthly_rent": 2600,
    "monthly_taxes": 220, "monthly_insurance": 120, "refi_ltv": 0.75, "refi_rate": 0.07,
}


def test_assignment_and_capital_costs_are_part_of_all_in():
    """A $5,000 assignment fee and the buyer's other cash costs raise the HML payoff the refinance must clear. Ignoring them
    understated the shortfall and could report a deal as a confirmed match when the buyer is still short cash."""
    res = pbm.evaluate_match({
        **PROPERTY,
        "assignment_fee": 5000,
        "acquisition_costs": 4000,
        "hard_money_points_usd": 3000,
        "hard_money_interest_usd": 6000,
        "refi_closing_costs": 4000,
    }, BJ)
    check = res["dscr_check"]
    assert res["capital_stack"]["explicit_costs"]["assignment_fee"] == 5000
    assert res["capital_stack"]["cost_total"] == 22000
    assert check["all_in"] == 282000                           # total project cost: 200k + 60k + 22k
    assert check["hml_payoff_basis"] == 278000                 # HML payoff basis excludes 4k refi closing cost (no double count)
    assert check["refi_loan"] == 270000
    assert check["net_refi_proceeds"] == 266000                # 270k - 4k refi closing cost
    assert check["passes_dscr"] is True                        # DSCR alone is fine ...
    assert check["clears_hml"] is False                        # ... net refi still leaves $12k cash in the deal
    assert check["remaining_capital_exposure"] == 12000
    assert res["status"] == "no_match"
    assert any(d.startswith("hml_not_cleared:") for d in res["disqualifiers"])
    assert not any(d.startswith("dscr_below_min") for d in res["disqualifiers"])


def test_missing_cost_evidence_is_reported_not_treated_as_zero():
    res = pbm.evaluate_match({**PROPERTY, "assignment_fee": 5000}, BJ)
    stack = res["capital_stack"]
    assert stack["explicit_costs"] == {"assignment_fee": 5000}
    assert "acquisition_costs" in stack["unmodeled_costs"] and "refi_closing_costs" in stack["unmodeled_costs"]
    assert stack["complete"] is False                          # a match is never presented as a fully costed stack
    assert res["dscr_check"]["all_in"] == 265000


def test_explicit_all_in_is_authoritative_and_never_double_counted():
    res = pbm.evaluate_match({**PROPERTY, "all_in": 275000, "assignment_fee": 5000}, BJ)
    assert res["dscr_check"]["all_in"] == 275000


def test_the_uncosted_baseline_still_matches():
    """No cost evidence supplied: behavior is unchanged, so existing records do not flip to unknown."""
    res = pbm.evaluate_match(PROPERTY, BJ)
    assert res["status"] == "match" and res["dscr_check"]["all_in"] == 260000
    assert res["capital_stack"]["unmodeled_costs"]                 # ... but the gap is visible


def test_sent_cache_bypass_and_invalidate_prevent_stale_reads(monkeypatch):
    io = _bare_io(monkeypatch)
    calls = []

    def read(mailbox, acct, days):
        calls.append(len(calls) + 1)
        return [(an.datetime.now(an.timezone.utc), frozenset({"agent@x.example.com"}), f"msg-{len(calls)}", f"<m{len(calls)}@x>")]

    monkeypatch.setattr(io, "_read_sent_rows", read)
    r1 = io.sent_messages("primary")
    assert len(calls) == 1 and r1[0][2] == "msg-1"
    # bypass_cache forces a live read and refreshes the cache so a manual reply is never missed at send time.
    r2 = io.sent_messages("primary", bypass_cache=True)
    assert len(calls) == 2 and r2[0][2] == "msg-2"
    io.invalidate_sent_cache("primary")
    r3 = io.sent_messages("primary")
    assert len(calls) == 3 and r3[0][2] == "msg-3"


def test_excluded_buyer_early_return_does_not_crash_on_capital_stack():
    for buyer in (
        {"email": "retired@x.invalid", "retired": True},
        {"email": "dnc@x.invalid", "do_not_contact": True},
        {"email": "jv@x.invalid", "role": "jv_wholesaler"},
        {"email": "nope@x.invalid", "not_buying_in_market": True},
    ):
        res = pbm.evaluate_match(PROPERTY, buyer)
        assert res["status"] == "no_match"
        assert res["capital_stack"]["complete"] is False


