"""Preserves human user accounts, personal configs, NetworkManager profiles, and /etc/fstab."""

from __future__ import annotations

import shutil
from pathlib import Path

from .preflight import PreflightReport


def _is_human_uid(uid_str: str) -> bool:
    try:
        uid = int(uid_str)
    except ValueError:
        return False
    return 1000 <= uid < 65534


def merge_passwd_and_shadow(
    host_etc: Path,
    target_etc: Path,
) -> list[str]:
    """
    Merge human user accounts (UID 1000..65533) from Ubuntu's /etc/passwd and /etc/shadow
    into HyperiumOS's target /etc/passwd and /etc/shadow without clobbering system accounts.
    Returns the list of preserved usernames.
    """
    host_passwd = (host_etc / "passwd").read_text(encoding="utf-8", errors="replace").splitlines()
    target_passwd = (target_etc / "passwd").read_text(encoding="utf-8", errors="replace").splitlines()

    existing_users = {line.split(":", 1)[0] for line in target_passwd if ":" in line}
    preserved_users: list[str] = []

    for line in host_passwd:
        parts = line.split(":")
        if len(parts) < 7:
            continue
        username, _, uid_s = parts[0], parts[1], parts[2]
        if not _is_human_uid(uid_s) or username in ("nobody", "nogroup"):
            continue
        preserved_users.append(username)
        if username not in existing_users:
            target_passwd.append(line)
            existing_users.add(username)

    (target_etc / "passwd").write_text("\n".join(target_passwd) + "\n", encoding="utf-8")

    # Merge /etc/shadow entries for preserved human users
    host_shadow_path = host_etc / "shadow"
    target_shadow_path = target_etc / "shadow"
    if host_shadow_path.is_file() and target_shadow_path.is_file():
        host_shadow = {
            line.split(":", 1)[0]: line
            for line in host_shadow_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ":" in line
        }
        target_shadow_lines = target_shadow_path.read_text(encoding="utf-8", errors="replace").splitlines()
        target_shadow_users = {line.split(":", 1)[0] for line in target_shadow_lines if ":" in line}

        for username in preserved_users:
            if username in host_shadow and username not in target_shadow_users:
                target_shadow_lines.append(host_shadow[username])
                target_shadow_users.add(username)

        target_shadow_path.write_text("\n".join(target_shadow_lines) + "\n", encoding="utf-8")
        target_shadow_path.chmod(0o640)

    return preserved_users


def merge_groups(
    host_etc: Path,
    target_etc: Path,
    preserved_users: list[str],
) -> None:
    """
    Merge primary user groups (GID 1000..65533) and append preserved users to their
    existing supplementary groups (e.g. sudo, adm, video, audio, render, plugdev, netdev).
    """
    preserved_set = set(preserved_users)
    host_group_lines = (host_etc / "group").read_text(encoding="utf-8", errors="replace").splitlines()
    target_group_lines = (target_etc / "group").read_text(encoding="utf-8", errors="replace").splitlines()

    host_members_by_group: dict[str, set[str]] = {}
    host_human_groups: list[str] = []
    for line in host_group_lines:
        parts = line.split(":")
        if len(parts) < 4:
            continue
        grp_name, _, gid_s, members_s = parts[:4]
        members = {m.strip() for m in members_s.split(",") if m.strip()} & preserved_set
        if members:
            host_members_by_group[grp_name] = members
        if _is_human_uid(gid_s) and grp_name not in ("nogroup",):
            host_human_groups.append(line)

    existing_group_names: set[str] = set()
    updated_lines: list[str] = []
    for line in target_group_lines:
        parts = line.split(":")
        if len(parts) < 4:
            updated_lines.append(line)
            continue
        grp_name = parts[0]
        existing_group_names.add(grp_name)
        extra_members = host_members_by_group.get(grp_name, set())
        if extra_members:
            cur_members = [m.strip() for m in parts[3].split(",") if m.strip()]
            merged = sorted(set(cur_members) | extra_members)
            parts[3] = ",".join(merged)
            updated_lines.append(":".join(parts))
        else:
            updated_lines.append(line)

    for line in host_human_groups:
        grp_name = line.split(":", 1)[0]
        if grp_name not in existing_group_names:
            updated_lines.append(line)
            existing_group_names.add(grp_name)

    (target_etc / "group").write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    # Merge /etc/gshadow for human groups if present
    host_gshadow = host_etc / "gshadow"
    target_gshadow = target_etc / "gshadow"
    if host_gshadow.is_file() and target_gshadow.is_file():
        host_gs = {
            line.split(":", 1)[0]: line
            for line in host_gshadow.read_text(encoding="utf-8", errors="replace").splitlines()
            if ":" in line
        }
        target_gs_lines = target_gshadow.read_text(encoding="utf-8", errors="replace").splitlines()
        existing_gs = {line.split(":", 1)[0] for line in target_gs_lines if ":" in line}
        for line in host_human_groups:
            grp_name = line.split(":", 1)[0]
            if grp_name in host_gs and grp_name not in existing_gs:
                target_gs_lines.append(host_gs[grp_name])
                existing_gs.add(grp_name)
        target_gshadow.write_text("\n".join(target_gs_lines) + "\n", encoding="utf-8")
        target_gshadow.chmod(0o640)


def generate_target_fstab(host_etc: Path, target_etc: Path, report: PreflightReport) -> None:
    """
    Generate /etc/fstab for HyperiumOS preserving:
    - Root partition UUID (and Btrfs subvolume if Ubuntu used @)
    - Separate /home partition or Btrfs @home subvolume
    - EFI System Partition (/boot/efi)
    - Swap and any non-Linux/data mounts from Ubuntu's /etc/fstab (excluding snapd mounts)
    """
    lines = [
        "# /etc/fstab: static file system information (migrated from Ubuntu to HyperiumOS).",
        "# <file system> <mount point> <type> <options> <dump> <pass>",
    ]

    root_opts = "defaults,noatime"
    if report.root_fstype == "btrfs" and report.root_subvol:
        root_opts = f"defaults,noatime,subvol=/{report.root_subvol}"
    lines.append(f"UUID={report.root_uuid}  /  {report.root_fstype}  {root_opts}  0  1")

    if report.home_mode == "separate_partition" and report.home_uuid and report.home_fstype:
        lines.append(f"UUID={report.home_uuid}  /home  {report.home_fstype}  defaults,noatime  0  2")
    elif report.home_mode == "btrfs_subvolume" and report.home_uuid and report.home_subvol:
        lines.append(
            f"UUID={report.home_uuid}  /home  btrfs  defaults,noatime,subvol=/{report.home_subvol}  0  2"
        )

    if report.boot_mode == "uefi" and report.efi_uuid:
        lines.append(f"UUID={report.efi_uuid}  /boot/efi  vfat  umask=0077  0  1")

    # Preserve swap and extra non-system mounts (e.g. secondary data drives)
    host_fstab = host_etc / "fstab"
    if host_fstab.is_file():
        for raw_line in host_fstab.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            cols = line.split()
            if len(cols) < 4:
                continue
            mnt = cols[1]
            if mnt in ("/", "/home", "/boot/efi"):
                continue
            if mnt.startswith("/snap") or mnt.startswith("/var/snap") or "snapd" in line:
                continue
            lines.append(raw_line)

    (target_etc / "fstab").write_text("\n".join(lines) + "\n", encoding="utf-8")


def preserve_system_configs(
    host_etc: Path,
    target_etc: Path,
    report: PreflightReport,
    keep_network: bool = True,
    keep_ssh_keys: bool = True,
) -> list[str]:
    """Apply all preserved user accounts and system configs into target_etc."""
    preserved_users = merge_passwd_and_shadow(host_etc, target_etc)
    merge_groups(host_etc, target_etc, preserved_users)
    generate_target_fstab(host_etc, target_etc, report)

    for fname in ("hostname", "timezone", "subuid", "subgid"):
        src = host_etc / fname
        if src.is_file():
            shutil.copy2(src, target_etc / fname)

    localtime = host_etc / "localtime"
    if localtime.exists() or localtime.is_symlink():
        dst_lt = target_etc / "localtime"
        if dst_lt.exists() or dst_lt.is_symlink():
            dst_lt.unlink()
        if localtime.is_symlink():
            dst_lt.symlink_to(localtime.readlink())
        else:
            shutil.copy2(localtime, dst_lt)

    if keep_network:
        nm_src = host_etc / "NetworkManager" / "system-connections"
        nm_dst = target_etc / "NetworkManager" / "system-connections"
        if nm_src.is_dir():
            nm_dst.mkdir(parents=True, exist_ok=True)
            for item in nm_src.iterdir():
                if item.is_file():
                    dst_file = nm_dst / item.name
                    shutil.copy2(item, dst_file)
                    dst_file.chmod(0o600)

    if keep_ssh_keys:
        ssh_src = host_etc / "ssh"
        ssh_dst = target_etc / "ssh"
        if ssh_src.is_dir() and ssh_dst.is_dir():
            for key_file in ssh_src.glob("ssh_host_*"):
                if key_file.is_file():
                    dst_key = ssh_dst / key_file.name
                    shutil.copy2(key_file, dst_key)

    return preserved_users
