#!/usr/bin/env bash
# sync_to_cloud.sh - move the standalone sender from the Mac to the VM `wholesale-engine` (GCP e2-medium, Ubuntu 24.04, us-central1-a) WITHOUT ever sending twice.
# Runs ON THE MAC (macOS bash 3.2 is fine).
#
#   deploy/sync_to_cloud.sh [user@host] [--gcloud] [--ssh-key FILE] [--dry-run] [--yes] [--with-code] [--force]
#   deploy/sync_to_cloud.sh [user@host] [--gcloud] [--ssh-key FILE] [--dry-run] [--yes] --rollback
#   deploy/sync_to_cloud.sh [user@host] [--gcloud] [--ssh-key FILE] --readiness
#   deploy/sync_to_cloud.sh user@host [--ssh-key FILE] [--dry-run] --code-only
#
#   --code-only  copy ONLY git-tracked code to the VM (never data/, state/, logs/, .env or an ownership marker). This is the way to ship a fix
#                to a VM that is already sending.
#   (no target)  defaults to the wholesale-vm SSH alias. Set SYNC_SSH_TARGET or pass user@host to override.
#                IP and VM_USER also override the SSH destination. INSTANCE and ZONE apply to --gcloud.
#   --gcloud     reach the VM with `gcloud compute ssh wholesale@wholesale-engine --zone us-central1-a` (needs the gcloud CLI) instead of plain ssh.
#                Files still go by rsync over ssh to the external IP. Plain ssh needs no gcloud once your public key is in the VM's metadata for user `wholesale`.
#   --dry-run    print every step and run nothing that changes anything (read-only probes still run: ssh reachability, local file lookups)
#   --yes        skip the "type MOVE" question
#   --with-code  also rsync the Mac's tracked + untracked-but-not-ignored code to the VM (use when the deploy/ folder is not on GitHub yet)
#   --force      continue although data/CLOUD_ACTIVE already exists on the Mac (the move was already done once)
#   --overwrite-vm-state  needed to copy state onto a VM that already owns it (2026-12-03: such a copy destroyed five days of live history)
#   --rollback   stop the VM services, copy the VM's state BACK to the Mac, re-enable the Mac's launchd jobs, write data/MAC_ACTIVE
#   --readiness  print a cutover-readiness report and a GO / NO-GO line. Changes NOTHING (read-only probes only). Exit 0 = GO, 1 = NO-GO.
#
# The order is the whole point (two senders = double e-mails to the same agent):
#   a  the VM answers ssh and already passed gcp_vm_setup.sh --check (nothing on the Mac has changed yet)
#   b  STOP the Mac services (watchdog first, so it cannot restart the sender; then brain; then the sender) and wait until no sender process is left
#   c  rsync the git-ignored runtime state to the VM (never --delete), chmod 600 .env there
#   d  write data/CLOUD_ACTIVE on the Mac and on the VM, remove data/MAC_ACTIVE on the VM
#   e  rename the Mac plists to *.plist.disabled so a reboot never restarts them
#   f  gcp_vm_setup.sh --check on the VM, then start the VM services
#   g  verification table: size + sha256 of the send log and the state, Mac vs VM (VM numbers are taken right after the copy, before it started)
#
# App passwords and keys travel only inside .env, over ssh. Nothing secret is printed or written anywhere else.
#
# Test hooks (environment): SYNC_REPO_ROOT, SYNC_AGENTS_DIR, SYNC_REMOTE_DIR, SYNC_WAIT_SECONDS.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${SYNC_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
AGENTS_DIR="${SYNC_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
REMOTE_DIR="${SYNC_REMOTE_DIR:-realestateauto}"
INSTANCE="${INSTANCE:-wholesale-engine}"
ZONE="${ZONE:-us-central1-a}"
SSH_TARGET="${SYNC_SSH_TARGET:-}"
if [ -z "$SSH_TARGET" ]; then
  if [ -n "${IP:-}" ]; then
    SSH_TARGET="${VM_USER:-wholesale}@$IP"
  else
    SSH_TARGET="${VM_USER:+$VM_USER@}wholesale-vm"
  fi
fi
IP="${IP:-136.115.127.37}"
VM_USER="${VM_USER:-wholesale}"
SETUP_SCRIPT="deploy/gcp_vm_setup.sh"
WAIT_SECONDS="${SYNC_WAIT_SECONDS:-90}"
LABEL_WATCHDOG="com.khatri.wholesale.watchdog"
LABEL_BRAIN="com.khatri.wholesale.brain"
LABEL_SENDER="com.khatri.wholesale.national"
LABEL_RUNNER="com.maharsh.wholesale"                           # the 24/7 Mac runner (deploy/install_mac_runner.sh, 2026-12-02)
STOP_ORDER="$LABEL_WATCHDOG $LABEL_BRAIN $LABEL_SENDER"        # the watchdog first: it would otherwise bootstrap the sender again
START_ORDER="$LABEL_SENDER $LABEL_WATCHDOG $LABEL_BRAIN"
# the 24/7 runner is stopped and restored too, wherever it is installed: leaving it running while the VM sends would mean two senders
if [ -f "$AGENTS_DIR/$LABEL_RUNNER.plist" ] || [ -f "$AGENTS_DIR/$LABEL_RUNNER.plist.disabled" ]; then
  STOP_ORDER="$LABEL_WATCHDOG $LABEL_BRAIN $LABEL_RUNNER $LABEL_SENDER"
  START_ORDER="$LABEL_RUNNER $LABEL_SENDER $LABEL_WATCHDOG $LABEL_BRAIN"
fi
# processes that may still be mid-send on the Mac when its launchd jobs are stopped
PROC_PATTERNS="national_autopilot.py --daemon|mail_hub.py --auto-run|bom_price_drop_sniper.py|autonomous_brain.py"

TARGET=""
SSH_KEY=""
DRY_RUN=0
ASSUME_YES=0
WITH_CODE=0
FORCE=0
ROLLBACK=0
READINESS=0
GCLOUD=0
CODE_ONLY=0
OVERWRITE_VM=0

usage() { sed -n '2,19p' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ssh-key) shift; SSH_KEY="${1:?--ssh-key needs a file}" ;;
    --dry-run) DRY_RUN=1 ;;
    --yes) ASSUME_YES=1 ;;
    --with-code) WITH_CODE=1 ;;
    --force) FORCE=1 ;;
    --code-only) CODE_ONLY=1 ;;
    --overwrite-vm-state) OVERWRITE_VM=1 ;;
    --rollback) ROLLBACK=1 ;;
    --readiness) READINESS=1 ;;
    --gcloud) GCLOUD=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) if [ -z "$TARGET" ]; then TARGET="$1"; else echo "unexpected argument: $1" >&2; exit 2; fi ;;
  esac
  shift
done
if [ "$GCLOUD" -eq 1 ]; then
  RSYNC_HOST="$VM_USER@$IP"                                      # files go by rsync over ssh to the external IP; commands go through gcloud
  TARGET="$VM_USER@$INSTANCE (gcloud, zone $ZONE)"
else
  [ -n "$TARGET" ] || TARGET="$SSH_TARGET"
  RSYNC_HOST="$TARGET"
fi
VM_HOST="${RSYNC_HOST#*@}"
if [ "$GCLOUD" -eq 1 ]; then TARGET_ARG="--gcloud"; else TARGET_ARG="$TARGET"; fi      # what to type after the script name in the hints below

SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
if [ -n "$SSH_KEY" ]; then
  SSH_OPTS="$SSH_OPTS -i $SSH_KEY"
elif [ "$GCLOUD" -eq 1 ] && [ -f "$HOME/.ssh/google_compute_engine" ]; then
  SSH_OPTS="$SSH_OPTS -i $HOME/.ssh/google_compute_engine"       # the key `gcloud compute ssh` makes for you
fi
# rssh: one command on the VM. -n: never read stdin (it would eat the loops below). The caller decides read-only or not: see run_remote
# shellcheck disable=SC2086
rssh() {
  if [ "$GCLOUD" -eq 1 ]; then
    local key_args=()
    [ -n "$SSH_KEY" ] && key_args=(--ssh-key-file "$SSH_KEY")
    gcloud compute ssh "$VM_USER@$INSTANCE" --zone "$ZONE" --quiet ${key_args[@]+"${key_args[@]}"} --command "$*" -- -n -o BatchMode=yes -o ConnectTimeout=15
  else
    ssh -n $SSH_OPTS "$TARGET" "$@"
  fi
}
RSYNC_RSH="ssh $SSH_OPTS"

DRY_TAG=""
[ "$DRY_RUN" -eq 1 ] && DRY_TAG=" (dry-run)"
NOW_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
STAMP="$(date +%Y%m%d-%H%M%S)"
GUI_DOMAIN="gui/$(id -u)"

say()  { printf '%s\n' "$*"; }
step() { printf '\n[STEP %s] %s\n' "$1" "$2"; }

# run: execute a changing command, or in --dry-run only print it
run() {
  if [ "$DRY_RUN" -eq 1 ]; then printf '  [dry-run] %s\n' "$*"; return 0; fi
  printf '  + %s\n' "$*"
  "$@"
}
# run_remote: a changing command on the VM (quoted as one string for the remote shell)
run_remote() {
  if [ "$DRY_RUN" -eq 1 ]; then printf '  [dry-run] ssh %s %s\n' "$TARGET" "$*"; return 0; fi
  printf '  + ssh %s %s\n' "$TARGET" "$*"
  rssh "$*"
}
die() { printf '\nSTOP: %s\n' "$*" >&2; exit 1; }

confirm() {
  [ "$DRY_RUN" -eq 1 ] && return 0
  [ "$ASSUME_YES" -eq 1 ] && return 0
  local answer
  read -r -p "$1 Type MOVE to continue: " answer
  [ "$answer" = "MOVE" ] || die "not confirmed; nothing was changed."
}

local_hash_line() {   # size sha256 name, for a file under REPO_ROOT (or "missing")
  local f="$REPO_ROOT/$1"
  if [ -f "$f" ]; then
    printf '%s %s' "$(wc -c <"$f" | tr -d ' ')" "$(shasum -a 256 "$f" | cut -d' ' -f1)"
  else
    printf 'missing -'
  fi
}
remote_hash_lines() {  # one "size sha256 name" line per file, computed on the VM
  rssh "cd $REMOTE_DIR && for f in data/overnight_drops/chat3_send_log.json data/overnight_drops/national_send_state.json; do if [ -f \"\$f\" ]; then printf '%s %s %s\n' \"\$(wc -c <\"\$f\" | tr -d ' ')\" \"\$(sha256sum \"\$f\" | cut -d' ' -f1)\" \"\$f\"; else printf 'missing - %s\n' \"\$f\"; fi; done" 2>/dev/null || true
}

mac_processes() { pgrep -f "$PROC_PATTERNS" 2>/dev/null || true; }

wait_for_no_processes() {
  local waited=0 pids
  while :; do
    pids="$(mac_processes)"
    [ -z "$pids" ] && { say "  no sender / reply-engine process is left on the Mac"; return 0; }
    [ "$waited" -ge "$WAIT_SECONDS" ] && die "still running on the Mac after ${WAIT_SECONDS}s (pids: $(echo "$pids" | tr '\n' ' ')). Stop them (kill) and run this again."
    say "  waiting for the Mac processes to exit (pids: $(echo "$pids" | tr '\n' ' '))"
    sleep 3
    waited=$((waited + 3))
  done
}

# live plists (so rollback re-enables exactly what was on before)
live_labels() {
  local label out=""
  for label in $START_ORDER; do
    [ -f "$AGENTS_DIR/$label.plist" ] && out="$out $label"
  done
  echo "$out"
}

# the files that make up the runtime state (all git-ignored). Prints lines "kind|path-relative-to-repo"
state_files() {
  [ -f "$REPO_ROOT/.env" ] && echo "file|.env"
  [ -f "$REPO_ROOT/config/settings.local.yaml" ] && echo "file|config/settings.local.yaml"
  if [ -f "$REPO_ROOT/config/sender_accounts.yaml" ]; then
    # tracked and unchanged = the VM already has it from git; untracked / modified = it carries the operator's own accounts
    if git -C "$REPO_ROOT" ls-files --error-unmatch config/sender_accounts.yaml >/dev/null 2>&1 \
       && git -C "$REPO_ROOT" diff --quiet -- config/sender_accounts.yaml 2>/dev/null; then
      :
    else
      echo "file|config/sender_accounts.yaml"
    fi
  fi
  [ -f "$REPO_ROOT/data/detroit/whale_mail_streets.json" ] && echo "file|data/detroit/whale_mail_streets.json"
  [ -d "$REPO_ROOT/data/overnight_drops" ] && echo "dir|data/overnight_drops"
  [ -d "$REPO_ROOT/data/brain" ] && echo "dir|data/brain"
  [ -d "$REPO_ROOT/data/sniper" ] && echo "dir|data/sniper"
  return 0
}

# rsync filter arguments for data/overnight_drops (array DROPS_FILTERS, never empty): skip scratch (_work, 1+ GB) except the sub-folders a queue file points at
build_drops_filters() {
  local refs name
  DROPS_FILTERS=()
  refs="$(grep -ohE '_work/[A-Za-z0-9._-]+' "$REPO_ROOT"/data/overnight_drops/*.json 2>/dev/null | sed 's|^_work/||' | sort -u || true)"
  if [ -n "$refs" ]; then
    DROPS_FILTERS+=("--include=/_work/")
    for name in $refs; do
      DROPS_FILTERS+=("--include=/_work/$name" "--include=/_work/$name/**")
    done
  fi
  DROPS_FILTERS+=("--exclude=/_work/*" "--exclude=*.lock" "--exclude=*.tmp" "--exclude=.DS_Store")
}

push_state() {   # Mac -> VM
  local kind path
  run_remote "mkdir -p $REMOTE_DIR/data/overnight_drops $REMOTE_DIR/data/brain $REMOTE_DIR/data/sniper $REMOTE_DIR/data/detroit $REMOTE_DIR/config $REMOTE_DIR/logs"
  while IFS='|' read -r kind path; do
    [ -n "$path" ] || continue
    if [ "$kind" = "file" ]; then
      run rsync -a --checksum --partial -e "$RSYNC_RSH" "$REPO_ROOT/$path" "$RSYNC_HOST:$REMOTE_DIR/$path" </dev/null
    elif [ "$path" = "data/overnight_drops" ]; then
      build_drops_filters
      run rsync -a --checksum --partial "${DROPS_FILTERS[@]}" -e "$RSYNC_RSH" "$REPO_ROOT/$path/" "$RSYNC_HOST:$REMOTE_DIR/$path/" </dev/null
    else
      run rsync -a --checksum --partial -e "$RSYNC_RSH" "$REPO_ROOT/$path/" "$RSYNC_HOST:$REMOTE_DIR/$path/" </dev/null
    fi
  done <<STATE_LIST
$(state_files)
STATE_LIST
  run_remote "chmod 600 $REMOTE_DIR/.env && chmod 700 $REMOTE_DIR/data/overnight_drops $REMOTE_DIR/data/brain"
}

# ====================================================================================================================================================
# --readiness: a read-only report. It changes nothing: no launchctl bootout, no rsync, no file written, nothing run on the VM except `true`, a file test and
# `gcp_vm_setup.sh --check` (which only reads). Every line is PASS / WARN / BLOCKER / INFO; any BLOCKER makes the last line NO-GO.
BLOCKERS=()
r_pass()    { printf '  PASS     %s\n' "$*"; }
r_info()    { printf '  INFO     %s\n' "$*"; }
r_warn()    { printf '  WARN     %s\n' "$*"; }
r_block()   { printf '  BLOCKER  %s\n' "$*"; BLOCKERS+=("$*"); }

port_open() {   # port_open HOST PORT : a bare TCP connect, 5 s
  if command -v nc >/dev/null 2>&1; then nc -z -w 5 "$1" "$2" >/dev/null 2>&1; return $?; fi
  ( exec 3<>"/dev/tcp/$1/$2" ) >/dev/null 2>&1
}

env_names() {   # names (never values) of the variables with a non-empty value in .env
  [ -f "$REPO_ROOT/.env" ] || return 0
  awk -F= '/^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=/ { n=$1; sub(/^[[:space:]]*(export[[:space:]]+)?/, "", n); v=substr($0, index($0, "=")+1); gsub(/^[ \t"'"'"']+|[ \t"'"'"']+$/, "", v); if (v != "") print n }' "$REPO_ROOT/.env"
}

queue_size() {  # "N items (H held)" for a queue file (a bare list or an object with a list inside), counts only
  python3 - "$1" <<'PY' 2>/dev/null || echo "unreadable"
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except FileNotFoundError:
    print("missing"); raise SystemExit
items = d if isinstance(d, list) else next((v for k, v in d.items() if isinstance(v, list) and k in ("items", "queue", "deals", "partners")), None)
if items is None:
    items = next((v for v in d.values() if isinstance(v, list)), [])
print("%d items (%d held)" % (len(items), sum(1 for i in items if isinstance(i, dict) and i.get("held"))))
PY
}

readiness() {
  say "CUTOVER READINESS: Mac -> $INSTANCE ($VM_HOST, zone $ZONE)   [read-only: nothing is changed]"
  say "  repository: $REPO_ROOT"
  local key="" cand

  say ""; say "Tools on this Mac"
  if command -v gcloud >/dev/null 2>&1; then r_pass "gcloud CLI installed ($(command -v gcloud))"; else
    r_warn "gcloud CLI is not installed. Plain ssh works without it once your public key is in the VM's metadata for user '$VM_USER' (Compute Engine -> Metadata -> SSH Keys)."
    r_info "to install it:  brew install --cask google-cloud-sdk   then   gcloud auth login   then   gcloud config set project <your-project-id>   then   gcloud compute ssh $INSTANCE --zone $ZONE"
  fi
  if command -v ssh >/dev/null 2>&1; then r_pass "ssh installed"; else r_block "ssh is not installed on this Mac"; fi
  if command -v rsync >/dev/null 2>&1; then r_pass "rsync installed ($(rsync --version 2>/dev/null | head -1))"; else r_block "rsync is not installed on this Mac (brew install rsync)"; fi

  say ""; say "ssh key"
  if [ -n "$SSH_KEY" ]; then
    if [ -f "$SSH_KEY" ]; then key="$SSH_KEY"; r_pass "ssh key given with --ssh-key exists ($SSH_KEY)"; else
      if [ "$GCLOUD" -eq 1 ]; then r_warn "the --ssh-key file does not exist yet ($SSH_KEY); gcloud can create it on the first 'gcloud compute ssh'"; else r_block "the --ssh-key file does not exist: $SSH_KEY"; fi
    fi
  else
    for cand in "$HOME/.ssh/wholesale_gcp" "$HOME/.ssh/google_compute_engine"; do
      if [ -f "$cand" ]; then key="$cand"; break; fi
    done
    if [ -n "$key" ]; then r_pass "ssh key found: $key"; else
      if [ "$GCLOUD" -eq 1 ]; then r_warn "no ssh key yet: 'gcloud compute ssh' creates ~/.ssh/google_compute_engine on first use"; else
        r_block "no ssh key for the VM (looked for ~/.ssh/wholesale_gcp and ~/.ssh/google_compute_engine). Make one: ssh-keygen -t ed25519 -f ~/.ssh/wholesale_gcp -C $VM_USER   then paste ~/.ssh/wholesale_gcp.pub into the VM's metadata (login name $VM_USER), or pass --ssh-key FILE"
        for cand in "$HOME/.ssh/id_ed25519" "$HOME/.ssh/id_rsa"; do [ -f "$cand" ] && r_info "found $cand: it is not known to be in the VM's metadata; pass --ssh-key $cand to try it"; done
      fi
    fi
  fi

  say ""; say "The VM"
  local reach=0
  if port_open "$VM_HOST" 22; then reach=1; r_pass "$VM_HOST:22 accepts a TCP connection"; else r_block "cannot reach $VM_HOST:22 (VM stopped, wrong IP, or the firewall rule for ssh is gone)"; fi
  if [ "$reach" -eq 1 ] && { [ -n "$key" ] || [ "$GCLOUD" -eq 1 ]; }; then
    local saved_opts="$SSH_OPTS"
    if [ -n "$key" ] && [ -z "$SSH_KEY" ]; then SSH_OPTS="$SSH_OPTS -i $key"; fi
    if rssh true >/dev/null 2>&1; then
      r_pass "ssh login as $VM_USER works"
      if rssh "test -f $REMOTE_DIR/scripts/national_autopilot.py" >/dev/null 2>&1; then r_pass "the code is on the VM (~/$REMOTE_DIR)"; else r_warn "no code on the VM yet: run the setup there first (deploy/README.md), or use --with-code"; fi
      if rssh "cd $REMOTE_DIR && $SETUP_SCRIPT --check" >/dev/null 2>&1; then r_pass "$SETUP_SCRIPT --check passes on the VM (Gmail ports, units, swap, timezone)"; else r_warn "$SETUP_SCRIPT --check does not pass on the VM yet (run it there and read the FAIL lines; the move re-runs it and stops if it fails)"; fi
    else
      r_block "ssh login as $VM_USER failed (key not in the VM's metadata for that user, or the user does not exist yet: run $SETUP_SCRIPT on the VM first)"
    fi
    SSH_OPTS="$saved_opts"
  elif [ "$reach" -eq 1 ]; then
    r_info "ssh login not tried (no key to try)"
  fi

  say ""; say "This Mac's state"
  local loaded="" label
  for label in $START_ORDER; do
    if launchctl list 2>/dev/null | awk -v l="$label" '$3 == l {found=1} END {exit !found}'; then loaded="$loaded $label"; fi
  done
  r_info "launchd jobs currently loaded:${loaded:- none} (the move stops and disables them)"
  r_info "live launchd plists:$(live_labels)"
  local pids; pids="$(mac_processes | tr '\n' ' ')"
  r_info "sender / reply-engine processes running on the Mac: ${pids:-none}"
  if [ -e "$REPO_ROOT/data/CLOUD_ACTIVE" ]; then r_block "data/CLOUD_ACTIVE already exists on the Mac: the state was moved before (use --rollback to come back, or --force to copy again)"; else r_pass "data/CLOUD_ACTIVE absent: the Mac still owns the state"; fi
  if [ -e "$REPO_ROOT/data/MAC_ACTIVE" ]; then r_info "data/MAC_ACTIVE is present (normal before the move)"; fi

  say ""; say ".env (names only, never values)"
  if [ ! -f "$REPO_ROOT/.env" ]; then r_block "no .env in $REPO_ROOT: the VM could not sign in to Gmail"; else
    local names; names="$(env_names)"
    r_info "variables with a value: $(printf '%s' "$names" | tr '\n' ' ')"
    for n in SMTP_USER SMTP_APP_PASSWORD; do
      if printf '%s\n' "$names" | grep -qx "$n"; then r_pass "$n is set"; else r_block "$n is missing or empty in .env (the sender cannot sign in)"; fi
    done
    for n in ANTHROPIC_API_KEY GOOGLE_MAPS_API_KEY DB_SYNC_KEY; do
      if printf '%s\n' "$names" | grep -qx "$n"; then r_pass "$n is set"; else r_warn "$n is not set in .env (run scripts/set_keys.py for the two API keys)"; fi
    done
    local mode; mode="$(stat -f '%Lp' "$REPO_ROOT/.env" 2>/dev/null || stat -c '%a' "$REPO_ROOT/.env" 2>/dev/null || echo '?')"
    if [ "$mode" = "600" ]; then r_pass ".env is chmod 600"; else r_warn ".env is chmod $mode (the copy sets 600 on the VM; fix it here too: chmod 600 .env)"; fi
  fi

  say ""; say "Queues and state"
  local f
  for f in national_send_queue.json partner_outreach_queue.json; do
    r_info "$f: $(queue_size "$REPO_ROOT/data/overnight_drops/$f")"
  done
  if [ -f "$REPO_ROOT/data/overnight_drops/national_send_state.json" ]; then r_pass "national_send_state.json present ($(wc -c <"$REPO_ROOT/data/overnight_drops/national_send_state.json" | tr -d ' ') bytes)"; else r_block "data/overnight_drops/national_send_state.json is missing: nothing to move"; fi
  if [ -f "$REPO_ROOT/data/overnight_drops/chat3_send_log.json" ]; then r_pass "chat3_send_log.json present ($(wc -c <"$REPO_ROOT/data/overnight_drops/chat3_send_log.json" | tr -d ' ') bytes)"; else r_warn "chat3_send_log.json is missing"; fi
  local free_kb; free_kb="$(df -k "$REPO_ROOT" 2>/dev/null | awk 'NR==2 {print $4}')"
  if [ -n "$free_kb" ]; then
    if [ "$free_kb" -ge 3145728 ]; then r_pass "free disk on this Mac: $((free_kb / 1048576)) GB"; else r_warn "free disk on this Mac: $((free_kb / 1024)) MB (under 3 GB: a rollback copy needs room)"; fi
  fi

  say ""
  if [ "${#BLOCKERS[@]}" -eq 0 ]; then
    say "GO: nothing blocks the cutover. Next: deploy/sync_to_cloud.sh ${TARGET_ARG} --dry-run, read it, then run it without --dry-run."
    return 0
  fi
  say "NO-GO: ${#BLOCKERS[@]} blocker(s):"
  local b i=0
  for b in "${BLOCKERS[@]}"; do i=$((i + 1)); say "  $i. $b"; done
  return 1
}

if [ "$READINESS" -eq 1 ]; then
  rc=0
  readiness || rc=$?
  exit "$rc"
fi

# ====================================================================================================================================================
if [ "$ROLLBACK" -eq 1 ]; then
  say "ROLLBACK: the VM's state goes back to the Mac, and the Mac sender is switched on again.$DRY_TAG"
  [ "$DRY_RUN" -eq 1 ] && say "(dry-run: nothing below is executed)"
  step a "the VM must answer ssh"
  if rssh true >/dev/null 2>&1; then say "  ssh ok"; else
    [ "$DRY_RUN" -eq 1 ] && say "  (dry-run) $TARGET is not reachable; a real run would stop here" || die "cannot ssh to $TARGET"
  fi
  confirm "This stops the VM sender and starts the Mac sender."

  step b "stop the VM services and wait until the VM sender is gone"
  run_remote "sudo systemctl stop wholesale-brain.timer wholesale-watchdog.timer wholesale-autopilot.service wholesale-brain.service wholesale-watchdog.service"
  run_remote "cd $REMOTE_DIR && rm -f data/CLOUD_ACTIVE && date -u +%FT%TZ > data/MAC_ACTIVE"
  if [ "$DRY_RUN" -eq 0 ]; then
    waited=0
    while rssh "systemctl is-active --quiet wholesale-autopilot.service || pgrep -f 'national_autopilot.py --daemon' >/dev/null"; do
      [ "$waited" -ge "$WAIT_SECONDS" ] && die "the VM sender is still running after ${WAIT_SECONDS}s: stop it on the VM, then run --rollback again"
      sleep 3; waited=$((waited + 3))
    done
    say "  VM sender is stopped"
  else
    say "  [dry-run] would wait until wholesale-autopilot is inactive on the VM"
  fi

  step c "copy the VM's state back to the Mac (overwritten Mac files are kept in data/.rollback-backup-$STAMP)"
  for d in data/overnight_drops data/brain data/sniper; do
    run mkdir -p "$REPO_ROOT/$d"
    # shellcheck disable=SC2086
    run rsync -a --checksum --partial --backup "--backup-dir=$REPO_ROOT/data/.rollback-backup-$STAMP/$d" --exclude=/_work --exclude=*.lock --exclude=*.tmp -e "$RSYNC_RSH" "$RSYNC_HOST:$REMOTE_DIR/$d/" "$REPO_ROOT/$d/" || say "  (nothing to copy back for $d)"
  done

  step d "markers on the Mac"
  run rm -f "$REPO_ROOT/data/CLOUD_ACTIVE"
  if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] write $REPO_ROOT/data/MAC_ACTIVE"; else printf 'rolled_back_at=%s\n' "$NOW_ISO" >"$REPO_ROOT/data/MAC_ACTIVE"; fi

  step e "re-enable the Mac launchd jobs (rename back, then bootstrap)"
  reenable=""
  if [ -f "$REPO_ROOT/data/.cloud_moved_plists" ]; then reenable="$(cat "$REPO_ROOT/data/.cloud_moved_plists")"; fi
  [ -n "$reenable" ] || reenable="$LABEL_SENDER $LABEL_WATCHDOG"          # no record: the two jobs that were live before the move
  run rm -f "$REPO_ROOT/data/.cloud_moved_plists"
  for label in $START_ORDER; do
    case " $reenable " in *" $label "*) ;; *) continue ;; esac
    if [ -f "$AGENTS_DIR/$label.plist.disabled" ]; then
      run mv "$AGENTS_DIR/$label.plist.disabled" "$AGENTS_DIR/$label.plist"
    fi
    if [ -f "$AGENTS_DIR/$label.plist" ] || [ "$DRY_RUN" -eq 1 ]; then
      run launchctl bootstrap "$GUI_DOMAIN" "$AGENTS_DIR/$label.plist" || say "  (bootstrap of $label failed or it is already loaded)"
    fi
  done
  say ""
  say "Rolled back. The Mac owns the state again (data/MAC_ACTIVE). Check: .venv/bin/python scripts/national_autopilot.py --status"
  exit 0
fi

# ====================================================================================================================================================
# tracked files only (never untracked ones: markers and state files under data/ are untracked), and never data/, state/, logs/ or .env
push_code() {
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] git ls-files --cached | rsync --files-from=- (tracked code only)"
    return 0
  fi
  git -C "$REPO_ROOT" ls-files -z --cached -- . ':(exclude)data' ':(exclude)state' ':(exclude)logs' ':(exclude).env' \
    | rsync -a --checksum --from0 --files-from=- --exclude=.DS_Store -e "$RSYNC_RSH" "$REPO_ROOT/" "$RSYNC_HOST:$REMOTE_DIR/"
}
if [ "$CODE_ONLY" -eq 1 ]; then
  say "Copy the tracked code to $TARGET (no state, no secrets, no markers).$DRY_TAG"
  push_code
  say "Done. Restart the services on the VM to run it: sudo systemctl restart wholesale-autopilot"
  exit 0
fi

# ====================================================================================================================================================
say "MOVE the sender to $TARGET (remote folder ~/$REMOTE_DIR).$DRY_TAG"
[ "$DRY_RUN" -eq 1 ] && say "(dry-run: nothing below changes anything)"
[ -d "$REPO_ROOT" ] || die "no repository at $REPO_ROOT"
if [ -e "$REPO_ROOT/data/CLOUD_ACTIVE" ] && [ "$FORCE" -eq 0 ]; then
  die "data/CLOUD_ACTIVE already exists on the Mac: the state was moved before. Use --rollback to come back, or --force to copy again."
fi
if [ ! -f "$REPO_ROOT/.env" ]; then
  [ "$DRY_RUN" -eq 1 ] && say "  WARNING: no .env in $REPO_ROOT (a real run stops here)" || die "no .env in $REPO_ROOT: the VM could not sign in to Gmail."
fi
if [ ! -f "$REPO_ROOT/data/overnight_drops/national_send_state.json" ]; then
  [ "$DRY_RUN" -eq 1 ] && say "  WARNING: no national_send_state.json (a real run stops here)" || die "no data/overnight_drops/national_send_state.json: nothing to move."
fi

step a "the VM must answer ssh, have the code and pass the setup check (nothing on the Mac has been touched yet)"
if rssh true >/dev/null 2>&1; then
  say "  ssh to $TARGET ok"
  if [ "$WITH_CODE" -eq 0 ]; then
    rssh "test -f $REMOTE_DIR/scripts/national_autopilot.py" >/dev/null 2>&1 || die "no code on the VM at ~/$REMOTE_DIR. Run deploy/gcp_vm_setup.sh there first (or pass --with-code)."
    if rssh "cd $REMOTE_DIR && deploy/gcp_vm_setup.sh --check" >/dev/null 2>&1; then say "  gcp_vm_setup.sh --check passed on the VM"; else
      die "gcp_vm_setup.sh --check failed on the VM. Run it there and fix what it prints; the Mac has not been changed."
    fi
  else
    say "  --with-code: the code is copied in step c (the setup check runs in step f)"
  fi
elif [ "$DRY_RUN" -eq 1 ]; then
  say "  (dry-run) $TARGET is not reachable right now; a real run would stop here"
else
  die "cannot ssh to $TARGET (BatchMode, no password prompt). Check the address, the key (--ssh-key) and that the VM is running."
fi
LIVE="$(live_labels)"
say "  Mac launchd jobs currently live (will be switched off, and restored by --rollback):${LIVE:- none}"
confirm "This stops the Mac sender and starts the VM sender."

if [ "$OVERWRITE_VM" -ne 1 ] && [ "$DRY_RUN" -eq 0 ]; then
  owner="$(rssh "if [ -f $REMOTE_DIR/data/CLOUD_ACTIVE ]; then echo VM_OWNS; fi" 2>/dev/null || true)"
  case "$owner" in
    *VM_OWNS*) die "the VM already owns the queue: its history is newer than the Mac's, and this copy would destroy it (nothing has been changed).
  To ship code:  deploy/sync_to_cloud.sh $TARGET_ARG --code-only
  To bring the state back first:  deploy/sync_to_cloud.sh $TARGET_ARG --rollback
  Only if the VM's history is truly disposable:  add --overwrite-vm-state" ;;
  esac
fi

step b "STOP the Mac services (watchdog, brain, then the sender) and wait until no process is left"
for label in $STOP_ORDER; do
  run launchctl bootout "$GUI_DOMAIN/$label" || say "  ($label was not loaded: fine)"
done
if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] would wait up to ${WAIT_SECONDS}s until pgrep finds none of: $PROC_PATTERNS"; else wait_for_no_processes; fi

step c "copy the runtime state to the VM (rsync -a --checksum, never --delete)"
if [ "$WITH_CODE" -eq 1 ]; then
  run_remote "mkdir -p $REMOTE_DIR"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] git ls-files --cached --others --exclude-standard | rsync --files-from=- (code only)"
  else
    git -C "$REPO_ROOT" ls-files -z --cached --others --exclude-standard -- . ':(exclude)data' ':(exclude)state' ':(exclude)logs' ':(exclude).env' \
      | rsync -a --checksum --from0 --files-from=- --exclude=.DS_Store -e "$RSYNC_RSH" "$REPO_ROOT/" "$RSYNC_HOST:$REMOTE_DIR/"
  fi
fi
push_state
if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] would read size + sha256 of the VM copies"; else REMOTE_HASHES="$(remote_hash_lines)"; fi

step d "ownership markers: data/CLOUD_ACTIVE on the Mac and the VM, data/MAC_ACTIVE removed on the VM"
if [ "$DRY_RUN" -eq 1 ]; then
  say "  [dry-run] write $REPO_ROOT/data/CLOUD_ACTIVE (host, time, live plists)"
else
  mkdir -p "$REPO_ROOT/data"
  { printf 'moved_at=%s\nhost=%s\n' "$NOW_ISO" "$TARGET"; for label in $LIVE; do printf 'plist=%s\n' "$label"; done; } >"$REPO_ROOT/data/CLOUD_ACTIVE"
  printf '%s' "$LIVE" | tr ' ' '\n' | sed '/^$/d' | tr '\n' ' ' >"$REPO_ROOT/data/.cloud_moved_plists"
fi
run rm -f "$REPO_ROOT/data/MAC_ACTIVE"
run_remote "cd $REMOTE_DIR && rm -f data/MAC_ACTIVE && date -u +%FT%TZ > data/CLOUD_ACTIVE"

step e "rename the Mac plists to *.plist.disabled (a reboot must never restart them)"
for label in $START_ORDER; do
  if [ -f "$AGENTS_DIR/$label.plist" ]; then
    run mv "$AGENTS_DIR/$label.plist" "$AGENTS_DIR/$label.plist.disabled"
  else
    say "  ($label.plist is not live: nothing to rename)"
  fi
done

step f "VM: setup check, then start the services"
run_remote "cd $REMOTE_DIR && deploy/gcp_vm_setup.sh --check" || die "the VM setup check failed AFTER the Mac was stopped. The Mac sender is OFF and the VM sender is NOT started. Fix what the check printed on the VM, then start it there (sudo systemctl start wholesale-autopilot) or come back with: deploy/sync_to_cloud.sh $TARGET_ARG --rollback"
run_remote "sudo systemctl daemon-reload && sudo systemctl start wholesale-autopilot.service wholesale-watchdog.timer wholesale-brain.timer"
if [ "$DRY_RUN" -eq 0 ]; then
  sleep 5
  say "  wholesale-autopilot is: $(rssh 'systemctl is-active wholesale-autopilot.service' 2>/dev/null || true)"
fi

step g "verification (VM numbers taken right after the copy, before the VM sender started)"
printf '  %-46s | %-30s | %s\n' "file" "Mac size / sha256 (first 12)" "VM size / sha256 (first 12)"
for f in data/overnight_drops/chat3_send_log.json data/overnight_drops/national_send_state.json; do
  l="$(local_hash_line "$f")"
  r="missing -"
  if [ "$DRY_RUN" -eq 0 ]; then
    r="$(printf '%s\n' "${REMOTE_HASHES:-}" | awk -v n="$f" '$3 == n {print $1" "$2}')"
    [ -n "$r" ] || r="missing -"
  fi
  ls_="${l%% *}"; lh="${l#* }"; rs="${r%% *}"; rh="${r#* }"
  verdict="(dry-run)"
  if [ "$DRY_RUN" -eq 0 ]; then if [ "$lh" = "$rh" ] && [ "$lh" != "-" ]; then verdict="MATCH"; else verdict="DIFFER"; fi; fi
  printf '  %-46s | %-30s | %-30s %s\n' "$f" "$ls_ ${lh:0:12}" "$rs ${rh:0:12}" "$verdict"
done
say ""
say "Next: on the VM run  journalctl -u wholesale-autopilot -f  and  cd ~/$REMOTE_DIR && .venv/bin/python scripts/national_autopilot.py --status"
say "Back to the Mac any time:  deploy/sync_to_cloud.sh $TARGET_ARG --rollback"
