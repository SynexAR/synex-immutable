"""Global process lock for layout inspection and mutation."""

from __future__ import annotations

import fcntl
import os
import stat
import time
from contextlib import contextmanager

from .errors import SynexError


@contextmanager
def global_lock(path: str = "/run/lock/synex-immutable.lock", *, timeout=None):
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    except OSError as exc:
        raise SynexError(f"cannot open global lock {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise SynexError(f"unsafe global lock: {path}")
        try:
            if timeout is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + max(0.0, float(timeout))
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise SynexError("timed out waiting for the Synex Immutable lock")
                        time.sleep(min(0.05, remaining))
        except OSError as exc:
            raise SynexError(f"cannot acquire global lock {path}: {exc}") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

