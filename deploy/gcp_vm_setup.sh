#!/usr/bin/env bash
# gcp_vm_setup.sh - turn the Ubuntu 24.04 VM `wholesale-engine` (e2-medium, 2 vCPU, 4 GB, us-central1-a) into the 24/7 home of the standalone sender.
# (Renamed from gcp_e2_micro_setup.sh, which is now a one-line shim that runs this file.)
#
# Run it ON the VM as an admin user that has sudo (or as root). It creates the dedicated non-root user `wholesale` and installs everything for it.
# Idempotent: safe to re-run. As user `wholesale` itself only --check works (no sudo needed for that).
#
#   deploy/gcp_vm_setup.sh [--check] [--force] [--with-sniper] [--branch NAME] [--repo URL]
#
#   --check         verify only; change nothing (exit 1 if a required piece is missing)
#   --force         start the sender even though data/MAC_ACTIVE exists (the marker is moved aside). Only when the Mac sender is really off.
#   --with-sniper   also install homeharvest (pandas, numpy: ~150 MB) for the daily back-on-market sniper. The sender itself does not need it.
#   --branch NAME   clone / check out this branch (default: the repository's default branch)
#   --repo URL      clone from another URL (default: the operator's GitHub repository)
#
# Order: apt packages (python3.12, venv, pip, git, rsync, unattended-upgrades), America/New_York, 2 GB swap, user `wholesale` (+ your ssh key), repository, venv with ONLY the
# sender's dependencies (deploy/requirements-cloud.txt), directories + chmod 600 .env, a live Gmail port probe (993; 465 or 587), systemd units + logrotate + sudoers,
# then enable. The probe FAILS LOUDLY and the services are not enabled when 993 is unreachable or both 465 and 587 are. The units start only while data/CLOUD_ACTIVE
# exists (written by deploy/sync_to_cloud.sh) and data/MAC_ACTIVE does not (an ExecStartPre check refuses too), so this script can never start a second sender.
#
# The sender daemon already starts the 6:30 AM sniper, the 6:35 PM digest and the reply engine (every 3 minutes, which sends the 6:45 PM [AI-DIGEST]) by itself:
# no separate timers exist for them, so nothing here can run them twice.
set -euo pipefail

REPO_URL_DEFAULT="https://github.com/MaharshKhatri/realestateauto.git"
APP_USER_DEFAULT="wholesale"
SWAP_SIZE_GB=2

CHECK=0
FORCE=0
WITH_SNIPER=0
BRANCH="${BRANCH:-}"
REPO_URL="${REPO_URL:-$REPO_URL_DEFAULT}"
FAILS=0
WARNS=0
GMAIL_OK=0

say()   { printf '%s\n' "$*"; }
pass()  { printf '  PASS  %s\n' "$*"; }
warn()  { printf '  WARN  %s\n' "$*"; WARNS=$((WARNS + 1)); }
fail()  { printf '  FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
head_() { printf '\n== %s\n' "$*"; }

usage() { sed -n '2,23p' "$0"; }

# act: run a changing command, or in --check mode only say what would change
act() {
  if [ "$CHECK" -eq 1 ]; then printf '  (check mode: would run: %s)\n' "$*"; else "$@"; fi
}
# as_user: run as the dedicated user (directly when we already are that user). The home is 750, so every look into it goes through here.
as_user() {
  if [ "$(id -un)" = "$APP_USER" ]; then "$@"; else sudo -u "$APP_USER" -H "$@"; fi
}
tst() { as_user test "$@"; }

init_identity() {
  APP_USER="${WHOLESALE_USER:-$APP_USER_DEFAULT}"
  ADMIN_USER="${SUDO_USER:-$(id -un)}"
  APP_HOME="$(getent passwd "$APP_USER" 2>/dev/null | cut -d: -f6 || true)"
  [ -n "$APP_HOME" ] || APP_HOME="/home/$APP_USER"
  REPO_DIR="$APP_HOME/realestateauto"
  VENV_PY="$REPO_DIR/.venv/bin/python"
  UNIT_SRC="$REPO_DIR/deploy/systemd"
  if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
}

need_sudo() {
  if [ "$CHECK" -eq 1 ] || [ "$(id -u)" -eq 0 ]; then return 0; fi
  sudo -n true 2>/dev/null || sudo -v 2>/dev/null || { echo "This step needs sudo. Run it as the admin user you logged in with (not as '$APP_USER')." >&2; exit 2; }
}

PACKAGES=(python3.12 python3-venv python3-pip git rsync ca-certificates tzdata unattended-upgrades)

# -- 1. apt packages ------------------------------------------------------------------------------------------------------------------------
step_packages() {
  head_ "1. apt packages"
  if [ -r /etc/os-release ] && ! grep -q 'VERSION_ID="24.04"' /etc/os-release; then
    warn "this is not Ubuntu 24.04 ($(. /etc/os-release; echo "${PRETTY_NAME:-unknown}")): package names were written for 24.04 and are not verified elsewhere"
  fi
  local missing=() p
  for p in "${PACKAGES[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
  done
  if [ "${#missing[@]}" -eq 0 ]; then pass "all installed: ${PACKAGES[*]}"; else
    if [ "$CHECK" -eq 1 ]; then fail "missing packages: ${missing[*]}"; return; fi
    $SUDO apt-get update -qq
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"
    pass "installed: ${missing[*]}"
  fi
  # unattended security upgrades stay ON (Ubuntu's default). Only verify; the script never switches them off and never enables automatic reboots.
  if [ -f /etc/apt/apt.conf.d/20auto-upgrades ] && grep -Eq '^APT::Periodic::Unattended-Upgrade[[:space:]]+"1"' /etc/apt/apt.conf.d/20auto-upgrades; then
    pass "unattended-upgrades is on (left as it is)"
  elif [ "$CHECK" -eq 1 ]; then
    warn "unattended-upgrades is not switched on in /etc/apt/apt.conf.d/20auto-upgrades (Ubuntu normally does this itself)"
  else
    printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' | $SUDO tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
    pass "switched unattended-upgrades on (/etc/apt/apt.conf.d/20auto-upgrades)"
  fi
}

# -- 2. timezone ----------------------------------------------------------------------------------------------------------------------------
step_timezone() {
  head_ "2. timezone (all schedule logic is Eastern)"
  local tz
  tz="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  if [ "$tz" = "America/New_York" ]; then pass "America/New_York"; return; fi
  if [ "$CHECK" -eq 1 ]; then fail "timezone is '${tz:-unknown}', want America/New_York"; return; fi
  $SUDO timedatectl set-timezone America/New_York
  pass "set to America/New_York"
}

# -- 3. swap (e2-medium has 4 GB of RAM: the swapfile is a cushion for pip and the sender's helper processes) ------------------------------------
step_swap() {
  head_ "3. swap (${SWAP_SIZE_GB} GB /swapfile, swappiness 10: a cushion, the machine has 4 GB of RAM)"
  if swapon --show=NAME --noheadings 2>/dev/null | grep -q '^/swapfile'; then
    pass "/swapfile active ($(swapon --show=SIZE --noheadings | head -1 | tr -d ' '))"
  elif [ -e /swapfile ]; then
    if [ "$CHECK" -eq 1 ]; then fail "/swapfile exists but is not active"; else $SUDO swapon /swapfile && pass "/swapfile activated"; fi
  elif [ "$CHECK" -eq 1 ]; then
    fail "no /swapfile"
  else
    $SUDO fallocate -l "${SWAP_SIZE_GB}G" /swapfile 2>/dev/null || $SUDO dd if=/dev/zero of=/swapfile bs=1M count=$((SWAP_SIZE_GB * 1024)) status=none
    $SUDO chmod 600 /swapfile
    $SUDO mkswap /swapfile >/dev/null
    $SUDO swapon /swapfile
    pass "created and activated /swapfile (${SWAP_SIZE_GB} GB)"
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

# -- 4. the dedicated non-root user ---------------------------------------------------------------------------------------------------------
step_user() {
  head_ "4. dedicated user '$APP_USER' (no password, no sudo except the sudoers rule in step 9)"
  if id "$APP_USER" >/dev/null 2>&1; then
    pass "user $APP_USER exists (home $APP_HOME)"
  elif [ "$CHECK" -eq 1 ]; then
    fail "user $APP_USER does not exist"
    return
  else
    $SUDO adduser --disabled-password --gecos "" "$APP_USER" >/dev/null
    APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
    REPO_DIR="$APP_HOME/realestateauto"
    VENV_PY="$REPO_DIR/.venv/bin/python"
    UNIT_SRC="$REPO_DIR/deploy/systemd"
    pass "created user $APP_USER (home $APP_HOME)"
  fi
  if [ "$(id -un)" != "$APP_USER" ] && [ "$CHECK" -eq 0 ]; then $SUDO chmod 750 "$APP_HOME"; fi
  # the Mac syncs as `wholesale`: give it the ssh key(s) the admin user logs in with (same person, same key). Only appends lines that are missing.
  local admin_home keyfile="$APP_HOME/.ssh/authorized_keys" copied=0 line
  if tst -s "$keyfile"; then
    pass "$APP_USER has an ssh authorized_keys file (the Mac's sync logs in as $APP_USER)"
  elif [ "$CHECK" -eq 1 ]; then
    warn "$APP_USER has no ~/.ssh/authorized_keys: deploy/sync_to_cloud.sh needs ssh as $APP_USER (re-run this script as the admin user, or add the key by hand)"
  elif [ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ]; then
    warn "run as root with no sudo user: no ssh key was copied to $APP_USER; add one to $keyfile"
  else
    admin_home="$(getent passwd "$ADMIN_USER" | cut -d: -f6)"
    if [ -s "$admin_home/.ssh/authorized_keys" ] || $SUDO test -s "$admin_home/.ssh/authorized_keys"; then
      $SUDO install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$APP_HOME/.ssh"
      while IFS= read -r line; do
        [ -n "$line" ] || continue
        case "$line" in \#*) continue ;; esac
        if ! $SUDO grep -qxF -- "$line" "$keyfile" 2>/dev/null; then printf '%s\n' "$line" | $SUDO tee -a "$keyfile" >/dev/null; copied=$((copied + 1)); fi
      done < <($SUDO cat "$admin_home/.ssh/authorized_keys")
      $SUDO chown "$APP_USER:$APP_USER" "$keyfile"
      $SUDO chmod 600 "$keyfile"
      pass "copied $copied ssh key line(s) from $ADMIN_USER to $APP_USER (ssh $APP_USER@this-vm now works with the same key)"
    else
      warn "no authorized_keys for $ADMIN_USER to copy: add your public key to $keyfile (or VM metadata) so the Mac can sync as $APP_USER"
    fi
  fi
}

# -- 5. repository --------------------------------------------------------------------------------------------------------------------------
step_repo() {
  head_ "5. repository ($REPO_DIR)"
  if tst -d "$REPO_DIR/.git"; then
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
  elif tst -f "$REPO_DIR/scripts/national_autopilot.py"; then
    warn "code is present but is not a git checkout (copied by sync_to_cloud.sh --with-code); not pulling"
  elif [ "$CHECK" -eq 1 ]; then
    fail "no repository at $REPO_DIR"
  else
    local args=(clone -q)
    if [ -n "$BRANCH" ]; then args+=(--branch "$BRANCH"); fi
    as_user git "${args[@]}" "$REPO_URL" "$REPO_DIR"
    pass "cloned $REPO_URL"
  fi
  if ! tst -f "$REPO_DIR/scripts/national_autopilot.py"; then fail "scripts/national_autopilot.py is missing in $REPO_DIR"; fi
  if ! tst -d "$UNIT_SRC"; then fail "deploy/systemd is missing in $REPO_DIR (push the deploy/ folder to GitHub, or run sync_to_cloud.sh --with-code)"; fi
}

# -- 6. venv + dependencies -----------------------------------------------------------------------------------------------------------------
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
  head_ "6. python venv and dependencies (only what the sender imports)"
  tst -d "$REPO_DIR" || { fail "no repository yet"; return; }
  local py="python3"
  command -v python3.12 >/dev/null 2>&1 && py="python3.12"
  if ! tst -x "$VENV_PY"; then
    if [ "$CHECK" -eq 1 ]; then fail "no venv at $REPO_DIR/.venv"; return; fi
    as_user "$py" -m venv "$REPO_DIR/.venv"
    pass "created $REPO_DIR/.venv ($("$py" --version 2>&1))"
  fi
  local req="$REPO_DIR/deploy/requirements-cloud.txt"
  if tst -f "$req" && [ "$CHECK" -eq 0 ]; then
    # --no-cache-dir keeps the disk small; the packages are four small wheels
    as_user env PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV_PY" -m pip install -q --no-cache-dir -r "$req"
    pass "installed deploy/requirements-cloud.txt (pyyaml certifi dnspython sqlalchemy)"
  elif ! tst -f "$req"; then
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
  if as_user bash -c 'cd "$1" && "$2" -c "$3"' _ "$REPO_DIR" "$VENV_PY" "$IMPORT_TEST" >/dev/null 2>&1; then
    pass "sender, mail_hub, autonomous_brain, sniper and engine modules import cleanly"
  else
    fail "an entry point does not import: run  cd $REPO_DIR && .venv/bin/python -c 'import sys; sys.path[:0]=[\".\",\"scripts\"]; import national_autopilot'  to see why"
  fi
  local ctl="$REPO_DIR/data/overnight_drops/sniper_control.json"
  if tst -f "$ctl" && as_user grep -Eq '"daily"[[:space:]]*:[[:space:]]*true' "$ctl" && ! as_user "$VENV_PY" -c 'import homeharvest' 2>/dev/null; then
    warn "sniper_control.json has daily=true but homeharvest is not installed: the daily sniper will fail (re-run with --with-sniper, or turn it off)"
  fi
}

# -- 7. directories and permissions ---------------------------------------------------------------------------------------------------------
step_dirs() {
  head_ "7. directories and permissions"
  tst -d "$REPO_DIR" || { fail "no repository yet"; return; }
  local d
  for d in data/overnight_drops data/brain data/sniper logs; do
    if tst -d "$REPO_DIR/$d"; then pass "$d exists"; elif [ "$CHECK" -eq 1 ]; then fail "$d missing"; else as_user mkdir -p "$REPO_DIR/$d"; pass "created $d"; fi
  done
  if tst -f "$REPO_DIR/.env"; then
    local mode
    mode="$(as_user stat -c '%a' "$REPO_DIR/.env")"
    if [ "$mode" = "600" ]; then pass ".env is chmod 600"
    elif [ "$CHECK" -eq 1 ]; then fail ".env is chmod $mode (want 600)"
    else as_user chmod 600 "$REPO_DIR/.env"; pass ".env set to chmod 600"; fi
  else
    warn ".env not here yet (sync_to_cloud.sh copies it from the Mac; it is never in git)"
  fi
  if [ "$CHECK" -eq 0 ]; then as_user chmod 700 "$REPO_DIR/data/overnight_drops" "$REPO_DIR/data/brain" 2>/dev/null || true; fi
}

# -- 8. Gmail connectivity: live TLS handshakes, NO login -----------------------------------------------------------------------------------
GMAIL_PROBE_PY='import smtplib, socket, ssl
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
        print("FAIL|%s|%s: %s" % (label, type(exc).__name__, str(exc)[:80]))'

# evaluate_gmail: reads the probe's "KIND|label|detail" lines on stdin, prints PASS / FAIL / WARN lines, and sets GMAIL_OK=1 only when
# 993 works AND (465 or 587 works). One failing SMTP port of the two is a WARN; 993, or both SMTP ports, is a FAIL.
evaluate_gmail() {
  local line kind label detail imap=0 s465=0 s587=0 seen=0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    seen=1
    kind="${line%%|*}"; line="${line#*|}"; label="${line%%|*}"; detail="${line#*|}"
    if [ "$kind" = "PASS" ]; then
      case "$label" in *:993) imap=1 ;; *:465) s465=1 ;; *:587) s587=1 ;; esac
      pass "$label  $detail"
    else
      case "$label" in
        *:993) fail "$label  $detail  (REQUIRED: the sender cannot read replies without IMAP on 993)" ;;
        *) warn "$label  $detail" ;;
      esac
    fi
  done
  GMAIL_OK=0
  if [ "$seen" -eq 1 ] && [ "$imap" -eq 1 ] && { [ "$s465" -eq 1 ] || [ "$s587" -eq 1 ]; }; then GMAIL_OK=1; fi
  if [ "$GMAIL_OK" -eq 0 ]; then
    if [ "$imap" -eq 1 ]; then fail "NEITHER smtp.gmail.com:465 NOR :587 is reachable: the sender could not send anything. Check the VM's egress / firewall rules"; fi
    fail "GMAIL PORTS NOT USABLE FROM THIS VM: the services will NOT be enabled and the Mac must keep the sender. (Google Cloud blocks outbound port 25 by design; 465 / 587 / 993 are expected to work but are not guaranteed.)"
  fi
}

step_gmail() {
  head_ "8. Gmail connectivity (live TLS handshakes only: no login, nothing sent)"
  local py="python3" out
  tst -x "$VENV_PY" && py="$VENV_PY"
  out="$(as_user "$py" -c "$GMAIL_PROBE_PY" 2>/dev/null)" || out="FAIL|python|could not run the probe"
  evaluate_gmail <<<"$out"
}

# -- 9. systemd units, logrotate, sudoers ---------------------------------------------------------------------------------------------------
render() { as_user sed -e "s|@USER@|$APP_USER|g" -e "s|@HOME@|$APP_HOME|g" "$1"; }

install_rendered() {   # install_rendered SRC DEST MODE
  local src="$1" dest="$2" mode="$3"
  if ! tst -f "$src"; then fail "missing template $src"; return 1; fi
  if [ -f "$dest" ] && [ "$(render "$src")" = "$(cat "$dest")" ]; then pass "$(basename "$dest") is current"; return 0; fi
  if [ "$CHECK" -eq 1 ]; then fail "$(basename "$dest") is missing or out of date"; return 1; fi
  render "$src" | $SUDO tee "$dest" >/dev/null
  $SUDO chmod "$mode" "$dest"
  pass "installed $dest"
}

UNITS=(wholesale-autopilot.service wholesale-watchdog.service wholesale-watchdog.timer wholesale-brain.service wholesale-brain.timer)

step_systemd() {
  head_ "9. systemd units (user $APP_USER, home $APP_HOME)"
  tst -d "$UNIT_SRC" || { fail "no deploy/systemd folder"; return; }
  local u changed=0 before tmp
  for u in "${UNITS[@]}"; do
    before="$(cat "/etc/systemd/system/$u" 2>/dev/null || true)"
    install_rendered "$UNIT_SRC/$u" "/etc/systemd/system/$u" 644 || true
    if [ "$before" != "$(cat "/etc/systemd/system/$u" 2>/dev/null || true)" ]; then changed=1; fi
  done
  install_rendered "$REPO_DIR/deploy/logrotate-wholesale" /etc/logrotate.d/wholesale 644 || true
  # the sudoers rule is checked with visudo before it is installed: a broken file in /etc/sudoers.d can lock sudo out
  tmp="$(mktemp)"
  render "$REPO_DIR/deploy/sudoers-wholesale" >"$tmp"
  if [ "$CHECK" -eq 1 ]; then
    if sudo -n -l 2>/dev/null | grep -q 'wholesale-autopilot.service' || { [ -f /etc/sudoers.d/wholesale-watchdog ] && [ "$(sudo -n cat /etc/sudoers.d/wholesale-watchdog 2>/dev/null)" = "$(cat "$tmp")" ]; }; then
      pass "sudoers rule for $APP_USER is installed (may start / stop / restart only the wholesale units)"
    else
      fail "sudoers rule for $APP_USER missing"
    fi
  elif [ -f /etc/sudoers.d/wholesale-watchdog ] && [ "$($SUDO cat /etc/sudoers.d/wholesale-watchdog 2>/dev/null)" = "$(cat "$tmp")" ]; then
    pass "sudoers rule for $APP_USER is current"
  elif $SUDO visudo -cf "$tmp" >/dev/null; then
    $SUDO install -m 440 -o root -g root "$tmp" /etc/sudoers.d/wholesale-watchdog
    pass "installed /etc/sudoers.d/wholesale-watchdog ($APP_USER may start / stop / restart only the wholesale units)"
  else
    fail "sudoers template did not pass visudo: not installed"
  fi
  rm -f "$tmp"
  if [ "$CHECK" -eq 1 ]; then
    for u in wholesale-autopilot.service wholesale-watchdog.timer wholesale-brain.timer; do
      if systemctl is-enabled --quiet "$u" 2>/dev/null; then pass "$u enabled"; else fail "$u not enabled"; fi
    done
    return
  fi
  $SUDO systemctl daemon-reload
  if [ "$changed" -eq 1 ]; then say "  units changed: daemon-reload done"; fi
  pass "systemctl daemon-reload"
}

step_enable() {
  head_ "10. enable and start"
  [ "$CHECK" -eq 1 ] && return
  if [ "$GMAIL_OK" -ne 1 ]; then
    say "  REFUSING to enable any service: the Gmail port probe in step 8 failed. Fix the network / firewall, then re-run this script."
    FAILS=$((FAILS + 1))
    return
  fi
  local mac="$REPO_DIR/data/MAC_ACTIVE" cloud="$REPO_DIR/data/CLOUD_ACTIVE"
  local sender_now="--now"
  if tst -e "$mac"; then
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
  # the unit files also carry ConditionPathExists lines and an ExecStartPre check: without CLOUD_ACTIVE / with MAC_ACTIVE systemd does not run them even when started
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
  printf '  %-34s %s\n' "data/MAC_ACTIVE" "$(tst -e "$REPO_DIR/data/MAC_ACTIVE" && echo PRESENT || echo absent)"
  printf '  %-34s %s\n' "data/CLOUD_ACTIVE" "$(tst -e "$REPO_DIR/data/CLOUD_ACTIVE" && echo present || echo absent)"
  printf '  %-34s %s\n' ".env" "$(tst -f "$REPO_DIR/.env" && echo present || echo 'absent (sync_to_cloud.sh copies it)')"
  printf '  %-34s %s\n' "sender state file" "$(tst -f "$REPO_DIR/data/overnight_drops/national_send_state.json" && echo present || echo 'absent (sync_to_cloud.sh copies it)')"
  say ""
  if [ "$FAILS" -gt 0 ]; then say "RESULT: $FAILS check(s) FAILED, $WARNS warning(s)."; else say "RESULT: all checks passed ($WARNS warning(s))."; fi
  say "Logs:  journalctl -u wholesale-autopilot -f     tail -f $REPO_DIR/logs/national_autopilot.log"
}

main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --check) CHECK=1 ;;
      --force) FORCE=1 ;;
      --with-sniper) WITH_SNIPER=1 ;;
      --branch) shift; BRANCH="${1:?--branch needs a name}" ;;
      --repo) shift; REPO_URL="${1:?--repo needs a URL}" ;;
      -h|--help) usage; exit 0 ;;
      *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
  done
  init_identity
  need_sudo
  say "gcp_vm_setup.sh  admin=$ADMIN_USER  app-user=$APP_USER  home=$APP_HOME  mode=$([ "$CHECK" -eq 1 ] && echo CHECK-ONLY || echo INSTALL)"
  step_packages
  step_timezone
  step_swap
  step_user
  step_repo
  step_venv
  step_dirs
  step_gmail
  step_systemd
  step_enable
  status_block
  [ "$FAILS" -eq 0 ]
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
