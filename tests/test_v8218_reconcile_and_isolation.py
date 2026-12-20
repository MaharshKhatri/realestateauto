"""v8.2.18: tests never write the real orchestrator status file; reconciled approval rows are not 'unanswered'."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import unanswered

ROOT = Path(__file__).resolve().parents[1]


def _co():
    if "capacity_orchestrator" in sys.modules:
        return sys.modules["capacity_orchestrator"]
    spec = importlib.util.spec_from_file_location("capacity_orchestrator", ROOT / "scripts" / "capacity_orchestrator.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["capacity_orchestrator"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_orchestrator_status_file_is_never_the_real_one_under_tests():
    real = (ROOT / "state" / "orchestrator_status.json").resolve()
    assert Path(_co().STATUS_PATH).resolve() != real


@pytest.mark.parametrize("status", ["stale", "resolved", "human_required", "operator_review"])
def test_a_reconciled_approval_is_not_unanswered(status):
    inb = SimpleNamespace(message_id="<m1@example.test>")
    item = {"id": 7, "message_id": "<m1@example.test>", "status": status, "reasons": ["x"]}
    assert unanswered.email_reason(inb, {"street": "14 Example St"}, approvals=[item], an_state={}) is None


def test_a_pending_row_with_no_draft_is_still_listed():
    inb = SimpleNamespace(message_id="<m2@example.test>")
    item = {"id": 8, "message_id": "<m2@example.test>", "status": "pending", "reasons": ["gate"]}
    got = unanswered.email_reason(inb, {"street": "14 Example St"}, approvals=[item], an_state={})
    assert got and got[0].startswith("gate refused")
