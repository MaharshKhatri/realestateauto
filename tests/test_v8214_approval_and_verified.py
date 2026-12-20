"""v8.2.14 (operator directive 2026-12-18): automated texts wait for approval like e-mail replies, a verified-facts-only deal's copy says
nothing the record can't back, a stop request is read fresh before every e-mail (fail closed), and the weekend watch only reads.

Every phone, street, name and figure here is invented.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from engine import deal_ledger as dl, desk_state, send_lockdown, sms_approval, verified_copy
from engine.sms_gateway import SMSApprovalHeld, SMSContact, SMSUnverifiedCopy
from test_v52_autonomous_sms import BUYER, B, live  # noqa: F401 - fixture

GUARDED = {"street": "4410 Example Ave", "state": "OH", "city": "Exampleton", "zip": "45999", "buyer_price": 88_500,
           "verified_copy_only": True, "verified_lines": ["Sold as-is.", "Showings by confirmed appointment only."]}


@pytest.fixture
def held(live, monkeypatch):
    monkeypatch.setattr(sms_approval, "ENABLED", True)
    live.gateway.ledger.upsert_contact(SMSContact(BUYER, "America/New_York", True, "documented-verbal"))
    return live


def _send(live, body, key):
    return live.gateway.send_sms(contact=live.gateway.ledger.get_contact(BUYER), body=body, from_number=B, idempotency_key=key,
                                 now=live.now[0] + timedelta(hours=1), timezone_name="America/New_York", queue_if_unavailable=False)


# -- 1. texts wait for approval ----------------------------------------------------------------------------------------------------------

def test_an_automated_text_is_held_as_a_draft_and_never_reaches_telnyx(held):
    with pytest.raises(SMSApprovalHeld) as info:
        _send(held, "Thanks, what would the seller need to net?", "reply-abc")
    assert held.sent == []
    drafts = sms_approval.drafts(held.path)
    assert list(drafts) == [info.value.draft_id]
    assert drafts[info.value.draft_id]["phone"].endswith(BUYER[-10:]) and drafts[info.value.draft_id]["status"] == "pending"


def test_a_retry_updates_the_same_draft_and_a_newer_one_supersedes_it(held):
    for _ in range(2):
        with pytest.raises(SMSApprovalHeld) as first:
            _send(held, "First draft", "reply-1")
    with pytest.raises(SMSApprovalHeld) as second:
        _send(held, "Second draft", "reply-2")
    every = sms_approval.drafts(held.path, status=None)
    assert len(every) == 2
    assert every[first.value.draft_id]["status"] == "superseded"
    assert every[second.value.draft_id]["status"] == "pending"
    assert sms_approval.pending_phones(held.path) == {every[second.value.draft_id]["phone"]}


def test_the_operators_own_text_is_not_held(held):
    _send(held, "Operator note", "op-manual-1")
    assert held.sent and held.sent[-1]["text"] == "Operator note"
    assert sms_approval.drafts(held.path) == {}


def test_a_decided_draft_is_never_reopened_by_a_retry_worker(held):
    with pytest.raises(SMSApprovalHeld) as info:
        _send(held, "Draft", "reply-9")
    sms_approval.decide(info.value.draft_id, "rejected", held.path)
    with pytest.raises(SMSApprovalHeld):
        _send(held, "Draft again", "reply-9")
    assert sms_approval.drafts(held.path, status=None)[info.value.draft_id]["status"] == "rejected"


def test_sending_an_approved_draft_rechecks_the_locks_first(held, monkeypatch, capsys):
    with pytest.raises(SMSApprovalHeld) as info:
        _send(held, "Draft", "reply-5")
    monkeypatch.setattr(send_lockdown, "sms_block", lambda phone, key="": "operator-only contact")
    assert sms_approval.send(info.value.draft_id, state_dir=held.path) == 1
    assert "REFUSED operator-only contact" in capsys.readouterr().out
    assert sms_approval.drafts(held.path)[info.value.draft_id]["status"] == "pending"
    assert held.sent == []


def test_approval_only_off_restores_automatic_texts(held, monkeypatch):
    monkeypatch.setattr(sms_approval, "ENABLED", False)
    _send(held, "Automatic reply", "reply-77")
    assert held.sent and held.sent[-1]["text"] == "Automatic reply"


# -- 2. verified facts only ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("claim, code", [
    ("ARV around $160k", "arv"), ("needs a light cosmetic rehab", "rehab"), ("it is vacant", "occupancy"),
    ("rents for $1,200 per month", "rent"), ("10% cap rate", "yield"), ("Section 8 ready", "section8"),
    ("3 bed 1 bath", "bedrooms"), ("Supra lockbox, see it any time", "access"), ("$1,000 deposit", "deposit"),
])
def test_each_unsupported_claim_is_named(claim, code):
    assert code in verified_copy.problems(f"4410 Example Ave: {claim}", GUARDED)


def test_an_unguarded_deal_is_not_checked_and_clean_copy_passes():
    assert verified_copy.problems("3 bed, ARV $160k", {"street": "1 Other St", "state": "OH"}) == []
    assert verified_copy.problems("$88,500 total cash, as-is. Showings by confirmed appointment only.", GUARDED) == []


def test_a_guarded_deal_states_only_its_one_buyer_price():
    assert "price" in verified_copy.problems("Priced in the $75K-$100K range, cash as-is.", GUARDED)
    assert "price" in verified_copy.problems("$95,000 cash, as-is.", GUARDED)
    assert "price" in verified_copy.problems("Ask $88,500, fee $5,000.", GUARDED)
    assert verified_copy.problems("$88,500 total cash, as-is.", GUARDED) == []
    assert verified_copy.problems("$88.5K cash, as-is.", GUARDED) == []
    assert "price" not in verified_copy.problems("$95,000 cash", {"street": "1 Other St", "state": "OH"})


def test_marketing_lines_are_the_price_and_the_deals_own_verified_lines():
    lines = verified_copy.marketing_lines(GUARDED)
    assert lines == ["$88,500 total cash, as-is.", "Sold as-is.", "Showings by confirmed appointment only."]
    assert verified_copy.marketing_lines({**GUARDED, "verified_lines": ["It is vacant"]})[1:] == list(verified_copy.DEFAULT_LINES)


@pytest.fixture
def guarded_ledger(monkeypatch):
    verified_copy.reset_cache()
    monkeypatch.setattr(verified_copy, "guarded_deals", lambda **_k: [GUARDED])
    yield
    verified_copy.reset_cache()


def test_a_text_naming_the_guarded_deal_with_a_claim_is_refused_at_the_gateway(held, guarded_ledger):
    with pytest.raises(SMSUnverifiedCopy):
        _send(held, "4410 Example Ave is vacant with a lockbox, $88,500", "pitch-1")
    assert held.sent == [] and sms_approval.drafts(held.path) == {}


def test_an_email_naming_the_guarded_deal_with_a_claim_is_refused_at_smtp(guarded_ledger, monkeypatch):
    monkeypatch.setattr(send_lockdown, "stop_reason", lambda addrs: "")
    msg = EmailMessage()
    msg["To"], msg["Subject"] = "buyer@example.com", "4410 Example Ave"
    msg.set_content("3 bed 1 bath, rents for $1,200 per month.")
    assert "unsupported claim" in send_lockdown.smtp_block(msg, primary=False)
    msg.replace_header("Subject", "Something else entirely")
    clean = EmailMessage()
    clean["To"], clean["Subject"] = "buyer@example.com", "4410 Example Ave"
    clean.set_content("$88,500 total cash, as-is. Showings by confirmed appointment only.")
    assert send_lockdown.smtp_block(clean, primary=False) == ""


def test_the_operators_own_email_is_not_checked_for_claims(guarded_ledger, monkeypatch):
    monkeypatch.setattr(send_lockdown, "stop_reason", lambda addrs: "")
    msg = EmailMessage()
    msg["To"], msg["Subject"] = "buyer@example.com", "4410 Example Ave"
    msg.set_content("3 bed, vacant.")
    with send_lockdown.operator():
        assert send_lockdown.smtp_block(msg, primary=False) == ""


def test_the_ledger_scrub_removes_unverified_fact_keys():
    deal = {"street": "4410 Example Ave", "beds": 3, "monthly_rent": 1200, "occupancy": "vacant", "teaser": "3 bed vacant",
            "hud_fmr": 1100, "emd": 1000, "buyer_price": 88_500}
    dl._scrub_unverified_facts(deal)
    assert deal["verified_copy_only"] is True and deal["buyer_price"] == 88_500
    assert not {"beds", "monthly_rent", "occupancy", "teaser", "hud_fmr", "emd"} & set(deal)


# -- 3. stop list at dispatch, fail closed --------------------------------------------------------------------------------------------------

class _Na:
    def __init__(self, listed=(), broken=False):
        self.listed, self.broken = set(listed), broken

    def load_state(self):
        if self.broken:
            raise ValueError("damaged")
        return {"do_not_contact": list(self.listed)}

    def load_dnc(self):
        return set()

    def dnc_hit(self, addr, listed):
        return addr in listed


def test_a_stopped_address_is_refused_even_for_the_operator(monkeypatch):
    from engine import auto_negotiator
    monkeypatch.setattr(send_lockdown, "STOP_AT_DISPATCH", True)
    monkeypatch.setattr(auto_negotiator, "_na", lambda: _Na(["stopped@example.com"]))
    with send_lockdown.operator():
        assert "do-not-contact" in send_lockdown.email_block(["stopped@example.com"], primary=False)
    assert send_lockdown.stop_reason(["fine@example.com"]) == ""


def test_a_damaged_stop_list_refuses_every_email(monkeypatch):
    from engine import auto_negotiator
    monkeypatch.setattr(send_lockdown, "STOP_AT_DISPATCH", True)
    monkeypatch.setattr(auto_negotiator, "_na", lambda: _Na(broken=True))
    assert "fail closed" in send_lockdown.stop_reason(["fine@example.com"])


# -- 4. the weekend watch only reads ----------------------------------------------------------------------------------------------------

def _watch():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("deal_watch", Path(__file__).resolve().parents[1] / "scripts" / "deal_watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_watch_repeats_a_problem_only_after_six_hours():
    watch = _watch()
    now = datetime(2026, 12, 19, 15, tzinfo=timezone.utc)
    memo: dict = {}
    problems = [("service:x", "x is failed")]
    assert watch.new_problems(problems, memo, now) == problems
    assert watch.new_problems(problems, memo, now + timedelta(hours=1)) == []
    assert watch.new_problems(problems, memo, now + timedelta(hours=6)) == problems
    watch.new_problems([], memo, now + timedelta(hours=7))
    assert memo["alerted"] == {}


def test_watch_flags_an_operator_only_number_that_is_not_locked(monkeypatch):
    watch = _watch()
    from engine import sms_transport
    monkeypatch.setattr(send_lockdown, "stop_reason", lambda addrs: "")
    monkeypatch.setattr(sms_transport, "ledger", lambda: type("L", (), {"is_suppressed": lambda self, p: False})())
    monkeypatch.setattr(send_lockdown, "sms_block", lambda phone, key="": "" if phone.endswith("0001") else "operator-only")
    facts: dict = {}
    problems = watch.check_locks({"operator_only": ["5135550001", "5135550002"]}, facts)
    assert [c for c, _ in problems] == ["lock:operator-only:...0001"]
    assert facts["operator_only"] == {"...0001": "OPEN", "...0002": "locked"}


def test_watch_reports_deadlines_and_a_new_automated_send(tmp_path, monkeypatch):
    watch = _watch()
    deal = dict(GUARDED, actions={"a1": {"status": "sent", "updated": "2026-12-19T14:00:00+00:00", "body": "x"}})
    monkeypatch.setattr(dl, "doc", lambda: {"deals": {"k1": deal}})
    now = datetime(2026, 12, 21, 23, tzinfo=timezone.utc)
    spec = {"match": "4410 Example", "label": "Example", "deadline": "2026-12-23T22:00:00+00:00", "deadline_name": "Section 3 notice",
            "verified_copy_only": True}
    memo: dict = {}
    codes = [c for c, _ in watch.check_deals({"deals": [spec]}, {}, now, memo)]
    assert "deal:Example:deadline:48" in codes and any(c.startswith("deal:Example:sent:") for c in codes)
    codes = [c for c, _ in watch.check_deals({"deals": [spec]}, {}, now, memo)]
    assert not any(c.startswith("deal:Example:sent:") for c in codes)


def test_watch_turns_a_failing_check_into_a_problem_not_a_crash(monkeypatch):
    watch = _watch()
    monkeypatch.setattr(watch, "check_services", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    facts, problems = watch.run_checks(datetime(2026, 12, 19, tzinfo=timezone.utc), {}, {})
    assert ("check:services", "the services check failed (RuntimeError)") in problems


def test_watch_ends_by_itself_after_until(tmp_path, monkeypatch, capsys):
    watch = _watch()
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    desk_state.atomic(tmp_path / "watch_deals.json", json.dumps({"until": "2026-12-24T00:00:00-05:00"}))
    assert watch.main(["--check", "--now", "2026-12-25T00:00:00+00:00"]) == 0
    assert '"watch": "ended"' in capsys.readouterr().out
    assert not (tmp_path / "deal_watch_status.json").exists()
