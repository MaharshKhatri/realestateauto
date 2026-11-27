"""Michigan principal-deal counter (engine/mi_deal_counter.py): the rolling window, the operating vs statutory limit, fail-closed on a bad file, and the gate."""
from __future__ import annotations

import json
from datetime import date

import pytest

from engine import mi_deal_counter as mc
from engine import send_state_gate as sg

CFG = {"statutory_max": 5, "operating_max": 4, "window_months": 12, "warn_at_remaining": 1, "statute": "MCL 339.2502b (test)"}
TODAY = date(2026, 12, 20)


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "mi.json"


def add(path, label, when, **kw):
    return mc.record(label, when=when, path=path, **kw)


def test_an_empty_or_missing_counter_has_all_deals_left(path):
    assert mc.remaining(CFG, path=path, today=TODAY) == 4
    assert mc.status(CFG, path=path, today=TODAY)["state"] == "ok" and mc.limit_problem(CFG, path=path, today=TODAY) is None


def test_the_operating_limit_is_never_above_the_statutory_one_and_defaults_to_four_of_five():
    assert mc.limits(None)["operating_max"] == 4 and mc.limits(None)["statutory_max"] == 5
    assert mc.limits({"statutory_max": 3, "operating_max": 9})["operating_max"] == 3


def test_each_recorded_deal_counts_until_it_leaves_the_rolling_window(path):
    for n, when in enumerate(["2026-01-05", "2026-03-01", "2026-06-15", "2026-11-30"]):
        add(path, f"d{n}", when)
    assert mc.remaining(CFG, path=path, today=TODAY) == 0
    assert mc.status(CFG, path=path, today=TODAY)["state"].startswith("STOP")
    assert mc.limit_problem(CFG, path=path, today=TODAY) and "limit is reached" in mc.limit_problem(CFG, path=path, today=TODAY)
    assert mc.status(CFG, path=path, today=TODAY)["next_slot_frees_on"] == "2027-01-06"                   # the oldest deal frees its slot the day AFTER its anniversary
    assert mc.remaining(CFG, path=path, today=date(2027, 1, 5)) == 0                                       # a deal dated 2026-01-05 still counts ON 2027-01-05 (conservative)
    assert mc.remaining(CFG, path=path, today=date(2027, 1, 6)) == 1                                       # and is gone the next day


def test_the_window_edges_are_exact(path):
    add(path, "gone", "2025-12-19")                                                                      # a day more than 12 months before TODAY: out
    add(path, "anniversary", "2025-12-20")                                                               # exactly 12 months before TODAY: still counts (conservative)
    add(path, "in", "2025-12-21")
    assert [d["label"] for d in mc.in_window(mc.load(path), CFG, TODAY)] == ["anniversary", "in"]


def test_warn_when_one_deal_is_left(path):
    for n in range(3):
        add(path, f"d{n}", "2026-10-01")
    assert mc.status(CFG, path=path, today=TODAY)["state"].startswith("WARN") and mc.limit_problem(CFG, path=path, today=TODAY) is None


def test_record_validates_and_refuses_duplicates_and_remove_works(path):
    with pytest.raises(ValueError):
        mc.record("", path=path)
    with pytest.raises(ValueError):
        mc.record("x", kind="gift", path=path)
    add(path, "Dup", "2026-10-01")
    with pytest.raises(ValueError):
        add(path, "dup", "2026-10-02")
    assert mc.remove("DUP", path=path) is True and mc.remove("DUP", path=path) is False and mc.load(path) == []


def test_a_corrupt_counter_fails_closed_everywhere(path):
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(mc.CounterCorrupt):
        mc.load(path)
    assert "unreadable" in mc.limit_problem(CFG, path=path, today=TODAY)
    assert mc.status(CFG, path=path, today=TODAY)["ok"] is False and mc.status(CFG, path=path, today=TODAY)["remaining"] == 0
    path.write_text(json.dumps({"deals": [{"label": "x", "date": "not-a-date"}]}), encoding="utf-8")
    assert "unreadable" in mc.limit_problem(CFG, path=path, today=TODAY)


def test_the_file_is_written_atomically_and_round_trips(path):
    add(path, "d", "2026-10-01", kind="double_close", note="n")
    assert mc.load(path) == [{"label": "d", "date": "2026-10-01", "kind": "double_close", "note": "n"}]
    assert not list(path.parent.glob("*.tmp"))


def test_the_real_config_carries_the_limit_and_the_gate_uses_it(path):
    rules = sg.load_rules()
    lim = rules.entries["MI"].principal_deal_limit
    assert lim["operating_max"] == 4 and lim["statutory_max"] == 5 and lim["window_months"] == 12 and "MCL 339.2502b" in lim["statute"]
    body = "Hi Sam, is 14 Elm St still available?"
    assert sg.blocked_reason("MI", sg.LISTING_INQUIRY, body, rules, counter_path=path, today=TODAY) is None
    for n in range(4):
        add(path, f"d{n}", "2026-11-01")
    for kind in (sg.LISTING_INQUIRY, sg.BUYER_MARKETING):
        assert "principal-deal limit is reached" in sg.blocked_reason("MI", kind, body, rules, counter_path=path, today=TODAY)
    assert sg.blocked_reason("OH", sg.LISTING_INQUIRY, body, rules, counter_path=path, today=TODAY) is None or "limit" not in sg.blocked_reason("OH", sg.LISTING_INQUIRY, body, rules, counter_path=path, today=TODAY)


def test_florida_and_kansas_entries_require_item_clearance_and_michigan_does_not():
    rules = sg.load_rules()
    assert rules.entries["FL"].requires_item_clearance and rules.entries["KS"].requires_item_clearance and not rules.entries["MI"].requires_item_clearance
    assert {"FL", "KS"} <= rules.not_cleared and "MI" not in rules.not_cleared                              # buyer / assignment marketing never goes automatically in FL / KS
