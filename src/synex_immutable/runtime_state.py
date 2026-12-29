"""Runtime STATE v2 bind mounts used by the package-owned systemd unit."""

from __future__ import annotations

from pathlib import Path

from .errors import ArchitectureError, SynexError
from .state import STATE_VAR_RELATIVE_PATHS, inspect_state_layout
from .system import ArchitectureInspector, has_mount_option, parse_cmdline, run_command


def state_v2_bind_commands(state_root: Path, current: str, relative: Path):
    source = state_root / current / relative
    target = Path("/") / relative
    return (
        ("mount", "--bind", str(source), str(target)),
        ("mount", "-o", "remount,bind,ro", str(target)),
    )


def bind_state_v2(*, runner=run_command):
    current = parse_cmdline(Path("/proc/cmdline").read_text(encoding="utf-8"))
    state_mount_root = Path("/.synex-state")
    state_root = state_mount_root / current
    layout = inspect_state_layout(state_root)
    if layout.version == "v1":
        # A legacy installation must remain bootable until a new generation is
        # created and selected.  The unit is intentionally a no-op for it.
        return False
    if not layout.is_v2:
        raise ArchitectureError("/.synex-state does not contain a complete STATE v2 layout")
    if not Path("/var").is_dir():
        raise ArchitectureError("/var is unavailable for STATE v2 bindings")

    state_mount = ArchitectureInspector.exact_mount_info("/.synex-state")
    if state_mount is None:
        raise ArchitectureError("/.synex-state is not a mountpoint")
    try:
        state_device, state_subvolume = state_mount.device_and_subvolume
    except ArchitectureError as exc:
        raise ArchitectureError(f"cannot identify mounted STATE v2 generation: {exc}") from exc
    if state_subvolume != "/@immutable-state":
        raise ArchitectureError(f"unexpected STATE mount source: {state_subvolume}")
    if state_mount.fstype != "btrfs" or not has_mount_option(state_mount.options, "rw") or has_mount_option(
        state_mount.options, "ro"
    ):
        raise ArchitectureError("/.synex-state must be a read-write btrfs mount")

    created = []
    try:
        for relative in STATE_VAR_RELATIVE_PATHS:
            source = state_root / relative
            target = Path("/") / relative
            info = ArchitectureInspector.exact_mount_info(str(target))
            if info is not None:
                try:
                    device, subvolume = info.device_and_subvolume
                except ArchitectureError:
                    device, subvolume = None, None
                expected_subvolume = f"/@immutable-state/{current}/{relative}"
                if subvolume == expected_subvolume:
                    if not has_mount_option(info.options, "ro") or has_mount_option(info.options, "rw"):
                        runner(["mount", "-o", "remount,bind,ro", str(target)])
                    continue
                raise ArchitectureError(f"mountpoint already occupied incompatibly: {target}")
            if not source.is_dir():
                raise ArchitectureError(f"STATE v2 source is missing: {source}")
            target.mkdir(parents=True, exist_ok=True)
            created.append(target)
            for command in state_v2_bind_commands(state_mount_root, current, relative):
                runner(list(command))
        return True
    except Exception as exc:
        cleanup_errors = []
        for target in reversed(created):
            try:
                runner(["umount", str(target)])
            except Exception as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
        if cleanup_errors:
            raise SynexError(f"STATE v2 bind failed: {exc}; cleanup failed: {'; '.join(cleanup_errors)}") from exc
        raise
