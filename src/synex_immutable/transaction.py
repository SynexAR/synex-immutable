"""Isolated runtime used for package transactions and validation."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import ExternalCommandError, SynexError
from .state import STATE_VAR_RELATIVE_PATHS
from .namespace import ensure_private_mount_namespace
from .system import run_command, run_command_streaming


@dataclass(frozen=True)
class MountAction:
    kind: str
    source: str
    target: str
    fstype: str | None = None
    options: str | None = None


@dataclass(frozen=True)
class TransactionMountPlan:
    binds: tuple[tuple[str, str], ...]
    actions: tuple[MountAction, ...]


def active_transaction_mounts(*, runner=run_command):
    result = runner(["findmnt", "-rn", "-o", "TARGET"])
    return tuple(
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip().startswith("/run/synex-immutable.")
    )


def initramfs_contains_script(initrd: Path, *, runner=run_command):
    result = runner(["lsinitramfs", str(initrd)])
    return any(line.strip() == "scripts/init-bottom/synex-immutable" for line in result.stdout.splitlines())


def build_transaction_mount_plan(state_root: Path) -> TransactionMountPlan:
    """Build a deterministic plan; this function performs no mounts."""

    binds = [(str(state_root / "etc"), "/etc")]
    binds.extend(
        (str(state_root / relative), f"/{relative}")
        for relative in STATE_VAR_RELATIVE_PATHS
    )
    actions = (
        MountAction("bind", "/var", "/var"),
        MountAction("proc", "proc", "/proc", "proc"),
        MountAction("rbind", "/dev", "/dev"),
        MountAction("sysfs", "sysfs", "/sys", "sysfs", "ro,nosuid,nodev,noexec"),
        MountAction("tmpfs", "tmpfs", "/run", "tmpfs", "nosuid,nodev,mode=755"),
        MountAction("tmpfs", "tmpfs", "/tmp", "tmpfs", "nosuid,nodev"),
    )
    return TransactionMountPlan(tuple(binds), actions)


@dataclass
class _SavedPath:
    exists: bool
    symlink: str | None = None
    data: bytes | None = None
    mode: int | None = None


class TransactionMount:
    def __init__(
        self,
        device: str,
        generation: str,
        state_root: Path,
        *,
        runner=run_command,
        streaming_runner=run_command_streaming,
        namespace_enter=ensure_private_mount_namespace,
    ):
        self.device = device
        self.generation = generation
        self.state_root = state_root
        self.runner = runner
        self.streaming_runner = streaming_runner
        self.namespace_enter = namespace_enter
        self.base: Path | None = None
        self.root: Path | None = None
        self._mounted: list[tuple[Path, bool]] = []
        self._saved_policy: _SavedPath | None = None

    def _command(self, argv):
        return self.runner(argv)

    def _mount(self, argv, target: Path, recursive=False):
        self._command(argv)
        self._mounted.append((target, recursive))

    def _bind(self, source: Path, target: Path):
        target.mkdir(parents=True, exist_ok=True)
        self._mount(["mount", "--bind", str(source), str(target)], target)

    def _save_policy(self):
        assert self.root is not None
        policy = self.root / "usr/sbin/policy-rc.d"
        if policy.is_symlink():
            self._saved_policy = _SavedPath(True, symlink=os.readlink(policy))
        elif policy.exists():
            if not policy.is_file():
                raise SynexError(f"transaction policy path is not a regular file: {policy}")
            self._saved_policy = _SavedPath(True, data=policy.read_bytes(), mode=stat.S_IMODE(policy.stat().st_mode))
        else:
            self._saved_policy = _SavedPath(False)
        if policy.exists() or policy.is_symlink():
            policy.unlink()
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text("#!/bin/sh\nexit 101\n", encoding="ascii")
        policy.chmod(0o755)

    def _restore_policy(self):
        if self.root is None or self._saved_policy is None:
            return
        policy = self.root / "usr/sbin/policy-rc.d"
        if policy.exists() or policy.is_symlink():
            policy.unlink()
        if not self._saved_policy.exists:
            return
        policy.parent.mkdir(parents=True, exist_ok=True)
        if self._saved_policy.symlink is not None:
            policy.symlink_to(self._saved_policy.symlink)
        else:
            policy.write_bytes(self._saved_policy.data or b"")
            policy.chmod(self._saved_policy.mode or 0o644)

    def _prepare_resolver(self):
        assert self.root is not None
        resolv = self.root / "etc/resolv.conf"
        if not resolv.is_symlink():
            return
        target = os.readlink(resolv)
        if not target.startswith("/run/"):
            return
        source = Path(target)
        if not source.exists():
            source = Path("/etc/resolv.conf").resolve()
        if not source.is_file():
            raise SynexError(f"cannot provide resolver data inside transaction: {target}")
        destination = self.root / target.lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)

    def __enter__(self):
        self.namespace_enter(self.runner)
        self.base = Path(tempfile.mkdtemp(prefix="synex-immutable.", dir="/run"))
        self.root = self.base / "root"
        self.root.mkdir()
        try:
            self._mount(
                [
                    "mount",
                    "-t",
                    "btrfs",
                    "-o",
                    f"subvol=/@immutable-generations/{self.generation},rw",
                    self.device,
                    str(self.root),
                ],
                self.root,
            )
            self._bind(self.state_root / "etc", self.root / "etc")
            self._mount(["mount", "--bind", "/var", str(self.root / "var")], self.root / "var")
            for source, target_relative in (
                (self.state_root / relative, relative) for relative in STATE_VAR_RELATIVE_PATHS
            ):
                self._bind(source, self.root / target_relative)
            self._mount(["mount", "-t", "proc", "proc", str(self.root / "proc")], self.root / "proc")
            self._mount(["mount", "--rbind", "/dev", str(self.root / "dev")], self.root / "dev", True)
            self._command(["mount", "--make-rslave", str(self.root / "dev")])
            self._mount(
                ["mount", "-t", "sysfs", "-o", "ro,nosuid,nodev,noexec", "sysfs", str(self.root / "sys")],
                self.root / "sys",
            )
            self._mount(
                ["mount", "-t", "tmpfs", "-o", "nosuid,nodev,mode=755", "tmpfs", str(self.root / "run")],
                self.root / "run",
            )
            self._mount(
                ["mount", "-t", "tmpfs", "-o", "nosuid,nodev", "tmpfs", str(self.root / "tmp")],
                self.root / "tmp",
            )
            self._prepare_resolver()
            self._save_policy()
            return self
        except Exception:
            original = sys.exc_info()[1]
            try:
                self._cleanup()
            except Exception as cleanup_exc:
                raise SynexError(f"transaction setup failed: {original}; cleanup failed: {cleanup_exc}") from original
            raise

    def _cleanup(self):
        cleanup_errors = []
        try:
            self._restore_policy()
        except Exception as exc:
            cleanup_errors.append(str(exc))
        for target, recursive in reversed(self._mounted):
            try:
                command = ["umount", "-R", str(target)] if recursive else ["umount", str(target)]
                self._command(command)
            except Exception as exc:
                cleanup_errors.append(str(exc))
        self._mounted.clear()
        if self.base is not None and not cleanup_errors:
            shutil.rmtree(self.base, ignore_errors=True)
        if cleanup_errors:
            raise SynexError("transaction cleanup failed: " + "; ".join(cleanup_errors))

    def __exit__(self, exc_type, exc, tb):
        try:
            self._cleanup()
        except Exception as cleanup_exc:
            if exc is not None:
                raise SynexError(f"operation failed: {exc}; cleanup failed: {cleanup_exc}") from exc
            raise
        return False

    def _chroot_command(self, command):
        assert self.root is not None
        return [
            "chroot",
            str(self.root),
            "/usr/bin/env",
            "-i",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME=/root",
            "DEBIAN_FRONTEND=noninteractive",
            "LC_ALL=C",
            *command,
        ]

    def run(self, command):
        result = self.streaming_runner(self._chroot_command(command))
        if result.returncode != 0:
            raise ExternalCommandError(self._chroot_command(command), result.returncode)
        return result

    def stage_deb(self, package: Path):
        if package.is_symlink() or not package.is_file() or package.suffix != ".deb":
            raise SynexError(f"local package is not a regular .deb file: {package}")
        assert self.root is not None
        destination = self.root / "tmp" / package.name
        shutil.copy2(package, destination, follow_symlinks=False)
        return "/tmp/" + package.name

    def audit_dpkg(self):
        result = self._command(self._chroot_command(["dpkg", "--audit"]))
        if result.stdout.strip() or result.stderr.strip():
            raise SynexError("dpkg --audit reported an inconsistent pending generation")
        return result
