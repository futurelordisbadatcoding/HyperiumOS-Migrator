#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_NAME="hyperiumos-migrator"
VERSION="1.0.0"
ARCH="amd64"
STAGE="${SCRIPT_DIR}/dist/${PKG_NAME}_${VERSION}_${ARCH}"

rm -rf "${STAGE}"
mkdir -p "${STAGE}/DEBIAN" \
    "${STAGE}/usr/bin" \
    "${STAGE}/usr/lib/python3/dist-packages" \
    "${STAGE}/usr/share/applications" \
    "${STAGE}/usr/share/polkit-1/actions"

cp -r "${SCRIPT_DIR}/hyperiumos_migrate" "${STAGE}/usr/lib/python3/dist-packages/"
find "${STAGE}/usr/lib/python3/dist-packages" -name "__pycache__" -exec rm -rf {} +
chmod 0755 "${STAGE}/usr/lib/python3/dist-packages/hyperiumos_migrate/initramfs/hook-hyperiumos-migrate"
chmod 0755 "${STAGE}/usr/lib/python3/dist-packages/hyperiumos_migrate/initramfs/local-bottom-hyperiumos-migrate"

install -m 0755 "${SCRIPT_DIR}/hyperiumos-migrate" "${STAGE}/usr/bin/hyperiumos-migrate"
install -m 0644 "${SCRIPT_DIR}/hyperiumos-migrate.desktop" "${STAGE}/usr/share/applications/hyperiumos-migrate.desktop"
install -m 0644 "${SCRIPT_DIR}/org.hyperiumos.migrate.policy" "${STAGE}/usr/share/polkit-1/actions/org.hyperiumos.migrate.policy"

cat > "${STAGE}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: admin
Priority: optional
Architecture: ${ARCH}
Depends: python3 (>= 3.10), python3-gi, gir1.2-gtk-4.0, pkexec | policykit-1
Recommends: squashfs-tools, initramfs-tools, grub2-common
Maintainer: HyperiumOS <noreply@hyperiumos.org>
Description: In-place Ubuntu to HyperiumOS migration wizard
 Replaces the Ubuntu Linux OS with HyperiumOS while preserving /home
 personal data, user accounts, network profiles, and non-Linux partitions.
EOF

find "${STAGE}" -type d -exec chmod 0755 {} +
dpkg-deb --root-owner-group -Zxz --build "${STAGE}" "${SCRIPT_DIR}/dist/${PKG_NAME}_${VERSION}_${ARCH}.deb"
echo "Built: ${SCRIPT_DIR}/dist/${PKG_NAME}_${VERSION}_${ARCH}.deb"
