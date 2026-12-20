#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST_DIR="${SCRIPT_DIR}/dist"
BUILD_TMP="$(mktemp -d)"
APP_PATH="${DIST_DIR}/HyperiumOS-Migrator"
DESKTOP_FILE="${HOME}/Desktop/HyperiumOS-Migrator.desktop"

trap 'rm -rf "${BUILD_TMP}"' EXIT

mkdir -p "${DIST_DIR}"
cp -r "${SCRIPT_DIR}/hyperiumos_migrate" "${BUILD_TMP}/"
find "${BUILD_TMP}" -name "__pycache__" -exec rm -rf {} +

python3 -m zipapp "${BUILD_TMP}" \
    --output "${APP_PATH}" \
    --python "/usr/bin/env python3" \
    --main "hyperiumos_migrate.cli:main" \
    --compress

chmod +x "${APP_PATH}"
echo "Built standalone app: ${APP_PATH}"

if [ -d "${HOME}/Desktop" ]; then
    cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Name=Migrate to HyperiumOS
Comment=Replace Ubuntu with HyperiumOS without deleting personal data
Exec=${APP_PATH} --gui
Icon=system-software-install
Terminal=false
Type=Application
Categories=System;Utility;
StartupNotify=true
EOF
    chmod +x "${DESKTOP_FILE}"
    if command -v gio >/dev/null 2>&1; then
        gio set "${DESKTOP_FILE}" metadata::trusted true 2>/dev/null || true
    fi
    echo "Installed Desktop shortcut: ${DESKTOP_FILE}"
fi
