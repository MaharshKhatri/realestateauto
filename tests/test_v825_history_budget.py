"""v8.2.5: the reply engine's thread-history budget can no longer starve a pass.

Dec 17, 3:11 PM ET (live VM telemetry after v8.2.4): pass 2 read 32 messages, matched 16 and answered 0. All 21 errors were "history
budget spent". The 240-second clock started when GmailIO was built, before the 11-mailbox inbox read used most of it, and generic
subjects ("Re: Still buying in Detroit?") matched hundreds of our own sends. Old code: the clock starts at construction, the first history
can be cut, and the subject search is not scoped to the person (these tests fail on it).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_auto_negotiator import hub, inb  # noqa: E402,F401
from test_v824_reply_pass_limit import _thread_imap  # noqa: E402


def _recording(hub, monkeypatch):
    calls = _thread_imap(hub, monkeypatch)
    searches: list[tuple] = []
    orig = hub.an.imap_scoped_search

    def spy(conn, days, since, *criteria, **kw):
        searches.append((getattr(conn, "folder", ""), criteria))
        return orig(conn, days, since, *criteria, **kw)

    monkeypatch.setattr(hub.an, "imap_scoped_search", spy)
    return calls, searches


def test_the_history_clock_starts_at_the_first_thread_read_not_when_the_pass_is_built(hub, monkeypatch):
    _thread_imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    assert io.history_deadline is None                               # was monotonic() + 240 at construction
    io.thread_messages("primary", inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary"))
    assert io.history_deadline is not None and io.history_deadline > time.monotonic() + 30


def test_the_first_history_of_a_pass_always_completes_even_past_the_budget(hub, monkeypatch):
    calls = _thread_imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    io.history_deadline = time.monotonic() - 1                       # the clock is spent, but nothing has finished yet
    first = inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary")
    assert len(io.thread_messages("primary", first)) > 1             # progress is guaranteed (PASS_LIMIT_SECONDS still bounds the pass)
    assert not io.thread_errors and io.history_done == 1
    second = inb(hub, "Ok", subject="Re: 16 Example St", mailbox="primary")
    second.message_id = "<second@example.com>"
    logins = calls["logins"]
    assert io.thread_messages("primary", second) == [second]         # after one finished, the spent budget defers the rest
    assert ("primary", second.message_id) in io.thread_errors and calls["logins"] == logins


def test_the_subject_search_is_scoped_to_the_counterparty(hub, monkeypatch):
    _calls, searches = _recording(hub, monkeypatch)
    io = hub.an.GmailIO()
    msg = inb(hub, "Still buying?", subject="Re: Still buying in Example City?", mailbox="primary")
    io.thread_messages("primary", msg)
    subject_searches = [(folder, c) for folder, c in searches if "Subject" in c]
    assert subject_searches, searches
    for folder, criteria in subject_searches:
        party = "To" if folder == "Sent" else "From"
        assert party in criteria and criteria[criteria.index(party) + 1], (folder, criteria)   # never a bare subject search
    assert {f for f, _ in subject_searches} >= {"INBOX", "Sent", "Spam"}
