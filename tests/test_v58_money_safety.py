"""v5.8 item 1: money safety. Terms ("and/or assigns" + 10-business-day inspection with a full refund), the EMD cap, and the Day-8
written cancellation, on a fake clock."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_ledger as dl, desk_alerts, emd_tracker, money_safety as ms, offer_letter, push_notify

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("EMD_CAP_USD", raising=False)
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: alerts.append((kind, entity, body)) or True)
    return alerts


# -- a. terms -------------------------------------------------------------------------------------------------------------------------------
def test_terms_need_assigns_and_the_refundable_inspection():
    good = ms.ASSIGNS_LINE + "\n" + ms.INSPECTION_LINE
    assert ms.terms_problem(good) == ""
    assert ms.terms_problem(ms.INSPECTION_LINE) == "missing_buyer_and_or_assigns"
    assert ms.terms_problem(ms.ASSIGNS_LINE) == "missing_10_business_day_inspection_with_full_refund"
    assert ms.terms_problem("Buyer: Example Holdings LLC. " + ms.INSPECTION_LINE, entity="Example Holdings LLC") == ""
    assert ms.terms_problem(offer_letter.offer_terms_text({})) == ""


def test_the_psa_draft_and_ready_to_sign_terms_carry_both_protections():
    import scripts.contract_packet_builder as cpb
    from engine import ai_negotiator
    assert "and/or assigns" in open(cpb.__file__).read()
    assert ms.terms_problem(ai_negotiator.TERMS_TO_WRITE) == ""


@pytest.mark.parametrize("text", ["Seller will not accept an assignment.", "No assignments.", "This contract is non-assignable",
                                  "Assignment is not permitted per the seller's form", "No wholesalers please"])
def test_a_seller_form_that_forbids_assignment_is_double_close_only(desk, text):
    assert ms.forbids_assignment(text)
    deal = {"id": "d1", "street": "1 Example St", "state": "MI", "underwriting": {"flip_max": 100_000}}
    assert offer_letter.ineligible_reason(deal, "Please send a written offer. " + text, 80_000) == "assignment_forbidden_double_close_only"


def test_assignment_questions_are_not_refusals():
    assert not ms.forbids_assignment("Can you assign the contract?")
    assert not ms.forbids_assignment("Do you plan to assign it if no assignments are allowed?")


def test_the_ledger_flags_no_assignment_and_one_approve_contract_mail_goes(desk):
    key = dl.upsert("1 Example St", "MI", NOW, city="Detroit", agent_email="agent@example.com")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="agent@example.com", role="seller", text="Seller will not accept an assignment.",
                         message_id="<m1>", now=NOW)
    assert dl.doc()["deals"][key]["no_assignment"] is True
    ms.tick(NOW)
    ms.tick(NOW + timedelta(minutes=10))
    flags = [a for a in desk if a[0] == "APPROVE-CONTRACT"]
    assert len(flags) == 1 and "double close only" in flags[0][1] and "DOUBLE CLOSE ONLY" in flags[0][2]


# -- b. the EMD cap --------------------------------------------------------------------------------------------------------------------------
def test_emd_amounts_match_the_psa_builder():
    import scripts.contract_packet_builder as cpb
    for price in (60_000, 149_999, 150_000, 220_000):
        assert ms.emd_for(price) == cpb.earnest_money(price)


def test_acceptances_over_the_cap_defer_the_deposit_and_mail_emd_cap(desk, monkeypatch):
    monkeypatch.setenv("EMD_CAP_USD", "250")                         # operator 2026-12-10: $250 on every deal
    first = ms.record_acceptance("dA", 160_000, NOW)                 # $250: exactly the cap
    assert not first["deferred"] and first["reply_line"] == ms.EMD_NORMAL
    second = ms.record_acceptance("dB", 90_000, NOW)                 # +$250 would be $500
    assert second["deferred"] and "end of the 10-business-day inspection period" in second["reply_line"]
    assert ms.emd_owed() == 250
    assert [a[0] for a in desk] == ["EMD-CAP"]
    assert ms.record_acceptance("dB", 90_000, NOW) == second         # once per deal
    ms.close("dA")
    assert not ms.record_acceptance("dC", 90_000, NOW)["deferred"]   # the closed deal freed its deposit


def test_the_cap_comes_from_the_environment(desk, monkeypatch):
    monkeypatch.setenv("EMD_CAP_USD", "400")
    assert not ms.record_acceptance("d1", 90_000, NOW)["deferred"]
    assert ms.record_acceptance("d2", 90_000, NOW)["deferred"]


def test_an_acceptance_in_the_thread_queues_the_deferral_ask_to_the_agent(desk, monkeypatch):
    monkeypatch.setenv("EMD_CAP_USD", "250")
    ms.record_acceptance("other", 200_000, NOW)                      # $250 already owed: the cap
    key = dl.upsert("2 Example St", "OH", NOW, city="Dayton", agent_email="agent@example.com", last_cash_offer=80_000,
                    underwriting={"flip_max": 100_000})
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="agent@example.com", role="seller", text="Great news, the seller accepted your offer.",
                         message_id="<m2>", now=NOW)
    deal = dl.doc()["deals"][key]
    assert deal["accepted_price"] == 80_000
    ms.tick(NOW)
    deal = dl.doc()["deals"][key]
    assert deal["emd_decided"] == "deferred"
    asks = [a for a in deal["actions"].values() if a["kind"] == "emd_terms"]
    assert len(asks) == 1 and asks[0]["to"] == "agent@example.com" and "end of the 10-business-day inspection" in asks[0]["body"]
    assert any(a[0] == "EMD-CAP" for a in desk)


@pytest.mark.parametrize("text", ["The seller accepted another offer.", "If the seller accepts, I'll let you know.",
                                  "They did not accept your offer.", "We accepted a backup offer."])
def test_not_acceptances(text):
    assert not ms.accepts(text)


def test_an_acceptance_with_no_offer_of_ours_is_not_recorded(desk):
    key = dl.upsert("3 Example St", "OH", NOW, city="Dayton", agent_email="agent@example.com")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="agent@example.com", role="seller", text="Seller accepted your offer!",
                         message_id="<m3>", now=NOW)
    assert "accepted_at" not in dl.doc()["deals"][key]


# -- c. the Day-8 written cancellation -----------------------------------------------------------------------------------------------------
def test_business_day_8_sends_the_cancellation_and_marks_the_deal_dead(desk, monkeypatch):
    sent, pushes = [], []
    monkeypatch.setattr(ms, "SEND", lambda to, cc, subject, body, now: sent.append((to, cc, subject, body)) or True)
    monkeypatch.setattr(push_notify, "send_push", lambda title, *a, **kw: pushes.append(title) or True)
    monkeypatch.setattr(push_notify, "emd_kill_switch", lambda *a, **kw: True)
    key = dl.upsert("4 Example St", "OH", NOW, city="Dayton")
    emd_tracker.open_escrow(key, 500, "2026-12-01", title="Example Title", agent_email="agent@example.com",
                            title_email="escrow@exampletitle.com", street="4 Example St, Dayton OH")
    day7 = datetime(2026, 12, 10, 17, 5, tzinfo=timezone.utc)        # Thu 12:05 PM ET = Business Day 7
    emd_tracker.check(day7)
    assert sent == []
    day8 = datetime(2026, 12, 11, 17, 5, tzinfo=timezone.utc)
    emd_tracker.check(day8)
    emd_tracker.check(day8 + timedelta(hours=1))                     # never twice
    assert len(sent) == 1
    to, cc, subject, body = sent[0]
    assert to == "agent@example.com" and cc == ["escrow@exampletitle.com"]
    assert "terminates the purchase agreement" in body and "$500.00" in body and "refund" in subject.lower()
    assert "kill switch" not in (subject + body).lower()
    assert "CANCEL-SENT" in pushes and any(a[0] == "CANCEL-SENT" for a in desk)
    assert dl.doc()["deals"][key]["stage"] == "DEAD"


def test_a_protected_escrow_is_never_cancelled(desk, monkeypatch):
    sent = []
    monkeypatch.setattr(ms, "SEND", lambda *a: sent.append(a) or True)
    monkeypatch.setattr(push_notify, "emd_kill_switch", lambda *a, **kw: True)
    emd_tracker.open_escrow("p1", 500, "2026-12-01", agent_email="a@example.com", title_email="t@example.com")
    for flag in emd_tracker.FLAGS:
        emd_tracker.confirm("p1", flag)
    emd_tracker.check(datetime(2026, 12, 11, 17, 5, tzinfo=timezone.utc))
    assert sent == []


def test_no_title_email_means_the_operator_sends_it_by_hand(desk, monkeypatch):
    monkeypatch.setattr(ms, "SEND", lambda *a: pytest.fail("must not send"))
    monkeypatch.setattr(push_notify, "emd_kill_switch", lambda *a, **kw: True)
    emd_tracker.open_escrow("n1", 500, "2026-12-01", agent_email="a@example.com")
    emd_tracker.check(datetime(2026, 12, 11, 17, 5, tzinfo=timezone.utc))
    alert = [a for a in desk if a[0] == "APPROVE-CONTRACT"]
    assert alert and "NOT SENT (missing_agent_or_title_email)" in alert[0][2]
    assert json.loads((emd_tracker.ledger_path()).read_text())["active_escrows"][0].get("cancellation_sent_at") is None


def test_manual_cancel_escrow_never_sends_the_cancellation(desk, monkeypatch):
    """v7.2: tracked only (--manual-cancel): Day 8 raises [APPROVE-CONTRACT] with the staged notice; nothing goes to the agent or title."""
    sent = []
    monkeypatch.setattr(ms, "SEND", lambda *a: sent.append(a) or True)
    monkeypatch.setattr(push_notify, "emd_kill_switch", lambda *a, **kw: True)
    key = dl.upsert("5 Example St", "OH", NOW, city="Dayton")
    emd_tracker.open_escrow(key, 500, "2026-12-01", agent_email="a@example.com", title_email="t@example.com", manual_cancel=True)
    emd_tracker.check(datetime(2026, 12, 11, 17, 5, tzinfo=timezone.utc))
    assert sent == []
    assert any(a[0] == "APPROVE-CONTRACT" and "by hand" in a[1] for a in desk)
    assert dl.doc()["deals"][key].get("stage") != "DEAD"
