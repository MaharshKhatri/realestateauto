"""v7.0d (2026-12-11, 4 AM ET check after v7.0c went live): the listing provider's allowance is a ROLLING 24-hour window, so there is no
reset and the tier 1-2 markets drained it on every run; spillover was skipped "day_budget" four runs in a row (497 pulled, 455 duplicates,
0 new sellers). Separately, live-deal metros sat under 10 contactable buyers (Dayton 4, Akron 0). These tests pin the fixes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from test_refill_integration_1203 import FIRST, NOON, SPILL, env, row, wire  # noqa: F401 - fixture re-exported

UTC = timezone.utc


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from engine import free_lead_sourcing as fls
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("SPILLOVER_DAY_SHARE", raising=False)
    monkeypatch.setattr(fls, "PROVIDER_CALLS_PER_DAY", 100)
    monkeypatch.setattr(fls, "PROVIDER_LOOKUP_RESERVE", 0)
    monkeypatch.setattr(fls, "SPILLOVER_DAY_SHARE", 0.25)
    return fls


def _fill(fls, n: int) -> None:
    con = fls._ledger()
    try:
        hour = fls._hour_key(datetime.now(UTC))
        con.execute("INSERT OR REPLACE INTO provider_calls VALUES (?,?)", (hour, n))
    finally:
        con.close()


# -- the rolling-window hold -----------------------------------------------------------------------------------------------------------
def test_the_day_share_reads_the_env_and_is_clamped(ledger, monkeypatch):
    assert ledger.spillover_day_share() == 0.25
    monkeypatch.setenv("SPILLOVER_DAY_SHARE", "0")
    assert ledger.spillover_day_share() == 0.0
    monkeypatch.setenv("SPILLOVER_DAY_SHARE", "9")
    assert ledger.spillover_day_share() == 0.6
    monkeypatch.setenv("SPILLOVER_DAY_SHARE", "junk")
    assert ledger.spillover_day_share() == 0.25


def test_the_core_lane_cannot_take_the_spillover_share_of_the_rolling_day(ledger):
    fls = ledger
    _fill(fls, 74)                                               # 74 of 100 used in the rolling window
    with fls.provider_call_ceiling(None):
        assert fls.provider_day_left() == 26                    # no lane: the whole window
        with fls.provider_lane("core"):
            assert fls.spill_hold() == 25 and fls.provider_day_left() == 1
            assert fls._claim_provider_call() is True           # the 75th call fits
            assert fls._claim_provider_call() is False          # the 76th would eat the spillover hold
        with fls.provider_lane("spill"):
            assert fls.provider_day_left() == 25
            for _ in range(5):
                assert fls._claim_provider_call() is True
        assert fls.spill_day_used() == 5
        with fls.provider_lane("core"):
            assert fls.spill_hold() == 20                       # the hold shrinks as the spillover lane uses it
            assert fls.provider_day_left() == 0


def test_with_the_share_off_the_core_lane_has_the_whole_window(ledger, monkeypatch):
    fls = ledger
    monkeypatch.setenv("SPILLOVER_DAY_SHARE", "0")
    _fill(fls, 74)
    with fls.provider_call_ceiling(None), fls.provider_lane("core"):
        assert fls.spill_hold() == 0 and fls.provider_day_left() == 26


# -- spillover first on alternate runs, duplicate-heavy ZIPs skipped ---------------------------------------------------------------------
def test_spillover_goes_first_on_every_other_run(ledger, monkeypatch):
    fls = ledger
    seqs = [fls.next_refill_seq() for _ in range(4)]
    assert seqs == [1, 2, 3, 4]
    assert [fls.spill_first_turn(s) for s in seqs] == [True, False, True, False]
    monkeypatch.setattr(fls, "SPILLOVER_ALTERNATE", False)
    assert not fls.spill_first_turn(1)


def test_a_zip_of_mostly_duplicates_is_skipped_for_twelve_hours(ledger):
    fls = ledger
    now = datetime(2026, 12, 11, 9, tzinfo=UTC)
    res = fls.dup_skip_update({"45402": [10, 9], "45403": [10, 3], "45404": [3, 3]}, now)
    assert res == {"flagged": 1, "cleared": 0}
    assert fls.dup_skip_zips(now + timedelta(hours=1)) == frozenset({"45402"})   # too few seen in 45404: not judged
    assert fls.dup_skip_zips(now + timedelta(hours=13)) == frozenset()
    res = fls.dup_skip_update({"45402": [8, 1]}, now + timedelta(hours=2))        # new listings there again: cleared
    assert res["cleared"] == 1 and fls.dup_skip_zips(now + timedelta(hours=3)) == frozenset()


def test_the_dup_skip_switch_turns_it_off(ledger, monkeypatch):
    fls = ledger
    now = datetime(2026, 12, 11, 9, tzinfo=UTC)
    fls.dup_skip_update({"45402": [10, 10]}, now)
    monkeypatch.setattr(fls, "DUP_SKIP", False)
    assert fls.dup_skip_zips(now) == frozenset()


def test_a_skipped_zip_is_never_requested(env, monkeypatch):
    fls = env.fls
    pol = fls.normalize_policy(env.raw)
    key = FIRST[0]
    zips = pol["markets"][key]["zips"]
    w = wire(env, monkeypatch, {z: [row(key, 1, dom=90)] for z in zips})
    asked: list[str] = []
    real = fls._fetch_for_sale

    def spy(z, lo, hi, limit):
        asked.append(z)
        return real(z, lo, hi, limit)
    monkeypatch.setattr(fls, "_fetch_for_sale", spy)
    stats: dict[str, int] = {}
    fls.pull_listings(key, limit=999, stats=stats, skip_zips={zips[0]})
    assert zips[0] not in asked and stats.get("dup_zips_skipped") == 1
    assert w is not None


def test_spillover_markets_are_pulled_first_on_their_turn_even_with_tiers_one_and_two_hungry(env, monkeypatch):
    """The 2026-12-11 morning: tier 1-2 markets full of listings we already have. On a spillover-first run the spillover markets are
    asked before any tier 1-2 market; a dry run never takes the turn."""
    fls = env.fls
    pol = fls.normalize_policy(env.raw)
    rows_by_zip = {z: [] for k in FIRST for z in pol["markets"][k]["zips"]}
    for k in SPILL:
        rows_by_zip[pol["markets"][k]["zips"][0]] = [row(k, n, dom=90) for n in (1, 2)]
    wire(env, monkeypatch, rows_by_zip)
    monkeypatch.setattr(fls, "SPILLOVER_ALTERNATE", True)
    order: list[str] = []
    real_pull = fls.pull_listings

    def spy(key, **kw):
        order.append(key)
        return real_pull(key, **kw)
    monkeypatch.setattr(fls, "pull_listings", spy)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert counts.get("spillover_first") is None and order[0] in FIRST

    order.clear()
    monkeypatch.setattr(fls, "refill_turn_seq", lambda dry: 1)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert order and order[0] in SPILL, order
    assert counts.get("spillover_first") == 1 and counts.get("spillover_appended", 0) >= 1, counts


# -- the routine file never stops a priority metro's buyer search ------------------------------------------------------------------------
def test_the_routine_exemption_lets_buyer_research_through(tmp_path, monkeypatch):
    from engine import routine_coverage as rc
    monkeypatch.setenv("ROUTINE_COVERAGE_PATH", str(tmp_path / "cov.json"))
    now = datetime(2026, 12, 11, 15, tzinfo=UTC)
    rc.mark("buyer", now)
    assert rc.blocks("disposition", "buyers", now) == "buyer"
    with rc.exempt("buyer"):
        assert rc.blocks("disposition", "buyers", now) is None
        assert rc.blocks("disposition", "comps", now) is None   # deal research was never covered today
    assert rc.blocks("disposition", "buyers", now) == "buyer"


# -- priority metros --------------------------------------------------------------------------------------------------------------------
def test_priority_metros_are_live_deal_metros_under_ten_fewest_first(monkeypatch):
    from engine import buyer_targets as bt
    rows = [{"metro": "Dayton", "have": 4, "deals": ["d1"], "hunting": [], "contract": False},
            {"metro": "Akron", "have": 0, "deals": ["d2"], "hunting": [], "contract": False},
            {"metro": "Columbus", "have": 12, "deals": ["d3"], "hunting": [], "contract": True},
            {"metro": "Toledo", "have": 2, "deals": [], "hunting": [], "contract": False}]
    monkeypatch.setattr(bt, "under_target", lambda now, fresh=False: rows)
    got = bt.priority_metros(datetime(2026, 12, 11, tzinfo=UTC))
    assert [m["metro"] for m in got] == ["Akron", "Dayton"]
    assert bt.priority_metro_names(datetime(2026, 12, 11, tzinfo=UTC)) == {"akron", "dayton"}


def test_a_priority_metro_with_no_deed_source_is_searched_on_the_web_despite_the_routine_file(tmp_path, monkeypatch):
    from engine import buyer_sourcing as bs
    from engine import routine_coverage as rc
    monkeypatch.setenv("ROUTINE_COVERAGE_PATH", str(tmp_path / "cov.json"))
    now = datetime(2026, 12, 11, 15, tzinfo=UTC)
    rc.mark("buyer", now)
    seen: list[bool] = []

    def fake_web(target, wanted, stamp, limit):
        seen.append(rc.blocks("disposition", "buyers", stamp) is None)
        return [{"entity": "Sample Rehab Co LLC", "market": target["city"], "state": target["state"], "zips": [],
                 "source": "public_business_search", "role": "Local buyer", "evidence": "https://example.com/about"}]
    monkeypatch.setattr(bs, "web_candidates", fake_web)
    monkeypatch.setattr(bs, "search_targets", lambda: {("dayton", "OH"): {"city": "Dayton", "state": "OH", "zips": []}})
    monkeypatch.setattr(bs, "priority_names", lambda now: {"dayton"})
    rows = bs.discover_repeat_buyers(["dayton"], now=now, web_fallback=True, limit=5)
    assert seen == [True] and rows and rows[0]["source"] == "public_business_search"

    seen.clear()
    monkeypatch.setattr(bs, "priority_names", lambda now: set())
    bs.discover_repeat_buyers(["dayton"], now=now, web_fallback=True, limit=5)
    assert seen == [False]                                      # not a priority metro: the routine file still covers it


def test_a_priority_metro_whose_deed_source_names_no_company_falls_back_to_the_web(monkeypatch):
    from engine import buyer_sourcing as bs
    now = datetime(2026, 12, 11, 15, tzinfo=UTC)
    calls: list[str] = []
    monkeypatch.setattr(bs, "collect", lambda market, window, **kw: ({}, "test", None))
    monkeypatch.setattr(bs, "web_candidates", lambda target, wanted, stamp, limit: calls.append(target["city"]) or [
        {"entity": "Sample Holdings LLC", "market": target["city"], "state": "OH", "zips": [], "source": "public_business_search",
         "role": "Local buyer", "evidence": "https://example.com/x"}])
    monkeypatch.setattr(bs, "search_targets", lambda: {("akron", "OH"): {"city": "Akron", "state": "OH", "zips": []}})
    monkeypatch.setattr(bs, "priority_names", lambda now: {"akron"})
    rows = bs.discover_repeat_buyers(["akron"], now=now, web_fallback=True, limit=5)
    assert calls == ["Akron"] and len(rows) == 1
    assert any(e.get("after") == "empty_source" for e in bs.last_report()["sources"])

    calls.clear()
    monkeypatch.setattr(bs, "priority_names", lambda now: set())
    assert bs.discover_repeat_buyers(["akron"], now=now, web_fallback=True, limit=5) == [] and calls == []


def test_the_orchestrator_works_priority_metros_first(monkeypatch):
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    co = importlib.import_module("capacity_orchestrator")
    runs: list[list[str]] = []
    monkeypatch.setattr(co, "_run", lambda args, seconds: runs.append(args) or {"exit": 0})
    co.priority_buyer_round(["dayton", "akron"])
    assert runs[0][1:3] == ["--discover", "--apply"] and runs[0][-3:] == ["dayton", "akron", "--json"]
