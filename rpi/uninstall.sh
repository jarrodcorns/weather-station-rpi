#!/usr/bin/env bash
# Removes the service and program files. History and settings in /var/lib/weather-station are kept
# unless you pass --purge.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
systemctl disable --now weather-station.service 2>/dev/null || true
rm -f /etc/systemd/system/weather-station.service
systemctl daemon-reload
rm -rf /opt/weather-station
if [ "${1:-}" = "--purge" ]; then rm -rf /var/lib/weather-station; fi
echo "Removed."
