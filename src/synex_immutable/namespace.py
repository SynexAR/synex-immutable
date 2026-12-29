"""Process mount-namespace isolation for temporary filesystem operations."""

from __future__ import annotations

import ctypes
import os

from .system import run_command


_private_namespace = False


def ensure_private_mount_namespace(runner=run_command):
    """Unshare before the first temporary mount in this process."""

    global _private_namespace
    if _private_namespace:
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x00020000) != 0:  # CLONE_NEWNS
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    runner(["mount", "--make-rprivate", "/"])
    _private_namespace = True

