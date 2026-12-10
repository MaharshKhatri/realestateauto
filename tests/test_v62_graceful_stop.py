"""v6.2 step 4: SIGTERM never cuts a send in half. A real subprocess is stopped mid-SMTP (it finishes, the outbox row is settled, it exits 0 within
20 s, no AMBIGUOUS / PENDING row) and while idle (it leaves at once). Invented addresses; no network."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHILD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {scripts!r}); sys.path.insert(0, {root!r})
    import national_autopilot as na
    na.install_stop_handler()
    now = na.now_et()
    mode = sys.argv[1]
    if mode == "send":
        intent = na.outbox_add(message_id="<t1@example.com>", mailbox="pool1", recipient="pat@brokerage.example.com", kind="cold", now=now)
        from email.message import EmailMessage
        class SlowSMTP:                        # the real send_smtp, a fake Gmail server
            def __init__(self, *a, **k): pass
            def login(self, *a): pass
            def send_message(self, msg):
                print("IN_SMTP", flush=True)
                time.sleep(3)                  # the SIGTERM lands here
            def quit(self): pass
        na.smtplib.SMTP_SSL = SlowSMTP
        msg = EmailMessage(); msg["To"] = "pat@brokerage.example.com"; msg["From"] = "me@example.com"; msg["Subject"] = "t"
        msg.set_content("hello")
        na.send_smtp(msg)
        na.outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT")
        print("SETTLED", flush=True)
    print("IDLE", flush=True)
    while not na.STOP.is_set():                # the daemon's own wait
        na.STOP.wait(60)
    print("LEFT_LOOP", flush=True)
""")


def _run(tmp_path, mode):
    env = {**os.environ, "NATIONAL_AUTOPILOT_DROPS": str(tmp_path), "NATIONAL_AUTOPILOT_STATE_DIR": str(tmp_path / "desk"),
           "PYTHONUNBUFFERED": "1", "SMTP_USER": "me@example.com", "SMTP_APP_PASSWORD": "abcdabcdabcdabcd"}
    code = CHILD.format(scripts=str(ROOT / "scripts"), root=str(ROOT))
    p = subprocess.Popen([sys.executable, "-c", code, mode], cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wanted = "IN_SMTP" if mode == "send" else "IDLE"
    lines = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        line = p.stdout.readline()
        if not line:
            break
        lines.append(line.strip())
        if line.strip() == wanted:
            break
    assert wanted in lines, (lines, p.stderr.read() if p.poll() is not None else "")
    t0 = time.monotonic()
    p.send_signal(signal.SIGTERM)
    out, err = p.communicate(timeout=25)
    took = time.monotonic() - t0
    return p.returncode, lines + out.split(), took, err


def test_sigterm_mid_send_settles_the_send_and_exits_cleanly(tmp_path):
    rc, lines, took, err = _run(tmp_path, "send")
    assert rc == 0, err
    assert "SETTLED" in lines and took < 20
    rows = json.loads((tmp_path / "outbox.json").read_text())
    items = rows.get("intents", rows) if isinstance(rows, dict) else rows
    statuses = [r["status"] for r in (items.values() if isinstance(items, dict) else items)]
    assert statuses == ["CONFIRMED_SENT"]
    assert not any(s in ("AMBIGUOUS_PENDING", "PENDING_SEND") for s in statuses)


def test_sigterm_while_idle_leaves_at_once(tmp_path):
    rc, lines, took, err = _run(tmp_path, "idle")
    assert rc == 0, err
    assert took < 5


def test_the_loops_wait_on_the_stop_event():
    import inspect
    sys.path.insert(0, str(ROOT / "scripts"))
    import national_autopilot as na
    assert "STOP.wait" in inspect.getsource(na.run_forever) and "not STOP.is_set()" in inspect.getsource(na.run_forever)
    assert "STOP.is_set()" in inspect.getsource(na.drain_sends)
    from engine import sms_gateway, sms_transport
    assert "SHUTDOWN.set()" in inspect.getsource(sms_gateway.create_app) and sms_transport._live_tick.__kwdefaults__["sleep"] is sms_transport._interruptible_sleep
