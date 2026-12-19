"""Offline regression tests for the capacity timer. No provider, credentials or live state."""
import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch


class CapacityOrder(unittest.TestCase):
    def simulate(self, action, depth, broken=False):
        calls = []
        now = datetime(2026, 12, 19, 15, tzinfo=timezone.utc)

        def leaderboard(*args, **kwargs):
            calls.append("sync")
            if broken:
                raise OSError()
            return {}

        fls = NS(refill_partners=lambda *a, **k: calls.append("partners") or {"eligible_after": 100})
        supply = NS(summary=lambda *a: {"days": 3}, alarm=lambda *a: None)
        modules = {
            "national_autopilot": NS(ET=timezone.utc, load_state=dict, utc_iso=lambda t: t.isoformat()),
            "core.config": NS(load_dotenv=lambda: None),
            "engine": NS(sms_transport=NS(mode=lambda: "off"), supply=supply, free_lead_sourcing=fls),
            "enrich_buyers": NS(sync_detroit_leaderboard_buyers=leaderboard),
        }
        path = Path(__file__).resolve().parents[1] / "scripts" / "capacity_orchestrator.py"
        with patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()):
            spec = importlib.util.spec_from_file_location("offline_capacity", path)
            co = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(co)
            co.read_json = lambda *a: {"credits_at": now.isoformat()}
            co.write_status = lambda s: None
            co.shift = lambda t: "DAY"
            co.day_target = co.ceiling = lambda *a: 400
            co.sent_today = lambda *a: 0
            co.next_send_day = lambda t: t
            co.eligible_now = lambda *a: depth
            co.partners_now = lambda *a: 100
            co.decide = lambda *a, **k: dict(action=action, mode="test", shift="DAY",
                                             target=400, remaining_today=400)
            co._research_buyers = lambda *a: calls.append("research")
            co.refill_once = lambda *a: calls.append("refill") or {"eligible_after": 400}
            co.supply_days = lambda *a: 3
            co.blitz_round = lambda *a: calls.append("blitz")
            co.buyer_round = lambda: calls.append("buyers")
            co._since = lambda *a: co.timedelta(0)
            co.tick(now)
        return calls

    def test_empty(self):
        self.assertEqual(self.simulate("refill", 0), ["refill", "research", "sync"])

    def test_normal_and_unreadable(self):
        for depth in (1, None):
            self.assertEqual(self.simulate("refill", depth), ["research", "refill", "sync"])

    def test_blitz_keeps_priority(self):
        self.assertEqual(self.simulate("buyer_blitz", 0), ["blitz", "refill", "sync"])

    def test_leaderboard_cannot_displace_planned_work(self):
        for broken in (True, False):
            self.assertEqual(self.simulate("partners", 400, broken), ["research", "sync", "partners"])
            self.assertEqual(self.simulate("buyers", 400, broken), ["research", "sync", "buyers", "partners"])
