#!/usr/bin/env python3
"""Independent health check for the 24/7 sender on the Linux VM (systemd). The Linux twin of scripts/autopilot_watchdog.py (macOS / launchd).

It imports nothing from the sender's own code: only the standard library plus core.mail / core.config (certifi TLS context, the primary mailbox's
credentials from .env). It runs as `wholesale-watchdog.service`, fired every 10 minutes by `wholesale-watchdog.timer`.

What it checks (every outside fact comes through `collect()`, so the decision logic is pure and testable):
  * the sender service is active (`systemctl is-active wholesale-autopilot.service`)
  * the sender's last poll attempt (data/overnight_drops/national_send_state.json, poll.last_poll) is not older than 25 minutes inside 8 AM-9 PM ET
  * free disk is at least 3 GB, free RAM + swap is not nearly gone
  * a TLS handshake (no login) to imap.gmail.com:993 and smtp.gmail.com:465 works
  * the Mac does not also own the state (data/MAC_ACTIVE next to a running sender = two senders = double sends)

What it does: pushes each RED problem (sender down / hung, a mailbox, two owners) to the phone once per episode (engine/push_notify.py), pings
HEALTHCHECKS_PING_URL/fail while the sender itself is down, and e-mails ONLY the operator's own inbox (subject prefix "[CLOUD-WATCHDOG]", counts and times only, never a street, name or price), the same
problem at most once per 3 hours, one all-clear when it clears, and ONE "OK" mail a day after 8 AM. With --heal it restarts the sender when it is dead or
hung, at most every 30 minutes.

Intent: the sender is wanted ON only when data/CLOUD_ACTIVE exists, data/MAC_ACTIVE does not, and the unit is enabled. Anything else (the move has not happened
yet, a rollback to the Mac, `systemctl disable`) is a planned pause: silent, nothing is healed.

    python deploy/cloud_watchdog.py --status                  # what it sees; sends nothing, repairs nothing, writes nothing
    python deploy/cloud_watchdog.py --check --dry-run         # what it WOULD mail / restart; sends nothing, changes nothing
    python deploy/cloud_watchdog.py --check [--heal]          # one run (what the timer does)
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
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

SERVICE = "wholesale-autopilot.service"
SENDER_STATE = ROOT / "data" / "overnight_drops" / "national_send_state.json"
CLOUD_MARK = ROOT / "data" / "CLOUD_ACTIVE"
MAC_MARK = ROOT / "data" / "MAC_ACTIVE"
STATE_PATH = ROOT / "data" / "cloud_watchdog_state.json"
LOG_DIR = ROOT / "logs"
ET = ZoneInfo("America/New_York")
SUBJECT = "[CLOUD-WATCHDOG]"

MAILBOX_FAILS_BEFORE_ALERT = 2   # consecutive failed authenticated reads of ONE mailbox before the watchdog calls it unhealthy
POLL_HOURS = (8, 21)            # the sender polls (and stamps last_poll) inside this window only
POLL_STALE_MINUTES = 25         # polls are due every 5 minutes: this long with no attempt = hung
SERVICE_GRACE_MINUTES = 10      # a service that started less than this long ago has not had time to poll yet
MIN_DISK_GB = 3.0
MIN_AVAILABLE_MB = 150          # MemAvailable + SwapFree below this = about to be OOM-killed
REPEAT_HOURS = 3                # the same problem is mailed at most this often
NET_FAILS_BEFORE_ALERT = 3      # consecutive runs (~30 minutes)
RED_KEYS = ("service-down", "service-hung", "double-owner", "mailbox-auth", "mailbox-stale")
DAEMON_KEYS = ("service-down", "service-hung", "double-owner")     # these also ping the health check /fail
HEAL_EVERY_MINUTES = 30
DAILY_OK_FROM_HOUR = 8
GMAIL_PROBES = (("imap.gmail.com", 993), ("smtp.gmail.com", 465))


# -- data ---------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Unit:
    wanted: bool = False            # CLOUD_ACTIVE present, MAC_ACTIVE absent, unit enabled
    state: str = "unknown"          # systemctl is-active: active | inactive | failed | activating | unknown
    age_seconds: float | None = None  # how long it has been active (None = unknown / not active)


@dataclass
class Probes:
    unit: Unit = field(default_factory=Unit)
    mac_active: bool = False
    last_poll: datetime | None = None
    disk_gb: float = 100.0
    available_mb: float = 10_000.0  # MemAvailable + SwapFree
    net_ok: bool = True
    mailbox_reads: list[dict[str, Any]] = field(default_factory=list)   # per mailbox: {id, fails, last_ok}: the AUTHENTICATED-read checkpoint, not the pre-loop attempt stamp
    continuous: bool = False        # the 24/7 runner reads at night too (state runner.mode "continuous")
    capacity: dict[str, Any] = field(default_factory=dict)   # the sender's status snapshot: {"at", "rows": [{"id", "sent_cap", "queue_eligible", ...}]}


@dataclass
class Problem:
    key: str
    text: str
    heal: str | None = None         # "restart"


# -- probes -------------------------------------------------------------------------------------------------------------------------------
def sh(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe_unit(run: Callable[[list[str]], subprocess.CompletedProcess] = sh, cloud_mark: Path = CLOUD_MARK, mac_mark: Path = MAC_MARK) -> Unit:
    u = Unit()
    try:
        enabled = run(["systemctl", "is-enabled", SERVICE]).stdout.strip() == "enabled"
        u.state = run(["systemctl", "is-active", SERVICE]).stdout.strip() or "unknown"
        if u.state == "active":
            mono = run(["systemctl", "show", "-p", "ActiveEnterTimestampMonotonic", "--value", SERVICE]).stdout.strip()
            up = float(Path("/proc/uptime").read_text().split()[0])
            if mono.isdigit() and int(mono) > 0:
                u.age_seconds = max(0.0, up - int(mono) / 1e6)
    except Exception:                                           # noqa: BLE001 - systemctl itself failing = unknown
        enabled = False
    u.wanted = enabled and cloud_mark.exists() and not mac_mark.exists()
    return u


def probe_last_poll(path: Path = SENDER_STATE) -> datetime | None:
    try:
        raw = json.loads(path.read_text()).get("poll", {}).get("last_poll")
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except Exception:                                           # noqa: BLE001
        return None


def probe_mailbox_reads(path: Path = SENDER_STATE) -> list[dict[str, Any]]:
    """Each mailbox's consecutive failed authenticated reads and the time of its last successful one (written by national_autopilot.tick_poll only after a successful
    read). The primary's state lives in the same `accounts` map. Unreadable state = [] (the hung-poll check still covers a dead sender)."""
    try:
        accounts = json.loads(path.read_text()).get("accounts") or {}
        return [{"id": k, "fails": int((v or {}).get("poll_fail") or 0), "last_ok": (v or {}).get("last_auth_read_ok"), "error": (v or {}).get("last_auth_error")}
                for k, v in sorted(accounts.items()) if isinstance(v, dict) and ("poll_fail" in v or "last_auth_read_ok" in v)]
    except Exception:                                           # noqa: BLE001
        return []


def probe_capacity(path: Path = SENDER_STATE) -> dict[str, Any]:
    """The per-mailbox snapshot national_autopilot.one_cycle writes every 15 minutes (sent / cap, what the queue could send). {} if unreadable."""
    try:
        snap = json.loads(path.read_text()).get("status_snapshot") or {}
        return snap if isinstance(snap, dict) else {}
    except Exception:                                           # noqa: BLE001
        return {}


CAPACITY_CHECK_FROM = (14, 0)     # v5.6 item 25: from 2 PM ET on a weekday ...
CAPACITY_CHECK_UNTIL = (18, 0)    # ... to the end of the cold day
CAPACITY_SHARE = 0.5              # a mailbox under half of its own cap ...
CAPACITY_MIN_ELIGIBLE = 50        # ... while the queue has at least this many items it could send
CAPACITY_SNAPSHOT_MAX_AGE = timedelta(minutes=45)


def capacity_problems(snapshot: dict[str, Any], now: datetime) -> list[Problem]:
    """v5.6 item 25 / v6.1 item 1: on a weekday from 2 PM ET, every HEALTHY mailbox (not paused, fragile or failing to read) under 50% of its own 24-hour cap while the queue holds 50+ eligible items is a
    problem (Dec 8: 108 of ~282 sent with 533 deals queued, and nothing said so). Reads the sender's status snapshot only (no network); a
    snapshot older than 45 minutes says nothing (the hung-poll check covers a dead sender)."""
    n = now.astimezone(ET)
    if n.weekday() >= 5 or not (CAPACITY_CHECK_FROM <= (n.hour, n.minute) < CAPACITY_CHECK_UNTIL):
        return []
    at = _iso(snapshot.get("at"))
    if at is None or now - at > CAPACITY_SNAPSHOT_MAX_AGE:
        return []
    rows = [r for r in snapshot.get("rows") or [] if isinstance(r, dict)]
    eligible = max((int(r.get("queue_eligible") or 0) for r in rows), default=0)
    if eligible < CAPACITY_MIN_ELIGIBLE:
        return []
    out = []
    for r in rows:
        try:
            used, cap = (int(x) for x in str(r.get("sent_cap") or "").split("/", 1))
        except ValueError:
            continue
        health = str(r.get("health") or "ok")
        if not health.startswith("ok"):                         # v6.1 item 1: only a HEALTHY mailbox under half its cap is a problem
            continue
        if cap > 0 and used < CAPACITY_SHARE * cap:
            why = f" ({health})" if health != "ok" else ""
            out.append(Problem(f"under-capacity:{r.get('id')}",
                               f"mailbox {r.get('id')} has sent {used} of its {cap} in 24 hours at {n:%I:%M %p} ET with {eligible} items eligible in "
                               f"the queue{why}: " + ("; ".join(r.get("skips") or []) or "check its pause, gap and the sender log")
                               + " (national_autopilot.py --fill-report)"))
    return out


def probe_continuous(path: Path = SENDER_STATE) -> bool:
    try:
        return (json.loads(path.read_text()).get("runner") or {}).get("mode") == "continuous"
    except Exception:                                           # noqa: BLE001
        return False


def parse_meminfo(text: str) -> float:
    """MemAvailable + SwapFree in MB from /proc/meminfo text."""
    kb: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            kb[parts[0]] = int(parts[1])
    return (kb.get("MemAvailable", 0) + kb.get("SwapFree", 0)) / 1024.0


def probe_memory(path: str = "/proc/meminfo") -> float:
    try:
        return parse_meminfo(Path(path).read_text())
    except Exception:                                           # noqa: BLE001 - unreadable = do not alarm
        return 10_000.0


def probe_tls(host: str, port: int) -> bool:
    """TCP connect + TLS handshake, no login, nothing sent. DNS alone is not enough: a firewall can accept the connection and drop the handshake."""
    try:
        from core import mail
        with socket.create_connection((host, port), timeout=8) as raw:
            with mail.ssl_context().wrap_socket(raw, server_hostname=host):
                return True
    except Exception:                                           # noqa: BLE001
        return False


def collect() -> Probes:
    return Probes(unit=probe_unit(), mac_active=MAC_MARK.exists(), last_poll=probe_last_poll(), mailbox_reads=probe_mailbox_reads(), disk_gb=shutil.disk_usage(ROOT).free / 1e9,
                  available_mb=probe_memory(), net_ok=all(probe_tls(h, p) for h, p in GMAIL_PROBES), continuous=probe_continuous(),
                  capacity=probe_capacity())


# -- the decision (pure) ------------------------------------------------------------------------------------------------------------------------
def in_poll_window(now: datetime) -> bool:
    n = now.astimezone(ET)
    return POLL_HOURS[0] <= n.hour < POLL_HOURS[1]


def _iso(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


def iso_age(then: datetime | None, now: datetime) -> str:
    return "never" if then is None else f"{int((now - then).total_seconds() // 60)} min ago"


def iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def decide(p: Probes, now: datetime, st: dict[str, Any]) -> list[Problem]:
    """What is wrong right now. Intent off (CLOUD_ACTIVE missing, MAC_ACTIVE present, unit disabled) = nothing is wrong: a planned pause is silent."""
    out: list[Problem] = []
    st["net_fail"] = 0 if p.net_ok else int(st.get("net_fail") or 0) + 1
    if p.mac_active and p.unit.state == "active":
        out.append(Problem("double-owner", "data/MAC_ACTIVE exists but the cloud sender is running: the Mac and the VM must never both own the state "
                           "(stop one now: `sudo systemctl stop wholesale-autopilot` here, or run deploy/sync_to_cloud.sh --rollback on the Mac)"))
    if not p.unit.wanted:
        return out
    if p.unit.state != "active":
        out.append(Problem("service-down", f"the sender service is {p.unit.state}", "restart"))
    elif (p.continuous or in_poll_window(now)) and (p.last_poll is None or now - p.last_poll > timedelta(minutes=POLL_STALE_MINUTES)):
        young = p.unit.age_seconds is not None and p.unit.age_seconds < SERVICE_GRACE_MINUTES * 60
        if not young:
            age = "never" if p.last_poll is None else f"{(now - p.last_poll).total_seconds() / 60:.0f} min ago"
            out.append(Problem("service-hung", f"the sender service is active but its last poll attempt was {age}; it is hung", "restart"))
    for mb in p.mailbox_reads:                                  # an active mailbox that can no longer authenticate is unhealthy even while the daemon "polls" on schedule
        last = _iso(mb.get("last_ok"))
        if int(mb.get("fails") or 0) >= MAILBOX_FAILS_BEFORE_ALERT:
            out.append(Problem(f"mailbox-auth:{mb['id']}", f"mailbox {mb['id']} failed its authenticated read {mb['fails']} polls in a row "
                                                           f"({mb.get('error') or 'error'}); last good read {iso_age(last, now)}: replies there are not being seen (check its app password / 2-step sign-in)"))
        elif (p.continuous or in_poll_window(now)) and last is not None and now - last > timedelta(minutes=POLL_STALE_MINUTES):
            out.append(Problem(f"mailbox-stale:{mb['id']}", f"mailbox {mb['id']} has had no successful authenticated read for {iso_age(last, now)}"))
    if st["net_fail"] >= NET_FAILS_BEFORE_ALERT:
        out.append(Problem("network-down", f"a TLS handshake to Gmail's mail ports (imap.gmail.com:993 / smtp.gmail.com:465) failed {st['net_fail']} checks in a row "
                                           f"(~{st['net_fail'] * 10} min): nothing can be read or sent (firewall, VM network or Google blocking this IP range)"))
    if p.unit.state == "active":
        out.extend(capacity_problems(p.capacity, now))
        try:
            from engine import watchdog_invariants
            for k, msg in watchdog_invariants.evaluate_hourly_invariants(now, root=ROOT):
                out.append(Problem(k, msg))
        except Exception:  # noqa: BLE001
            pass
    if p.disk_gb < MIN_DISK_GB:
        out.append(Problem("disk-low", f"only {p.disk_gb:.1f} GB of disk is free (the sender stops under 0.3 GB)"))
    if p.available_mb < MIN_AVAILABLE_MB:
        out.append(Problem("memory-low", f"only {p.available_mb:.0f} MB of RAM + swap is free: the kernel may kill the sender (check `free -m` and the swapfile)"))
    return out


def plan_mail(problems: list[Problem], now: datetime, st: dict[str, Any], probes: Probes) -> list[tuple[str, str]]:
    """The e-mails this run should send: one for new / repeating problems, one all-clear when the last one cleared, one daily OK."""
    mails: list[tuple[str, str]] = []
    alerts = st.setdefault("alerts", {})
    due = [pr for pr in problems if (_iso(alerts.get(pr.key)) is None or now - _iso(alerts.get(pr.key)) >= timedelta(hours=REPEAT_HOURS))]  # type: ignore[operator]
    if due:
        lines = [f"- {pr.text}" for pr in due]
        mails.append((f"{SUBJECT} {len(due)} problem(s): " + ", ".join(pr.key for pr in due),
                      "The cloud sender needs attention:\n\n" + "\n".join(lines) +
                      f"\n\nChecked {now.astimezone(ET):%a %b %d %I:%M %p} ET. On the VM: `journalctl -u wholesale-autopilot -n 100` and "
                      "`.venv/bin/python deploy/cloud_watchdog.py --status`."))
    for pr in due:
        alerts[pr.key] = iso(now)
    open_keys = set(st.get("open") or [])
    now_keys = {pr.key for pr in problems}
    cleared = sorted(open_keys - now_keys)
    if cleared and not problems:
        mails.append((f"{SUBJECT} all clear", f"Cleared since the last alert: {', '.join(cleared)}.\nChecked {now.astimezone(ET):%a %I:%M %p} ET."))
    st["open"] = sorted(now_keys)
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    if probes.unit.wanted and not problems and now.astimezone(ET).hour >= DAILY_OK_FROM_HOUR and st.get("daily_ok") != today and not mails:
        poll = "n/a" if probes.last_poll is None else f"{(now - probes.last_poll).total_seconds() / 60:.0f} min ago"
        mails.append((f"{SUBJECT} OK {today}",
                      f"Sender service active; last poll attempt {poll}; disk {probes.disk_gb:.0f} GB free; RAM + swap {probes.available_mb:.0f} MB free; "
                      "Gmail mail ports reachable.\nIf this e-mail does not arrive by 8:30 AM ET, the VM itself is down or the watchdog timer stopped: "
                      "check it in the Google Cloud console."))
        st["daily_ok"] = today
    return mails


def heal_due(st: dict[str, Any], now: datetime) -> bool:
    last = _iso(st.get("heal_at"))
    return last is None or now - last >= timedelta(minutes=HEAL_EVERY_MINUTES)


def heal(problem: Problem, run: Callable[[list[str]], subprocess.CompletedProcess] = sh) -> str:
    if problem.heal != "restart":
        return "none"
    cmd = ["systemctl", "restart", SERVICE] if os.geteuid() == 0 else ["sudo", "-n", "systemctl", "restart", SERVICE]
    res = run(cmd)
    return "restart: " + ("ok" if res.returncode == 0 else f"failed ({(res.stderr or res.stdout).strip()[:80]})")


# -- state, mail --------------------------------------------------------------------------------------------------------------------------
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
    from engine.desk_alerts import legacy
    legacy(subject, body)


def log(text: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / "cloud_watchdog.log").open("a") as fh:
        fh.write(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S} ET  {text}\n")


def push_red(key: str, text: str, episode: str) -> bool:
    from engine import push_notify                               # a leaf module (stdlib + core): the watchdog imports nothing of the sender's
    return push_notify.red(key, text, episode=episode)


def ping_fail(body: str) -> bool:
    from engine import push_notify
    return push_notify.ping_healthcheck("fail", body)


def alert_red(problems: list[Problem], now: datetime, st: dict[str, Any], *, push: Callable[[str, str, str], bool], ping: Callable[[str], bool]) -> dict[str, Any]:
    """One push per RED problem per episode (first seen until cleared), and a /fail ping while the sender itself is down."""
    episodes = st.setdefault("episodes", {})
    red = [p for p in problems if p.key.split(":")[0] in RED_KEYS]
    for gone in [k for k in episodes if k not in {p.key for p in red}]:
        episodes.pop(gone)
    pushed = []
    for pr in red:
        episode = episodes.setdefault(pr.key, iso(now))
        try:
            if push(pr.key, pr.text, episode):
                pushed.append(pr.key)
        except Exception:                                       # noqa: BLE001 - the e-mail alert still goes
            pass
    dead = [p.key for p in problems if p.key.split(":")[0] in DAEMON_KEYS]
    failed = False
    if dead:
        try:
            failed = bool(ping("cloud watchdog: " + ", ".join(dead)))
        except Exception:                                       # noqa: BLE001
            pass
    return {"pushed": pushed, "pinged_fail": failed}


def run_check(now: datetime, probes: Probes, st: dict[str, Any], *, dry_run: bool = False, do_heal: bool = False,
              send: Callable[[str, str], None] = send_self, run: Callable[[list[str]], subprocess.CompletedProcess] = sh,
              push: Callable[[str, str, str], bool] = push_red, ping: Callable[[str], bool] = ping_fail) -> dict[str, Any]:
    """One watchdog run. With dry_run nothing is sent, restarted or recorded in `st` that would change the next run."""
    work = copy.deepcopy(st) if dry_run else st
    problems = decide(probes, now, work)
    report: dict[str, Any] = {"problems": [p.key for p in problems], "mails": [], "healed": None, "mail_error": None, "pushed": [], "pinged_fail": False}
    if not dry_run:
        report.update(alert_red(problems, now, work, push=push, ping=ping))
    if do_heal and not dry_run and heal_due(work, now):
        fixable = next((p for p in problems if p.heal), None)
        if fixable:
            report["healed"] = heal(fixable, run)
            work["heal_at"] = iso(now)
    if send is send_self and not dry_run:
        from engine.desk_alerts import emit
        if probes.disk_gb < 2:
            emit("SYSTEM_FAILURE", "disk", "Less than 2 GB of disk space remains on wholesale-vm.")
        if report.get("healed") and "failed" in report["healed"]:
            emit("SYSTEM_FAILURE", SERVICE, "Automatic restart failed. Inspect the service journal.")
        elif work.get("restart_pending") and any(p.heal for p in problems):
            emit("SYSTEM_FAILURE", SERVICE, "The service is still unhealthy after its automatic restart.")
        work["restart_pending"] = bool(report.get("healed") and "ok" in report["healed"])
        for mb in probes.mailbox_reads:
            if mb.get("fails") and any(t in str(mb.get("error","")).lower() for t in ("auth","credential","sign-in")):
                emit("API_OR_AUTH_EXHAUSTED", mb["id"], "IMAP authentication failed. Check this mailbox's credentials.")
    for subject, body in plan_mail(problems, now, work, probes):
        if report["healed"]:
            body += f"\n\nAuto-repair attempted: {report['healed']}."
        report["mails"].append(subject)
        if dry_run:
            continue
        try:
            send(subject, body)
        except Exception as exc:                                # noqa: BLE001 - the alert path must never crash the check
            report["mail_error"] = type(exc).__name__
            for pr in problems:                                 # a mail that did not go out must be tried again next run
                work.get("alerts", {}).pop(pr.key, None)
            work["daily_ok"] = None
    if not dry_run:
        work["last_run"] = iso(now)
    return report


def status_text(now: datetime, probes: Probes, st: dict[str, Any]) -> dict[str, Any]:
    probe_state = copy.deepcopy(st)                             # decide() bumps counters: do it on a copy so --status changes nothing
    problems = decide(probes, now, probe_state)
    u = probes.unit
    return {"now_et": f"{now.astimezone(ET):%a %Y-%m-%d %H:%M}",
            "intent": "ON" if u.wanted else "OFF (CLOUD_ACTIVE missing, MAC_ACTIVE present, or the unit is disabled)",
            "service": u.state, "service_age_min": None if u.age_seconds is None else round(u.age_seconds / 60, 1),
            "mac_active_marker": probes.mac_active,
            "last_poll_attempt": probes.last_poll.astimezone(ET).strftime("%a %H:%M") if probes.last_poll else None,
            "disk_free_gb": round(probes.disk_gb, 1), "ram_plus_swap_free_mb": round(probes.available_mb),
            "mailbox_reads": {m["id"]: ("ok" if int(m.get("fails") or 0) < MAILBOX_FAILS_BEFORE_ALERT else f"FAILING x{m['fails']}") for m in probes.mailbox_reads},
            "gmail_mail_ports": "ok" if probes.net_ok else "UNREACHABLE (TLS to imap.gmail.com:993 / smtp.gmail.com:465 fails)",
            "problems": [f"{p.key}: {p.text}" for p in problems] or "none"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="one run: probe, decide, e-mail the operator, optionally restart the sender")
    ap.add_argument("--status", action="store_true", help="print what the watchdog sees; sends nothing, repairs nothing, writes nothing")
    ap.add_argument("--heal", action="store_true", help="with --check: restart the sender when it is wanted ON and it is dead or hung")
    ap.add_argument("--dry-run", action="store_true", help="with --check: show what would be mailed / restarted; do nothing")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    probes = collect()
    st = load_state()
    if args.status or not args.check:
        print(json.dumps(status_text(now, probes, st), indent=1))
        return 0
    report = run_check(now, probes, st, dry_run=args.dry_run, do_heal=args.heal)
    if not args.dry_run:
        with contextlib.suppress(OSError):
            save_state(st)
            log(json.dumps(report))
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
