"""Durable identity and Health Check state shared by GRUB and Linux."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError, SynexError
from .generations import validate_generation_name


@dataclass(frozen=True)
class BootCountCapability:
    supported: bool
    backend: str
    reason: str
    capacity_bytes: int | None = None
    free_bytes: int | None = None


def detect_boot_count_capability(
    root_device: str,
    *,
    command_runner,
    grub_env: Path = Path("/boot/grub/grubenv"),
    grub_path: Path = Path("/boot/grub"),
):
    """Recognize the validated direct-Btrfs GRUB 2.14 env_block backend.

    Unknown abstractions, a missing descriptor, unreadable sector geometry,
    or insufficient reserved space disable automatic count/fallback. Linux
    writes alone are never treated as proof of GRUB's early write capability.
    """

    def invoke(argv):
        try:
            result = command_runner(argv)
        except Exception as exc:
            raise ArchitectureError(f"could not inspect GRUB boot-count backend: {exc}") from exc
        if getattr(result, "returncode", 0) != 0:
            raise ArchitectureError(f"could not inspect GRUB boot-count backend: {' '.join(argv)}")
        return (getattr(result, "stdout", "") or "").strip()

    if not Path(grub_env).is_file() or Path(grub_env).is_symlink():
        return BootCountCapability(False, "unknown", "GRUB environment is unavailable")
    if not shutil.which("grub-probe") or not shutil.which("blockdev"):
        return BootCountCapability(False, "unknown", "grub-probe or blockdev is unavailable")
    try:
        version = invoke(["grub-script-check", "--version"])
        if not re.search(r"\bGRUB\)?\s+2\.14(?:\D|$)", version):
            return BootCountCapability(False, "unknown", f"unvalidated GRUB version: {version or 'unknown'}")
        fs_type = invoke(["grub-probe", "--target=fs", str(grub_path)])
        abstraction = invoke(["grub-probe", "--target=abstraction", str(grub_path)])
        device = invoke(["grub-probe", "--target=device", str(grub_path)])
        if os.path.realpath(device) != os.path.realpath(root_device):
            return BootCountCapability(False, "unknown", "GRUB is not on the immutable ROOT device")
        drive = invoke(["grub-probe", "--target=drive", str(grub_path)])
        if fs_type != "btrfs":
            return BootCountCapability(False, "unknown", f"GRUB filesystem backend is {fs_type or 'unknown'}")
        if abstraction not in {"", "none"}:
            return BootCountCapability(False, abstraction, "GRUB storage abstraction is not validated")
        if not drive:
            return BootCountCapability(False, "unknown", "GRUB drive mapping is unknown")
        platform = "efi" if Path("/sys/firmware/efi").is_dir() else "pc"
        module_dir = Path("/usr/lib/grub") / ("x86_64-efi" if platform == "efi" else "i386-pc")
        if not (module_dir / "regexp.mod").is_file():
            return BootCountCapability(False, platform, "GRUB regexp module is unavailable")
        from .grub import read_grubenv_value

        descriptor = read_grubenv_value(command_runner, Path(grub_env), "env_block")
        if descriptor.value is None or descriptor.source != "conventional":
            return BootCountCapability(False, "unknown", "reserved GRUB env_block is not recognized")
        match = re.fullmatch(r"([0-9]+)\+([1-9][0-9]*)", descriptor.value)
        if match is None:
            return BootCountCapability(False, "unknown", "reserved GRUB env_block is malformed")
        sector_size = int(invoke(["blockdev", "--getss", root_device]))
        block_count = int(match.group(2))
        capacity = sector_size * block_count
        if capacity <= 0:
            return BootCountCapability(False, "unknown", "reserved GRUB environment has no capacity")
        env_listing = invoke(["grub-editenv", str(grub_env), "list"])
        occupied = sum(len(line.encode("ascii")) + 1 for line in env_listing.splitlines() if "=" in line)
        max_internal = sum(
            len(value.encode("ascii")) + 1
            for value in (
                "synex_health_episode=" + "0" * 36,
                "synex_health_budget=1",
                "synex_health_recovery=" + "0" * 36,
                "synex_default=synex-gen-0000",
            )
        )
        # Reserve only the measured variables plus the actual format header;
        # do not assume a fixed environment-block size or offset.
        header_bytes = len("# GRUB Environment Block\n")
        free_bytes = capacity - occupied - max_internal - header_bytes
        if free_bytes <= len("synex_health_budget="):
            return BootCountCapability(False, "unknown", "reserved GRUB environment lacks verified free space", capacity)
        return BootCountCapability(
            True, platform, "GRUB 2.14 direct-Btrfs env_block recognized", capacity, free_bytes
        )
    except (ArchitectureError, OSError, ValueError, UnicodeError) as exc:
        return BootCountCapability(False, "unknown", str(exc))


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BOOT_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
IDENTITY_KEYS = (
    "version", "generation", "root_uuid", "state_uuid", "origin_generation",
    "origin_root_uuid", "origin_state_uuid",
)
EPISODE_KEYS = (
    "version", "episode_id", "phase", "candidate_generation", "candidate_root_uuid",
    "candidate_state_uuid", "origin_generation", "origin_root_uuid", "origin_state_uuid",
    "attempts",
)
MAX_RECORD_BYTES = 8192


def _validate_uuid(value: str, label: str) -> str:
    if not isinstance(value, str) or UUID_RE.fullmatch(value) is None:
        raise ArchitectureError(f"invalid {label} UUID")
    return value


@dataclass(frozen=True)
class GenerationIdentity:
    generation: str
    root_uuid: str
    state_uuid: str
    origin_generation: str | None = None
    origin_root_uuid: str | None = None
    origin_state_uuid: str | None = None

    def validate(self):
        validate_generation_name(self.generation)
        _validate_uuid(self.root_uuid, "root")
        _validate_uuid(self.state_uuid, "STATE")
        if self.origin_generation is None:
            if self.origin_root_uuid is not None or self.origin_state_uuid is not None:
                raise ArchitectureError("origin identity is incomplete")
        else:
            validate_generation_name(self.origin_generation)
            _validate_uuid(self.origin_root_uuid, "origin root")
            _validate_uuid(self.origin_state_uuid, "origin STATE")
        return self

    def fields(self):
        self.validate()
        return {
            "version": "1",
            "generation": self.generation,
            "root_uuid": self.root_uuid,
            "state_uuid": self.state_uuid,
            "origin_generation": self.origin_generation or "none",
            "origin_root_uuid": self.origin_root_uuid or "none",
            "origin_state_uuid": self.origin_state_uuid or "none",
        }


@dataclass(frozen=True)
class HealthEpisode:
    episode_id: str
    candidate_generation: str
    candidate_root_uuid: str
    candidate_state_uuid: str
    origin_generation: str
    origin_root_uuid: str
    origin_state_uuid: str
    attempts: int
    phase: str = "armed"

    def validate(self):
        if UUID_RE.fullmatch(self.episode_id) is None:
            raise ArchitectureError("invalid health episode ID")
        validate_generation_name(self.candidate_generation)
        validate_generation_name(self.origin_generation)
        _validate_uuid(self.candidate_root_uuid, "candidate root")
        _validate_uuid(self.candidate_state_uuid, "candidate STATE")
        _validate_uuid(self.origin_root_uuid, "origin root")
        _validate_uuid(self.origin_state_uuid, "origin STATE")
        if self.phase not in {"armed", "recovery-pending"}:
            raise ArchitectureError("invalid health episode phase")
        if type(self.attempts) is not int or not 1 <= self.attempts <= (1 << 63) - 1:
            raise ArchitectureError("invalid health episode attempt budget")
        return self

    def fields(self):
        self.validate()
        return {
            "version": "1",
            "episode_id": self.episode_id,
            "phase": self.phase,
            "candidate_generation": self.candidate_generation,
            "candidate_root_uuid": self.candidate_root_uuid,
            "candidate_state_uuid": self.candidate_state_uuid,
            "origin_generation": self.origin_generation,
            "origin_root_uuid": self.origin_root_uuid,
            "origin_state_uuid": self.origin_state_uuid,
            "attempts": str(self.attempts),
        }


class HealthStore:
    """Root-owned, symlink-resistant records stored on persistent @grub.

    ``owner_uid`` defaults to root. Tests can inject their own UID when using
    a temporary directory; production callers must keep the default.
    """

    def __init__(self, path: Path = Path("/boot/grub/synex-health"), *, owner_uid: int = 0):
        self.path = Path(path)
        self.owner_uid = owner_uid

    def _check_directory(self, path: Path, *, create=False):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise ArchitectureError(f"health state directory is missing: {path}")
            path.mkdir(mode=0o700)
            os.chmod(path, 0o700, follow_symlinks=False)
            info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ArchitectureError(f"health state path is not a directory: {path}")
        if info.st_uid != self.owner_uid:
            raise ArchitectureError(f"health state directory has unexpected owner: {path}")
        if info.st_mode & 0o022:
            raise ArchitectureError(f"health state directory is writable by others: {path}")

    def ensure(self, *, create=True):
        parent = self.path.parent
        try:
            parent_info = parent.lstat()
        except OSError as exc:
            raise ArchitectureError(f"persistent GRUB directory is unavailable: {parent}") from exc
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or parent_info.st_uid != self.owner_uid
            or parent_info.st_mode & 0o022
        ):
            raise ArchitectureError(f"persistent GRUB directory is unsafe: {parent}")
        self._check_directory(self.path, create=create)
        for name in ("generations", "confirmed", "boots"):
            self._check_directory(self.path / name, create=create)

    def _safe_read(self, path: Path, *, mode: int | None = None) -> bytes:
        self.ensure(create=False)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        except OSError as exc:
            raise ArchitectureError(f"cannot read health record {path}: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner_uid:
                raise ArchitectureError(f"health record is not a regular root-owned file: {path}")
            if info.st_mode & 0o022:
                raise ArchitectureError(f"health record is writable by others: {path}")
            if mode is not None and stat.S_IMODE(info.st_mode) != mode:
                raise ArchitectureError(f"health record has unexpected mode: {path}")
            if info.st_size > MAX_RECORD_BYTES:
                raise ArchitectureError(f"health record is too large: {path}")
            chunks = []
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
            if len(data) > MAX_RECORD_BYTES:
                raise ArchitectureError(f"health record is too large: {path}")
            return data
        finally:
            os.close(fd)

    def _atomic_write(self, path: Path, data: bytes, *, mode: int):
        self.ensure()
        parent = path.parent
        self._check_directory(parent)
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        temp = f".tmp-{uuid.uuid4()}"
        fd = None
        try:
            fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                mode,
                dir_fd=dir_fd,
            )
            os.fchmod(fd, mode)
            if os.geteuid() == 0 and self.owner_uid == 0:
                os.fchown(fd, 0, 0)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temp, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        except OSError as exc:
            raise SynexError(f"cannot persist health record {path}: {exc}") from exc
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            os.close(dir_fd)

    def _write_fields(self, path: Path, fields: dict[str, str], *, expected: tuple[str, ...]):
        if tuple(fields) != expected:
            fields = {key: fields[key] for key in expected}
        text = "".join(f"{key}={fields[key]}\n" for key in expected)
        if any("\n" in value or "\r" in value for value in fields.values()):
            raise ArchitectureError("newline in health metadata value")
        self._atomic_write(path, text.encode("ascii"), mode=0o600)

    def _read_fields(self, path: Path, *, expected: tuple[str, ...]) -> dict[str, str]:
        try:
            text = self._safe_read(path, mode=0o600).decode("ascii")
        except UnicodeError as exc:
            raise ArchitectureError(f"health record is not ASCII: {path}") from exc
        fields = {}
        for line in text.splitlines():
            if line.count("=") != 1:
                raise ArchitectureError(f"malformed health record: {path}")
            key, value = line.split("=", 1)
            if key in fields or key not in expected:
                raise ArchitectureError(f"duplicate or unknown health record field: {key}")
            fields[key] = value
        if tuple(fields) != expected:
            raise ArchitectureError(f"health record fields are incomplete or unordered: {path}")
        return fields

    def generation_path(self, generation: str) -> Path:
        validate_generation_name(generation)
        return self.path / "generations" / f"{generation}.conf"

    def write_generation(self, identity: GenerationIdentity, *, replace_existing=False):
        fields = identity.fields()
        path = self.generation_path(identity.generation)
        if path.exists() or path.is_symlink():
            if path.is_symlink():
                raise ArchitectureError(f"generation metadata is a symlink: {path}")
            old = self.read_generation(identity.generation)
            if not replace_existing and old != identity:
                raise ArchitectureError(
                    f"generation identity changed without a recovery transition: {identity.generation}"
                )
        self._write_fields(path, fields, expected=IDENTITY_KEYS)

    def read_generation(self, generation: str) -> GenerationIdentity:
        fields = self._read_fields(self.generation_path(generation), expected=IDENTITY_KEYS)
        if fields["version"] != "1":
            raise ArchitectureError("unsupported generation identity record version")
        origin = None if fields["origin_generation"] == "none" else fields["origin_generation"]
        identity = GenerationIdentity(
            fields["generation"], fields["root_uuid"], fields["state_uuid"], origin,
            None if fields["origin_root_uuid"] == "none" else fields["origin_root_uuid"],
            None if fields["origin_state_uuid"] == "none" else fields["origin_state_uuid"],
        )
        identity.validate()
        return identity

    def write_root_identity(self, root_path: Path, root_uuid: str, state_uuid: str):
        _validate_uuid(root_uuid, "root")
        _validate_uuid(state_uuid, "STATE")
        if root_path.is_symlink() or not root_path.is_dir():
            raise ArchitectureError(f"generation root path is unsafe: {root_path}")
        directory = root_path / ".synex-immutable"
        if directory.is_symlink():
            raise ArchitectureError(f"generation identity directory is a symlink: {directory}")
        directory.mkdir(mode=0o755, exist_ok=True)
        directory_info = directory.lstat()
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or stat.S_ISLNK(directory_info.st_mode)
            or directory_info.st_uid != self.owner_uid
            or directory_info.st_mode & 0o022
        ):
            raise ArchitectureError(f"generation identity directory is unsafe: {directory}")
        path = directory / "identity"
        text = f"root_uuid={root_uuid}\nstate_uuid={state_uuid}\n"
        self._atomic_write_external(path, text.encode("ascii"), mode=0o444)
        # GRUB can test exact identity-specific paths without parsing file text.
        # Never leave a marker inherited through a snapshot of another ROOT.
        name = f"pair-{root_uuid}-{state_uuid}"
        for other in directory.glob("pair-*"):
            if other.name != name:
                if not other.is_file() or other.is_symlink():
                    raise ArchitectureError(f"unsafe inherited identity marker: {other}")
                other.unlink()
        self._atomic_write_external(directory / name, text.encode("ascii"), mode=0o444)

    def _atomic_write_external(self, path: Path, data: bytes, *, mode: int):
        parent = path.parent
        if parent.is_symlink() or not parent.is_dir():
            raise ArchitectureError(f"identity parent is unsafe: {parent}")
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        temp = f".synex-id-{uuid.uuid4()}"
        fd = None
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode, dir_fd=dir_fd)
            os.fchmod(fd, mode)
            if os.geteuid() == 0:
                os.fchown(fd, 0, 0)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temp, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        except OSError as exc:
            raise SynexError(f"cannot write generation identity {path}: {exc}") from exc
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            os.close(dir_fd)

    def validate_root_identity(self, root_path: Path, identity: GenerationIdentity, *, require_pair=True):
        directory = root_path / ".synex-immutable"
        path = directory / "identity"
        try:
            directory_info = directory.lstat()
            if (
                not stat.S_ISDIR(directory_info.st_mode)
                or stat.S_ISLNK(directory_info.st_mode)
                or directory_info.st_uid != self.owner_uid
                or directory_info.st_mode & 0o022
            ):
                raise ArchitectureError(f"generation identity directory is unsafe: {directory}")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        except OSError as exc:
            raise ArchitectureError(f"cannot read generation identity {path}: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner_uid:
                raise ArchitectureError(f"generation identity is not a regular root-owned file: {path}")
            if stat.S_IMODE(info.st_mode) != 0o444:
                raise ArchitectureError(f"generation identity has an unexpected mode: {path}")
            data = os.read(fd, 1024).decode("ascii")
            if os.read(fd, 1):
                raise ArchitectureError(f"generation identity is too large: {path}")
        except UnicodeError as exc:
            raise ArchitectureError(f"generation identity is not ASCII: {path}") from exc
        finally:
            os.close(fd)
        expected = f"root_uuid={identity.root_uuid}\nstate_uuid={identity.state_uuid}\n"
        if data != expected:
            raise ArchitectureError(f"generation identity marker does not match catalog: {identity.generation}")
        if not require_pair:
            return
        pair = directory / f"pair-{identity.root_uuid}-{identity.state_uuid}"
        try:
            fd = os.open(pair, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                info = os.fstat(fd)
                pair_data = os.read(fd, 1024)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner_uid
                        or stat.S_IMODE(info.st_mode) != 0o444
                        or pair_data != expected.encode("ascii") or os.read(fd, 1)):
                    raise ArchitectureError(f"invalid GRUB identity marker: {pair}")
            finally:
                os.close(fd)
        except OSError as exc:
            raise ArchitectureError(f"cannot read GRUB identity marker: {pair}") from exc

    def episode_path(self) -> Path:
        return self.path / "episode.conf"

    def armed_path(self, episode_id: str) -> Path:
        return self.path / ("armed-" + _validate_uuid(episode_id, "episode"))

    def is_armed(self, episode: HealthEpisode) -> bool:
        if episode.phase != "armed":
            return False
        marker = self.armed_path(episode.episode_id)
        if not marker.exists() and not marker.is_symlink():
            return False
        return self._safe_read(marker, mode=0o600) == (episode.episode_id + "\n").encode("ascii")

    def write_episode(self, episode: HealthEpisode | None):
        path = self.episode_path()
        fields = episode.fields() if episode is not None else None
        if path.is_symlink():
            raise ArchitectureError("health episode record is a symlink")
        if episode is None and not self.path.exists():
            return
        self.ensure()
        # Invalidate the old authorization before changing a record. GRUB
        # checks this exact episode-specific path in addition to its env ID.
        # No stale generated configuration can use a new episode's budget.
        keep = self.armed_path(episode.episode_id) if episode and episode.phase == "armed" else None
        for marker in self.path.glob("armed-*"):
            if marker == keep:
                continue
            if marker.is_symlink() or not marker.is_file():
                raise ArchitectureError(f"unsafe health episode marker: {marker}")
            marker.unlink()
        fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
            if episode is None:
                path.unlink(missing_ok=True)
                os.fsync(fd)
                return
            self._write_fields(path, fields, expected=EPISODE_KEYS)
            if keep is not None:
                self._atomic_write(keep, (episode.episode_id + "\n").encode("ascii"), mode=0o600)
        finally:
            os.close(fd)

    def read_episode(self) -> HealthEpisode | None:
        path = self.episode_path()
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            raise ArchitectureError("health episode record is a symlink")
        fields = self._read_fields(path, expected=EPISODE_KEYS)
        if fields["version"] != "1":
            raise ArchitectureError("unsupported health episode record version")
        if not fields["attempts"].isdigit():
            raise ArchitectureError("invalid health episode budget")
        episode = HealthEpisode(
            fields["episode_id"], fields["candidate_generation"], fields["candidate_root_uuid"],
            fields["candidate_state_uuid"], fields["origin_generation"], fields["origin_root_uuid"],
            fields["origin_state_uuid"], int(fields["attempts"]), fields["phase"],
        )
        return episode.validate()

    def confirmation_path(self, root_uuid: str) -> Path:
        return self.path / "confirmed" / _validate_uuid(root_uuid, "root")

    def is_confirmed(self, root_uuid: str) -> bool:
        path = self.confirmation_path(root_uuid)
        if not path.exists() and not path.is_symlink():
            return False
        if path.is_symlink():
            raise ArchitectureError(f"confirmation marker is a symlink: {path}")
        data = self._safe_read(path, mode=0o644).decode("ascii")
        if data != f"{root_uuid}\n":
            raise ArchitectureError(f"confirmation marker does not match root identity: {root_uuid}")
        return True

    def confirm(self, root_uuid: str):
        path = self.confirmation_path(root_uuid)
        if self.is_confirmed(root_uuid):
            return
        self._atomic_write(path, f"{root_uuid}\n".encode("ascii"), mode=0o644)
        if not self.is_confirmed(root_uuid):
            raise SynexError(f"could not verify durable health confirmation for {root_uuid}")

    def forget_generation(self, generation: str, expected_root_uuid: str, expected_state_uuid: str):
        identity = self.read_generation(generation)
        if (identity.root_uuid, identity.state_uuid) != (expected_root_uuid, expected_state_uuid):
            raise ArchitectureError(f"generation identity changed before metadata cleanup: {generation}")
        path = self.generation_path(generation)
        confirmation = self.confirmation_path(expected_root_uuid)
        if confirmation.exists() or confirmation.is_symlink():
            if confirmation.is_symlink():
                raise ArchitectureError("confirmation marker is a symlink during generation cleanup")
            if self._safe_read(confirmation, mode=0o644) != f"{expected_root_uuid}\n".encode("ascii"):
                raise ArchitectureError("refusing to remove a confirmation marker for another identity")
        boot_result = self.path / "boots" / f"{expected_root_uuid}.json"
        if boot_result.exists() or boot_result.is_symlink():
            if boot_result.is_symlink():
                raise ArchitectureError("boot result is a symlink during generation cleanup")
            self.read_boot_result(expected_root_uuid)
        changed_directories = set()
        for candidate in (confirmation, boot_result, path):
            if candidate.exists() and not candidate.is_symlink():
                candidate.unlink()
                changed_directories.add(candidate.parent)
        for directory in changed_directories:
            fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def write_boot_result(self, root_uuid: str, record: dict):
        _validate_uuid(root_uuid, "root")
        if not isinstance(record, dict):
            raise ArchitectureError("boot health record must be an object")
        data = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"
        if len(data) > MAX_RECORD_BYTES:
            raise ArchitectureError("boot health record is too large")
        self._atomic_write(self.path / "boots" / f"{root_uuid}.json", data, mode=0o600)

    def read_boot_result(self, root_uuid: str) -> dict | None:
        path = self.path / "boots" / f"{_validate_uuid(root_uuid, 'root')}.json"
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            raise ArchitectureError("boot health record is a symlink")
        try:
            data = json.loads(self._safe_read(path, mode=0o600))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ArchitectureError("boot health record is malformed") from exc
        if not isinstance(data, dict):
            raise ArchitectureError("boot health record is malformed")
        return data
