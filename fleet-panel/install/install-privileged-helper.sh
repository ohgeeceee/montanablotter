#!/usr/bin/env bash
# One-time privileged setup (run with sudo).  Installs a narrowly scoped helper
# and a sudoers rule for the panel/collector user.  Run on the production VPS.
set -euo pipefail

PANEL_USER="${PANEL_USER:-ubuntu}"
HELPER_DIR="/usr/local/lib/fleet-panel"
HELPER="${HELPER_DIR}/ctl.py"
ALLOWED_DIR="/etc/fleet-panel"
ALLOWED_FILE="${ALLOWED_DIR}/allowed_units"
SUDOERS_FILE="/etc/sudoers.d/fleet-panel"
DEFAULT_UNITS="mtblotter.service
snitchdirectory.service
snitchdirectory-bot.service
tailscaled.service
nginx.service
redis-server.service"

if [[ "${EUID}" -ne 0 ]]; then
  echo "run this with sudo: sudo $0" >&2
  exit 2
fi

if [[ ! -f /opt/montanablotter/fleet-panel/install/ctl.py ]]; then
  echo "error: ctl.py not found; run this from the fleet-panel install" >&2
  exit 2
fi

install -d -m 0755 "$HELPER_DIR" "$ALLOWED_DIR" /var/log/fleet-panel
install -m 0755 /opt/montanablotter/fleet-panel/install/ctl.py "$HELPER"
if [[ ! -f "$ALLOWED_FILE" ]]; then
  printf '%s\n' "$DEFAULT_UNITS" > "$ALLOWED_FILE"
fi
chown root:root "$ALLOWED_FILE"
chmod 0644 "$ALLOWED_FILE"

cat > "${SUDOERS_FILE}.tmp" <<EOF
# fleet-panel: only the root-owned helper, which re-validates units/actions.
${PANEL_USER} ALL=(root) NOPASSWD: ${HELPER} *
EOF
chmod 0440 "${SUDOERS_FILE}.tmp"
if ! visudo -cf "${SUDOERS_FILE}.tmp" >/dev/null; then
  echo "error: generated sudoers file is invalid; not installing" >&2
  rm -f "${SUDOERS_FILE}.tmp"
  exit 2
fi
mv "${SUDOERS_FILE}.tmp" "$SUDOERS_FILE"
chown root:root "$SUDOERS_FILE"
chmod 0440 "$SUDOERS_FILE"

echo "installed helper: ${HELPER}"
echo "allowed units: ${ALLOWED_FILE}"
echo "sudoers: ${SUDOERS_FILE}"
echo "test as ${PANEL_USER}: sudo -u ${PANEL_USER} sudo -n ${HELPER} status mtblotter.service"