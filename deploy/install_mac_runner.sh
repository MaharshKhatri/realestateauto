#!/usr/bin/env bash
# install_mac_runner.sh - the 24/7 sender on this Mac (launchd label com.maharsh.wholesale). Idempotent: run it again after any change.
# Runs on macOS bash 3.2.
#
#   deploy/install_mac_runner.sh install [--dry-run] [--adopt-local-state [--yes]]   install (or reinstall) and start the runner and its watchdog
#   deploy/install_mac_runner.sh uninstall [--dry-run]                              stop both; the plists are kept as .plist.disabled
#   deploy/install_mac_runner.sh status                                             launchd state and the per-mailbox health table
#   deploy/install_mac_runner.sh run                                                what launchd runs (reads .env, starts the daemon in the foreground)
#
# One queue, one owner. While data/CLOUD_ACTIVE exists the cloud VM owns the send queue and this refuses: bring the VM's state back first
# (deploy/sync_to_cloud.sh --rollback), so its bounces and stop requests are not lost. Only if the VM is gone for good: --adopt-local-state.
#
# Test hooks (environment): RUNNER_REPO_ROOT, RUNNER_AGENTS_DIR, RUNNER_PYTHON, RUNNER_WAIT_SECONDS.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${RUNNER_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
AGENTS="${RUNNER_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PY="${RUNNER_PYTHON:-$REPO/.venv/bin/python}"
WAIT_SECONDS="${RUNNER_WAIT_SECONDS:-60}"
LABEL="com.maharsh.wholesale"
LEGACY_LABELS="com.khatri.wholesale.national com.khatri.wholesale.autopilot"     # older senders: never two at once
DOMAIN="gui/$(id -u)"
TEMPLATE="$SCRIPT_DIR/com.maharsh.wholesale.plist"
DRY_RUN=0
ADOPT=0
ASSUME_YES=0

say() { printf '%s\n' "$*"; }
die() { printf '\nSTOP: %s\n' "$*" >&2; exit 1; }
run() {
  if [ "$DRY_RUN" -eq 1 ]; then printf '  [dry-run] %s\n' "$*"; return 0; fi
  printf '  + %s\n' "$*"
  "$@"
}

# .env without `source`: a value with spaces ("abcd efgh ijkl mnop") or shell characters must stay a value, never run as a command
load_env() {
  local line key value
  [ -f "$REPO/.env" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    key="${key#export }"
    key="${key%"${key##*[![:space:]]}"}"
    case "$key" in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
    value="${line#*=}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    case "$value" in
      \"*\") value="${value#\"}"; value="${value%\"}" ;;
      \'*\') value="${value#\'}"; value="${value%\'}" ;;
    esac
    if [ -z "${!key:-}" ]; then export "$key=$value"; fi
  done < "$REPO/.env"
}

env_has() {   # is NAME set to a non-empty value in .env? (the value is never printed)
  [ -f "$REPO/.env" ] && grep -Eq "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*[\"']?[^\"'[:space:]]" "$REPO/.env"
}

loaded() { launchctl print "$DOMAIN/$1" >/dev/null 2>&1; }

stop_label() {
  local label="$1"
  if loaded "$label"; then run launchctl bootout "$DOMAIN/$label" || say "  ($label did not stop cleanly)"; fi
  if [ -f "$AGENTS/$label.plist" ] && [ "$label" != "$LABEL" ]; then run mv -f "$AGENTS/$label.plist" "$AGENTS/$label.plist.disabled"; fi
}

wait_for_no_daemon() {
  local waited=0
  [ "$DRY_RUN" -eq 1 ] && return 0
  while pgrep -f "national_autopilot.py --daemon" >/dev/null 2>&1; do
    [ "$waited" -ge "$WAIT_SECONDS" ] && die "a sender process is still running after ${WAIT_SECONDS}s: stop it (pkill -f 'national_autopilot.py --daemon'), then run this again"
    sleep 2
    waited=$((waited + 2))
  done
}

preflight() {
  say "Checks"
  [ -x "$PY" ] || die "no Python at $PY (create it: python3 -m venv .venv && .venv/bin/pip install -e .)"
  [ -f "$TEMPLATE" ] || die "missing $TEMPLATE"
  [ -f "$REPO/.env" ] || die "no .env in $REPO: the runner could not sign in to Gmail"
  env_has SMTP_USER || die "SMTP_USER is missing in .env"
  env_has SMTP_APP_PASSWORD || die "SMTP_APP_PASSWORD is missing in .env"
  if [ -e "$REPO/data/CLOUD_ACTIVE" ] && [ "$ADOPT" -ne 1 ]; then      # refuse before anything on this Mac is stopped or changed
    die "data/CLOUD_ACTIVE exists: the cloud VM owns the send queue, and this Mac's copy of the history is older.
  Start the VM for a few minutes and bring its state back:   deploy/sync_to_cloud.sh --rollback
  Then run this again. Only if the VM is gone for good:      deploy/install_mac_runner.sh install --adopt-local-state
  (anything only the VM recorded since the move - bounces, stop requests, sends - is then missing here; Gmail Sent still stops a second e-mail
  to the same address or street, and the inbox is re-read from this Mac's last position.)"
  fi
  if [ ! -f "$REPO/data/overnight_drops/national_send_state.json" ] && [ ! -f "$REPO/data/overnight_drops/national_send_state.json.bak" ]; then
    die "no data/overnight_drops/national_send_state.json: an empty history could write to the same people again. Restore it first."
  fi
  run "$PY" "$REPO/scripts/national_autopilot.py" --list-threads >/dev/null || die "the sender does not start (run: $PY scripts/national_autopilot.py --status)"
  if env_has NTFY_TOPIC; then say "  phone pushes: NTFY_TOPIC set"; else say "  WARNING: NTFY_TOPIC is not set in .env: no phone pushes"; fi
  if env_has HEALTHCHECKS_PING_URL; then say "  dead-man's switch: HEALTHCHECKS_PING_URL set"; else say "  WARNING: HEALTHCHECKS_PING_URL is not set in .env: nothing outside this Mac will notice if it goes silent"; fi
}

take_ownership() {
  local stamp answer
  [ -e "$REPO/data/CLOUD_ACTIVE" ] || return 0                       # preflight already refused unless --adopt-local-state
  if [ "$ASSUME_YES" -ne 1 ] && [ "$DRY_RUN" -ne 1 ]; then
    say "This takes the queue back WITHOUT the VM's history. The VM must be stopped or deleted first (two senders = double e-mails)."
    read -r -p "Type ADOPT to continue: " answer
    [ "$answer" = "ADOPT" ] || die "not confirmed; nothing was changed."
  fi
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  run mv "$REPO/data/CLOUD_ACTIVE" "$REPO/data/CLOUD_ACTIVE.retired-$stamp"
  if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] write data/MAC_ACTIVE"; else printf 'adopted_at=%s\n' "$stamp" > "$REPO/data/MAC_ACTIVE"; fi
}

render_plist() {
  local target="$AGENTS/$LABEL.plist" tmp
  if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] write $target from $(basename "$TEMPLATE")"; return 0; fi
  mkdir -p "$AGENTS" "$REPO/logs" "$REPO/state"
  tmp="$target.tmp"
  # the paths are substituted as literal text (a repo path may contain spaces or &)
  "$PY" - "$TEMPLATE" "$tmp" "$REPO" "$HOME" <<'PY'
import sys
from xml.sax.saxutils import escape
src, dst, repo, home = sys.argv[1:5]
text = open(src, encoding="utf-8").read().replace("@REPO@", escape(repo)).replace("@HOME@", escape(home))
open(dst, "w", encoding="utf-8").write(text)
PY
  if command -v plutil >/dev/null 2>&1; then plutil -lint "$tmp" >/dev/null || die "the generated plist is invalid"; fi
  mv -f "$tmp" "$target"
  rm -f "$AGENTS/$LABEL.plist.disabled"
  say "  + wrote $target"
}

cmd_install() {
  preflight
  say "Stop anything that could send twice"
  local label
  for label in $LEGACY_LABELS; do stop_label "$label"; done
  stop_label "$LABEL"
  wait_for_no_daemon
  take_ownership
  say "Install"
  render_plist
  run launchctl bootstrap "$DOMAIN" "$AGENTS/$LABEL.plist" || die "launchctl bootstrap failed (see: launchctl print $DOMAIN/$LABEL)"
  run "$PY" "$REPO/scripts/autopilot_watchdog.py" --install
  run "$PY" "$REPO/scripts/autopilot_watchdog.py" --enable
  say ""
  say "Started. Keep the Mac plugged in with the lid open (a closed lid sleeps it)."
  say "  health:  $PY scripts/national_autopilot.py --status"
  say "  log:     tail -f logs/mac_runner.log"
  say "  stop:    deploy/install_mac_runner.sh uninstall"
}

cmd_uninstall() {
  if [ -x "$PY" ] && [ -f "$REPO/scripts/autopilot_watchdog.py" ]; then
    run "$PY" "$REPO/scripts/autopilot_watchdog.py" --disable          # the watchdog first, so it does not restart the runner
  fi
  if loaded "$LABEL"; then run launchctl bootout "$DOMAIN/$LABEL" || true; fi
  if [ -f "$AGENTS/$LABEL.plist" ]; then run mv -f "$AGENTS/$LABEL.plist" "$AGENTS/$LABEL.plist.disabled"; fi
  wait_for_no_daemon
  say "Stopped. Nothing sends from this Mac."
}

cmd_status() {
  if loaded "$LABEL"; then say "launchd: $LABEL loaded"; else say "launchd: $LABEL not loaded"; fi
  if [ -x "$PY" ]; then "$PY" "$REPO/scripts/national_autopilot.py" --status; fi
}

cmd_run() {
  cd "$REPO"
  load_env
  mkdir -p logs state
  local boot="logs/mac_runner.launchd.log"
  if [ -f "$boot" ] && [ "$(wc -c <"$boot" | tr -d ' ')" -gt 5242880 ]; then mv -f "$boot" "$boot.1"; fi
  exec "$PY" "$REPO/scripts/national_autopilot.py" --daemon --log-file "$REPO/logs/mac_runner.log"
}

COMMAND="${1:-}"
[ $# -gt 0 ] && shift
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --adopt-local-state) ADOPT=1 ;;
    --yes) ASSUME_YES=1 ;;
    *) die "unknown option: $1" ;;
  esac
  shift
done
case "$COMMAND" in
  install) cmd_install ;;
  uninstall) cmd_uninstall ;;
  status) cmd_status ;;
  run) cmd_run ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
