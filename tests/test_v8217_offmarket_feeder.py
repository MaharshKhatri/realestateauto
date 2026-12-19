"""v8.2.17: the off-market distress feeder never reads past a robots refusal, never spends its deadline re-running an engine, and never
invents a buyer max, days on market or a 'viable' verdict for a parcel that has no listing. Invented names and streets only."""
from __future__ import annotations

import csv
import importlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

NOW = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)


@pytest.fixture()
def fls(monkeypatch):
    from engine import free_lead_sourcing as mod
    monkeypatch.setattr(mod, "OFFMARKET_V8217", True)
    return mod


def _no_engine(monkeypatch):
    calls: list[str] = []

    def boom(name, *a, **k):
        if name.endswith("_engine"):
            calls.append(name)
            raise AssertionError(f"engine {name} must not run")
        return importlib.__import__(name)
    monkeypatch.setattr(importlib, "import_module", boom)
    return calls


def test_cleveland_without_bulk_never_uses_lenient_robots(fls, monkeypatch, tmp_path):
    monkeypatch.setattr(fls, "ROOT", tmp_path)
    calls = _no_engine(monkeypatch)
    path, err = fls._ensure_distress_csv("cleveland", tmp_path / "data" / "cleveland", NOW, run_engines=True)
    assert err == "cleveland:no_bulk_strict" and path is None and calls == []


def test_a_target_file_under_14_days_is_read_without_rerunning_the_engine(fls, monkeypatch, tmp_path):
    folder = tmp_path / "detroit"
    folder.mkdir()
    f = folder / "targets_20261216.csv"
    f.write_text("address,zip\n")
    three_days = NOW.timestamp() - 3 * 86400
    os.utime(f, (three_days, three_days))
    calls = _no_engine(monkeypatch)
    path, err = fls._ensure_distress_csv("detroit", folder, NOW, run_engines=True)
    assert path == f and err == "" and calls == []


def test_off_market_items_carry_no_invented_numbers_and_are_held(fls, monkeypatch, tmp_path):
    from engine import contact_enrichment as ce
    det_csv = tmp_path / "det.csv"
    with det_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["address", "zip", "owner_kind", "owner_name", "track", "market_value", "floor_area", "year_built", "parcel_id", "reasons"])
        w.writerow(["4100 Example St", "48215", "LLC", "Sample Fixers LLC", "REHAB", "52000", "1100", "1942", "21099999", "tax_delinquent"])
    monkeypatch.setattr(fls, "_context", lambda _live=True: SimpleNamespace(street_seen=lambda _c: False))
    monkeypatch.setattr(fls, "_seen_sets", lambda _c: {"streets": set(), "emails": set(), "mailed": set(), "phones_stop": set(),
                                                         "bounced": set(), "dnc": set()})
    monkeypatch.setattr(fls, "_hold_lists", lambda: {"deal_hold": [], "deal_skip": [], "partner_hold": [], "partner_skip": []})
    monkeypatch.setattr(fls, "buyer_density", lambda refresh=False: {"48215": 3})
    monkeypatch.setattr(ce, "find_company_contact", lambda *a, **k: {"email": "deals@samplefixers.example", "source": "test"})
    monkeypatch.setattr(fls, "verify_email", lambda _e: fls.SAFE)
    monkeypatch.setattr(fls, "gated_refusal", lambda *a, **k: None)
    monkeypatch.setattr(fls, "eligible_refusal", lambda _w: True)
    seen: list[tuple[dict, bool]] = []
    monkeypatch.setattr(fls, "append_items", lambda items, queue="deals", hold=False: (seen.extend((i, hold) for i in items) or {"added": len(items)}))
    rep = fls.ingest_open_data_distress_supply(NOW, max_new=3, run_engines=False,
                                               csv_overrides={"detroit": det_csv, "cleveland": tmp_path / "x.csv", "indy": tmp_path / "y.csv"})
    assert rep["ingested"] == 1
    item, held = seen[0]
    assert held is True
    assert "cash_buyer_max" not in item and "dom" not in item
    uw = item.get("underwriting") or {}
    assert "buyer_max" not in uw and "viable" not in uw and uw.get("estimate_only") is True
    assert item.get("ask_estimated") is True and str(item.get("needs_review", "")).startswith("open_data_estimate")
