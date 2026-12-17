"""v8.2.6: thread history by Gmail thread id, a per-thread limit, and deferred messages taken last.

Dec 17, 3:49 and 4:01 PM ET (live VM telemetry on v8.2.5): each pass read 40 messages, matched 20, answered 0, and logged 23-24
"history budget spent". One history ran an IMAP search for every Message-ID / References / In-Reply-To needle x 3 headers x 3 folders
(a long thread's References made that ~90 searches), so the first threads used the whole 240-second budget, and the messages were taken
oldest first every pass, so the same ones were deferred every time. Old code: per-needle searches, no per-thread limit, a fixed order
(these tests fail on it).
"""
from __future__ import annotations

import sys
import time
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_auto_negotiator import hub, inb  # noqa: E402,F401
from test_ai_negotiator import MON_10  # noqa: E402

REFS = [f"<ref{i}@example.com>" for i in range(12)]


def _gmail_imap(hub, monkeypatch):
    agent, operator = "agent@brokerage.example.com", "operator@example.com"

    def raw(mid, sender, recipient):
        msg = EmailMessage()
        msg["Message-ID"], msg["From"], msg["To"], msg["Subject"] = mid, sender, recipient, "14 Example St"
        msg["Date"] = MON_10
        msg.set_content("Written reply")
        return msg.as_bytes()

    folders = {"INBOX": raw("<i@example.com>", agent, operator), "Sent": raw("<s@example.com>", operator, agent),
               "Spam": raw("<p@example.com>", agent, operator)}
    calls = {"searches": [], "logins": 0}

    class IMAP:
        host = "imap.gmail.com"

        def select(self, folder, *, readonly):
            assert readonly
            self.folder = folder.strip('"')
            return "OK", [b""]

        def uid(self, op, *args):
            if op == "search":
                calls["searches"].append((self.folder, args))
                return "OK", [b"1"] if "X-GM-THRID" in args and "777" in args else [b""]
            if args[1] == "(X-GM-THRID)":
                return "OK", [b"5 (X-GM-THRID 777 UID 5)"]
            return "OK", [(b"meta", folders[self.folder])]

        def logout(self):
            return "OK", []

    def connect(_acct):
        calls["logins"] += 1
        return IMAP(), operator

    monkeypatch.setattr(hub.na, "imap_connect", connect)
    monkeypatch.setattr(hub.na, "_sent_folder", lambda _c: "Sent")
    monkeypatch.setattr(hub.na, "_spam_folder", lambda _c: "Spam")
    return calls


def _long_thread(hub):
    msg = inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary")
    msg.uid, msg.folder = 5, "inbox"
    msg.references = list(REFS)
    msg.in_reply_to = REFS[-1]
    return msg


def test_a_long_thread_is_read_with_one_gmail_thread_id_search_per_folder(hub, monkeypatch):
    calls = _gmail_imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    history = io.thread_messages("primary", _long_thread(hub))
    assert {m.message_id for m in history} >= {"<i@example.com>", "<s@example.com>", "<p@example.com>"}
    assert len(calls["searches"]) <= 9, len(calls["searches"])       # was 3 headers x 13 needles x 3 folders + 3 subject = 120
    assert {f for f, args in calls["searches"] if "X-GM-THRID" in args} == {"INBOX", "Sent", "Spam"}
    assert calls["logins"] == 1 and not io.thread_errors


def test_without_a_thread_id_the_old_needle_searches_still_run(hub, monkeypatch):
    calls = _gmail_imap(hub, monkeypatch)
    monkeypatch.setattr(hub.an, "gmail_thread_id", lambda conn, uid: "")
    io = hub.an.GmailIO()
    io.thread_messages("primary", _long_thread(hub))
    assert not any("X-GM-THRID" in args for _f, args in calls["searches"])
    assert len(calls["searches"]) > 30


def test_the_thread_id_is_parsed_from_a_fetch_answer():
    class C:
        def __init__(self, data):
            self.data = data

        def uid(self, *_a):
            return "OK", self.data

    assert hub_free_thrid(C([b"5 (X-GM-THRID 1777000000000000001 UID 5)"])) == "1777000000000000001"
    assert hub_free_thrid(C([(b"5 (X-GM-THRID 42 UID 5 BODY[] {3}", b"abc"), b")"])) == "42"
    assert hub_free_thrid(C([b"5 (UID 5)"])) == ""


def hub_free_thrid(conn):
    from engine import auto_negotiator as an
    return an.gmail_thread_id(conn, 5)


def test_one_history_has_its_own_limit_inside_the_pass_budget(hub, monkeypatch):
    _gmail_imap(hub, monkeypatch)
    seen = []
    orig = hub.an.GmailIO._thread_folder

    def spy(self, conn, acct, mailbox, label, inb_, deadline, *a, **kw):
        seen.append(deadline)
        return orig(self, conn, acct, mailbox, label, inb_, deadline, *a, **kw)

    monkeypatch.setattr(hub.an.GmailIO, "_thread_folder", spy)
    io = hub.an.GmailIO()
    before = time.monotonic()
    io.thread_messages("primary", _long_thread(hub))                   # the first history: no pass budget, but its own limit
    assert seen and all(d is not None and d <= before + hub.an.THREAD_SECONDS + 1 for d in seen)


def test_messages_deferred_on_earlier_passes_go_after_the_ones_not_yet_tried(hub):
    an = hub.an
    early = SimpleNamespace(message_id="<a@x>", date=1)
    late = SimpleNamespace(message_id="<b@x>", date=2)
    st: dict = {}
    assert [m.message_id for m in an.pass_order([late, early], "pool8", st)] == ["<a@x>", "<b@x>"]
    an.record_deferred(st, {("pool8", "<a@x>")}, done=set())
    assert st["history_deferred"] == {"pool8|<a@x>": 1}
    assert [m.message_id for m in an.pass_order([late, early], "pool8", st)] == ["<b@x>", "<a@x>"]
    an.record_deferred(st, set(), done={"<a@x>"})                    # handled since: the count is cleared
    assert st["history_deferred"] == {}


def test_the_old_order_is_kept_when_the_switch_is_off(hub, monkeypatch):
    monkeypatch.setattr(hub.an, "DEFER_LAST", False)
    early = SimpleNamespace(message_id="<a@x>", date=1)
    late = SimpleNamespace(message_id="<b@x>", date=2)
    st = {"history_deferred": {"pool8|<a@x>": 5}}
    assert [m.message_id for m in hub.an.pass_order([late, early], "pool8", st)] == ["<a@x>", "<b@x>"]
