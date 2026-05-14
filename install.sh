#!/usr/bin/env bash
# HP OMEN Fan Control – Install Script
# Installs the systemd service so that the fan daemon starts automatically.
# Usage: sudo bash install.sh [--profile <silent|balanced|performance|custom>]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="omen-fan-control"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
INSTALL_DIR="/opt/omen-fan-control"
PROFILE="balanced"

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[91m'; GRN='\033[92m'; YEL='\033[93m'; RST='\033[0m'; BOLD='\033[1m'

info()  { echo -e "${GRN}[INFO]${RST}  $*"; }
warn()  { echo -e "${YEL}[WARN]${RST}  $*"; }
error() { echo -e "${RED}[ERROR]${RST} $*" >&2; exit 1; }

# ── Root check ────────────────────────────────────────────────────────────────
[[ $EUID -ne 0 ]] && error "Run this script as root: sudo bash install.sh"

# ── Argument parsing ──────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
    case $1 in
        --profile|-p) PROFILE="$2"; shift 2 ;;
        --uninstall)  UNINSTALL=1; shift ;;
        --help|-h)
            echo "Usage: sudo bash install.sh [--profile <silent|balanced|performance|custom>]"
            echo "       sudo bash install.sh --uninstall"
            exit 0 ;;
        *) warn "Unknown argument: $1"; shift ;;
    esac
done

# ── Uninstall ─────────────────────────────────────────────────────────────────
if [[ "${UNINSTALL:-0}" == "1" ]]; then
    info "Stopping and disabling service…"
    systemctl stop  "${SERVICE_NAME}" 2>/dev/null || true
    systemctl disable "${SERVICE_NAME}" 2>/dev/null || true
    rm -f "${SERVICE_FILE}"
    rm -f "/usr/local/bin/omen-fan"
    rm -rf "/etc/omen-fan-control"
    systemctl daemon-reload
    info "Restoring auto fan control…"
    python3 "${INSTALL_DIR}/omen_fan_control.py" --restore 2>/dev/null || true
    info "Uninstalled. Files in ${INSTALL_DIR} were kept."
    exit 0
fi

# ── Python check ──────────────────────────────────────────────────────────────
PYTHON=$(command -v python3 2>/dev/null) || error "python3 not found. Install it first."
PY_VER=$("${PYTHON}" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
info "Found Python ${PY_VER} at ${PYTHON}"

# ── psutil check ──────────────────────────────────────────────────────────────
if ! "${PYTHON}" -c "import psutil" 2>/dev/null; then
    warn "psutil not found. Installing via pip…"
    pip install psutil --quiet || error "Failed to install psutil."
fi
info "psutil is available."

# ── Install files ─────────────────────────────────────────────────────────────
info "Installing files to ${INSTALL_DIR}…"
mkdir -p "${INSTALL_DIR}"
cp "${SCRIPT_DIR}/omen_fan_control.py" "${INSTALL_DIR}/"
mkdir -p "/etc/omen-fan-control"
cp "${SCRIPT_DIR}/config.json"         "/etc/omen-fan-control/"
chmod 755 "${INSTALL_DIR}/omen_fan_control.py"

# ── Create alias ──────────────────────────────────────────────────────────────
info "Creating alias 'omen-fan' in /usr/local/bin/…"
ln -sf "${INSTALL_DIR}/omen_fan_control.py" /usr/local/bin/omen-fan
chmod +x /usr/local/bin/omen-fan

# ── Write systemd unit ────────────────────────────────────────────────────────
info "Writing systemd service to ${SERVICE_FILE}…"
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=HP OMEN Fan Control Daemon
Documentation=file:///home/sarahm/OmenFanControl/README.md
After=multi-user.target
Wants=multi-user.target

[Service]
Type=simple
ExecStart=${PYTHON} ${INSTALL_DIR}/omen_fan_control.py --daemon --profile ${PROFILE} --config /etc/omen-fan-control/config.json
ExecStop=${PYTHON} ${INSTALL_DIR}/omen_fan_control.py --restore --config /etc/omen-fan-control/config.json
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=omen-fan-control

[Install]
WantedBy=multi-user.target
EOF

# ── Enable & start ────────────────────────────────────────────────────────────
info "Reloading systemd daemon…"
systemctl daemon-reload

info "Enabling and starting ${SERVICE_NAME}…"
systemctl enable "${SERVICE_NAME}"
systemctl start  "${SERVICE_NAME}"

sleep 2
if systemctl is-active --quiet "${SERVICE_NAME}"; then
    echo ""
    echo -e "${BOLD}${GRN}  ✓ HP OMEN Fan Control is running!${RST}"
    echo -e "    Profile  : ${BOLD}${PROFILE}${RST}"
    echo -e "    Monitor  : ${BOLD}sudo omen-fan --monitor${RST}"
    echo -e "    Logs     : journalctl -u ${SERVICE_NAME} -f"
    echo -e "    Status   : systemctl status ${SERVICE_NAME}"
    echo -e "    Stop     : systemctl stop  ${SERVICE_NAME}"
    echo ""
else
    warn "Service may not have started properly. Check:"
    warn "  journalctl -u ${SERVICE_NAME} -n 20"
fi
