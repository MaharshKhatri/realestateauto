"""Offline tests, no production state, SMTP or IMAP."""
import importlib.util
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class ReplyClock(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, 17, tzinfo=timezone.utc)
        self.an = Mock()
        self.na = self.an._na.return_value
        self.na.file_lock.return_value = nullcontext()
        self.na.reply_window_open.return_value = True
        self.an.control.return_value = dict(enabled=True, mode="live")
        self.an.load_state.return_value = {"pending": {"k": {"send_after": self.now.isoformat()}}}
        self.an.load_approvals.return_value = {"items": []}
        engine = SimpleNamespace(auto_negotiator=self.an, desk_state=Mock(), desk_alerts=Mock())
        patcher = patch.dict(sys.modules, {"engine": engine})
        patcher.start()
        self.addCleanup(patcher.stop)
        path = Path(__file__).resolve().parents[1] / "engine" / "unsent_drafts.py"
        spec = importlib.util.spec_from_file_location("clock", path)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def test_live_due_uses_existing_dispatch(self):
        self.mod.drain_safe_holds(self.now)
        self.an.build_index.assert_called_once_with(self.na.load_state(), self.na.load_queue(), self.na.load_partner_queue())
        self.an._send_due.assert_called_once()
        self.an.save_state.assert_called_once()

    def test_shadow_disabled_and_dry_run(self):
        self.mod.drain_safe_holds(self.now, dry_run=True)
        for mode, enabled in [("live", False), ("shadow_approval", True), ("full_autonomous", True)]:
            self.an.control.return_value = dict(mode=mode, enabled=enabled)
            self.mod.drain_safe_holds(self.now)
        self.an._send_due.assert_not_called()

    def test_future_and_held_stay_put(self):
        self.an.load_approvals.return_value = {"items": [dict(status="pending", scenario="CEO_ASK_MEDIA", body="Hi")]}
        self.mod.drain_safe_holds(self.now - timedelta(seconds=1))
        self.an._send_due.assert_not_called()

    def test_age_from_inbound(self):
        self.an.load_approvals.return_value = {"items": [dict(id=8, status="pending", body="Hi",
            date=self.now.isoformat(), created=(self.now+timedelta(minutes=4)).isoformat())]}
        self.assertFalse(self.mod.waiting(self.now+timedelta(seconds=299)))
        self.assertEqual(self.mod.waiting(self.now+timedelta(minutes=5))[0]["age_min"], 5)
