#!/usr/bin/env python3
"""Independent health check for the Mac-local national sender (2026-11-25).

Why it exists: the sender's own watchdog lives INSIDE the daemon, so it cannot warn when the daemon is not running (Nov 24-25: nothing
sent for ~20 hours and nothing said so). This is a separate launchd job (every 10 minutes) that imports NOTHING from the sender: it only
reads launchd, the sender's state file (last poll attempt, each mailbox's authenticated-read checkpoint), the battery, the disk and a TLS handshake
to Gmail's mail port. It matches deploy/cloud_watchdog.py: `mailbox-auth` after 2 failed reads in a row, `mailbox-stale` after 25 minutes without a
successful authenticated read. A RED problem (sender down / hung, a mailbox, two owners) is pushed to the phone (engine/push_notify.py), a dead or hung
sender also pings HEALTHCHECKS_PING_URL/fail, and every problem is e-mailed to the operator's own inbox.

Intent: `~/Library/LaunchAgents/com.maharsh.wholesale.plist` present (deploy/install_mac_runner.sh installs it) = the operator wants the sender ON; only
the `.plist.disabled` name = deliberately OFF, and this script then stays silent and heals nothing (so a planned pause is never "fixed").

    python scripts/autopilot_watchdog.py --status [--json]  # the per-mailbox health table and what it sees; no mail, no repair
    python scripts/autopilot_watchdog.py --check [--dry-run] [--heal]   # one run (what launchd does)
    python scripts/autopilot_watchdog.py --install                      # write the watchdog's plist as .plist.disabled (nothing loads)
    python scripts/autopilot_watchdog.py --enable  [--dry-run]          # rename both plists, bootstrap sender + watchdog  (Friday)
    python scripts/autopilot_watchdog.py --disable [--dry-run]          # bootout both, rename to .disabled

Mail goes only to the operator's own address (the primary mailbox), never to anyone else, and carries counts / times only.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import plistlib
import re
import shutil
import smtplib
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SENDER_LABEL = "com.maharsh.wholesale"
WATCHDOG_LABEL = "com.khatri.wholesale.watchdog"
AGENTS = Path.home() / "Library" / "LaunchAgents"
SENDER_STATE = ROOT / "data" / "overnight_drops" / "national_send_state.json"
WRITER_LOCK = ROOT / "state" / "writer.lock"
CLOUD_MARK = ROOT / "data" / "CLOUD_ACTIVE"
STATE_PATH = ROOT / "data" / "watchdog_state.json"
LOG_DIR = ROOT / "logs"
ET = ZoneInfo("America/New_York")

POLL_HOURS = (8, 21)            # an older sender polled inside this window only; the 24/7 runner (state runner.mode "continuous") polls around the clock
POLL_STALE_MINUTES = 25         # polls are due every 5 minutes (15 at night): this many minutes with no attempt, or no successful read, = stale
MAILBOX_FAILS_BEFORE_ALERT = 2  # consecutive failed authenticated reads of ONE mailbox (as deploy/cloud_watchdog.py)
RED_KEYS = ("daemon-not-loaded", "daemon-not-running", "daemon-hung", "double-owner", "mailbox-auth", "mailbox-stale")
DAEMON_KEYS = ("daemon-not-loaded", "daemon-not-running", "daemon-hung", "double-owner")       # these also ping the health check /fail
ASLEEP_GAP_MINUTES = 45         # this watchdog runs every 10 minutes: a longer gap = the Mac was asleep / off
RESUME_GRACE_MINUTES = 15       # ... and after any gap this long, stale checks wait one run (the sender needs a moment to read again)
MIN_DISK_GB = 3.0
LOW_BATTERY_PCT = 35
REPEAT_HOURS = 3                # the same problem is mailed at most this often
DNS_FAILS_BEFORE_ALERT = 3      # consecutive runs (~30 minutes)
HEAL_EVERY_MINUTES = 30
DAILY_OK_FROM_HOUR = 8


# -- probes (every outside fact comes through here, so the decision logic is pure and testable) -----------------------------------------------
@dataclass
class Daemon:
    intent: bool = False            # the live plist file exists (the operator wants it on)
    loaded: bool = False            # launchd knows the service
    running: bool = False           # it has a process
    pid: int | None = None


@dataclass
class Power:
    source: str = "ac"              # "ac" | "battery"
    pct: int | None = None
    charging: bool | None = None


@dataclass
class Probes:
    daemon: Daemon = field(default_factory=Daemon)
    last_poll: datetime | None = None
    power: Power = field(default_factory=Power)
    disk_gb: float = 100.0
    dns_ok: bool = True
    mailbox_reads: list[dict[str, Any]] = field(default_factory=list)      # per mailbox {id, fails, last_ok, error}: the AUTHENTICATED-read checkpoint
    continuous: bool = False        # the 24/7 runner: it reads at night too
    cloud_active: bool = False      # data/CLOUD_ACTIVE: the VM owns the queue


@dataclass
class Problem:
    key: str
    text: str
    heal: str | None = None         # "bootstrap" | "kickstart"


def sh(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def uid() -> int:
    return os.getuid()


def parse_launchctl_print(text: str) -> tuple[bool, int | None]:
    """(running, pid) from `launchctl print gui/<uid>/<label>`."""
    state = re.search(r"^\s*state = (\w[\w ]*)$", text, re.M)
    pid = re.search(r"^\s*pid = (\d+)$", text, re.M)
    running = bool(state and state.group(1).strip() == "running")
    return running, int(pid.group(1)) if pid else None


def probe_daemon(run: Callable[[list[str]], subprocess.CompletedProcess] = sh, agents: Path = AGENTS) -> Daemon:
    d = Daemon(intent=(agents / f"{SENDER_LABEL}.plist").exists())
    try:
        res = run(["launchctl", "print", f"gui/{uid()}/{SENDER_LABEL}"])
    except Exception:                                           # noqa: BLE001 - launchctl itself failing = unknown = not loaded
        return d
    if res.returncode == 0:
        d.loaded = True
        d.running, d.pid = parse_launchctl_print(res.stdout)
    return d


def parse_pmset_batt(text: str) -> Power:
    p = Power()
    p.source = "battery" if re.search(r"drawing from 'Battery Power'", text) else "ac"
    m = re.search(r"(\d+)%", text)
    p.pct = int(m.group(1)) if m else None
    if re.search(r"not charging", text):
        p.charging = False
    elif re.search(r"; (charging|finishing charge)", text):
        p.charging = True
    return p


def probe_power(run: Callable[[list[str]], subprocess.CompletedProcess] = sh) -> Power:
    try:
        return parse_pmset_batt(run(["pmset", "-g", "batt"]).stdout)
    except Exception:                                           # noqa: BLE001
        return Power()


def probe_last_poll(path: Path = SENDER_STATE) -> datetime | None:
    try:
        raw = json.loads(path.read_text()).get("poll", {}).get("last_poll")
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except Exception:                                           # noqa: BLE001
        return None


def _sender_state(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text())
        return raw if isinstance(raw, dict) else {}
    except Exception:                                           # noqa: BLE001 - unreadable: the hung-sender check still covers a dead sender
        return {}


def probe_mailbox_reads(path: Path = SENDER_STATE) -> list[dict[str, Any]]:
    """Each mailbox's consecutive failed authenticated reads and last successful one (national_autopilot.tick_poll writes them only after a real read)."""
    accounts = _sender_state(path).get("accounts") or {}
    return [{"id": k, "fails": int((v or {}).get("poll_fail") or 0), "last_ok": (v or {}).get("last_auth_read_ok"), "error": (v or {}).get("last_auth_error")}
            for k, v in sorted(accounts.items()) if isinstance(v, dict) and ("poll_fail" in v or "last_auth_read_ok" in v)]


def probe_continuous(path: Path = SENDER_STATE) -> bool:
    return (_sender_state(path).get("runner") or {}).get("mode") == "continuous"


def probe_dns(host: str = "imap.gmail.com", port: int = 993) -> bool:
    """Can the sender really reach Gmail's mail server? DNS alone is not enough (2026-11-26: DNS fine, HTTPS fine, but every Gmail mail port
    accepted the connection and dropped it at the TLS handshake, so nothing could be read or sent). A TCP connect + TLS handshake, no login."""
    try:
        from core import mail
        with socket.create_connection((host, port), timeout=8) as raw:
            with mail.ssl_context().wrap_socket(raw, server_hostname=host):
                return True
    except Exception:                                           # noqa: BLE001
        return False


def collect() -> Probes:
    return Probes(daemon=probe_daemon(), last_poll=probe_last_poll(), power=probe_power(),
                  disk_gb=shutil.disk_usage(Path.home()).free / 1e9, dns_ok=probe_dns(), mailbox_reads=probe_mailbox_reads(),
                  continuous=probe_continuous(), cloud_active=CLOUD_MARK.exists())


# -- the decision (pure) ------------------------------------------------------------------------------------------------------------------------
def in_poll_window(now: datetime) -> bool:
    n = now.astimezone(ET)
    return POLL_HOURS[0] <= n.hour < POLL_HOURS[1]


def decide(p: Probes, now: datetime, st: dict[str, Any]) -> list[Problem]:
    """What is wrong right now. Intent off (`.plist.disabled`) = nothing is wrong: a planned pause is silent."""
    out: list[Problem] = []
    st["dns_fail"] = 0 if p.dns_ok else int(st.get("dns_fail") or 0) + 1
    last_run = _iso(st.get("last_run"))
    asleep = bool(last_run and now - last_run > timedelta(minutes=ASLEEP_GAP_MINUTES))
    if asleep and p.daemon.intent:
        gap = (now - last_run).total_seconds() / 3600
        out.append(Problem("mac-was-asleep", f"this Mac was asleep or off for {gap:.1f} hours (no watchdog run since "
                           f"{last_run.astimezone(ET):%a %I:%M %p} ET); nothing was sent or read meanwhile"))
    if not p.daemon.intent:
        return out
    if p.cloud_active and p.daemon.loaded:
        out.append(Problem("double-owner", "data/CLOUD_ACTIVE exists but the Mac sender is loaded: the VM and the Mac must never both own the queue "
                                           "(`scripts/autopilot_watchdog.py --disable`, or finish the move with deploy/install_mac_runner.sh install --adopt-local-state)"))
    polling_now = p.continuous or in_poll_window(now)
    # right after a sleep the sender has not had time to read yet: that run's stale checks are skipped, the next one (10 minutes on) judges
    judge_stale = polling_now and not (last_run and now - last_run > timedelta(minutes=RESUME_GRACE_MINUTES))
    if not p.daemon.loaded:
        out.append(Problem("daemon-not-loaded", "the sender is not loaded in launchd (the plist is in place but nothing runs it)", "bootstrap"))
    elif not p.daemon.running:
        out.append(Problem("daemon-not-running", "the sender is loaded but has no process", "kickstart"))
    elif judge_stale and (p.last_poll is None or now - p.last_poll > timedelta(minutes=POLL_STALE_MINUTES)):
        age = "never" if p.last_poll is None else f"{(now - p.last_poll).total_seconds() / 60:.0f} min ago"
        out.append(Problem("daemon-hung", f"the sender is running (pid {p.daemon.pid}) but its last poll attempt was {age}; it is hung or asleep", "kickstart" if p.continuous else None))
    for mb in p.mailbox_reads:                                  # a mailbox that can no longer authenticate is unhealthy even while the sender "polls" on schedule
        last = _iso(mb.get("last_ok"))
        if int(mb.get("fails") or 0) >= MAILBOX_FAILS_BEFORE_ALERT:
            seen = "never" if last is None else f"{int((now - last).total_seconds() // 60)} min ago"
            out.append(Problem(f"mailbox-auth:{mb['id']}", f"mailbox {mb['id']} failed its authenticated read {mb['fails']} polls in a row ({mb.get('error') or 'error'}); "
                                                           f"last good read {seen}: replies there are not being seen (check its app password / 2-step sign-in)"))
        elif judge_stale and last is not None and now - last > timedelta(minutes=POLL_STALE_MINUTES):
            out.append(Problem(f"mailbox-stale:{mb['id']}", f"mailbox {mb['id']} has had no successful authenticated read for {int((now - last).total_seconds() // 60)} min"))
    if st["dns_fail"] >= DNS_FAILS_BEFORE_ALERT:
        out.append(Problem("network-down", f"the sender cannot open a TLS connection to Gmail's mail server (imap.gmail.com:993) for {st['dns_fail']} checks in a row (~{st['dns_fail'] * 10} min): "
                                                "nothing can be read or sent (a network, firewall or VPN issue; web pages may still load)"))
    pw = p.power
    if pw.source == "battery" and in_poll_window(now):
        out.append(Problem("on-battery", f"the Mac is on battery ({pw.pct}%): caffeinate -s only prevents sleep on AC, and a closed lid sleeps it"))
    if pw.pct is not None and pw.pct < LOW_BATTERY_PCT and pw.charging is not True:
        out.append(Problem("battery-low", f"battery is {pw.pct}% and not charging ({'AC attached' if pw.source == 'ac' else 'on battery'}): "
                           "the Mac may shut down"))
    if p.disk_gb < MIN_DISK_GB:
        out.append(Problem("disk-low", f"only {p.disk_gb:.1f} GB of disk is free (the sender stops under 0.3 GB)"))
    try:
        from engine import telemetry
        for k, msg in telemetry.evaluate_hourly_invariants(now, root=ROOT):
            out.append(Problem(k, msg))
    except Exception:  # noqa: BLE001
        pass
    return out


def _iso(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


def iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_mail(problems: list[Problem], now: datetime, st: dict[str, Any], probes: Probes) -> list[tuple[str, str]]:
    """The e-mails this run should send: one for new / repeating problems, one all-clear when the last one cleared, one daily OK."""
    mails: list[tuple[str, str]] = []
    alerts = st.setdefault("alerts", {})
    due = []
    for pr in problems:
        last = _iso(alerts.get(pr.key))
        if last is None or now - last >= timedelta(hours=REPEAT_HOURS):
            due.append(pr)
    if due:
        lines = [f"- {pr.text}" for pr in due]
        mails.append((f"[AUTOPILOT-WATCHDOG] {len(due)} problem(s): " + ", ".join(pr.key for pr in due),
                      "The national sender needs attention:\n\n" + "\n".join(lines) +
                      f"\n\nChecked {now.astimezone(ET):%a %b %d %I:%M %p} ET. Run `.venv/bin/python scripts/autopilot_watchdog.py --status` on the Mac."))
    for pr in due:
        alerts[pr.key] = iso(now)
    open_keys = set(st.get("open") or [])
    now_keys = {pr.key for pr in problems if pr.key != "mac-was-asleep"}
    cleared = sorted(open_keys - now_keys)
    if cleared and not problems:
        mails.append(("[AUTOPILOT-WATCHDOG] all clear", f"Cleared since the last alert: {', '.join(cleared)}.\nChecked {now.astimezone(ET):%a %I:%M %p} ET."))
    st["open"] = sorted(now_keys)
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    if (probes.daemon.intent and not problems and now.astimezone(ET).hour >= DAILY_OK_FROM_HOUR and st.get("daily_ok") != today
            and not mails):
        poll = "n/a" if probes.last_poll is None else f"{(now - probes.last_poll).total_seconds() / 60:.0f} min ago"
        mails.append((f"[AUTOPILOT-WATCHDOG] OK {today}",
                      f"Sender running (pid {probes.daemon.pid}); last poll attempt {poll}; battery {probes.power.pct}% "
                      f"({probes.power.source}); disk {probes.disk_gb:.0f} GB free; Gmail reachable.\n"
                      "If this e-mail does not arrive by 8:30 AM ET on a weekday, the Mac itself is down or asleep: check it."))
        st["daily_ok"] = today
    return mails


def heal_due(st: dict[str, Any], now: datetime) -> bool:
    last = _iso(st.get("heal_at"))
    return last is None or now - last >= timedelta(minutes=HEAL_EVERY_MINUTES)


def heal(problem: Problem, run: Callable[[list[str]], subprocess.CompletedProcess] = sh, agents: Path = AGENTS) -> str:
    target = f"gui/{uid()}"
    if problem.heal == "bootstrap":
        res = run(["launchctl", "bootstrap", target, str(agents / f"{SENDER_LABEL}.plist")])
    elif problem.heal == "kickstart":
        res = run(["launchctl", "kickstart", "-k", f"{target}/{SENDER_LABEL}"])
    else:
        return "none"
    return f"{problem.heal}: " + ("ok" if res.returncode == 0 else f"failed ({(res.stderr or res.stdout).strip()[:80]})")


# -- state, mail ----------------------------------------------------------------------------------------------------------------------------
def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except Exception:                                           # noqa: BLE001
        return {}


def save_state(st: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(path)


def send_self(subject: str, body: str) -> None:
    """To the operator's own address only. Credentials come from .env; nothing but the text above is sent."""
    from core import mail
    from core.config import load_dotenv
    load_dotenv()
    user, password = mail.primary_credentials()
    if not user or not password:
        raise RuntimeError("SMTP_USER / SMTP_APP_PASSWORD are not set in .env")
    msg = EmailMessage()
    from core.mail import sender_address
    msg["From"], msg["To"], msg["Subject"] = sender_address(user), user, subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=mail.ssl_context(), timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def notify_mac(title: str, text: str) -> None:
    with contextlib.suppress(Exception):
        sh(["osascript", "-e", f'display notification {json.dumps(text[:180])} with title {json.dumps(title)}'], timeout=10)


def log(text: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / "watchdog.log").open("a") as fh:
        fh.write(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S} ET  {text}\n")


def is_red(key: str) -> bool:
    return key.split(":")[0] in RED_KEYS


def push_red(key: str, text: str, episode: str) -> bool:
    from engine import push_notify                               # a leaf module (stdlib + core): the watchdog still imports nothing of the sender's
    return push_notify.red(key, text, episode=episode)


def ping_fail(body: str) -> bool:
    from engine import push_notify
    return push_notify.ping_healthcheck("fail", body)


def alert_red(problems: list[Problem], now: datetime, st: dict[str, Any], *, push: Callable[[str, str, str], bool],
              ping: Callable[[str], bool]) -> dict[str, Any]:
    """One push per RED problem per episode (from when it first appears until it clears), and a /fail ping while the sender itself is down."""
    episodes = st.setdefault("episodes", {})
    keys = {p.key for p in problems if is_red(p.key)}
    for gone in [k for k in episodes if k not in keys]:
        episodes.pop(gone)
    pushed = []
    for pr in problems:
        if pr.key in keys:
            episode = episodes.setdefault(pr.key, iso(now))
            try:
                if push(pr.key, pr.text, episode):
                    pushed.append(pr.key)
            except Exception:                                   # noqa: BLE001 - the e-mail alert still goes
                pass
    dead = [p.key for p in problems if p.key.split(":")[0] in DAEMON_KEYS]
    failed = False
    if dead:
        try:
            failed = bool(ping("watchdog: " + ", ".join(dead)))
        except Exception:                                       # noqa: BLE001
            pass
    return {"pushed": pushed, "pinged_fail": failed}


def run_check(now: datetime, probes: Probes, st: dict[str, Any], *, dry_run: bool = False, do_heal: bool = False,
              send: Callable[[str, str], None] = send_self, run: Callable[[list[str]], subprocess.CompletedProcess] = sh,
              push: Callable[[str, str, str], bool] = push_red, ping: Callable[[str], bool] = ping_fail) -> dict[str, Any]:
    problems = decide(probes, now, st)
    report: dict[str, Any] = {"problems": [p.key for p in problems], "mails": [], "healed": None, "mail_error": None, "pushed": [], "pinged_fail": False}
    if not dry_run:
        report.update(alert_red(problems, now, st, push=push, ping=ping))
    if do_heal and not dry_run and heal_due(st, now):
        fixable = next((p for p in problems if p.heal), None)
        if fixable:
            report["healed"] = heal(fixable, run)
            st["heal_at"] = iso(now)
    planned = plan_mail(problems, now, st, probes)
    for subject, body in planned:
        if report["healed"]:
            body += f"\n\nAuto-repair attempted: {report['healed']}."
        report["mails"].append(subject)
        if dry_run:
            continue
        try:
            send(subject, body)
        except Exception as exc:                                # noqa: BLE001 - the alert path must never crash the check
            report["mail_error"] = type(exc).__name__
            notify_mac("Autopilot watchdog", subject)
            # a mail that did not go out must be tried again next run: forget that it was sent
            for pr in problems:
                st.get("alerts", {}).pop(pr.key, None)
            st["daily_ok"] = None
    if not dry_run:
        st["last_run"] = iso(now)
    return report


# -- enable / disable ----------------------------------------------------------------------------------------------------------------------
def watchdog_plist() -> dict[str, Any]:
    return {"Label": WATCHDOG_LABEL,
            "ProgramArguments": [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "autopilot_watchdog.py"), "--check", "--heal"],
            "WorkingDirectory": str(ROOT), "StartInterval": 600, "RunAtLoad": True,
            "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "TZ": "America/New_York", "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
            "StandardOutPath": str(LOG_DIR / "watchdog.log"), "StandardErrorPath": str(LOG_DIR / "watchdog.log")}


def install_watchdog_plist(agents: Path = AGENTS, dry_run: bool = False) -> Path:
    """Writes the watchdog's plist as `.plist.disabled` (launchd ignores it) unless a live one is already there."""
    live, off = agents / f"{WATCHDOG_LABEL}.plist", agents / f"{WATCHDOG_LABEL}.plist.disabled"
    if live.exists() or off.exists():
        return live if live.exists() else off
    if not dry_run:
        agents.mkdir(parents=True, exist_ok=True)
        with off.open("wb") as fh:
            plistlib.dump(watchdog_plist(), fh)
    return off


def set_enabled(on: bool, *, dry_run: bool = False, agents: Path = AGENTS,
                run: Callable[[list[str]], subprocess.CompletedProcess] = sh) -> list[str]:
    """Friday's one command. ON: write the watchdog plist if it is missing, rename both `.disabled` plists, bootstrap the sender then the
    watchdog. OFF: bootout both, rename both back. Returns the steps (and runs them unless dry_run)."""
    steps: list[str] = []
    target = f"gui/{uid()}"
    install_watchdog_plist(agents, dry_run)
    for label in (SENDER_LABEL, WATCHDOG_LABEL):
        live, off = agents / f"{label}.plist", agents / f"{label}.plist.disabled"
        if on:
            if not live.exists() and not off.exists():
                steps.append(f"MISSING {live} (and no .disabled copy)")
                continue
            if off.exists() and not live.exists():
                steps.append(f"rename {off.name} -> {live.name}")
                if not dry_run:
                    off.rename(live)
            try:
                with (live if live.exists() else off).open("rb") as fh:
                    plistlib.load(fh)
            except Exception as exc:                            # noqa: BLE001 - never load a plist launchd would reject
                steps.append(f"INVALID {live.name}: {type(exc).__name__}; not loaded")
                continue
            if not dry_run and run(["launchctl", "print", f"{target}/{label}"]).returncode == 0:
                steps.append(f"{label} is already loaded")
                continue
            steps.append(f"launchctl bootstrap {target} {live.name}")
            if not dry_run:
                res = run(["launchctl", "bootstrap", target, str(live)])
                if res.returncode != 0:
                    steps.append(f"  -> bootstrap failed: {(res.stderr or res.stdout).strip()[:100]}")
        else:
            steps.append(f"launchctl bootout {target}/{label}")
            if not dry_run:
                run(["launchctl", "bootout", f"{target}/{label}"])
            if live.exists():
                steps.append(f"rename {live.name} -> {off.name}")
                if not dry_run:
                    live.rename(off)
    return steps


def status_text(now: datetime, probes: Probes, st: dict[str, Any]) -> dict[str, Any]:
    probe_state = json.loads(json.dumps(st))                    # decide() bumps counters: do it on a copy so --status changes nothing
    problems = decide(probes, now, probe_state)
    d = probes.daemon
    return {"now_et": f"{now.astimezone(ET):%a %Y-%m-%d %H:%M}", "intent": "ON" if d.intent else "OFF (plist is .disabled or missing)",
            "launchd": ("running pid %s" % d.pid) if d.running else ("loaded, no process" if d.loaded else "not loaded"),
            "last_poll_attempt": probes.last_poll.astimezone(ET).strftime("%a %H:%M") if probes.last_poll else None,
            "battery": f"{probes.power.pct}% {probes.power.source}{'' if probes.power.charging is None else (', charging' if probes.power.charging else ', not charging')}",
            "disk_free_gb": round(probes.disk_gb, 1), "gmail_mail_port": "ok" if probes.dns_ok else "UNREACHABLE (TLS to imap.gmail.com:993 fails)",
            "problems": [f"{p.key}: {p.text}" for p in problems] or "none"}


def table_rows(now: datetime, path: Path = SENDER_STATE, lock: Path = WRITER_LOCK) -> tuple[list[dict[str, Any]], str | None]:
    """The sender's last health table (it writes a snapshot every 15 minutes), with the read / send checkpoints and the lock holder read fresh. Returns
    (rows, snapshot time). The watchdog computes no caps or queues of its own: that is the sender's code."""
    state = _sender_state(path)
    snapshot = state.get("status_snapshot") or {}
    accounts = state.get("accounts") or {}
    try:
        holder = json.loads(lock.read_text())
        host = str(holder.get("host") or "none").split(".")[0]
    except Exception:                                           # noqa: BLE001
        host = "none"
    rows = [dict(r) for r in snapshot.get("rows") or []] or [{"mailbox": k, "id": k} for k in sorted(accounts)]
    for row in rows:
        a = accounts.get(row.get("id")) or {}
        for key, source in (("last_auth_read_ok", "last_auth_read_ok"), ("last_smtp_accept", "last_smtp_accept")):
            dt = _iso(a.get(source))
            row[key] = f"{dt.astimezone(ET):%a %H:%M}" if dt else row.get(key)
        row["writer_host"] = host
        fails, last = int(a.get("poll_fail") or 0), _iso(a.get("last_auth_read_ok"))
        if fails >= MAILBOX_FAILS_BEFORE_ALERT:
            row["health"] = f"RED: {fails} failed reads"
        elif last is not None and now - last > timedelta(minutes=POLL_STALE_MINUTES):
            row["health"] = f"RED: stale {int((now - last).total_seconds() // 60)} min"
        elif not row.get("health"):
            row["health"] = "ok"
    return rows, snapshot.get("at")


def render_status(now: datetime, probes: Probes, st: dict[str, Any]) -> str:
    from engine import telemetry as tm                          # the shared table layout (stdlib only)
    info = status_text(now, probes, st)
    rows, at = table_rows(now)
    snap = _iso(at)
    lines = [f"MAC WATCHDOG  {info['now_et']} ET  intent {info['intent']}  sender {info['launchd']}",
             tm.render_mailbox_table(rows) if rows else "(no mailbox state yet: the sender has not run here)",
             f"table as of {snap.astimezone(ET):%a %H:%M} ET" if snap else "no snapshot yet", "",
             f"last poll attempt {info['last_poll_attempt']}; battery {info['battery']}; disk {info['disk_free_gb']} GB; Gmail {info['gmail_mail_port']}",
             "problems: " + ("none" if info["problems"] == "none" else "")]
    if info["problems"] != "none":
        lines += [f"  - {p}" for p in info["problems"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="one run: probe, decide, e-mail the operator, optionally repair")
    ap.add_argument("--status", action="store_true", help="the per-mailbox table and what the watchdog sees; sends nothing, repairs nothing, writes nothing")
    ap.add_argument("--json", action="store_true", help="with --status: machine-readable")
    ap.add_argument("--install", action="store_true", help="write the watchdog's plist as .plist.disabled (launchd ignores it); loads nothing")
    ap.add_argument("--enable", action="store_true", help="rename both .disabled plists and bootstrap the sender + this watchdog")
    ap.add_argument("--disable", action="store_true", help="bootout both and rename them to .disabled")
    ap.add_argument("--heal", action="store_true", help="with --check: bootstrap / kickstart the sender when the operator wants it on and it is down")
    ap.add_argument("--dry-run", action="store_true", help="show what would be mailed / renamed / loaded; do nothing")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    if args.install:
        print(f"watchdog plist: {install_watchdog_plist(dry_run=args.dry_run)}")
        return 0
    if args.enable or args.disable:
        for step in set_enabled(bool(args.enable), dry_run=args.dry_run):
            print(("[dry-run] " if args.dry_run else "") + step)
        return 0
    probes = collect()
    st = load_state()
    if args.status or not args.check:
        print(json.dumps({**status_text(now, probes, st), "table": table_rows(now)[0]}, indent=1) if args.json else render_status(now, probes, st))
        return 0
    report = run_check(now, probes, st, dry_run=args.dry_run, do_heal=args.heal)
    if not args.dry_run:
        save_state(st)
    log(json.dumps(report))
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
