#!/usr/bin/env bash
# Run locally on the active VM from the updated checkout, as the service user.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -f data/CLOUD_ACTIVE || -e data/MAC_ACTIVE || ! -f .env ]]; then
    echo 'Expected an active cloud checkout with .env and no Mac owner.' >&2
    exit 1
fi
.venv/bin/python -c 'from engine import ceo_actions; from scripts.autonomy_hooks import run_ceo_actions'
.venv/bin/python scripts/v80_state_cleanup.py --apply
.venv/bin/python scripts/live_vm_smoke_test.py --json
bash deploy/install_units.sh wholesale-brain.timer
sudo systemctl restart wholesale-brain.timer
sudo systemctl restart wholesale-autopilot.service
sudo systemctl is-active --quiet wholesale-brain.timer
sudo systemctl is-active --quiet wholesale-autopilot.service
