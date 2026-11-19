#!/usr/bin/env bash
# Rebind the Portal accessibility service on a device and verify state dumps.
#
# The accessibility service can go stale after long sessions or force-stops:
# dumps come back empty or partial while the screen looks normal. Toggling
# the enabled_accessibility_services setting forces Android to destroy and
# recreate the service instance, which restarting the Portal app alone does
# not guarantee.
#
# Usage: scripts/portal_recover.sh [device-serial]
set -euo pipefail

serial="${1:-$(adb devices | awk 'NR==2 && $2 == "device" {print $1; exit}')}"
if [ -z "${serial}" ]; then
  echo "no online device found; pass a serial: $0 <serial>" >&2
  exit 1
fi

svc="com.mobilerun.portal/com.mobilerun.portal.service.MobilerunAccessibilityService"
current="$(adb -s "$serial" shell settings get secure enabled_accessibility_services | tr -d '\r')"
if [ -z "$current" ] || [ "$current" = "null" ]; then
  echo "no accessibility services enabled on $serial; enable Portal first" >&2
  exit 1
fi

echo "rebinding accessibility service on $serial ..."
adb -s "$serial" shell settings delete secure enabled_accessibility_services
sleep 1
adb -s "$serial" shell settings put secure enabled_accessibility_services "$current"
sleep 2
# The service rebinds, but the Portal app process keeps stale connection
# state; restarting it is what actually restores dumps.
adb -s "$serial" shell am force-stop com.mobilerun.portal
sleep 1
adb -s "$serial" shell monkey -p com.mobilerun.portal 1 >/dev/null 2>&1 || true
sleep 5

echo "rebound to: $current"
echo "verify with: uv run mobilerun doctor --device $serial"
