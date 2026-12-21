"""The health snapshot reports unknown, never a comfortable zero."""
import json
from datetime import datetime, timezone

from engine import deal_ledger
from scripts import release_health as rh

NOW = datetime(2026, 12, 21, 15, tzinfo=timezone.utc)


def test_missing_ledger_is_unknown_not_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path / "empty"))
    snap = rh.snapshot(now=NOW, services=(), timers=())
    assert snap["counts"]["deals"] is None
    assert snap["counts"]["marketing_held"] is None
    assert snap["status"] != "ok"
    assert any("ledger missing" in p for p in snap["problems"])


def test_unreadable_ledger_is_unknown_not_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    (tmp_path / "deals_ledger.json").write_text("{not json")
    snap = rh.snapshot(now=NOW, services=(), timers=())
    assert snap["counts"]["deals"] is None
    assert snap["counts"]["marketing_held"] is None
    assert snap["status"] != "ok"


def test_present_ledger_counts_held_deals_and_exits_attention(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    deal_ledger.upsert("9 Example St", "OH", NOW)
    snap = rh.snapshot(now=NOW, services=(), timers=())
    assert snap["counts"]["deals"] == 1
    assert snap["counts"]["marketing_held"] == 1
    assert "no_active_contract" in snap["counts"]["marketing_held_reasons"]
    assert rh.main(["--json"]) in {1, 2}          # a stopped/unknown service is never reported healthy


def test_healthy_empty_state_with_no_services_is_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    (tmp_path / "deals_ledger.json").write_text(json.dumps({"deals": {}}))
    snap = rh.snapshot(now=NOW, services=(), timers=())
    assert snap["counts"] == {"deals": 0, "marketing_held": 0, "marketing_held_reasons": {}, "gate_errors": 0}
    assert snap["status"] == "ok"
