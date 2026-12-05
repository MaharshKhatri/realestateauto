"""engine/priority_directives.py: the P1_BUYER_BLITZ file, its buyer count and run_cycle (the buyer round that goes before seller sourcing).

Offline and invented: the directives file, the buyer registry, the progress file and the partner queue live in a scratch folder, the pilot
policy is a small synthetic one (except where a test says it reads the shipped config), scripts/enrich_buyers.py is a fake except in the
end-to-end tests, which drive the real one with fake contact lookups and fake public-record discovery through the real sender's checks."""
from __future__ import annotations

import fcntl
import functools
import importlib
import json
import os
import stat
import sys
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import priority_directives as pd
from engine import quant_pricing as qp
from test_enrich_buyers import answer, eb, make_ce, make_zip_bs, swapped_sender  # noqa: F401  (eb: the real scripts/enrich_buyers.py on a scratch folder)
from test_national_autopilot import na  # noqa: F401  (the sender fixture: a scratch queue folder, no Gmail, no DNS)

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)          # 10:00 AM ET on a Friday
SAFE = "SAFE_TO_EMAIL"
FIELDS = {"type", "priority", "zip", "market", "created", "buyers", "needed", "active", "updated", "reason", "closed"}   # what other readers know
POLICY = {"markets": {
    "columbus": {"state": "OH", "county": "Franklin", "fips": "39049", "tier": 1, "zips": ["43205", "43206"]},
    "cleveland": {"state": "OH", "county": "Cuyahoga", "fips": "39035", "tier": 2, "zips": ["44102"], "exclude_zips": ["44112"],
                  "exclude_cities": ["East Cleveland"]},
    "detroit": {"state": "MI", "county": "Wayne", "fips": "26163", "tier": 2, "zips": ["48205"]},
    "milwaukee": {"state": "WI", "county": "Milwaukee", "fips": "55079", "tier": 2, "zips": ["53206"]}}}


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    """The module's state (directives, registry, progress, run lock) in this test's scratch folder; the synthetic policy; no queue boost."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(state))
    monkeypatch.setenv("CEO_STATE_DIR", str(state))
    monkeypatch.delenv("PRIORITY_DIRECTIVES_PATH", raising=False)
    monkeypatch.setattr(qp, "pilot_market_for", functools.partial(qp.pilot_market_for, policy=POLICY))
    monkeypatch.setattr(pd, "boost_partner_queue", lambda queue_path=None: 0)
    return state


def buyer(name, zips=("43206",), **extra):
    """A registry row the way scripts/enrich_buyers.py writes a discovered buyer."""
    row = {"name": name, "email": f"deals@{name.split()[0].lower()}.example", "email_verdict": SAFE, "phone": "", "market": "Columbus, OH",
           "role": "Repeat cash buyer (public record)", "box": "ZIPs " + ", ".join(zips), "zips": list(zips), "outreach_class": "STANDARD"}
    row.update(extra)
    return row


def write_registry(state, rows):
    (state / "verified_buyers.json").write_text(json.dumps({"buyers": rows}))


def directives(state):
    return json.loads((state / "priority_directives.json").read_text())["directives"]


def mode(p):
    return stat.S_IMODE(p.stat().st_mode)


@dataclass
class FakeOptions:
    """scripts/enrich_buyers.Options with contract C3's fields."""
    registry: bool = False
    discover: bool = False
    partners: bool = False
    apply: bool = False
    limit: int = 20
    force: bool = False
    markets: list | None = None
    since_days: int = 365
    min_purchases: int = 2
    now: datetime | None = None
    source: str = "cli"
    zips: tuple = ()
    seconds: float | None = None


def fake_eb(state, adds=(), on_round=None):
    """A stand-in for scripts/enrich_buyers.py: round i (an apply run) writes adds[i] new buyers placed in the asked ZIPs, the way a real
    round's discovery would; every Options it gets is recorded."""
    mod = types.SimpleNamespace(Options=FakeOptions, calls=[])

    def run_enrichment(opts):
        mod.calls.append(opts)
        n = adds[len(mod.calls) - 1] if len(mod.calls) <= len(adds) else 0
        if on_round:
            on_round(opts)
        if opts.apply and n:
            path = state / "verified_buyers.json"
            reg = json.loads(path.read_text()) if path.exists() else {"buyers": []}
            reg["buyers"] += [buyer(f"Round{len(mod.calls)} Buyer{k} LLC", zips=opts.zips) for k in range(n)]
            path.write_text(json.dumps(reg))
        return {"searches": max(1, 2 * n), "registry": {"filled_email": 0}, "discover": {"new_rows": n if opts.apply else 0},
                "partners": {"appended": n if opts.apply else 0, "would_append": 0 if opts.apply else n}, "errors": {}, "missing_module": False}

    mod.run_enrichment = run_enrichment
    return mod


def use(monkeypatch, mod):
    monkeypatch.setattr(pd, "_enrich_buyers", lambda: mod)
    return mod


# -- the file and the CLI ------------------------------------------------------------------------------------------------------------------
def test_the_cli_adds_lists_closes_and_reopens_a_directive_that_keeps_its_own_target(dirs, capsys):
    write_registry(dirs, [buyer("Alpha Homes LLC")])
    assert pd.main(["--add", "43206", "--market", "Columbus, OH", "--needed", "10", "--reason", "warm deal"]) == 0
    assert capsys.readouterr().out.strip() == "P1_BUYER_BLITZ: Columbus, OH 43206 has 1 of 10 verified cash buyers"
    [d] = directives(dirs)
    assert (d["type"], d["priority"], d["zip"], d["market"], d["buyers"], d["needed"], d["active"]) == ("P1_BUYER_BLITZ", 1, "43206", "Columbus, OH", 1, 10, True)
    assert set(d) <= FIELDS and mode(dirs / "priority_directives.json") == 0o600
    pd.refresh(NOW)                                                     # the sender's 30-minute hook never lowers the target
    assert directives(dirs)[0]["needed"] == 10
    assert pd.main(["--status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["directives"][0]["market_key"] == "columbus" and "reason" not in doc["directives"][0] and doc["file"] == "ok"
    assert pd.main(["--close", "43206"]) == 0 and capsys.readouterr().out.strip() == "no active directive"
    assert directives(dirs)[0]["closed"] is True and pd.active() == [] and pd.active(NOW) == []
    pd.refresh(NOW)
    assert directives(dirs)[0]["closed"] is True                        # a refresh never reopens it ...
    assert pd.main(["--add", "43206", "--market", "Columbus, OH"]) == 0  # ... an explicit --add does, with the target it had
    d = directives(dirs)[0]
    assert "closed" not in d and d["active"] is True and d["needed"] == 10 and [x["zip"] for x in pd.active(NOW)] == ["43206"]
    assert pd.main(["--add", "43206", "--needed", "3"]) == 0            # the operator's latest word sets it
    assert directives(dirs)[0]["needed"] == 3 and len(directives(dirs)) == 1


def test_add_warns_and_keeps_a_directive_the_policy_cannot_place_or_places_only_by_its_city(dirs, capsys):
    assert pd.main(["--add", "19103", "--market", "Philadelphia, PA"]) == 0
    assert "warning outside_policy" in capsys.readouterr().err
    assert pd.main(["--add", "43209", "--market", "Columbus, OH"]) == 0
    assert "warning zip_not_listed" in capsys.readouterr().err
    assert pd.main(["--add", "43206", "--market", "Columbus, OH"]) == 0
    assert "warning" not in capsys.readouterr().err
    assert [d["zip"] for d in directives(dirs)] == ["19103", "43209", "43206"]          # all kept: the run decides what it works


def test_a_refresh_keeps_the_target_and_reads_min_buyers_as_the_same_target(dirs):
    rows = [buyer(f"B{i} Homes LLC") for i in range(6)]
    (dirs / "priority_directives.json").write_text(json.dumps({"directives": [
        {"type": "P1_BUYER_BLITZ", "priority": 1, "zip": "43206", "market": "Columbus, OH", "needed": 5, "min_buyers": 8, "active": True},
        {"type": "P1_BUYER_BLITZ", "priority": 1, "zip": "43205", "market": "Columbus, OH", "needed": 12, "active": True}]}))
    a = pd.upsert("43206", "Columbus, OH", now=NOW, rows=rows)
    b = pd.upsert("43205", "Columbus, OH", now=NOW, rows=rows)
    assert (a["buyers"], a["needed"], a["active"], b["buyers"], b["needed"], b["active"]) == (6, 8, True, 0, 12, True)
    assert pd.upsert("43206", "", now=NOW, rows=rows, needed=6)["active"] is False      # --needed sets both names: done at 6 of 6
    assert directives(dirs)[0]["min_buyers"] == 6
    assert pd.target_of({"needed": "7"}) == 7 and pd.target_of({"needed": 0}) == pd.target_of({"needed": 51}) == pd.NEEDED
    assert pd.target_of({"needed": True}) == pd.target_of({"min_buyers": "x"}) == pd.NEEDED == 5
    with pytest.raises(ValueError):
        pd.upsert("43206", "", now=NOW, rows=rows, needed=51)


@pytest.mark.parametrize("argv", [["--add", "4320", "--market", "Columbus, OH"], ["--add", "43206", "--needed", "0"],
                                  ["--add", "43206", "--needed", "51"], ["--needed", "10"], ["--dry-run"], ["--force"],
                                  ["--run", "--budget-seconds", "0"]])
def test_bad_input_exits_2_and_writes_nothing(dirs, argv):
    with pytest.raises(SystemExit) as exc:
        pd.main(argv)
    assert exc.value.code == 2 and not (dirs / "priority_directives.json").exists()


def test_a_malformed_file_is_read_as_no_directives_and_never_written_over(dirs, monkeypatch, capsys):
    use(monkeypatch, fake_eb(dirs))
    p = dirs / "priority_directives.json"
    p.write_text("{not json")
    assert pd.load() == [] and pd.active() == [] and pd.lines() == []
    pd.refresh(NOW)
    assert pd.run_cycle(NOW)["malformed_file"] == 1 and p.read_text() == "{not json"
    assert pd.main(["--add", "43206", "--market", "Columbus, OH"]) == 2 and p.read_text() == "{not json"
    assert pd.main(["--close", "43206"]) == 2 and p.read_text() == "{not json"
    assert pd.main(["--run"]) == 0 and "malformed_file 1" in capsys.readouterr().out
    assert not (dirs / pd.PROGRESS_NAME).exists() and not (dirs / pd.RUN_LOCK_NAME).exists()
    for bad in ('{"directives": "x"}', '"text"', '{"other": 1}', "[1, 2"):
        p.write_text(bad)
        assert pd.read_file()[1] == "malformed" and pd.load() == []
    p.write_text(json.dumps([{"type": "P1_BUYER_BLITZ", "zip": "43206"}, "junk"]))   # a bare list: read the way the orchestrator reads it
    assert [d["zip"] for d in pd.load()] == ["43206"] and pd.read_file()[1] == "ok"
    p.write_text(json.dumps({"type": "P1_BUYER_BLITZ", "zip": "43205"}))             # one entry object, too
    assert [d["zip"] for d in pd.load()] == ["43205"]


def test_an_unreadable_registry_stops_the_cycle_without_rewriting_any_count(dirs, monkeypatch):
    write_registry(dirs, [buyer(f"B{i} Homes LLC") for i in range(5)])
    pd.upsert("43206", "Columbus, OH", now=NOW, needed=6)                          # 5 of 6
    stored = (dirs / "priority_directives.json").read_bytes()
    eb = use(monkeypatch, fake_eb(dirs, adds=(1,)))
    for bad in ("{not json", '{"buyers": "x"}'):
        (dirs / "verified_buyers.json").write_text(bad)
        c = pd.run_cycle(NOW)
        assert (c["registry_unreadable"], c["ran"], eb.calls) == (1, 0, []) and pd.exit_code(c) == 0
        assert (dirs / "priority_directives.json").read_bytes() == stored and not (dirs / pd.PROGRESS_NAME).exists()
    assert pd.read_registry() == ([], "unreadable") and pd.registry_rows() == []
    write_registry(dirs, [buyer("Alpha Homes LLC")])                                # one that breaks during a round: the stored count stays
    use(monkeypatch, fake_eb(dirs, on_round=lambda o: (dirs / "verified_buyers.json").write_text("{bad")))
    c = pd.run_cycle(NOW)
    assert (c["rounds"], c["errors"], directives(dirs)[0]["buyers"]) == (1, {"registry_unreadable": 1}, 1)


def test_the_count_is_reachable_buyers_placed_in_the_zip_and_follows_the_registry_folder(dirs, monkeypatch, tmp_path):
    rows = [buyer("A Homes LLC"),                                                                  # SAFE, its recorded ZIPs
            buyer("B Homes LLC", email="", email_verdict="CATCH_ALL_OR_SMS_ONLY", phone="(614) 555-0101", zips=(), box="43206 fixers"),
            buyer("C Homes LLC", zips=(), box="", market="Columbus, OH 43206"),
            buyer("D Homes LLC", email_verdict="CATCH_ALL_OR_SMS_ONLY"),                           # neither a SAFE address nor a phone
            buyer("E Homes LLC", outreach_class="SIGNED_DEALS_ONLY"),
            buyer("F Realty", role="Listing agent"),                                               # not a buyer
            buyer("G Homes LLC", zips=(), box="call 5554320601, ref 4320600712"),                  # longer digit runs holding 43206: no ZIP
            buyer("H Homes LLC", zips=("43205",)), "not a row"]
    assert pd.buyer_count("43206", rows) == 3 and pd.buyers_in(("43206", "43205"), rows) == 4 and pd.buyer_count("4320", rows) == 0
    write_registry(dirs, [r for r in rows if isinstance(r, dict)])
    assert pd.buyer_count("43206") == 3 and pd.registry_path() == dirs / "verified_buyers.json"
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "elsewhere"))                  # where enrich_buyers / the importer keep the registry
    assert pd.registry_path() == tmp_path / "elsewhere" / "verified_buyers.json" and pd.buyer_count("43206") == 0


# -- run_cycle ----------------------------------------------------------------------------------------------------------------------------
def test_a_hungry_directive_gets_rounds_until_its_target_and_is_then_done(dirs, monkeypatch):
    write_registry(dirs, [buyer("Alpha Homes LLC")])
    pd.upsert("43206", "Columbus, OH", now=NOW - timedelta(days=1), needed=6)
    eb = use(monkeypatch, fake_eb(dirs, adds=(3, 2, 4)))
    c = pd.run_cycle(NOW)
    o = eb.calls[0]
    assert (o.registry, o.discover, o.partners, o.apply, o.markets, o.zips, o.source, o.now) == (True, True, True, True, ["columbus"], ("43206",),
                                                                                                "blitz", NOW)
    assert 0 < o.seconds <= pd.DEFAULT_BUDGET
    assert [x.limit for x in eb.calls] == [10, 4]                       # 2 x what is still missing: 2 x (6 - 1), then 2 x (6 - 4)
    assert (c["ran"], c["rounds"], c["buyers_added"], c["reached_target"], c["hungry"], c["partners_appended"]) == (1, 2, 5, 1, 1, 5)
    assert c["worked"] == [{"zip": "43206", "market_key": "columbus", "zips": ["43206"], "before": 1, "after": 6, "needed": 6, "rounds": 2,
                            "partners_queued": None}]
    [d] = directives(dirs)
    assert (d["buyers"], d["needed"], d["active"]) == (6, 6, False) and pd.active() == [] and set(d) <= FIELDS
    prog = json.loads((dirs / pd.PROGRESS_NAME).read_text())
    assert (prog["runs"], prog["directives"]["43206"]["runs"], prog["directives"]["43206"]["verified"]) == (1, 1, 6)
    assert prog["directives"]["43206"]["last_run"] == "2026-12-04T15:00:00Z" and mode(dirs / pd.PROGRESS_NAME) == 0o600
    eb.calls.clear()
    c = pd.run_cycle(NOW + timedelta(hours=3))
    assert (c["hungry"], c["satisfied"], eb.calls) == (0, 1, [])        # done: nothing more is looked up
    assert json.loads((dirs / pd.PROGRESS_NAME).read_text())["runs"] == 2


def test_a_round_that_adds_nobody_ends_the_turn_and_three_rounds_is_the_most(dirs, monkeypatch):
    pd.upsert("43206", "Columbus, OH", now=NOW, needed=50)
    eb = use(monkeypatch, fake_eb(dirs, adds=(0,)))
    c = pd.run_cycle(NOW)
    assert (c["rounds"], len(eb.calls), eb.calls[0].limit, c["buyers_added"]) == (1, 1, 20, 0)          # min(20, 2 x 50)
    eb = use(monkeypatch, fake_eb(dirs, adds=(1, 1, 1, 1)))
    c = pd.run_cycle(NOW + pd.BLITZ_EVERY)
    assert (c["rounds"], len(eb.calls), c["buyers_added"]) == (pd.MAX_ROUNDS, 3, 3) and pd.MAX_ROUNDS == 3


def test_a_directive_closed_by_hand_during_a_round_gets_no_further_round(dirs, monkeypatch):
    pd.upsert("43206", "Columbus, OH", now=NOW, needed=9)
    eb = use(monkeypatch, fake_eb(dirs, adds=(2, 2, 2), on_round=lambda o: pd.close("43206")))
    c = pd.run_cycle(NOW)
    assert (c["rounds"], len(eb.calls)) == (1, 1) and directives(dirs)[0]["closed"] is True and pd.active() == []


def test_one_round_per_directive_every_two_hours_unless_forced(dirs, monkeypatch):
    pd.upsert("43206", "Columbus, OH", now=NOW, needed=10)
    eb = use(monkeypatch, fake_eb(dirs))
    assert pd.run_cycle(NOW)["ran"] == 1
    c = pd.run_cycle(NOW + timedelta(minutes=50))
    assert (c["ran"], c["recent"], len(eb.calls)) == (0, 1, 1) and pd.exit_code(c) == 0
    assert pd.run_cycle(NOW + timedelta(minutes=50), force=True)["ran"] == 1 and len(eb.calls) == 2
    # the orchestrator's next call, two hours on by its own clock, lands a few minutes "early" here: still due
    assert pd.run_cycle(NOW + timedelta(minutes=50) + pd.BLITZ_EVERY - timedelta(minutes=5))["ran"] == 1 and len(eb.calls) == 3


def test_a_run_that_finds_the_lock_held_skips_at_once_and_exits_0(dirs, monkeypatch, capsys):
    pd.upsert("43206", "Columbus, OH", now=NOW)
    eb = use(monkeypatch, fake_eb(dirs))
    fd = os.open(dirs / pd.RUN_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert pd.run_cycle(NOW) == {"skipped": "locked"} and eb.calls == []
        assert pd.main(["--run"]) == 0 and capsys.readouterr().out.strip() == "buyer blitz: skipped (locked)"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert pd.run_cycle(NOW)["ran"] == 1 and mode(dirs / pd.RUN_LOCK_NAME) == 0o600


def test_a_dry_cycle_writes_nothing_and_asks_only_for_a_dry_round(dirs, monkeypatch):
    write_registry(dirs, [buyer("Alpha Homes LLC")])
    pd.upsert("43206", "Columbus, OH", now=NOW - timedelta(days=1), needed=4)
    before = {p.name: p.read_bytes() for p in dirs.iterdir()}
    eb = use(monkeypatch, fake_eb(dirs, adds=(3,)))
    c = pd.run_cycle(NOW, dry=True)
    assert [(o.apply, o.source, o.limit) for o in eb.calls] == [(False, "blitz", 6)]
    assert (c["dry"], c["rounds"], c["partners_would_append"], c["buyers_added"], c["partners_appended"]) == (True, 1, 3, 0, 0)
    assert {p.name: p.read_bytes() for p in dirs.iterdir()} == before   # no directive, registry, progress or lock file written


@pytest.mark.parametrize("zip_code,market", [("19103", "Philadelphia, PA"), ("43604", "Toledo, OH"), ("44112", "East Cleveland, OH"),
                                             ("08608", "Trenton, NJ"), ("43206", "Columbus, GA")])
def test_a_directive_outside_every_policy_market_is_counted_and_never_enriched(dirs, monkeypatch, zip_code, market):
    pd.upsert(zip_code, market, now=NOW)
    eb = use(monkeypatch, fake_eb(dirs))
    c = pd.run_cycle(NOW)
    assert (c["outside_policy"], c["ran"], eb.calls) == (1, 0, [])
    assert pd.policy_scope({"zip": zip_code, "market": market})[0] is None


def test_the_policy_places_each_zip_and_drops_the_ones_a_market_excludes(dirs):
    assert pd.policy_scope({"zip": "43206", "market": "Columbus, OH"}) == ("columbus", ("43206",), "ok")
    assert pd.policy_scope({"zip": "43209", "market": "Columbus, OH"}) == ("columbus", ("43209",), "ok")      # by its city: kept
    assert pd.policy_scope({"zip": "44102", "zips": ["44112", "44103"], "market": "Cleveland, OH"}) == ("cleveland", ("44102", "44103"), "ok")
    assert pd.policy_scope({"zip": "43206", "zips": ["44102"], "market": "Columbus, OH"}) == ("columbus", ("43206",), "ok")   # one market a run
    assert pd.policy_scope({"zip": "", "market": "Columbus, OH"}) == (None, (), "no_zip")


def test_the_shipped_policy_names_columbus_for_a_columbus_directive():
    """The real config/pilot_policy.yaml (no synthetic policy here): "Columbus, OH" 43206 is the columbus market; Philadelphia is none."""
    assert pd.policy_scope({"zip": "43206", "market": "Columbus, OH"})[0] == "columbus"
    assert pd.policy_scope({"zip": "19103", "market": "Philadelphia, PA"})[0] is None


def test_the_time_box_leaves_the_next_directive_for_the_next_cycle(dirs, monkeypatch):
    pd.upsert("43206", "Columbus, OH", now=NOW - timedelta(days=2), needed=9)
    pd.upsert("43205", "Columbus, OH", now=NOW - timedelta(days=1), needed=9)
    clock = [5000.0]
    monkeypatch.setattr(pd, "_clock", lambda: clock[0])
    eb = use(monkeypatch, fake_eb(dirs, adds=(1, 0), on_round=lambda o: clock.__setitem__(0, clock[0] + 870.0)))
    c = pd.run_cycle(NOW, budget_seconds=900)
    assert [o.zips for o in eb.calls] == [("43206",)] and eb.calls[0].seconds == 900.0
    assert (c["ran"], c["time_box"]) == (1, 2)                           # no second round, and the next directive waits
    c = pd.run_cycle(NOW + timedelta(minutes=10), budget_seconds=900)
    assert [o.zips for o in eb.calls] == [("43206",), ("43205",)] and (c["recent"], c["ran"]) == (1, 1)
    monkeypatch.setattr(pd, "_enrich_buyers", lambda: pytest.fail("no round fits: enrich_buyers is not even loaded"))
    c = pd.run_cycle(NOW + timedelta(hours=3), budget_seconds=30)                      # a box smaller than one round
    assert (c["time_box"], c["ran"], c.get("error")) == (2, 0, None)


def test_other_directive_types_and_entries_without_a_zip_are_ignored_and_counted(dirs, monkeypatch):
    other = {"type": "P2_SELLER_PUSH", "zip": "43206", "market": "Columbus, OH", "active": True}
    (dirs / "priority_directives.json").write_text(json.dumps({"directives": [
        other, {"type": "P1_BUYER_BLITZ", "zip": "", "market": "Columbus, OH", "active": True},
        {"type": "P1_BUYER_BLITZ", "zip": "43206", "market": "Columbus, OH", "status": "done", "active": True}]}))
    eb = use(monkeypatch, fake_eb(dirs))
    c = pd.run_cycle(NOW)
    assert (c["unknown_type"], c["no_zip"], c["closed"], c["blitz"], c["ran"], eb.calls) == (1, 1, 1, 2, 0, [])
    assert directives(dirs)[0] == other


def test_an_enrich_buyers_that_cannot_run_the_round_exits_non_zero_so_the_orchestrator_runs_its_own(dirs, monkeypatch, capsys):
    pd.upsert("43206", "Columbus, OH", now=NOW)

    def broken():
        raise ImportError("scripts/enrich_buyers.py is missing")
    monkeypatch.setattr(pd, "_enrich_buyers", broken)
    c = pd.run_cycle(NOW)
    assert c["error"] == "enrich_buyers_unavailable" and c["errors"] == {"enrich_buyers:ImportError": 1} and pd.exit_code(c) == 3
    assert pd.main(["--run"]) == 3 and "error enrich_buyers_unavailable" in capsys.readouterr().out

    @dataclass
    class OldOptions:                                                    # an enrich_buyers from before the ZIP filter
        registry: bool = False
        limit: int = 20
    use(monkeypatch, types.SimpleNamespace(Options=OldOptions, run_enrichment=lambda o: pytest.fail("never a market-wide round")))
    assert pd.run_cycle(NOW)["error"] == "enrich_buyers_no_zip_filter"
    monkeypatch.setattr(pd, "_cycle", lambda *a, **k: 1 / 0)
    c = pd.run_cycle(NOW)
    assert c == {"error": "crash:ZeroDivisionError"} and pd.exit_code(c) == 1 and pd.main(["--run"]) == 1


def test_with_nothing_open_a_run_exits_0_loads_nothing_and_writes_nothing(dirs, monkeypatch, capsys):
    monkeypatch.setattr(pd, "_enrich_buyers", lambda: pytest.fail("enrich_buyers is loaded only for a due round"))
    assert pd.main(["--run"]) == 0 and capsys.readouterr().out.strip() == "buyer blitz: nothing to do"
    assert list(dirs.iterdir()) == []
    write_registry(dirs, [buyer(f"B{i} Homes LLC") for i in range(5)])
    pd.upsert("43206", "Columbus, OH", now=NOW)                          # five of five: satisfied from the start
    assert pd.main(["--run", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["satisfied"], out["hungry"], out["ran"], out["dry"]) == (1, 0, 0, False) and "@" not in json.dumps(out)


def test_the_capacity_orchestrator_reads_the_file_and_falls_back_only_on_a_non_zero_exit(dirs, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        co = importlib.import_module("capacity_orchestrator")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    pd.upsert("43206", "Columbus, OH", now=NOW, needed=8, rows=[])
    [d] = co.blitz_directives(json.loads((dirs / "priority_directives.json").read_text()))
    assert (d["zip"], d["market"], int(d.get("min_buyers") or d.get("needed"))) == ("43206", "Columbus, OH", 8)
    calls = []

    def run(args, seconds):
        if args[:2] == ["-m", "engine.priority_directives"]:
            return {"step": "directives", "exit": pd.main(args[2:])}
        calls.append(args)
        return {"step": "enrich_buyers", "exit": 0}
    monkeypatch.setattr(co, "_run", run)
    use(monkeypatch, fake_eb(dirs))
    assert [r["exit"] for r in co.blitz_round("columbus")] == [0] and calls == []        # it ran: no second round
    assert [r["exit"] for r in co.blitz_round("columbus")] == [0] and calls == []        # ran within 2 hours: still exit 0
    monkeypatch.setattr(pd, "_enrich_buyers", lambda: (_ for _ in ()).throw(ImportError("gone")))
    assert len(co.blitz_round("columbus")) == 1 and calls == []                           # nothing due: the loader isn't even tried
    pd.upsert("43205", "Columbus, OH", now=NOW, rows=[])                                   # a new hungry directive, the loader broken
    assert len(co.blitz_round("columbus")) == 3 and len(calls) == 3                       # exit 3: the orchestrator's own round
    pd.close("43206")
    pd.run_cycle(NOW + timedelta(hours=5))                  # a later run never makes a closed entry look active to the orchestrator
    assert [d["zip"] for d in co.blitz_directives(json.loads((dirs / "priority_directives.json").read_text()))] == ["43205"]
    pd.close("43205")
    assert co.blitz_directives(json.loads((dirs / "priority_directives.json").read_text())) == []


# -- end to end: the real scripts/enrich_buyers.py and the real sender's checks --------------------------------------------------------
@pytest.fixture()
def real_partner_path(eb, na, dirs, tmp_path, monkeypatch):
    """The real engine.free_lead_sourcing builds, judges (the sender's own refusal(), offline) and appends the partner notes."""
    from core.config import settings
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "",
                                                 "mailing_address": "100 Test St, Testville, OH 45999"})
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "lead_sourcing" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    real = importlib.import_module("engine.free_lead_sourcing")
    real.reset_run_state()
    monkeypatch.setattr(real, "policy", lambda: real.normalize_policy({}))
    monkeypatch.setattr(real, "_http", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    monkeypatch.setattr(pd, "_enrich_buyers", lambda: eb)
    return eb


FOUND = [{"entity": "EXAMPLE CAPITAL LLC", "market": "columbus", "state": "OH", "zips": ["43206"], "purchases": 4, "price_min": 60_000,
          "price_max": 150_000, "last_purchase": "2026-11-02", "source": "franklin_auditor", "evidence": "parcel 000-000000"},
         {"entity": "SAMPLE HOLDINGS LLC", "market": "milwaukee", "state": "WI", "zips": ["53206"], "purchases": 3, "price_min": 40_000,
          "price_max": 120_000, "last_purchase": "2026-10-20", "source": "mprop", "evidence": "taxkey 0000000000"},
         {"entity": "TEST MOTOR HOMES LLC", "market": "detroit", "state": "MI", "zips": ["48205"], "purchases": 3, "price_min": 20_000,
          "price_max": 90_000, "last_purchase": "2026-10-28", "source": "detroit_assessor", "evidence": "parcel 00000000"},
         {"entity": "OUTSIDE ZIP LLC", "market": "columbus", "state": "OH", "zips": ["43211"], "purchases": 6, "price_min": 60_000,
          "price_max": 150_000, "last_purchase": "2026-11-03", "source": "franklin_auditor", "evidence": "parcel 000-000001"}]


def test_end_to_end_a_dry_blitz_spends_nothing_and_writes_nothing(real_partner_path, dirs, na, monkeypatch):
    pd.upsert("43206", "Columbus, OH", now=NOW - timedelta(days=1), needed=2)
    before = {p.name: p.read_bytes() for p in dirs.iterdir()}
    bs = make_zip_bs(FOUND)
    monkeypatch.setitem(sys.modules, "engine.buyer_sourcing", bs)
    ce = make_ce({"EXAMPLE CAPITAL LLC": answer("deals@example-capital.example", SAFE)})
    monkeypatch.setitem(sys.modules, "engine.contact_enrichment", ce)
    c = pd.run_cycle(NOW, dry=True)
    assert bs.calls == [{"markets": ["columbus"], "zips": ["43206"], "dry": True, "limit": 200}]
    assert [x["name"] for x in ce.calls] == ["EXAMPLE CAPITAL LLC"] and all(x["dry"] is True for x in ce.calls)
    assert (c["new_rows"], c["partners_would_append"], c["partners_appended"]) == (1, 1, 0)
    assert {p.name: p.read_bytes() for p in dirs.iterdir()} == before and not na.PARTNER_QUEUE_PATH.exists()


def test_end_to_end_blitz_buyers_reach_the_partner_queue_only_through_the_senders_own_checks(real_partner_path, dirs, na, monkeypatch):
    for zip_code, market in (("43206", "Columbus, OH"), ("53206", "Milwaukee, WI"), ("48205", "Detroit, MI")):
        pd.upsert(zip_code, market, now=NOW - timedelta(days=1), needed=1)
    monkeypatch.setitem(sys.modules, "engine.buyer_sourcing", make_zip_bs(FOUND))
    ce = make_ce({"EXAMPLE CAPITAL LLC": answer("deals@example-capital.example", SAFE), "SAMPLE HOLDINGS LLC": answer("deals@sample-holdings.example", SAFE),
                  "TEST MOTOR HOMES LLC": answer("deals@test-motor-homes.example", SAFE), "OUTSIDE ZIP LLC": answer("deals@outside-zip.example", SAFE)})
    monkeypatch.setitem(sys.modules, "engine.contact_enrichment", ce)
    c = pd.run_cycle(NOW)
    assert "OUTSIDE ZIP LLC" not in [x["name"] for x in ce.calls]       # a company with no recorded purchase in the ZIP is never looked up
    assert (c["ran"], c["new_rows"], c["reached_target"]) == (3, 3, 3) and pd.active() == []
    queue = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    sent_to = sorted(i["to"] for i in queue["items"])
    assert "deals@sample-holdings.example" not in sent_to                # Wisconsin: buyer notes never go there (the sender's state gate)
    assert sent_to == ["deals@example-capital.example", "deals@test-motor-homes.example"] and not queue.get("hold")
    mi = next(i for i in queue["items"] if i["state"] == "MI")
    assert "$" not in mi["body"] and "street" not in mi                   # Michigan: no price band, no property in a buyer note
    for item in na.load_partner_queue():                                  # and the sender's own refusal() still lets each one go
        why = na.refusal(item, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), na.now_et())
        assert why is None or "recipients wait until" in why[1], why
    prog = json.loads((dirs / pd.PROGRESS_NAME).read_text())["directives"]
    assert (prog["43206"]["partners_queued"], prog["53206"]["partners_queued"], prog["43206"]["verified"]) == (1, 0, 1)


def test_the_blitz_counts_its_queued_notes_after_another_file_swapped_the_sender_module(swapped_sender, real_partner_path, dirs, na, monkeypatch):
    """tests/test_presend_gate.py pops the sender module from sys.modules and imports a new object (a full run's order: test_enrich_buyers,
    test_presend_gate, this file): the script, imported earlier, must still read the stop list and partner queue that free_lead_sourcing's
    append (which looks the sender up anew) writes for this test, so partners_queued counts the note it appended."""
    assert swapped_sender is not na
    pd.upsert("43206", "Columbus, OH", now=NOW - timedelta(days=1), needed=1)
    monkeypatch.setitem(sys.modules, "engine.buyer_sourcing", make_zip_bs(FOUND))
    monkeypatch.setitem(sys.modules, "engine.contact_enrichment", make_ce({"EXAMPLE CAPITAL LLC": answer("deals@example-capital.example", SAFE)}))
    c = pd.run_cycle(NOW)
    assert (c["ran"], c["new_rows"], c["partners_appended"]) == (1, 1, 1)
    assert [i["to"] for i in json.loads(na.PARTNER_QUEUE_PATH.read_text())["items"]] == ["deals@example-capital.example"]
    prog = json.loads((dirs / pd.PROGRESS_NAME).read_text())["directives"]["43206"]
    assert (prog["partners_queued"], prog["verified"]) == (1, 1)
