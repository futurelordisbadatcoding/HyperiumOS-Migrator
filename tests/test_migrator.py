"""Automated unit and integration tests for hyperiumos_migrate."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hyperiumos_migrate.preflight import (
    PreflightReport,
    classify_partitions,
    discover_human_users,
    run_preflight,
)
from hyperiumos_migrate.preserve import (
    generate_target_fstab,
    merge_groups,
    merge_passwd_and_shadow,
    preserve_system_configs,
)
from hyperiumos_migrate.stager import stage_migration


class TestPreflight(unittest.TestCase):
    def test_classify_partitions_protects_windows_and_data(self) -> None:
        lsblk_mock = {
            "blockdevices": [
                {
                    "name": "nvme0n1",
                    "path": "/dev/nvme0n1",
                    "type": "disk",
                    "children": [
                        {
                            "name": "nvme0n1p1",
                            "path": "/dev/nvme0n1p1",
                            "type": "part",
                            "fstype": "vfat",
                            "size": 536870912,
                            "mountpoint": "/boot/efi",
                            "uuid": "EFI-1111",
                        },
                        {
                            "name": "nvme0n1p2",
                            "path": "/dev/nvme0n1p2",
                            "type": "part",
                            "fstype": "ntfs",
                            "size": 250000000000,
                            "mountpoint": None,
                            "uuid": "WIN-2222",
                            "label": "Windows",
                        },
                        {
                            "name": "nvme0n1p3",
                            "path": "/dev/nvme0n1p3",
                            "type": "part",
                            "fstype": "ext4",
                            "size": 100000000000,
                            "mountpoint": "/",
                            "uuid": "ROOT-3333",
                        },
                        {
                            "name": "nvme0n1p4",
                            "path": "/dev/nvme0n1p4",
                            "type": "part",
                            "fstype": "ext4",
                            "size": 200000000000,
                            "mountpoint": "/home",
                            "uuid": "HOME-4444",
                        },
                    ],
                }
            ]
        }

        parts = classify_partitions(
            lsblk_mock,
            root_source="/dev/nvme0n1p3",
            home_source="/dev/nvme0n1p4",
            efi_source="/dev/nvme0n1p1",
        )
        by_path = {p.path: p for p in parts}
        self.assertEqual(by_path["/dev/nvme0n1p1"].role, "efi_esp")
        self.assertEqual(by_path["/dev/nvme0n1p2"].role, "protected")
        self.assertEqual(by_path["/dev/nvme0n1p3"].role, "linux_root")
        self.assertEqual(by_path["/dev/nvme0n1p4"].role, "linux_home")

    def test_discover_human_users(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "passwd").write_text(
                "root:x:0:0:root:/root:/bin/bash\n"
                "daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n"
                "alice:x:1000:1000:Alice:/home/alice:/bin/bash\n"
                "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n",
                encoding="utf-8",
            )
            (t / "group").write_text(
                "sudo:x:27:alice\n"
                "alice:x:1000:\n",
                encoding="utf-8",
            )
            users = discover_human_users(t / "passwd", t / "group")
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0].username, "alice")
            self.assertEqual(users[0].groups, ["sudo"])


class TestPreservation(unittest.TestCase):
    def test_merge_users_groups_and_fstab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host_etc = Path(tmp) / "host_etc"
            target_etc = Path(tmp) / "target_etc"
            host_etc.mkdir()
            target_etc.mkdir()

            (host_etc / "passwd").write_text(
                "root:x:0:0:root:/root:/bin/bash\n"
                "slightdefect:x:1000:1000:User:/home/slightdefect:/bin/bash\n",
                encoding="utf-8",
            )
            (host_etc / "shadow").write_text(
                "root:!:19000:0:99999:7:::\n"
                "slightdefect:$y$j9T$hash:19000:0:99999:7:::\n",
                encoding="utf-8",
            )
            (host_etc / "group").write_text(
                "sudo:x:27:slightdefect\n"
                "slightdefect:x:1000:\n",
                encoding="utf-8",
            )
            (host_etc / "gshadow").write_text(
                "sudo:*::slightdefect\n"
                "slightdefect:!::\n",
                encoding="utf-8",
            )
            (host_etc / "hostname").write_text("my-laptop\n", encoding="utf-8")
            (host_etc / "fstab").write_text(
                "UUID=ROOT-UUID / ext4 defaults 0 1\n"
                "/var/lib/snapd/snaps/core.snap /snap/core/1 squashfs ro 0 0\n"
                "UUID=DATA-UUID /mnt/data ntfs3 defaults 0 0\n",
                encoding="utf-8",
            )
            nm_dir = host_etc / "NetworkManager" / "system-connections"
            nm_dir.mkdir(parents=True)
            (nm_dir / "HomeWifi.nmconnection").write_text("[connection]\nid=HomeWifi\n", encoding="utf-8")

            (target_etc / "passwd").write_text("root:x:0:0:root:/root:/bin/bash\n", encoding="utf-8")
            (target_etc / "shadow").write_text("root:!:20000:0:99999:7:::\n", encoding="utf-8")
            (target_etc / "group").write_text("sudo:x:27:\n", encoding="utf-8")
            (target_etc / "gshadow").write_text("sudo:*::\n", encoding="utf-8")

            report = PreflightReport(
                os_id="ubuntu",
                os_name="Ubuntu",
                os_pretty_name="Ubuntu 24.04 LTS",
                os_version="24.04",
                arch="x86_64",
                is_ubuntu_compatible=True,
                boot_mode="uefi",
                root_device="/dev/nvme0n1p3",
                root_uuid="ROOT-UUID",
                root_fstype="ext4",
                root_subvol=None,
                root_disk="/dev/nvme0n1",
                home_mode="same_partition_dir",
                home_device=None,
                home_uuid=None,
                home_fstype=None,
                home_subvol=None,
                efi_device="/dev/nvme0n1p1",
                efi_uuid="EFI-UUID",
                root_free_bytes=50 * 1024**3,
                partitions=[],
                users=[],
                missing_commands=[],
                warnings=[],
                blockers=[],
            )

            preserved = preserve_system_configs(host_etc, target_etc, report)
            self.assertEqual(preserved, ["slightdefect"])
            self.assertIn("slightdefect:x:1000:1000:", (target_etc / "passwd").read_text())
            self.assertIn("slightdefect:$y$j9T$hash:", (target_etc / "shadow").read_text())
            self.assertIn("sudo:x:27:slightdefect", (target_etc / "group").read_text())
            self.assertEqual((target_etc / "hostname").read_text(), "my-laptop\n")

            fstab_txt = (target_etc / "fstab").read_text()
            self.assertIn("UUID=ROOT-UUID", fstab_txt)
            self.assertIn("UUID=EFI-UUID", fstab_txt)
            self.assertIn("UUID=DATA-UUID", fstab_txt)
            self.assertNotIn("snapd", fstab_txt)
            self.assertTrue((target_etc / "NetworkManager" / "system-connections" / "HomeWifi.nmconnection").is_file())

    def test_host_preflight_and_dry_run(self) -> None:
        report = run_preflight(backup_enabled=False)
        self.assertTrue(report.is_ubuntu_compatible)
        self.assertEqual(report.arch, "x86_64")
        if not report.blockers:
            out = stage_migration(report, squashfs_path=Path("/dev/null"), dry_run=True)
            self.assertEqual(out.name, "newroot")


if __name__ == "__main__":
    unittest.main()
