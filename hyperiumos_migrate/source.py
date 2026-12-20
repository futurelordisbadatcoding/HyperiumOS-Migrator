"""HyperiumOS ISO / SquashFS image acquisition, verification, and extraction."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Callable


GITHUB_LATEST_RELEASE_API = (
    "https://api.github.com/repos/futurelordisbadatcoding/futurelordisbadatcoding.github.io/releases/latest"
)
SQUASHFS_RELATIVE_PATH = "live/filesystem.squashfs"


class SourceError(RuntimeError):
    """Raised when the HyperiumOS ISO or squashfs source cannot be acquired or verified."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def download_latest_iso(
    dest_dir: Path,
    progress_cb: Callable[[str, float], None] | None = None,
) -> Path:
    """Download, reassemble, and SHA-256 verify the latest HyperiumOS installer ISO."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if progress_cb:
        progress_cb("Querying latest HyperiumOS release...", 0.02)

    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "hyperiumos-migrator/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            release = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise SourceError(f"Failed to query GitHub release API: {exc}") from exc

    assets = release.get("assets", [])
    installer_parts = sorted(
        (a for a in assets if "installer-amd64.iso.part" in a.get("name", "")),
        key=lambda a: a["name"],
    )
    full_isos = [a for a in assets if a.get("name", "").endswith("installer-amd64.iso")]
    sha_asset = next(
        (a for a in assets if a.get("name", "").endswith("installer-amd64.iso.sha256")),
        None,
    )

    if full_isos:
        target_name = full_isos[0]["name"]
        iso_path = dest_dir / target_name
        _download_file(full_isos[0]["browser_download_url"], iso_path, progress_cb, 0.05, 0.90)
    elif installer_parts:
        base_name = installer_parts[0]["name"].rsplit(".part", 1)[0]
        iso_path = dest_dir / base_name
        part_paths: list[Path] = []
        total = len(installer_parts)
        for idx, asset in enumerate(installer_parts):
            p_path = dest_dir / asset["name"]
            start = 0.05 + (0.80 * idx / total)
            end = 0.05 + (0.80 * (idx + 1) / total)
            _download_file(asset["browser_download_url"], p_path, progress_cb, start, end)
            part_paths.append(p_path)

        if progress_cb:
            progress_cb(f"Reassembling {base_name}...", 0.88)
        with iso_path.open("wb") as out_fh:
            for p_path in part_paths:
                with p_path.open("rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                p_path.unlink(missing_ok=True)
    else:
        raise SourceError("No installer ISO or split parts found in latest GitHub release.")

    if sha_asset:
        sha_path = dest_dir / sha_asset["name"]
        _download_file(sha_asset["browser_download_url"], sha_path, None, 0.90, 0.92)
        expected = sha_path.read_text(encoding="utf-8").strip().split()[0].lower()
        if progress_cb:
            progress_cb("Verifying SHA-256 checksum...", 0.94)
        actual = _sha256_file(iso_path).lower()
        if actual != expected:
            raise SourceError(f"SHA-256 mismatch for {iso_path.name}: {actual} != {expected}")

    if progress_cb:
        progress_cb(f"ISO verified: {iso_path.name}", 1.0)
    return iso_path


def _download_file(
    url: str,
    dest: Path,
    progress_cb: Callable[[str, float], None] | None,
    frac_start: float,
    frac_end: float,
) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "hyperiumos-migrator/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with dest.open("wb") as fh:
                while chunk := resp.read(256 * 1024):
                    fh.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb and total > 0:
                        frac = frac_start + (frac_end - frac_start) * (downloaded / total)
                        mb = downloaded / (1024 * 1024)
                        tot_mb = total / (1024 * 1024)
                        progress_cb(f"Downloading {dest.name} ({mb:.1f}/{tot_mb:.1f} MiB)...", frac)
    except Exception as exc:
        raise SourceError(f"Download failed for {url}: {exc}") from exc


def extract_squashfs_from_iso(iso_path: Path, output_squashfs: Path) -> Path:
    """Extract live/filesystem.squashfs from a HyperiumOS ISO without modifying the ISO."""
    if not iso_path.is_file():
        raise SourceError(f"ISO file not found: {iso_path}")

    output_squashfs.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("xorriso"):
        cmd = [
            "xorriso", "-osirrox", "on", "-indev", str(iso_path),
            "-extract", f"/{SQUASHFS_RELATIVE_PATH}", str(output_squashfs),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and output_squashfs.is_file():
            return output_squashfs

    # Fallback: loop mount (requires root)
    mnt_dir = output_squashfs.parent / "_iso_mount"
    mnt_dir.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["mount", "-o", "loop,ro", str(iso_path), str(mnt_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        src_sqfs = mnt_dir / SQUASHFS_RELATIVE_PATH
        if not src_sqfs.is_file():
            raise SourceError(
                f"Invalid HyperiumOS ISO: '{SQUASHFS_RELATIVE_PATH}' not found inside {iso_path.name}."
            )
        shutil.copyfile(src_sqfs, output_squashfs)
        return output_squashfs
    except subprocess.CalledProcessError as exc:
        raise SourceError(f"Failed to mount/extract ISO {iso_path}: {exc.stderr.strip()}") from exc
    finally:
        subprocess.run(["umount", str(mnt_dir)], capture_output=True, check=False)
        mnt_dir.rmdir() if mnt_dir.exists() else None
