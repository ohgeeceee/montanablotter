#!/usr/bin/env bash
# Install the fleet-panel collector on a Linux node (or as root on a VPS).
# The hub is the control plane; this script only installs the outbound agent.
set -euo pipefail

HUB_URL="${HUB_URL:-http://100.92.199.41:8765}"
NODE_ID="${NODE_ID:-}"
TOKEN="${TOKEN:-}"
ROLE="agent"
TAGS=""
ROOTS="${FLEET_FILE_ROOTS:-/opt/montanablotter/fleet-panel|/opt/montanablotter/logs|/opt/montanablotter/services|/opt/montanablotter/agent-queue}"
LOGS="${FLEET_LOG_FILES:-/opt/montanablotter/logs/*.log}"
UNITS="${FLEET_ALLOWED_UNITS:-mtblotter.service|snitchdirectory.service|snitchdirectory-bot.service|tailscaled.service|nginx.service|redis-server.service}"
BLOTTER_DB="${FLEET_BLOTTER_DB:-/opt/montanablotter/blotter.db}"
HERMES_JOBS="${FLEET_HERMES_JOBS:-/home/ubuntu/.hermes/cron/jobs.json}"
SCOPE="${FLEET_SCOPE:-system}"
POLL="${FLEET_POLL_SECONDS:-15}"

usage() {
  cat <<'EOF'
Usage: install-collector.sh --node-id ID --token TOKEN [options]

Required:
  --node-id ID       Hub node id (from fleetctl node-add / the panel)
  --token TOKEN      One-time node token

Options:
  --hub-url URL      Hub base URL (default: http://100.92.199.41:8765)
  --role ROLE        prod|dev|agent|scraper (metadata only)
  --tags TAGS        Comma/semicolon separated tags (metadata only)
  --roots PATH|PATH   Allowed file roots (default mtblotter logs/services/agent-queue)
  --logs GLOB|GLOB     Log files/globs to tail
  --units UNIT|UNIT    Allowed systemd units for service actions
  --blotter-db PATH    Path to blotter.db for support/agent summaries
  --hermes-jobs PATH   Path to Hermes jobs.json
  --scope system|user  systemd scope for service actions (default system)
  --poll SECONDS    Heartbeat interval (default 15, min 5)
  -h, --help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --node-id) NODE_ID="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --hub-url) HUB_URL="$2"; shift 2 ;;
    --role) ROLE="$2"; shift 2 ;;
    --tags) TAGS="$2"; shift 2 ;;
    --roots) ROOTS="$2"; shift 2 ;;
    --logs) LOGS="$2"; shift 2 ;;
    --units) UNITS="$2"; shift 2 ;;
    --blotter-db) BLOTTER_DB="$2"; shift 2 ;;
    --hermes-jobs) HERMES_JOBS="$2"; shift 2 ;;
    --scope) SCOPE="$2"; shift 2 ;;
    --poll) POLL="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -z "$NODE_ID" || -z "$TOKEN" ]]; then
  echo "error: --node-id and --token are required" >&2
  usage
  exit 2
fi
if ! command -v curl >/dev/null; then echo "error: curl is required" >&2; exit 2; fi
if ! command -v python3 >/dev/null; then echo "error: python3 is required" >&2; exit 2; fi

if [[ "${EUID}" -eq 0 ]]; then
  INSTALL_DIR="/opt/fleet-collector"
  UNIT_PATH="/etc/systemd/system/fleet-collector.service"
  RUN_AS="root"
else
  INSTALL_DIR="${HOME}/.local/share/fleet-collector"
  UNIT_PATH="${HOME}/.config/systemd/user/fleet-collector.service"
  RUN_AS="${USER}"
fi

mkdir -p "$INSTALL_DIR" "$(dirname "$UNIT_PATH")"
chmod 700 "$INSTALL_DIR" 2>/dev/null || true

echo "==> downloading collector"
curl -fsSL "${HUB_URL}/static/collector.py" -o "${INSTALL_DIR}/collector.py"
chmod +x "${INSTALL_DIR}/collector.py"

ENV_FILE="${INSTALL_DIR}/env"
umask 077
cat > "$ENV_FILE" <<EOF
FLEET_HUB_URL=${HUB_URL}
FLEET_NODE_ID=${NODE_ID}
FLEET_TOKEN=${TOKEN}
FLEET_SCOPE=${SCOPE}
FLEET_FILE_ROOTS=${ROOTS}
FLEET_LOG_FILES=${LOGS}
FLEET_ALLOWED_UNITS=${UNITS}
FLEET_BLOTTER_DB=${BLOTTER_DB}
FLEET_HERMES_JOBS=${HERMES_JOBS}
FLEET_POLL_SECONDS=${POLL}
EOF
chmod 600 "$ENV_FILE"

cat > "${INSTALL_DIR}/fleet-collector.service" <<EOF
[Unit]
Description=fleet-panel collector for ${NODE_ID}
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/collector.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
chmod 644 "${INSTALL_DIR}/fleet-collector.service"

if [[ "${EUID}" -eq 0 ]]; then
  cp "${INSTALL_DIR}/fleet-collector.service" "$UNIT_PATH"
  systemctl daemon-reload
else
  cp "${INSTALL_DIR}/fleet-collector.service" "$UNIT_PATH"
  systemctl --user daemon-reload
fi

echo "==> onboarding test (register + heartbeat + drain queued tasks)"
FLEET_HUB_URL="$HUB_URL" \
FLEET_NODE_ID="$NODE_ID" \
FLEET_TOKEN="$TOKEN" \
FLEET_SCOPE="$SCOPE" \
FLEET_FILE_ROOTS="$ROOTS" \
FLEET_LOG_FILES="$LOGS" \
FLEET_ALLOWED_UNITS="$UNITS" \
FLEET_BLOTTER_DB="$BLOTTER_DB" \
FLEET_HERMES_JOBS="$HERMES_JOBS" \
FLEET_POLL_SECONDS="$POLL" \
python3 "${INSTALL_DIR}/collector.py" --once

if [[ "${EUID}" -eq 0 ]]; then
  systemctl enable --now fleet-collector.service
else
  systemctl --user enable --now fleet-collector.service
  loginctl enable-linger "$USER" 2>/dev/null || true
fi

echo "==> installed"
echo "install dir: ${INSTALL_DIR}"
echo "unit: ${UNIT_PATH}"
echo "node: ${NODE_ID} (role ${ROLE})"
echo "Next: open the hub, refresh Nodes/Admin or the fleet overview, and confirm the node shows online."
if [[ "${EUID}" -ne 0 ]]; then
  echo "Note: this user unit starts at login/linger. For boot-start without login, run this installer with sudo or install a system unit."
fi