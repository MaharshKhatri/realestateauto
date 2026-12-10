"""Tests for the 24/7 cloud deployment package (deploy/): shell syntax, systemd units, the Linux watchdog's decisions, the Mac -> VM sync order
(with fake ssh / rsync / launchctl / pgrep on PATH and a scratch HOME), the Apps Script fallback's pure helpers, the dependency list, and a secrets scan.

Nothing here sends e-mail, contacts a server, loads a launchd job or reads .env / data/.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
SETUP = DEPLOY / "gcp_vm_setup.sh"
SHIM = DEPLOY / "gcp_e2_micro_setup.sh"
SYNC = DEPLOY / "sync_to_cloud.sh"
SYSTEMD = DEPLOY / "systemd"
GS = DEPLOY / "apps_script_fallback.gs"
BASH = shutil.which("bash") or "/bin/bash"


# -- helpers -------------------------------------------------------------------------------------------------------------------------------------
def load_watchdog():
    spec = importlib.util.spec_from_file_location("cloud_watchdog_under_test", DEPLOY / "cloud_watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                      # @dataclass with string annotations looks the module up here
    spec.loader.exec_module(mod)
    return mod


def parse_unit(path: Path) -> list[tuple[str, str, str]]:
    """[(section, key, value)] keeping duplicate keys (ConditionPathExists appears several times)."""
    out, section = [], ""
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, _, value = line.partition("=")
        out.append((section, key.strip(), value.strip()))
    return out


def values(unit: list[tuple[str, str, str]], key: str, section: str | None = None) -> list[str]:
    return [v for s, k, v in unit if k == key and (section is None or s == section)]


# -- (a) shell syntax ----------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("script", [SETUP, SYNC, SHIM], ids=lambda p: p.name)
def test_shell_scripts_pass_bash_n(script):
    res = subprocess.run([BASH, "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("script", [SETUP, SYNC, SHIM], ids=lambda p: p.name)
def test_shell_scripts_pass_shellcheck_when_installed(script):
    sc = shutil.which("shellcheck")
    if not sc:
        pytest.skip("shellcheck is not installed here (only bash -n was run)")
    res = subprocess.run([sc, "-S", "warning", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout


def test_setup_script_help_and_unknown_option():
    ok = subprocess.run([BASH, str(SETUP), "--help"], capture_output=True, text=True)
    assert ok.returncode == 0 and "--check" in ok.stdout and "--force" in ok.stdout
    bad = subprocess.run([BASH, str(SETUP), "--bogus"], capture_output=True, text=True)
    assert bad.returncode == 2


def test_setup_script_content_guards():
    text = SETUP.read_text()
    for needle in ("python3-venv", "python3-pip", "git", "rsync", "ca-certificates", "tzdata", "America/New_York", "/swapfile", "SWAP_SIZE_GB=2", "vm.swappiness=10",
                   "--no-cache-dir", "deploy/requirements-cloud.txt", "chmod 600", "data/overnight_drops data/brain data/sniper logs", "imap.gmail.com", "smtp.gmail.com",
                   "daemon-reload", "enable", "data/MAC_ACTIVE", "--force", "--check", "git -C \"$REPO_DIR\" pull -q --ff-only", "github.com/MaharshKhatri/realestateauto.git",
                   "@USER@", "@HOME@", "visudo -cf", "python3.12", "unattended-upgrades", "adduser --disabled-password", "timedatectl", "e2-medium", "evaluate_gmail",
                   "Ubuntu 24.04", "authorized_keys"):
        assert needle in text, needle
    assert "set -euo pipefail" in text
    # the Gmail test is a handshake only: no login, no send
    assert ".login(" not in text and "sendmail" not in text and "send_message" not in text
    # a refused start must leave the sender enabled-but-not-started
    assert 'sender_now=""' in text and "REFUSING to start the sender" in text
    # nothing is enabled when Gmail's ports are not usable, and unattended upgrades are never switched off
    assert "REFUSING to enable any service" in text and "unattended-upgrades" in text and "Unattended-Upgrade \"0\"" not in text and "disable --now unattended" not in text
    assert "e2-micro" not in text


# -- (b) systemd units ---------------------------------------------------------------------------------------------------------------------------
def test_autopilot_unit_directives():
    u = parse_unit(SYSTEMD / "wholesale-autopilot.service")
    assert values(u, "Restart") == ["on-failure"]
    assert values(u, "RestartSec") == ["15"]
    assert values(u, "WorkingDirectory") == ["@HOME@/realestateauto"]
    assert values(u, "User") == ["@USER@"]
    assert values(u, "MemoryMax") == ["2G"]            # e2-medium: 4 GB of RAM
    assert values(u, "Nice") == ["5"]
    env = values(u, "Environment")
    assert "TZ=America/New_York" in env and "PYTHONUNBUFFERED=1" in env
    (exec_start,) = values(u, "ExecStart")
    assert "@HOME@/realestateauto/.venv/bin/python @HOME@/realestateauto/scripts/national_autopilot.py --daemon" in exec_start
    assert "tee -a @HOME@/realestateauto/logs/national_autopilot.log" in exec_start
    # v6.2 step 4: bash execs python, so python is the main PID (SIGTERM reaches it under KillMode=mixed) and the exit status is python's
    assert "exec @HOME@/realestateauto/.venv/bin/python" in exec_start and "pipefail" not in exec_start
    assert values(u, "KillMode") == ["mixed"] and values(u, "TimeoutStopSec") == ["90"]
    sms = parse_unit(SYSTEMD / "autonomous-sms.service")
    assert values(sms, "KillMode") == ["mixed"] and values(sms, "TimeoutStopSec") == ["90"]
    assert "--timeout-graceful-shutdown 20" in values(sms, "ExecStart")[0]
    cond = values(u, "ConditionPathExists", "Unit")
    assert "!@HOME@/realestateauto/data/MAC_ACTIVE" in cond, "the Mac marker must block the unit"
    assert "@HOME@/realestateauto/data/CLOUD_ACTIVE" in cond
    assert "@HOME@/realestateauto/data/overnight_drops/national_send_state.json" in cond, "no state = no sender"
    assert values(u, "WantedBy", "Install") == ["multi-user.target"]
    assert values(u, "StartLimitIntervalSec") == ["600"]
    assert values(u, "StartLimitBurst") == ["3"]
    pre = values(u, "ExecStartPre", "Service")
    assert len(pre) == 1 and "data/MAC_ACTIVE" in pre[0] and "exit 1" in pre[0], "a start-time lock must refuse loudly while the Mac's marker exists"


def test_watchdog_and_brain_units_and_timers():
    wd = parse_unit(SYSTEMD / "wholesale-watchdog.service")
    assert values(wd, "Type") == ["oneshot"]
    assert values(wd, "WorkingDirectory") == ["@HOME@/realestateauto"]
    assert values(wd, "ExecStart") == ["@HOME@/realestateauto/.venv/bin/python @HOME@/realestateauto/deploy/cloud_watchdog.py --check --heal"]
    wt = parse_unit(SYSTEMD / "wholesale-watchdog.timer")
    assert values(wt, "OnUnitActiveSec") == ["10min"] and values(wt, "Unit") == ["wholesale-watchdog.service"]
    assert values(wt, "WantedBy", "Install") == ["timers.target"]
    br = parse_unit(SYSTEMD / "wholesale-brain.service")
    assert values(br, "Type") == ["oneshot"]
    assert values(br, "WorkingDirectory") == ["@HOME@/realestateauto"]
    assert values(br, "ExecStart") == ["@HOME@/realestateauto/.venv/bin/python @HOME@/realestateauto/scripts/autonomous_brain.py --tick"]
    assert "!@HOME@/realestateauto/data/MAC_ACTIVE" in values(br, "ConditionPathExists", "Unit")
    bt = parse_unit(SYSTEMD / "wholesale-brain.timer")
    assert values(bt, "OnUnitActiveSec") == ["15min"] and values(bt, "Unit") == ["wholesale-brain.service"]
    assert values(bt, "OnBootSec")


def test_units_point_at_files_and_flags_that_exist():
    assert (ROOT / "scripts" / "national_autopilot.py").exists() and (ROOT / "scripts" / "autonomous_brain.py").exists()
    assert (DEPLOY / "cloud_watchdog.py").exists()
    assert '"--daemon"' in (ROOT / "scripts" / "national_autopilot.py").read_text()
    assert '"--tick"' in (ROOT / "scripts" / "autonomous_brain.py").read_text()


def test_units_render_without_leftover_placeholders(tmp_path):
    for p in list(SYSTEMD.iterdir()) + [DEPLOY / "logrotate-wholesale", DEPLOY / "sudoers-wholesale"]:
        res = subprocess.run(["sed", "-e", "s|@USER@|operator|g", "-e", "s|@HOME@|/home/operator|g", str(p)], capture_output=True, text=True)
        assert res.returncode == 0
        assert "@USER@" not in res.stdout and "@HOME@" not in res.stdout, p.name
        assert "/home/operator" in res.stdout or p.suffix == ".timer" or p.name == "sudoers-wholesale", p.name
    sudoers = (DEPLOY / "sudoers-wholesale").read_text()
    assert "systemctl restart wholesale-autopilot.service" in sudoers and "ALL=(root) NOPASSWD:" in sudoers and "ALL=(ALL)" not in sudoers
    # the dedicated user may run exactly the commands sync_to_cloud.sh runs over ssh, nothing broader
    rules = [ln for ln in sudoers.splitlines() if ln.startswith("@USER@")]
    assert len(rules) == 4 and all(ln.split("NOPASSWD:")[1].strip().startswith("/usr/bin/systemctl ") for ln in rules)
    assert not any("ALL" in ln.split("NOPASSWD:")[1] or "*" in ln for ln in rules)
    sync_text = SYNC.read_text()
    for needle in ("sudo systemctl daemon-reload", "sudo systemctl start wholesale-autopilot.service wholesale-watchdog.timer wholesale-brain.timer",
                   "sudo systemctl stop wholesale-brain.timer wholesale-watchdog.timer wholesale-autopilot.service wholesale-brain.service wholesale-watchdog.service"):
        assert needle in sync_text, needle
        assert "/usr/bin/systemctl " + needle.split("systemctl ", 1)[1] in sudoers, needle      # sudoers matches the arguments literally, in this order


# -- (c) cloud_watchdog --------------------------------------------------------------------------------------------------------------------------
UTC = timezone.utc
NOON_ET = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)          # Monday 12:00 ET (EST)


def probes(wd, **kw):
    unit = wd.Unit(wanted=kw.pop("wanted", True), state=kw.pop("state", "active"), age_seconds=kw.pop("age", 3600.0))
    return wd.Probes(unit=unit, last_poll=kw.pop("last_poll", NOON_ET - timedelta(minutes=2)), **kw)


def test_poll_window_edges():
    wd = load_watchdog()
    assert not wd.in_poll_window(datetime(2026, 11, 30, 12, 59, tzinfo=UTC))   # 7:59 ET
    assert wd.in_poll_window(datetime(2026, 11, 30, 13, 0, tzinfo=UTC))        # 8:00 ET
    assert wd.in_poll_window(datetime(2026, 12, 1, 1, 59, tzinfo=UTC))         # 20:59 ET
    assert not wd.in_poll_window(datetime(2026, 12, 1, 2, 0, tzinfo=UTC))      # 21:00 ET


def test_decide_healthy_and_planned_pauses_are_silent():
    wd = load_watchdog()
    assert wd.decide(probes(wd), NOON_ET, {}) == []
    assert wd.decide(probes(wd, wanted=False, state="inactive"), NOON_ET, {}) == []          # not wanted: a planned pause
    assert wd.decide(probes(wd, wanted=False, state="inactive", mac_active=True), NOON_ET, {}) == []   # the Mac owns it: silent


def test_decide_dead_hung_and_grace():
    wd = load_watchdog()
    down = wd.decide(probes(wd, state="failed"), NOON_ET, {})
    assert [p.key for p in down] == ["service-down"] and down[0].heal == "restart"
    stale = NOON_ET - timedelta(minutes=30)
    hung = wd.decide(probes(wd, last_poll=stale), NOON_ET, {})
    assert [p.key for p in hung] == ["service-hung"] and hung[0].heal == "restart"
    assert wd.decide(probes(wd, last_poll=stale, age=120.0), NOON_ET, {}) == []             # just started: no poll yet is normal
    assert [p.key for p in wd.decide(probes(wd, last_poll=None), NOON_ET, {})] == ["service-hung"]
    night = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)                                         # 11 PM ET: the sender does not poll
    assert wd.decide(probes(wd, last_poll=night - timedelta(hours=5)), night, {}) == []
    edge = wd.decide(probes(wd, last_poll=NOON_ET - timedelta(minutes=wd.POLL_STALE_MINUTES - 1)), NOON_ET, {})
    assert edge == []


def test_decide_resources_network_and_double_owner():
    wd = load_watchdog()
    assert [p.key for p in wd.decide(probes(wd, disk_gb=2.0), NOON_ET, {})] == ["disk-low"]
    assert wd.decide(probes(wd, disk_gb=3.0), NOON_ET, {}) == []
    assert [p.key for p in wd.decide(probes(wd, available_mb=100.0), NOON_ET, {})] == ["memory-low"]
    st: dict = {}
    for i in range(wd.NET_FAILS_BEFORE_ALERT - 1):
        assert wd.decide(probes(wd, net_ok=False), NOON_ET, st) == [], f"alert too early at {i}"
    assert [p.key for p in wd.decide(probes(wd, net_ok=False), NOON_ET, st)] == ["network-down"]
    assert wd.decide(probes(wd), NOON_ET, st) == [] and st["net_fail"] == 0
    both = wd.decide(probes(wd, wanted=False, mac_active=True), NOON_ET, {})
    assert [p.key for p in both] == ["double-owner"] and both[0].heal is None


def test_mail_is_suppressed_for_three_hours_then_repeats_and_clears():
    wd = load_watchdog()
    st: dict = {}

    def at(t, **kw):
        pb = probes(wd, last_poll=t - timedelta(minutes=1), **kw)
        return pb, wd.plan_mail(wd.decide(pb, t, st), t, st, pb)

    _, first = at(NOON_ET, disk_gb=1.0)
    assert len(first) == 1 and first[0][0].startswith("[CLOUD-WATCHDOG]") and "disk-low" in first[0][0]
    assert at(NOON_ET + timedelta(minutes=10), disk_gb=1.0)[1] == []
    assert at(NOON_ET + timedelta(hours=3) - timedelta(minutes=1), disk_gb=1.0)[1] == []
    assert len(at(NOON_ET + timedelta(hours=3, minutes=1), disk_gb=1.0)[1]) == 1
    _, cleared = at(NOON_ET + timedelta(hours=3, minutes=11))
    assert [s for s, _ in cleared] == ["[CLOUD-WATCHDOG] all clear"]


def test_one_daily_ok_mail_after_8am_only():
    wd = load_watchdog()
    st: dict = {}
    pb = probes(wd)
    early = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)                                        # 7:00 ET
    assert wd.plan_mail([], early, st, pb) == []
    first = wd.plan_mail([], NOON_ET, st, pb)
    assert len(first) == 1 and first[0][0] == "[CLOUD-WATCHDOG] OK 2026-11-30"
    assert wd.plan_mail([], NOON_ET + timedelta(minutes=10), st, pb) == []
    assert len(wd.plan_mail([], NOON_ET + timedelta(days=1), st, pb)) == 1
    assert wd.plan_mail([], NOON_ET, {}, probes(wd, wanted=False)) == [], "no OK mail while the sender is not wanted on"


def test_run_check_dry_run_sends_nothing_and_changes_nothing():
    wd = load_watchdog()
    sent, ran = [], []
    st = {"alerts": {}, "open": []}
    before = json.dumps(st, sort_keys=True)
    rep = wd.run_check(NOON_ET, probes(wd, state="failed"), st, dry_run=True, do_heal=True, send=lambda s, b: sent.append(s), run=lambda c: ran.append(c))
    assert rep["problems"] == ["service-down"] and rep["mails"] and sent == [] and ran == []
    assert json.dumps(st, sort_keys=True) == before, "dry-run must not touch the state"
    assert rep["healed"] is None


def test_run_check_sends_to_operator_heals_at_most_every_30_minutes():
    wd = load_watchdog()
    sent, ran = [], []

    class Res:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd):
        ran.append(cmd)
        return Res()

    st: dict = {}
    pb = probes(wd, state="failed")
    r1 = wd.run_check(NOON_ET, pb, st, do_heal=True, send=lambda s, b: sent.append((s, b)), run=fake_run)
    assert r1["healed"] == "restart: ok" and len(ran) == 1 and "restart" in ran[0] and wd.SERVICE in ran[0]
    assert len(sent) == 1 and "Auto-repair attempted" in sent[0][1]
    r2 = wd.run_check(NOON_ET + timedelta(minutes=10), pb, st, do_heal=True, send=lambda s, b: sent.append((s, b)), run=fake_run)
    assert r2["healed"] is None and len(ran) == 1
    r3 = wd.run_check(NOON_ET + timedelta(minutes=31), pb, st, do_heal=True, send=lambda s, b: sent.append((s, b)), run=fake_run)
    assert r3["healed"] == "restart: ok" and len(ran) == 2


def test_failed_mail_is_retried_next_run():
    wd = load_watchdog()
    st: dict = {}
    pb = probes(wd, disk_gb=1.0)

    def boom(subject, body):
        raise OSError("smtp down")

    rep = wd.run_check(NOON_ET, pb, st, send=boom)
    assert rep["mail_error"] == "OSError"
    sent = []
    wd.run_check(NOON_ET + timedelta(minutes=10), pb, st, send=lambda s, b: sent.append(s))
    assert len(sent) == 1, "an alert that did not go out must be sent on the next run"


def test_status_and_check_dry_run_never_send_or_write(tmp_path, monkeypatch, capsys):
    wd = load_watchdog()

    def no_send(*a, **k):
        raise AssertionError("an e-mail was sent")

    monkeypatch.setattr(wd, "send_self", no_send)
    monkeypatch.setattr(wd, "collect", lambda: probes(wd, state="failed", disk_gb=1.0))
    monkeypatch.setattr(wd, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(wd, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(wd, "sh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a command ran")))
    assert wd.main(["--status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["service"] == "failed" and status["problems"] != "none"
    assert wd.main(["--check", "--dry-run", "--heal"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mails"] and out["healed"] is None
    assert not (tmp_path / "state.json").exists() and not (tmp_path / "logs").exists()


def test_status_text_does_not_bump_counters():
    wd = load_watchdog()
    st = {"net_fail": 1}
    wd.status_text(NOON_ET, probes(wd, net_ok=False), st)
    assert st == {"net_fail": 1}


def test_meminfo_and_unit_probe_with_fakes(tmp_path):
    wd = load_watchdog()
    assert wd.parse_meminfo("MemTotal: 1000 kB\nMemAvailable:  204800 kB\nSwapFree: 1024000 kB\n") == pytest.approx((204800 + 1024000) / 1024)

    class Res:
        def __init__(self, out):
            self.stdout, self.returncode, self.stderr = out, 0, ""

    answers = {"is-enabled": "enabled\n", "is-active": "inactive\n"}

    def fake_run(cmd):
        return Res(answers.get(cmd[1], ""))

    cloud, mac = tmp_path / "CLOUD_ACTIVE", tmp_path / "MAC_ACTIVE"
    assert not wd.probe_unit(fake_run, cloud, mac).wanted
    cloud.write_text("x")
    u = wd.probe_unit(fake_run, cloud, mac)
    assert u.wanted and u.state == "inactive"
    mac.write_text("x")
    assert not wd.probe_unit(fake_run, cloud, mac).wanted
    mac.unlink()
    answers["is-enabled"] = "disabled\n"
    assert not wd.probe_unit(fake_run, cloud, mac).wanted


def test_last_poll_probe_reads_the_senders_state_key(tmp_path):
    wd = load_watchdog()
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"poll": {"last_poll": "2026-11-30T16:58:00Z"}}))
    assert wd.probe_last_poll(p) == datetime(2026, 11, 30, 16, 58, tzinfo=UTC)
    assert wd.probe_last_poll(tmp_path / "missing.json") is None


# -- (d) sync_to_cloud.sh with fake ssh / rsync / launchctl / pgrep -------------------------------------------------------------------------------
LABELS = ("com.khatri.wholesale.national", "com.khatri.wholesale.watchdog", "com.khatri.wholesale.brain")


SENTINEL = "SENTINEL" + "VALUE1234"          # a fake secret: it must never be printed by any script


def make_fake_world(tmp_path: Path, *, brain_live: bool = False, cloud_active: bool = False, env: bool = True, nc_ok: bool = True, gcloud: bool = False,
                    restricted_path: bool = False, ssh_key: bool = False, smtp_password: bool = True):
    root, agents, bindir = tmp_path / "repo", tmp_path / "LaunchAgents", tmp_path / "bin"
    home = tmp_path / "home"
    for d in (root / "data" / "overnight_drops" / "_work" / "w5", root / "data" / "overnight_drops" / "_work" / "scratch", root / "config", agents, bindir, home):
        d.mkdir(parents=True, exist_ok=True)
    if env:
        lines = ["SMTP_USER=x", "ANTHROPIC_API_" + "KEY=" + SENTINEL]
        if smtp_password:
            lines.append("SMTP_APP_" + "PASSWORD=" + SENTINEL)
        (root / ".env").write_text("\n".join(lines) + "\n")
        (root / ".env").chmod(0o600)
    drops = root / "data" / "overnight_drops"
    (drops / "national_send_state.json").write_text('{"poll": {}}')
    (drops / "chat3_send_log.json").write_text("[]")
    (drops / "q.json").write_text('{"photos": "data/overnight_drops/_work/w5/a.jpg"}')
    for label in LABELS:
        live = label != LABELS[2] or brain_live
        (agents / (f"{label}.plist" if live else f"{label}.plist.disabled")).write_text("<plist/>")
    if cloud_active:
        (root / "data" / "CLOUD_ACTIVE").write_text("x")
    log = tmp_path / "fake.log"
    log.write_text("")
    scripts = {
        "ssh": '#!/bin/sh\necho "ssh $*" >> "$FAKE_LOG"\ncase "$*" in *"is-active --quiet"*) exit 1;; esac\nexit 0\n',
        "rsync": '#!/bin/sh\necho "rsync $*" >> "$FAKE_LOG"\nexit 0\n',
        "launchctl": '#!/bin/sh\necho "launchctl $*" >> "$FAKE_LOG"\nexit 0\n',
        "pgrep": '#!/bin/sh\necho "pgrep $*" >> "$FAKE_LOG"\nexit 1\n',
        "nc": '#!/bin/sh\necho "nc $*" >> "$FAKE_LOG"\nexit %d\n' % (0 if nc_ok else 1),
    }
    if gcloud:
        scripts["gcloud"] = '#!/bin/sh\necho "gcloud $*" >> "$FAKE_LOG"\nexit 0\n'
    if ssh_key:
        (home / ".ssh").mkdir()
        (home / ".ssh" / "wholesale_gcp").write_text("not a real key\n")
    for name, body in scripts.items():
        f = bindir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    base_path = "/usr/bin:/bin:/usr/sbin:/sbin" if restricted_path else os.environ["PATH"]          # restricted: no Homebrew, so `gcloud` really is absent
    environ = dict(os.environ, PATH=f"{bindir}:{base_path}", FAKE_LOG=str(log), SYNC_REPO_ROOT=str(root), SYNC_AGENTS_DIR=str(agents), SYNC_WAIT_SECONDS="2",
                   HOME=str(home))
    return {"root": root, "agents": agents, "log": log, "env": environ, "home": home}


def run_sync(world, *args):
    return subprocess.run([BASH, str(SYNC), "me@vm", *args], capture_output=True, text=True, env=world["env"], timeout=60)


def test_code_only_copies_code_and_touches_no_service_state_or_marker(tmp_path):
    world = make_fake_world(tmp_path)
    done = run_sync(world, "--code-only", "--dry-run")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "tracked code only" in done.stdout and "STEP" not in done.stdout
    assert "launchctl" not in world["log"].read_text() and not (world["root"] / "data" / "CLOUD_ACTIVE").exists()


def test_a_move_onto_a_vm_that_already_owns_the_queue_is_refused(tmp_path):
    world = make_fake_world(tmp_path)
    ssh = Path(world["env"]["PATH"].split(":")[0]) / "ssh"
    ssh.write_text('#!/bin/sh\necho "ssh $*" >> "$FAKE_LOG"\ncase "$*" in *VM_OWNS*) echo VM_OWNS;; *"is-active --quiet"*) exit 1;; esac\nexit 0\n')
    done = run_sync(world, "--yes")
    assert done.returncode != 0 and "already owns the queue" in done.stdout + done.stderr
    log = world["log"].read_text()
    assert "rsync " not in log and "bootout" not in log


def first_index(lines: list[str], needle: str, start: int = 0) -> int:
    for i in range(start, len(lines)):
        if needle in lines[i]:
            return i
    raise AssertionError(f"{needle!r} not found after line {start}")


def real_agents_snapshot():
    d = Path.home() / "Library" / "LaunchAgents"
    return sorted((p.name, p.stat().st_mtime_ns) for p in d.iterdir()) if d.exists() else []


def test_sync_dry_run_prints_every_step_in_order_and_changes_nothing(tmp_path):
    world = make_fake_world(tmp_path)
    before = real_agents_snapshot()
    res = run_sync(world, "--dry-run")
    assert res.returncode == 0, res.stderr + res.stdout
    lines = res.stdout.splitlines()
    steps = [first_index(lines, f"[STEP {c}]") for c in "abcdefg"]
    assert steps == sorted(steps)
    stop = first_index(lines, "launchctl bootout")
    copy = first_index(lines, "[dry-run] rsync -a --checksum")
    rename = first_index(lines, "[dry-run] mv ")
    assert steps[1] < stop < steps[2] < copy < steps[3] < steps[4] < rename < steps[5], "stop the Mac, THEN rsync, THEN disable the plists"
    # the watchdog is stopped before the sender so it cannot restart it; all three are booted out
    assert first_index(lines, "bootout gui/") < first_index(lines, "com.khatri.wholesale.national", stop)
    assert all(any(f"bootout" in ln and label in ln for ln in lines) for label in LABELS)
    # nothing really happened
    assert (world["agents"] / f"{LABELS[0]}.plist").exists() and not (world["agents"] / f"{LABELS[0]}.plist.disabled").exists()
    assert not (world["root"] / "data" / "CLOUD_ACTIVE").exists()
    fake = world["log"].read_text()
    assert "launchctl" not in fake and "rsync" not in fake and "pgrep" not in fake
    assert all("systemctl" not in ln and "mkdir" not in ln and "rm -f" not in ln for ln in fake.splitlines() if ln.startswith("ssh")), "dry-run ran a changing remote command"
    assert real_agents_snapshot() == before


def test_sync_real_run_order_markers_and_rsync_flags(tmp_path):
    world = make_fake_world(tmp_path)
    before = real_agents_snapshot()
    res = run_sync(world, "--yes", "--ssh-key", "/keys/id_test")
    assert res.returncode == 0, res.stderr + res.stdout
    out = res.stdout.splitlines()
    boot = [i for i, ln in enumerate(out) if "+ launchctl bootout" in ln]
    assert len(boot) == 3
    pg = first_index(out, "no sender / reply-engine process is left")
    rs = first_index(out, "+ rsync")
    mv = first_index(out, "+ mv")
    assert max(boot) < pg < rs < mv, "order must be: bootout x3 -> no process left -> rsync -> rename plists"
    assert first_index(out, "+ ssh me@vm cd realestateauto && deploy/gcp_vm_setup.sh --check") > mv
    assert first_index(out, "systemctl start wholesale-autopilot.service") > first_index(out, "gcp_vm_setup.sh --check", mv)
    # the same order in what the fakes saw
    fake = world["log"].read_text().splitlines()
    assert first_index(fake, "launchctl bootout") < first_index(fake, "pgrep") < first_index(fake, "rsync")
    rsyncs = [ln for ln in fake if ln.startswith("rsync")]
    assert rsyncs and all("--checksum" in ln and " -a " in ln + " " and "--delete" not in ln for ln in rsyncs)
    assert any("/.env me@vm:realestateauto/.env" in ln for ln in rsyncs)
    drops = next(ln for ln in rsyncs if "overnight_drops/ me@vm" in ln)
    assert "--include=/_work/w5" in drops and "--exclude=/_work/*" in drops and "scratch" not in drops
    assert "-i /keys/id_test" in drops
    ssh_lines = [ln for ln in fake if ln.startswith("ssh")]
    assert any("chmod 600 realestateauto/.env" in ln for ln in ssh_lines)
    assert any("rm -f data/MAC_ACTIVE" in ln and "data/CLOUD_ACTIVE" in ln for ln in ssh_lines)
    # markers and plists
    marker = (world["root"] / "data" / "CLOUD_ACTIVE").read_text()
    assert "plist=com.khatri.wholesale.national" in marker and "plist=com.khatri.wholesale.watchdog" in marker and "brain" not in marker
    for label in LABELS[:2]:
        assert (world["agents"] / f"{label}.plist.disabled").exists() and not (world["agents"] / f"{label}.plist").exists()
    assert (world["agents"] / f"{LABELS[2]}.plist.disabled").exists()
    assert "VM" in res.stdout and "chat3_send_log.json" in res.stdout and "national_send_state.json" in res.stdout
    # never the real LaunchAgents
    assert str(Path.home() / "Library" / "LaunchAgents") not in world["log"].read_text() + res.stdout
    assert real_agents_snapshot() == before


def test_sync_refuses_without_ssh_env_or_when_already_moved(tmp_path):
    w = make_fake_world(tmp_path / "a", cloud_active=True)
    res = run_sync(w, "--yes")
    assert res.returncode != 0 and "CLOUD_ACTIVE" in res.stderr
    assert "launchctl" not in w["log"].read_text()
    w2 = make_fake_world(tmp_path / "b", env=False)
    res2 = run_sync(w2, "--yes")
    assert res2.returncode != 0 and ".env" in res2.stderr and "launchctl" not in w2["log"].read_text()
    w3 = make_fake_world(tmp_path / "c")
    (Path(w3["env"]["PATH"].split(":")[0]) / "ssh").write_text('#!/bin/sh\necho "ssh $*" >> "$FAKE_LOG"\nexit 255\n')
    res3 = run_sync(w3, "--yes")
    assert res3.returncode != 0 and "cannot ssh" in res3.stderr
    log3 = w3["log"].read_text()
    assert "launchctl" not in log3 and "rsync" not in log3, "an unreachable VM must leave the Mac untouched"


def test_sync_waits_while_a_sender_process_is_alive_and_then_stops(tmp_path):
    w = make_fake_world(tmp_path)
    bindir = Path(w["env"]["PATH"].split(":")[0])
    (bindir / "pgrep").write_text('#!/bin/sh\necho "pgrep $*" >> "$FAKE_LOG"\necho 4242\nexit 0\n')
    res = run_sync(w, "--yes")
    assert res.returncode != 0 and "still running on the Mac" in res.stderr
    assert "rsync" not in w["log"].read_text(), "must not copy state while the Mac sender may still be sending"
    assert (w["agents"] / f"{LABELS[0]}.plist").exists(), "plists stay until the copy is done"


def test_sync_rollback_restores_the_mac(tmp_path):
    w = make_fake_world(tmp_path)
    assert run_sync(w, "--yes").returncode == 0
    w["log"].write_text("")
    res = run_sync(w, "--rollback", "--yes")
    assert res.returncode == 0, res.stderr + res.stdout
    out = res.stdout.splitlines()
    stop = first_index(out, "systemctl stop wholesale-brain.timer")
    back = first_index(out, "+ rsync")
    mv = first_index(out, "+ mv")
    boot = first_index(out, "+ launchctl bootstrap")
    assert stop < back < mv < boot, "stop the VM, THEN copy back, THEN re-enable the Mac"
    for label in LABELS[:2]:
        assert (w["agents"] / f"{label}.plist").exists() and not (w["agents"] / f"{label}.plist.disabled").exists()
    assert (w["agents"] / f"{LABELS[2]}.plist.disabled").exists() and not (w["agents"] / f"{LABELS[2]}.plist").exists(), "the brain was off before the move: it stays off"
    assert (w["root"] / "data" / "MAC_ACTIVE").exists() and not (w["root"] / "data" / "CLOUD_ACTIVE").exists()
    fake = w["log"].read_text()
    assert "--delete" not in fake and "--backup" in fake
    assert any("launchctl bootstrap" in ln and LABELS[0] in ln for ln in fake.splitlines())
    assert not any("launchctl bootstrap" in ln and LABELS[2] in ln for ln in fake.splitlines())


def test_sync_rollback_dry_run_changes_nothing(tmp_path):
    w = make_fake_world(tmp_path)
    assert run_sync(w, "--yes").returncode == 0
    snapshot = sorted(p.name for p in w["agents"].iterdir())
    w["log"].write_text("")
    res = run_sync(w, "--rollback", "--dry-run")
    assert res.returncode == 0, res.stderr
    assert sorted(p.name for p in w["agents"].iterdir()) == snapshot
    assert not (w["root"] / "data" / "MAC_ACTIVE").exists()
    fake = w["log"].read_text()
    assert "launchctl" not in fake and "rsync" not in fake and "systemctl" not in fake


# -- the renamed setup script, its Gmail verdict, and the new sync modes ---------------------------------------------------------------------------
def test_old_setup_name_is_a_shim_that_runs_the_new_script():
    text = SHIM.read_text()
    assert len(text.splitlines()) <= 5 and "exec " in text and "gcp_vm_setup.sh" in text
    assert os.access(SHIM, os.X_OK) and os.access(SETUP, os.X_OK)
    ok = subprocess.run([BASH, str(SHIM), "--help"], capture_output=True, text=True)
    assert ok.returncode == 0 and "gcp_vm_setup.sh" in ok.stdout and "--check" in ok.stdout
    assert subprocess.run([BASH, str(SHIM), "--bogus"], capture_output=True, text=True).returncode == 2


def gmail_verdict(lines: str) -> dict[str, str]:
    """Source the setup script (it runs main only when executed) and feed evaluate_gmail the probe's output lines."""
    code = f'source "{SETUP}"; evaluate_gmail <<\'EOF_PROBE\'\n{lines}\nEOF_PROBE\necho "GMAIL_OK=$GMAIL_OK FAILS=$FAILS WARNS=$WARNS"'
    res = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    tail = res.stdout.strip().splitlines()[-1]
    return {**dict(kv.split("=") for kv in tail.split()), "out": res.stdout}


PASS993, PASS465, PASS587 = ("PASS|imap.gmail.com:993|TLS handshake ok", "PASS|smtp.gmail.com:465|TLS handshake ok", "PASS|smtp.gmail.com:587|STARTTLS ok")
FAIL993, FAIL465, FAIL587 = ("FAIL|imap.gmail.com:993|TimeoutError: timed out", "FAIL|smtp.gmail.com:465|TimeoutError: timed out", "FAIL|smtp.gmail.com:587|TimeoutError: timed out")


@pytest.mark.parametrize("probe,ok,fails", [
    ([PASS993, PASS465, PASS587], "1", "0"),
    ([PASS993, PASS465, FAIL587], "1", "0"),         # one SMTP port is enough
    ([PASS993, FAIL465, PASS587], "1", "0"),
    ([PASS993, FAIL465, FAIL587], "0", "2"),         # both SMTP ports down = no sending
    ([FAIL993, PASS465, PASS587], "0", "2"),         # IMAP down = no replies read
    ([FAIL993, FAIL465, FAIL587], "0", "1"),
    (["FAIL|python|could not run the probe"], "0", "1"),
    ([""], "0", "1"),
])
def test_gmail_probe_verdict_993_and_one_of_465_587(probe, ok, fails):
    v = gmail_verdict("\n".join(probe))
    assert v["GMAIL_OK"] == ok, v["out"]
    assert (v["FAILS"] != "0") == (fails != "0"), v["out"]
    if ok == "0":
        assert "will NOT be enabled" in v["out"] or "NEITHER" in v["out"], v["out"]


def test_setup_check_mode_is_the_only_mode_that_changes_nothing_and_enable_needs_gmail():
    text = SETUP.read_text()
    # step_enable returns before touching systemd when the probe failed, in install mode only
    enable = text[text.index("step_enable() {"):text.index("# -- final status")]
    assert enable.index('"$GMAIL_OK" -ne 1') < enable.index("systemctl enable")
    assert "FAILS=$((FAILS + 1))" in enable
    assert text.count("sudo") > 3 and "rm -rf" not in text and "--delete" not in text


def run_sync_raw(world, *args):
    return subprocess.run([BASH, str(SYNC), *args], capture_output=True, text=True, env=world["env"], timeout=60)


def test_sync_defaults_to_the_wholesale_engine_vm_and_env_overrides_them(tmp_path):
    w = make_fake_world(tmp_path / "a")
    res = run_sync_raw(w, "--dry-run")
    assert res.returncode == 0, res.stderr + res.stdout
    assert "wholesale-vm" in res.stdout and "gcp_vm_setup.sh --check" in res.stdout and "gcp_e2_micro" not in res.stdout
    assert not any(ln.strip().startswith("[dry-run] rsync") and "--delete" in ln for ln in res.stdout.splitlines())
    w2 = make_fake_world(tmp_path / "b")
    w2["env"].update(IP="203.0.113.9", VM_USER="alice", INSTANCE="other-vm", ZONE="us-east1-b")
    res2 = run_sync_raw(w2, "--dry-run")
    assert "alice@203.0.113.9" in res2.stdout and "wholesale-vm" not in res2.stdout
    res3 = run_sync_raw(w2, "--dry-run", "--gcloud")
    assert "alice@other-vm (gcloud, zone us-east1-b)" in res3.stdout


def test_code_only_defaults_to_the_ssh_alias_and_honors_an_override(tmp_path):
    w = make_fake_world(tmp_path)
    result = run_sync_raw(w, "--code-only", "--dry-run")
    assert result.returncode == 0 and "Copy the tracked code to wholesale-vm " in result.stdout
    assert "136.115.127.37" not in result.stdout
    w["env"]["SYNC_SSH_TARGET"] = "other-ssh-alias"
    result = run_sync_raw(w, "--code-only", "--dry-run")
    assert result.returncode == 0 and "Copy the tracked code to other-ssh-alias " in result.stdout


def test_sync_gcloud_mode_uses_gcloud_for_commands_rsync_for_files_in_the_same_order(tmp_path):
    w = make_fake_world(tmp_path, gcloud=True)
    res = run_sync_raw(w, "--gcloud", "--yes")
    assert res.returncode == 0, res.stderr + res.stdout
    fake = w["log"].read_text().splitlines()
    gc = [ln for ln in fake if ln.startswith("gcloud")]
    assert gc and all("compute ssh wholesale@wholesale-engine --zone us-central1-a" in ln for ln in gc)
    assert any("deploy/gcp_vm_setup.sh --check" in ln for ln in gc) and any("systemctl start wholesale-autopilot.service" in ln for ln in gc)
    assert not any(ln.startswith("ssh ") and "systemctl" in ln for ln in fake), "in gcloud mode remote commands go through gcloud"
    rs = [ln for ln in fake if ln.startswith("rsync")]
    assert rs and all("wholesale@136.115.127.37:realestateauto" in ln and "--delete" not in ln for ln in rs)
    boot, pg, first_rsync = first_index(fake, "launchctl bootout"), first_index(fake, "pgrep"), first_index(fake, "rsync")
    start = first_index(fake, "systemctl start wholesale-autopilot.service")
    rename_seen = sorted(p.name for p in w["agents"].iterdir())
    assert boot < pg < first_rsync < start and any(n.endswith(".disabled") for n in rename_seen)
    assert "gcloud" in res.stdout and SENTINEL not in res.stdout + w["log"].read_text()


def test_sync_gcloud_rollback_hint_names_the_flag(tmp_path):
    w = make_fake_world(tmp_path, gcloud=True)
    res = run_sync_raw(w, "--gcloud", "--yes")
    assert res.returncode == 0 and "deploy/sync_to_cloud.sh --gcloud --rollback" in res.stdout


def test_readiness_without_gcloud_or_key_is_no_go_only_because_of_the_key(tmp_path):
    w = make_fake_world(tmp_path, restricted_path=True)
    before = sorted(p.name for p in w["agents"].iterdir())
    res = run_sync_raw(w, "--readiness")
    assert res.returncode == 1, res.stdout
    out = res.stdout
    assert "WARN     gcloud CLI is not installed" in out and "BLOCKER  gcloud" not in out, "a missing gcloud is a warning: plain ssh works"
    assert "brew install --cask google-cloud-sdk" in out and "gcloud auth login" in out and "gcloud config set project" in out
    assert "gcloud compute ssh wholesale-engine --zone us-central1-a" in out
    assert "BLOCKER  no ssh key for the VM" in out and "NO-GO: 1 blocker(s)" in out
    assert "wholesale-vm:22 accepts a TCP connection" in out
    # names only, never values; nothing changed; nothing risky ran
    assert SENTINEL not in out + res.stderr and "SMTP_USER" in out and "ANTHROPIC_API_KEY" in out
    fake = w["log"].read_text()
    assert [ln for ln in fake.splitlines() if ln.startswith("rsync")] == ["rsync --version"], "readiness may only ask rsync for its version"
    assert "launchctl bootout" not in fake and "launchctl bootstrap" not in fake and "systemctl" not in fake and "--rollback" not in fake
    assert sorted(p.name for p in w["agents"].iterdir()) == before
    assert not (w["root"] / "data" / "CLOUD_ACTIVE").exists()
    assert not any(ln.startswith("ssh") for ln in fake.splitlines()), "no key: no ssh login attempt"


def test_readiness_with_key_and_open_port_is_go_with_warnings_only(tmp_path):
    w = make_fake_world(tmp_path, restricted_path=True, ssh_key=True)
    res = run_sync_raw(w, "--readiness")
    assert res.returncode == 0, res.stdout
    out = res.stdout
    assert out.rstrip().splitlines()[-1].startswith("GO:") and "BLOCKER" not in out and "WARN     gcloud CLI is not installed" in out
    assert "PASS     ssh login as wholesale works" in out and "ssh key found:" in out
    fake = w["log"].read_text().splitlines()
    ssh_cmds = [ln for ln in fake if ln.startswith("ssh")]
    assert ssh_cmds and all("-i " in ln and "wholesale_gcp" in ln for ln in ssh_cmds)
    assert all(("systemctl" not in ln and "mkdir" not in ln and "rm " not in ln and "chmod" not in ln and "date -u" not in ln) for ln in ssh_cmds), "readiness may only read on the VM"
    assert any("--check" in ln for ln in ssh_cmds) and not any(ln.startswith("rsync") and "--version" not in ln for ln in fake)
    assert SENTINEL not in out


def test_readiness_blockers_port_closed_missing_env_password_state_and_moved_marker(tmp_path):
    w = make_fake_world(tmp_path / "a", restricted_path=True, ssh_key=True, nc_ok=False)
    res = run_sync_raw(w, "--readiness")
    assert res.returncode == 1 and "BLOCKER  cannot reach wholesale-vm:22" in res.stdout and "ssh login not tried" not in res.stdout
    assert not any(ln.startswith("ssh") for ln in w["log"].read_text().splitlines()), "a closed port: no ssh attempt"
    w2 = make_fake_world(tmp_path / "b", restricted_path=True, ssh_key=True, smtp_password=False, cloud_active=True)
    (w2["root"] / "data" / "overnight_drops" / "national_send_state.json").unlink()
    res2 = run_sync_raw(w2, "--readiness")
    assert res2.returncode == 1
    for needle in ("SMTP_APP_PASSWORD is missing or empty", "data/CLOUD_ACTIVE already exists", "national_send_state.json is missing"):
        assert needle in res2.stdout, needle
    assert "NO-GO: 3 blocker(s)" in res2.stdout and SENTINEL not in res2.stdout
    w3 = make_fake_world(tmp_path / "c", restricted_path=True, ssh_key=True, env=False)
    res3 = run_sync_raw(w3, "--readiness")
    assert res3.returncode == 1 and "BLOCKER  no .env" in res3.stdout


def test_readiness_gcloud_mode_without_a_key_is_only_a_warning(tmp_path):
    w = make_fake_world(tmp_path, restricted_path=True, gcloud=True)
    res = run_sync_raw(w, "--readiness", "--gcloud")
    assert res.returncode == 0, res.stdout
    assert "PASS     gcloud CLI installed" in res.stdout and "WARN     no ssh key yet" in res.stdout
    gc = [ln for ln in w["log"].read_text().splitlines() if ln.startswith("gcloud")]
    assert gc and all("systemctl" not in ln and "mkdir" not in ln for ln in gc)


def test_readiness_queue_sizes_are_counts_only(tmp_path):
    w = make_fake_world(tmp_path, restricted_path=True, ssh_key=True)
    drops = w["root"] / "data" / "overnight_drops"
    (drops / "national_send_queue.json").write_text(json.dumps({"items": [{"id": "a", "street": "14 Example Ave"}, {"id": "b", "held": True}]}))
    (drops / "partner_outreach_queue.json").write_text(json.dumps([{"id": "p1"}, {"id": "p2"}, {"id": "p3", "held": True}]))
    res = run_sync_raw(w, "--readiness")
    assert "national_send_queue.json: 2 items (1 held)" in res.stdout and "partner_outreach_queue.json: 3 items (1 held)" in res.stdout
    assert "Example Ave" not in res.stdout


# -- dependencies --------------------------------------------------------------------------------------------------------------------------------
ENTRY_POINTS = ["scripts/national_autopilot.py", "scripts/mail_hub.py", "scripts/autonomous_brain.py", "scripts/bom_price_drop_sniper.py",
                "engine/anthropic_client.py", "engine/auto_negotiator.py", "deploy/cloud_watchdog.py"]
PIP_NAME = {"yaml": "pyyaml", "certifi": "certifi", "dns": "dnspython", "sqlalchemy": "sqlalchemy"}


def local_module_file(name: str) -> Path | None:
    parts = name.split(".")
    for base in (ROOT, ROOT / "scripts"):
        cand = base.joinpath(*parts)
        if cand.with_suffix(".py").exists():
            return cand.with_suffix(".py")
        if (cand / "__init__.py").exists():
            return cand / "__init__.py"
    return None


def module_level_imports(path: Path) -> list[str]:
    """Imports executed when the module loads (top level, including inside if / try blocks, not inside functions)."""
    tree = ast.parse(path.read_text())
    out: list[str] = []

    def walk(nodes):
        for n in nodes:
            if isinstance(n, ast.Import):
                out.extend(a.name for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                out.append(n.module)
                out.extend(f"{n.module}.{a.name}" for a in n.names)
            elif isinstance(n, (ast.If, ast.Try)):
                walk(n.body)
                walk(getattr(n, "orelse", []))
                for h in getattr(n, "handlers", []):
                    walk(h.body)
    walk(tree.body)
    return out


def third_party_closure() -> set[str]:
    seen: set[Path] = set()
    third: set[str] = set()
    stack = [ROOT / p for p in ENTRY_POINTS]
    while stack:
        f = stack.pop()
        if f in seen:
            continue
        seen.add(f)
        for mod in module_level_imports(f):
            top = mod.split(".")[0]
            local = local_module_file(mod)
            if local is not None:
                stack.append(local)
            elif top in sys.stdlib_module_names or top == "__future__":
                continue
            elif local_module_file(top) is None:
                third.add(top)
    return third


def test_requirements_cover_every_import_the_entry_points_run_at_load():
    third = third_party_closure()
    req = {re.split(r"[<>=!~ ]", ln.strip())[0].lower() for ln in (DEPLOY / "requirements-cloud.txt").read_text().splitlines() if ln.strip() and not ln.startswith("#")}
    missing = {t for t in third if PIP_NAME.get(t, t).lower() not in req}
    assert not missing, f"imported at load time but not in deploy/requirements-cloud.txt: {missing}"
    assert req <= set(PIP_NAME.values()), "requirements-cloud.txt lists a package nothing imports (the VM has 1 GB)"
    heavy = {"pandas", "numpy", "homeharvest", "fastapi", "reportlab", "openpyxl"}
    assert not (req & heavy)
    assert "homeharvest" in (DEPLOY / "requirements-sniper.txt").read_text()


def test_the_sender_still_imports_with_only_the_listed_packages():
    """A fresh interpreter with the repo on the path: importing every entry point must not pull a package outside the list."""
    code = ("import sys, os, tempfile\n"
            "t = tempfile.mkdtemp()\n"
            "os.environ.update(NATIONAL_AUTOPILOT_DROPS=t, NATIONAL_AUTOPILOT_LOGS=t, AI_LEDGER_PATH=t + '/l.json', WHOLESALING_ENV_FILE=t + '/none.env')\n"
            "sys.path[:0] = [%r, %r]\n"
            "import national_autopilot, mail_hub, autonomous_brain, bom_price_drop_sniper\n"
            "from engine import anthropic_client, auto_negotiator\n"
            "bad = [m for m in ('pandas', 'numpy', 'homeharvest', 'fastapi', 'pydantic', 'requests', 'reportlab') if m in sys.modules]\n"
            "print(','.join(bad))\n") % (str(ROOT), str(ROOT / "scripts"))
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(ROOT), timeout=120)
    assert res.returncode == 0, res.stderr[-800:]
    assert res.stdout.strip() == "", f"heavy packages imported at load: {res.stdout.strip()}"


# -- Apps Script fallback ------------------------------------------------------------------------------------------------------------------------
def test_apps_script_static_rules():
    text = GS.read_text()
    assert text.count("GmailApp.sendEmail(") == 1, "the only outbound mail is sendToOperator_"
    assert "sendToOperator_" in text and "operator_()" in text
    for forbidden in (".send()", "sendDraft", "GmailDraft", "forward(", "replyAll", ".reply("):
        assert forbidden not in text, forbidden
    assert "createDraftReply" in text
    assert "claude-haiku-5-5" in text and "claude-sonnet-5-5" in text
    for needle in ("DAILY_USD_CAP", "reserve_(", "settle_(", "DO_NOT_CONTACT", "isStopListed_", "everyMinutes(10)", "atHour(", "ANTHROPIC_API_KEY", "6 minutes", "100 recipients"):
        assert needle in text, needle
    assert "cannot run the Python system" in text.replace("\n * ", " ").replace("  ", " ")
    assert "AI_ENABLED: false" in text, "drafts must be off by default"


def test_apps_script_pure_helpers_with_node(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = GS.read_text() + r"""
;(function () {
  const out = {};
  out.optout = classify_('Please remove me from your list');
  out.avail = classify_('Yes, still available. Send an offer.');
  out.contract = classify_('It is under contract since Monday');
  out.price = classify_('The seller wants $450,000');
  out.question = classify_('Do you close fast?');
  out.pof = classify_('Do you have proof of funds?');
  out.quoted = stripQuoted_('Yes it is available\n> old text\nOn Mon, Nov 30 someone wrote:\nmore old');
  out.street = streetOf_('Re: 14 Example Ave - still available?', '');
  out.d1 = draftProblem_('We can do $400,000.', 'AGENT');
  out.d2 = draftProblem_('Is 14 Example Ave still open?', 'BUYER');
  out.d3 = draftProblem_('Is it still open?', 'BUYER');
  out.d4 = draftProblem_('Is 14 Example Ave still open?', 'AGENT');
  out.d5 = draftProblem_('', 'AGENT');
  out.redacted = redact_('call 908-555-0100 or a@b.co see https://x.y/z');
  out.worst = worstCase_('claude-haiku-5-5', 3000, 350);
  out.worstStrong = worstCase_('claude-sonnet-5-5', 3000, 350);
  out.actual = actualCost_('claude-haiku-5-5', {input_tokens: 1000, output_tokens: 100});
  out.prices = PRICES;
  out.addr = extractAddress_('Some Agent <Agent@Example.COM>');
  out.dom = domainOf_('agent@example.com');
  out.stop = [isStopListed_('x@example.org', ['@example.org']), isStopListed_('x@example.com', ['@example.org']), isStopListed_('y@example.com', ['y@example.com'])];
  console.log(JSON.stringify(out));
})();
"""
    stubs = r"""
const vm = require('vm'); const fs = require('fs');
const ctx = vm.createContext({console, Utilities: {formatDate: () => '20261130'}, PropertiesService: {}, Session: {}, GmailApp: {}, SpreadsheetApp: {}, ScriptApp: {}, LockService: {}, UrlFetchApp: {}, Logger: {log() {}}});
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
"""
    h = tmp_path / "h.js"
    h.write_text(harness)
    runner = tmp_path / "run.js"
    runner.write_text(stubs)
    res = subprocess.run([node, str(runner), str(h)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    d = json.loads(res.stdout.strip().splitlines()[-1])
    assert d["optout"] == "OPT_OUT" and d["avail"] == "AVAILABLE" and d["contract"] == "UNDER_CONTRACT" and d["price"] == "PRICE" and d["question"] == "ASK" and d["pof"] == "POF"
    assert d["quoted"] == "Yes it is available"
    assert d["street"].lower().startswith("14 example ave")
    assert "dollar" in d["d1"] and "street" in d["d2"] and d["d3"] == "" and d["d4"] == "" and d["d5"] == "empty"
    assert "908" not in d["redacted"] and "a@b.co" not in d["redacted"] and "https" not in d["redacted"]
    assert d["addr"] == "agent@example.com" and d["dom"] == "@example.com" and d["stop"] == [True, False, True]
    # the reservation maths is the Python ledger's maths
    sys.path.insert(0, str(ROOT))
    from engine import anthropic_client as ac
    assert d["worst"] == pytest.approx(ac.worst_case(ac.HAIKU, 3000, 350), abs=1e-6)
    assert d["worstStrong"] == pytest.approx(ac.worst_case(ac.SONNET, 3000, 350), abs=1e-6)
    for model, row in d["prices"].items():
        p_in, p_out, _cr, cw = ac.PRICES[model]
        assert row == [p_in, p_out, cw]
    assert d["actual"] == pytest.approx(1000 * 0.10 / 1e6 + 100 * 0.50 / 1e6)


# -- (e) secrets and personal data ---------------------------------------------------------------------------------------------------------------
NEW_FILES = sorted(p for p in DEPLOY.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc") + [Path(__file__)]
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "b.co"}
SECRET_PATTERNS = {
    "anthropic key": re.compile("sk-" + "ant-"),
    "github token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    "aws key": re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    "private key": re.compile("-----BEGIN [A-Z ]*PRIVATE KEY"),
    "gmail app password (4-4-4-4)": re.compile(r"\b(?:[a-z]{4}-){3}[a-z]{4}\b"),
    "gmail app password (16 letters)": re.compile(r"(?<![A-Za-z0-9_/.-])[a-z]{16}(?![A-Za-z0-9_/.-])"),
    "long random token": re.compile(r"(?<![A-Za-z0-9_/.-])[A-Za-z0-9]{40,}(?![A-Za-z0-9_/.-])"),
    "assigned password": re.compile(r"(?i)(?<![A-Za-z])(password|passwd|secret|api[_-]?key)\s*[=:]\s*['\"]?[A-Za-z0-9+/_-]{12,}"),
}
PLAIN_16 = {"representational", "unrepresentative", "internationalised"}


def test_new_files_hold_no_secrets_and_no_real_addresses():
    assert len(NEW_FILES) >= 12
    problems = []
    for path in NEW_FILES:
        text = path.read_text(errors="replace")
        for name, pat in SECRET_PATTERNS.items():
            for m in pat.finditer(text):
                if m.group(0).lower() in PLAIN_16:
                    continue
                problems.append(f"{path.relative_to(ROOT)}: {name}: {m.group(0)[:20]}")
        for m in EMAIL.finditer(text):
            domain = m.group(0).split("@", 1)[1].lower()
            if domain not in ALLOWED_EMAIL_DOMAINS:
                problems.append(f"{path.relative_to(ROOT)}: e-mail address {m.group(0)}")
    assert not problems, "\n".join(problems)


def test_secret_scanner_catches_what_it_should():
    assert SECRET_PATTERNS["anthropic key"].search("key = " + "sk-" + "ant-api03-abcdef")
    assert SECRET_PATTERNS["gmail app password (16 letters)"].search("password " + "abcdefgh" + "ijklmnop" + " here")
    assert SECRET_PATTERNS["assigned password"].search("SMTP_APP_" + "PASSWORD=" + "abcdEFGH12345678")
    assert not SECRET_PATTERNS["assigned password"].search("NOPASSWD: /usr/bin/systemctl restart wholesale-autopilot.service")
    assert EMAIL.search("write to someone" + "@" + "gmail.com")
    assert SECRET_PATTERNS["long random token"].search("t " + "A1" * 25)


def test_no_script_writes_a_password_anywhere():
    for path in (SETUP, SYNC, DEPLOY / "cloud_watchdog.py"):
        text = path.read_text()
        assert "SMTP_APP_PASSWORD=" not in text and "POOL_SMTP" not in text, path.name
        assert "echo $SMTP" not in text and "cat .env" not in text and "cat \"$REPO_ROOT/.env\"" not in text
