"""CLI and unified entrypoint for the Ubuntu -> HyperiumOS Migration Application."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .preflight import PreflightReport, run_preflight
from .source import download_latest_iso
from .stager import cancel_staged_migration, stage_migration


def _print_report(report: PreflightReport) -> None:
    free_gib = report.root_free_bytes / (1024**3)
    print("=== HyperiumOS Migration Preflight ===")
    print(f"Host OS:        {report.os_pretty_name} ({report.arch})")
    print(f"Boot Mode:      {report.boot_mode.upper()}")
    print(f"Linux Root (/): {report.root_device} [{report.root_fstype}] ({free_gib:.1f} GiB free)")
    print(f"/home Mode:     {report.home_mode}")
    print("Preserved Users:")
    for u in report.users:
        print(f"  - {u.username} (UID {u.uid}, groups: {','.join(u.groups)})")
    print("Partitions:")
    for p in report.partitions:
        gib = p.size_bytes / (1024**3)
        tag = "REPLACE_LINUX" if p.role == "linux_root" else "PROTECTED"
        print(f"  [{tag}] {p.path} ({p.fstype}, {gib:.1f} GiB) -> {p.reason}")
    if report.warnings:
        print("Warnings:")
        for w in report.warnings:
            print(f"  ! {w}")
    if report.blockers:
        print("Blockers:")
        for b in report.blockers:
            print(f"  X {b}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hyperiumos-migrate",
        description="Migrate Ubuntu in-place to HyperiumOS without deleting /home or non-Linux partitions.",
    )
    parser.add_argument("--gui", action="store_true", help="Launch monochrome GTK4 migration wizard")
    parser.add_argument("--inspect", action="store_true", help="Print system & partition safety report")
    parser.add_argument("--json", action="store_true", help="Output inspection report as JSON")
    parser.add_argument("--iso", type=Path, help="Path to HyperiumOS installer ISO")
    parser.add_argument("--squashfs", type=Path, help="Path to HyperiumOS filesystem.squashfs")
    parser.add_argument("--download", action="store_true", help="Download latest HyperiumOS ISO from GitHub")
    parser.add_argument("--no-backup", action="store_true", help="Do not keep /.ubuntu-backup of old Linux OS")
    parser.add_argument("--keep-backup", action="store_true", help="Keep /.ubuntu-backup of old Linux OS")
    parser.add_argument("--keep-ubuntu-desktop", action="store_true", help="Keep old Ubuntu GNOME/dconf/GTK settings instead of resetting to HyperiumOS defaults")
    parser.add_argument("--no-network", action="store_true", help="Do not copy NetworkManager profiles")
    parser.add_argument("--no-ssh-keys", action="store_true", help="Do not copy SSH host keys")
    parser.add_argument("--dry-run", action="store_true", help="Verify preflight and staging plan without disk changes")
    parser.add_argument("--cancel", action="store_true", help="Cancel and clean up a staged migration")
    parser.add_argument("--yes", "-y", action="store_true", help="Skip interactive confirmation prompt")
    parser.add_argument("--reboot", action="store_true", help="Automatically reboot after staging succeeds")

    args = parser.parse_args(argv)

    # Default to GUI when invoked with no CLI action flags and display is available
    has_cli_action = any([
        args.inspect, args.iso, args.squashfs, args.download, args.dry_run, args.cancel
    ])
    if args.gui or (not has_cli_action and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))):
        from .gui import run_gui
        return run_gui()

    if args.cancel:
        cancel_staged_migration(log_cb=print)
        print("Staged migration cancelled and cleaned up.")
        return 0

    keep_backup = args.keep_backup and not args.no_backup
    report = run_preflight(backup_enabled=keep_backup)

    if args.inspect:
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            _print_report(report)
        return 1 if report.blockers else 0

    _print_report(report)
    if report.blockers:
        return 1

    if not args.dry_run and not args.yes:
        reply = input("\nProceed with staging HyperiumOS (replaces Linux OS only, preserves /home)? [y/N]: ")
        if reply.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1

    iso_path = args.iso
    if args.download and not args.dry_run:
        iso_path = download_latest_iso(
            Path("/var/lib/hyperiumos-migrate/downloads"),
            progress_cb=lambda msg, frac: print(f"[{int(frac * 100):3d}%] {msg}"),
        )

    stage_migration(
        report,
        iso_path=iso_path,
        squashfs_path=args.squashfs,
        keep_backup=keep_backup,
        keep_network=not args.no_network,
        keep_ssh_keys=not args.no_ssh_keys,
        reset_gnome=not args.keep_ubuntu_desktop,
        dry_run=args.dry_run,
        log_cb=print,
        progress_cb=lambda msg, frac: print(f"[{int(frac * 100):3d}%] {msg}"),
    )

    if args.reboot and not args.dry_run:
        print("Rebooting into HyperiumOS migration...")
        subprocess.run(["systemctl", "reboot"], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
