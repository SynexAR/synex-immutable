"""STATE v2 layout, migration, and runtime bind definitions."""

from __future__ import annotations

import os
import shutil
import stat
import fcntl
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError, SynexError


STATE_VAR_RELATIVE_PATHS = (
    Path("var/lib/dpkg"),
    Path("var/lib/apt"),
    Path("var/lib/ucf"),
    Path("var/lib/dkms"),
    Path("var/lib/systemd/deb-systemd-helper-enabled"),
    Path("var/lib/systemd/deb-systemd-user-helper-enabled"),
    Path("var/cache/debconf"),
)
STATE_REQUIRED_RELATIVE_PATHS = (Path("etc"),) + STATE_VAR_RELATIVE_PATHS
PACKAGE_STATE_LOCK_PATHS = (
    Path("/var/lib/dpkg/lock-frontend"),
    Path("/var/lib/dpkg/lock"),
    Path("/var/lib/apt/lists/lock"),
    Path("/var/cache/apt/archives/lock"),
)


@contextmanager
def package_state_locks(paths=PACKAGE_STATE_LOCK_PATHS):
    """Acquire package-manager locks, safely creating missing regular lockfiles."""

    descriptors = []
    try:
        for path in paths:
            flags = os.O_RDWR | os.O_CREAT
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(path, flags, 0o640)
            descriptors.append(fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SynexError(f"package-manager lock is not a regular file: {path}")
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except (OSError, BlockingIOError) as exc:
        raise SynexError(f"could not lock package state before migration: {exc}") from exc
    finally:
        for fd in reversed(descriptors):
            try:
                fcntl.lockf(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


@dataclass(frozen=True)
class StateLayout:
    version: str
    missing: tuple[Path, ...] = ()

    @property
    def is_v2(self):
        return self.version == "v2"


def inspect_state_layout(state_path: Path) -> StateLayout:
    """Classify a state directory without changing it."""

    if not state_path.is_dir() or state_path.is_symlink():
        return StateLayout("invalid", (Path("."),))
    missing = tuple(relative for relative in STATE_REQUIRED_RELATIVE_PATHS if not (state_path / relative).is_dir())
    var_missing = tuple(relative for relative in STATE_VAR_RELATIVE_PATHS if not (state_path / relative).is_dir())
    if not missing:
        return StateLayout("v2")
    if state_path.joinpath("etc").is_dir() and len(var_missing) == len(STATE_VAR_RELATIVE_PATHS):
        return StateLayout("v1", var_missing)
    return StateLayout("invalid", missing)


def state_v2_missing_paths(state_path: Path):
    return tuple(relative for relative in STATE_REQUIRED_RELATIVE_PATHS if not (state_path / relative).is_dir())


def _copy_entry(source: Path, destination: Path, hardlinks: dict[tuple[int, int], Path]):
    source_stat = source.lstat()
    if stat.S_ISLNK(source_stat.st_mode):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(os.readlink(source))
        return
    if stat.S_ISDIR(source_stat.st_mode):
        destination.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            _copy_entry(child, destination / child.name, hardlinks)
        shutil.copystat(source, destination, follow_symlinks=False)
        return
    if not stat.S_ISREG(source_stat.st_mode):
        raise SynexError(f"unsupported filesystem object in STATE migration: {source}")
    identity = (source_stat.st_dev, source_stat.st_ino)
    if identity in hardlinks:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.hardlink_to(hardlinks[identity])
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination, follow_symlinks=False)
    hardlinks[identity] = destination


def copy_or_create_state_path(source: Path, destination: Path):
    """Copy a /var administrative path while preserving metadata where possible."""

    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_dir():
            raise SynexError(f"STATE destination is not a directory: {destination}")
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink() or source.exists():
        _copy_entry(source, destination, {})
    else:
        destination.mkdir(parents=True, exist_ok=True)


def initialize_state_v2(state_path: Path, active_var: Path = Path("/var")):
    """Initialize only a newly-created state, never the active state."""

    layout = inspect_state_layout(state_path)
    if layout.version == "invalid":
        missing = ", ".join(str(item) for item in layout.missing)
        raise ArchitectureError(f"new STATE has an invalid layout; missing: {missing}")
    if layout.version == "v2":
        return
    if not (state_path / "etc").is_dir():
        raise ArchitectureError(f"new STATE is missing etc/: {state_path}")
    for relative in STATE_VAR_RELATIVE_PATHS:
        copy_or_create_state_path(active_var / relative.relative_to("var"), state_path / relative)
    if inspect_state_layout(state_path).version != "v2":
        raise ArchitectureError(f"could not initialize STATE v2: {state_path}")


def state_mount_bindings(state_root: Path):
    """Return (source, target-relative-to-var) bindings for runtime use."""

    return tuple((state_root / relative, Path("/") / relative) for relative in STATE_VAR_RELATIVE_PATHS)
