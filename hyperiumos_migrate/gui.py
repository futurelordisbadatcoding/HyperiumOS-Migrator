"""Monochrome GTK4 wizard for Ubuntu -> HyperiumOS in-place migration."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .preflight import PreflightReport, run_preflight
from .source import SourceError, download_latest_iso
from .stager import READY_PATH, StagingError, cancel_staged_migration, stage_migration


MONOCHROME_CSS = """
window, .background {
    background-color: #080808;
    color: #ffffff;
    font-family: "Inter", "Ubuntu", sans-serif;
}
.card {
    background-color: #111111;
    border: 1px solid #262626;
    border-radius: 10px;
    padding: 16px;
}
.title-lg {
    font-size: 20px;
    font-weight: 700;
    color: #ffffff;
}
.subtitle {
    font-size: 13px;
    color: #a0a0a0;
}
.section-hdr {
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: #888888;
}
.mono {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 12px;
}
.badge-protected {
    background-color: #1a1a1a;
    border: 1px solid #3a3a3a;
    border-radius: 6px;
    padding: 2px 8px;
    color: #d4d4d4;
    font-size: 11px;
    font-weight: 600;
}
.badge-replace {
    background-color: #262626;
    border: 1px solid #ffffff;
    border-radius: 6px;
    padding: 2px 8px;
    color: #ffffff;
    font-size: 11px;
    font-weight: 600;
}
.badge-warn {
    color: #fbbf24;
    font-size: 12px;
}
.badge-err {
    color: #f87171;
    font-size: 12px;
}
button {
    background-color: #181818;
    color: #ffffff;
    border: 1px solid #333333;
    border-radius: 8px;
    padding: 8px 16px;
    font-weight: 600;
}
button:hover {
    background-color: #242424;
    border-color: #666666;
}
button.suggested-action {
    background-color: #ffffff;
    color: #080808;
    border-color: #ffffff;
}
button.suggested-action:hover {
    background-color: #e5e5e5;
}
button.destructive-action {
    background-color: #2a1215;
    color: #f87171;
    border-color: #7f1d1d;
}
entry {
    background-color: #0d0d0d;
    color: #ffffff;
    border: 1px solid #333333;
    border-radius: 6px;
    padding: 6px 10px;
}
progressbar trough {
    background-color: #1a1a1a;
    border-radius: 6px;
    min-height: 8px;
}
progressbar progress {
    background-color: #ffffff;
    border-radius: 6px;
    min-height: 8px;
}
textview.log-view, textview.log-view text {
    background-color: #050505;
    color: #d4d4d4;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
}
"""


class MigratorWindow(Gtk.ApplicationWindow):
    """4-step monochrome GTK4 migration wizard."""

    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app, title="HyperiumOS Migrator")
        self.set_default_size(760, 620)
        self.report: PreflightReport = run_preflight(backup_enabled=True)
        self.current_step = 0
        self._busy = False

        provider = Gtk.CssProvider()
        provider.load_from_data(MONOCHROME_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        root_box.set_margin_top(20)
        root_box.set_margin_bottom(20)
        root_box.set_margin_start(24)
        root_box.set_margin_end(24)
        self.set_child(root_box)

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title = Gtk.Label(label="Ubuntu -> HyperiumOS Migration", xalign=0)
        title.add_css_class("title-lg")
        sub = Gtk.Label(
            label="Replaces only the Linux OS while preserving /home personal data and non-Linux partitions.",
            xalign=0,
        )
        sub.add_css_class("subtitle")
        hdr.append(title)
        hdr.append(sub)
        root_box.append(hdr)

        # Stack
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.stack.set_vexpand(True)
        root_box.append(self.stack)

        self._build_step1_inspect()
        self._build_step2_source()
        self._build_step3_review()
        self._build_step4_execute()

        # Footer navigation
        nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.step_lbl = Gtk.Label(label="Step 1 of 4", xalign=0)
        self.step_lbl.add_css_class("subtitle")
        self.step_lbl.set_hexpand(True)
        nav.append(self.step_lbl)

        self.back_btn = Gtk.Button(label="Back")
        self.back_btn.connect("clicked", self._on_back)
        self.next_btn = Gtk.Button(label="Continue")
        self.next_btn.add_css_class("suggested-action")
        self.next_btn.connect("clicked", self._on_next)
        nav.append(self.back_btn)
        nav.append(self.next_btn)
        root_box.append(nav)

        self._update_nav()

    def _build_step1_inspect(self) -> None:
        scroll = Gtk.ScrolledWindow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        scroll.set_child(box)

        # System summary card
        sys_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sys_card.add_css_class("card")
        h1 = Gtk.Label(label="SYSTEM & DATA PRESERVATION", xalign=0)
        h1.add_css_class("section-hdr")
        sys_card.append(h1)

        free_gib = self.report.root_free_bytes / (1024**3)
        home_desc = {
            "separate_partition": f"Separate partition ({self.report.home_device}) — untouched",
            "btrfs_subvolume": f"Btrfs subvolume (@{self.report.home_subvol}) — untouched",
            "same_partition_dir": "On root partition — preserved via atomic move in initramfs",
        }.get(self.report.home_mode, self.report.home_mode)

        users_str = ", ".join(f"{u.username} (UID {u.uid})" for u in self.report.users) or "None"
        info_lines = [
            f"Host OS:         {self.report.os_pretty_name} ({self.report.arch})",
            f"Boot Mode:       {self.report.boot_mode.upper()}",
            f"Target Linux /:  {self.report.root_device} ({self.report.root_fstype}, {free_gib:.1f} GiB free)",
            f"Personal /home:  {home_desc}",
            f"User Accounts:   {users_str}",
        ]
        lbl = Gtk.Label(label="\n".join(info_lines), xalign=0)
        lbl.add_css_class("mono")
        lbl.set_selectable(True)
        sys_card.append(lbl)
        box.append(sys_card)

        # Partitions card
        part_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        part_card.add_css_class("card")
        h2 = Gtk.Label(label="PARTITION SAFETY LOCKOUT", xalign=0)
        h2.add_css_class("section-hdr")
        part_card.append(h2)

        for p in self.report.partitions:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            gib = p.size_bytes / (1024**3)
            desc = Gtk.Label(label=f"{p.path}  [{p.fstype}, {gib:.1f} GiB]  {p.mountpoint or ''}", xalign=0)
            desc.add_css_class("mono")
            desc.set_hexpand(True)
            badge = Gtk.Label(
                label="REPLACE LINUX OS" if p.role == "linux_root" else "PROTECTED / UNTOUCHED"
            )
            badge.add_css_class("badge-replace" if p.role == "linux_root" else "badge-protected")
            row.append(desc)
            row.append(badge)
            part_card.append(row)
        box.append(part_card)

        # Warnings / Blockers
        if self.report.blockers or self.report.warnings:
            msg_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            msg_card.add_css_class("card")
            for b in self.report.blockers:
                bl = Gtk.Label(label=f"BLOCKER: {b}", xalign=0, wrap=True)
                bl.add_css_class("badge-err")
                msg_card.append(bl)
            for w in self.report.warnings:
                wl = Gtk.Label(label=f"WARNING: {w}", xalign=0, wrap=True)
                wl.add_css_class("badge-warn")
                msg_card.append(wl)
            box.append(msg_card)

        self.stack.add_named(scroll, "step0")

    def _build_step2_source(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")

        hdr = Gtk.Label(label="SELECT HYPERIUMOS IMAGE SOURCE", xalign=0)
        hdr.add_css_class("section-hdr")
        card.append(hdr)

        self.radio_iso = Gtk.CheckButton(label="Local HyperiumOS Installer ISO (.iso)")
        self.radio_sqfs = Gtk.CheckButton(label="Local SquashFS Root Image (filesystem.squashfs)", group=self.radio_iso)
        self.radio_dl = Gtk.CheckButton(label="Download Latest Release from GitHub (Automatic)", group=self.radio_iso)

        detected_iso = self._find_local_iso()
        card.append(self.radio_iso)
        file_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.source_entry = Gtk.Entry()
        self.source_entry.set_placeholder_text("/path/to/HyperiumOS-installer-amd64.iso")
        self.source_entry.set_hexpand(True)
        if detected_iso:
            self.radio_iso.set_active(True)
            self.source_entry.set_text(str(detected_iso))
        else:
            self.radio_dl.set_active(True)
        browse_btn = Gtk.Button(label="Browse...")
        browse_btn.connect("clicked", self._on_browse_source)
        file_row.append(self.source_entry)
        file_row.append(browse_btn)
        card.append(self.radio_sqfs)
        card.append(file_row)
        card.append(self.radio_dl)

        box.append(card)
        self.stack.add_named(box, "step1")

    def _build_step3_review(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")

        hdr = Gtk.Label(label="MIGRATION OPTIONS & SAFETY REVIEW", xalign=0)
        hdr.add_css_class("section-hdr")
        card.append(hdr)

        self.chk_reset_gnome = Gtk.CheckButton(
            label="Reset Ubuntu GNOME & desktop settings (recommended — clean HyperiumOS experience)"
        )
        self.chk_reset_gnome.set_active(True)
        self.chk_backup = Gtk.CheckButton(
            label="Keep old Ubuntu OS backup in /.ubuntu-backup (uses extra disk space)"
        )
        self.chk_backup.set_active(False)
        self.chk_network = Gtk.CheckButton(label="Preserve Wi-Fi & VPN profiles")
        self.chk_network.set_active(True)
        self.chk_ssh = Gtk.CheckButton(label="Preserve SSH host keys")
        self.chk_ssh.set_active(False)

        card.append(self.chk_reset_gnome)
        card.append(self.chk_backup)
        card.append(self.chk_network)
        card.append(self.chk_ssh)

        note = Gtk.Label(
            label=(
                "What happens next:\n"
                "1. HyperiumOS is unpacked to a staging area without touching your running Ubuntu.\n"
                "2. Your /home data, user accounts, and /etc/fstab mounts are merged.\n"
                "3. On reboot, a one-shot initramfs swap replaces only Linux OS directories and updates GRUB."
            ),
            xalign=0,
            wrap=True,
        )
        note.add_css_class("subtitle")
        card.append(note)

        box.append(card)
        self.stack.add_named(box, "step2")

    def _build_step4_execute(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")
        card.set_vexpand(True)

        hdr = Gtk.Label(label="STAGE & APPLY MIGRATION", xalign=0)
        hdr.add_css_class("section-hdr")
        card.append(hdr)

        self.status_lbl = Gtk.Label(label="Ready to stage HyperiumOS migration.", xalign=0)
        card.append(self.status_lbl)

        self.progress = Gtk.ProgressBar()
        card.append(self.progress)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        self.log_view = Gtk.TextView(editable=False, cursor_visible=False)
        self.log_view.add_css_class("log-view")
        scroll.set_child(self.log_view)
        card.append(scroll)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.stage_btn = Gtk.Button(label="Stage Migration")
        self.stage_btn.add_css_class("suggested-action")
        self.stage_btn.connect("clicked", self._on_stage_clicked)

        self.reboot_btn = Gtk.Button(label="Reboot into HyperiumOS")
        self.reboot_btn.add_css_class("suggested-action")
        self.reboot_btn.set_visible(READY_PATH.exists())
        self.reboot_btn.connect("clicked", self._on_reboot_clicked)

        self.cancel_stage_btn = Gtk.Button(label="Cancel Staged Migration")
        self.cancel_stage_btn.add_css_class("destructive-action")
        self.cancel_stage_btn.set_visible(READY_PATH.exists())
        self.cancel_stage_btn.connect("clicked", self._on_cancel_staged)

        btn_row.append(self.stage_btn)
        btn_row.append(self.reboot_btn)
        btn_row.append(self.cancel_stage_btn)
        card.append(btn_row)

        box.append(card)
        self.stack.add_named(box, "step3")

    def _append_log(self, text: str) -> None:
        def _do() -> bool:
            buf = self.log_view.get_buffer()
            buf.insert(buf.get_end_iter(), text + "\n")
            return False
        GLib.idle_add(_do)

    def _set_progress(self, msg: str, frac: float) -> None:
        def _do() -> bool:
            self.status_lbl.set_text(msg)
            self.progress.set_fraction(max(0.0, min(1.0, frac)))
            return False
        GLib.idle_add(_do)

    def _on_browse_source(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Select HyperiumOS ISO or SquashFS")
        dialog.open(self, None, self._on_file_chosen)

    def _on_file_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            gfile = dialog.open_finish(result)
            if gfile and gfile.get_path():
                self.source_entry.set_text(gfile.get_path())
        except GLib.Error:
            pass

    def _on_back(self, _btn: Gtk.Button) -> None:
        if self.current_step > 0 and not self._busy:
            self.current_step -= 1
            self._update_nav()

    def _on_next(self, _btn: Gtk.Button) -> None:
        if self.current_step < 3 and not self._busy:
            self.current_step += 1
            self._update_nav()

    def _update_nav(self) -> None:
        self.stack.set_visible_child_name(f"step{self.current_step}")
        self.step_lbl.set_text(f"Step {self.current_step + 1} of 4")
        self.back_btn.set_sensitive(self.current_step > 0 and not self._busy)
        self.next_btn.set_visible(self.current_step < 3)
        if self.current_step == 0:
            self.next_btn.set_sensitive(len(self.report.blockers) == 0)
        else:
            self.next_btn.set_sensitive(not self._busy)

    def _on_stage_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy:
            return
        if os.geteuid() != 0:
            self._append_log("Requesting administrator privileges via pkexec...")
            self._run_privileged_cli()
            return

        self._busy = True
        self.stage_btn.set_sensitive(False)
        self._update_nav()
        threading.Thread(target=self._stage_worker, daemon=True).start()

    @staticmethod
    def _find_local_iso() -> Path | None:
        home = Path.home()
        for folder in (home / "Downloads", home / "Desktop"):
            if not folder.is_dir():
                continue
            for pat in ("*HyperiumOS*installer*.iso", "*hyperiumos*installer*.iso", "*HyperiumOS*.iso", "*hyperiumos*.iso"):
                matches = sorted(folder.glob(pat))
                if matches:
                    return matches[0]
        return None

    @staticmethod
    def _self_exec_cmd() -> list[str]:
        exe = os.path.realpath(sys.argv[0])
        if exe and os.path.isfile(exe) and os.access(exe, os.X_OK):
            return [exe]
        return [sys.executable, "-m", "hyperiumos_migrate.cli"]

    def _run_privileged_cli(self) -> None:
        args = ["pkexec", *self._self_exec_cmd(), "--yes"]
        if self.radio_dl.get_active():
            args.append("--download")
        elif self.radio_sqfs.get_active():
            args.extend(["--squashfs", self.source_entry.get_text().strip()])
        else:
            args.extend(["--iso", self.source_entry.get_text().strip()])
        if not self.chk_backup.get_active():
            args.append("--no-backup")
        if not self.chk_reset_gnome.get_active():
            args.append("--keep-ubuntu-desktop")
        if not self.chk_network.get_active():
            args.append("--no-network")
        if not self.chk_ssh.get_active():
            args.append("--no-ssh-keys")

        self._busy = True
        self.stage_btn.set_sensitive(False)

        def _worker() -> None:
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                self._append_log(line.rstrip())
            rc = proc.wait()

            def _done() -> bool:
                self._busy = False
                self.stage_btn.set_sensitive(True)
                if rc == 0:
                    self._set_progress("Staged & ready. Reboot to complete migration.", 1.0)
                    self.reboot_btn.set_visible(True)
                    self.cancel_stage_btn.set_visible(True)
                else:
                    self._set_progress(f"Staging failed (exit code {rc}).", 0.0)
                self._update_nav()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _stage_worker(self) -> None:
        try:
            iso_path: Path | None = None
            sqfs_path: Path | None = None
            if self.radio_dl.get_active():
                iso_path = download_latest_iso(
                    Path("/var/lib/hyperiumos-migrate/downloads"),
                    progress_cb=self._set_progress,
                )
            elif self.radio_sqfs.get_active():
                sqfs_path = Path(self.source_entry.get_text().strip())
            else:
                iso_path = Path(self.source_entry.get_text().strip())

            stage_migration(
                self.report,
                iso_path=iso_path,
                squashfs_path=sqfs_path,
                keep_backup=self.chk_backup.get_active(),
                keep_network=self.chk_network.get_active(),
                keep_ssh_keys=self.chk_ssh.get_active(),
                reset_gnome=self.chk_reset_gnome.get_active(),
                log_cb=self._append_log,
                progress_cb=self._set_progress,
            )
            GLib.idle_add(lambda: (self.reboot_btn.set_visible(True), self.cancel_stage_btn.set_visible(True), False)[-1])
        except (SourceError, StagingError, Exception) as exc:
            self._append_log(f"ERROR: {exc}")
            self._set_progress(f"Failed: {exc}", 0.0)
        finally:
            def _reset() -> bool:
                self._busy = False
                self.stage_btn.set_sensitive(True)
                self._update_nav()
                return False
            GLib.idle_add(_reset)

    def _on_reboot_clicked(self, _btn: Gtk.Button) -> None:
        subprocess.run(["systemctl", "reboot"], check=False)

    def _on_cancel_staged(self, _btn: Gtk.Button) -> None:
        if os.geteuid() != 0:
            subprocess.run(["pkexec", *self._self_exec_cmd(), "--cancel"], check=False)
        else:
            cancel_staged_migration(log_cb=self._append_log)
        self.reboot_btn.set_visible(READY_PATH.exists())
        self.cancel_stage_btn.set_visible(READY_PATH.exists())
        self._set_progress("Staged migration cancelled.", 0.0)


def run_gui() -> int:
    app = Gtk.Application(application_id="org.hyperiumos.Migrator")
    app.connect("activate", lambda a: MigratorWindow(a).present())
    return app.run(None)
