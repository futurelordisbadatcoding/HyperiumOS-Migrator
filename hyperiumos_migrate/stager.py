"""Staging engine: unpacks HyperiumOS squashfs, applies preserved state, and arms one-shot initramfs."""

from __future__ import annotations

import importlib.resources
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .preflight import PreflightReport
from .preserve import preserve_system_configs
from .source import extract_squashfs_from_iso


STATE_DIR = Path("/var/lib/hyperiumos-migrate")
NEWROOT_DIR = STATE_DIR / "newroot"
MANIFEST_PATH = STATE_DIR / "manifest.env"
READY_PATH = STATE_DIR / "READY"

INITRAMFS_HOOK_DST = Path("/etc/initramfs-tools/hooks/hyperiumos-migrate")
INITRAMFS_SCRIPT_DST = Path("/etc/initramfs-tools/scripts/local-bottom/hyperiumos-migrate")
GRUB_ENTRY_DST = Path("/etc/grub.d/42_hyperiumos_migrate")
GRUB_MENU_TITLE = "HyperiumOS In-Place Migration"


class StagingError(RuntimeError):
    """Raised when staging or bootloader preparation fails."""


def _run(cmd: list[str], log_cb: Callable[[str], None] | None = None) -> None:
    if log_cb:
        log_cb(f"$ {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise StagingError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{err}")


def _prepare_target_hyperiumos_rootfs(
    newroot: Path,
    log_cb: Callable[[str], None] | None = None,
) -> None:
    """Apply HyperiumOS installed-system cleanup inside the staged rootfs."""
    # Remove live user & installer artifacts (mirrors installer/prepare-installed-system.sh)
    for rel in (
        "var/lib/AccountsService/users/live",
        "var/lib/AccountsService/icons/live",
        "etc/polkit-1/rules.d/49-hyperiumos-installer.rules",
        "etc/polkit-1/rules.d/49-hyperiumos-live-network.rules",
        "etc/sudoers.d/live",
        "etc/sudoers.d/live-user",
        "usr/share/applications/hyperiumos-install.desktop",
        "usr/local/bin/hyperiumos-install",
        "usr/local/libexec/hyperiumos-calamares-launch",
        "usr/share/polkit-1/actions/org.hyperiumos.calamares.policy",
        "etc/xdg/autostart/hyperiumos-install.desktop",
        "etc/skel/.config/autostart/localsearch-3.desktop",
    ):
        p = newroot / rel
        if p.exists() or p.is_symlink():
            p.unlink()

    # Remove live user from passwd/shadow/group/gshadow if present
    for db in ("passwd", "shadow", "group", "gshadow"):
        db_path = newroot / "etc" / db
        if db_path.is_file():
            lines = [
                ln for ln in db_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if not ln.startswith("live:")
            ]
            db_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Restore password login in GDM3
    gdm_conf = newroot / "etc" / "gdm3" / "daemon.conf"
    if gdm_conf.is_file():
        lines = [
            ln for ln in gdm_conf.read_text(encoding="utf-8", errors="replace").splitlines()
            if not ln.lstrip().startswith(("AutomaticLogin", "TimedLogin"))
        ]
        gdm_conf.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Configure installed GRUB defaults & keep os-prober enabled for dual-boot Windows/other OSes
    grub_d = newroot / "etc" / "default" / "grub.d"
    grub_d.mkdir(parents=True, exist_ok=True)
    (grub_d / "50-hyperiumos-installed.cfg").write_text(
        'GRUB_DEFAULT=0\nGRUB_TIMEOUT=5\nGRUB_TIMEOUT_STYLE=menu\nGRUB_CMDLINE_LINUX=""\nunset GRUB_FONT\n',
        encoding="utf-8",
    )
    (grub_d / "60-hyperiumos-os-prober.cfg").write_text(
        "GRUB_DISABLE_OS_PROBER=false\n",
        encoding="utf-8",
    )

    # Purge live-boot / calamares inside chroot if dpkg exists and mounts are available
    if os.geteuid() == 0 and (newroot / "usr" / "bin" / "dpkg").is_file():
        if log_cb:
            log_cb("Cleaning live-boot packages inside staged HyperiumOS rootfs...")
        bound: list[Path] = []
        try:
            for mnt, fs in (("dev", "bind"), ("proc", "proc"), ("sys", "sysfs")):
                target = newroot / mnt
                target.mkdir(parents=True, exist_ok=True)
                cmd = (
                    ["mount", "--bind", f"/{mnt}", str(target)]
                    if fs == "bind"
                    else ["mount", "-t", fs, fs, str(target)]
                )
                subprocess.run(cmd, check=True, capture_output=True)
                bound.append(target)

            env_cmd = [
                "chroot", str(newroot), "env", "DEBIAN_FRONTEND=noninteractive",
                "dpkg", "--purge", "calamares", "live-tools", "live-config",
                "live-config-systemd", "live-boot", "live-boot-initramfs-tools",
            ]
            subprocess.run(env_cmd, capture_output=True, check=False)
        finally:
            for target in reversed(bound):
                subprocess.run(["umount", str(target)], capture_output=True, check=False)


def _install_grub_migration_entry(report: PreflightReport) -> None:
    """Create a dedicated one-shot GRUB menu entry for the HyperiumOS migration."""
    uname_r = os.uname().release
    vmlinuz = f"/boot/vmlinuz-{uname_r}"
    initrd = f"/boot/initrd.img-{uname_r}"

    root_arg = f"root=UUID={report.root_uuid} rw"
    if report.root_fstype == "btrfs" and report.root_subvol:
        root_arg += f" rootflags=subvol=/{report.root_subvol}"

    script = f"""#!/bin/sh
cat <<'EOF'
menuentry "{GRUB_MENU_TITLE}" {{
    insmod gzio
    insmod part_gpt
    insmod part_msdos
    insmod ext2
    insmod btrfs
    search --no-floppy --fs-uuid --set=root {report.root_uuid}
    linux {vmlinuz} {root_arg} hyperiumos_migrate=1 quiet
    initrd {initrd}
}}
EOF
"""
    GRUB_ENTRY_DST.write_text(script, encoding="utf-8")
    GRUB_ENTRY_DST.chmod(0o755)


def stage_migration(
    report: PreflightReport,
    iso_path: Path | None = None,
    squashfs_path: Path | None = None,
    keep_backup: bool = False,
    keep_network: bool = True,
    keep_ssh_keys: bool = True,
    reset_gnome: bool = True,
    dry_run: bool = False,
    log_cb: Callable[[str], None] | None = None,
    progress_cb: Callable[[str, float], None] | None = None,
) -> Path:
    """
    Stage HyperiumOS rootfs and arm the one-shot initramfs migration.
    Returns the staged root directory path.
    """
    if report.blockers:
        raise StagingError("Preflight blockers present:\n- " + "\n- ".join(report.blockers))
    if os.geteuid() != 0 and not dry_run:
        raise StagingError("Staging requires root privileges (run with sudo or pkexec).")

    if not dry_run and report.missing_commands:
        if progress_cb:
            progress_cb("Installing required system tools (squashfs-tools / grub)...", 0.04)
        pkg_map = {
            "unsquashfs": "squashfs-tools",
            "update-initramfs": "initramfs-tools",
            "grub-install": "grub2-common",
            "update-grub": "grub2-common",
            "grub-reboot": "grub2-common",
        }
        pkgs = sorted({pkg_map[c] for c in report.missing_commands if c in pkg_map})
        if pkgs:
            _run(["apt-get", "update"], log_cb=log_cb)
            _run(["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", *pkgs], log_cb=log_cb)

    if iso_path is None and squashfs_path is None:
        raise StagingError("Either an ISO path or a filesystem.squashfs path is required.")

    if dry_run:
        if log_cb:
            log_cb("[DRY-RUN] Verified preflight, source, and preservation plan without modifying disk.")
        return NEWROOT_DIR

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if NEWROOT_DIR.exists():
        if progress_cb:
            progress_cb("Cleaning previous staging directory...", 0.05)
        shutil.rmtree(NEWROOT_DIR)
    READY_PATH.unlink(missing_ok=True)

    sqfs = squashfs_path
    if sqfs is None and iso_path is not None:
        if progress_cb:
            progress_cb("Extracting filesystem.squashfs from ISO...", 0.12)
        sqfs = extract_squashfs_from_iso(iso_path, STATE_DIR / "filesystem.squashfs")

    if sqfs is None or not sqfs.is_file():
        raise StagingError(f"SquashFS image not found: {sqfs}")

    if progress_cb:
        progress_cb("Unpacking HyperiumOS root filesystem (this may take a few minutes)...", 0.25)
    NEWROOT_DIR.mkdir(parents=True, exist_ok=True)
    _run(["unsquashfs", "-f", "-d", str(NEWROOT_DIR), str(sqfs)], log_cb=log_cb)

    if progress_cb:
        progress_cb("Configuring HyperiumOS target & removing live-boot artifacts...", 0.65)
    _prepare_target_hyperiumos_rootfs(NEWROOT_DIR, log_cb=log_cb)

    if progress_cb:
        progress_cb("Preserving Ubuntu user accounts, /etc/fstab, and network profiles...", 0.75)
    preserved = preserve_system_configs(
        Path("/etc"),
        NEWROOT_DIR / "etc",
        report,
        keep_network=keep_network,
        keep_ssh_keys=keep_ssh_keys,
    )
    if log_cb:
        log_cb(f"Preserved user accounts: {', '.join(preserved) or '(none)'}")

    # Write manifest for initramfs swap script
    manifest_text = (
        f'HOME_MODE="{report.home_mode}"\n'
        f'KEEP_BACKUP="{"1" if keep_backup else "0"}"\n'
        f'RESET_GNOME="{"1" if reset_gnome else "0"}"\n'
        f'BOOT_MODE="{report.boot_mode}"\n'
        f'EFI_UUID="{report.efi_uuid or ""}"\n'
        f'ROOT_DISK="{report.root_disk or ""}"\n'
    )
    MANIFEST_PATH.write_text(manifest_text, encoding="utf-8")

    if progress_cb:
        progress_cb("Installing one-shot initramfs swap hook...", 0.85)
    initramfs_pkg = importlib.resources.files("hyperiumos_migrate.initramfs")
    INITRAMFS_HOOK_DST.parent.mkdir(parents=True, exist_ok=True)
    INITRAMFS_SCRIPT_DST.parent.mkdir(parents=True, exist_ok=True)
    INITRAMFS_HOOK_DST.write_bytes(initramfs_pkg.joinpath("hook-hyperiumos-migrate").read_bytes())
    INITRAMFS_HOOK_DST.chmod(0o755)
    INITRAMFS_SCRIPT_DST.write_bytes(initramfs_pkg.joinpath("local-bottom-hyperiumos-migrate").read_bytes())
    INITRAMFS_SCRIPT_DST.chmod(0o755)

    uname_r = os.uname().release
    _run(["update-initramfs", "-u", "-k", uname_r], log_cb=log_cb)

    if progress_cb:
        progress_cb("Arming one-shot GRUB migration entry...", 0.95)
    _install_grub_migration_entry(report)
    _run(["update-grub"], log_cb=log_cb)
    _run(["grub-reboot", GRUB_MENU_TITLE], log_cb=log_cb)

    READY_PATH.write_text("READY\n", encoding="utf-8")
    if progress_cb:
        progress_cb("Staged & ready. Reboot to complete migration into HyperiumOS.", 1.0)
    return NEWROOT_DIR


def cancel_staged_migration(log_cb: Callable[[str], None] | None = None) -> None:
    """Safely disarm and clean up a staged migration before rebooting."""
    for p in (READY_PATH, MANIFEST_PATH, INITRAMFS_HOOK_DST, INITRAMFS_SCRIPT_DST, GRUB_ENTRY_DST):
        p.unlink(missing_ok=True)
    if NEWROOT_DIR.exists():
        shutil.rmtree(NEWROOT_DIR, ignore_errors=True)
    if os.geteuid() == 0:
        uname_r = os.uname().release
        _run(["update-initramfs", "-u", "-k", uname_r], log_cb=log_cb)
        _run(["update-grub"], log_cb=log_cb)
