"""v8.2.12 (2026-12-18): a person the operator handles by hand never gets an automated e-mail or text, on ANY deal.

Live case: a buyer contact imported by a research sync was hand-handled by the operator, yet the contract blast texted her a pitch and
staged two more on other deals, because nothing read a hand-handled flag across deals and the operator-only list did not exist on the live
branch. Every phone, name and address here is invented.
"""
from __future__ import annotations

import email.message
import json

import pytest

from engine import contract_blast, deal_ledger as dl, desk_dispatch, send_lockdown

HAND_PHONE = "5550104477"
HAND_EMAIL = "sam.hand@example-buyer.test"
OTHER_PHONE = "5550109988"


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    deals = {
        "a": {"id": "a", "stage": "UNDER_CONTRACT", "street": "12 Example Ave", "state": "OH",
              "buyers": {HAND_PHONE: {"contact": HAND_PHONE, "phone": HAND_PHONE, "hand_handled": True, "withdrawn": True}}},
        "b": {"id": "b", "stage": "NEGOTIATING", "street": "9 Sample Rd", "state": "OH",
              "buyers": {HAND_EMAIL: {"email": HAND_EMAIL, "human_thread": True},
                         OTHER_PHONE: {"contact": OTHER_PHONE, "phone": OTHER_PHONE, "qualified": True}}},
    }
    monkeypatch.setattr(dl, "doc", lambda: {"deals": deals})
    from engine import emd_tracker
    monkeypatch.setattr(emd_tracker, "load", lambda: {"active_escrows": []})
    monkeypatch.setattr(send_lockdown, "_internal", lambda: {"me@example-ops.test"})
    monkeypatch.setenv("WHOLESALE_OPERATOR_ONLY", str(tmp_path / "operator_only.json"))
    monkeypatch.setenv("HAND_HANDLED_LOCK", "on")
    send_lockdown.reset()
    yield deals
    send_lockdown.reset()


def _msg(to):
    m = email.message.EmailMessage()
    m["To"] = to
    m["Subject"] = "x"
    m.set_content("x")
    return m


def test_hand_handled_on_one_deal_blocks_texts_on_every_deal(ledger):
    assert "by hand" in send_lockdown.sms_block("+1" + HAND_PHONE, "contract-abc")
    assert send_lockdown.sms_block("+1" + HAND_PHONE, "pitch-on-another-deal")
    assert send_lockdown.sms_block("+1" + OTHER_PHONE, "contract-abc") == ""


def test_hand_handled_email_blocks_automated_mail(ledger):
    assert "by hand" in send_lockdown.smtp_block(_msg(HAND_EMAIL), primary=False)
    assert send_lockdown.smtp_block(_msg("other@example-buyer.test"), primary=False) == ""


def test_operator_sends_still_go(ledger):
    assert send_lockdown.sms_block("+1" + HAND_PHONE, "op-typed-by-maharsh") == ""
    with send_lockdown.operator():
        assert send_lockdown.sms_block("+1" + HAND_PHONE, "contract-abc") == ""
        assert send_lockdown.smtp_block(_msg(HAND_EMAIL), primary=False) == ""


def test_operator_only_list_blocks_phone_email_and_domain(ledger):
    send_lockdown.edit_operator_only("add", "(555) 010-7777")
    send_lockdown.edit_operator_only("add", "Lee@Example-Firm.test")
    send_lockdown.edit_operator_only("add", "@example-brokerage.test")
    assert "operator-only" in send_lockdown.sms_block("+15550107777", "contract-x")
    assert "operator-only" in send_lockdown.smtp_block(_msg("lee@example-firm.test"), primary=False)
    assert "operator-only" in send_lockdown.smtp_block(_msg("anyone@example-brokerage.test"), primary=False)
    send_lockdown.edit_operator_only("remove", "5550107777")
    assert send_lockdown.sms_block("+15550107777", "contract-x") == ""


def test_damaged_operator_only_list_fails_closed(ledger, tmp_path):
    (tmp_path / "operator_only.json").write_text("{not json", encoding="utf-8")
    assert "fail closed" in send_lockdown.sms_block("+1" + OTHER_PHONE, "contract-abc")
    with pytest.raises(send_lockdown.OperatorOnlyUnreadable):
        send_lockdown.edit_operator_only("add", "x@example.test")


def test_switch_off_restores_old_behaviour(ledger, monkeypatch):
    monkeypatch.setenv("HAND_HANDLED_LOCK", "off")
    assert send_lockdown.sms_block("+1" + HAND_PHONE, "contract-abc") == ""


def test_list_file_is_private_and_holds_no_extra_fields(ledger, tmp_path):
    send_lockdown.edit_operator_only("add", "5550107777")
    path = tmp_path / "operator_only.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text()) == {"domains": [], "emails": [], "phones": ["5550107777"]}


def test_dispatch_retires_and_contract_blast_skips_a_hand_handled_buyer(ledger):
    assert "hand_handled" in desk_dispatch.PERMANENT_SKIPS
    import inspect
    assert "send_lockdown.hand_reason" in inspect.getsource(contract_blast)
    assert "send_lockdown.hand_reason" in inspect.getsource(desk_dispatch.cold_send_block)


def test_gateway_runs_the_lock_at_the_reservation_point():
    import inspect
    from engine import outbound_authorization, sms_gateway
    src = inspect.getsource(sms_gateway)
    # v8.3.2 moved every transport lock into one final authorization gate. The gateway still runs that gate before
    # reserving the outbound, and the gate still applies the same send_lockdown.sms_block check.
    assert "outbound_authorization.authorize_sms(" in src
    assert "send_lockdown.sms_block(phone, key)" in inspect.getsource(outbound_authorization.authorize_sms)
