"""v8.2.7: batched thread bodies, one read per Gmail thread per pass, and only started histories counted as deferred.

Dec 17, 4:23 and 4:31 PM ET (live VM telemetry on v8.2.6): each pass read 41 messages, matched 20, answered 0, and deferred 22. One
29-message primary thread took ~90 s per read (29 one-at-a-time 256 KB body fetches), three new messages in that one thread each read it
again, so the 240-second pass budget was gone before the other 20 messages started; and those 20, never started, were counted as deferred
like the slow ones, so the next pass took them in the same order. Old code: one fetch round trip per message, no per-thread cache, every
deferral counted (these tests fail on it).
"""
from __future__ import annotations

import sys
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_auto_negotiator import hub, inb  # noqa: E402,F401
from test_ai_negotiator import MON_10  # noqa: E402

AGENT, OPERATOR = "agent@brokerage.example.com", "operator@example.com"


def _raw(n: int, sender: str, recipient: str) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"], msg["From"], msg["To"], msg["Subject"] = f"<m{n}@example.com>", sender, recipient, "Re: 14 Example St"
    msg["Date"] = MON_10
    msg.set_content(f"Written reply number {n}")
    return msg.as_bytes()


def _imap(hub, monkeypatch, inbox_count=29, slow=None):
    """A Gmail server: thread id 777 holds `inbox_count` INBOX messages, one Sent, none in Spam. Batched fetches answer with UIDs."""
    folders = {"INBOX": {i: _raw(i, AGENT, OPERATOR) for i in range(1, inbox_count + 1)},
               "Sent": {500: _raw(500, OPERATOR, AGENT)}, "Spam": {}}
    calls = {"searches": 0, "fetches": 0}

    class IMAP:
        host = "imap.gmail.com"

        def select(self, folder, *, readonly):
            assert readonly
            self.folder = folder.strip('"')
            return "OK", [b""]

        def uid(self, op, *args):
            if op == "search":
                calls["searches"] += 1
                if "X-GM-THRID" in args:
                    return "OK", [" ".join(str(u) for u in folders[self.folder]).encode()]
                return "OK", [b""]
            if args[1] == "(X-GM-THRID)":
                return "OK", [b"5 (X-GM-THRID 777 UID 5)"]
            calls["fetches"] += 1
            if slow:
                slow()
            want = [int(u) for u in (args[0].decode() if isinstance(args[0], bytes) else str(args[0])).split(",")]
            data = []
            for u in want:
                data.append((f"{u} (UID {u} BODY[]<0> {{9}}".encode(), folders[self.folder][u]))
                data.append(b")")
            return "OK", data

        def logout(self):
            return "OK", []

    monkeypatch.setattr(hub.na, "imap_connect", lambda _acct: (IMAP(), OPERATOR))
    monkeypatch.setattr(hub.na, "_sent_folder", lambda _c: "Sent")
    monkeypatch.setattr(hub.na, "_spam_folder", lambda _c: "Spam")
    return calls


def _new(hub, n: int):
    msg = inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary")
    msg.message_id, msg.uid, msg.folder = f"<new{n}@example.com>", 5, "inbox"
    msg.in_reply_to = "<m1@example.com>"
    msg.references = ["<m1@example.com>"]
    return msg


def test_a_29_message_thread_is_read_in_batches_not_one_round_trip_per_message(hub, monkeypatch):
    calls = _imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    history = io.thread_messages("primary", _new(hub, 1))
    assert len(history) >= 30 and not io.thread_errors
    assert calls["fetches"] <= 3, calls["fetches"]                 # was 30 (one per message)


def test_three_new_messages_in_one_thread_read_it_once_per_pass(hub, monkeypatch):
    calls = _imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    first = io.thread_messages("primary", _new(hub, 1))
    searches, fetches = calls["searches"], calls["fetches"]
    second = io.thread_messages("primary", _new(hub, 2))
    third = io.thread_messages("primary", _new(hub, 3))
    assert calls["searches"] == searches and calls["fetches"] == fetches      # the old code read the whole thread three times
    assert len(second) == len(third) == len(first)
    assert "<new2@example.com>" in {m.message_id for m in second} and "<new1@example.com>" not in {m.message_id for m in second}


def test_a_thread_that_ran_out_of_time_is_not_read_again_for_its_next_message(hub, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(hub.an.time, "monotonic", lambda: clock["t"])

    def slow():
        clock["t"] += hub.an.THREAD_SECONDS + 5

    calls = _imap(hub, monkeypatch, slow=slow)
    io = hub.an.GmailIO()
    io.thread_messages("primary", _new(hub, 1))
    assert ("primary", "<new1@example.com>") in io.thread_errors
    searches = calls["searches"]
    io.thread_messages("primary", _new(hub, 2))
    assert ("primary", "<new2@example.com>") in io.thread_errors
    assert calls["searches"] == searches                         # deferred at once, no second THREAD_SECONDS spent on it


def test_only_a_started_history_counts_as_deferred(hub):
    an = hub.an
    st: dict = {}
    errors = {("primary", "<slow@x>"), ("pool3", "<never@x>")}
    an.record_deferred(st, errors, done=set(), started={("primary", "<slow@x>")})
    assert st["history_deferred"] == {"primary|<slow@x>": 1}     # the old code counted the never-started one too


def test_a_batch_answer_that_leaves_a_uid_out_falls_back_to_a_single_fetch(hub):
    an = hub.an
    log = []

    class C:
        def uid(self, op, uids, item):
            log.append(uids)
            if b"," in uids:
                return "OK", [(b"1 (UID 1 BODY[]<0> {1}", b"a"), b")"]
            return "OK", [(b"2 (UID 2 BODY[]<0> {1}", b"b")]

    assert an.fetch_partial(C(), [b"1", b"2"], 4096) == [(b"1", b"a"), (b"2", b"b")]
    assert log == [b"1,2", b"2"]


def test_the_runner_passes_the_started_set(hub):
    src = Path(hub.an.__file__).read_text()
    assert 'record_deferred(st, getattr(io, "thread_errors", ()), done, started=getattr(io, "history_started", None))' in src
