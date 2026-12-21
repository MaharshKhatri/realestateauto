"""Routine auto-send, the text-consent hook and buyer-blitz directives (all data invented)."""
import json

from engine import priority_directives as pd
from engine import routine_replies as rr


def item(body, their="Sure, here you go.", **kw):
    return {"status": "pending", "kind": "review", "mode": "iron", "track": "deal", "folder": "inbox", "state": "OH", "body": body, "their": their, **kw}


def wrap(*s):
    return "Hi Sam,\n\n" + " ".join(s) + "\n\nThanks,\nMaharsh\nKhatri Acquisitions"


def test_media_questions_and_terms_are_routine():
    assert rr.routine_problem(item(wrap("Thanks for getting back to me.", "Could you send current interior photos or a short walkthrough video?"))) is None
    # v8.3.0: terms, deposits and deadlines are financial commitments, not routine administration.
    assert rr.routine_problem(item(wrap("My terms would be $1,000 refundable earnest money to the title company, a 10 business day inspection period."))) == "transaction terms require operator"
    # v8.3.0: declining a deal is a commercial decision; it is never auto-sent.
    assert rr.routine_problem(item(wrap("I'm going to pass on this one."), their="Seller wants 90k, firm.")) == "declines require operator"


def test_anything_else_waits():
    ask = "Is the home vacant or occupied?"
    for bad in (item(wrap("Thank you for the number.", "I will run it and come back to you today.", ask)),
                item(wrap("I can pay $80,000.", ask)),
                item(wrap(ask), their="What is your offer?"),
                item(wrap(ask), their="The seller will take $98k."),
                item(wrap("I have a cash buyer ready.", ask)),
                item(wrap(ask), kind="escalation"),
                item(wrap(ask), track="partner"),
                item(wrap(ask), folder="spam"),
                item(wrap("Thanks for getting back to me."))):
        assert rr.routine_problem(bad)


class Ledger:
    def __init__(self, stopped=False):
        self.stopped, self.saved = stopped, []

    def is_suppressed(self, phone):
        return self.stopped

    def upsert_contact(self, c):
        self.saved.append(c)


def test_text_request_records_consent_but_never_over_a_stop():
    msg = "Please text me at (555) 234-5678."
    led = Ledger()
    assert rr.record_sms_consent(msg, msg, state="TX", message_id="<a@b>", ledger=led)
    assert led.saved[0].phone == "+15552345678" and led.saved[0].sms_permitted
    assert not rr.record_sms_consent(msg, msg, state="TX", message_id="<a@b>", ledger=Ledger(stopped=True))
    assert rr.text_request_number("Please don't text me, e-mail only.", "(555) 234-5678") is None
    assert rr.text_request_number("Call (555) 234-5678", "Call (555) 234-5678") is None
    assert rr.text_request_number("Text me.", "Text me.\n\nSam\nO: 555-234-0000\nC: 555-234-5678") == "+15552345678"


def test_directive_active_until_five_buyers(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    rows = [{"box": "99999 fixers", "role": "CashBuyer", "phone": "1", "outreach_class": "STANDARD"}] * 4
    assert pd.upsert("99999", "Testville, OH", rows=rows)["active"]
    assert pd.lines()
    assert not pd.upsert("99999", "Testville, OH", rows=rows + rows[:1])["active"]
    assert pd.active() == []
    assert json.loads((tmp_path / "priority_directives.json").read_text())["directives"][0]["buyers"] == 5
