"""v6.2c item 9: the warm follow-up sweep sent "Please keep me in mind as a cash backup for <street> if the seller's plans change" as every
second bump (Dec 9: seven notes, only one thread under contract; others had an open seller number, an estate Q&A, or no reply at all),
greeted "Hi there" although the agent signs with a first name. Invented streets and names."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from test_national_autopilot import na  # noqa: F401  (the sender fixture)

ET = ZoneInfo("America/New_York")
TUE_10 = datetime(2026, 12, 8, 10, 0, tzinfo=ET)
REC = {"street": "14 Example Ln", "to": "pat@brokerage.example.com"}


def body(na, history, bump=2, rec=REC):
    return na._warm_followup_body(rec, bump, "MI", None, now=TUE_10, history=history)


def test_an_open_seller_number_gets_the_missing_fact_never_a_backup_note(na):
    out = body(na, [{"text": "The seller needs to net $55,000.\n\nThanks,\nQuinn"}])
    assert "cash backup" not in out and "phone video" in out and "seller's price" in out
    assert out.startswith("Hi Quinn,")                                     # the name she signs with, not "Hi there"


def test_no_reply_at_all_gets_an_availability_question(na):
    out = body(na, [])
    assert "cash backup" not in out and "still available" in out


def test_the_backup_note_only_when_their_latest_message_says_under_contract(na):
    out = body(na, [{"text": "Sorry, it is already under contract.\n\nBest,\nQuinn"}])
    assert "cash backup" in out and "contract falls through" in out


def test_an_older_under_contract_message_followed_by_back_on_market_is_not_a_backup(na):
    hist = [{"text": "It is already under contract."}, {"text": "Good news, it's back on the market. Seller needs $52,500."}]
    assert "cash backup" not in body(na, hist)


def test_a_legal_footer_never_makes_it_a_backup(na):
    footer = ("Happy to answer questions.\n\nThanks,\nQuinn\n\nThis e-mail does not constitute an offer nor create a binding contract "
              "until and unless a written contract is signed by the parties.")
    assert "cash backup" not in body(na, [{"text": footer}])


def test_the_first_bump_asks_for_a_recorded_video_never_a_live_walkthrough_time(na):
    out = body(na, [], bump=1)
    assert "recorded phone video" in out and "cash backup" not in out and "walkthrough?" not in out


def test_the_dispo_brain_no_longer_calls_dispatch_with_a_signature_that_does_not_exist():
    import inspect

    from engine import anthropic_dispo_brain, desk_dispatch
    assert "limit" not in inspect.signature(desk_dispatch.dispatch).parameters
    assert "desk_dispatch.dispatch(now, limit=" not in inspect.getsource(anthropic_dispo_brain)


def _sms_deal(tmp_path, monkeypatch, **extra):
    from engine import deal_ledger, desk_state
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"]["d1"] = {"id": "d1", "street": "14 Example Ln", "state": "MI", "ask": 60_000, "facts": {}, **extra}


def _msg(text):
    from types import SimpleNamespace
    return SimpleNamespace(received_at=datetime(2026, 12, 9, 15, 0, tzinfo=ET), from_phone="+15550100001", to_phone="+15550100002",
                           text=text, event_id="ev1", media_urls=[])


def test_an_sms_on_a_deal_we_passed_on_gets_no_backup_text(tmp_path, monkeypatch):
    from engine import sms_negotiator
    _sms_deal(tmp_path, monkeypatch, stage="DEAD", status="operator_passed")
    reply, _ = sms_negotiator._seller(_msg("Ok, thanks for letting me know."), "d1")
    assert reply is None or not any("backup" in t for t in getattr(reply, "texts", ()) or ())


def test_an_sms_saying_it_sold_still_gets_the_backup_text(tmp_path, monkeypatch):
    from engine import sms_negotiator
    _sms_deal(tmp_path, monkeypatch, stage="INQUIRY")
    reply, _ = sms_negotiator._seller(_msg("Sorry, it's already under contract."), "d1")
    assert reply is not None and "backup" in " ".join(str(x) for x in vars(reply).values())
