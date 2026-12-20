# HyperiumOS Ubuntu Migrator

In-place migration application that replaces **Ubuntu** (Linux OS only) with **HyperiumOS** while preserving:
- All personal data in `/home` (whether on a separate partition, Btrfs `@home` subvolume, or the same `/` partition)
- Human user accounts (`UID >= 1000`), passwords, groups (`sudo`, `adm`, etc.)
- NetworkManager Wi-Fi / VPN connections and SSH host keys
- All non-Linux partitions (Windows NTFS, exFAT, data drives, other OSes) and existing EFI boot entries

## How It Works

1. **Preflight & Partition Lockout**: Inspects disks and mounts. Identifies the Linux root (`/`) and `/boot/efi` (if UEFI), detects `/home` layout, and locks out all non-Linux partitions so they are never formatted or modified.
2. **Staging (Non-Destructive)**: Extracts HyperiumOS `filesystem.squashfs` (from a local ISO, local squashfs, or GitHub release) into `/var/lib/hyperiumos-migrate/newroot`, merges preserved user accounts, NetworkManager profiles, and `/etc/fstab`.
3. **One-Shot Initramfs Swap**: Installs a conditional `initramfs-tools` `local-bottom` hook + dedicated GRUB entry (`HyperiumOS In-Place Migration`) using `grub-reboot`. On reboot, before systemd starts, the initramfs atomically moves `/home` (if on `/`), archives or removes the old Ubuntu OS directories, promotes `newroot` to `/`, reinstalls GRUB (`EFI/HyperiumOS` + `os-prober`), and reboots into HyperiumOS.

## Usage

### GUI Wizard
```bash
hyperiumos-migrate
```

### CLI
```bash
# Inspect system & partition safety
hyperiumos-migrate --inspect

# Dry-run migration check with a local ISO
sudo hyperiumos-migrate --iso ~/Downloads/HyperiumOS-1.0.6-installer-amd64.iso --dry-run

# Stage migration and reboot into HyperiumOS
sudo hyperiumos-migrate --iso ~/Downloads/HyperiumOS-1.0.6-installer-amd64.iso --reboot
```

## Build `.deb` Package for Ubuntu
```bash
./build-deb.sh
sudo apt install ./dist/hyperiumos-migrator_1.0.0_amd64.deb
```
