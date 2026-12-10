#!/usr/bin/env bash
# Render deploy/systemd/*.service|*.timer and install them, the way deploy/gcp_vm_setup.sh and deploy/install_disposition.sh do.
# The templates hold @USER@ / @HOME@; copying them raw gives "bad unit file setting" (2026-12-09). Run on the VM as the repo's owner:
#
#   bash deploy/install_units.sh [--restart] [--dry-run] [UNIT ...]     # no UNIT = every template in deploy/systemd
#
# Safety:
#   * a rendered file that still holds @WORD@ is refused (nothing installed);
#   * systemd-analyze verify runs on every rendered file before anything is installed;
#   * an EnvironmentFile= line the INSTALLED unit has and the template lacks is kept, in a drop-in
#     /etc/systemd/system/<unit>.d/10-preserved-environment.conf, so a service never loses its environment;
#   * --dry-run renders and diffs against what is installed, changes nothing.
# Test seams: UNITS_SYSTEMD_DIR (default /etc/systemd/system), UNITS_NO_SYSTEMCTL=1 (no sudo, no systemctl), UNITS_USER / UNITS_BASE.
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
repo=$(pwd -P)
actor=${UNITS_USER:-$(id -un)}
base=${UNITS_BASE:-$(dirname "$repo")}
target=${UNITS_SYSTEMD_DIR:-/etc/systemd/system}
nosys=${UNITS_NO_SYSTEMCTL:-0}
restart=0; dry=0; want=()
for a in "$@"; do
    case "$a" in
        --restart) restart=1 ;;
        --dry-run) dry=1 ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        -*) echo "unknown flag $a" >&2; exit 2 ;;
        *) want+=("${a##*/}") ;;
    esac
done
if (( ${#want[@]} == 0 )); then
    for src in deploy/systemd/*.service deploy/systemd/*.timer; do want+=("${src##*/}"); done
fi
run() { if [[ "$nosys" == 1 ]]; then "$@"; else sudo -n "$@"; fi; }
staging=$(mktemp -d); trap 'rm -rf "$staging"' EXIT
base_escaped=$(printf '%s' "$base" | sed 's/[&|\\]/\\&/g')
actor_escaped=$(printf '%s' "$actor" | sed 's/[&|\\]/\\&/g')
for unit in "${want[@]}"; do
    src="deploy/systemd/$unit"
    [[ -f "$src" ]] || { echo "no template $src" >&2; exit 2; }
    sed -e "s|@HOME@|$base_escaped|g" -e "s|@USER@|$actor_escaped|g" "$src" > "$staging/$unit"
    if grep -nE '@[A-Z_]+@' "$staging/$unit" >&2; then echo "REFUSED: $unit still has a placeholder after rendering" >&2; exit 3; fi
done
if [[ "$nosys" != 1 ]] && command -v systemd-analyze >/dev/null; then
    files=(); for unit in "${want[@]}"; do files+=("$staging/$unit"); done
    run systemd-analyze verify "${files[@]}"
fi
for unit in "${want[@]}"; do
    installed="$target/$unit"
    dropdir="$target/$unit.d"; drop="$dropdir/10-preserved-environment.conf"
    keep=()
    if [[ -f "$installed" ]]; then
        while IFS= read -r line; do
            grep -qxF "$line" "$staging/$unit" || keep+=("$line")
        done < <(grep -E '^[[:space:]]*EnvironmentFile=' "$installed" | sed 's/^[[:space:]]*//' || true)
    fi
    if (( dry )); then
        echo "== $unit"; diff -u "$installed" "$staging/$unit" 2>/dev/null || true
        for k in "${keep[@]}"; do echo "   would keep in $drop: $k"; done
        continue
    fi
    run install -m 0644 "$staging/$unit" "$installed"
    if (( ${#keep[@]} )); then
        { echo "# kept by deploy/install_units.sh: the installed unit had these and the template does not"; echo "[Service]"
          printf '%s\n' "${keep[@]}"; } > "$staging/$unit.keep"
        run mkdir -p "$dropdir"
        run install -m 0644 "$staging/$unit.keep" "$drop"
        echo "kept ${#keep[@]} EnvironmentFile line(s) for $unit in $drop"
    fi
    echo "installed $installed"
done
(( dry )) && exit 0
[[ "$nosys" == 1 ]] && exit 0
run systemctl daemon-reload
for unit in "${want[@]}"; do                 # a template marked "# install_units: enable" (v6.6: the one-shot salvage timer) is enabled and started
    if [[ "$unit" == *.timer ]] && grep -qx '# install_units: enable' "deploy/systemd/$unit" && ! systemctl is-enabled --quiet "$unit"; then
        run systemctl enable --now "$unit"; echo "enabled $unit"
    fi
done
if (( restart )); then
    for unit in "${want[@]}"; do
        # a running service is restarted, and so is a FAILED daemon (e.g. one a bad unit file stopped); a timer's oneshot job is never started by a deploy
        case "$unit" in *.service)
            if systemctl is-active --quiet "$unit"; then run systemctl restart "$unit"
            elif systemctl is-failed --quiet "$unit" && [[ ! -f "deploy/systemd/${unit%.service}.timer" ]]; then run systemctl reset-failed "$unit"; run systemctl restart "$unit"
            fi ;;
        esac
    done
    for unit in "${want[@]}"; do printf '%s  ' "$unit"; systemctl is-active "$unit" || true; done
fi
