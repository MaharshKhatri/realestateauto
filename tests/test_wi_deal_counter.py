"""Wisconsin principal-deal counter (engine/wi_deal_counter.py): two rolling windows (12 months: 4 of 5; 60 months: 8 of 10), exact anniversary edges,
fail-closed on a bad file, the gate wiring (WI refused at either limit; MI, NJ and other states unaffected) and the CLI."""
from __future__ import annotations

import json
from datetime import date

import pytest

from engine import mi_deal_counter as mc
from engine import send_state_gate as sg
from engine import wi_deal_counter as wc

CFG = {"statutory_max": 5, "operating_max": 4, "window_months": 12, "statutory_max_long": 10, "operating_max_long": 8, "window_months_long": 60,
       "warn_at_remaining": 1, "statute": "Wis. Stat. 452.01(2)(b) (test)"}
TODAY = date(2026, 12, 20)
BODY = "Hi Sam, is 14 Elm St still available?"


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "wi.json"


def add(path, label, when, **kw):
    return wc.record(label, when=when, path=path, **kw)


def fill(path, dates, prefix="d"):
    for n, when in enumerate(dates):
        add(path, f"{prefix}{n}", when)


# -- the limits -------------------------------------------------------------------------------------------------------------------
def test_an_empty_or_missing_counter_has_every_deal_left(path):
    assert wc.remaining(CFG, path=path, today=TODAY) == 4
    st = wc.status(CFG, path=path, today=TODAY)
    assert st["state"] == "ok" and wc.limit_problem(CFG, path=path, today=TODAY) is None and [w["count"] for w in st["windows"]] == [0, 0]


def test_the_defaults_are_four_of_five_in_a_year_and_eight_of_ten_in_five_years_and_never_above_the_statute():
    lim = wc.limits(None)
    assert (lim["operating_max"], lim["statutory_max"], lim["window_months"]) == (4, 5, 12)
    assert (lim["operating_max_long"], lim["statutory_max_long"], lim["window_months_long"]) == (8, 10, 60)
    clipped = wc.limits({"statutory_max": 3, "operating_max": 9, "statutory_max_long": 6, "operating_max_long": 12})
    assert clipped["operating_max"] == 3 and clipped["operating_max_long"] == 6


def test_the_one_year_limit_stops_at_the_fourth_deal_and_not_before(path):
    fill(path, ["2026-02-01", "2026-04-01", "2026-06-01"])
    assert wc.remaining(CFG, path=path, today=TODAY) == 1 and wc.limit_problem(CFG, path=path, today=TODAY) is None
    assert wc.status(CFG, path=path, today=TODAY)["state"].startswith("WARN")
    add(path, "d3", "2026-08-01")
    assert wc.remaining(CFG, path=path, today=TODAY) == 0
    why = wc.limit_problem(CFG, path=path, today=TODAY)
    assert why and "limit is reached" in why and "4 deals in 12 months" in why and "presumption at 5" in why and "452.01(2)(b)" in why
    assert wc.status(CFG, path=path, today=TODAY)["state"].startswith("STOP")


def test_the_five_year_limit_stops_at_the_eighth_deal_even_when_each_year_is_under_its_own_limit(path):
    # two deals a year for four years plus one: never more than 2 in any 12 months, but 8 inside 60 months
    fill(path, ["2022-03-01", "2022-09-01", "2023-03-01", "2023-09-01", "2024-03-01", "2024-09-01", "2025-03-01"])
    assert wc.remaining(CFG, path=path, today=TODAY) == 1 and wc.limit_problem(CFG, path=path, today=TODAY) is None
    add(path, "eighth", "2026-03-01")
    st = wc.status(CFG, path=path, today=TODAY)
    assert [w["count"] for w in st["windows"]] == [1, 8] and [w["remaining"] for w in st["windows"]] == [3, 0]
    assert st["remaining"] == 0 and st["state"].startswith("STOP")
    why = wc.limit_problem(CFG, path=path, today=TODAY)
    assert why and "8 deals in 60 months" in why and "presumption at 10" in why


def test_both_windows_report_separately_and_the_smaller_headroom_governs(path):
    fill(path, ["2022-03-01", "2022-09-01", "2023-03-01", "2023-09-01", "2024-03-01"])           # 5 inside 60 months, none inside 12
    st = wc.status(CFG, path=path, today=TODAY)
    assert [(w["window"], w["count"], w["remaining"]) for w in st["windows"]] == [("12m", 0, 4), ("60m", 5, 3)] and st["remaining"] == 3


# -- boundary days and anniversary expiry --------------------------------------------------------------------------------------------
def test_the_twelve_month_edges_are_exact(path):
    add(path, "gone", "2025-12-19")                                                                      # a day more than 12 months before TODAY: out
    add(path, "anniversary", "2025-12-20")                                                               # exactly 12 months before TODAY: still counts
    add(path, "in", "2025-12-21")
    assert [d["label"] for d in wc.in_window(wc.load(path), CFG, TODAY)] == ["anniversary", "in"]
    assert [d["label"] for d in wc.in_window(wc.load(path), CFG, TODAY, window="60m")] == ["gone", "anniversary", "in"]


def test_the_sixty_month_edges_are_exact(path):
    add(path, "gone", "2021-12-19")
    add(path, "anniversary", "2021-12-20")
    add(path, "in", "2021-12-21")
    assert [d["label"] for d in wc.in_window(wc.load(path), CFG, TODAY, window="60m")] == ["anniversary", "in"]


def test_a_one_year_slot_frees_the_day_after_the_anniversary(path):
    fill(path, ["2026-01-05", "2026-03-01", "2026-06-15", "2026-11-30"])
    assert wc.remaining(CFG, path=path, today=TODAY) == 0
    assert wc.status(CFG, path=path, today=TODAY)["next_slot_frees_on"] == "2027-01-06"
    assert wc.remaining(CFG, path=path, today=date(2027, 1, 5)) == 0                                     # still counts ON its anniversary
    assert wc.remaining(CFG, path=path, today=date(2027, 1, 6)) == 1                                     # gone the next day


def test_a_five_year_slot_frees_the_day_after_the_anniversary(path):
    dates = ["2021-12-20", "2022-02-01", "2022-04-01", "2022-06-01", "2022-08-01", "2022-10-01", "2022-12-01", "2023-02-01"]       # 8 inside 60 months, 0 in the last 12
    fill(path, dates)
    assert wc.remaining(CFG, path=path, today=TODAY) == 0
    assert wc.status(CFG, path=path, today=TODAY)["next_slot_frees_on"] == "2026-12-21"
    assert wc.remaining(CFG, path=path, today=date(2026, 12, 20)) == 0
    assert wc.remaining(CFG, path=path, today=date(2026, 12, 21)) == 1


def test_when_over_the_limit_the_slot_frees_only_when_enough_deals_have_aged_out(path):
    fill(path, ["2026-01-01", "2026-01-02", "2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01"])    # 6 recorded, limit 4: two must age out
    st = wc.status(CFG, path=path, today=TODAY)
    assert st["remaining"] == 0 and st["next_slot_frees_on"] == "2027-02-02"                            # the third-oldest (2026-02-01) is the one that must leave


def test_a_leap_day_anniversary_clips_to_the_end_of_february(path):
    add(path, "leap", "2024-02-29")
    assert wc.remaining(CFG, path=path, today=date(2025, 2, 28)) == 3 and len(wc.in_window(wc.load(path), CFG, date(2025, 2, 28))) == 1
    assert len(wc.in_window(wc.load(path), CFG, date(2025, 3, 1))) == 0


# -- fail closed ----------------------------------------------------------------------------------------------------------------------
def test_a_corrupt_counter_fails_closed_everywhere(path):
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(wc.CounterCorrupt):
        wc.load(path)
    assert "unreadable" in wc.limit_problem(CFG, path=path, today=TODAY)
    assert wc.status(CFG, path=path, today=TODAY)["ok"] is False and wc.status(CFG, path=path, today=TODAY)["remaining"] == 0
    with pytest.raises(wc.CounterCorrupt):
        wc.remaining(CFG, path=path, today=TODAY)
    path.write_text(json.dumps({"deals": [{"label": "x", "date": "not-a-date"}]}), encoding="utf-8")
    assert "unreadable" in wc.limit_problem(CFG, path=path, today=TODAY)
    path.write_text(json.dumps({"deals": "nope"}), encoding="utf-8")
    assert "unreadable" in wc.limit_problem(CFG, path=path, today=TODAY)
    path.write_text(json.dumps([{"date": "2026-01-01"}]), encoding="utf-8")                              # a deal with no label
    assert "unreadable" in wc.limit_problem(CFG, path=path, today=TODAY)


def test_record_validates_and_refuses_duplicates_and_remove_works(path):
    with pytest.raises(ValueError):
        wc.record("", path=path)
    with pytest.raises(ValueError):
        wc.record("x", kind="gift", path=path)
    with pytest.raises(ValueError):
        wc.record("x", when="2026-13-45", path=path)
    add(path, "Dup", "2026-10-01")
    with pytest.raises(ValueError):
        add(path, "dup", "2026-10-02")
    assert wc.remove("DUP", path=path) is True and wc.remove("DUP", path=path) is False and wc.load(path) == []


def test_the_file_is_written_atomically_and_round_trips(path):
    add(path, "d", "2026-10-01", kind="double_close", note="n")
    assert wc.load(path) == [{"label": "d", "date": "2026-10-01", "kind": "double_close", "note": "n"}]
    assert not list(path.parent.glob("*.tmp"))


# -- the gate -----------------------------------------------------------------------------------------------------------------------
def test_the_real_config_carries_both_limits_and_the_wisconsin_entry_is_otherwise_unchanged():
    rules = sg.load_rules()
    entry = rules.entries["WI"]
    lim = entry.principal_deal_limit
    assert (lim["statutory_max"], lim["operating_max"], lim["window_months"]) == (5, 4, 12)
    assert (lim["statutory_max_long"], lim["operating_max_long"], lim["window_months_long"]) == (10, 8, 60)
    assert lim["statute"] == "Wis. Stat. 452.01(2)(b)" and "2026-11-28" in lim["statute_text_checked"] and len(lim["triggers"]) == 4
    assert entry.status == "allowed" and entry.attorney == "pending" and "WI" in rules.not_cleared
    assert "452.01(1m)" not in json.dumps(lim)


def test_wisconsin_is_refused_at_either_limit_for_both_kinds_and_a_price_free_inquiry_goes_below_them(path):
    rules = sg.load_rules()
    assert sg.blocked_reason("WI", sg.LISTING_INQUIRY, BODY, rules, counter_path=path, today=TODAY) is None
    fill(path, ["2026-11-01"] * 4)
    for kind in (sg.LISTING_INQUIRY, sg.BUYER_MARKETING):
        why = sg.blocked_reason("WI", kind, BODY, rules, counter_path=path, today=TODAY)
        assert why and why.startswith("state gate: WI:") and "principal-deal limit is reached" in why and "12 months" in why


def test_the_five_year_limit_alone_refuses_wisconsin_through_the_gate(path):
    rules = sg.load_rules()
    fill(path, ["2022-03-01", "2022-09-01", "2023-03-01", "2023-09-01", "2024-03-01", "2024-09-01", "2025-03-01", "2026-03-01"])
    why = sg.blocked_reason("WI", sg.LISTING_INQUIRY, BODY, rules, counter_path=path, today=TODAY)
    assert why and "60 months" in why


def test_the_gate_fails_closed_on_a_corrupt_wisconsin_counter(path):
    path.write_text("not json", encoding="utf-8")
    why = sg.blocked_reason("WI", sg.LISTING_INQUIRY, BODY, sg.load_rules(), counter_path=path, today=TODAY)
    assert why and "unreadable" in why


def test_a_full_wisconsin_counter_never_touches_michigan_or_any_other_state(path, tmp_path):
    rules = sg.load_rules()
    fill(path, ["2026-11-01"] * 8)
    mi_path = tmp_path / "mi.json"                                                                       # Michigan reads ITS OWN counter, here empty
    assert sg.blocked_reason("MI", sg.LISTING_INQUIRY, BODY, rules, counter_path=mi_path, today=TODAY) is None
    for st in ("OH", "TX", "TN"):                                                                        # states with no principal_deal_limit never read a counter
        why = sg.blocked_reason(st, sg.LISTING_INQUIRY, BODY, rules, counter_path=path, today=TODAY)
        assert why is None or "principal-deal" not in why
    for st in ("NJ", "IL", "PA"):
        assert "blocked state" in sg.blocked_reason(st, sg.LISTING_INQUIRY, BODY, rules, counter_path=path, today=TODAY)
    mc.record("m", when="2026-11-01", path=mi_path)                                                       # and a Michigan deal never counts toward Wisconsin
    wi_empty = tmp_path / "wi_empty.json"
    assert sg.blocked_reason("WI", sg.LISTING_INQUIRY, BODY, rules, counter_path=wi_empty, today=TODAY) is None


def test_michigan_is_still_refused_at_its_own_limit_with_the_michigan_wording(tmp_path):
    rules = sg.load_rules()
    mi_path = tmp_path / "mi.json"
    for n in range(4):
        mc.record(f"d{n}", when="2026-11-01", path=mi_path)
    why = sg.blocked_reason("MI", sg.LISTING_INQUIRY, BODY, rules, counter_path=mi_path, today=TODAY)
    assert why and "Michigan principal-deal limit is reached" in why


def test_a_limit_configured_for_a_state_with_no_counter_module_is_refused():
    rules = sg.load_rules()
    entries = dict(rules.entries)
    oh = entries["OH"]
    from dataclasses import replace
    entries["OH"] = replace(oh, principal_deal_limit={"operating_max": 1})
    why = sg.blocked_reason("OH", sg.LISTING_INQUIRY, BODY, replace(rules, entries=entries))
    assert why and "no counter module" in why


# -- the CLI --------------------------------------------------------------------------------------------------------------------------
def test_the_cli_status_says_what_the_statute_is_and_that_it_is_not_a_safe_harbor(path, monkeypatch, capsys):
    monkeypatch.setattr(wc, "COUNTER_PATH", path)
    assert wc.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "452.01(2)(b)" in out and "NOT a safe harbor" in out and "rebuttable only by evidence" in out and "attorney must confirm what counts as a sale" in out
    assert "ONE YEAR" in out and "FIVE YEARS" in out and "710.13" in out and '"remaining": 4' in out


def test_the_cli_records_and_removes_a_deal_and_reports_errors(path, monkeypatch, capsys):
    monkeypatch.setattr(wc, "COUNTER_PATH", path)
    assert wc.main(["--record", "Elm St", "--date", "2026-12-01", "--kind", "double_close", "--note", "n"]) == 0
    assert wc.load(path) == [{"label": "Elm St", "date": "2026-12-01", "kind": "double_close", "note": "n"}]
    assert wc.main(["--record", "elm st"]) == 2                                                          # duplicate: an error, nothing more written
    assert "already recorded" in capsys.readouterr().err and len(wc.load(path)) == 1
    assert wc.main(["--record", "x", "--date", "garbage"]) == 2
    assert wc.main(["--remove", "ELM ST"]) == 0 and "removed" in capsys.readouterr().out and wc.load(path) == []
    assert wc.main(["--remove", "ghost"]) == 0 and "no such deal" in capsys.readouterr().out


def test_the_cli_with_a_corrupt_file_reports_not_ok_instead_of_crashing(path, monkeypatch, capsys):
    monkeypatch.setattr(wc, "COUNTER_PATH", path)
    path.write_text("{oops", encoding="utf-8")
    assert wc.main(["--status"]) == 0
    assert '"ok": false' in capsys.readouterr().out
    assert wc.main(["--record", "x"]) == 2


def test_the_module_docstring_names_the_right_subsection():
    doc = wc.__doc__
    assert "452.01(2)(b)" in doc and "452.01(1m)" in doc and "agency agreement" in doc
