"""config/sniper_targets.yaml (2026-11-29): every target is a real-shaped ZIP in the state it names, none repeats, and the new metros are all there."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config" / "sniper_targets.yaml").read_text())
PREFIX = {"MI": ("48",), "OH": ("43", "44", "45"), "IN": ("46", "47"), "WI": ("53", "54"), "AL": ("35", "36")}


def test_every_target_is_one_five_digit_zip_in_its_own_state_and_none_repeats():
    zips = []
    for t in CFG["targets"]:
        z = t["zips"]
        assert z == [t["location"]] and len(z) == 1 and z[0].isdigit() and len(z[0]) == 5, t
        assert z[0].startswith(PREFIX[t["state"]]), (t["label"], t["state"])
        assert t.get("ask_min", CFG["ask_min"]) < t.get("ask_max", CFG["ask_max"])
        zips.append(z[0])
    assert len(zips) == len(set(zips))


def test_the_new_metros_are_covered_and_the_old_ones_are_still_there():
    metros = Counter(t["label"].split()[0] for t in CFG["targets"])
    for m in ("Detroit", "Cleveland", "Columbus", "Cincinnati", "Dayton", "Akron", "Birmingham", "Indianapolis", "Milwaukee"):
        assert metros[m] >= 4, m
    assert {t["state"] for t in CFG["targets"] if t["label"].startswith("Birmingham")} == {"AL"}
    assert CFG["max_minutes"] >= 60                                                   # ~110 ZIPs are pulled in file order: the later metros must not be starved by the clock


def test_no_florida_or_kansas_target_returns_without_attorney_clearance():
    for t in CFG["targets"]:
        assert t["state"] not in ("FL", "KS") or t.get("attorney_cleared") is True
