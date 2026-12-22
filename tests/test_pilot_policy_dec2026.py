"""The Dec 2026 funded sprint policy (config/pilot_policy.yaml): the loader, the market tiers (the tier 3 spillover markets
included), the capacity-driven queue knobs, the ranker section, the refill split and the 2026 deed costs / double close in
engine/quant_pricing.py (Tennessee's buyer-paid recordation tax and Alabama's deed tax among them), and the earnest money, the
seller screen and the dual-exit price in engine/offer_math.py.

Every house number here is an invented test number; the only real figures are the statutory deed costs the policy file
itself carries (checked on its cited sources). No test touches the network, the database or the real state/ folder."""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

from engine import offer_math as om
from engine import quant_pricing as qp
from engine import send_state_gate as sg
from engine import state_rules as sr
from tests.test_pii_and_spread_guard import OFFER_WORDS, ladder_line, live_figures_in, live_names_in, live_streets_in

ROOT = Path(__file__).resolve().parent.parent
POLICY = ROOT / "config" / "pilot_policy.yaml"
PROFILES = ROOT / "config" / "state_profiles.yaml"
NAME = "dec_2026_funded_sprint"
FMR = {"0": 900, "1": 1000, "2": 1200, "3": 1500, "4": 1800}
BASE = dict(arv=150000, rehab=30000, ask=100000, state="OH", county="Hamilton", units=1, beds=3, fmr_rents=FMR,
            annual_taxes=2400)
# market -> (tier, state, county, FIPS, the sniper-target label each market's ZIPs come from; tier 3: the city's own name)
MARKETS = {"cincinnati": (1, "OH", "Hamilton", "39061", "Cincinnati"), "columbus": (1, "OH", "Franklin", "39049", "Columbus"),
           "indianapolis": (1, "IN", "Marion", "18097", "Indianapolis"), "cleveland": (2, "OH", "Cuyahoga", "39035", "Cleveland"),
           "akron": (2, "OH", "Summit", "39153", "Akron"), "dayton": (2, "OH", "Montgomery", "39113", "Dayton"),
           "milwaukee": (2, "WI", "Milwaukee", "55079", "Milwaukee"), "detroit": (2, "MI", "Wayne", "26163", "Detroit"),
           "memphis": (3, "TN", "Shelby", "47157", "Memphis"), "birmingham": (3, "AL", "Jefferson", "01073", "Birmingham"),
           "pontiac": (3, "MI", "Oakland", "26125", "Pontiac"), "macomb_south": (3, "MI", "Macomb", "26099", "Warren"), "wayne_suburbs": (3, "MI", "Wayne", "26163", "Redford"), "lansing": (3, "MI", "Ingham", "26065", "Lansing"), "flint": (3, "MI", "Genesee", "26049", "Flint"), "toledo": (3, "OH", "Lucas", "39095", "Toledo"), "youngstown": (3, "OH", "Mahoning", "39099", "Youngstown"), "canton": (3, "OH", "Stark", "39151", "Canton"), "fort_wayne": (3, "IN", "Allen", "18003", "Fort Wayne"), "south_bend": (3, "IN", "St. Joseph", "18141", "South Bend"), "elkhart": (3, "IN", "Elkhart", "18039", "Elkhart"), "gary": (3, "IN", "Lake", "18089", "Gary"), "chattanooga": (3, "TN", "Hamilton", "47065", "Chattanooga"), "knoxville": (3, "TN", "Knox", "47093", "Knoxville"), "montgomery": (3, "AL", "Montgomery", "01101", "Montgomery"), "mobile": (3, "AL", "Mobile", "01097", "Mobile"), "huntsville": (3, "AL", "Madison", "01089", "Huntsville")}
ZIP_PREFIXES = {"OH": (430, 459), "IN": (460, 479), "MI": (480, 499), "WI": (530, 549), "TN": (370, 385),
                "AL": (350, 369)}                                                                   # USPS 3-digit prefixes
# The tier 3 ZIPs the file's Census screen keeps (its YAML comment states the method: city land share, ACS 2020-2024 median owner
# value 60,000-160,000, renter share 35%+, 1,000+ housing units). Pinned so an edit to them is a deliberate one.
TIER3_ZIPS = {"memphis": ["38105", "38106", "38107", "38108", "38109", "38114", "38115", "38116", "38118", "38122", "38128", "38141"],
              "birmingham": ["35204", "35206", "35207", "35208", "35211", "35218", "35221", "35234"],
              "pontiac": ["48340", "48341", "48342"],
              "macomb_south": ["48021", "48089", "48091"],
              "wayne_suburbs": ["48125", "48127", "48141", "48225", "48239", "48240"],
              "lansing": ["48906", "48910", "48911", "48912", "48915"],
              "flint": ["48503", "48504", "48505", "48506", "48507"],
              "toledo": ["43605", "43607", "43608", "43609", "43610", "43612", "43613", "43620"],
              "youngstown": ["44502", "44504", "44505", "44506", "44507", "44509", "44510", "44511"],
              "canton": ["44703", "44704", "44705", "44706", "44707", "44708", "44710"],
              "fort_wayne": ["46802", "46803", "46805", "46806", "46807", "46808", "46809", "46816"],
              "south_bend": ["46601", "46613", "46614", "46615", "46616", "46617", "46619", "46628"],
              "elkhart": ["46514", "46516", "46517"],
              "gary": ["46312", "46320", "46323", "46324", "46402", "46403", "46404", "46406", "46407", "46408", "46409"],
              "chattanooga": ["37404", "37406", "37407", "37410", "37411", "37415", "37416"],
              "knoxville": ["37914", "37915", "37917", "37920", "37921"],
              "montgomery": ["36104", "36105", "36107", "36108", "36109", "36110", "36116"],
              "mobile": ["36603", "36604", "36605", "36606", "36607", "36610", "36617", "36618"],
              "huntsville": ["35805", "35810", "35811", "35816"]}
V70B_MARKETS = set(["pontiac", "macomb_south", "wayne_suburbs", "lansing", "flint", "toledo", "youngstown", "canton", "fort_wayne", "south_bend", "elkhart", "gary", "chattanooga", "knoxville", "montgomery", "mobile", "huntsville"])  # v7.0b spillover metros (ZIPs unverified, no Census screen)
QUEUE = {"target_depth": 150, "capacity_multiple": 2, "target_depth_max": 1000, "max_new_per_refill": 40,
         "overnight_max_new_per_refill": 100, "overnight_pull_multiple": 2, "tier1_share": 0.6, "contact_lookups_per_refill": 15}


def _module_scope(nodes: list[ast.stmt]):
    """Every statement that runs at import time: the module body and the blocks of its if / try / with / for / while, never a def or class body."""
    for node in nodes:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from _module_scope(getattr(node, field, None) or [])
        for handler in getattr(node, "handlers", None) or []:
            yield from _module_scope(handler.body)


def source_constant(rel_path: str, name: str) -> object:
    """A module-level literal of a script, read from its source with `ast`, never by importing it: importing the sender
    (scripts/national_autopilot.py, which the sniper also loads) with no scratch env binds the repo's REAL state/ folder and registers
    an engine.safe_state corruption listener that outlives the test, so a later test that damages a scratch copy of a send-state file
    rewrote the real state/restored.json (a 30-minute cold-mail pause on the machine that owns the queue). Strict on purpose: the name
    must be bound exactly once at import time, to a literal, or the test fails instead of comparing against a stale copy."""
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
    bound: list[ast.stmt] = []
    for node in _module_scope(tree.body):
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AugAssign) or (isinstance(node, ast.AnnAssign) and node.value is not None):
            targets = [node.target]                                 # a bare annotation (`X: tuple`) binds nothing
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        else:
            continue
        if any(isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store) and t.id == name for target in targets for t in ast.walk(target)):
            bound.append(node)
    assert len(bound) == 1, f"{name} is bound {len(bound)} times at import time in {rel_path}: read it some other way"
    node = bound[0]
    plain = (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)) or \
        isinstance(node, ast.AnnAssign)
    assert plain, f"{name} in {rel_path} is not a plain `{name} = <literal>` assignment"
    return ast.literal_eval(node.value)


def pos_suburb_block() -> dict[str, tuple[str, ...]]:
    """scripts/bom_price_drop_sniper.OH_POS_SUBURB_BLOCK (importing the sniper loads the whole sender)."""
    return source_constant("scripts/bom_price_drop_sniper.py", "OH_POS_SUBURB_BLOCK")


def sender_workspace_ramp() -> tuple[int, ...]:
    """scripts/national_autopilot.WORKSPACE_RAMP: the Workspace seats' daily cap by sending day."""
    return source_constant("scripts/national_autopilot.py", "WORKSPACE_RAMP")


@pytest.fixture(autouse=True)
def _scratch_parcel_list(tmp_path, monkeypatch):
    """No test reads the operator's real never-pursue list (state/blocked_parcels.json)."""
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "no_blocked_parcels.json"))


def scratch_policy(tmp_path, monkeypatch, edit=None, *, selector: str | None = None) -> Path:
    """Point the loader at scratch copies of the policy (after `edit`) and of the state profiles."""
    data = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    if edit:
        edit(data)
    policy = tmp_path / "pilot_policy.yaml"
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    profiles = tmp_path / "state_profiles.yaml"
    profiles.write_text(PROFILES.read_text(encoding="utf-8") if selector is None else selector, encoding="utf-8")
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", policy)
    monkeypatch.setattr(qp, "PILOT_SELECTOR_FILE", profiles)
    return policy


def policy_off(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", tmp_path / "missing_pilot_policy.yaml")
    assert qp.pilot_policy() == {}


# -- the policy file and its switch ------------------------------------------------------------------------------------------------
def test_the_policy_loads_whole_and_is_named_by_the_state_profiles_line():
    pol = qp.pilot_policy()
    assert pol["name"] == NAME and qp.pilot_policy_problems() == []
    assert pol["capital"] == 1500 and pol["reach_min"] == 0.70
    assert pol["emd"] == {"small": 250, "large": 250, "break_price": 150000, "due_business_days": 3,
                          "refundable_inspection_business_days": 10, "kill_switch_business_day": 8,
                          "wired_to": "named title company"}
    assert (pol["fees"]["floor"], pol["fees"]["target_low"], pol["fees"]["target_high"]) == (1000, 3500, 8000)
    assert pol["close_days"] == {"min": 14, "max": 21}
    assert pol["velocity"] == {"dom_free_yoy": 0.10, "dom_slope": 0.10, "dom_cap": 0.04, "reduced_free_pts": 5,
                               "reduced_slope": 0.002, "reduced_cap": 0.02, "total_cap": 0.05}
    assert pol["flood"] == {"flip_arv_haircut": 0.05, "rental_insurance_per_year": 1500}
    assert {k: pol["rental"][k] for k in ("cap_rate", "arv_ceiling", "opex_share", "vacancy", "per_unit_reserve")} == \
        {"cap_rate": 0.09, "arv_ceiling": 0.78, "opex_share": 0.47, "vacancy": 0.08, "per_unit_reserve": 3000}
    assert pol["funding"] == {"closed_title_fee_pct": 0.0, "fallback_fee_pct": 0.015,
                              "source": "operator-confirmed 2026-12-02, not independently verified"}
    assert pol["budgets"] == {"apify_usd_month": 4.50, "hunter_searches_month": 45, "serper_queries_month": 1200,
                              "rentcast_calls_month": 45, "rentcast_arv_month": 0, "rentcast_listings_month": 0,
                              "rentcast_hot_reply_reserve": 20, "tavily_searches_month": 900,
                              "jina_requests_month": 150, "firecrawl_pages_month": 900, "millionverifier_checks_month": 200}
    assert pol["queue"] == QUEUE
    assert pol["listing"] == {"price": {"min": 50000, "max": 230000}, "min_dom": 45, "price_reduced_qualifies": True,
                              "units": {"min": 1, "max": 4}, "non_institutional": True}
    assert {k: m["tier"] for k, m in pol["markets"].items()} == {k: v[0] for k, v in MARKETS.items()}
    assert pol["ranker"]["price_band"] == {"min": 50000, "max": 195000} and pol["ranker"]["dom_strong"] == 60
    weights = pol["ranker"]["weights"]
    assert weights["tier1_market"] > weights["tier2_market"] >= weights["tier3_market"] == 0
    pacing = pol["pacing"]
    assert [pacing[k] for k in ("primary", "pool1", "pool2", "pool3", "pool4")] == [20] * 5          # 2026-12-03: nothing reserved or held
    assert tuple(pacing["pool5_plus_ramp"]) == sender_workspace_ramp() and pacing["pool5_plus_ramp_days"] == 14
    assert pol["blocked_parcels_file"] == "state/blocked_parcels.json"
    assert set(pol["blocks"]["owner_kinds"]) == set(om.PILOT_BLOCK_OWNER_KINDS)
    assert set(pol["closing"]) == {"OH", "IN", "MI", "WI", "TN", "AL", "TX", "NJ"}
    assert qp.MARKET_TIERS == (1, 2, 3) and qp.SPILLOVER_TIER == 3


# the import spellings and loader calls that would run a script module in this process
_LOADERS = {"import_module", "__import__", "importorskip", "reload", "run_path", "run_module", "spec_from_file_location", "SourceFileLoader"}


def _loads_a_script(module: str) -> bool:
    return module == "scripts" or module.startswith("scripts.") or module.rsplit(".", 1)[-1] == "national_autopilot"


def test_no_test_here_loads_a_script_module():
    """The 2026-12-04 leak: `from scripts import national_autopilot` (to read WORKSPACE_RAMP) ran the sender with no scratch env, so its
    STATE_DIR was the repo's real state/ and its engine.safe_state listener stayed registered for the rest of the session. Several
    scripts load the sender when imported (the sniper, queue_ops, the importer ...), so nothing in this file imports any scripts/ module
    in any spelling: their constants come from source_constant()."""
    hits = []
    for node in ast.walk(ast.parse(Path(__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            hits += [alias.name for alias in node.names if _loads_a_script(alias.name)]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            hits += [f"{module}.{alias.name}" for alias in node.names
                     if _loads_a_script(module) or _loads_a_script(f"{module}.{alias.name}".lstrip("."))]
        elif isinstance(node, ast.Call):
            func = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            hits += [f"{func}({arg.value!r})" for arg in node.args if func in _LOADERS and isinstance(arg, ast.Constant)
                     and isinstance(arg.value, str) and (_loads_a_script(arg.value) or "national_autopilot" in arg.value)]
    assert hits == []


def test_the_policy_check_leaves_no_state_file_listener_behind(monkeypatch):
    """The same leak, run for real: with every copy of the sender dropped from the import cache, the whole-policy test registers no
    engine.safe_state listener and loads no sender (the old version registered one bound to the real state/restored.json)."""
    from engine import safe_state
    monkeypatch.setattr(safe_state, "_listeners", [])                # a listener registered now would die with this test, never leak
    for name in [m for m in sys.modules if m.rsplit(".", 1)[-1] == "national_autopilot"]:
        monkeypatch.delitem(sys.modules, name)
    if sys.modules.get("scripts") is not None:                         # `from scripts import x` reuses the package attribute first
        monkeypatch.delattr(sys.modules["scripts"], "national_autopilot", raising=False)
    test_the_policy_loads_whole_and_is_named_by_the_state_profiles_line()
    assert safe_state._listeners == []
    assert [m for m in sys.modules if m.rsplit(".", 1)[-1] == "national_autopilot"] == []


def test_source_constant_reads_one_literal_binding_and_refuses_anything_else(tmp_path):
    """The reader compares against the value the module really has at import time, or fails: a second binding, a computed value or an
    unpacked target is never read as the first literal it happens to find."""
    cases = {
        "plain.py": ("RAMP = (1, 2, 3)\ndef f():\n    RAMP = 9\nclass C:\n    RAMP = 8\n", (1, 2, 3)),
        "annotated.py": ("RAMP: tuple\nRAMP: tuple = (4, 5)\n", (4, 5)),
        "twice.py": ("RAMP = (1, 2)\nRAMP = (3, 4)\n", "bound 2 times"),
        "augmented.py": ("RAMP = (1, 2)\nRAMP += (3,)\n", "bound 2 times"),
        "branch.py": ("RAMP = (1, 2)\nif True:\n    RAMP = (5, 6)\n", "bound 2 times"),
        "except.py": ("try:\n    RAMP = (1, 2)\nexcept ValueError:\n    RAMP = (3,)\n", "bound 2 times"),
        "subscript.py": ("RAMP = (1, 2)\nTABLE = {}\nTABLE[RAMP] = 1\n", (1, 2)),               # a use of RAMP, not a binding
        "unpacked.py": ("RAMP, OTHER = (1, 2), 3\n", "not a plain"),
        "missing.py": ("OTHER = 1\n", "bound 0 times"),
        "computed.py": ("import os\nRAMP = tuple(os.environ.get('X', '1'))\n", ValueError),
    }
    for file, (source, want) in cases.items():
        path = tmp_path / file                                          # absolute, so ROOT / path is the scratch file itself
        path.write_text(source, encoding="utf-8")
        if isinstance(want, tuple):
            assert source_constant(str(path), "RAMP") == want, file
        elif isinstance(want, str):
            with pytest.raises(AssertionError, match=want):
                source_constant(str(path), "RAMP")
        else:
            with pytest.raises(want):
                source_constant(str(path), "RAMP")


def test_the_shipped_policy_has_zero_problems_and_every_section_the_validator_requires():
    """The file as committed: no problem at all (a single one would turn the whole sprint policy off), read straight from disk."""
    raw = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    assert qp._pilot_problems(raw) == [] and qp.pilot_policy_problems() == []
    assert set(qp._PILOT_SECTIONS) <= set(raw) and {"listing", "ranker"} <= set(qp._PILOT_SECTIONS)
    assert qp.pilot_policy()["name"] == NAME


def test_the_built_in_copies_are_the_shipped_values():
    """pilot_knob falls back on PILOT_KNOBS while no policy is active: those copies must be what the file says today."""
    raw = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    for key, (value, low, high, required) in qp.PILOT_KNOBS.items():
        got = qp._dig(raw, key)
        assert got is not None or not required, key
        if got is not None:
            assert got == value and low <= value <= high, key
    rental = yaml.safe_load((ROOT / "config" / "rental_yield.yaml").read_text(encoding="utf-8"))
    # the rental head's shared assumptions are the operator's rental_yield.yaml values (vacancy differs on purpose)
    assert qp.PILOT_KNOBS["rental.cap_rate"][0] == rental["cap_rate"]["value"]
    assert qp.PILOT_KNOBS["rental.arv_ceiling"][0] == rental["arv_factor"]["value"]
    assert qp.PILOT_KNOBS["rental.opex_share"][0] == rental["opex_ratio"]["value"]
    assert qp.PILOT_KNOBS["rental.per_unit_reserve"][0] == rental["compliance_buffer_per_unit"]["value"]
    assert qp.PILOT_KNOBS["rental.unit_beds_when_unknown"][0] == rental["assumed_unit_beds"]["value"]
    assert rental["opex_includes_taxes"]["value"] is False


def test_the_market_zips_are_the_sniper_targets_for_each_city_less_the_point_of_sale_suburbs():
    """Three tier 1 markets and five tier 2 ones. Each market's ZIPs are exactly the sniper's investor ZIPs for that city (its own
    label, so Detroit is the City of Detroit's ZIPs and none of the suburb targets), less the ones it leaves out (exclude_zips: the ZIPs
    the Ohio point-of-sale suburbs cover much of, the sniper's own point-of-sale ZIP among them); every ZIP is in its state's USPS range
    and in one market only. Tiers 1-2 only: the tier 3 ZIPs come from the file's Census screen instead (Memphis has no sniper targets,
    and the sniper's Birmingham list reaches into suburbs the city screen leaves out), see the next test."""
    pol = qp.pilot_policy()
    targets = yaml.safe_load((ROOT / "config" / "sniper_targets.yaml").read_text(encoding="utf-8"))["targets"]
    pos = pos_suburb_block()
    assert pos["zips"] and pos["cities"]
    assert list(pol["markets"]) == list(MARKETS)                       # tier 1 first: the order a refill visits them
    assert [m["tier"] for m in pol["markets"].values()] == sorted(m["tier"] for m in pol["markets"].values())
    seen: list[str] = []
    for key, (tier, state, county, fips, label) in MARKETS.items():
        if tier >= qp.SPILLOVER_TIER:
            continue
        m = pol["markets"][key]
        assert (m["tier"], m["state"], m["county"], m["fips"]) == (tier, state, county, fips), key
        sniper = {z for t in targets if t["label"].split()[0] == label and t["state"] == state for z in t["zips"]}
        left_out = set(m.get("exclude_zips") or [])
        assert sniper and set(m["zips"]) | left_out == sniper and not set(m["zips"]) & left_out, key
        assert m["zips"] == sorted(m["zips"]) and len(m["zips"]) == len(set(m["zips"])), key
        lo, hi = ZIP_PREFIXES[state]
        assert all(lo <= int(z[:3]) <= hi for z in m["zips"]), key
        assert m["price"] == {"min": 50000, "max": 230000} and m["min_dom"] == 45 and m["units"] == {"min": 1, "max": 4}
        seen += m["zips"]
    assert len(seen) == len(set(seen)) and not set(pos["zips"]) & set(seen)
    # by the Census 2020 ZCTA-to-place land shares the file cites: a point-of-sale suburb covers a quarter or more of these
    assert set(pol["markets"]["cleveland"]["exclude_zips"]) == {"44112", "44119", "44120"} >= set(pos["zips"])
    suburbs = {t["label"].rsplit(" ", 1)[0] for t in targets if t["state"] == "MI" and not t["label"].startswith("Detroit")}
    assert suburbs and not {z for t in targets if t["label"].rsplit(" ", 1)[0] in suburbs for z in t["zips"]} & set(seen)


def test_the_tier_3_markets_are_the_census_screen_zips_with_their_own_stricter_screen():
    """Memphis and Birmingham: tier 3, after every tier 1-2 market; ZIPs pinned to the Census screen the YAML comment describes, each in
    its state's USPS range and in no other market; their own 50,000-195,000 band and 60+ days, inside the shared screen and stricter than
    it. Birmingham against the sniper's Birmingham targets: the five city ZIPs both lists hold, and none of the sniper's ZIPs that lie
    mostly in Irondale, Tarrant, Adamsville, Midfield or Trussville."""
    pol = qp.pilot_policy()
    raw_text = POLICY.read_text(encoding="utf-8")
    targets = yaml.safe_load((ROOT / "config" / "sniper_targets.yaml").read_text(encoding="utf-8"))["targets"]
    others = {z for k, m in pol["markets"].items() if k not in TIER3_ZIPS for z in m["zips"]}
    assert not set(TIER3_ZIPS["memphis"]) & set(TIER3_ZIPS["birmingham"])
    for key, zips in TIER3_ZIPS.items():
        tier, state, county, fips, _label = MARKETS[key]
        m = pol["markets"][key]
        assert (m["tier"], m["state"], m["county"], m["fips"]) == (tier, state, county, fips) and tier == qp.SPILLOVER_TIER, key
        assert m["zips"] == zips == sorted(set(zips)) and (3 if key in V70B_MARKETS else 8) <= len(zips) <= 12, key
        lo, hi = ZIP_PREFIXES[state]
        assert all(lo <= int(z[:3]) <= hi for z in zips) and not set(zips) & others, key
        assert m["price"] == {"min": 50000, "max": 195000} and m["min_dom"] == 60 and m["units"] == {"min": 1, "max": 4}, key
        assert pol["listing"]["price"]["min"] <= m["price"]["min"] < m["price"]["max"] <= pol["listing"]["price"]["max"], key
        assert m["min_dom"] >= pol["listing"]["min_dom"] and not m.get("exclude_zips") and not m.get("exclude_cities"), key
    sniper = {z for t in targets if t["state"] == "AL" and t["label"].split()[0] == "Birmingham" for z in t["zips"]}
    assert set(TIER3_ZIPS["birmingham"]) & sniper == {"35204", "35207", "35208", "35211", "35218"}
    assert not {"35210", "35217", "35224", "35228", "35235"} & set(TIER3_ZIPS["birmingham"])
    assert not {z for t in targets if t["state"] == "TN" for z in t["zips"]}                         # Memphis has no sniper targets
    for words in ("B25077", "B25003", "B25002", "ZCTA-to-place", "60,000-160,000", "at least 35%"):     # the method is in the file
        assert words in raw_text, words


def test_no_market_sits_in_a_state_the_send_gate_blocks():
    """Pittsburgh PA, Kansas City MO and St. Louis MO were asked for as tier 3 too: the send gate hard-blocks Pennsylvania (Act 52 of
    2024) and Missouri (SB 973), so no market may sit there, nor in any other state the live gate blocks. The loader's own built-in list
    (quant_pricing.NEVER_SOURCED_STATES, which turns the policy off) is a part of the gate's list, never looser."""
    rules = sg.load_rules()
    assert rules.readable and {"PA", "MO", "NJ", "IL", "OK", "SC"} <= rules.blocked
    assert qp.NEVER_SOURCED_STATES <= rules.blocked and {"PA", "MO"} <= qp.NEVER_SOURCED_STATES
    states = {m["state"] for m in qp.pilot_policy()["markets"].values()}
    assert {"TN", "AL"} <= states and not states & rules.blocked


def test_cleveland_keeps_every_point_of_sale_suburb_out_by_city():
    """The sniper never auto-releases an Ohio point-of-sale-inspection suburb; the Cleveland market lists the same suburbs, so one
    inside a ZIP it shares with the city is still out of the market."""
    pos = pos_suburb_block()
    cleveland = qp.pilot_policy()["markets"]["cleveland"]
    assert {c.lower() for c in cleveland["exclude_cities"]} == set(pos["cities"])
    for city in cleveland["exclude_cities"]:
        for spelled in (city, city.upper(), f" {city.lower()}, "):
            got = qp.pilot_market_for(zip_code="44105", city=spelled, state="OH")        # Slavic Village's ZIP, 10% Garfield Heights
            assert got["key"] is None and got["tier"] is None and "exclude_cities" in got["excluded"], spelled
    assert qp.pilot_market_for(zip_code="44105", city="Cleveland", state="OH")["key"] == "cleveland"
    for z in cleveland["exclude_zips"]:                                                  # named only "Cleveland": still out
        for named in ("Cleveland", "Cincinnati", None):                                  # ... whatever market a lead names
            got = qp.pilot_market_for(zip_code=z, city="Cleveland", market=named)
            assert got["key"] is None and "exclude_zips" in got["excluded"], (z, named)


def test_state_profiles_keeps_loading_for_the_send_gate_and_state_rules():
    text = PROFILES.read_text(encoding="utf-8")
    assert [ln for ln in text.splitlines() if ln.startswith("pilot_policy:")] == \
        [ln for ln in text.splitlines() if "pilot_policy" in ln.split("#")[0]]
    assert len([ln for ln in text.splitlines() if re.match(rf"^pilot_policy:\s+{NAME}\b", ln)]) == 1
    assert {"version", "pilot_policy", "deal_floors", "send_gate", "states"} <= set(yaml.safe_load(text))
    rules = sg.load_rules()
    assert rules.readable and rules.source == "config/state_profiles.yaml"
    assert {"NJ", "IL", "OK", "SC", "PA"} <= rules.blocked and {"OH", "IN", "MI", "TX"} <= set(rules.entries)
    sr.reload()
    try:
        assert sr.supported_states() == ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS"]
        assert sr.blocked_states() == ["IL", "OK", "SC"]
        assert sr._raw()["pilot_policy"] == NAME
        assert qp.costs_for("NJ") is qp.costs()                      # the NJ identity the tri-state tests pin
    finally:
        sr.reload()


def test_removing_the_state_profiles_line_switches_the_pilot_off(tmp_path, monkeypatch):
    without = "".join(ln for ln in PROFILES.read_text(encoding="utf-8").splitlines(keepends=True)
                      if not ln.startswith("pilot_policy:"))
    scratch_policy(tmp_path, monkeypatch, selector=without)
    assert qp.pilot_policy() == {}
    assert any("names no pilot_policy" in p for p in qp.pilot_policy_problems())


@pytest.mark.parametrize("edit, needle", [
    (lambda d: d.update(name="another_policy"), "another_policy"),
    (lambda d: d.pop("name"), "no name"),
    (lambda d: d["fees"].update(floor="2,500"), "fees.floor"),
    (lambda d: d["fees"].update(target_low=9000), "fees: needs floor"),
    (lambda d: d["emd"].update(small=5000), "emd.small is above"),
    (lambda d: d["rental"].pop("vacancy"), "rental.vacancy: missing"),
    (lambda d: d["velocity"].update(total_cap=0.9), "velocity.total_cap"),
    (lambda d: d["blocks"]["listing_patterns"]["reo"].append("(unclosed"), "not a valid regular expression"),
    (lambda d: d["markets"]["columbus"].update(zips=[43201]), "markets.columbus.zips"),
    (lambda d: d["markets"]["cincinnati"].update(units={"min": 1, "max": 6}), "markets.cincinnati.units"),
    (lambda d: d["closing"]["OH"].update(unit=0), "closing.OH.unit"),
    (lambda d: d["closing"]["OH"]["counties"]["hamilton"].update(fips=39061), "hamilton.fips"),
    (lambda d: d["closing"]["TX"]["owner_title_premium"].update(rate_over_base=4.94), "owner_title_premium"),
    (lambda d: d.pop("closing"), "closing: missing"),
    (lambda d: d.pop("blocked_parcels_file"), "blocked_parcels_file"),
    # 2026-12-03: market tiers, the listing screen, budgets, the queue, the ranker and the county unit
    (lambda d: d["markets"]["detroit"].pop("tier"), "markets.detroit.tier"),
    (lambda d: d["markets"]["akron"].update(tier=4), "markets.akron.tier"),
    (lambda d: d["markets"]["cincinnati"].update(tier="1"), "markets.cincinnati.tier"),
    (lambda d: d["markets"]["dayton"].update(tier=True), "markets.dayton.tier"),
    (lambda d: d["markets"]["akron"]["zips"].append("45205"), "45205 is already listed under markets.cincinnati"),
    (lambda d: d["markets"]["milwaukee"]["zips"].append("53206"), "53206 is already listed under markets.milwaukee"),
    (lambda d: d["markets"]["cleveland"].update(exclude_cities="East Cleveland"), "markets.cleveland.exclude_cities"),
    (lambda d: d["markets"]["cleveland"].update(exclude_cities=["Euclid", ""]), "markets.cleveland.exclude_cities"),
    (lambda d: d["markets"].update({"New Market": d["markets"].pop("dayton")}), "lower-case letters"),
    (lambda d: d.pop("listing"), "listing: missing"),
    (lambda d: d["listing"]["price"].update(min=240000), "listing.price.min is not below listing.price.max"),
    (lambda d: d["listing"]["units"].update(min=3, max=2), "listing.units.min is above"),
    (lambda d: d["listing"].update(price_reduced_qualifies="yes"), "listing.price_reduced_qualifies"),
    (lambda d: d["budgets"].pop("tavily_searches_month"), "budgets.tavily_searches_month: missing"),
    (lambda d: d["budgets"].update(millionverifier_checks_month=-1), "budgets.millionverifier_checks_month"),
    (lambda d: d["budgets"].update(rentcast_arv_month=46), "rentcast_arv_month is above"),
    (lambda d: d["budgets"].update(rentcast_listings_month=26), "the hot replies' reserve must stay whole"),
    (lambda d: d["budgets"].update(rentcast_hot_reply_reserve=46), "the hot replies' reserve must stay whole"),
    (lambda d: d["budgets"].update(rentcast_listings_month=6, rentcast_hot_reply_reserve=40), "the hot replies' reserve must stay whole"),
    (lambda d: d["budgets"].pop("rentcast_listings_month"), "budgets.rentcast_listings_month: missing"),
    (lambda d: d["queue"].update(contact_lookups_per_refill=101), "queue.contact_lookups_per_refill"),
    (lambda d: d["queue"].update(max_new_per_refill=151), "max_new_per_refill is above"),
    (lambda d: d["queue"].update(tier1_share=1.5), "queue.tier1_share"),
    (lambda d: d["markets"]["cleveland"]["exclude_zips"].append("44102"), "44102 is also in its zips"),
    (lambda d: d["markets"]["cleveland"].update(exclude_zips=[44112]), "markets.cleveland.exclude_zips"),
    # 2026-12-04: the tier 3 markets, the states never sourced, the capacity-driven queue and the Tennessee / Alabama deed costs
    (lambda d: d["markets"]["memphis"].update(tier=0), "markets.memphis.tier"),
    (lambda d: d["markets"]["memphis"].update(price={"min": 50000, "max": 240000}), "markets.memphis.price: 50,000-240,000 is not inside"),
    (lambda d: d["markets"]["birmingham"].update(price={"min": 40000, "max": 195000}), "markets.birmingham.price: 40,000-195,000 is not"),
    (lambda d: d["markets"]["birmingham"].update(price={"min": 195000, "max": 50000}), "markets.birmingham.price: needs min < max"),
    (lambda d: d["markets"]["memphis"].update(min_dom=-1), "markets.memphis.min_dom"),
    (lambda d: d["markets"]["memphis"].update(min_dom=400), "markets.memphis.min_dom"),
    (lambda d: d["markets"]["birmingham"].update(min_dom="60"), "markets.birmingham.min_dom"),
    (lambda d: d["markets"]["birmingham"]["zips"].append("38106"), "38106 is already listed under markets.memphis"),
    (lambda d: d["markets"].update(pittsburgh={**d["markets"]["memphis"], "state": "PA", "county": "Allegheny", "fips": "42003",
                                               "zips": ["15206"]}), "markets.pittsburgh.state: PA is a state the send gate hard-blocks"),
    (lambda d: d["markets"].update(st_louis={**d["markets"]["memphis"], "state": "MO", "county": "St. Louis City", "fips": "29510",
                                             "zips": ["63115"]}), "markets.st_louis.state: MO is a state the send gate hard-blocks"),
    (lambda d: d["markets"]["akron"].update(state="NJ"), "markets.akron.state: NJ is a state"),
    (lambda d: d["queue"].pop("capacity_multiple"), "queue.capacity_multiple: missing"),
    (lambda d: d["queue"].update(capacity_multiple=0.4), "queue.capacity_multiple=0.4 is outside"),
    (lambda d: d["queue"].update(capacity_multiple=11), "queue.capacity_multiple=11 is outside"),
    (lambda d: d["queue"].update(capacity_multiple="2"), "queue.capacity_multiple='2' is outside"),
    (lambda d: d["queue"].pop("target_depth_max"), "queue.target_depth_max: missing"),
    (lambda d: d["queue"].update(target_depth_max=5001), "queue.target_depth_max=5001 is outside"),
    (lambda d: d["queue"].update(target_depth_max=149), "queue.target_depth_max is below queue.target_depth"),
    (lambda d: d["queue"].pop("overnight_max_new_per_refill"), "queue.overnight_max_new_per_refill: missing"),
    (lambda d: d["queue"].update(overnight_max_new_per_refill=151), "queue.overnight_max_new_per_refill=151 is outside"),
    (lambda d: d["queue"].update(overnight_max_new_per_refill=39), "is below queue.max_new_per_refill"),
    (lambda d: d["queue"].update(target_depth=40, target_depth_max=60), "overnight_max_new_per_refill is above queue.target_depth_max"),
    (lambda d: d["queue"].pop("overnight_pull_multiple"), "queue.overnight_pull_multiple: missing"),
    (lambda d: d["queue"].update(overnight_pull_multiple=0.5), "queue.overnight_pull_multiple=0.5 is outside"),
    (lambda d: d["queue"].update(overnight_pull_multiple=5), "queue.overnight_pull_multiple=5 is outside"),
    (lambda d: d["closing"]["TN"].update(tax_payer="grantee"), "closing.TN.tax_payer: must be one of seller, buyer"),
    (lambda d: d["closing"]["AL"]["counties"]["jefferson"].update(tax_payer=["buyer"]), "closing.AL.counties.jefferson.tax_payer"),
    (lambda d: d["closing"]["TN"].update(tax_receipt_fee=-1), "closing.TN.tax_receipt_fee"),
    (lambda d: d["closing"]["TN"].update(state_rate_per_unit="0.37"), "closing.TN.state_rate_per_unit"),
    (lambda d: d["closing"]["AL"].pop("unit"), "closing.AL.unit: missing"),
    (lambda d: d["closing"]["AL"]["counties"]["jefferson"].update(fips=1073), "jefferson.fips"),
    (lambda d: d["closing"]["TN"]["counties"]["shelby"].update(buyer_recording=-12), "closing.TN.counties.shelby.buyer_recording"),
    (lambda d: d.pop("ranker"), "ranker: missing"),
    (lambda d: d.update(ranker=[1, 2]), "ranker: not a mapping"),
    (lambda d: d["ranker"].pop("price_band"), "ranker.price_band: missing"),
    (lambda d: d["ranker"]["price_band"].update(max=40000), "ranker.price_band: needs min < max"),
    (lambda d: d["ranker"].update(ideal_price={"min": 50000, "max": 9_000_000}), "ranker.ideal_price: needs min < max"),
    (lambda d: d["ranker"].pop("dom_strong"), "ranker.dom_strong: missing"),
    (lambda d: d["ranker"].update(dom_strong="60"), "ranker.dom_strong='60' is outside"),
    (lambda d: d["ranker"].update(dom_partial=90), "ranker.dom_partial is above ranker.dom_strong"),
    (lambda d: d["ranker"].update(reach_weak=0.8), "ranker.reach_weak is not below ranker.reach_strong"),
    (lambda d: d["ranker"].update(cut_deep_share=1.5), "ranker.cut_deep_share"),
    (lambda d: d["ranker"].update(buyer_density_full=0), "ranker.buyer_density_full"),
    (lambda d: d["ranker"].update(price_partial_max=150000), "ranker.price_partial_max is below"),
    (lambda d: d["ranker"].update(bands={"A": 50, "B": 60, "C": 30}), "ranker.bands"),
    (lambda d: d["ranker"].update(bands={"A": 70, "B": 50}), "ranker.bands"),
    (lambda d: d["ranker"].pop("weights"), "ranker.weights: missing"),
    (lambda d: d["ranker"].update(weights={}), "ranker.weights: expected"),
    (lambda d: d["ranker"]["weights"].update(retail=-150), "ranker.weights.retail"),
    (lambda d: d["ranker"]["weights"].update(blocked="-30"), "ranker.weights.blocked"),
    (lambda d: d["ranker"]["weights"].update({"Bad Name": 0}), "ranker.weights.Bad Name"),
    (lambda d: d["closing"]["OH"]["counties"]["summit"].pop("total_rate_per_unit"), "needs its own total_rate_per_unit"),
    (lambda d: d["closing"]["WI"].update(state_rate_per_unit=-0.3), "closing.WI.state_rate_per_unit"),
])
def test_one_bad_value_turns_the_whole_policy_off(tmp_path, monkeypatch, edit, needle):
    scratch_policy(tmp_path, monkeypatch, edit)
    assert qp.pilot_policy() == {}
    problems = qp.pilot_policy_problems()
    assert problems and any(needle in p for p in problems), problems


def test_a_missing_or_broken_file_means_no_policy(tmp_path, monkeypatch):
    path = scratch_policy(tmp_path, monkeypatch)
    assert qp.pilot_policy()["name"] == NAME                           # the untouched scratch copy is valid
    path.write_text("name: [unclosed\n", encoding="utf-8")
    assert qp.pilot_policy() == {} and "unreadable" in qp.pilot_policy_problems()[0]
    monkeypatch.setattr(qp, "PILOT_POLICY_FILE", tmp_path / "gone.yaml")
    assert qp.pilot_policy() == {} and qp.pilot_policy_problems() == ["gone.yaml is missing"]
    scratch_policy(tmp_path, monkeypatch)
    monkeypatch.setattr(qp, "PILOT_SELECTOR_FILE", tmp_path / "no_profiles.yaml")
    assert qp.pilot_policy() == {} and qp.pilot_policy_problems() == ["no_profiles.yaml is missing"]


def test_the_loader_ignores_a_replaced_state_rules_raw(monkeypatch):
    monkeypatch.setattr(sr, "_raw", lambda: {})
    assert qp.pilot_policy()["name"] == NAME


def test_each_call_gets_its_own_copy_and_an_edit_is_read_at_once(tmp_path, monkeypatch):
    path = scratch_policy(tmp_path, monkeypatch)
    first = qp.pilot_policy()
    first["fees"]["floor"] = 1
    first["markets"].clear()
    again = qp.pilot_policy()
    assert again["fees"]["floor"] == 1000 and len(again["markets"]) == len(MARKETS)
    path.write_text(path.read_text(encoding="utf-8").replace("floor: 1000", "floor: 250"), encoding="utf-8")
    later = path.stat().st_mtime_ns + 5_000_000_000
    os.utime(path, ns=(later, later))
    assert qp.pilot_policy()["fees"]["floor"] == 250 and qp.pilot_knob("fees.floor") == 250


def test_pilot_knob_uses_the_shipped_values_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert qp.pilot_knob("fees.floor") == 1000 and qp.pilot_knob("rental.cap_rate") == 0.09
    assert qp.pilot_knob("funding.fallback_fee_pct") == 0.015 and qp.pilot_knob("reach_min") == 0.70
    assert qp.pilot_knob("queue.target_depth") == 150 and qp.pilot_knob("queue.tier1_share") == 0.6
    assert qp.pilot_knob("listing.price.min") == 50000 and qp.pilot_knob("budgets.rentcast_arv_month") == 0
    assert (qp.pilot_knob("queue.capacity_multiple"), qp.pilot_knob("queue.target_depth_max"),
            qp.pilot_knob("queue.overnight_max_new_per_refill"), qp.pilot_knob("queue.overnight_pull_multiple")) == (2, 1000, 100, 2)
    assert qp.pilot_knob("budgets.rentcast_listings_month") == 0          # RentCast stays off even on the built-in numbers
    with pytest.raises(KeyError):
        qp.pilot_knob("fees.tip")


# -- the markets' send gate, deed costs and the listing screen (2026-12-03) -------------------------------------------------------------
def test_every_market_state_passes_the_send_gate_for_a_price_free_listing_inquiry(tmp_path):
    """The refill skips a market whose state the gate refuses (free_lead_sourcing._market_gated), so a market in a state the gate
    does not allow would be dead weight: every market's state has a complete allowed / inquiry-only entry, is on no blocked list, and
    a price-free availability question (with the state's statutory lines) clears the gate for every one of its ZIPs. The principal-
    deal counters read an empty scratch file here; the live counters still decide on the day."""
    rules = sg.load_rules()
    assert rules.readable
    body = "Hi there,\n\nIs the house still available, and is the seller open to an as-is cash offer?\n\nThanks"
    for key, m in qp.pilot_policy()["markets"].items():
        st = m["state"]
        entry = rules.entries.get(st)
        assert st not in rules.blocked and entry is not None and entry.status in ("allowed", "inquiry_only"), key
        assert not entry.problems() and not entry.requires_item_clearance, key
        text = "\n".join([*sg.disclosure_lines(st), body])
        for z in m["zips"]:
            why = sg.blocked_reason(st, sg.LISTING_INQUIRY, text, rules, zip=z, city=key.title(),
                                    counter_path=tmp_path / f"{st}_principal_deals.json")
            assert why is None, (key, z, why)


def test_every_market_has_its_deed_costs_on_file_and_its_county_is_found():
    pol = qp.pilot_policy()
    for key, m in pol["markets"].items():
        block = pol["closing"][m["state"]]
        d = qp.closing_drag_2026(m["state"], m["county"], 100000)
        assert d["total"] is not None and d["complete"] is True and d["double_close_viable"] is True, key
        county = qp._county_name_key(m["county"])
        listed = (block.get("counties") or {}).get(county)
        if listed is not None:
            assert listed["fips"] == m["fips"] and d["county"] == county, key
            assert qp.closing_drag_2026(m["state"], m["fips"], 100000)["total"] == d["total"], key
        elif m["state"] == "OH":
            raise AssertionError(f"{key}: an Ohio market whose county rate is not on file would be priced at the statutory maximum")


@pytest.mark.parametrize("state, county, seller_tax, buyer_fixed, total, what", [
    ("OH", "Summit", 400.0, 34.0, 434.5, "conveyance fee (0.4 per 100)"),
    ("OH", "39153", 400.0, 34.0, 434.5, "conveyance fee (0.4 per 100)"),
    ("OH", "Montgomery", 300.0, 34.0, 334.5, "conveyance fee (3 per 1,000)"),
    ("OH", "113", 300.0, 34.0, 334.5, "conveyance fee (3 per 1,000)"),
    ("WI", "Milwaukee", 300.0, 30.0, 330.0, "real estate transfer fee (0.3 per 100)"),
    ("Wisconsin", "55079", 300.0, 30.0, 330.0, "real estate transfer fee (0.3 per 100)"),
    ("WI", "Sample", 300.0, 30.0, 330.0, "real estate transfer fee (0.3 per 100)"),          # statewide: no county figures
])
def test_the_new_county_and_wisconsin_deed_costs_on_a_100k_deal(state, county, seller_tax, buyer_fixed, total, what):
    d = qp.closing_drag_2026(state, county, 100000)
    assert (d["seller_tax"], d["buyer_fixed"], d["total"], d["items"][0]["what"]) == (seller_tax, buyer_fixed, total, what)
    assert d["complete"] is True and d["double_close_viable"] is True
    assert any("verified 2026-12-03" in s for s in d["sources"]) and not any("statutory maximum" in n for n in d["notes"])


def test_summit_rounds_to_the_next_100_and_wisconsin_charges_each_100_or_fraction():
    """Summit: 4 per 1,000 on the price rounded up to the next 100 (Ohio's other counties count a partial 1,000 whole); Wisconsin: 30
    cents for each 100 of value or fraction thereof (Wis. Stat. 77.22(1))."""
    assert qp.closing_drag_2026("OH", "Summit", 100050)["seller_tax"] == 400.4
    assert qp.closing_drag_2026("OH", "Summit", 100001)["seller_tax"] == 400.4
    assert qp.closing_drag_2026("OH", "Montgomery", 100001)["seller_tax"] == 303.0
    assert qp.closing_drag_2026("OH", "Summit", 100000, parcels=2)["seller_fixed"] == 1.0           # the 0.50 lot fee per parcel
    assert qp.closing_drag_2026("WI", "Milwaukee", 100001)["seller_tax"] == 300.3
    assert qp.closing_drag_2026("WI", "Milwaukee", 99)["seller_tax"] == 0.3
    assert qp.closing_drag_2026("WI", "Milwaukee", 100000)["seller_fixed"] == 0.0


def test_a_county_unit_is_used_only_with_the_countys_own_rate(monkeypatch):
    """A county's own `unit` goes with its own total_rate_per_unit (the loader refuses one without it); even a hand-made policy that
    skips the loader never charges the state's per-1,000 rate per 100."""
    pol = qp.pilot_policy()
    pol["closing"]["OH"]["counties"]["summit"].pop("total_rate_per_unit")
    monkeypatch.setattr(qp, "pilot_policy", lambda: pol)
    d = qp.closing_drag_2026("OH", "Summit", 100000)
    assert d["seller_tax"] == 400.0 and d["items"][0]["what"] == "conveyance fee (4 per 1,000)"


def test_wisconsin_double_close_pays_the_fee_on_both_deeds():
    dc = qp.double_close_costs("WI", "Milwaukee", 100000, 110000)
    assert (dc["leg_a"], dc["leg_b"], dc["funding_fee"], dc["total"]) == (30.0, 330.0, 0.0, 360.0)
    assert dc["viable"] is True and dc["complete"] is True and any("both deeds pay" in n for n in dc["notes"])
    tx = qp.double_close_costs("WI", "Milwaukee", 100000, 110000, funding="transactional")
    assert (tx["funding_fee"], tx["total"]) == (1500.0, 1860.0)


def test_a_wisconsin_and_a_summit_house_price_through_the_dual_exit():
    wi = om.dec2026_dual_exit(**{**BASE, "state": "WI", "county": "Milwaukee"})
    assert (wi["buyer_max"], wi["target_contract"], wi["viable"]) == (75000, 71250, True)
    assert (wi["drag"]["seller_tax"], wi["drag"]["buyer_fixed"], wi["double_close_net"]) == (213.9, 30.0, 3495.0)    # 3,750 - 30 - 225
    summit = om.dec2026_dual_exit(**{**BASE, "county": "Summit"})
    assert (summit["drag"]["seller_tax"], summit["double_close_net"]) == (285.2, 3415.5)                     # 3,750 - 34 - 300.50


# -- Tennessee and Alabama deed costs (2026-12-04) --------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, county, seller_tax, buyer_tax, buyer_fixed, total, payer, whats", [
    # Tennessee: the grantee pays 37 cents per 100 (T.C.A. 67-4-409(a)(1)(F)) plus the register's 1.00 receipt; Shelby records 12.00
    ("TN", "Shelby", 0.0, 370.0, 383.0, 383.0, "buyer",
     ["recordation tax (0.37 per 100)", "recordation tax receipt fee", "deed recording (two pages; 5 per extra page)"]),
    ("Tennessee", "47157", 0.0, 370.0, 383.0, 383.0, "buyer",
     ["recordation tax (0.37 per 100)", "recordation tax receipt fee", "deed recording (two pages; 5 per extra page)"]),
    ("TN", "157", 0.0, 370.0, 383.0, 383.0, "buyer",
     ["recordation tax (0.37 per 100)", "recordation tax receipt fee", "deed recording (two pages; 5 per extra page)"]),
    # Alabama: 0.50 per 500 (Code of Ala. 40-22-1(c)), modelled on the seller; Jefferson records a two-page deed for 16.00 + 3.00
    ("AL", "Jefferson", 100.0, 0.0, 19.0, 119.0, "seller", ["deed tax (0.5 per 500)", "deed recording (two pages; 3 per extra page)"]),
    ("Alabama", "01073", 100.0, 0.0, 19.0, 119.0, "seller", ["deed tax (0.5 per 500)", "deed recording (two pages; 3 per extra page)"]),
    ("AL", "Jefferson County, AL", 100.0, 0.0, 19.0, 119.0, "seller",
     ["deed tax (0.5 per 500)", "deed recording (two pages; 3 per extra page)"]),
])
def test_tennessee_and_alabama_deed_costs_on_a_100k_deal(state, county, seller_tax, buyer_tax, buyer_fixed, total, payer, whats):
    d = qp.closing_drag_2026(state, county, 100000)
    assert (d["seller_tax"], d["seller_fixed"], d["buyer_tax"], d["buyer_fixed"], d["total"]) == (seller_tax, 0.0, buyer_tax, buyer_fixed,
                                                                                                    total)
    assert d["tax_payer"] == payer and [i["what"] for i in d["items"]] == whats and all(i["who"] for i in d["items"])
    assert round(sum(i["amount"] for i in d["items"]), 2) == total and d["county"] in ("shelby", "jefferson")
    assert d["complete"] is True and d["double_close_viable"] is True and d["missing"] == []
    assert any("verified 2026-12-04" in s for s in d["sources"])
    assert all(i["who"] == payer for i in d["items"] if "tax" in i["what"])           # the tax and its receipt follow one payer


def test_tennessee_and_alabama_rounding_value_and_payer_notes():
    """Tennessee states no rounding (a partial 100 counts whole here, at most 0.37 high); Alabama charges each 500 or fraction thereof
    and 0.50 on 500 or less. Tennessee's tax is on the greater of the price and the value, and Alabama names no payer: both say so."""
    assert qp.closing_drag_2026("TN", "Shelby", 100050)["buyer_tax"] == 370.37
    assert qp.closing_drag_2026("TN", "Shelby", 100)["buyer_fixed"] == 13.37                        # 0.37 + the 1.00 receipt + 12.00
    assert qp.closing_drag_2026("TN", "Shelby", 101)["buyer_tax"] == 0.74
    assert [qp.closing_drag_2026("AL", "Jefferson", p)["seller_tax"] for p in (1, 499, 500, 500.01, 100001)] == [0.5, 0.5, 0.5, 1.0, 100.5]
    tn_notes = " ".join(qp.closing_drag_2026("TN", "Shelby", 100000)["notes"])
    assert "greater of the consideration and the property's value" in tn_notes and "partial 100 counts whole" in tn_notes
    al_notes = " ".join(qp.closing_drag_2026("AL", "Jefferson", 100000)["notes"])
    assert "names no payer" in al_notes and "conservative" in al_notes
    other = qp.closing_drag_2026("TN", "Sample", 100000)                                            # a county not on file
    assert (other["buyer_fixed"], other["complete"], other["missing"]) == (371.0, False, ["deed recording"])
    assert qp.closing_drag_2026("AL", None, 100000)["missing"] == ["deed recording"]
    # a seller-paid state still reports a zero buyer tax and the seller as payer (the old fields keep their meaning)
    oh = qp.closing_drag_2026("OH", "Hamilton", 100000)
    assert (oh["tax_payer"], oh["buyer_tax"], oh["seller_tax"]) == ("seller", 0.0, 300.0)
    assert qp.closing_drag_2026("NJ", None, 100000)["tax_payer"] == "seller"


def test_tennessee_and_alabama_double_closes():
    """Tennessee: as the grantee on leg A we pay that deed's tax; the end buyer pays leg B's, so leg B costs us nothing. Alabama
    (modelled seller-paid): we pay the deed tax on the larger leg B."""
    tn = qp.double_close_costs("TN", "Shelby", 100000, 110000)
    assert (tn["leg_a"], tn["leg_b"], tn["funding_fee"], tn["total"], tn["viable"], tn["complete"]) == (383.0, 0.0, 0.0, 383.0, True, True)
    assert any("as the buyer we pay that deed's transfer tax" in n for n in tn["notes"])
    assert any("the end buyer pays that deed's transfer tax" in n for n in tn["notes"])
    assert qp.double_close_costs("TN", "Shelby", 100000, 110000, funding="transactional")["total"] == 1883.0
    al = qp.double_close_costs("AL", "Jefferson", 100000, 110000)
    assert (al["leg_a"], al["leg_b"], al["total"], al["viable"]) == (19.0, 110.0, 129.0, True)
    assert qp.double_close_costs("AL", "Jefferson", 100000, 110000, funding="transactional")["total"] == 1629.0
    assert any("both deeds pay the deed tax" in n for n in al["notes"])


def test_a_memphis_and_a_birmingham_house_price_through_the_dual_exit():
    tn = om.dec2026_dual_exit(**{**BASE, "state": "TN", "county": "Shelby"})
    assert (tn["buyer_max"], tn["target_contract"], tn["viable"]) == (75000, 71250, True)
    assert (tn["drag"]["seller_tax"], tn["drag"]["buyer_fixed"], tn["double_close_net"]) == (0.0, 276.81, 3473.19)   # 3,750 - 276.81
    assert any("seller 0.00, buyer 276.81" in n for n in tn["notes"])
    al = om.dec2026_dual_exit(**{**BASE, "state": "AL", "county": "Jefferson"})
    assert (al["drag"]["seller_tax"], al["drag"]["buyer_fixed"], al["double_close_net"]) == (71.5, 19.0, 3656.0)      # 3,750 - 19 - 75


def test_the_listing_screen_floor_is_50k():
    raw = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    assert raw["listing"]["price"] == {"min": 50000, "max": 230000} and raw["listing"]["min_dom"] == 45
    assert all(m["price"]["min"] == 50000 for m in raw["markets"].values())
    assert raw["ranker"]["price_band"]["min"] >= raw["listing"]["price"]["min"]          # the ideal band sits inside the screen
    assert raw["ranker"]["price_band"]["max"] <= raw["listing"]["price"]["max"]
    for key, m in raw["markets"].items():                                                 # every market's own band does too
        assert raw["listing"]["price"]["min"] <= m["price"]["min"] < m["price"]["max"] <= raw["listing"]["price"]["max"], key
        assert m["price"]["max"] == (195000 if m["tier"] == 3 else 230000) and m["min_dom"] == (60 if m["tier"] == 3 else 45), key


def test_the_budgets_fit_the_free_plans_and_the_rentcast_parts_are_off():
    """rentcast_arv_month stays 0, and rentcast_listings_month is 0 while RentCast answers 403: zero sale-listing calls until it is
    reactivated (engine/rentcast_supply.py stops at a sub-cap of 0 before any claim); the hot replies' reserve stays whole."""
    b = qp.pilot_policy()["budgets"]
    assert b["rentcast_arv_month"] == 0 <= b["rentcast_arv_month"] <= b["rentcast_calls_month"] == 45
    assert b["rentcast_listings_month"] == 0
    assert b["hunter_searches_month"] < 50 and b["tavily_searches_month"] < 1000 and b["firecrawl_pages_month"] < 1000
    assert 0 < b["jina_requests_month"] <= 150 and 0 < b["millionverifier_checks_month"] <= 200
    assert b["rentcast_arv_month"] + b["rentcast_listings_month"] + b["rentcast_hot_reply_reserve"] <= b["rentcast_calls_month"]
    assert b["rentcast_hot_reply_reserve"] >= 20                 # two RentCast calls per hot-reply deal, ten deals a month
    q = qp.pilot_policy()["queue"]
    assert (q["target_depth"], q["max_new_per_refill"]) == (150, 40)
    assert q["max_new_per_refill"] <= q["overnight_max_new_per_refill"] <= 150 and q["target_depth"] <= q["target_depth_max"]
    # the capacity-driven target the refill computes from these: max(150, 2 x next-day capacity), never above 1,000
    assert [min(q["target_depth_max"], max(q["target_depth"], q["capacity_multiple"] * cap)) for cap in (40, 300, 310, 800)] == \
        [150, 600, 620, 1000]


# -- the ranker section (2026-12-03) -------------------------------------------------------------------------------------------------
def test_the_ranker_section_is_whole_and_the_close_probability_ranker_uses_every_value():
    """engine/close_probability.ranker_settings() reads `ranker:` key by key, keeping its own value for anything it can't use: the shipped
    section must be one it uses whole (no unknown key, nothing out of its ranges), and it is the ranker's own table (the file is where the
    operator tunes it, so the two never drift apart unnoticed)."""
    cp = pytest.importorskip("engine.close_probability")
    pol = qp.pilot_policy()
    assert cp.ranker_problems(pol) == []
    assert cp.ranker_settings(pol) == cp.DEFAULT_RANKER
    assert set(pol["ranker"]["weights"]) == set(cp.DEFAULT_WEIGHTS)


@pytest.mark.parametrize("section", [
    {"price_band": {"min": 50000, "max": 195000}, "dom_strong": 60, "weights": {"price_ideal": 20}},
    {"ideal_price": [50000, 195000], "dom_strong": 60, "weights": {"price_ideal": 20}},          # the ranker's alias, a list pair
    {"price_band": {"low": 50000, "high": 195000}, "dom_strong": 60, "weights": {"blocked": -30}},
    {"price_band": {"min": 50000, "max": 195000}, "dom_strong": 60, "weights": {"price_ideal": 20}, "a_future_knob": 3},
])
def test_the_loader_takes_any_ranker_section_the_ranker_can_read(section):
    """Only the ideal band, dom_strong and the weights are required; a key the ranker adds later is its own to report (ranker_problems),
    never a reason to turn the whole policy off."""
    assert qp._ranker_problems(section) == []


# -- which market and tier a house is in (2026-12-03) --------------------------------------------------------------------------------
@pytest.mark.parametrize("kwargs, key, tier, how", [
    ({"zip_code": "45205"}, "cincinnati", 1, "zip"),
    ({"zip_code": 43205}, "columbus", 1, "zip"),
    ({"zip_code": "46201-1234", "state": "Indiana"}, "indianapolis", 1, "zip"),
    ({"zip_code": "44102", "city": "Cleveland", "state": "oh"}, "cleveland", 2, "zip"),
    ({"zip_code": "44301", "city": "Akron"}, "akron", 2, "zip"),
    ({"zip_code": "45402"}, "dayton", 2, "zip"),
    ({"zip_code": "53206", "state": "WI"}, "milwaukee", 2, "zip"),
    ({"zip_code": "48205", "state": "MI"}, "detroit", 2, "zip"),
    ({"zip_code": "45212", "market": "Cincinnati"}, "cincinnati", 1, "market"),           # the pack's market, a ZIP off the list
    ({"market": "Detroit", "state": "MI"}, "detroit", 2, "market"),
    ({"zip_code": "45205", "market": "Detroit"}, "cincinnati", 1, "zip"),                 # the ZIP wins over a market label
    ({"zip_code": "38106", "city": "Memphis"}, "memphis", 3, "zip"),                       # tier 3: the spillover markets
    ({"zip_code": "38141-0001", "state": "Tennessee"}, "memphis", 3, "zip"),
    ({"zip_code": "35204", "state": "AL"}, "birmingham", 3, "zip"),
    ({"market": "Birmingham", "state": "Alabama"}, "birmingham", 3, "market"),
])
def test_pilot_market_for_places_a_house(kwargs, key, tier, how):
    got = qp.pilot_market_for(**kwargs)
    assert (got["key"], got["tier"], got["matched_by"], got["excluded"]) == (key, tier, how, None)
    assert (got["state"], got["county"], got["fips"]) == MARKETS[key][1:4]


@pytest.mark.parametrize("kwargs", [
    {"zip_code": "44112"},                                        # East Cleveland: a point-of-sale ZIP, never in a market
    {"zip_code": "48375"},                                        # a Metro Detroit suburb (Novi), in no market
    {"zip_code": "45205", "state": "IN"},                         # the ZIP's market is in another state
    {"zip_code": "45205", "state": "ZZ"},                         # a state that is not one: nothing matches
    {"market": "Cincinnati", "state": "MI"},
    {"zip_code": "4520"}, {"zip_code": None}, {"zip_code": ""}, {"market": "Lima"}, {},
    {"zip_code": "35210"},                                        # a sniper Birmingham target that lies mostly in Irondale
    {"zip_code": "38106", "state": "AL"},                         # a Memphis ZIP named in another state
    {"market": "Memphis", "state": "AL"},
    {"market": "Pittsburgh"}, {"market": "Kansas City"}, {"market": "St. Louis"},     # asked for, never added (PA / MO are blocked)
])
def test_pilot_market_for_never_guesses(kwargs):
    got = qp.pilot_market_for(**kwargs)
    assert got["key"] is None and got["tier"] is None and got["matched_by"] is None


def test_pilot_market_for_places_nothing_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert qp.pilot_market_for(zip_code="45205")["key"] is None
    assert qp.pilot_market_for(zip_code="45205", policy={"markets": {"cincinnati": {"tier": 1, "state": "OH",
                                                                                    "zips": ["45205"]}}})["tier"] == 1


@pytest.mark.parametrize("state", ["PA", "MO", "NJ", "IL", "OK", "SC", "pa"])
def test_pilot_market_for_never_places_a_house_in_a_never_sourced_state(state):
    """Only a hand-made policy dict can hold such a market (the loader refuses one): the house is still not placed, and says why."""
    hand_made = {"markets": {"elsewhere": {"tier": 3, "state": state, "zips": ["15206"]}}}
    for kwargs in ({"zip_code": "15206"}, {"market": "Elsewhere"}):
        got = qp.pilot_market_for(**kwargs, policy=hand_made)
        assert got["key"] is None and got["tier"] is None and "never sourced" in got["excluded"], (state, kwargs)
    assert qp.pilot_market_for(zip_code="15206", policy={"markets": {"elsewhere": {"tier": 3, "state": "TN",
                                                                                   "zips": ["15206"]}}})["tier"] == 3


# -- the refill's split between the tiers (2026-12-03) --------------------------------------------------------------------------------
def test_tier_1_markets_get_the_first_and_larger_share_of_each_refill():
    keys = list(qp.pilot_policy()["markets"])
    quota = qp.pilot_refill_quota(40, keys)
    assert [quota[k] for k in ("cincinnati", "columbus", "indianapolis")] == [8, 8, 8]          # 24 of 40 over three markets
    assert [quota[k] for k in ("cleveland", "akron", "dayton", "milwaukee", "detroit")] == [4] * 5   # 16 over five, rounded up
    assert [quota[k] for k in ("memphis", "birmingham")] == [0, 0]                              # tier 3: nothing in a first pass
    assert list(quota) == keys
    assert qp.pilot_refill_quota(40, ["cincinnati", "columbus", "indianapolis"]) == dict.fromkeys(("cincinnati", "columbus",
                                                                                                   "indianapolis"), 14)
    assert qp.pilot_refill_quota(10, ["detroit", "milwaukee"]) == {"detroit": 5, "milwaukee": 5}   # one tier in play: even
    assert qp.pilot_refill_quota(1, ["cleveland", "cincinnati"]) == {"cleveland": 0, "cincinnati": 1}
    assert qp.pilot_refill_quota(5, ["cincinnati", "lima"]) == {"cincinnati": 3, "lima": 2}   # an unlisted market is tier 2


def test_the_refill_split_edge_cases(tmp_path, monkeypatch):
    assert qp.pilot_refill_quota(0, ["cincinnati", "detroit"]) == {"cincinnati": 0, "detroit": 0}
    assert qp.pilot_refill_quota(-5, ["cincinnati"]) == {"cincinnati": 0} and qp.pilot_refill_quota(10, []) == {}
    assert qp.pilot_refill_quota(10, ["cincinnati", "cincinnati", ""]) == {"cincinnati": 10}
    for bad in (True, 2.5, "10", None):
        with pytest.raises(ValueError):
            qp.pilot_refill_quota(bad, ["cincinnati"])
    all_first = qp.pilot_policy()
    all_first["queue"]["tier1_share"] = 1.0
    assert qp.pilot_refill_quota(10, ["cincinnati", "detroit"], policy=all_first) == {"cincinnati": 10, "detroit": 0}
    policy_off(tmp_path, monkeypatch)
    assert qp.pilot_refill_quota(15, ["cincinnati", "columbus", "indianapolis", "detroit"]) == \
        dict.fromkeys(("cincinnati", "columbus", "indianapolis", "detroit"), 4)                  # no policy: the old even split
    assert qp.pilot_refill_quota(10, ["memphis", "cincinnati"]) == {"memphis": 5, "cincinnati": 5}   # no policy: no tier is known
    assert qp.pilot_refill_quota(10, ["memphis"], spillover=True) == {"memphis": 0}            # ... so nothing is spillover


def test_the_tier_3_markets_take_only_the_room_tiers_1_and_2_leave():
    """Tier 3 (Memphis, Birmingham) is spillover: 0 in every first pass, whatever else is in play (alone too), and in the spillover pass
    (the room tiers 1-2 left) the room is split evenly among the tier 3 markets while every other market gets 0."""
    assert qp.pilot_refill_quota(10, ["cincinnati", "memphis"]) == {"cincinnati": 10, "memphis": 0}   # tier 1 alone of tiers 1-2
    assert qp.pilot_refill_quota(10, ["detroit", "birmingham"]) == {"detroit": 10, "birmingham": 0}
    assert qp.pilot_refill_quota(9, ["memphis", "birmingham"]) == {"memphis": 0, "birmingham": 0}     # only spillover in play
    assert qp.pilot_refill_quota(5, ["memphis", "lima"]) == {"memphis": 0, "lima": 5}             # an unlisted market is tier 2
    assert qp.pilot_refill_quota(10, ["cincinnati", "detroit", "memphis"]) == {"cincinnati": 6, "detroit": 4, "memphis": 0}
    keys = list(qp.pilot_policy()["markets"])
    spill = qp.pilot_refill_quota(15, keys, spillover=True)
    assert list(spill) == keys and {k: v for k, v in spill.items() if v} == {k: 1 for k, m in qp.pilot_policy()["markets"].items()
                                                                                if m["tier"] == 3}   # 15 over 19, rounded up
    assert qp.pilot_refill_quota(7, ["birmingham", "cleveland"], spillover=True) == {"birmingham": 7, "cleveland": 0}
    assert qp.pilot_refill_quota(7, ["cincinnati", "lima"], spillover=True) == {"cincinnati": 0, "lima": 0}   # no tier 3 in play
    assert qp.pilot_refill_quota(0, ["memphis"], spillover=True) == {"memphis": 0}
    with pytest.raises(ValueError):
        qp.pilot_refill_quota(2.5, ["memphis"], spillover=True)
    hand_made = {"markets": {"a": {"tier": 1}, "b": {"tier": 3}, "c": {"tier": 4}}, "queue": {"tier1_share": 0.6}}
    assert qp.pilot_refill_quota(10, ["a", "b", "c"], policy=hand_made) == {"a": 6, "b": 0, "c": 4}     # tier 4 is no tier: tier 2


# -- earnest money -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("price, emd", [(499.99, 250), (89000, 250), (149999, 250), (150000, 250), (230000, 250)])
def test_earnest_money_is_250_on_every_deal(price, emd):                       # operator 2026-12-10 (was 500 / 1,000)
    assert om.pilot_emd(price) == emd


@pytest.mark.parametrize("price", [0, -1000, None, "a price", True, float("nan")])
def test_earnest_money_needs_a_positive_price(price):
    with pytest.raises(ValueError):
        om.pilot_emd(price)


def test_earnest_money_keeps_the_policy_numbers_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert (om.pilot_emd(149999), om.pilot_emd(150000)) == (250, 250)


# -- 2026 deed costs on one deed ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, county, seller_tax, seller_fixed, buyer_fixed, total, dc_viable, complete", [
    ("OH", "Hamilton", 300.0, 0.5, 34.0, 334.5, True, True),
    ("OH", "Franklin", 300.0, 0.5, 34.0, 334.5, True, True),
    ("OH", "Cuyahoga", 400.0, 0.5, 39.0, 439.5, True, True),
    ("IN", "Marion", 0.0, 0.0, 65.0, 65.0, True, True),
    ("MI", "Wayne", 860.0, 0.0, 30.0, 890.0, True, True),
    ("TX", None, 0.0, 780.0, 0.0, 780.0, True, False),
    ("NJ", "Essex", 400.0, 0.0, 0.0, 400.0, False, False),
])
def test_deed_costs_on_a_100k_deal(state, county, seller_tax, seller_fixed, buyer_fixed, total, dc_viable, complete):
    d = qp.closing_drag_2026(state, county, 100000)
    assert (d["seller_tax"], d["seller_fixed"], d["buyer_fixed"], d["total"]) == (seller_tax, seller_fixed, buyer_fixed, total)
    assert d["double_close_viable"] is dc_viable and d["complete"] is complete and d["state"] == state
    assert d["sources"] and round(sum(i["amount"] for i in d["items"]), 2) == total
    if state != "NJ":
        assert any("verified 2026-12-02" in s for s in d["sources"])
    if not complete:
        assert d["missing"] == ["deed recording"] and any("not on file" in n for n in d["notes"])


@pytest.mark.parametrize("county", ["Hamilton", "hamilton county", "Hamilton County, OH", "39061", 39061, "061"])
def test_a_county_is_found_by_name_or_fips(county):
    d = qp.closing_drag_2026("ohio", county, 100000)
    assert d["county"] == "hamilton" and d["total"] == 334.5 and d["state"] == "OH"


def test_an_unlisted_county_uses_the_state_figures_and_says_so():
    other_oh = qp.closing_drag_2026("OH", "Sample", 100000)
    assert (other_oh["seller_tax"], other_oh["buyer_fixed"]) == (400.0, 34.0)    # the R.C. 322.02 maximum: 1 + 3 per 1,000
    assert any("statutory maximum county rate" in n for n in other_oh["notes"])
    assert qp.closing_drag_2026("OH", None, 100000)["seller_tax"] == 400.0
    other_in = qp.closing_drag_2026("IN", "Sample", 100000)
    assert other_in["buyer_fixed"] == 20.0 and other_in["complete"] is False
    assert other_in["missing"] == ["deed recording", "the per-parcel endorsement fee"]
    assert qp.closing_drag_2026("IN", "18097", 100000)["buyer_fixed"] == 65.0


def test_partial_units_minimums_parcels_and_the_texas_premium():
    assert qp.closing_drag_2026("OH", "Hamilton", 100001)["seller_tax"] == 303.0      # a partial 1,000 counts whole
    assert qp.closing_drag_2026("OH", "Franklin", 500)["seller_tax"] == 3.0           # the county minimum
    assert qp.closing_drag_2026("OH", "Cuyahoga", 500)["seller_tax"] == 4.0
    assert qp.closing_drag_2026("MI", None, 100250)["seller_tax"] == 864.3            # 201 units of 500 x 4.30
    assert qp.closing_drag_2026("OH", "Hamilton", 100000, parcels=2)["seller_fixed"] == 1.0
    assert qp.closing_drag_2026("IN", "Marion", 100000, parcels=2)["buyer_fixed"] == 75.0
    assert qp.closing_drag_2026("TX", None, 150000)["seller_fixed"] == 1027.0         # 780 + 0.494% of 50,000
    low = qp.closing_drag_2026("TX", None, 60000)
    assert low["seller_fixed"] == 780.0 and any("upper estimate" in n for n in low["notes"])


@pytest.mark.parametrize("state", ["GA", "KY", "Georgia", "PA", "ZZ", "", None])
def test_a_state_without_figures_gets_none_never_a_guess(state):
    d = qp.closing_drag_2026(state, "Sample", 100000)
    assert d["seller_tax"] is None and d["total"] is None and d["double_close_viable"] is False
    assert any("no 2026 deed costs on file" in n for n in d["notes"])


@pytest.mark.parametrize("price, parcels", [(0, 1), (-5, 1), (None, 1), ("100000", 1), (100000, 0), (100000, True),
                                            (100000, 1.5)])
def test_deed_costs_refuse_a_bad_price_or_parcel_count(price, parcels):
    with pytest.raises(ValueError):
        qp.closing_drag_2026("OH", "Hamilton", price, parcels=parcels)


def test_deed_costs_come_only_from_an_active_policy(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    d = qp.closing_drag_2026("OH", "Hamilton", 100000)
    assert d["total"] is None and "no active pilot policy" in d["notes"][0]


# -- the double close ----------------------------------------------------------------------------------------------------------------
def test_closed_title_funding_costs_nothing_and_transactional_costs_one_and_a_half_percent_of_leg_a():
    dc = qp.double_close_costs("OH", "Hamilton", 100000, 110000)
    assert (dc["leg_a"], dc["leg_b"], dc["funding_fee"], dc["total"]) == (34.0, 330.5, 0.0, 364.5)
    assert dc["funding"] == "closed_title" and dc["viable"] is True and dc["complete"] is True
    assert any("not independently verified" in n for n in dc["notes"])
    assert any("319.54(G)(3)(l)" in n for n in dc["notes"])                     # the prompt-resale exemption is not relied on
    tx = qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="transactional")
    assert (tx["funding_fee"], tx["total"]) == (1500.0, 1864.5)
    assert qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="Closed Title")["total"] == 364.5


def test_double_close_by_state():
    marion = qp.double_close_costs("IN", "Marion", 100000, 110000)
    assert (marion["leg_a"], marion["leg_b"], marion["total"]) == (65.0, 0.0, 65.0)
    nj = qp.double_close_costs("NJ", None, 100000, 110000)
    assert nj["viable"] is False and nj["leg_b"] == 440.0 and any("not viable" in n for n in nj["notes"])
    ga = qp.double_close_costs("GA", None, 100000, 110000)
    assert ga["total"] is None and ga["funding_fee"] == 0.0 and ga["viable"] is False
    tn = qp.double_close_costs("TN", None, 100000, 110000)                    # Tennessee is on file now; a county not listed lacks recording
    assert (tn["leg_a"], tn["leg_b"], tn["total"], tn["viable"], tn["complete"]) == (371.0, 0.0, 371.0, True, False)
    assert any("the total is a floor" in n for n in tn["notes"])
    with pytest.raises(ValueError):
        qp.double_close_costs("OH", "Hamilton", 100000, 110000, funding="wire")
    with pytest.raises(ValueError):
        qp.double_close_costs("OH", "Hamilton", 0, 110000)


# -- the market-velocity haircut ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("dom_yoy, cut_pts, haircut", [
    (0.30, 10, 0.03), (0.10, 5, 0.0), (0.60, None, 0.04), (None, 20, 0.02), (2.0, 50, 0.05), (None, None, 0.0),
    (-0.2, -3, 0.0),
])
def test_the_velocity_haircut_rule(dom_yoy, cut_pts, haircut):
    assert qp.pilot_velocity_haircut(dom_yoy, cut_pts) == pytest.approx(haircut)


# -- the dual-exit price ----------------------------------------------------------------------------------------------------------------
def test_the_flip_exit_wins_on_a_cheap_rent_house():
    r = om.dec2026_dual_exit(**BASE)
    assert set(om.DUAL_EXIT_KEYS) <= set(r)
    assert (r["flip_buyer_max"], r["rental_buyer_max"], r["buyer_max"], r["exit"]) == (75000, 37000, 75000, "flip")
    assert (r["fee_floor"], r["fee_target"], r["max_contract"], r["target_contract"]) == (1000, 3750, 74000, 71250)
    assert (r["emd"], r["reach"], r["viable"], r["policy"]) == (250, 0.74, True, NAME)
    assert r["drag"]["total"] == 250.5 and r["assignment_net"] == 3750 and r["double_close_net"] == 3490.5
    assert r["rental_detail"]["noi"] == pytest.approx(6376.8) and r["rental_detail"]["binding"] == "cap"
    text = " | ".join(r["notes"])
    for needle in ("flood status unknown", "70% x ARV 150,000", "rental exit", "the listing's annual taxes",
                   "exit: flip", "fee: floor 1,000", "reach:", "earnest money 250", "deed costs on the 71,250 contract",
                   "double close nets 3,490.50"):
        assert needle in text, needle


def test_velocity_and_flood_haircuts_lower_the_flip_max():
    assert om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.04})["flip_buyer_max"] == 70000
    flooded = om.dec2026_dual_exit(**{**BASE, "flood": {"status": "flagged", "zone": "AE", "sfha": True, "source": "test"}})
    assert flooded["flip_buyer_max"] == 69000 and flooded["rental_buyer_max"] == 21000
    assert flooded["rental_detail"]["flood_insurance"] == 1500.0
    assert any("zone AE" in n for n in flooded["notes"])
    both = om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.04, "flood": {"status": "flagged"}})
    assert both["flip_buyer_max"] == 65000 and both["flip_arv"] == 136500.0
    clear = om.dec2026_dual_exit(**{**BASE, "flood": {"status": "clear"}})
    assert clear["flip_buyer_max"] == 75000
    held = om.dec2026_dual_exit(**{**BASE, "velocity_haircut_pct": 0.20})
    assert held["flip_buyer_max"] == 69000 and any("held to 5.0%" in n for n in held["notes"])


def test_hud_rents_give_a_rental_max_and_the_larger_exit_wins():
    r = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="IN", county="Marion", beds=3,
                             fmr_rents={"rents": {"2": 1500, "3": 1900}}, annual_taxes=1500)
    assert (r["flip_buyer_max"], r["rental_buyer_max"], r["buyer_max"], r["exit"]) == (50000, 55000, 55000, "rental")
    assert r["rental_detail"]["binding"] == "arv"                         # 78% of ARV caps the cap-rate value
    assert (r["fee_target"], r["max_contract"], r["target_contract"], r["reach"]) == (3500, 54000, 51500, 0.7714)
    assert r["viable"] is True and r["emd"] == 250
    assert r["drag"]["total"] == 65.0 and r["double_close_net"] == 3435.0


def test_fee_target_band_and_the_large_earnest_money():
    big = om.dec2026_dual_exit(arv=400000, rehab=50000, ask=300000, state="OH", county="Franklin")
    assert (big["buyer_max"], big["fee_target"], big["target_contract"], big["emd"]) == (230000, 8000, 222000, 250)
    assert big["rental_buyer_max"] is None and big["exit"] == "flip" and big["viable"] is True
    small = om.dec2026_dual_exit(arv=80000, rehab=10000, ask=60000, state="OH", county="Franklin")
    assert (small["buyer_max"], small["fee_target"], small["max_contract"], small["reach"]) == (46000, 3500, 45000, 0.75)


def test_reach_under_70_percent_is_not_viable_but_keeps_its_numbers():
    r = om.dec2026_dual_exit(**{**BASE, "ask": 110000})
    assert r["viable"] is False and r["reach"] == pytest.approx(0.6727, abs=1e-4)
    assert r["max_contract"] == 74000 and r["emd"] == 250 and r["double_close_net"] == 3490.5


def test_michigan_tennessee_and_georgia_are_priced_without_state_profiles():
    mi = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="MI", county="Wayne", beds=3, fmr_rents={"3": 1900},
                              annual_taxes=1500)
    assert mi["buyer_max"] == 55000 and mi["viable"] is True
    assert (mi["drag"]["seller_tax"], mi["drag"]["buyer_fixed"], mi["double_close_net"]) == (442.9, 30.0, 2997.0)
    tn = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="TN", beds=3, fmr_rents={"3": 1900},
                              annual_taxes=1500)
    assert tn["buyer_max"] == 55000 and tn["viable"] is True and tn["emd"] == 250
    # no county given: the statewide recordation tax and receipt are on file, the county's recording is not (a floor)
    assert (tn["drag"]["seller_tax"], tn["drag"]["buyer_fixed"], tn["drag"]["complete"], tn["double_close_net"]) == \
        (0.0, 191.55, False, 3308.45)                                                     # 3,500 - (515 x 0.37 + 1.00)
    assert any("some charges not on file" in n for n in tn["notes"])
    ga = om.dec2026_dual_exit(arv=100000, rehab=20000, ask=70000, state="GA", beds=3, fmr_rents={"3": 1900},
                              annual_taxes=1500)
    assert ga["buyer_max"] == 55000 and ga["viable"] is True and ga["emd"] == 250
    assert ga["drag"]["total"] is None and ga["double_close_net"] is None
    assert any("no deed costs on file" in n for n in ga["notes"])


def test_multi_unit_rent_and_reserve_are_per_unit():
    duplex = om.dec2026_dual_exit(**{**BASE, "units": 2, "beds": 6})
    d = duplex["rental_detail"]
    assert (d["bedrooms_per_unit"], d["units"], d["gross_rent"], d["reserve"]) == (3, 2, 36000.0, 6000.0)
    unknown = om.dec2026_dual_exit(**{**BASE, "units": 2, "beds": None})
    assert unknown["rental_detail"]["bedrooms_per_unit"] == 2 and any("2 assumed per unit" in n for n in unknown["notes"])
    house = om.dec2026_dual_exit(**{**BASE, "beds": None, "annual_taxes": None})
    assert house["rental_detail"]["bedrooms_per_unit"] == 3 and house["rental_detail"]["taxes"] == 3750.0
    assert any("2.5% of ARV assumed" in n for n in house["notes"])


def test_transactional_funding_lowers_the_double_close_net():
    r = om.dec2026_dual_exit(**{**BASE, "funding": "transactional"})
    assert r["double_close"]["funding_fee"] == 1068.75 and r["double_close_net"] == 2421.75
    assert r["assignment_net"] == 3750
    with pytest.raises(ValueError):
        om.dec2026_dual_exit(**{**BASE, "funding": "wire"})


@pytest.mark.parametrize("change, note", [({"arv": None}, "no ARV"), ({"arv": 0}, "no ARV"), ({"rehab": None}, "no rehab")])
def test_missing_valuation_inputs_return_no_numbers(change, note):
    r = om.dec2026_dual_exit(**{**BASE, **change})
    assert r["viable"] is False and r["buyer_max"] is None and r["emd"] is None and any(note in n for n in r["notes"])


def test_no_ask_or_no_rents_still_price_what_they_can():
    no_ask = om.dec2026_dual_exit(**{**BASE, "ask": None})
    assert no_ask["buyer_max"] == 75000 and no_ask["reach"] is None and no_ask["viable"] is False
    no_rent = om.dec2026_dual_exit(**{**BASE, "fmr_rents": None})
    assert no_rent["rental_buyer_max"] is None and no_rent["exit"] == "flip" and no_rent["viable"] is True
    underwater = om.dec2026_dual_exit(**{**BASE, "rehab": 120000, "fmr_rents": None})
    assert underwater["buyer_max"] == 0 and underwater["exit"] is None and underwater["viable"] is False
    assert underwater["target_contract"] == 0 and underwater["emd"] is None and underwater["drag"] is None


def test_the_dual_exit_keeps_its_numbers_while_the_policy_is_off(tmp_path, monkeypatch):
    on = om.dec2026_dual_exit(**BASE)
    policy_off(tmp_path, monkeypatch)
    off = om.dec2026_dual_exit(**BASE)
    for key in ("flip_buyer_max", "rental_buyer_max", "buyer_max", "fee_target", "target_contract", "emd", "viable"):
        assert off[key] == on[key], key
    assert off["policy"] == "built-in" and off["drag"]["total"] is None and off["double_close_net"] is None
    assert "no active pilot policy" in off["notes"][0]


# -- the seller screen -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["bank", "land_bank", "Land Bank", "institutional", "ibuyer", "government", "receiver"])
def test_institutional_owner_kinds_block(kind):
    assert "not a pilot seller" in om.pilot_block_reason(owner_kind=kind, owner_name="Sample Holdings LLC")


@pytest.mark.parametrize("name, label", [
    ("First Example Bank", "bank or mortgage lender"),
    ("Sample National Association, as Trustee", "bank or mortgage lender"),
    ("Example County Land Reutilization Corporation", "land bank"),
    ("City of Example", "government body"),
    ("Secretary of Housing and Urban Development", "government body"),
    ("Sample Receiver for Example Holdings", "court receiver"),
    ("Invitation Homes Example LP", "institutional rental operator"),
    ("Opendoor Property Example LLC", "iBuyer"),
])
def test_institutional_owner_names_block_without_repeating_the_name(name, label):
    why = om.pilot_block_reason(owner_kind="entity", owner_name=name)
    assert label in why and "Example" not in why and "Sample" not in why


@pytest.mark.parametrize("kind, name", [
    ("entity", "Sample Holdings LLC"), ("individual", "Test Buyer"), ("entity", "Example Bank Street Holdings LLC"),
    ("entity", "Banks Family Rentals LLC"), ("unknown", None), (None, None),
])
def test_an_ordinary_llc_or_a_person_is_not_blocked(kind, name):
    assert om.pilot_block_reason(owner_kind=kind, owner_name=name) is None


@pytest.mark.parametrize("text, label", [
    ("Bank-owned property, sold as-is.", "REO"),
    ("REO. Cash or conventional.", "REO"),
    ("Online auction, bidding ends Friday.", "auction"),
    ("Sold by a court-appointed receiver.", "receivership"),
    ("Land bank property; rehabilitation agreement required.", "land bank"),
    ("Potential short sale.", "short sale"),
    ("Subject to lender approval.", "short sale"),
])
def test_listing_text_blocks(text, label):
    assert label in om.pilot_block_reason(listing_text=text)


@pytest.mark.parametrize("text", [
    "This is not a short sale or REO. Estate sale, needs work.",
    "Short Sale: No. Special Listing Conditions: Standard.",
    "Not an auction. Not bank owned. Tenant occupied duplex.",
    "non-REO, never been bank-owned, not in receivership",
    "Motivated seller, sold as-is, investor special.",
])
def test_negated_or_ordinary_listing_text_does_not_block(text):
    assert om.pilot_block_reason(listing_text=text) is None


def test_flags_block_only_when_on():
    assert "is_foreclosure" in om.pilot_block_reason(flags={"is_foreclosure": True})
    assert "auction" in om.pilot_block_reason(flags=["auction"])
    assert om.pilot_block_reason(flags={"reo": "N", "is_short_sale": False, "auction": 0}) is None
    assert om.pilot_block_reason(flags={"foreclosure_flag": "Y", "delinquent": True}) is None    # a person's distress, not an institution


def test_the_blocked_parcel_list(tmp_path, monkeypatch):
    listed = tmp_path / "blocked_parcels.json"
    listed.write_text(json.dumps({"parcels": ["999-000001", {"parcel_id": "Sample 9"}]}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(listed))
    assert "blocked-parcel list" in om.pilot_block_reason(parcel_id="999000001")
    assert "blocked-parcel list" in om.pilot_block_reason(parcel_id="sample-9")
    assert om.pilot_block_reason(parcel_id="999-000002") is None
    as_list = tmp_path / "as_list.json"
    as_list.write_text(json.dumps(["123-45"]), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(as_list))
    assert om.pilot_block_reason(parcel_id="12345") is not None
    as_map = tmp_path / "as_map.json"
    as_map.write_text(json.dumps({"777-1": "dead deal"}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(as_map))
    assert om.pilot_block_reason(parcel_id="7771") is not None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(broken))
    assert "unreadable" in om.pilot_block_reason(parcel_id="any-parcel")      # fail closed while the list can't be read
    assert om.pilot_block_reason(owner_kind="entity") is None                    # no parcel id: the list is not consulted
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "absent.json"))
    assert om.pilot_block_reason(parcel_id="999000001") is None


def test_the_blocked_parcel_list_problem_is_reported_for_callers_that_record_final_blocks(tmp_path, monkeypatch):
    """pilot_blocked_parcels_problem() says when every parcel would be blocked only because the list can't be read (the importer then
    retries instead of quarantining)."""
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(tmp_path / "absent.json"))
    assert om.pilot_blocked_parcels_problem() is None                              # no list: nothing blocked, nothing wrong
    listed = tmp_path / "blocked_parcels.json"
    listed.write_text(json.dumps({"parcels": ["999-000001"]}), encoding="utf-8")
    monkeypatch.setenv(om.BLOCKED_PARCELS_ENV, str(listed))
    assert om.pilot_blocked_parcels_problem() is None
    listed.write_text('{"parcels": ["999-0000', encoding="utf-8")                  # cut off mid-edit
    assert "unreadable" in om.pilot_blocked_parcels_problem()
    assert "unreadable" in om.pilot_block_reason(parcel_id="999000001")


def test_the_built_in_minimum_screens_while_the_policy_is_off(tmp_path, monkeypatch):
    policy_off(tmp_path, monkeypatch)
    assert om.pilot_block_reason(owner_kind="bank") is not None
    assert om.pilot_block_reason(listing_text="Bank-owned, as-is.") is not None
    assert om.pilot_block_reason(flags={"is_short_sale": "yes"}) is not None
    assert om.pilot_block_reason(owner_name="Sample Land Bank Authority") is not None
    assert om.pilot_block_reason(owner_kind="entity", owner_name="Sample Holdings LLC") is None


def test_every_shipped_pattern_compiles_and_the_screen_reads_the_file():
    pol = qp.pilot_policy()
    rules = om._block_rules(pol)
    for section, compiled in (("owner_patterns", dict(rules["owner"])), ("listing_patterns", dict(rules["listing"]))):
        for cat, pats in pol["blocks"][section].items():
            assert len(compiled[cat]) >= len(pats), (section, cat)            # every pattern compiled, the built-ins kept
    assert len(dict(rules["owner"])["institutional_sfr"]) > len(om._BUILTIN_OWNER_PATTERNS["institutional_sfr"])
    assert om.pilot_block_reason(owner_name="Sample SFR Borrower LLC") is not None       # a file-only pattern
    assert om.pilot_block_reason(listing_text="Listed on Hubzu.") is not None


# -- the public-repo guard ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("rel", ["config/pilot_policy.yaml", "config/state_profiles.yaml", "engine/quant_pricing.py",
                                 "engine/offer_math.py", "tests/test_pilot_policy_dec2026.py"])
def test_the_new_files_carry_no_live_deal_and_no_negotiating_figure(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert not live_streets_in(text) and not live_names_in(text) and not live_figures_in(text)
    if not rel.startswith("tests/"):
        bad = [n for n, line in enumerate(text.splitlines(), 1) if ladder_line(line) or OFFER_WORDS.search(line)]
        assert not bad, f"{rel}: lines {bad}"
