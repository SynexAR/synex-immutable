"""Strict parsing for the generational Synex Immutable configuration."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError, SynexError


KEEP_RE = re.compile(r"^[0-9]+$")
UNIT_NAME_RE = re.compile(r"^(?:[A-Za-z0-9:_.@-]|\\x[0-9A-Fa-f]{2})+\.service$")
CONFIG_RELATIVE = "synex-immutable/config"
CONFIG_KEYS = {
    "KEEP_GENERATIONS",
    "SYNEX_HEALTH_CHECKS",
    "HEALTH_CHECK_TIMEOUT",
    "BOOT_ATTEMPTS",
    "REQUIRED_SERVICES",
}
MAX_SIGNED_64 = (1 << 63) - 1
MAX_TIMEOUT_SECONDS = int(threading.TIMEOUT_MAX)


@dataclass(frozen=True)
class SynexConfig:
    keep_generations: int
    synex_health_checks: str = "ENABLED"
    health_check_timeout: int = 120
    boot_attempts: int = 3
    required_services: tuple[str, ...] = ()


def validate_required_services(value: str) -> tuple[str, ...]:
    """Parse the quoted, space-separated list of required .service units."""

    match = re.fullmatch(r'"([^"\\\r\n]*)"', value)
    if match is None:
        raise ArchitectureError('REQUIRED_SERVICES must be a double-quoted service list')
    names = tuple(match.group(1).split())
    if len(names) != len(set(names)):
        raise ArchitectureError("REQUIRED_SERVICES contains a duplicate unit")
    for name in names:
        if UNIT_NAME_RE.fullmatch(name) is None or name.startswith("-"):
            raise ArchitectureError(f"invalid required service unit name: {name}")
    return names


def _bounded_decimal(value: str, key: str, *, minimum: int, maximum: int) -> int:
    if KEEP_RE.fullmatch(value) is None:
        raise ArchitectureError(f"{key} must be a decimal integer >= {minimum}")
    try:
        result = int(value, 10)
    except ValueError as exc:
        raise ArchitectureError(f"{key} is outside the supported integer range") from exc
    if result < minimum or result > maximum:
        raise ArchitectureError(
            f"{key} must be between {minimum} and {maximum}"
        )
    return result


def load_config(path: Path) -> SynexConfig:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ArchitectureError(f"configuration is not a regular file: {path}")

    values = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ArchitectureError(f"invalid configuration line {line_number}: {raw_line}")
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in CONFIG_KEYS:
            raise ArchitectureError(f"unknown configuration key at line {line_number}: {key}")
        if key in values:
            raise ArchitectureError(f"duplicate configuration key: {key}")
        values[key] = value

    missing = CONFIG_KEYS - values.keys()
    if missing:
        raise ArchitectureError("missing configuration key(s): " + ", ".join(sorted(missing)))

    keep = _bounded_decimal(
        values["KEEP_GENERATIONS"], "KEEP_GENERATIONS", minimum=2, maximum=sys.maxsize
    )
    checks = values["SYNEX_HEALTH_CHECKS"]
    if checks not in {"ENABLED", "DISABLED"}:
        raise ArchitectureError("SYNEX_HEALTH_CHECKS must be ENABLED or DISABLED")
    timeout = _bounded_decimal(
        values["HEALTH_CHECK_TIMEOUT"], "HEALTH_CHECK_TIMEOUT", minimum=1, maximum=MAX_TIMEOUT_SECONDS
    )
    attempts = _bounded_decimal(
        values["BOOT_ATTEMPTS"], "BOOT_ATTEMPTS", minimum=1, maximum=MAX_SIGNED_64
    )
    required = validate_required_services(values["REQUIRED_SERVICES"])
    return SynexConfig(keep, checks, timeout, attempts, required)


def edit_pending_config(state: Path) -> bool:
    """Edit a private copy; publish only a valid, changed configuration."""

    path = state / "etc" / CONFIG_RELATIVE
    for parent in (state, state / "etc", path.parent):
        if parent.is_symlink() or not parent.is_dir():
            raise ArchitectureError(f"unsafe pending configuration directory: {parent}")
    if not path.exists() and not path.is_symlink():
        raise ArchitectureError("pending Synex configuration is missing")
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ArchitectureError("pending configuration must be a regular, unlinked file")

    try:
        editor = shlex.split(
            os.environ.get("VISUAL") or os.environ.get("EDITOR") or "/usr/bin/editor"
        )
    except ValueError as exc:
        raise SynexError(f"invalid editor command: {exc}") from exc
    if not editor:
        raise SynexError("empty editor command")

    original = path.read_bytes()
    with tempfile.TemporaryDirectory(prefix=".config-edit-", dir=path.parent) as workdir:
        temporary = Path(workdir) / "config"
        temporary.write_bytes(original)
        temporary.chmod(0o600)
        try:
            subprocess.run([*editor, str(temporary)], check=True)
        except (OSError, subprocess.CalledProcessError, KeyboardInterrupt) as exc:
            raise SynexError("editor did not complete; pending configuration unchanged") from exc
        edited_metadata = temporary.lstat()
        if not stat.S_ISREG(edited_metadata.st_mode) or edited_metadata.st_nlink != 1:
            raise ArchitectureError("editor did not leave a regular, unlinked configuration file")
        try:
            load_config(temporary)
        except (ArchitectureError, UnicodeError) as exc:
            raise ArchitectureError(f"invalid edit; pending configuration unchanged: {exc}") from exc
        current = path.lstat()
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or (current.st_dev, current.st_ino, current.st_mode, current.st_uid,
                    current.st_gid, current.st_mtime_ns, current.st_ctime_ns)
                != (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid,
                    metadata.st_gid, metadata.st_mtime_ns, metadata.st_ctime_ns)
                or path.read_bytes() != original):
            raise ArchitectureError("pending configuration changed during editing")
        if temporary.read_bytes() == original:
            return False
        if os.geteuid() == 0:
            os.chown(temporary, metadata.st_uid, metadata.st_gid)
        shutil.copystat(path, temporary, follow_symlinks=False)
        # The content changed; keep the editor's modification time.
        os.utime(temporary, ns=(edited_metadata.st_atime_ns, edited_metadata.st_mtime_ns))
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True


def validate_required_services_in_target(
    target_root: Path,
    services: tuple[str, ...],
    *,
    state_etc: Path | None = None,
):
    """Require each configured service unit to resolve to a file in TARGET.

    Static units and aliases are accepted.  A masked unit, dangling alias, or
    symlink escaping TARGET is rejected.  Nothing is started or enabled here.
    """

    root = Path(target_root).resolve(strict=True)
    etc_root = Path(state_etc).resolve(strict=True) if state_etc is not None else root / "etc"
    search_dirs = (
        Path("etc/systemd/system"),
        Path("usr/local/lib/systemd/system"),
        Path("usr/lib/systemd/system"),
        Path("lib/systemd/system"),
    )
    for name in services:
        found = False
        for relative in search_dirs:
            if relative.parts[0] == "etc" and state_etc is not None:
                candidate = etc_root.joinpath(*relative.parts[1:], name)
                virtual = Path("etc").joinpath(*relative.parts[1:], name)
            else:
                candidate = root / relative / name
                virtual = relative / name
            if not candidate.exists() and not candidate.is_symlink():
                continue
            try:
                resolved = _resolve_virtual_target(root, etc_root, virtual)
                final = resolved.resolve(strict=True) if resolved is not None else None
            except (OSError, ValueError, RuntimeError):
                break
            if (
                resolved is not None
                and final is not None
                and (final.is_relative_to(root) or final.is_relative_to(etc_root))
                and final.is_file()
            ):
                found = True
            # The first existing unit (including a mask or broken alias) wins.
            break
        if not found:
            raise ArchitectureError(
                f"required service unit does not exist in target: {name}"
            )


def _resolve_virtual_target(root: Path, etc_root: Path, relative: Path) -> Path | None:
    """Resolve unit aliases in the ROOT + STATE/etc virtual target tree."""

    pending = list(relative.parts)
    resolved: list[str] = []
    links = 0
    while pending:
        component = pending.pop(0)
        if component in ("", "."):
            continue
        if component == "..":
            if not resolved:
                raise ValueError("unit symlink escapes target")
            resolved.pop()
            continue
        logical = Path(*resolved, component)
        base = etc_root if logical.parts[0] == "etc" else root
        physical = base.joinpath(*logical.parts[1:]) if logical.parts[0] == "etc" else root / logical
        path = physical
        info = path.lstat()
        if stat_is_symlink(info.st_mode):
            links += 1
            if links > 40:
                raise RuntimeError("too many unit symlinks")
            link = Path(path.readlink())
            if link.is_absolute():
                resolved = []
                target_parts = list(link.parts[1:])
            else:
                target_parts = list(link.parts)
            pending = target_parts + pending
            continue
        resolved.append(component)
    if not resolved:
        return None
    logical = Path(*resolved)
    base = etc_root if logical.parts[0] == "etc" else root
    result = base.joinpath(*logical.parts[1:]) if logical.parts[0] == "etc" else root / logical
    result.lstat()
    return result


def stat_is_symlink(mode: int) -> bool:
    return (mode & 0o170000) == 0o120000
