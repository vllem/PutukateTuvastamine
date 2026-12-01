"""Storage medium checks and session directory layout."""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


def mount_point(path: Path) -> Path:
    """Mount point that ``path`` (or its nearest existing parent) lives on."""
    p = path.expanduser().absolute()
    while not p.exists():
        p = p.parent
    while not os.path.ismount(p):
        p = p.parent
    return p


def free_mb(path: Path) -> float:
    p = path
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free / 1_000_000


def storage_ready(path: Path, disk_min_mb: float = 0, require_mount: bool = False) -> tuple[bool, str]:
    """Is ``path`` usable for saving? Returns ``(ok, reason)``.

    With ``require_mount`` the path must be on a separately mounted drive (e.g.
    the USB SSD), not the SD card's root file system, so nothing is written to
    the SD card when the SSD is unplugged.
    """
    path = path.expanduser().absolute()
    mp = mount_point(path)
    if require_mount and mp == Path("/"):
        return False, f"{path} is not on a mounted drive"
    existing = path
    while not existing.exists():
        existing = existing.parent
    if not os.access(existing, os.W_OK):
        return False, f"{existing} is not writable"
    free = free_mb(path)
    if free < disk_min_mb:
        return False, f"only {free:.0f} MB free on {mp} (minimum {disk_min_mb} MB)"
    return True, f"{free:.0f} MB free on {mp}"


@dataclass(frozen=True)
class SessionDirs:
    root: Path      # storage root (the DB lives here)
    session: Path   # <root>/<date>/<time>
    frames: Path
    crops: Path
    timelapse: Path  # created on first use

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def crop_dir(self, label: str) -> Path:
        d = self.crops / safe_name(label)
        d.mkdir(parents=True, exist_ok=True)
        return d


def create_session_dirs(root: Path, start: datetime) -> SessionDirs:
    session = root / start.strftime("%Y-%m-%d") / start.strftime("%H-%M-%S")
    frames = session / "frames"
    crops = session / "crops"
    frames.mkdir(parents=True, exist_ok=True)
    crops.mkdir(parents=True, exist_ok=True)
    return SessionDirs(root=root, session=session, frames=frames, crops=crops,
                       timelapse=session / "timelapse")


def safe_name(name: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in name.strip())
    return cleaned or "unknown"
