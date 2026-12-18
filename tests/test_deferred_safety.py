"""No live IMAP, state, model, or SMTP."""
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
from engine import auto_negotiator as an, send_lockdown


class BuyerCopy(unittest.TestCase):
    def test_band(self):
        from engine.sms_transport import canonical_price_text
        for band in ("$100K-$125K", "$100,000 – $125,000", "$100k to $125k"):
            self.assertEqual(canonical_price_text(band, {"buyer_price": 102000}), band)

    def test_mixed(self):
        from engine.sms_transport import canonical_price_text
        self.assertEqual(canonical_price_text("Price $110K. ARV $120K-$130K.", {"buyer_price_pin": 99500}),
                         "Price $99,500. ARV $120K-$130K.")

    def test_names(self):
        from engine import human_copy, reply_brain
        self.assertEqual(reply_brain.clean_name("Kind"), "")
        self.assertEqual(human_copy.sanitize_greeting("Hi Memfixerupper, hello"), "Hi there, hello")
        self.assertEqual(human_copy.sanitize_greeting("Hi Kind, thank you"), "Hi there, thank you")
        self.assertEqual(human_copy.sanitize_greeting("Hi Krista, thank you"), "Hi Krista, thank you")


class DeferredSafety(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 14, tzinfo=timezone.utc)
        self.item = dict(id=1, mailbox="pool1", subject="Re: example", message_id="one",
                         body="Hi Ann, thanks.", date=(self.now-timedelta(hours=1)).isoformat(),
                         not_before=self.now.isoformat(), note="mail_hub", capped=False)
        self.item["from"] = "agent@example.test"
        self.io = Mock()
        self.io.fetch.return_value = []

    def run_job(self, hold=True, lock=""):
        state = {"scheduled": [self.item]}
        na = Mock()
        na.parse_iso.side_effect = lambda s: datetime.fromisoformat(s) if s else None
        na.wake_hold.return_value = False
        with patch.object(an, "_na", return_value=na), patch.object(send_lockdown, "email_block", return_value=lock), \
                patch.object(an, "send_reply", return_value=an.ReplyResult(True)) as send:
            an.run_scheduled(self.now, io=self.io, st=state, st_main={}, idx=None, out={})
            self.assertFalse(state["scheduled"])
            if hold:
                send.assert_not_called()
                self.assertEqual(state["scheduled_held"][0]["id"], 1)
            else:
                send.assert_called_once()
                self.assertTrue(send.call_args.kwargs["auto"] and send.call_args.kwargs["capped"])

    def test_primary(self):
        self.item["mailbox"] = "primary"
        self.run_job()

    def test_seller_lock(self):
        self.run_job(lock="signed seller")

    def test_old(self):
        self.item["date"] = (self.now-timedelta(days=7)).isoformat()
        self.run_job()

    def test_estate(self):
        self.item["text"] = "The seller passed away."
        self.run_job()

    def test_body(self):
        self.item["body"] = "Is probate underway?"
        self.run_job()

    def test_signoff(self):
        self.item["body"] = "Hi Kind, thanks."
        self.run_job()

    def test_unavailable(self):
        self.io.fetch.side_effect = TimeoutError
        self.run_job()

    def test_newer_spam(self):
        self.io.fetch.side_effect = [[], [an.Inbound("pool1", "spam", 2, "two", self.item["from"],
                                                     "Ann", "Re: example", self.now, "Sold")]]
        self.run_job()

    def test_clean(self):
        self.run_job(hold=False)
