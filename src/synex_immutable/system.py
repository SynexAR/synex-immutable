"""Detection and validation of the running Synex Immutable architecture."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError, ExternalCommandError
from .generations import validate_generation_name
from .state import STATE_VAR_RELATIVE_PATHS, inspect_state_layout


def run_command(argv, *, check=True):
    """Run a system command without invoking a shell."""

    completed = subprocess.run(
        list(argv),
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and completed.returncode != 0:
        raise ExternalCommandError(argv, completed.returncode, completed.stderr, completed.stdout)
    return completed


def run_command_streaming(argv, *, check=True):
    """Run a command with inherited stdin/stdout/stderr for interactive APT."""

    completed = subprocess.run(list(argv), check=False)
    if check and completed.returncode != 0:
        raise ExternalCommandError(argv, completed.returncode)
    return completed


def parse_cmdline(cmdline: str) -> str:
    """Extract the current generation from a strict kernel command line."""

    tokens = cmdline.split()
    if tokens.count("synex_immutable=1") != 1:
        raise ArchitectureError("/proc/cmdline must contain exactly one synex_immutable=1")

    rootflags = [token for token in tokens if token.startswith("rootflags=")]
    if len(rootflags) != 1:
        raise ArchitectureError("/proc/cmdline must contain exactly one rootflags=subvol=... entry")

    value = rootflags[0][len("rootflags=") :]
    match = re.fullmatch(r"subvol=(/?@immutable-generations/(gen-[0-9]{4}))", value)
    if match is None:
        raise ArchitectureError(
            "rootflags must be exactly subvol=@immutable-generations/gen-NNNN"
        )
    generation = match.group(2)
    validate_generation_name(generation)
    return generation


def parse_mount_source(source: str):
    """Return (device, subvolume) from findmnt's btrfs SOURCE value."""

    match = re.fullmatch(r"(?P<device>.+)\[(?P<subvolume>/[^]]+)\]", source.strip())
    if match is None:
        raise ArchitectureError(f"cannot safely determine btrfs device from source: {source}")
    device = match.group("device")
    if not device.startswith("/dev/"):
        raise ArchitectureError(f"btrfs root source is not a resolved device: {device}")
    return device, match.group("subvolume")


def has_mount_option(options: str, option: str) -> bool:
    return option in {item.strip() for item in options.split(",") if item.strip()}


@dataclass(frozen=True)
class MountInfo:
    target: str
    fstype: str
    source: str
    options: str

    @property
    def device_and_subvolume(self):
        return parse_mount_source(self.source)


@dataclass(frozen=True)
class ArchitectureInfo:
    current: str
    root_device: str
    root_generation: str
    root_readonly: bool
    state_generation: str
    etc_writable: bool
    validation_errors: tuple[str, ...]
    state_version: str = "v2"
    state_validation_errors: tuple[str, ...] = ()

    @property
    def valid(self):
        return self.core_valid and self.state_version == "v2" and not self.state_validation_errors

    @property
    def core_valid(self):
        return not self.validation_errors


class ArchitectureInspector:
    """Read-only checks for all invariants required by operational commands."""

    def __init__(self, cmdline_path: str = "/proc/cmdline", *, runner=None):
        self.cmdline_path = Path(cmdline_path)
        self.runner = runner or run_command

    def _mount_info(self, target: str) -> MountInfo:
        fstype = self.runner(["findmnt", "-n", "-o", "FSTYPE", "--target", target]).stdout.strip()
        source = self.runner(["findmnt", "-n", "-o", "SOURCE", "--target", target]).stdout.strip()
        options = self.runner(["findmnt", "-n", "-o", "OPTIONS", "--target", target]).stdout.strip()
        if not fstype or not source:
            raise ArchitectureError(f"findmnt returned incomplete information for {target}")
        return MountInfo(target, fstype, source, options)

    @staticmethod
    def exact_mount_info(target: str, *, runner=None) -> MountInfo | None:
        """Return mount data only when *target* is itself a mountpoint."""

        runner = runner or run_command
        result = runner(["findmnt", "-n", "--mountpoint", target], check=False)
        if result.returncode != 0:
            return None
        fstype = runner(["findmnt", "-n", "-o", "FSTYPE", "--mountpoint", target]).stdout.strip()
        source = runner(["findmnt", "-n", "-o", "SOURCE", "--mountpoint", target]).stdout.strip()
        options = runner(["findmnt", "-n", "-o", "OPTIONS", "--mountpoint", target]).stdout.strip()
        return MountInfo(target, fstype, source, options)

    @staticmethod
    def _require_subvolume(mount: MountInfo, expected: str, label: str, errors):
        if mount.fstype != "btrfs":
            errors.append(f"{label} is not mounted from btrfs")
            return None
        try:
            device, subvolume = mount.device_and_subvolume
        except ArchitectureError as exc:
            errors.append(str(exc))
            return None
        if subvolume != expected:
            errors.append(f"{label} is mounted from {subvolume}, expected {expected}")
        return device

    def inspect(self) -> ArchitectureInfo:
        cmdline = self.cmdline_path.read_text(encoding="utf-8", errors="strict")
        current = parse_cmdline(cmdline)
        errors = []

        root = self._mount_info("/")
        expected_root = f"/@immutable-generations/{current}"
        root_device = self._require_subvolume(root, expected_root, "root", errors)
        root_readonly = has_mount_option(root.options, "ro")
        if not root_readonly or has_mount_option(root.options, "rw"):
            errors.append("root is not mounted exclusively read-only")

        etc = self._mount_info("/etc")
        expected_state_etc = f"/@immutable-state/{current}/etc"
        etc_device = self._require_subvolume(etc, expected_state_etc, "/etc", errors)
        etc_writable = has_mount_option(etc.options, "rw")
        if not etc_writable or has_mount_option(etc.options, "ro"):
            errors.append("/etc is not mounted exclusively read-write")
        if root_device and etc_device and root_device != etc_device:
            errors.append("root and /etc are mounted from different devices")

        state_mountpoint = Path("/.synex-state")
        state_device = None
        state_errors = []
        state_version = "invalid"
        if not state_mountpoint.is_dir():
            errors.append("/.synex-state does not exist as a directory")
        else:
            mounted = self.runner(
                ["findmnt", "-n", "--mountpoint", str(state_mountpoint)], check=False
            ).returncode == 0
            if not mounted:
                errors.append("/.synex-state is not mounted")
            else:
                state_mount = self._mount_info(str(state_mountpoint))
                state_device = self._require_subvolume(
                    state_mount, "/@immutable-state", "/.synex-state", errors
                )
                if state_mount.fstype != "btrfs":
                    errors.append("/.synex-state is not mounted as btrfs")
                if not has_mount_option(state_mount.options, "rw") or has_mount_option(
                    state_mount.options, "ro"
                ):
                    errors.append("/.synex-state is not mounted exclusively read-write")
                state_generation_path = state_mountpoint / current
                layout = inspect_state_layout(state_generation_path)
                state_version = layout.version
                if layout.version == "invalid":
                    state_errors.extend(
                        f"missing STATE path: {state_generation_path / item}" for item in layout.missing
                    )
                elif layout.version == "v2":
                    for relative in STATE_VAR_RELATIVE_PATHS:
                        target = "/" + str(relative)
                        exact = self.exact_mount_info(target, runner=self.runner)
                        expected = f"/@immutable-state/{current}/{relative}"
                        if exact is None:
                            state_errors.append(f"missing STATE v2 mount: {target}")
                            continue
                        device = self._require_subvolume(exact, expected, target, state_errors)
                        if root_device and device and root_device != device:
                            state_errors.append(f"{target} is mounted from a different device")
                        if not has_mount_option(exact.options, "ro") or has_mount_option(
                            exact.options, "rw"
                        ):
                            state_errors.append(f"{target} is not mounted exclusively read-only")

        if root_device and state_device and root_device != state_device:
            errors.append("/.synex-state is mounted from a different device")

        expected_persistent = {
            "/var": "/@var",
            "/home": "/@home",
            "/root": "/@root",
            "/boot/grub": "/@grub",
        }
        for target, expected in expected_persistent.items():
            mount = self._mount_info(target)
            device = self._require_subvolume(mount, expected, target, errors)
            if root_device and device and root_device != device:
                errors.append(f"{target} is mounted from a different device")
            if not has_mount_option(mount.options, "rw") or has_mount_option(
                mount.options, "ro"
            ):
                errors.append(f"{target} is not mounted exclusively read-write")

        tmp = self._mount_info("/tmp")
        if tmp.fstype != "tmpfs":
            errors.append("/tmp is not mounted as tmpfs")

        if root_device is None:
            root_device = "unknown"
        return ArchitectureInfo(
            current=current,
            root_device=root_device,
            root_generation=f"@immutable-generations/{current}",
            root_readonly=root_readonly,
            state_generation=f"@immutable-state/{current}",
            etc_writable=etc_writable,
            validation_errors=tuple(errors),
            state_version=state_version,
            state_validation_errors=tuple(state_errors),
        )

    def validate(self, *, allow_legacy=False) -> ArchitectureInfo:
        info = self.inspect()
        errors = list(info.validation_errors)
        if not allow_legacy and info.state_version != "v2":
            errors.extend(info.state_validation_errors or (f"STATE is {info.state_version}",))
        elif allow_legacy and info.state_version not in {"v1", "v2"}:
            errors.extend(info.state_validation_errors or (f"STATE is {info.state_version}",))
        elif info.state_version == "v2":
            errors.extend(info.state_validation_errors)
        if errors:
            details = "\n".join(f" - {error}" for error in errors)
            raise ArchitectureError(f"architecture validation failed:\n{details}")
        return info


def read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="strict")
    except OSError as exc:
        raise ArchitectureError(f"cannot read {path}: {exc}") from exc
