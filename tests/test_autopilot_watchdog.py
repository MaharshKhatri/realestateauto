"""The independent watchdog (scripts/autopilot_watchdog.py): the sender's own checks live inside the daemon and cannot fire once it is not
running (2026-11-24/25: ~20 hours with nothing sent and nothing said). Everything here is pure: no launchctl, no mail, no network."""
from __future__ import annotations

import plistlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import autopilot_watchdog as wd  # noqa: E402

NOW = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)                  # Fri 10:00 AM ET: inside the poll window
NIGHT = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc)                  # Fri 12:00 AM ET: outside it


def probes(**kw) -> wd.Probes:
    p = wd.Probes(daemon=wd.Daemon(intent=True, loaded=True, running=True, pid=123), last_poll=NOW - timedelta(minutes=3),
                  power=wd.Power("ac", 80, True), disk_gb=50.0, dns_ok=True)
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def keys(p: wd.Probes, now=NOW, st=None) -> list[str]:
    return [x.key for x in wd.decide(p, now, st if st is not None else {})]


def test_a_healthy_sender_has_no_problems():
    assert keys(probes()) == []


def test_intent_off_is_silent_even_when_everything_else_is_wrong():
    """`.plist.disabled` = a planned pause: no alert and no repair, however low the battery or disk."""
    p = probes(daemon=wd.Daemon(intent=False), disk_gb=0.5, power=wd.Power("battery", 5, False), dns_ok=False, last_poll=None)
    assert keys(p, st={"dns_fail": 10}) == []


def test_enabled_but_not_loaded_is_the_nov_24_failure_and_heals_by_bootstrap():
    p = probes(daemon=wd.Daemon(intent=True, loaded=False))
    got = wd.decide(p, NOW, {})
    assert [x.key for x in got] == ["daemon-not-loaded"] and got[0].heal == "bootstrap"


def test_loaded_without_a_process_heals_by_kickstart():
    got = wd.decide(probes(daemon=wd.Daemon(intent=True, loaded=True, running=False)), NOW, {})
    assert [x.key for x in got] == ["daemon-not-running"] and got[0].heal == "kickstart"


def test_a_running_but_silent_sender_is_hung_only_inside_the_poll_window():
    stale = NOW - timedelta(minutes=40)
    assert keys(probes(last_poll=stale)) == ["daemon-hung"]
    assert keys(probes(last_poll=NOW - timedelta(minutes=20))) == []                       # 20 min < 25: one slow poll is not a hang
    assert keys(probes(last_poll=NIGHT - timedelta(hours=8)), now=NIGHT) == []              # nobody polls at midnight: not a problem
    assert keys(probes(last_poll=None)) == ["daemon-hung"]


def test_network_down_needs_three_checks_in_a_row_and_resets_on_success():
    st: dict = {}
    for _ in range(2):
        assert "network-down" not in keys(probes(dns_ok=False), st=st)
    assert "network-down" in keys(probes(dns_ok=False), st=st)
    assert "network-down" not in keys(probes(dns_ok=True), st=st) and st["dns_fail"] == 0


def test_power_problems_name_the_real_causes():
    assert "on-battery" in keys(probes(power=wd.Power("battery", 90, False)))              # caffeinate -s is AC-only
    assert "on-battery" not in keys(probes(power=wd.Power("battery", 90, False)), now=NIGHT)
    assert "battery-low" in keys(probes(power=wd.Power("ac", 19, False)))                  # Nov 25: AC attached, "not charging", 19%
    assert "battery-low" not in keys(probes(power=wd.Power("ac", 19, True)))               # low but charging is fine
    assert "disk-low" in keys(probes(disk_gb=1.2))


def test_a_long_gap_between_runs_says_the_mac_was_asleep():
    st = {"last_run": wd.iso(NOW - timedelta(hours=4, minutes=12))}
    got = wd.decide(probes(), NOW, st)
    assert [x.key for x in got] == ["mac-was-asleep"] and "4.2 hours" in got[0].text
    assert keys(probes(), st={"last_run": wd.iso(NOW - timedelta(minutes=11))}) == []
    assert keys(probes(daemon=wd.Daemon(intent=False)), st={"last_run": wd.iso(NOW - timedelta(hours=9))}) == []   # paused on purpose: no noise


def test_parsers_read_the_real_command_output():
    assert wd.parse_launchctl_print("gui/502/x = {\n\tstate = running\n\tpid = 640\n}") == (True, 640)
    assert wd.parse_launchctl_print("\tstate = waiting\n") == (False, None)
    ac = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=7143523)\t19%; AC attached; not charging present: true"
    p = wd.parse_pmset_batt(ac)
    assert (p.source, p.pct, p.charging) == ("ac", 19, False)
    p = wd.parse_pmset_batt("Now drawing from 'Battery Power'\n -InternalBattery-0\t59%; discharging; 3:10 remaining present: true")
    assert (p.source, p.pct, p.charging) == ("battery", 59, None)
    assert wd.parse_pmset_batt("Now drawing from 'AC Power'\n -InternalBattery-0\t22%; charging; 4:00 remaining").charging is True


def test_one_mail_per_problem_per_three_hours_then_an_all_clear():
    st: dict = {}
    bad = probes(daemon=wd.Daemon(intent=True, loaded=False))
    sent = []
    r1 = wd.run_check(NOW, bad, st, send=lambda s, b: sent.append((s, b)))
    assert r1["mails"] and "daemon-not-loaded" in sent[0][0] and r1["healed"] is None          # no --heal: it only reports
    r2 = wd.run_check(NOW + timedelta(minutes=10), bad, st, send=lambda s, b: sent.append((s, b)))
    assert r2["mails"] == [] and len(sent) == 1                                                  # not again within 3 hours
    r3 = wd.run_check(NOW + timedelta(hours=3, minutes=1), bad, st, send=lambda s, b: sent.append((s, b)))
    assert len(r3["mails"]) == 1 and len(sent) == 2                                              # repeats after 3 hours
    later = NOW + timedelta(hours=3, minutes=11)
    r4 = wd.run_check(later, probes(last_poll=later - timedelta(minutes=2)), st, send=lambda s, b: sent.append((s, b)))
    assert r4["mails"] == ["[AUTOPILOT-WATCHDOG] all clear"]


def test_the_daily_ok_mail_goes_once_a_day_after_8_am_and_only_when_enabled():
    st: dict = {}
    sent = []
    wd.run_check(NOW, probes(), st, send=lambda s, b: sent.append(s))
    wd.run_check(NOW + timedelta(minutes=10), probes(), st, send=lambda s, b: sent.append(s))
    assert [s for s in sent if "OK" in s] == ["[AUTOPILOT-WATCHDOG] OK 2026-11-27"]
    off = []
    wd.run_check(NOW, probes(daemon=wd.Daemon(intent=False)), {}, send=lambda s, b: off.append(s))
    assert off == []                                                                              # paused on purpose: no heartbeat mail either
    early = []
    wd.run_check(datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc), probes(last_poll=None), {}, send=lambda s, b: early.append(s))
    assert not any("OK" in s for s in early)                                                      # 6 AM ET: before the first check of the day


def test_dry_run_sends_nothing_repairs_nothing_and_writes_no_state():
    st: dict = {}
    calls = []
    r = wd.run_check(NOW, probes(daemon=wd.Daemon(intent=True, loaded=False)), st, dry_run=True, do_heal=True,
                     send=lambda s, b: calls.append("mail"), run=lambda c: calls.append(c))
    assert r["mails"] and calls == [] and r["healed"] is None and "last_run" not in st


def test_heal_runs_launchctl_at_most_every_30_minutes():
    ran = []
    st: dict = {}
    bad = probes(daemon=wd.Daemon(intent=True, loaded=False))
    ok = subprocess.CompletedProcess([], 0, "", "")

    def run(cmd):
        ran.append(cmd)
        return ok
    r1 = wd.run_check(NOW, bad, st, do_heal=True, send=lambda s, b: None, run=run)
    assert r1["healed"] == "bootstrap: ok" and ran[0][:2] == ["launchctl", "bootstrap"] and ran[0][-1].endswith("com.maharsh.wholesale.plist")
    wd.run_check(NOW + timedelta(minutes=10), bad, st, do_heal=True, send=lambda s, b: None, run=run)
    assert len(ran) == 1                                                                          # a crash loop never turns into a launchctl loop
    wd.run_check(NOW + timedelta(minutes=31), bad, st, do_heal=True, send=lambda s, b: None, run=run)
    assert len(ran) == 2


def test_a_failing_alert_mail_never_crashes_the_check_and_is_retried_next_run():
    st: dict = {}
    bad = probes(disk_gb=1.0)

    def boom(s, b):
        raise OSError("network is down")
    r = wd.run_check(NOW, bad, st, send=boom)
    assert r["mail_error"] == "OSError" and "disk-low" not in st.get("alerts", {})              # forgotten, so the next run mails it again
    got = []
    r2 = wd.run_check(NOW + timedelta(minutes=10), bad, st, send=lambda s, b: got.append(s))
    assert got and "disk-low" in got[0]


def test_enable_and_disable_rename_and_load_in_the_right_order(tmp_path):
    agents = tmp_path
    for label in (wd.SENDER_LABEL, wd.WATCHDOG_LABEL):
        (agents / f"{label}.plist.disabled").write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/usr/bin/true"]}))
    ran = []

    def run(cmd):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if cmd[1] == "print" else 0, "", "")           # nothing is loaded yet
    steps = wd.set_enabled(True, agents=agents, run=run)
    assert (agents / f"{wd.SENDER_LABEL}.plist").exists() and not (agents / f"{wd.SENDER_LABEL}.plist.disabled").exists()
    boots = [c for c in ran if c[1] == "bootstrap"]
    assert [Path(c[-1]).name for c in boots] == [f"{wd.SENDER_LABEL}.plist", f"{wd.WATCHDOG_LABEL}.plist"]   # the sender first, then its watchdog
    assert any("rename" in s for s in steps)
    ran.clear()
    wd.set_enabled(False, agents=agents, run=run)
    assert (agents / f"{wd.SENDER_LABEL}.plist.disabled").exists() and not (agents / f"{wd.SENDER_LABEL}.plist").exists()
    assert [c[1] for c in ran] == ["bootout", "bootout"]


def test_enable_dry_run_changes_nothing_and_skips_a_loaded_service(tmp_path):
    (tmp_path / f"{wd.SENDER_LABEL}.plist.disabled").write_bytes(plistlib.dumps({"Label": wd.SENDER_LABEL}))
    steps = wd.set_enabled(True, dry_run=True, agents=tmp_path, run=lambda c: pytest.fail("dry run must run nothing"))
    assert (tmp_path / f"{wd.SENDER_LABEL}.plist.disabled").exists() and not (tmp_path / f"{wd.SENDER_LABEL}.plist").exists()
    assert any("bootstrap" in s for s in steps)
    live = tmp_path / f"{wd.WATCHDOG_LABEL}.plist"
    live.write_bytes(plistlib.dumps({"Label": wd.WATCHDOG_LABEL}))
    ran = []
    wd.set_enabled(True, agents=tmp_path, run=lambda c: (ran.append(c), subprocess.CompletedProcess(c, 0, "", ""))[1])
    assert not any(c[1] == "bootstrap" for c in ran)                                              # already loaded (print returned 0): not bootstrapped twice


def test_an_invalid_plist_is_never_loaded(tmp_path):
    (tmp_path / f"{wd.SENDER_LABEL}.plist.disabled").write_text("not a plist")
    ran = []
    steps = wd.set_enabled(True, agents=tmp_path, run=lambda c: (ran.append(c), subprocess.CompletedProcess(c, 1, "", ""))[1])
    assert any("INVALID" in s for s in steps) and not any(c[1] == "bootstrap" and wd.SENDER_LABEL in c[-1] for c in ran)


def test_the_watchdog_plist_runs_ten_minute_checks_and_the_installer_writes_it_disabled(tmp_path):
    p = wd.watchdog_plist()
    assert p["StartInterval"] == 600 and p["RunAtLoad"] is True and "KeepAlive" not in p and p["ProgramArguments"][-2:] == ["--check", "--heal"]
    off = wd.install_watchdog_plist(tmp_path)
    assert off.name == f"{wd.WATCHDOG_LABEL}.plist.disabled" and off.exists()
    assert plistlib.loads(off.read_bytes())["Label"] == wd.WATCHDOG_LABEL
    assert wd.install_watchdog_plist(tmp_path) == off                                             # idempotent


def test_the_watchdog_imports_nothing_from_the_sender():
    src = (ROOT / "scripts" / "autopilot_watchdog.py").read_text()
    code = [ln for ln in src.splitlines() if ln.startswith(("import ", "from ")) or ln.strip().startswith(("from core", "from engine", "import national"))]
    assert not any("national_autopilot" in ln for ln in code)
    engine_imports = {name.strip() for ln in code if "from engine" in ln for name in ln.split("import", 1)[1].split("#")[0].split(" as ")[0].split(",")}
    assert engine_imports <= {"push_notify", "telemetry"}, engine_imports          # leaf modules only (stdlib + core): a sender bug can't take the watchdog down


def test_the_network_probe_is_a_real_tls_handshake_to_gmail_not_just_dns(monkeypatch):
    """2026-11-26: DNS and HTTPS worked while every Gmail mail port dropped the connection at the TLS handshake."""
    import socket as _s
    calls = []

    class Raw:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Ctx:
        def wrap_socket(self, raw, server_hostname=None):
            calls.append(server_hostname)
            raise OSError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
    monkeypatch.setattr(_s, "create_connection", lambda addr, timeout=None: Raw())
    from core import mail
    monkeypatch.setattr(mail, "ssl_context", lambda: Ctx())
    assert wd.probe_dns() is False and calls == ["imap.gmail.com"]                       # DNS would have said "fine"
    monkeypatch.setattr(_s, "getaddrinfo", lambda *a, **k: [("x",)])
    assert wd.probe_dns() is False


def test_three_failed_mail_port_checks_raise_the_network_alert_with_the_real_reason():
    st: dict = {}
    for _ in range(2):
        wd.decide(probes(dns_ok=False), NOW, st)
    got = wd.decide(probes(dns_ok=False), NOW, st)
    assert [p.key for p in got] == ["network-down"] and "TLS connection to Gmail's mail server" in got[0].text and "web pages may still load" in got[0].text
