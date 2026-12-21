from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from engine import deal_controls as dc, deal_underwriting as uw, deal_priority as dp, inbound_supply, fast_inbound as fi
from engine import send_lockdown, routine_replies, verified_copy

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def sample():
    costs = dict(arv=160000, rehab=20000, buyer_price=80000, contract_price=70000)
    review = dict(**costs, deal_id="test", reviewed_at=NOW.isoformat(), cancel_before=(NOW+timedelta(days=2)).isoformat(),
                  review_expires_at=(NOW+timedelta(hours=72)).isoformat(),
                  executed_contract=True, assignment_allowed=True, marketing_authorized=True, title_verified=True,
                  disclosures_complete=True, notice_contacts_verified=True, condition_documented=True,
                  executed_contract_url="https://example.org/contract", title_evidence_url="https://example.org/title",
                  notice_contacts_evidence="https://example.org/notice", marketing_authority_url="https://example.org/authority",
                  buyer_costs_including_resale=25000, assignment_costs=1000)
    comps = [dict(address=f"{n} Maple St", zip="43211", source_url=f"https://example.org/{n}",
                  sold_price=160000, sale_date="2026-12-01") for n in (1, 2, 3)]
    return dict(id="test", stage="UNDER_CONTRACT", street="9 Maple St", zip="43211",
                underwriting=dict(comps=comps, flip_max=90000, rehab=20000, arv=160000),
                marketing_review=review, **costs)


class Controls(TestCase):
    def test_signed_is_not_enough(self):
        self.assertTrue(uw.is_viable_for_buyer_blast(sample(), now=NOW)[0])
        for update in (dict(marketing_review=None), dict(no_assignment=True), dict(status="refund_pending"),
                       dict(expected_spread=-1), dict(buyer_price=100000), dict(human_only=True),
                       dict(cancellation_sent_at="yesterday"), dict(street="2229 Hamilton Ave")):
            self.assertFalse(uw.is_viable_for_buyer_blast({**sample(), **update}, now=NOW)[0])

    def test_evidence_invalidates_on_change(self):
        for field in ("assignment_allowed","title_verified","condition_documented","notice_contacts_verified",
                      "disclosures_complete","executed_contract","marketing_authorized","buyer_costs_including_resale"):
            d = sample()
            del d["marketing_review"][field]
            self.assertTrue(dc.marketing_hold(d, NOW))
        self.assertTrue(dc.marketing_hold(sample(), NOW+timedelta(days=3)))
        self.assertTrue(dc.marketing_hold(sample(), NOW-timedelta(seconds=1)))

    def test_comps_and_roi(self):
        for change in (dict(sold_price=1),dict(source_url="https://example.org/1"),dict(sale_date="2030-01-01"),
                       dict(address="9 Maple St"),dict(zip="99999")):
            d = sample()
            d["underwriting"]["comps"][1].update(change)
            self.assertTrue(dc.marketing_hold(d, NOW))
        d = sample()
        d["marketing_review"]["buyer_costs_including_resale"] = 60000
        self.assertTrue(dc.marketing_hold(d, NOW))

    def test_html_and_sms(self):
        msg = EmailMessage()
        msg.set_content("<p>2229&nbsp;<b>Hamilton</b></p>",subtype="html")
        self.assertTrue(verified_copy.text_block(send_lockdown.message_text(msg)))
        for s in ("Drywall and finishes were replaced", "11.8% projected all-cash yield",
                  "ARV $210K", "first clean cash buyer with POF and $2,500 EMD locks it"):
            self.assertTrue(verified_copy.text_block(s))

    def test_actual_cash_and_no_fictional_spread(self):
        d = dict(price=70000,max_buy=80000,emd_required=1000)
        for cash in (None,450,950,"nan"):
            self.assertEqual(dp.priority(dict(d,unrestricted_cash=cash)).score,0)
        self.assertGreater(dp.priority(dict(d,unrestricted_cash=1200)).score,0)
        self.assertLess(dp.priority(dict(price=95000,max_buy=80000)).spread,0)

    def test_no_money_or_unilateral_declines(self):
        for body in ("$500 refundable earnest money.", "I'm going to pass.", "Can I send the contract?"):
            self.assertTrue(routine_replies.routine_problem(dict(body=body, status="pending", folder="inbox",state="OH")))
        self.assertIsNone(routine_replies.routine_problem(dict(body="Is it still available?",status="pending",
                           folder="inbox", state="OH", their="Thanks."),approval_lane=True))

    def test_acknowledgment_only(self):
        a = dict(subject="Re: cancel Monday's walkthrough", scenario="AMBIGUOUS", their="Received, I will not be there tomorrow.")
        self.assertTrue(dc.acknowledgment(a))
        for change in (dict(attachments=["release"]),dict(their=a["their"]+" What about escrow?"),dict(scenario="TITLE_ADMIN")):
            self.assertFalse(dc.acknowledgment({**a,**change}))

    def test_staging(self):
        with TemporaryDirectory() as tmp, patch.dict("os.environ", NATIONAL_AUTOPILOT_STATE_DIR=tmp):
            m = SimpleNamespace(subject="Columbus seller leads", text="As-is 8 Main St", sender="x@example.org",
                                message_id="one",human=True, own=False,voice=False,date=NOW,folder="inbox",mailbox="pool")
            self.assertFalse(inbound_supply.stage(m,NOW,blocked=lambda _:True))
            self.assertTrue(inbound_supply.stage(m,NOW,blocked=lambda _:False))
            self.assertFalse(inbound_supply.stage(m,NOW,blocked=lambda _:False))
            self.assertIn('"eligible": false', (Path(tmp)/"inbound_research.json").read_text())
            m.text="STOP"
            self.assertFalse(inbound_supply.stage(m,NOW,blocked=lambda _:False))

    def test_concurrent_claims_and_corruption(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"seen.json"
            with ThreadPoolExecutor(12) as pool:
                self.assertEqual(sum(pool.map(lambda i: fi.JsonDedupe(p).claim(str(i%40)),range(400))),40)
            p.write_text("{}")
            self.assertRaises(ValueError,fi.JsonDedupe,p)

    def test_handoff_failure_and_fairness(self):
        def fail(m,rows):
            if m=="a":
                raise RuntimeError
        out=fi.sweep(["a","b"],lambda m:[],now=NOW,on_batch=fail)
        self.assertEqual(out["failed"],["a"])
        self.assertIsNone(out["states"]["a"].last_ok)
        seen=[]
        fi.sweep(["a","b","c"],lambda m:seen.append(m) or [],now=NOW,states=out["states"])
        self.assertEqual(seen[0],"c")

    def test_funded_offer(self):
        from engine.deal_ledger import buyer_first_block
        b = dict(pof_verified=True, commitment_message_id="x", committed_price=101000, anti_circumvention_confirmed=True,
                 pof_evidence_url="https://example.org/pof", evidence_expires_at=(NOW+timedelta(days=30)).isoformat())
        d = dict(assignment_costs=1000, assignment_allowed=True, unrestricted_cash=450, emd_refundable=True,
                 emd_required=250, buyers={"one":b},
                 assignment_authority_url="https://example.org/assignment", authority_expires_at=(NOW+timedelta(days=180)).isoformat(),
                 cash_source_url="https://example.org/cash", cash_expires_at=(NOW+timedelta(days=7)).isoformat(),
                 emd_terms_url="https://example.org/emd", emd_expires_at=(NOW+timedelta(days=30)).isoformat())
        self.assertFalse(buyer_first_block(d,95000))
        self.assertTrue(buyer_first_block(d,100001))
        self.assertTrue(buyer_first_block(dict(d,emd_required=500),95000))
        for changes in (dict(withdrawn=True), dict(pof_verified=False), dict(commitment_message_id=""),
                        dict(committed_price="inf"),dict(committed_price=99500)):
            self.assertTrue(buyer_first_block(dict(d,buyers={"two":dict(b,**changes)}),95000))

    def test_channel_boundary(self):
        for source in ("inbound_STOP", "unknown", "", "public", "inbound_session"):
            self.assertFalse(dc.sms_permission(dict(sms_permitted=True, consent_source=source),
                                               program=True,reply=False,active=True))
        self.assertTrue(dc.sms_permission(None, program=False,reply=True,active=True))
        self.assertFalse(dc.sms_permission(None, program=False,reply=False,active=True))
        self.assertTrue(dc.sms_permission(dict(sms_permitted=True,consent_source="signed opt in"),
                                          program=True,reply=False,active=False))
        self.assertFalse(dc.prospect_hold("123 Example St", "Still available?"))
        self.assertTrue(dc.prospect_hold("123 Example St", "I can offer $90,000."))

    def test_historical_phrasing(self):
        for text in ("Kitchen redone with new drywall.", "Walkthrough tomorrow, closing Dec 30.",
                     "Showing is confirmed", "I'll meet you at 10."):
            self.assertTrue(dc.text_hold(text))
        self.assertFalse(dc.text_hold("Is a recording available?"))


def test_a_withdrawal_override_needs_recent_sourced_named_evidence():
    real_now = datetime.now(timezone.utc)
    good = {"cleared_at": (real_now - timedelta(hours=2)).isoformat(), "evidence_url": "https://example.org/reinstatement",
            "reviewer": "Reviewer", "reason": "seller reinstated the listing in writing"}
    assert dc.withdrawal_cleared({"withdrawal_cleared": good})
    for change in ({"evidence_url": "http://example.org/x"}, {"reviewer": ""}, {"reason": ""},
                   {"cleared_at": (real_now - timedelta(days=8)).isoformat()},
                   {"cleared_at": (real_now + timedelta(days=1)).isoformat()}):
        assert not dc.withdrawal_cleared({"withdrawal_cleared": {**good, **change}})
    assert not dc.withdrawal_cleared({})
