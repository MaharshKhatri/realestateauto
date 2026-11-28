#!/usr/bin/env bash
# Renamed: this is a shim so old notes and commands keep working. The real script is deploy/gcp_vm_setup.sh (same flags).
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gcp_vm_setup.sh" "$@"
