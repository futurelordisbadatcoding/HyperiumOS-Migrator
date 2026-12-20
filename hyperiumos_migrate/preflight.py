"""System inspection and safety preflight checks for Ubuntu -> HyperiumOS migration."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


PROTECTED_NON_LINUX_FS = frozenset({
    "ntfs",
    "ntfs3",
    "exfat",
    "vfat",
    "fat32",
    "fat16",
    "apfs",
    "hfs",
    "hfsplus",
    "bitlocker",
})

REQUIRED_COMMANDS = (
    "unsquashfs",
    "update-initramfs",
    "grub-install",
    "update-grub",
    "grub-reboot",
)

MIN_FREE_BYTES_NO_BACKUP = 10 * 1024 * 1024 * 1024  # 10 GiB
MIN_FREE_BYTES_WITH_BACKUP = 16 * 1024 * 1024 * 1024  # 16 GiB


@dataclass
class PartitionInfo:
    """Represents a block device or partition and its migration role."""

    name: str
    path: str
    fstype: str
    size_bytes: int
    mountpoint: str | None
    uuid: str | None
    label: str | None
    role: str  # linux_root | linux_home | efi_esp | linux_swap | protected
    reason: str
    parent_disk: str | None = None


@dataclass
class UserAccount:
    """Human user account discovered on the Ubuntu host."""

    username: str
    uid: int
    gid: int
    gecos: str
    home: str
    shell: str
    groups: list[str] = field(default_factory=list)


@dataclass
class PreflightReport:
    """Complete preflight inspection result."""

    os_id: str
    os_name: str
    os_pretty_name: str
    os_version: str
    arch: str
    is_ubuntu_compatible: bool
    boot_mode: str  # "uefi" | "bios"
    root_device: str
    root_uuid: str
    root_fstype: str
    root_subvol: str | None
    root_disk: str | None
    home_mode: str  # "separate_partition" | "btrfs_subvolume" | "same_partition_dir"
    home_device: str | None
    home_uuid: str | None
    home_fstype: str | None
    home_subvol: str | None
    efi_device: str | None
    efi_uuid: str | None
    root_free_bytes: int
    partitions: list[PartitionInfo]
    users: list[UserAccount]
    missing_commands: list[str]
    warnings: list[str]
    blockers: list[str]

    @property
    def can_stage_without_backup(self) -> bool:
        return len(self.blockers) == 0 and self.root_free_bytes >= MIN_FREE_BYTES_NO_BACKUP

    @property
    def can_stage_with_backup(self) -> bool:
        return len(self.blockers) == 0 and self.root_free_bytes >= MIN_FREE_BYTES_WITH_BACKUP

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_os_release(path: Path = Path("/etc/os-release")) -> dict[str, str]:
    """Parse /etc/os-release key-value pairs."""
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        data[key.strip()] = val.strip().strip('"').strip("'")
    return data


def _run_json(cmd: list[str]) -> dict[str, Any]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}


def _extract_btrfs_subvol(options: str | None) -> str | None:
    if not options:
        return None
    for opt in options.split(","):
        if opt.startswith("subvol="):
            subvol = opt.split("=", 1)[1].strip()
            return subvol.lstrip("/") or None
    return None


def _strip_btrfs_source_suffix(source: str | None) -> str:
    if not source:
        return ""
    return source.split("[", 1)[0]


def discover_human_users(
    passwd_path: Path = Path("/etc/passwd"),
    group_path: Path = Path("/etc/group"),
) -> list[UserAccount]:
    """Discover non-system human user accounts (UID 1000..65533)."""
    user_groups: dict[str, list[str]] = {}
    if group_path.is_file():
        for line in group_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            grp_name, _, _, members = parts[:4]
            for member in members.split(","):
                member = member.strip()
                if member:
                    user_groups.setdefault(member, []).append(grp_name)

    users: list[UserAccount] = []
    if not passwd_path.is_file():
        return users

    for line in passwd_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(":")
        if len(parts) < 7:
            continue
        username, _, uid_s, gid_s, gecos, home, shell = parts[:7]
        try:
            uid = int(uid_s)
            gid = int(gid_s)
        except ValueError:
            continue
        if not (1000 <= uid < 65534):
            continue
        if username in ("nobody", "nogroup"):
            continue
        users.append(
            UserAccount(
                username=username,
                uid=uid,
                gid=gid,
                gecos=gecos,
                home=home,
                shell=shell,
                groups=sorted(user_groups.get(username, [])),
            )
        )
    return users


def _flatten_lsblk(nodes: list[dict[str, Any]], parent_disk: str | None = None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for node in nodes:
        node_type = node.get("type", "")
        cur_disk = node.get("path") if node_type == "disk" else parent_disk
        if node_type in ("part", "lvm", "crypt", "md"):
            item = dict(node)
            item["_parent_disk"] = cur_disk
            result.append(item)
        children = node.get("children") or []
        if children:
            result.extend(_flatten_lsblk(children, cur_disk))
    return result


def classify_partitions(
    lsblk_data: dict[str, Any],
    root_source: str,
    home_source: str,
    efi_source: str | None,
) -> list[PartitionInfo]:
    """Classify every block partition so non-Linux partitions are explicitly protected."""
    partitions: list[PartitionInfo] = []
    flat = _flatten_lsblk(lsblk_data.get("blockdevices", []))

    for dev in flat:
        path = dev.get("path") or f"/dev/{dev.get('name', '')}"
        fstype = (dev.get("fstype") or "").lower()
        mountpoint = dev.get("mountpoint")
        size_bytes = int(dev.get("size") or 0)
        uuid = dev.get("uuid")
        label = dev.get("label")
        parent_disk = dev.get("_parent_disk")

        if path == root_source:
            role = "linux_root"
            reason = "Target Linux root (/) — only Linux OS directories will be replaced"
        elif home_source and path == home_source and home_source != root_source:
            role = "linux_home"
            reason = "Separate /home partition — untouched & preserved"
        elif efi_source and path == efi_source:
            role = "efi_esp"
            reason = "EFI System Partition — adds EFI/HyperiumOS without removing other OS bootloaders"
        elif fstype == "swap":
            role = "linux_swap"
            reason = "Linux swap — preserved"
        elif fstype in PROTECTED_NON_LINUX_FS:
            role = "protected"
            reason = f"Protected non-Linux filesystem ({fstype.upper()}) — untouched"
        else:
            role = "protected"
            reason = "Protected partition (not Linux root) — untouched"

        partitions.append(
            PartitionInfo(
                name=dev.get("name", ""),
                path=path,
                fstype=fstype or "unknown",
                size_bytes=size_bytes,
                mountpoint=mountpoint,
                uuid=uuid,
                label=label,
                role=role,
                reason=reason,
                parent_disk=parent_disk,
            )
        )
    return partitions


def run_preflight(backup_enabled: bool = True) -> PreflightReport:
    """Inspect the running Ubuntu system and return a complete safety report."""
    os_rel = parse_os_release()
    os_id = os_rel.get("ID", "unknown").lower()
    os_like_tokens = set(os_rel.get("ID_LIKE", "").lower().split())
    is_ubuntu_compatible = os_id in ("ubuntu", "debian", "hyperiumos") or bool(
        os_like_tokens & {"ubuntu", "debian"}
    )

    arch = platform.machine()
    boot_mode = "uefi" if Path("/sys/firmware/efi").exists() else "bios"

    findmnt_root = _run_json(["findmnt", "-J", "-n", "/"])
    root_fs = (findmnt_root.get("filesystems") or [{}])[0]
    root_source = _strip_btrfs_source_suffix(root_fs.get("source"))
    root_fstype = (root_fs.get("fstype") or "").lower()
    root_subvol = _extract_btrfs_subvol(root_fs.get("options"))

    findmnt_home = _run_json(["findmnt", "-J", "-n", "/home"])
    home_fs = (findmnt_home.get("filesystems") or [{}])[0]
    home_source = _strip_btrfs_source_suffix(home_fs.get("source"))
    home_fstype = (home_fs.get("fstype") or "").lower() or None
    home_subvol = _extract_btrfs_subvol(home_fs.get("options"))

    findmnt_efi = _run_json(["findmnt", "-J", "-n", "/boot/efi"])
    efi_fs = (findmnt_efi.get("filesystems") or [{}])[0]
    efi_source = _strip_btrfs_source_suffix(efi_fs.get("source")) or None

    lsblk_data = _run_json([
        "lsblk", "-J", "-b", "-o",
        "NAME,PATH,UUID,PARTUUID,FSTYPE,SIZE,MOUNTPOINT,LABEL,TYPE",
    ])
    partitions = classify_partitions(lsblk_data, root_source, home_source, efi_source)

    root_part = next((p for p in partitions if p.role == "linux_root"), None)
    home_part = next((p for p in partitions if p.role == "linux_home"), None)
    efi_part = next((p for p in partitions if p.role == "efi_esp"), None)

    if home_part:
        home_mode = "separate_partition"
    elif root_fstype == "btrfs" and home_subvol and home_subvol != root_subvol:
        home_mode = "btrfs_subvolume"
    else:
        home_mode = "same_partition_dir"

    statvfs = os.statvfs("/")
    root_free_bytes = statvfs.f_bavail * statvfs.f_frsize

    users = discover_human_users()
    missing_commands = [cmd for cmd in REQUIRED_COMMANDS if shutil.which(cmd) is None]

    warnings: list[str] = []
    blockers: list[str] = []

    if arch != "x86_64":
        blockers.append(f"Unsupported CPU architecture '{arch}'; HyperiumOS requires x86_64 (amd64).")
    if not is_ubuntu_compatible:
        blockers.append(
            f"Unsupported host OS '{os_rel.get('PRETTY_NAME', os_id)}'. "
            "This migrator is designed for Ubuntu / Debian-family Linux systems."
        )
    if not root_source or not (root_part and root_part.uuid):
        blockers.append("Could not determine root (/) partition UUID.")
    if boot_mode == "uefi" and not efi_source:
        blockers.append("System booted in UEFI mode, but /boot/efi is not mounted.")
    if root_fstype in ("overlay", "squashfs", "tmpfs"):
        blockers.append(f"Cannot migrate from live/ephemeral root filesystem ({root_fstype}).")
    if not users:
        warnings.append("No human user accounts (UID >= 1000) detected; only root/system accounts found.")

    required_bytes = MIN_FREE_BYTES_WITH_BACKUP if backup_enabled else MIN_FREE_BYTES_NO_BACKUP
    if root_free_bytes < required_bytes:
        free_gib = root_free_bytes / (1024**3)
        req_gib = required_bytes / (1024**3)
        msg = f"Insufficient free space on /: {free_gib:.1f} GiB available, {req_gib:.1f} GiB required."
        if backup_enabled and root_free_bytes >= MIN_FREE_BYTES_NO_BACKUP:
            warnings.append(msg + " Disable old-OS backup to proceed with less space.")
        else:
            blockers.append(msg)

    if missing_commands:
        warnings.append(
            "Missing host tools (install via apt): " + ", ".join(missing_commands)
        )

    return PreflightReport(
        os_id=os_id,
        os_name=os_rel.get("NAME", "Ubuntu"),
        os_pretty_name=os_rel.get("PRETTY_NAME", "Ubuntu"),
        os_version=os_rel.get("VERSION_ID", ""),
        arch=arch,
        is_ubuntu_compatible=is_ubuntu_compatible,
        boot_mode=boot_mode,
        root_device=root_source,
        root_uuid=root_part.uuid if root_part and root_part.uuid else "",
        root_fstype=root_fstype,
        root_subvol=root_subvol,
        root_disk=root_part.parent_disk if root_part else None,
        home_mode=home_mode,
        home_device=home_part.path if home_part else (root_source if home_mode == "btrfs_subvolume" else None),
        home_uuid=home_part.uuid if home_part else (root_part.uuid if home_mode == "btrfs_subvolume" and root_part else None),
        home_fstype=home_part.fstype if home_part else home_fstype,
        home_subvol=home_subvol,
        efi_device=efi_part.path if efi_part else None,
        efi_uuid=efi_part.uuid if efi_part else None,
        root_free_bytes=root_free_bytes,
        partitions=partitions,
        users=users,
        missing_commands=missing_commands,
        warnings=warnings,
        blockers=blockers,
    )
