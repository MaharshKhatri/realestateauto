#!/bin/sh
# Use --root for a staged tree. Enabling creates a timer link and never starts a service.
set -eu
home=${1:?absolute operator home}
account=${2:?system account}
root=${3:-/}
case "$home" in /*) ;; *) exit 2 ;; esac
case "$account" in *[!a-zA-Z0-9_-]*|'') exit 2 ;; esac
case "$home" in *[!a-zA-Z0-9_./-]*|*..*) exit 2 ;; esac
dest="$root/etc/systemd/system"
install -d -m 0755 "$dest"
for unit in wholesale-outreach.service wholesale-outreach.timer; do
  sed -e "s|@HOME@|$home|g" -e "s|@USER@|$account|g" "$(dirname "$0")/$unit" > "$dest/$unit"
  chmod 0644 "$dest/$unit"
done
systemctl --root="$root" enable wholesale-outreach.timer
systemctl --root="$root" is-enabled wholesale-outreach.timer
