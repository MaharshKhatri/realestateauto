#!/usr/bin/env bash
# gcp_e2_micro_setup.sh - turn a fresh Ubuntu 24.04 e2-micro VM into the 24/7 home of the standalone sender.
#
# Runs ON the VM as a normal user that has sudo (the default user of a Google Cloud Ubuntu image). Idempotent: safe to re-run.
#
#   deploy/gcp_e2_micro_setup.sh [--check] [--force] [--with-sniper] [--branch NAME] [--repo URL]
#
#   --check         verify only; change nothing (exit 1 if a required piece is missing)
#   --force         start the sender even though data/MAC_ACTIVE exists (the marker is moved aside). Only when the Mac sender is really off.
#   --with-sniper   also install homeharvest (pandas, numpy: ~150 MB) for the daily back-on-market sniper. The sender itself does not need it.
#   --branch NAME   clone / check out this branch (default: the repository's default branch)
#   --repo URL      clone from another URL (default: the operator's GitHub repository)
#
# What it does, in order: apt packages, timezone, 2 GB swap, repository, venv + ONLY the dependencies the sender needs (deploy/requirements-cloud.txt),
# directories and permissions, a Gmail TLS-handshake test (NO login, nothing sent), systemd units + logrotate + a one-line sudoers rule, then it
# enables the units. The units start only when data/CLOUD_ACTIVE exists (written by deploy/sync_to_cloud.sh) and data/MAC_ACTIVE does not, so this
# script can never start a second sender by accident.
set -euo pipefail

REPO_URL_DEFAULT="https://github.com/MaharshKhatri/realestateauto.git"
REPO_URL="${REPO_URL:-$REPO_URL_DEFAULT}"
BRANCH="${BRANCH:-}"
CHECK=0
FORCE=0
WITH_SNIPER=0

while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1 ;;
    --force) FORCE=1 ;;
    --with-sniper) WITH_SNIPER=1 ;;
    --branch) shift; BRANCH="${1:?--branch needs a name}" ;;
    --repo) shift; REPO_URL="${1:?--repo needs a URL}" ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

# -- who and where --------------------------------------------------------------------------------------------------------------------------
if [ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ]; then
  echo "Run this as your normal user (it calls sudo itself), not as root." >&2
  exit 2
fi
APP_USER="${SUDO_USER:-$(id -un)}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
REPO_DIR="$APP_HOME/realestateauto"
VENV_PY="$REPO_DIR/.venv/bin/python"
UNIT_SRC="$REPO_DIR/deploy/systemd"
FAILS=0
WARNS=0

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

say()  { printf '%s\n' "$*"; }
pass() { printf '  PASS  %s\n' "$*"; }
warn() { printf '  WARN  %s\n' "$*"; WARNS=$((WARNS + 1)); }
fail() { printf '  FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
head_() { printf '\n== %s\n' "$*"; }
# act: run a changing command, or in --check mode only say what would change
act() {
  if [ "$CHECK" -eq 1 ]; then printf '  (check mode: would run: %s)\n' "$*"; else "$@"; fi
}
as_user() {
  if [ "$(id -u)" -eq 0 ]; then sudo -u "$APP_USER" -H "$@"; else "$@"; fi
}

PACKAGES=(python3-venv python3-pip git rsync ca-certificates tzdata)

# -- 1. apt packages ------------------------------------------------------------------------------------------------------------------------
step_packages() {
  head_ "1. apt packages"
  local missing=()
  for p in "${PACKAGES[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
  done
  if [ "${#missing[@]}" -eq 0 ]; then pass "all installed: ${PACKAGES[*]}"; return; fi
  if [ "$CHECK" -eq 1 ]; then fail "missing packages: ${missing[*]}"; return; fi
  $SUDO apt-get update -qq
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"
  pass "installed: ${missing[*]}"
}

# -- 2. timezone ----------------------------------------------------------------------------------------------------------------------------
step_timezone() {
  head_ "2. timezone"
  local tz
  tz="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  if [ "$tz" = "America/New_York" ]; then pass "America/New_York"; return; fi
  if [ "$CHECK" -eq 1 ]; then fail "timezone is '${tz:-unknown}', want America/New_York"; return; fi
  $SUDO timedatectl set-timezone America/New_York
  pass "set to America/New_York"
}

# -- 3. swap (1 GB RAM is tight: pip and the sender's helper processes need it) ----------------------------------------------------------------
step_swap() {
  head_ "3. swap (2 GB /swapfile, swappiness 10)"
  if swapon --show=NAME --noheadings 2>/dev/null | grep -q '^/swapfile'; then
    pass "/swapfile active ($(swapon --show=SIZE --noheadings | head -1 | tr -d ' '))"
  elif [ -e /swapfile ]; then
    if [ "$CHECK" -eq 1 ]; then fail "/swapfile exists but is not active"; else $SUDO swapon /swapfile && pass "/swapfile activated"; fi
  elif [ "$CHECK" -eq 1 ]; then
    fail "no /swapfile"
  else
    $SUDO fallocate -l 2G /swapfile 2>/dev/null || $SUDO dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
    $SUDO chmod 600 /swapfile
    $SUDO mkswap /swapfile >/dev/null
    $SUDO swapon /swapfile
    pass "created and activated /swapfile (2 GB)"
  fi
  if grep -qE '^/swapfile[[:space:]]' /etc/fstab; then
    pass "/etc/fstab has /swapfile"
  elif [ "$CHECK" -eq 1 ]; then
    fail "/etc/fstab has no /swapfile line (swap would be gone after a reboot)"
  else
    echo '/swapfile none swap sw 0 0' | $SUDO tee -a /etc/fstab >/dev/null
    pass "added /swapfile to /etc/fstab"
  fi
  local swappiness
  swappiness="$(sysctl -n vm.swappiness 2>/dev/null || echo '?')"
  if [ "$swappiness" = "10" ] && [ -f /etc/sysctl.d/99-wholesale.conf ]; then
    pass "vm.swappiness=10 (persistent)"
  elif [ "$CHECK" -eq 1 ]; then
    fail "vm.swappiness is $swappiness (want 10, persisted in /etc/sysctl.d/99-wholesale.conf)"
  else
    echo 'vm.swappiness=10' | $SUDO tee /etc/sysctl.d/99-wholesale.conf >/dev/null
    $SUDO sysctl -q -p /etc/sysctl.d/99-wholesale.conf
    pass "vm.swappiness=10"
  fi
}

# -- 4. repository --------------------------------------------------------------------------------------------------------------------------
step_repo() {
  head_ "4. repository ($REPO_DIR)"
  if [ -d "$REPO_DIR/.git" ]; then
    if [ "$CHECK" -eq 1 ]; then
      pass "git checkout present at $(as_user git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo '?')"
    else
      if [ -n "$BRANCH" ]; then as_user git -C "$REPO_DIR" checkout -q "$BRANCH"; fi
      if as_user git -C "$REPO_DIR" pull -q --ff-only; then
        pass "git pull --ff-only: now at $(as_user git -C "$REPO_DIR" rev-parse --short HEAD)"
      else
        warn "git pull --ff-only failed (local changes or a diverged branch); keeping the code that is here"
      fi
    fi
  elif [ -f "$REPO_DIR/scripts/national_autopilot.py" ]; then
    warn "code is present but is not a git checkout (copied by sync_to_cloud.sh --with-code); not pulling"
  elif [ "$CHECK" -eq 1 ]; then
    fail "no repository at $REPO_DIR"
  else
    local args=(clone -q)
    if [ -n "$BRANCH" ]; then args+=(--branch "$BRANCH"); fi
    as_user git "${args[@]}" "$REPO_URL" "$REPO_DIR"
    pass "cloned $REPO_URL"
  fi
  if [ ! -f "$REPO_DIR/scripts/national_autopilot.py" ]; then fail "scripts/national_autopilot.py is missing in $REPO_DIR"; fi
  if [ ! -d "$UNIT_SRC" ]; then fail "deploy/systemd is missing in $REPO_DIR (push the deploy/ folder to GitHub, or run sync_to_cloud.sh --with-code)"; fi
}

# -- 5. venv + dependencies -----------------------------------------------------------------------------------------------------------------
IMPORT_TEST='import sys, os, tempfile
tmp = tempfile.mkdtemp()
os.environ["NATIONAL_AUTOPILOT_DROPS"] = tmp          # imports must not touch real data
os.environ["NATIONAL_AUTOPILOT_LOGS"] = tmp
os.environ["AI_LEDGER_PATH"] = os.path.join(tmp, "ledger.json")
os.environ["WHOLESALING_ENV_FILE"] = os.path.join(tmp, "none.env")
sys.path[:0] = [".", "scripts"]
import yaml, certifi, dns.resolver, sqlalchemy
import national_autopilot, mail_hub, autonomous_brain, bom_price_drop_sniper
from engine import anthropic_client, auto_negotiator
print("ok")'

step_venv() {
  head_ "5. python venv and dependencies"
  [ -d "$REPO_DIR" ] || { fail "no repository yet"; return; }
  if [ ! -x "$VENV_PY" ]; then
    if [ "$CHECK" -eq 1 ]; then fail "no venv at $REPO_DIR/.venv"; return; fi
    as_user python3 -m venv "$REPO_DIR/.venv"
    pass "created $REPO_DIR/.venv"
  fi
  local req="$REPO_DIR/deploy/requirements-cloud.txt"
  if [ -f "$req" ] && [ "$CHECK" -eq 0 ]; then
    # --no-cache-dir: a 1 GB VM must not keep a wheel cache in RAM-backed or small disks; one package at a time keeps memory low
    as_user env PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV_PY" -m pip install -q --no-cache-dir -r "$req"
    pass "installed deploy/requirements-cloud.txt (pyyaml certifi dnspython sqlalchemy)"
  elif [ ! -f "$req" ]; then
    fail "deploy/requirements-cloud.txt is missing"
  fi
  if [ "$WITH_SNIPER" -eq 1 ]; then
    if [ "$CHECK" -eq 1 ]; then
      if as_user "$VENV_PY" -c 'import homeharvest' 2>/dev/null; then pass "homeharvest importable (sniper)"; else fail "homeharvest not installed (--with-sniper)"; fi
    else
      as_user env PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV_PY" -m pip install -q --no-cache-dir -r "$REPO_DIR/deploy/requirements-sniper.txt"
      pass "installed homeharvest (sniper)"
    fi
  fi
  if (cd "$REPO_DIR" && as_user "$VENV_PY" -c "$IMPORT_TEST" >/dev/null 2>&1); then
    pass "sender, mail_hub, autonomous_brain, sniper and engine modules import cleanly"
  else
    fail "an entry point does not import: run  cd $REPO_DIR && .venv/bin/python -c 'import sys; sys.path[:0]=[\".\",\"scripts\"]; import national_autopilot'  to see why"
  fi
  # the sniper pulls listings through homeharvest; warn when the control file turns it on but the package is missing
  local ctl="$REPO_DIR/data/overnight_drops/sniper_control.json"
  if [ -f "$ctl" ] && grep -Eq '"daily"[[:space:]]*:[[:space:]]*true' "$ctl" && ! as_user "$VENV_PY" -c 'import homeharvest' 2>/dev/null; then
    warn "sniper_control.json has daily=true but homeharvest is not installed: the daily sniper will fail (re-run with --with-sniper, or turn it off)"
  fi
}

# -- 6. directories and permissions ---------------------------------------------------------------------------------------------------------
step_dirs() {
  head_ "6. directories and permissions"
  [ -d "$REPO_DIR" ] || { fail "no repository yet"; return; }
  local d
  for d in data/overnight_drops data/brain data/sniper logs; do
    if [ -d "$REPO_DIR/$d" ]; then pass "$d exists"; else act as_user mkdir -p "$REPO_DIR/$d"; [ "$CHECK" -eq 1 ] && fail "$d missing" || pass "created $d"; fi
  done
  if [ -f "$REPO_DIR/.env" ]; then
    local mode
    mode="$(stat -c '%a' "$REPO_DIR/.env")"
    if [ "$mode" = "600" ]; then pass ".env is chmod 600"
    elif [ "$CHECK" -eq 1 ]; then fail ".env is chmod $mode (want 600)"
    else as_user chmod 600 "$REPO_DIR/.env"; pass ".env set to chmod 600"; fi
  else
    warn ".env not here yet (sync_to_cloud.sh copies it from the Mac; it is never in git)"
  fi
  if [ "$CHECK" -eq 0 ]; then as_user chmod 700 "$REPO_DIR/data/overnight_drops" "$REPO_DIR/data/brain" 2>/dev/null || true; fi
}

# -- 7. Gmail connectivity: TLS handshake only, NO login ------------------------------------------------------------------------------------
step_gmail() {
  head_ "7. Gmail connectivity (TLS handshake only: no login, nothing sent)"
  local py="python3"
  [ -x "$VENV_PY" ] && py="$VENV_PY"
  local out
  out="$("$py" - <<'PY'
import smtplib, socket, ssl
try:
    import certifi
    ctx = ssl.create_default_context(cafile=certifi.where())
except Exception:
    ctx = ssl.create_default_context()

def tls(host, port):
    with socket.create_connection((host, port), timeout=10) as raw:
        with ctx.wrap_socket(raw, server_hostname=host):
            return "TLS handshake ok"

def starttls(host, port):
    s = smtplib.SMTP(host, port, timeout=10)
    try:
        s.ehlo()
        s.starttls(context=ctx)
        s.ehlo()
        return "STARTTLS ok"
    finally:
        try:
            s.quit()
        except Exception:
            pass

for label, host, port, fn in (("imap.gmail.com:993", "imap.gmail.com", 993, tls),
                              ("smtp.gmail.com:465", "smtp.gmail.com", 465, tls),
                              ("smtp.gmail.com:587", "smtp.gmail.com", 587, starttls)):
    try:
        print("PASS|%s|%s" % (label, fn(host, port)))
    except Exception as exc:
        print("FAIL|%s|%s: %s" % (label, type(exc).__name__, str(exc)[:80]))
PY
)" || out="FAIL|python|could not run the test"
  local line kind label detail
  while IFS= read -r line; do
    kind="${line%%|*}"; line="${line#*|}"; label="${line%%|*}"; detail="${line#*|}"
    if [ "$kind" = "PASS" ]; then pass "$label  $detail"; else fail "$label  $detail  (GCP may block this port: check the VM's network / firewall; Gmail needs 993 and 465 or 587)"; fi
  done <<<"$out"
}

# -- 8. systemd units, logrotate, sudoers ---------------------------------------------------------------------------------------------------
render() { sed -e "s|@USER@|$APP_USER|g" -e "s|@HOME@|$APP_HOME|g" "$1"; }

install_rendered() {   # install_rendered SRC DEST MODE
  local src="$1" dest="$2" mode="$3"
  if [ ! -f "$src" ]; then fail "missing template $src"; return 1; fi
  if [ -f "$dest" ] && [ "$(render "$src")" = "$(cat "$dest")" ]; then pass "$(basename "$dest") is current"; return 0; fi
  if [ "$CHECK" -eq 1 ]; then fail "$(basename "$dest") is missing or out of date"; return 1; fi
  render "$src" | $SUDO tee "$dest" >/dev/null
  $SUDO chmod "$mode" "$dest"
  pass "installed $dest"
}

UNITS=(wholesale-autopilot.service wholesale-watchdog.service wholesale-watchdog.timer wholesale-brain.service wholesale-brain.timer)

step_systemd() {
  head_ "8. systemd units (user $APP_USER, home $APP_HOME)"
  [ -d "$UNIT_SRC" ] || { fail "no deploy/systemd folder"; return; }
  local u changed=0
  for u in "${UNITS[@]}"; do
    before="$(cat "/etc/systemd/system/$u" 2>/dev/null || true)"
    install_rendered "$UNIT_SRC/$u" "/etc/systemd/system/$u" 644 || true
    [ "$before" != "$(cat "/etc/systemd/system/$u" 2>/dev/null || true)" ] && changed=1
  done
  install_rendered "$REPO_DIR/deploy/logrotate-wholesale" /etc/logrotate.d/wholesale 644 || true
  # the sudoers rule is checked with visudo before it is installed: a broken file in /etc/sudoers.d can lock sudo out
  local tmp
  tmp="$(mktemp)"
  render "$REPO_DIR/deploy/sudoers-wholesale" >"$tmp"
  if [ -f /etc/sudoers.d/wholesale-watchdog ] && [ "$(cat "$tmp")" = "$($SUDO cat /etc/sudoers.d/wholesale-watchdog)" ]; then
    pass "sudoers rule for the watchdog is current"
  elif [ "$CHECK" -eq 1 ]; then
    fail "sudoers rule for the watchdog missing"
  elif $SUDO visudo -cf "$tmp" >/dev/null; then
    $SUDO install -m 440 -o root -g root "$tmp" /etc/sudoers.d/wholesale-watchdog
    pass "installed /etc/sudoers.d/wholesale-watchdog (the watchdog may restart only wholesale-autopilot)"
  else
    fail "sudoers template did not pass visudo: not installed"
  fi
  rm -f "$tmp"
  if [ "$CHECK" -eq 1 ]; then
    for u in "${UNITS[@]}"; do
      case "$u" in
        *.service) [ "$u" = "wholesale-autopilot.service" ] && { systemctl is-enabled --quiet "$u" 2>/dev/null && pass "$u enabled" || fail "$u not enabled"; } ;;
        *.timer) systemctl is-enabled --quiet "$u" 2>/dev/null && pass "$u enabled" || fail "$u not enabled" ;;
      esac
    done
    return
  fi
  $SUDO systemctl daemon-reload
  [ "$changed" -eq 1 ] && say "  units changed: daemon-reload done"
  pass "systemctl daemon-reload"
}

step_enable() {
  head_ "9. enable and start"
  [ "$CHECK" -eq 1 ] && return
  local mac="$REPO_DIR/data/MAC_ACTIVE" cloud="$REPO_DIR/data/CLOUD_ACTIVE"
  local sender_now="--now"
  if [ -e "$mac" ]; then
    if [ "$FORCE" -eq 1 ]; then
      as_user mv "$mac" "$mac.overridden-$(date +%Y%m%d%H%M%S)"
      as_user touch "$cloud"
      warn "--force: data/MAC_ACTIVE moved aside and data/CLOUD_ACTIVE written. Make sure the Mac sender is OFF (launchctl list | grep wholesale on the Mac)."
    else
      sender_now=""
      say "  REFUSING to start the sender: data/MAC_ACTIVE exists (the Mac still owns the state)."
      say "  Run deploy/sync_to_cloud.sh on the Mac to move the state here, or re-run this script with --force if the Mac sender is really off."
      FAILS=$((FAILS + 1))
    fi
  fi
  # the unit files also carry ConditionPathExists lines: without CLOUD_ACTIVE / with MAC_ACTIVE systemd skips them even when started
  # shellcheck disable=SC2086
  $SUDO systemctl enable $sender_now wholesale-autopilot.service >/dev/null 2>&1 || warn "could not enable wholesale-autopilot.service"
  $SUDO systemctl enable --now wholesale-watchdog.timer wholesale-brain.timer >/dev/null 2>&1 || warn "could not enable the timers"
  pass "units enabled (they start once data/CLOUD_ACTIVE exists and data/MAC_ACTIVE does not)"
}

# -- final status ---------------------------------------------------------------------------------------------------------------------------
status_block() {
  head_ "status"
  local u
  for u in wholesale-autopilot.service wholesale-watchdog.timer wholesale-brain.timer; do
    printf '  %-34s enabled=%-9s active=%s\n' "$u" "$(systemctl is-enabled "$u" 2>/dev/null || echo no)" "$(systemctl is-active "$u" 2>/dev/null || echo inactive)"
  done
  printf '  %-34s %s\n' "timezone" "$(timedatectl show -p Timezone --value 2>/dev/null || echo '?')"
  printf '  %-34s %s\n' "swap" "$(swapon --show=NAME,SIZE --noheadings 2>/dev/null | tr '\n' ' ')"
  printf '  %-34s %s\n' "disk free" "$(df -h --output=avail "$APP_HOME" 2>/dev/null | tail -1 | tr -d ' ')"
  printf '  %-34s %s\n' "memory" "$(free -m | awk '/^Mem:/ {print $2" MB total, "$7" MB available"}')"
  printf '  %-34s %s\n' "data/MAC_ACTIVE" "$([ -e "$REPO_DIR/data/MAC_ACTIVE" ] && echo PRESENT || echo absent)"
  printf '  %-34s %s\n' "data/CLOUD_ACTIVE" "$([ -e "$REPO_DIR/data/CLOUD_ACTIVE" ] && echo present || echo absent)"
  printf '  %-34s %s\n' ".env" "$([ -f "$REPO_DIR/.env" ] && echo present || echo 'absent (sync_to_cloud.sh copies it)')"
  printf '  %-34s %s\n' "sender state file" "$([ -f "$REPO_DIR/data/overnight_drops/national_send_state.json" ] && echo present || echo 'absent (sync_to_cloud.sh copies it)')"
  if [ -x "$VENV_PY" ] && [ -f "$REPO_DIR/data/overnight_drops/national_send_state.json" ]; then
    printf '  %-34s %s\n' "last poll (UTC)" "$(cd "$REPO_DIR" && as_user "$VENV_PY" -c 'import json;print(json.load(open("data/overnight_drops/national_send_state.json")).get("poll",{}).get("last_poll"))' 2>/dev/null || echo '?')"
  fi
  say ""
  if [ "$FAILS" -gt 0 ]; then say "RESULT: $FAILS check(s) FAILED, $WARNS warning(s)."; else say "RESULT: all checks passed ($WARNS warning(s))."; fi
  say "Logs:  journalctl -u wholesale-autopilot -f     tail -f $REPO_DIR/logs/national_autopilot.log"
}

say "gcp_e2_micro_setup.sh  user=$APP_USER  home=$APP_HOME  mode=$([ "$CHECK" -eq 1 ] && echo CHECK-ONLY || echo INSTALL)"
step_packages
step_timezone
step_swap
step_repo
step_venv
step_dirs
step_gmail
step_systemd
step_enable
status_block
[ "$FAILS" -eq 0 ]
