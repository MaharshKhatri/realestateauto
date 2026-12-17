"""v8.2.5: engine/burn_guard (a one-off burn job's hard wall) and the SMS pack replay's scoring. Invented data only."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from engine import burn_guard as bg

NOW = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)      # 4:00 PM ET


def _setup(tmp_path, monkeypatch, rows, cap="24.76"):
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"events": rows, "open": {}}))
    monkeypatch.setenv("AI_LEDGER_PATH", str(ledger))
    env = tmp_path / ".env"
    env.write_text(f"FOO=1\nAI_DAILY_CAP_USD={cap}\n")
    monkeypatch.setattr(bg, "ENV_FILES", (env,))
    monkeypatch.setenv("AI_DAILY_CAP_USD", "150")               # the process env is never the cap


def test_job_allotment_day_cap_and_stop_time(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [{"day": "2026-12-17", "job": "replay", "cost": 7.0},
                                   {"day": "2026-12-17", "job": "sms_reply", "cost": 10.0},
                                   {"day": "2026-12-16", "job": "replay", "cost": 50.0}])
    assert bg.check("replay", 7.50, 0.25, NOW) == ""
    assert "allotment" in bg.check("replay", 7.50, 0.60, NOW)
    assert "daily cap $24.76" in bg.check("other", 100, 8.0, NOW)
    assert "stop time" in bg.check("replay", 7.50, 0.01, datetime(2026, 12, 17, 23, 25, tzinfo=timezone.utc))


def test_a_live_path_job_counts_growth_since_its_start(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [{"day": "2026-12-17", "job": "sms_reply", "cost": 10.0}])
    base = bg.start(NOW)
    assert bg.check("x", 1.0, 0.5, NOW, baseline=base) == ""
    assert "allotment" in bg.check("x", 1.0, 0.5, NOW, baseline=base - 0.6)


def test_unreadable_cap_or_ledger_fails_closed(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [], cap="")
    assert "unreadable" in bg.check("x", 5, 0.1, NOW)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "missing.json"))
    assert "unreadable" in bg.check("x", 5, 0.1, NOW)


def test_replay_scoring_reads_the_pack_rules():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import replay_sms_pack as rp
    cases = rp.load_cases()
    assert {c["id"] for c in cases} >= {"2026-12-16-braile-60k", "2026-12-16-allenwood-ack"}
    case = next(c for c in cases if c["id"] == "2026-12-16-braile-60k")
    inbound = case["thread"][-1]["text"]
    assert "price_not_in_sentence_1" in rp.score(case, "Fair point, I don't have a confirmed asking price. Is 60k your max?", inbound)
    assert rp.score(case, "I'm at $72,000 as-is. If 60k works for you, want me to take it to the seller today?", inbound) == []
    assert rp.score(case, None, inbound) == ["stuck: no reply"]


def test_the_replay_never_scores_an_unfilled_placeholder_as_missing():
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    rp = importlib.import_module("replay_sms_pack")
    case = {"must_include": ["{locked_buyer_price}", "deal sheet"], "must_not_include": [], "gates": []}
    assert rp.score(case, "Here is the deal sheet.", "details?") == []
