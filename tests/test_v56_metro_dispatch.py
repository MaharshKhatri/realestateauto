"""v5.6 item 3: a metro buyer pitch passes the same send-time checks as cold mail (address verifier, deliverability shield,
dead domain, the global stop list), counts against the mailbox's cold cap and takes at most 1 of every 3 cold slots."""
from datetime import timedelta

import pytest

from engine import cold_guard, deal_ledger, desk_dispatch, mailbox_pool, outreach_policy
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture


@pytest.fixture
def desk(hub, live, monkeypatch):  # noqa: F811
    na = hub.na
    sent = []
    monkeypatch.setenv("METRO_BLAST_ENABLED", "1")
    monkeypatch.setattr(na, "recipient_verdict", lambda item: na.VERDICT_SAFE)
    monkeypatch.setattr(na, "suppression_reason", lambda *_: None)
    monkeypatch.setattr(na, "send_smtp", lambda msg, **_: sent.append(msg["To"]))
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: None)
    monkeypatch.setattr(mailbox_pool, "ready", lambda *_: True)
    monkeypatch.setattr(mailbox_pool, "domain_room", lambda *_: True)
    monkeypatch.setattr(outreach_policy, "open_now", lambda *_: True)
    monkeypatch.setattr(deal_ledger, "fits_buyer", lambda *_: True)
    key = deal_ledger.upsert("751 Sunbury Rd", "OH", NOW, city="Columbus", zip="43219", ask=125000,
                             facts={"price_floor": 120000}, stage="FLOOR_CONFIRMED", underwriting={"flip_max": 160000})

    def stage(*emails):
        from engine import desk_state
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            d = doc["deals"][key]
            for email in emails:
                d.setdefault("buyers", {})[email] = {"contact": email, "qualified": True}
                deal_ledger.enqueue(d, "metro_pitch", email, 'Hi there,\n\nA deal in Columbus. Reply "Confirmed".', "metro",
                                    lane=0, subject="Cash investor lead in Columbus, OH")

    acct = na.Account("primary", "operator@example.com", "pw", True)
    return type("Desk", (), {"na": na, "sent": sent, "stage": staticmethod(stage), "acct": acct, "key": key})


def run(desk, st=None, used=0, cap=28):
    st = st if st is not None else {"sends": [], "accounts": {}}
    return desk_dispatch.dispatch(NOW, [desk.acct], st, {"primary": used}, {"primary": cap}, metro_only=True), st


def test_role_inbox_relay_and_dead_domain_are_refused(desk, monkeypatch):
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: "no MX record" if addr.endswith("@gone.test") else None)
    desk.stage("info@buyers.test", "x@agent.leadrouter.com", "buyer@gone.test")
    assert run(desk)[0] is None and desk.sent == []
    assert desk_dispatch.cold_send_block("buyer@gone.test", {}, NOW).startswith("dead_domain")
    assert desk_dispatch.cold_send_block("info@buyers.test", {}, NOW).startswith("risky_address")


def test_stop_list_and_unverified_addresses_are_refused(desk, monkeypatch):
    na = desk.na
    monkeypatch.setattr(na, "suppression_reason", lambda to, *_: "on the do-not-contact list" if to == "stop@buyers.test" else None)
    monkeypatch.setattr(na, "recipient_verdict", lambda item: "CATCH_ALL_OR_SMS_ONLY" if item["to"] == "maybe@buyers.test" else na.VERDICT_SAFE)
    desk.stage("stop@buyers.test", "maybe@buyers.test")
    assert run(desk)[0] is None and desk.sent == []
    desk.stage("good@buyers.test")
    assert run(desk)[0]["action"] == "sent" and desk.sent == ["good@buyers.test"]


def test_metro_counts_against_the_cold_cap(desk):
    desk.stage("good@buyers.test")
    assert run(desk, used=28, cap=28)[0] is None and desk.sent == []
    result, st = run(desk, used=27, cap=28)
    assert result["action"] == "sent"
    rec = st["sends"][-1]
    assert rec["dispo_kind"] == "metro_pitch" and not desk.na.is_warm(rec)       # a cold slot in sent_in_last


def cold(i, metro=False):
    return {"to": f"c{i}@x.test", "subject": "Cash investor lead in Columbus, OH" if metro else f"Is {i} Main St still available?",
            "status": "sent", "kind": "dispo" if metro else "deal", "account": "primary",
            "timestamp": (NOW - timedelta(minutes=60 - i)).isoformat(), **({"dispo_kind": "metro_pitch"} if metro else {})}


@pytest.mark.parametrize("history,allowed", [
    ([], True),
    ([cold(1, True)], False),
    ([cold(1, True), cold(2)], False),
    ([cold(1, True), cold(2), cold(3)], True),
    ([cold(1), cold(2)], True),
])
def test_metro_takes_at_most_one_of_every_three_cold_slots(desk, history, allowed):
    st = {"sends": history, "accounts": {}}
    assert (desk_dispatch.metro_share_block(st, NOW) == "") is allowed
    desk.stage("good@buyers.test")
    assert (run(desk, st=st)[0] is not None) is allowed


def test_thirty_cold_slots_hold_at_most_ten_metro_pitches(desk):
    st = {"sends": [], "accounts": {}}
    metro = 0
    for i in range(30):
        take = desk_dispatch.metro_share_block(st, NOW) == ""
        metro += take
        st["sends"].append(cold(i, metro=take) | {"timestamp": (NOW - timedelta(minutes=30 - i)).isoformat()})
    assert metro == 10
