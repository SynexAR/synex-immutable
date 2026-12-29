"""Small subprocess-based Btrfs adapter."""

from __future__ import annotations

import shutil
import sys
import tempfile
import re
from contextlib import contextmanager
from pathlib import Path

from .errors import ArchitectureError, MountCleanupError
from .namespace import ensure_private_mount_namespace
from .system import run_command


class Btrfs:
    def __init__(self, runner=run_command, namespace_enter=ensure_private_mount_namespace):
        self.runner = runner
        self.namespace_enter = namespace_enter

    def property_readonly(self, path: Path) -> bool:
        result = self.runner(["btrfs", "property", "get", str(path), "ro"])
        for line in result.stdout.splitlines():
            if line.strip().startswith("ro="):
                value = line.split("=", 1)[1].strip().lower()
                if value == "true":
                    return True
                if value == "false":
                    return False
        raise ArchitectureError(f"cannot read Btrfs readonly property for {path}")

    def set_readonly(self, path: Path, readonly: bool):
        self.runner(
            ["btrfs", "property", "set", str(path), "ro", "true" if readonly else "false"]
        )

    def snapshot(self, source: Path, destination: Path):
        self.runner(["btrfs", "subvolume", "snapshot", str(source), str(destination)])

    def delete_subvolume(self, path: Path):
        self.runner(["btrfs", "subvolume", "delete", str(path)])

    def subvolume_uuid(self, path: Path) -> str:
        result = self.runner(["btrfs", "subvolume", "show", str(path)])
        match = re.search(r"(?m)^\s*UUID:\s*([0-9a-fA-F-]{36})\s*$", result.stdout)
        if match is None:
            raise ArchitectureError(f"cannot determine Btrfs subvolume UUID: {path}")
        return match.group(1).lower()

    @contextmanager
    def mounted_top_level(self, device: str, *, readonly: bool):
        """Mount Btrfs top-level under /run and always unmount it."""

        self.namespace_enter(self.runner)
        mountpoint = Path(tempfile.mkdtemp(prefix="synex-top.", dir="/run"))
        mounted = False
        try:
            mode = "ro" if readonly else "rw"
            self.runner(
                [
                    "mount",
                    "-t",
                    "btrfs",
                    "-o",
                    f"subvolid=5,{mode}",
                    device,
                    str(mountpoint),
                ]
            )
            mounted = True
            yield mountpoint
        finally:
            original_error = sys.exc_info()[1]
            unmount_error = None
            if mounted:
                try:
                    self.runner(["umount", str(mountpoint)])
                except Exception as exc:  # preserve the original operation error
                    unmount_error = exc
            if unmount_error is not None:
                # Keep the mountpoint and its contents in place.  Removing a
                # directory that may still be a mounted filesystem is unsafe.
                message = f"could not unmount temporary Btrfs mount {mountpoint}: {unmount_error}"
                if original_error is not None:
                    message = f"operation failed: {original_error}; {message}"
                    raise MountCleanupError(message) from original_error
                raise MountCleanupError(message) from unmount_error
            shutil.rmtree(mountpoint, ignore_errors=True)
