"""v8.2.4: a reply-engine pass has a hard wall-clock limit, and a pass past it is taken over by the next one.

Dec 17, 2:04 PM ET: one `mail_hub.py --auto-run` pass hung and kept data/overnight_drops/.auto_negotiator.lock; every later pass printed
"another pass is running" and skipped, so agent replies sat unread for 30+ minutes. Old code: no limit, no takeover (these tests fail on it).
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import mail_hub  # noqa: E402


class _NA:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.logs: list[str] = []

    def ownership_block(self):
        return None

    def now_et(self):
        from datetime import datetime, timezone
        return datetime(2026, 12, 17, 19, 0, tzinfo=timezone.utc)

    def log(self, msg):
        self.logs.append(msg)

    def file_lock(self, name, timeout=20.0):
        import contextlib

        @contextlib.contextmanager
        def cm():
            fh = open(self.tmp / f".{name}.lock", "a+")
            deadline = time.monotonic() + timeout
            try:
                while True:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() > deadline:
                            raise TimeoutError(name)
                        time.sleep(0.02)
                yield
            finally:
                fh.close()
        return cm()

    def load_state(self):
        return {}

    def load_queue(self):
        return []

    def load_partner_queue(self):
        return []


class _Args:
    sweep = False
    days = 7


def test_a_hung_pass_stops_at_its_limit_and_releases_the_lock(tmp_path, monkeypatch, capsys):
    na = _NA(tmp_path)
    monkeypatch.setattr(mail_hub, "_na", lambda: na)
    monkeypatch.setattr(mail_hub, "PASS_LIMIT_SECONDS", 1)
    monkeypatch.setattr(mail_hub.an, "GmailIO", lambda: object())

    def hang(*_a, **_k):
        time.sleep(30)                                           # a socket read with no timeout, in effect
        raise AssertionError("the pass was not stopped")

    monkeypatch.setattr(mail_hub.an, "run_once", hang)
    started = time.monotonic()
    assert mail_hub.cmd_auto_run(_Args()) == 0
    assert time.monotonic() - started < 10
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"stopped": "pass_limit", "limit_seconds": 1}
    assert any("limit" in m for m in na.logs)
    fh = open(tmp_path / ".auto_negotiator.lock", "a+")       # the lock is free for the next pass
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fh.close()
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0         # the timer is disarmed


def test_a_normal_pass_is_not_touched_by_the_limit(tmp_path, monkeypatch, capsys):
    na = _NA(tmp_path)
    monkeypatch.setattr(mail_hub, "_na", lambda: na)
    monkeypatch.setattr(mail_hub.an, "GmailIO", lambda: object())
    monkeypatch.setattr(mail_hub.an, "run_once", lambda *a, **k: {"read": 3, "matched": 1})
    assert mail_hub.cmd_auto_run(_Args()) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"read": 3, "matched": 1}
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_only_holders_past_the_limit_are_taken_over():
    ended = []
    got = mail_hub.take_over_stale(600, procs=[(11, 100.0), (12, 661.0), (13, 5000.0)], end=lambda pid: ended.append(pid) or True)
    assert got == [12, 13] and ended == [12, 13]
    assert mail_hub.take_over_stale(600, procs=[(11, 650.0)], end=lambda pid: True) == []     # inside the grace period


def test_a_stale_holder_is_taken_over_and_the_new_pass_runs(tmp_path, monkeypatch, capsys):
    na = _NA(tmp_path)
    monkeypatch.setattr(mail_hub, "_na", lambda: na)
    monkeypatch.setattr(mail_hub.an, "GmailIO", lambda: object())
    monkeypatch.setattr(mail_hub.an, "run_once", lambda *a, **k: {"read": 1})
    holder = open(tmp_path / ".auto_negotiator.lock", "a+")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def end(pid):
        holder.close()                                           # the hung process dies; the kernel frees its lock
        return True

    monkeypatch.setattr(mail_hub, "pass_processes", lambda: [(4242, mail_hub.SWEEP_LIMIT_SECONDS + 3600.0)])
    monkeypatch.setattr(mail_hub, "_end_process", end)
    assert mail_hub.cmd_auto_run(_Args()) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"read": 1}
    assert any("took over" in m and "4242" in m for m in na.logs)


def test_a_young_holder_still_means_skip(tmp_path, monkeypatch, capsys):
    na = _NA(tmp_path)
    monkeypatch.setattr(mail_hub, "_na", lambda: na)
    holder = open(tmp_path / ".auto_negotiator.lock", "a+")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(mail_hub, "pass_processes", lambda: [(4242, 30.0)])
    monkeypatch.setattr(mail_hub, "_end_process", lambda pid: pytest.fail("a running pass was killed"))
    try:
        assert mail_hub.cmd_auto_run(_Args()) == 0
    finally:
        holder.close()
    assert json.loads(capsys.readouterr().out.strip()) == {"skipped": "another pass is running"}


@pytest.mark.skipif(not Path("/proc/stat").exists(), reason="Linux /proc")
def test_pass_processes_finds_a_real_auto_run_process_and_its_age(tmp_path):
    fake = tmp_path / "mail_hub.py"
    fake.write_text("import time\ntime.sleep(30)\n")
    proc = subprocess.Popen([sys.executable, str(fake), "--auto-run"], start_new_session=True)
    try:
        time.sleep(0.5)
        found = dict(mail_hub.pass_processes())
        assert proc.pid in found and 0 <= found[proc.pid] < 20
        assert mail_hub._end_process(proc.pid, wait=5)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_finished_pass_exits_even_with_a_hung_worker_thread(tmp_path):
    """The fetch pool is shut down with wait=False; a worker stuck on a socket used to keep the finished process (and its log handle) alive."""
    script = tmp_path / "run.py"
    script.write_text(textwrap.dedent("""
        import threading, time
        import mail_hub
        def fake_main(argv=None):
            threading.Thread(target=time.sleep, args=(60,)).start()   # non-daemon, like a hung pool worker
            print("done", flush=True)
            return 0
        mail_hub.main = fake_main
        raise SystemExit(mail_hub.run_cli(["--auto-run"]))
    """))
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'scripts'}{os.pathsep}{ROOT}"}
    started = time.monotonic()
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30, env=env)
    assert out.stdout.strip() == "done" and out.returncode == 0
    assert time.monotonic() - started < 20


# -- thread history: bounded reads (the stuck pass spent 15+ minutes downloading the Hamilton contract thread, attachments and all) ---------
from email.message import EmailMessage  # noqa: E402

from test_ai_negotiator import MON_10  # noqa: E402
from test_auto_negotiator import hub, inb  # noqa: E402,F401


def _thread_imap(hub, monkeypatch, *, uids=b"1"):
    agent, operator = "agent@brokerage.example.com", "operator@example.com"

    def raw(mid, sender, recipient):
        msg = EmailMessage()
        msg["Message-ID"], msg["From"], msg["To"], msg["Subject"] = mid, sender, recipient, "14 Example St"
        msg["Date"] = MON_10
        msg.set_content("Written reply")
        return msg.as_bytes()

    folders = {"INBOX": raw("<i@example.com>", agent, operator), "Sent": raw("<s@example.com>", operator, agent),
               "Spam": raw("<p@example.com>", agent, operator)}
    calls = {"logins": 0, "fetch_specs": []}

    class IMAP:
        def select(self, folder, *, readonly):
            assert readonly
            self.folder = folder.strip('"')
            return "OK", [b""]

        def uid(self, op, *args):
            if op == "search":
                return "OK", [uids]
            calls["fetch_specs"].append(args[1])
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


def test_thread_history_reads_each_message_only_up_to_the_byte_cap_on_one_connection(hub, monkeypatch):
    calls = _thread_imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    msg = inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary")
    history = io.thread_messages("primary", msg)
    assert {m.message_id for m in history} >= {"<i@example.com>", "<s@example.com>", "<p@example.com>"}
    assert calls["fetch_specs"] and all(spec == f"(BODY.PEEK[]<0.{hub.an.THREAD_FETCH_BYTES}>)" for spec in calls["fetch_specs"])
    assert calls["logins"] == 1                                    # was one login per folder (3)
    assert not io.thread_errors


def test_a_spent_history_budget_defers_the_message_instead_of_reading_on(hub, monkeypatch):
    calls = _thread_imap(hub, monkeypatch)
    io = hub.an.GmailIO()
    io.history_deadline = time.monotonic() - 1                      # the pass already used its history time
    io.history_done = 1                                             # v8.2.5: the budget binds only after one history finished
    msg = inb(hub, "Thanks", subject="Re: 14 Example St", mailbox="primary")
    assert io.thread_messages("primary", msg) == [msg]
    assert ("primary", msg.message_id) in io.thread_errors          # run_once retries it on the next pass
    assert calls["fetch_specs"] == [] and calls["logins"] == 0
    io.history_deadline = time.monotonic() + 60                     # a partial history is never cached
    assert len(io.thread_messages("primary", msg)) > 1
