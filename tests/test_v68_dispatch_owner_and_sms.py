"""v6.8 (coordinator decision 2026-12-10, Hamilton's 44 pending pitches): a buyer pitch leaves from the mailbox that owns the person's thread,
the primary included, or from another when the owner can't send; a pitch to a phone number is marked routed_sms once it is in the SMS queue;
an operator text that a local gate refused gives its phone+body reservation back; a buy box with no price or area data is a match."""
from __future__ import annotations

import inspect

from engine import conversation, deal_ledger, desk_dispatch, desk_state, sms_transport
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture
from test_v56_metro_dispatch import cold, desk  # noqa: F401 - fixture
from test_v62c_buyer_pitch_drain import hunt, pool


def test_a_hunting_pitch_goes_from_the_primary_when_the_primary_owns_the_thread(desk, monkeypatch):
    desk.stage("good@buyers.test")
    hunt(desk)
    monkeypatch.setattr(conversation, "owner_mailbox", lambda contact: "primary")
    st = {"sends": [], "accounts": {}}
    accts = [desk.acct, *pool(desk)]
    out = desk_dispatch.dispatch(NOW, accts, st, {"primary": 0, "pool1": 0}, {"primary": 28, "pool1": 24}, metro_only=True)
    assert out and out["action"] == "sent" and out["account"] == "primary" and desk.sent == ["good@buyers.test"]


def test_the_owner_switch_off_keeps_hunting_pitches_off_the_primary(desk, monkeypatch):
    desk.stage("good@buyers.test")
    hunt(desk)
    monkeypatch.setattr(desk_dispatch, "OWNER_FIRST", False)
    monkeypatch.setattr(conversation, "owner_mailbox", lambda contact: "primary")
    st = {"sends": [], "accounts": {}}
    assert desk_dispatch.dispatch(NOW, [desk.acct], st, {"primary": 0}, {"primary": 28}, metro_only=True) is None and desk.sent == []


def test_an_owner_that_cannot_send_now_lets_another_mailbox_start_a_fresh_thread():
    src = inspect.getsource(desk_dispatch.dispatch)
    assert "healthy_mailboxes=healthy" in src and "healthy = [acct.id for acct in accounts]" in src


def test_a_pitch_to_a_phone_is_marked_routed_sms_once_queued(desk, monkeypatch):
    desk.stage("good@buyers.test")
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        d = doc["deals"][desk.key]
        (aid,) = list(d["actions"])
        d["actions"][aid]["to"] = "5555550123"
    monkeypatch.setattr(sms_transport, "enqueue_action", lambda deal, action, now: False)
    monkeypatch.setattr(sms_transport, "queued", lambda action_id: True)          # already in the SMS queue from an earlier cycle
    desk_dispatch.dispatch(NOW, pool(desk), {"sends": [], "accounts": {}}, {"pool1": 0}, {"pool1": 24})
    assert deal_ledger.doc()["deals"][desk.key]["actions"][aid]["status"] == "routed_sms"


def test_release_frees_an_unsent_reservation_only(tmp_path):
    with sms_transport.db(tmp_path) as con:
        con.execute("INSERT INTO desk_sms VALUES ('k1','+15555550123','+15134458899','2026-12-10',1.0,2,'reserved','')")
        con.execute("INSERT INTO desk_sms VALUES ('k2','+15555550123','+15134458899','2026-12-10',1.0,2,'sent','tx-1')")
    sms_transport.release("k1", tmp_path)
    sms_transport.release("k2", tmp_path)
    with sms_transport.db(tmp_path) as con:
        assert [r[0] for r in con.execute("SELECT id FROM desk_sms ORDER BY id")] == ["k2"]


def test_a_local_refusal_releases_the_operator_texts_key():
    src = inspect.getsource(sms_transport.send_operator_text)
    assert "release(key, gateway.config.state_dir)" in src and "not isinstance(exc, ProviderError)" in src


def test_a_buy_box_without_price_or_area_data_is_a_match():
    deal = {"zip": "43211", "stage": "UNDER_CONTRACT", "facts": {"price_floor": 95_000}}
    assert deal_ledger.fits_buyer(deal, {})
    assert deal_ledger.fits_buyer(deal, {"allowed_zips": [], "max_price": None, "excluded_zips": []})
    assert not deal_ledger.fits_buyer(deal, {"allowed_zips": ["43207"]})                       # a stated area still counts


# -- the 3:00 PM [UNANSWERED] queue: replies starved by cold texts; "She's not interested" got a canned photo line ------------------------
import pytest  # noqa: E402

from engine import text_rules  # noqa: E402


@pytest.mark.parametrize(("text", "yes"), [("She's not interested. Sorry!", True), ("Seller will pass", True), ("Not interested", True),
                                           ("We will pass on this one, thanks", True),
                                           ("He is not interested unless you can do 60k", False), ("Seller is not interested at 54k", False),
                                           ("Is she not interested?", False), ("Still available, make an offer", False)])
def test_a_polite_no_is_read_as_not_interested(text, yes):
    assert text_rules.not_interested(text) is yes


def test_the_polite_close_restates_only_our_own_number():
    assert text_rules.polite_close(54_000) == "Understood, thanks for letting me know. If anything changes, I'm still a cash buyer at $54,000."
    assert "$" not in text_rules.polite_close(0)


def test_cold_texts_wait_while_a_reply_is_being_answered(tmp_path):
    from datetime import timedelta
    with sms_transport.db(tmp_path) as con:
        con.execute("CREATE TABLE IF NOT EXISTS inbound (from_phone TEXT, received_at TEXT, handoff_status TEXT)")
        con.execute("INSERT INTO inbound VALUES ('+15555550123', ?, 'pending')", ((NOW - timedelta(minutes=5)).isoformat(),))
        assert sms_transport._reply_waiting(con, NOW, "+15555550999")
        assert not sms_transport._reply_waiting(con, NOW, "+15555550123")     # a text to the person who wrote is their answer
        con.execute("UPDATE inbound SET received_at=?", ((NOW - timedelta(minutes=45)).isoformat(),))   # a crashed handoff stops holding
        assert not sms_transport._reply_waiting(con, NOW)


def test_the_reply_slot_waits_a_full_minute():
    assert sms_transport.REPLY_SLOT_WAIT_SECONDS >= 300 and "REPLY_SLOT_WAIT_SECONDS" in inspect.getsource(sms_transport.send_reply)


def test_rows_marked_handled_leave_the_unanswered_list(tmp_path, monkeypatch):
    from datetime import timedelta
    from engine import unanswered
    monkeypatch.setattr(unanswered, "_handled_path", lambda: tmp_path / "handled.json")
    row = unanswered.Row(key="email:<a@x>", channel="email", mailbox="primary", street="2229 Hamilton Ave", sender="t <t@x>",
                         age_min=60, reason="r", command="c", received=(NOW - timedelta(hours=1)).isoformat())
    assert not unanswered.handled(row)
    unanswered.mark_handled(keys=["email:<a@x>"], why="title receipt", now=NOW)
    assert unanswered.handled(row)
    other = unanswered.Row(**{**row.__dict__, "key": "email:<b@x>", "street": "1043 Seymour Ave."})
    unanswered.mark_handled(streets=["1043 Seymour Ave"], why="under contract", now=NOW)
    assert unanswered.handled(other)
    later = unanswered.Row(**{**other.__dict__, "key": "email:<c@x>", "received": (NOW + timedelta(hours=1)).isoformat()})
    assert not unanswered.handled(later)                         # a new message on a marked street is still listed


def test_a_live_agent_can_get_eight_answers_a_day():
    assert conversation.ANSWERS_PER_DAY >= 8


def test_a_reply_key_a_local_gate_refused_earlier_is_freed_for_the_retry():
    src = inspect.getsource(sms_transport.send_reply)
    assert "RELEASABLE" in src and sms_transport.RELEASABLE == ("rejected", "failed")


def test_operator_texts_are_not_held_behind_other_replies():
    assert 'not str(key).startswith(("op-", "correction-"))' in inspect.getsource(sms_transport._reserve)


def test_an_answer_that_already_went_returns_at_once_instead_of_waiting_for_the_slot():
    assert '"delivered"' in inspect.getsource(sms_transport.send_reply)


def test_a_truncated_redraft_moves_on_to_the_next_model(monkeypatch):
    from engine import anthropic_client as ac, redraft
    monkeypatch.setattr(redraft, "enabled", lambda now=None: True)
    calls = []

    def attempt(model, notes, i):
        calls.append(notes)
        if i == 0:
            raise ac.ApiError("cut off", kind="truncated")
        return "Thanks, that's helpful. Is it vacant or occupied right now?"
    out = redraft.run(first_reasons=["asks for photos or a video the listing already shows"], attempt=attempt, check=lambda c: [],
                      now=NOW, model_ids=("m1", "m2"))
    assert out.text and len(calls) == 2 and "cut off" in calls[1] and "Do NOT ask for photos" in calls[0]


def test_another_listing_quoted_by_address_is_never_a_seller_floor():
    assert deal_ledger.seller_number("701 Seminole Circle\nFairfield, AL35064\n$84,900") is None
    assert deal_ledger.seller_number("$160K") == 160_000


def test_an_empty_pitch_slot_falls_back_to_a_prewarm_teaser():
    import national_autopilot as na
    assert na.PREWARM_FALLBACK and "PREWARM_FALLBACK and PREWARM_SLOT" in inspect.getsource(na.tick_priority_desk)


def test_an_operator_draft_checked_by_sms_send_never_trips_auto_loi(monkeypatch):
    from engine import kill_switches, offer_ladder
    seen = []
    monkeypatch.setattr(kill_switches, "note_audit", lambda problems, now=None: seen.append(problems))
    offer_ladder.self_audit("I can offer $500,000.", deal={}, record=False)
    assert seen == []
    offer_ladder.self_audit("I can offer $500,000.", deal={})
    assert len(seen) == 1
    src = open("scripts/sms_send.py").read()
    assert "record=False" in src


@pytest.mark.parametrize("deflection", [
    "All you can do is present an offer and I could always see if he does a counter",
    "he's not looking for a specific amount, just to pay himself back for the updates",
    "Not sure. He hasn't fully said",
    "Just give me a number",
    "What's your offer?",
])
def test_a_deflected_net_question_is_never_asked_again(deflection):
    assert text_rules.asked_net([], [deflection])
    assert not text_rules.asked_net([], ["It's vacant and the roof is new"])


def test_a_promise_gets_a_short_ack_first_and_the_spent_net_question_never():
    inbound = "great, I'll get over there before 11am tomorrow and get it to you"
    out = text_rules.fallback_texts({"stage": "CONDITION_KNOWN"}, inbound, ours=["What would the seller need to net on an as-is cash close?"])
    assert out[0] == text_rules.ACK_TEXT
    assert not any(text_rules.NET_ASK.search(t) for t in out)
    assert not text_rules.needs_only_ack("Is it still available?") and not text_rules.needs_only_ack("He wants $90k, thanks")


def test_a_no_assignment_pass_never_mails_a_contract_alert(monkeypatch):
    from engine import money_safety
    sent = []
    monkeypatch.setattr(money_safety, "flag_no_assignment", lambda *a, **k: sent.append(a) or True)
    deal = {"id": "q1", "street": "1 Example St", "stage": "CONDITION_KNOWN", "no_assignment": True}
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": {"q1": deal}})
    monkeypatch.setattr(money_safety, "record_acceptance", lambda *a, **k: {"deferred": False}, raising=False)
    money_safety.tick(NOW, dry=False)
    assert sent == []
