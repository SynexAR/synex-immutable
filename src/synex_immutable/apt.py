"""Controlled apt-get operations inside the sole pending generation."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .errors import ArchitectureError, SynexError, UsageError
from .generations import generation_directories
from .state import inspect_state_layout
from .system import ArchitectureInfo, run_command
from .transaction import TransactionMount
from .syncpoint import Syncpoint


APT_ACTIONS = {"update", "install", "remove", "purge", "upgrade", "full-upgrade"}
PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:-]*$")


def validate_apt_request(action: str, operands):
    if action not in APT_ACTIONS:
        raise UsageError(f"unsupported apt operation: {action}")
    operands = tuple(operands)
    if action in {"update", "upgrade", "full-upgrade"} and operands:
        raise UsageError(f"apt {action} does not accept package arguments")
    if action in {"install", "remove", "purge"} and not operands:
        raise UsageError(f"apt {action} requires at least one package")
    if action in {"remove", "purge"}:
        for package in operands:
            if not PACKAGE_NAME_RE.fullmatch(package):
                raise UsageError(f"invalid package name: {package}")
    if action == "install":
        for package in operands:
            if package.startswith("/"):
                path = Path(package)
                if path.suffix != ".deb" or path.is_symlink() or not path.is_file():
                    raise UsageError(f"local install path is not a regular .deb file: {package}")
            elif not PACKAGE_NAME_RE.fullmatch(package):
                raise UsageError(f"invalid package name or .deb path: {package}")
    return operands


def apt_get_command(action: str, operands):
    validate_apt_request(action, operands)
    return ["apt-get", "--assume-yes", action, *operands]


class AptManager:
    def __init__(self, btrfs, transaction_factory=TransactionMount):
        self.btrfs = btrfs
        self.transaction_factory = transaction_factory

    @staticmethod
    def _pending(top, info, btrfs):
        roots = top / "@immutable-generations"
        states = top / "@immutable-state"
        root_names = set(generation_directories(roots))
        state_names = set(generation_directories(states))
        if root_names != state_names:
            raise ArchitectureError("generation stores are inconsistent")
        pending = []
        for name in sorted(root_names, key=lambda item: int(item[4:])):
            root = roots / name
            state = states / name
            root_ro = btrfs.property_readonly(root)
            state_ro = btrfs.property_readonly(state)
            syncpoint = Syncpoint(top, name, btrfs)
            phase = syncpoint.phase() if syncpoint.path.exists() or syncpoint.path.is_symlink() else None
            if name == info.current and not root_ro:
                raise ArchitectureError("active generation is unexpectedly writable")
            if not root_ro or phase == "publishing":
                if name == info.current:
                    raise ArchitectureError("active generation cannot be pending")
                if state_ro:
                    raise ArchitectureError(f"pending STATE is read-only: {name}")
                pending.append(name)
        if len(pending) == 0:
            raise ArchitectureError("no pending generation exists; run create first")
        if len(pending) > 1:
            raise ArchitectureError("more than one pending generation exists")
        name = pending[0]
        state = states / name
        layout = inspect_state_layout(state)
        if not layout.is_v2:
            raise ArchitectureError(f"pending STATE is not STATE v2: {name} ({layout.version})")
        syncpoint = Syncpoint(top, name, btrfs)
        if syncpoint.path.exists() or syncpoint.path.is_symlink():
            phase = syncpoint.phase()
            syncpoint.validate_pair(roots / name, state, allow_restoring=True)
            if phase in ("applying", "restoring"):
                raise ArchitectureError(
                    f"pending generation {name} has an interrupted /etc seal recovery; "
                    "retry seal or discard it before running APT"
                )
            if phase == "publishing":
                raise ArchitectureError(
                    f"GRUB publication for pending generation {name} is uncertain; "
                    "retry seal or perform administrative review before running APT"
                )
            if phase == "committed":
                raise ArchitectureError(
                    f"pending generation {name} has a committed syncpoint; "
                    "inspect the generation administratively before running APT"
                )
            if phase == "deleting":
                raise ArchitectureError(
                    f"generation {name} has an interrupted deletion; complete gen-delete "
                    "or gen-clean recovery before running APT"
                )
        return name, roots / name, state

    def package_state(self, info: ArchitectureInfo, expected_generation: str):
        """Fingerprint the pending dpkg status database, not APT's index cache."""

        with self.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            name, _root, state = self._pending(top, info, self.btrfs)
            if name != expected_generation:
                raise ArchitectureError(f"unexpected pending generation: {name}")
            database = state / "var/lib/dpkg"
            for parent in (state, state / "var", state / "var/lib", database):
                if parent.is_symlink() or not parent.is_dir():
                    raise ArchitectureError(f"unsafe pending dpkg directory: {parent}")
            status = database / "status"
            if status.is_symlink() or not status.is_file():
                raise ArchitectureError(f"invalid pending dpkg status: {status}")
            before = status.read_bytes()
            if not before.strip():
                raise ArchitectureError("pending dpkg status is empty")
            # Require a readable, nonempty package catalog. Hash the complete
            # status record conservatively, including selection/status fields.
            result = run_command([
                "dpkg-query", f"--admindir={database}", "-W",
                "-f=${binary:Package}\t${Version}\t${db:Status-Abbrev}\n",
            ])
            if not result.stdout.strip() or result.stderr.strip():
                raise ArchitectureError("pending dpkg catalog could not be verified")
            if status.read_bytes() != before:
                raise ArchitectureError("pending dpkg status changed during inspection")
            return hashlib.sha256(before).hexdigest()

    def run(self, info: ArchitectureInfo, action: str, operands):
        operands = validate_apt_request(action, operands)
        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            name, _root, state = self._pending(top, info, self.btrfs)
            with self.transaction_factory(
                info.root_device, name, state
            ) as transaction:
                staged = []
                command_operands = []
                for operand in operands:
                    if action == "install" and operand.startswith("/"):
                        staged.append(transaction.stage_deb(Path(operand)))
                        command_operands.append(staged[-1])
                    else:
                        command_operands.append(operand)
                # command_operands may contain paths staged inside the chroot;
                # the host-side request was already validated above.
                result = transaction.run(["apt-get", "--assume-yes", action, *command_operands])
                transaction.audit_dpkg()
                return result
