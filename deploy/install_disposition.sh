#!/usr/bin/env bash
# Run on the VM as the repository's owner. Read the private deployment seed from stdin.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
repo=$(pwd -P)
actor=$(id -un)
base=$(dirname "$repo")
[[ -f data/CLOUD_ACTIVE && ! -e data/MAC_ACTIVE && -f .env ]]
[[ "$repo" == "$base/realestateauto" && -x .venv/bin/python ]]
sudo -n true || sudo -v
staging=$(mktemp -d)
restore=()
clean_up() {
    code=$?
    if (( code != 0 && ${#restore[@]} )); then
        sudo -n systemctl start "${restore[@]}" || true
    fi
    rm -rf "$staging"
    exit "$code"
}
trap clean_up EXIT
cat > "$staging/seed.json"
.venv/bin/python -m json.tool "$staging/seed.json" >/dev/null
.venv/bin/python -m pip install --disable-pip-version-check -r deploy/requirements-dispo.txt
.venv/bin/python -c 'from engine import anthropic_dispo_brain, sms_transport; from scripts import desk_cli; import pypdf, docx, dns.resolver'
.venv/bin/python deploy/state_backup.py
timers=()
daemons=(wholesale-autopilot.service autonomous-sms.service)
jobs=()
files=()
base_escaped=$(printf '%s' "$base" | sed 's/[&|\\]/\\&/g')
for src in deploy/systemd/*.service deploy/systemd/*.timer; do
    unit=${src##*/}
    sed -e "s|@HOME@|$base_escaped|g" -e "s|@USER@|$actor|g" "$src" > "$staging/$unit"
    files+=("$staging/$unit")
    case "$unit" in *.timer) timers+=("$unit"); jobs+=("${unit%.timer}.service");; esac
done
sudo -n systemd-analyze verify "${files[@]}"
for unit in "${timers[@]}" "${daemons[@]}"; do
    if systemctl is-active --quiet "$unit"; then
        restore+=("$unit")
        sudo -n systemctl stop "$unit"
    fi
done
for unit in "${jobs[@]}"; do
    if systemctl is-active --quiet "$unit"; then sudo -n systemctl stop "$unit"; fi
done
for f in "${files[@]}"; do sudo -n install -m 0644 "$f" "/etc/systemd/system/${f##*/}"; done
sed -e "s|@HOME@|$base_escaped|g" -e "s|@USER@|$actor|g" deploy/logrotate-wholesale > "$staging/logrotate"
sudo -n install -m 0644 "$staging/logrotate" /etc/logrotate.d/wholesale
sudo -n systemctl daemon-reload
.venv/bin/python scripts/desk_cli.py seed < "$staging/seed.json"
smoke() {
    sudo -n systemd-run --quiet --wait --pipe --collect --uid="$actor" --working-directory="$repo" \
        --property='EnvironmentFile=-/etc/autonomous-acquisitions.env' \
        --property=RuntimeMaxSec=420 --property=TimeoutStopSec=10 \
        "$repo/.venv/bin/python" -m engine.anthropic_dispo_brain --tick --limit 1 --json "$@"
}
smoke --dry-run
smoke
sudo -n systemctl enable --now "${daemons[@]}" "${timers[@]}"
for unit in "${daemons[@]}" "${timers[@]}"; do
    printf '%s  ' "$unit"
    systemctl is-active "$unit"
done
.venv/bin/python scripts/desk_cli.py status
printf '%s\n' \
 '1. Add POOL_SMTP_11_USER and POOL_SMTP_11_PASS through POOL_SMTP_30_USER and POOL_SMTP_30_PASS in ~/realestateauto/.env. Publish aligned Google Workspace SPF, DKIM and DMARC, then restart wholesale-autopilot.service. The discovery and warmup are automatic.' \
 '2. After Telnyx C6B3A98 approves, attach the numbers to its campaign and messaging profile. Set TELNYX_API_KEY, TELNYX_PUBLIC_KEY, TELNYX_MESSAGING_PROFILE_ID, TELNYX_FROM_NUMBERS, TELNYX_BRAND_DAILY_CAP, TELNYX_TMOBILE_DAILY_CAP and TELNYX_CAMPAIGN_MPS to the approved values. Run sudo systemctl start telnyx-campaign.service. Set SMS_TRANSPORT_MODE=a2p_live in the active service environment, then restart autonomous-sms.service. Check scripts/desk_cli.py health.'
