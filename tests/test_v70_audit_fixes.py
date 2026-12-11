"""v7.0: fixes from the 2026-12-11 VM audit (the 40 most recent pool threads, the systemd journal, the watchdog output).

1. Greetings: an agent who signs "William" on a line of their own got "Hi Cordovarealty," then "Hi C. Realty Team,"; 8 of 40 threads got "Hi
   there," although we knew the name. `conversation.repair_greeting` fixes the greeting at the two send points instead of refusing the send.
2. The unanswered watchdog read every non-bulk body in every inbox, and the primary pass never finished (56 minutes in the audit): bodies now
   download only for messages whose headers may be ours, and each mailbox folder read has a hard time limit.
3. wholesale-disposition.service hit its 12-minute TimeoutStartSec on every run for 8 hours: each slow step has a time box, the tick has a
   budget under the unit's limit, and a deal is stamped before its slow steps so one that hangs moves to the back.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from engine import anthropic_dispo_brain as adb
from engine import conversation, reply_brain, unanswered
from engine.auto_negotiator import ThreadIndex


# -- 1. greetings ---------------------------------------------------------------------------------------------------------------------
def test_a_name_signed_on_its_own_line_is_read():
    assert reply_brain.bare_signature_name("Yes that will be fine.\nWilliam") == "William"
    assert reply_brain.thread_first_name(["Please provide a phone number.\nWilliam", "Yes that will be fine.\nWilliam"]) == "William"


@pytest.mark.parametrize("body", [
    "Ok sounds good",
    "This is a condo and cannot be rented",
    "It is vacant\nAnd I don't know the condition",
    "Yes still available\nThanks",
    "Call me.\nOn Thu, Dec 10, 2026 at 1:14 PM Maharsh wrote:\nThanks,\nMaharsh",
])
def test_ordinary_last_lines_and_quoted_history_are_not_names(body):
    assert reply_brain.bare_signature_name(body) == ""


def test_a_run_together_brokerage_is_not_a_first_name():
    assert reply_brain.clean_name("Cordovarealty") == ""
    assert reply_brain.clean_name("Smithhomes") == ""
    assert reply_brain.clean_name("Quinn") == "Quinn"
    assert reply_brain.clean_name("Christopher") == "Christopher"


def test_hi_there_becomes_the_signed_name():
    body = "Hi there,\n\nIs the house vacant?\n\nThanks,\nMaharsh"
    out = conversation.repair_greeting("", body, texts=["Yes that will be fine.\nWilliam"])
    assert out.startswith("Hi William,\n\nIs the house vacant?")


def test_a_brokerage_or_team_greeting_becomes_the_person_when_known():
    for greeting in ("Hi Cordovarealty,", "Hi Cordova Realty Team,"):
        out = conversation.repair_greeting("", f"{greeting}\n\nThanks.", texts=["Yes.\nWilliam"])
        assert out.startswith("Hi William,")


def test_a_brokerage_greeting_with_no_known_name_becomes_hi_there():
    assert conversation.repair_greeting("", "Hi Cordovarealty,\n\nThanks.").startswith("Hi there,")


def test_a_team_greeting_with_no_known_name_stays():
    assert conversation.repair_greeting("", "Hi Cordova Realty Team,\n\nThanks.").startswith("Hi Cordova Realty Team,")


def test_a_persons_name_is_never_changed():
    body = "Hi Quinn,\n\nThanks."
    assert conversation.repair_greeting("", body, texts=["Yes.\nWilliam"]) == body


def test_the_conversation_memory_supplies_the_name(monkeypatch):
    monkeypatch.setattr(conversation, "best_first_name", lambda contact, *extra: "Leah")
    assert conversation.repair_greeting("agent@example.com", "Hi there,\n\nThanks.").startswith("Hi Leah,")


def test_the_stored_contact_supplies_the_name(monkeypatch):
    monkeypatch.setattr(conversation, "best_first_name", lambda contact, *extra: "")
    assert conversation.repair_greeting("agent@example.com", "Hi there,\n\nThanks.", stored="Leah Example").startswith("Hi Leah,")


def test_repair_off_leaves_the_body(monkeypatch):
    monkeypatch.setattr(conversation, "GREETING_REPAIR", False)
    body = "Hi there,\n\nThanks."
    assert conversation.repair_greeting("", body, texts=["Yes.\nWilliam"]) == body


def test_an_unreadable_memory_never_breaks_a_send(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("store unreadable")
    monkeypatch.setattr(conversation, "best_first_name", boom)
    assert conversation.repair_greeting("agent@example.com", "Hi there,\n\nThanks.") == "Hi there,\n\nThanks."


def test_a_body_with_no_greeting_is_untouched():
    assert conversation.repair_greeting("", "Thanks for the details.", texts=["Yes.\nWilliam"]) == "Thanks for the details."


# -- 2. the unanswered watchdog -------------------------------------------------------------------------------------------------------
def _index():
    idx = ThreadIndex()
    idx.add({"to": "agent@example.com", "street": "12 Example St", "track": "deal", "message_id": "<ours-1@example.com>",
             "subject": "12 Example St", "account": "pool1"})
    return idx


def test_headers_decide_which_bodies_download():
    keep = unanswered._relevant(_index())
    assert keep({"sender": "agent@example.com", "subject": "anything", "in_reply_to": "", "references": "", "bulk": False})
    assert keep({"sender": "new@example.org", "subject": "Re: x", "in_reply_to": "<ours-1@example.com>", "references": "", "bulk": False})
    assert keep({"sender": "new@example.org", "subject": "Re: 12 Example St", "in_reply_to": "", "references": "", "bulk": False})
    assert not keep({"sender": "friend@example.org", "subject": "Dinner Friday?", "in_reply_to": "", "references": "", "bulk": False})
    assert not keep({"sender": "agent@example.com", "subject": "x", "in_reply_to": "", "references": "", "bulk": True})


def test_prefilter_off_keeps_every_non_bulk_message(monkeypatch):
    monkeypatch.setattr(unanswered, "HEADER_PREFILTER", False)
    keep = unanswered._relevant(_index())
    assert keep({"sender": "friend@example.org", "subject": "Dinner", "in_reply_to": "", "references": "", "bulk": False})


def test_a_folder_read_that_hangs_times_out_instead_of_holding_the_scan(monkeypatch):
    monkeypatch.setattr(unanswered, "FETCH_SECONDS", 1.0)

    class SlowIO:
        def fetch(self, mb, folder, days, relevant=None):
            time.sleep(5)
            return []
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        unanswered._fetch_boxed(SlowIO(), "primary", "inbox", 3, _index())
    assert time.monotonic() - started < 4


def test_a_folder_read_passes_the_header_filter_through():
    seen = {}

    class IO:
        def fetch(self, mb, folder, days, relevant=None):
            seen["keep"] = relevant({"sender": "friend@example.org", "subject": "Dinner", "in_reply_to": "", "references": "", "bulk": False})
            return ["m"]
    assert unanswered._fetch_boxed(IO(), "pool1", "inbox", 3, _index()) == ["m"]
    assert seen["keep"] is False


# -- 3. the disposition tick ------------------------------------------------------------------------------------------------------------
def test_a_step_that_hangs_is_abandoned():
    started = time.monotonic()
    with pytest.raises(adb.StepTimeout):
        adb._timeboxed(1.0, time.sleep, 5)
    assert time.monotonic() - started < 4


def test_a_step_that_finishes_returns_its_value_and_errors_still_raise():
    assert adb._timeboxed(5, lambda: 7) == 7
    with pytest.raises(ValueError):
        adb._timeboxed(5, lambda: (_ for _ in ()).throw(ValueError("x")))


def test_the_tick_budget_stays_under_the_units_timeout():
    from pathlib import Path
    unit = Path("deploy/systemd/wholesale-disposition.service").read_text()
    limit = int(unit.split("TimeoutStartSec=")[1].split("min")[0]) * 60
    assert adb.TICK_BUDGET_SECONDS + adb.STEP_SECONDS < limit


def test_a_hanging_metro_search_does_not_stop_the_tick(monkeypatch, tmp_path):
    monkeypatch.setattr(adb, "STEP_SECONDS", 1.0)
    monkeypatch.setattr(adb.desk_state, "directory", lambda: tmp_path)
    monkeypatch.setattr(adb, "refill_metro_buyers", lambda now: time.sleep(5))
    monkeypatch.setattr(adb.ledger, "doc", lambda: {"deals": {}})
    monkeypatch.setattr(adb, "registry", lambda: [])
    monkeypatch.setattr(adb, "update_directives", lambda deals: None)
    monkeypatch.setattr(adb, "triage_and_release_tier1_approvals", lambda now, st_main=None: 0)
    from engine import sms_transport
    monkeypatch.setattr(sms_transport, "mode", lambda: "telnyx")
    monkeypatch.setattr(adb._na(), "load_state", lambda: {}, raising=False)
    started = time.monotonic()
    out = adb.tick(datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc), limit=3)
    assert time.monotonic() - started < 4
    assert {"deal": "", "step": "metro_buyers", "error": "Timeout"} in out["holds"]
    import json
    status = json.loads((tmp_path / "dispo_tick_status.json").read_text())
    assert status["step"] == "done" and status["finished"]


def test_greeting_never_uses_our_own_name():
    from engine import reply_brain, conversation
    texts = ["Hi Maharsh,\n\nIt is a condo and can't be rented.\n\nThanks,\nMaharsh"]
    assert reply_brain.thread_first_name(texts) == ""
    out = conversation.repair_greeting(None, "Hi there,\n\nThanks.", texts=texts)
    assert out.startswith("Hi there,")
