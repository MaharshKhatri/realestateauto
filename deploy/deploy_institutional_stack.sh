#!/usr/bin/env bash
# Minimal-diff Ubuntu 24.04 deployment for the institutional SMS + consent stack.
#
# Target: wholesale-vm, user ubuntu, /home/ubuntu/realestateauto.
# The script is idempotent: it never overwrites an existing
# /etc/autonomous-acquisitions.env, and it only replaces generated glue/unit
# files when their contents actually change.
#
# Run as root (preferred) or as a sudo-capable user:
#   sudo bash deploy/deploy_institutional_stack.sh

set -euo pipefail
umask 027

readonly REPO_ROOT="${REPO_ROOT:-/home/ubuntu/realestateauto}"
readonly SERVICE_USER="${SERVICE_USER:-ubuntu}"
readonly ENV_FILE="${ENV_FILE:-/etc/autonomous-acquisitions.env}"
readonly SYSTEMD_UNIT="${SYSTEMD_UNIT:-/etc/systemd/system/autonomous-sms.service}"
readonly SERVICE_NAME="autonomous-sms.service"
readonly LISTEN_HOST="127.0.0.1"
readonly LISTEN_PORT="8107"
readonly LAUNCHER_PATH="${REPO_ROOT}/scripts/run_institutional_stack.py"
readonly STATE_DIR="${REPO_ROOT}/state"
readonly VENV_DIR="${REPO_ROOT}/.venv"
readonly VENV_PYTHON="${VENV_DIR}/bin/python"

log() {
    printf '[deploy] %s\n' "$*"
}

fail() {
    printf '[deploy] ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "${EUID}" -eq 0 ]]; then
    SUDO_CMD=()
elif command -v sudo >/dev/null 2>&1; then
    SUDO_CMD=(sudo)
else
    fail "Run as root or install sudo for this user."
fi

run_root() {
    "${SUDO_CMD[@]}" "$@"
}

if [[ "${EUID}" -eq 0 ]]; then
    run_as_service_user() {
        runuser -u "${SERVICE_USER}" -- "$@"
    }
elif [[ "$(id -un)" == "${SERVICE_USER}" ]]; then
    run_as_service_user() {
        "$@"
    }
else
    run_as_service_user() {
        sudo -u "${SERVICE_USER}" -- "$@"
    }
fi

[[ -d "${REPO_ROOT}" ]] || fail "Repository not found: ${REPO_ROOT}"
id "${SERVICE_USER}" >/dev/null 2>&1 || fail "Missing user: ${SERVICE_USER}"
SERVICE_GROUP="$(id -gn "${SERVICE_USER}")"
readonly SERVICE_GROUP

install_os_prerequisites() {
    local packages=()
    if ! command -v python3 >/dev/null 2>&1; then
        packages+=(python3 python3-venv)
    else
        local venv_probe
        venv_probe="$(mktemp -d)"
        if ! python3 -m venv "${venv_probe}/venv" >/dev/null 2>&1; then
            packages+=(python3-venv)
        fi
        rm -rf "${venv_probe}"
    fi
    if ! command -v curl >/dev/null 2>&1; then
        packages+=(curl)
    fi
    if ((${#packages[@]} == 0)); then
        return
    fi
    command -v apt-get >/dev/null 2>&1 \
        || fail "Missing OS packages (${packages[*]}) and apt-get is unavailable."
    log "Installing OS prerequisites: ${packages[*]}"
    run_root apt-get update
    run_root apt-get install -y --no-install-recommends "${packages[@]}"
}

install_python_dependencies() {
    if [[ ! -x "${VENV_PYTHON}" ]]; then
        log "Creating virtualenv at ${VENV_DIR}"
        run_as_service_user python3 -m venv "${VENV_DIR}"
    fi
    if [[ "${EUID}" -eq 0 ]]; then
        run_root chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${VENV_DIR}"
    fi
    if ! run_as_service_user "${VENV_PYTHON}" -m pip --version >/dev/null 2>&1; then
        run_as_service_user "${VENV_PYTHON}" -m ensurepip --upgrade
    fi
    local dependencies=(
        'fastapi>=0.115,<1'
        'uvicorn>=0.30,<1'
        'httpx>=0.27,<1'
        'PyNaCl>=1.5,<2'
        'APScheduler>=3.10,<4'
        'pydantic>=2,<3'
    )
    log "Installing/checking Python dependencies in ${VENV_DIR}"
    run_as_service_user "${VENV_PYTHON}" -m pip install \
        --disable-pip-version-check \
        --no-input \
        "${dependencies[@]}"
}

install_env_template() {
    if [[ -e "${ENV_FILE}" ]]; then
        run_root chmod 600 "${ENV_FILE}"
        log "Keeping existing secret file ${ENV_FILE} (mode 600 enforced)"
        return
    fi
    log "Creating secret-free environment template at ${ENV_FILE}"
    # noclobber makes a concurrent creator win safely instead of being
    # overwritten; the outer existence check keeps reruns idempotent.
    run_root bash -c '
        set -euo pipefail
        umask 077
        set -o noclobber
        cat >"$1"
    ' _ "${ENV_FILE}" <<ENVEOF
# Autonomous Acquisitions runtime configuration.
# Fill values locally on the server; never commit this file.

SMS_STATE_DIR=${STATE_DIR}

# E.164 sender number purchased from the SMS provider.
# SMS_FROM_NUMBER=

# Public HTTPS origin routed by cloudflared to 127.0.0.1:8107.
# PUBLIC_WEBHOOK_BASE_URL=

# Comma-separated exact origins allowed to POST /v1/sms-consent.
# ALLOWED_CONSENT_ORIGINS=https://compliance.example

# Telnyx credentials and messaging profile.
# TELNYX_API_KEY=
# TELNYX_PUBLIC_KEY=
# TELNYX_MESSAGING_PROFILE_ID=
ENVEOF
    run_root chmod 600 "${ENV_FILE}"
}

install_launcher() {
    local temporary
    temporary="$(mktemp)"
    cat >"${temporary}" <<'PYEOF'
"""Combined SMS webhook + consent FastAPI entry point for systemd."""

from __future__ import annotations

import uvicorn

from engine.consent_endpoint import ConsentEndpointConfig, install_consent_endpoint
from engine.desk import install_desk
from engine.sms_gateway import create_app_from_env

app = create_app_from_env()
install_consent_endpoint(
    app,
    config=ConsentEndpointConfig.from_env(),
    ledger=app.state.gateway.ledger,
)
install_desk(app)  # read-only /desk page, token in DESK_TOKEN


def main() -> None:
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8107,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,
    )


if __name__ == "__main__":
    main()
PYEOF
    if [[ -f "${LAUNCHER_PATH}" ]] && cmp -s "${temporary}" "${LAUNCHER_PATH}"; then
        log "Combined launcher is unchanged"
    else
        log "Installing combined launcher at ${LAUNCHER_PATH}"
        if [[ "${EUID}" -eq 0 ]]; then
            install -m 0644 -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" \
                "${temporary}" "${LAUNCHER_PATH}"
        else
            run_root install -m 0644 -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" \
                "${temporary}" "${LAUNCHER_PATH}"
        fi
    fi
    rm -f "${temporary}"
    run_as_service_user "${VENV_PYTHON}" - "${LAUNCHER_PATH}" <<'PY'
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_text(encoding="utf-8")
compile(source, sys.argv[1], "exec")
PY
}

install_systemd_unit() {
    local temporary
    temporary="$(mktemp)"
    cat >"${temporary}" <<UNITEOF
[Unit]
Description=Autonomous Acquisitions SMS Webhook and Consent API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_GROUP}
WorkingDirectory=${REPO_ROOT}
EnvironmentFile=${ENV_FILE}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONPATH=${REPO_ROOT}
ExecStart=${VENV_PYTHON} ${LAUNCHER_PATH}
Restart=always
RestartSec=3
TimeoutStartSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${STATE_DIR} ${REPO_ROOT}/data ${REPO_ROOT}/logs
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=true
MemoryDenyWriteExecute=true
UMask=0077

[Install]
WantedBy=multi-user.target
UNITEOF
    if [[ -f "${SYSTEMD_UNIT}" ]] && cmp -s "${temporary}" "${SYSTEMD_UNIT}"; then
        log "systemd unit is unchanged"
    else
        log "Installing systemd unit ${SYSTEMD_UNIT}"
        run_root install -m 0644 -o root -g root "${temporary}" "${SYSTEMD_UNIT}"
    fi
    rm -f "${temporary}"
}

install_campaign_timer() {
    local unit rendered
    # the private /desk page needs a token: made once, kept only in the root-only env file
    if ! run_root grep -q '^DESK_TOKEN=' "${ENV_FILE}"; then
        printf 'DESK_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
            | run_root tee -a "${ENV_FILE}" >/dev/null
        run_root chmod 600 "${ENV_FILE}"
    fi
    for unit in telnyx-campaign.service telnyx-campaign.timer wholesale-orchestrator.service wholesale-orchestrator.timer; do
        rendered="$(mktemp)"
        sed -e "s|@HOME@|$(dirname "${REPO_ROOT}")|g" -e "s|@USER@|${SERVICE_USER}|g" "${REPO_ROOT}/deploy/systemd/${unit}" >"${rendered}"
        run_root install -m 0644 -o root -g root "${rendered}" "/etc/systemd/system/${unit}"
        rm -f "${rendered}"
    done
    run_root systemctl daemon-reload
    run_root systemctl enable --now telnyx-campaign.timer wholesale-orchestrator.timer
}

verify_http_surface() {
    local health_json=""
    local attempt
    for attempt in {1..30}; do
        if health_json="$(curl -fsS --max-time 3 \
            "http://${LISTEN_HOST}:${LISTEN_PORT}/healthz" 2>/dev/null)"; then
            break
        fi
        health_json=""
        sleep 1
    done
    [[ -n "${health_json}" ]] \
        || fail "healthz did not become ready on ${LISTEN_HOST}:${LISTEN_PORT}"
    printf '[deploy] healthz: %s\n' "${health_json}"

    local response_file http_code
    response_file="$(mktemp)"
    http_code="$(curl -sS --max-time 5 -o "${response_file}" -w '%{http_code}' \
        -X POST \
        -H 'Content-Type: application/json' \
        --data '{"event_type":"synthetic.healthcheck"}' \
        "http://${LISTEN_HOST}:${LISTEN_PORT}/webhooks/sms/telnyx" || true)"
    rm -f "${response_file}"
    if [[ "${http_code}" != "403" ]]; then
        fail "Unsigned Telnyx webhook returned HTTP ${http_code}; expected 403. " \
            "Set TELNYX_PUBLIC_KEY in ${ENV_FILE}, then rerun this script."
    fi
    log "Unsigned Telnyx webhook: HTTP 403 (expected)"
}

verify_cloudflared() {
    printf '\n[deploy] cloudflared tunnel verification\n'
    if ! command -v cloudflared >/dev/null 2>&1; then
        printf '[deploy]   binary: NOT INSTALLED\n'
        printf '[deploy]   tunnel: NOT VERIFIED (install cloudflared and route the public hostname)\n'
        return
    fi
    printf '[deploy]   binary: %s\n' "$(command -v cloudflared)"

    local unit_state="not installed"
    if run_root systemctl list-unit-files cloudflared.service \
        --no-legend 2>/dev/null | grep -q '^cloudflared\.service'; then
        unit_state="$(run_root systemctl is-active cloudflared.service 2>/dev/null || true)"
    fi
    printf '[deploy]   cloudflared.service: %s\n' "${unit_state}"

    local tunnel_output=""
    if tunnel_output="$(run_root cloudflared tunnel list 2>&1)"; then
        printf '%s\n' "${tunnel_output}"
    elif tunnel_output="$(run_as_service_user cloudflared tunnel list 2>&1)"; then
        printf '%s\n' "${tunnel_output}"
    else
        printf '[deploy]   tunnel list: UNAVAILABLE (cloudflared is not authenticated)\n'
    fi
}

main() {
    log "Target repository: ${REPO_ROOT}"
    install_os_prerequisites
    local required_command
    for required_command in python3 systemctl curl; do
        command -v "${required_command}" >/dev/null 2>&1 \
            || fail "Required command not found: ${required_command}"
    done
    run_as_service_user mkdir -p "${STATE_DIR}" "${REPO_ROOT}/scripts" "${REPO_ROOT}/data" "${REPO_ROOT}/logs"
    install_python_dependencies
    install_env_template
    install_launcher
    install_systemd_unit
    install_campaign_timer

    log "Reloading systemd and enabling ${SERVICE_NAME}"
    run_root systemctl daemon-reload
    run_root systemctl enable "${SERVICE_NAME}"
    run_root systemctl restart "${SERVICE_NAME}"

    log "Checking required systemd services"
    if ! run_root systemctl is-active \
        wholesale-autopilot.service "${SERVICE_NAME}"; then
        fail "wholesale-autopilot.service and ${SERVICE_NAME} must both be active."
    fi

    verify_http_surface
    verify_cloudflared
    log "Deployment verification complete"
}

main "$@"