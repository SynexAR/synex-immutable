"""Generation operations for the first Synex Immutable release."""

from __future__ import annotations

import os
import logging
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from .btrfs import Btrfs
from .config import (SynexConfig, edit_pending_config, load_config,
                     validate_required_services_in_target)
from .errors import ArchitectureError, MountCleanupError, SynexError, UsageError
from .fstab import modify_root_subvolume, root_entry
from .generations import (
    GenerationRecord,
    format_generation,
    generation_directories,
    generation_number,
    next_generation_name,
    validate_generation_delete_selector,
)
from .state import (
    initialize_state_v2,
    inspect_state_layout,
    package_state_locks,
    state_v2_missing_paths,
)
from .grub import (
    DefaultState,
    grub_entries,
    grub_entry_matches,
    read_grubenv_value,
    read_health_environment,
    write_health_environment,
    health_attempts_remaining,
    read_grubenv_default,
    read_default_state,
    restore_grub_default,
    set_grub_default,
    unset_grub_default,
    validate_default_generation,
)
from .system import ArchitectureInfo, ArchitectureInspector, read_text_file
from .transaction import TransactionMount, active_transaction_mounts, initramfs_contains_script
from .system import run_command
from .syncpoint import MergePlan, Syncpoint
from .health import (
    GenerationIdentity,
    HealthEpisode,
    HealthStore,
    detect_boot_count_capability,
)


@dataclass(frozen=True)
class RetentionResult:
    policy: int
    deleted: tuple[str, ...]
    bootable_retained: int
    target_reached: bool
    protected: tuple[str, ...]


@dataclass(frozen=True)
class SealResult:
    seal_success: bool
    retention_deleted: tuple[str, ...] = ()
    retention_target_reached: bool | None = None
    retention_bootable_retained: int | None = None
    retention_warning: str | None = None
    retention_policy: int | None = None
    sync_report: tuple[tuple[str, str], ...] | None = None

    def __bool__(self):
        return self.seal_success


class GenerationManager:
    def __init__(
        self,
        inspector: ArchitectureInspector | None = None,
        btrfs: Btrfs | None = None,
        transaction_factory=None,
        active_var: Path = Path("/var"),
        command_runner=run_command,
        package_lock_factory=package_state_locks,
        grub_cfg: Path = Path("/boot/grub/grub.cfg"),
        grub_env: Path = Path("/boot/grub/grubenv"),
        syncpoint_factory=Syncpoint,
        health_store: HealthStore | None = None,
        capability_probe=None,
    ):
        self.inspector = inspector or ArchitectureInspector()
        self.btrfs = btrfs or Btrfs()
        self.transaction_factory = transaction_factory or TransactionMount
        self.active_var = active_var
        self.command_runner = command_runner
        self.package_lock_factory = package_lock_factory
        self.grub_cfg = Path(grub_cfg)
        self.grub_env = Path(grub_env)
        self.syncpoint_factory = syncpoint_factory
        self.health_store = health_store or HealthStore()
        self.capability_probe = capability_probe or detect_boot_count_capability

    @staticmethod
    def _stores(top: Path):
        roots = top / "@immutable-generations"
        states = top / "@immutable-state"
        if not roots.is_dir():
            raise ArchitectureError(f"missing Btrfs store: {roots}")
        if not states.is_dir():
            raise ArchitectureError(f"missing Btrfs store: {states}")
        return roots, states

    @staticmethod
    def _pending_generation_mounted(info, root_store: Path, state_store: Path, btrfs):
        root_names = set(generation_directories(root_store))
        state_names = set(generation_directories(state_store))
        if root_names != state_names:
            raise ArchitectureError("generation stores are inconsistent")

        pending = []
        for name in sorted(root_names, key=generation_number):
            root_ro = btrfs.property_readonly(root_store / name)
            state_ro = btrfs.property_readonly(state_store / name)
            syncpoint = Syncpoint(root_store.parent, name, btrfs)
            phase = syncpoint.phase() if syncpoint.path.exists() or syncpoint.path.is_symlink() else None
            if name == info.current and not root_ro:
                raise ArchitectureError("active generation is unexpectedly writable")
            if phase == "deleting":
                raise ArchitectureError(
                    f"generation {name} has an interrupted deletion; run gen-delete or "
                    "gen-clean recovery before seal or discard"
                )
            if not root_ro or phase == "publishing":
                if state_ro:
                    raise ArchitectureError(f"pending STATE is read-only: {name}")
                pending.append(name)

        if not pending:
            raise ArchitectureError("no pending generation exists; run create first")
        if len(pending) > 1:
            raise ArchitectureError("more than one pending generation exists")
        name = pending[0]
        syncpoint = Syncpoint(root_store.parent, name, btrfs)
        if syncpoint.path.exists() or syncpoint.path.is_symlink():
            syncpoint.validate_pair(root_store / name, state_store / name,
                                    allow_restoring=True)
            phase = syncpoint.phase()
            if phase == "deleting":
                raise ArchitectureError(
                    f"generation {name} has an interrupted deletion; run gen-delete or "
                    "gen-clean recovery before seal or discard"
                )
            if phase == "committed":
                raise ArchitectureError(
                    f"generation {name} has a committed syncpoint but is writable; "
                    "inspect it administratively"
                )
        return pending[0]

    def pending_generation(self, info) -> str:
        """Resolve the sole writable non-active generation, without mutating it."""

        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")
        with self.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            root_store, state_store = self._stores(top)
            return self._pending_generation_mounted(info, root_store, state_store, self.btrfs)

    def config_edit(self, info: ArchitectureInfo):
        """Edit only a ready, writable pending generation under the CLI lock."""

        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")
        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            roots, states = self._stores(top)
            name = self._pending_generation_mounted(info, roots, states, self.btrfs)
            root, state = roots / name, states / name
            if (name == info.current or self.btrfs.property_readonly(root)
                    or self.btrfs.property_readonly(state)):
                raise ArchitectureError("configuration editing requires a writable pending generation")
            layout = inspect_state_layout(state)
            if not layout.is_v2:
                raise ArchitectureError(f"pending STATE is not STATE v2: {name}")
            syncpoint = self.syncpoint_factory(top, name, self.btrfs)
            data = syncpoint.validate_pair(root, state)
            if data["phase"] != "ready":
                raise ArchitectureError(
                    f"pending generation {name} is not ready for configuration editing; "
                    "retry seal or perform recovery first"
                )
            syncpoint.validate(info.current, roots / info.current,
                               states / info.current, root, state)
            return name, edit_pending_config(state)

    def list_records(self, info: ArchitectureInfo):
        with self.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            root_store, state_store = self._stores(top)
            root_names = set(generation_directories(root_store))
            state_names = set(generation_directories(state_store))
            records = []
            for name in sorted(root_names | state_names, key=lambda value: int(value[4:])):
                root_path = root_store / name
                state_path = state_store / name
                root_exists = name in root_names
                state_exists = name in state_names
                root_ro = self.btrfs.property_readonly(root_path) if root_exists else None
                state_ro = self.btrfs.property_readonly(state_path) if state_exists else None
                records.append(
                    GenerationRecord(
                        name=name,
                        root_exists=root_exists,
                        state_exists=state_exists,
                        root_readonly=root_ro,
                        state_readonly=state_ro,
                        current=name == info.current,
                    )
                )
            return records

    def default_state(self, info: ArchitectureInfo) -> DefaultState:
        with self.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            root_store, state_store = self._stores(top)
            root_names = set(generation_directories(root_store))
            state_names = set(generation_directories(state_store))
            if root_names != state_names:
                raise ArchitectureError("generation stores are inconsistent")
            state = read_default_state(self.command_runner, self.grub_cfg, self.grub_env)
            validate_default_generation(state, root_names)
            return state

    def health_diagnostic(self, info: ArchitectureInfo) -> dict:
        """Return identity-bound last-boot status without mutating GRUB state."""
        with self.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            roots, states = self._stores(top)
            root_path, state_path = roots / info.current, states / info.current
            root_uuid = self.btrfs.subvolume_uuid(root_path)
            state_uuid = self.btrfs.subvolume_uuid(state_path)
            identity = self.health_store.read_generation(info.current)
            if (identity.root_uuid, identity.state_uuid) != (root_uuid, state_uuid):
                raise ArchitectureError("active generation identity differs from health catalog")
            self.health_store.validate_root_identity(root_path, identity)
            result = self.health_store.read_boot_result(root_uuid)
            episode = self.health_store.read_episode()
            confirmed = self.health_store.is_confirmed(root_uuid)
        capability = self.capability_probe(
            info.root_device,
            command_runner=self.command_runner,
            grub_env=self.grub_env,
        )
        attempts_remaining = None
        attempts_error = None
        if episode is not None:
            try:
                attempts_remaining = health_attempts_remaining(
                    self.command_runner, self.grub_env, episode
                )
            except Exception as exc:
                attempts_error = str(exc)
        try:
            current_boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(
                encoding="ascii"
            ).strip().lower()
        except OSError:
            current_boot_id = None
        return {
            "root_uuid": root_uuid,
            "state_uuid": state_uuid,
            "confirmed": confirmed,
            "result": result,
            "result_is_current_boot": bool(
                result and current_boot_id and result.get("boot_id") == current_boot_id
            ),
            "episode": episode,
            "capability": capability,
            "attempts_remaining": attempts_remaining,
            "attempts_error": attempts_error,
        }

    def _default_state_mounted(self, root_names):
        state = read_default_state(self.command_runner, self.grub_cfg, self.grub_env)
        validate_default_generation(state, root_names)
        return state

    @staticmethod
    def _config_path(state_store: Path, generation: str) -> Path:
        return state_store / generation / "etc/synex-immutable/config"

    def _validate_health_config(self, root_path: Path, state_path: Path):
        config = load_config(state_path / "etc/synex-immutable/config")
        validate_required_services_in_target(
            root_path, config.required_services, state_etc=state_path / "etc"
        )
        return config

    def _pending_identity(self, root_store: Path, state_store: Path, generation: str,
                          source_generation: str) -> GenerationIdentity:
        root_path = root_store / generation
        state_path = state_store / generation
        root_uuid = self.btrfs.subvolume_uuid(root_path)
        state_uuid = self.btrfs.subvolume_uuid(state_path)
        metadata_path = self.health_store.generation_path(generation)
        if metadata_path.exists() or metadata_path.is_symlink():
            if metadata_path.is_symlink():
                raise ArchitectureError(f"generation metadata is a symlink: {metadata_path}")
            previous = self.health_store.read_generation(generation)
            if (previous.root_uuid, previous.state_uuid) != (root_uuid, state_uuid):
                raise ArchitectureError(
                    f"stale health identity exists for reused generation name {generation}; "
                    "run administrative health metadata cleanup before create"
                )
        origin_root_path, origin_state_path = root_store / source_generation, state_store / source_generation
        origin_generation = None
        origin_root_uuid = origin_state_uuid = None
        source_catalog = self.health_store.generation_path(source_generation)
        if source_catalog.exists() or source_catalog.is_symlink():
            source = self.health_store.read_generation(source_generation)
            actual_source = (self.btrfs.subvolume_uuid(origin_root_path),
                             self.btrfs.subvolume_uuid(origin_state_path))
            if (source.root_uuid, source.state_uuid) != actual_source:
                raise ArchitectureError("SOURCE health identity does not match the actual subvolumes")
            self.health_store.validate_root_identity(origin_root_path, source)
            if self.health_store.is_confirmed(source.root_uuid):
                origin_generation = source_generation
                origin_root_uuid, origin_state_uuid = actual_source
        identity = GenerationIdentity(
            generation, root_uuid, state_uuid,
            origin_generation, origin_root_uuid, origin_state_uuid,
        ).validate()
        self._created_identity = identity
        self.health_store.write_generation(identity)
        self.health_store.write_root_identity(root_path, root_uuid, state_uuid)
        return identity

    def _reconcile_pending_health_identity(self, root_path, state_path, target):
        """Recover the catalog after a validated syncpoint reconstructs a pending pair."""
        path = self.health_store.generation_path(target)
        if not path.exists() and not path.is_symlink():
            return
        identity = self.health_store.read_generation(target)
        actual = (self.btrfs.subvolume_uuid(root_path), self.btrfs.subvolume_uuid(state_path))
        if actual == (identity.root_uuid, identity.state_uuid):
            self.health_store.validate_root_identity(root_path, identity)
            return
        if self.btrfs.property_readonly(root_path) or self.btrfs.property_readonly(state_path):
            raise ArchitectureError("identity reconciliation is restricted to writable pending pairs")
        if self.health_store.is_confirmed(identity.root_uuid) or self.health_store.is_confirmed(actual[0]):
            raise ArchitectureError("confirmed identity cannot be rebound to a pending pair")
        episode = self.health_store.read_episode()
        if episode is not None and target in (episode.candidate_generation, episode.origin_generation):
            raise ArchitectureError("pending identity is still referenced by a health episode")
        updated = replace(identity, root_uuid=actual[0], state_uuid=actual[1])
        # Either identity marker is acceptable only here: the caller already
        # proved the current pair against the durable syncpoint.
        try:
            self.health_store.validate_root_identity(root_path, identity, require_pair=False)
        except ArchitectureError:
            self.health_store.validate_root_identity(root_path, updated, require_pair=False)
        self.health_store.write_root_identity(root_path, *actual)
        self.health_store.write_generation(updated, replace_existing=True)

    def _clear_health_episode(self, episode):
        env = read_health_environment(self.command_runner, self.grub_env)
        if env["synex_health_episode"] not in (None, episode.episode_id):
            raise ArchitectureError("GRUB health state belongs to another episode")
        if env["synex_health_recovery"] not in (None, episode.episode_id):
            raise ArchitectureError("GRUB recovery marker belongs to another episode")
        write_health_environment(self.command_runner, self.grub_env, {})
        self.health_store.write_episode(None)

    def _prepare_health_activation(self, info, root_store, state_store, target, config):
        """Persist a trial episode only for an eligible effective DEFAULT."""
        previous = self.health_store.read_episode()
        pinned = read_grubenv_default(self.command_runner, self.grub_env)
        if pinned is not None:
            if pinned != target:
                return previous, None
        else:
            sealed = [
                name for name in generation_directories(root_store)
                if self.btrfs.property_readonly(root_store / name)
            ]
            if not sealed or max(sealed, key=generation_number) != target:
                return previous, None

        if previous is not None and previous.candidate_generation != target:
            # A new effective DEFAULT cancels the preceding activation. In
            # recovery-pending the selected origin can still consolidate.
            if previous.phase == "recovery-pending" and target == previous.origin_generation:
                return previous, None
            self._clear_health_episode(previous)

        root_path, state_path = root_store / target, state_store / target
        catalog = self.health_store.generation_path(target)
        if catalog.is_symlink():
            raise ArchitectureError(f"generation health catalog is a symlink: {catalog}")
        if not catalog.exists():
            return previous, None
        identity = self.health_store.read_generation(target)
        actual = (
            self.btrfs.subvolume_uuid(root_path),
            self.btrfs.subvolume_uuid(state_path),
        )
        if actual != (identity.root_uuid, identity.state_uuid):
            raise ArchitectureError(f"health identity does not match sealed generation {target}")
        if not self.btrfs.property_readonly(root_path) or self.btrfs.property_readonly(state_path):
            raise ArchitectureError(f"health candidate is not a sealed ROOT / writable STATE pair: {target}")
        self.health_store.validate_root_identity(root_path, identity)
        if identity.origin_generation is None:
            logging.getLogger(__name__).warning("%s: no confirmed SOURCE; Verification only", target)
            return previous, None
        origin = identity.origin_generation
        origin_root, origin_state = root_store / origin, state_store / origin
        if not origin_root.is_dir() or not origin_state.is_dir():
            return previous, None
        origin_uuids = (
            self.btrfs.subvolume_uuid(origin_root),
            self.btrfs.subvolume_uuid(origin_state),
        )
        if origin_uuids != (identity.origin_root_uuid, identity.origin_state_uuid):
            raise ArchitectureError(f"recorded source identity changed for {target}")
        source_identity = self.health_store.read_generation(origin)
        if (source_identity.root_uuid, source_identity.state_uuid) != origin_uuids:
            raise ArchitectureError(f"source health catalog does not match {origin}")
        self.health_store.validate_root_identity(origin_root, source_identity)
        if not self.btrfs.property_readonly(origin_root) or self.btrfs.property_readonly(origin_state):
            return previous, None
        if not self.health_store.is_confirmed(identity.origin_root_uuid):
            return previous, None
        if not (origin_root / "boot").is_dir() or not any(
            kernel.is_file() and not kernel.is_symlink() and kernel.stat().st_size > 0
            and (initrd := kernel.with_name("initrd.img-" + kernel.name[len("vmlinuz-"):])).is_file()
            and not initrd.is_symlink() and initrd.stat().st_size > 0
            for kernel in (origin_root / "boot").glob("vmlinuz-*")
        ):
            logging.getLogger(__name__).warning("%s: recorded SOURCE has no bootable kernel/initrd pair; Verification only", target)
            return previous, None
        if self.health_store.is_confirmed(identity.root_uuid):
            return previous, None
        capability = self.capability_probe(
            info.root_device,
            command_runner=self.command_runner,
            grub_env=self.grub_env,
        )
        if not capability.supported:
            logging.getLogger(__name__).warning("%s: Verification only: %s", target, capability.reason)
            return previous, None
        required_counter_bytes = config.boot_attempts + len("synex_health_budget=\n")
        if capability.free_bytes is None or required_counter_bytes > capability.free_bytes:
            logging.getLogger(__name__).warning("%s: Verification only: attempt budget cannot fit the validated GRUB backend", target)
            return previous, None
        active_episode = self.health_store.read_episode()
        if active_episode is not None:
            same = (
                active_episode.candidate_generation == target
                and active_episode.candidate_root_uuid == identity.root_uuid
                and active_episode.candidate_state_uuid == identity.state_uuid
            )
            if same and active_episode.phase == "armed":
                return previous, None
            if not (active_episode.phase == "recovery-pending" and active_episode.candidate_generation == target):
                raise ArchitectureError(
                    "another health episode still protects generations; resolve it before arming a new one"
                )
        episode = HealthEpisode(
            episode_id=str(uuid.uuid4()),
            candidate_generation=target,
            candidate_root_uuid=identity.root_uuid,
            candidate_state_uuid=identity.state_uuid,
            origin_generation=origin,
            origin_root_uuid=identity.origin_root_uuid,
            origin_state_uuid=identity.origin_state_uuid,
            attempts=config.boot_attempts,
        )
        self.health_store.write_episode(episode)
        write_health_environment(self.command_runner, self.grub_env, {
            "synex_health_episode": episode.episode_id,
            "synex_health_budget": "1" * episode.attempts,
        })
        self.command_runner(["sync"])
        return previous, episode

    def _health_protected_generations(self, root_store: Path, state_store: Path) -> set[str]:
        episode = self.health_store.read_episode()
        if episode is None:
            return set()
        expected = {
            episode.candidate_generation: (episode.candidate_root_uuid, episode.candidate_state_uuid),
            episode.origin_generation: (episode.origin_root_uuid, episode.origin_state_uuid),
        }
        protected = set()
        for generation, uuids in expected.items():
            root_path, state_path = root_store / generation, state_store / generation
            if not root_path.exists() or not state_path.exists():
                raise ArchitectureError(
                    f"health episode references a missing generation: {generation}"
                )
            actual = (self.btrfs.subvolume_uuid(root_path), self.btrfs.subvolume_uuid(state_path))
            if actual != uuids:
                raise ArchitectureError(
                    f"health episode identity no longer matches {generation}; administrative review required"
                )
            protected.add(generation)
        return protected

    def _cleanup_health_metadata_orphans(self, root_store: Path, state_store: Path):
        directory = self.health_store.path / "generations"
        if not directory.exists():
            return
        if directory.is_symlink() or not directory.is_dir():
            raise ArchitectureError("health generation catalog is not a regular directory")
        episode = self.health_store.read_episode()
        protected = set()
        if episode is not None:
            protected.update((episode.candidate_generation, episode.origin_generation))
        for path in sorted(directory.glob("gen-[0-9][0-9][0-9][0-9].conf")):
            generation = path.name[:-5]
            if generation in protected:
                continue
            if (root_store / generation).exists() or (state_store / generation).exists():
                continue
            identity = self.health_store.read_generation(generation)
            self.health_store.forget_generation(
                generation, identity.root_uuid, identity.state_uuid
            )

    def _retention_mounted(
        self,
        info: ArchitectureInfo,
        top: Path,
        *,
        config_generation: str,
        just_sealed: str | None = None,
    ) -> RetentionResult:
        root_store, state_store = self._stores(top)
        self._recover_deleting_syncpoints(info, top, root_store, state_store)
        root_names = set(generation_directories(root_store))
        state_names = set(generation_directories(state_store))
        if root_names != state_names:
            raise ArchitectureError("generation stores are inconsistent")
        self._cleanup_deleted_syncpoint_orphans(top, root_store, state_store, root_names)
        self._cleanup_health_metadata_orphans(root_store, state_store)
        if config_generation not in state_names:
            raise ArchitectureError(f"configuration generation does not exist: {config_generation}")

        config = load_config(self._config_path(state_store, config_generation))
        default_state = self._default_state_mounted(root_names)
        properties = {
            name: (
                self.btrfs.property_readonly(root_store / name),
                self.btrfs.property_readonly(state_store / name),
            )
            for name in sorted(root_names, key=generation_number)
        }
        bootable = [
            name for name in sorted(root_names, key=generation_number)
            if properties[name] == (True, False)
        ]
        protected_set = {info.current, default_state.generation}
        protected_set.update(self._health_protected_generations(root_store, state_store))
        if just_sealed is not None:
            protected_set.add(just_sealed)
        protected = tuple(name for name in bootable if name in protected_set)
        candidates = [name for name in bootable if name not in protected_set]
        delete_count = max(0, len(bootable) - config.keep_generations)
        targets = candidates[:delete_count]

        if targets:
            if active_transaction_mounts(runner=self.command_runner):
                raise ArchitectureError("transaction mounts are still active")
            self._validate_deletion_syncpoints(root_store, state_store, targets)
            deleted = tuple(
                self._delete_sealed_targets(info, root_store, state_store, targets)
            )
        else:
            deleted = ()

        retained = len(bootable) - len(deleted)
        return RetentionResult(
            policy=config.keep_generations,
            deleted=deleted,
            bootable_retained=retained,
            target_reached=retained <= config.keep_generations,
            protected=protected,
        )

    def _validate_deletion_syncpoints(self, root_store: Path, state_store: Path,
                                      targets):
        for target in targets:
            syncpoint = self.syncpoint_factory(root_store.parent, target, self.btrfs)
            if syncpoint.path.exists() or syncpoint.path.is_symlink():
                syncpoint.validate_for_removal(
                    root_store / target, state_store / target, {"committed"}
                )

    def _recover_deleting_syncpoints(self, info, top: Path, root_store: Path,
                                     state_store: Path):
        store = top / "@immutable-syncpoints"
        if not store.exists() and not store.is_symlink():
            return
        if store.is_symlink() or not store.is_dir():
            raise ArchitectureError("syncpoint store is not a regular directory")
        pinned = None
        for path in sorted(store.iterdir()):
            if path.is_symlink() or not path.is_dir():
                raise ArchitectureError(f"invalid syncpoint path: {path}")
            syncpoint = Syncpoint(top, path.name, self.btrfs)
            if syncpoint.phase() != "deleting":
                continue
            if pinned is None:
                pinned = read_grubenv_default(self.command_runner, self.grub_env)
            generation = path.name
            if generation == info.current:
                raise ArchitectureError(f"refusing interrupted deletion recovery of ACTIVE {generation}")
            if pinned == f"synex-{generation}":
                raise ArchitectureError(
                    f"refusing deletion recovery of DEFAULT {generation}; change DEFAULT first"
                )
            root_path, state_path = root_store / generation, state_store / generation
            syncpoint.validate_remaining_subvolumes(root_path, state_path)
            if root_path.exists():
                self.btrfs.set_readonly(root_path, False)
            try:
                self.command_runner(["update-grub"])
                self._validate_generation_unpublished(generation)
            except Exception as exc:
                raise ArchitectureError(
                    f"deletion recovery for {generation} is blocked because GRUB "
                    f"publication is uncertain: {exc}"
                ) from exc
            for subvolume in (root_path, state_path):
                if subvolume.exists():
                    self.btrfs.delete_subvolume(subvolume)
            syncpoint.remove()

    def _cleanup_deleted_syncpoint_orphans(self, top: Path, root_store: Path,
                                           state_store: Path, existing):
        store = top / "@immutable-syncpoints"
        if not store.exists() and not store.is_symlink():
            return
        if store.is_symlink() or not store.is_dir():
            raise ArchitectureError("syncpoint store is not a regular directory")
        for path in store.iterdir():
            if path.name in existing:
                continue
            if not path.is_dir() or path.is_symlink():
                raise ArchitectureError(f"invalid orphan syncpoint path: {path}")
            Syncpoint.cleanup_deleted_orphan(
                top, path.name, self.btrfs, root_store, state_store
            )

    def set_default(self, info: ArchitectureInfo, selector: str) -> DefaultState:
        if selector != "auto" and (not isinstance(selector, str) or len(selector) != 4 or not selector.isdigit()):
            raise UsageError("default selector must be NNNN or auto")

        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            root_store, state_store = self._stores(top)
            root_names = set(generation_directories(root_store))
            state_names = set(generation_directories(state_store))
            if root_names != state_names:
                raise ArchitectureError("generation stores are inconsistent")
            available = root_names
            previous_generation = read_grubenv_default(self.command_runner, self.grub_env)
            previous_state = read_default_state(
                self.command_runner, self.grub_cfg, self.grub_env
            )
            previous_episode = self.health_store.read_episode()
            previous_health_env = read_health_environment(self.command_runner, self.grub_env)
            episode_mutated = False
            if selector == "auto":
                target = None
            else:
                target = format_generation(int(selector))
                if target not in available:
                    raise ArchitectureError(f"generation does not exist: {target}")
                root_path = root_store / target
                state_path = state_store / target
                if not self.btrfs.property_readonly(root_path):
                    raise UsageError(f"refusing to select pending generation: {target}")
                if self.btrfs.property_readonly(state_path):
                    raise ArchitectureError(f"generation state is not writable: {target}")

            self.command_runner(["update-grub"])
            grub_cfg = self.grub_cfg
            if grub_cfg.is_symlink() or not grub_cfg.is_file():
                raise ArchitectureError(f"GRUB configuration is not a regular file: {grub_cfg}")
            self.command_runner(["grub-script-check", str(grub_cfg)])
            entries = grub_entries(grub_cfg)
            if not entries:
                raise ArchitectureError("GRUB contains no bootable Synex Immutable generation")
            if target is not None:
                if not grub_entry_matches(grub_cfg, target, stable_id=True):
                    raise SynexError(
                        f"GRUB does not contain the published stable entry for {target}"
                    )
            else:
                target = entries[0].generation
                if target not in available:
                    raise ArchitectureError(f"GRUB default generation does not exist: {target}")
                if not self.btrfs.property_readonly(root_store / target):
                    raise ArchitectureError(f"GRUB default generation is not sealed: {target}")
                if self.btrfs.property_readonly(state_store / target):
                    raise ArchitectureError(f"GRUB default generation STATE is not writable: {target}")

            try:
                if selector == "auto":
                    unset_grub_default(self.command_runner, self.grub_env)
                else:
                    set_grub_default(self.command_runner, self.grub_env, target)
                verified_env = read_default_state(
                    self.command_runner, self.grub_cfg, self.grub_env
                )
                if selector == "auto":
                    if verified_env.mode != "auto" or verified_env.generation != target:
                        raise SynexError("could not verify automatic GRUB default")
                elif verified_env.mode != "pinned" or verified_env.generation != target:
                    raise SynexError(f"could not verify GRUB default: {target}")
                changed = (
                    previous_state.mode != verified_env.mode
                    or previous_state.generation != verified_env.generation
                )
                if changed:
                    if previous_episode is not None:
                        recovery_still_selected = (
                            previous_episode.phase == "recovery-pending"
                            and target == previous_episode.origin_generation
                        )
                        same_armed_candidate = (
                            previous_episode.phase == "armed"
                            and target == previous_episode.candidate_generation
                        )
                        if not recovery_still_selected and not same_armed_candidate:
                            episode_mutated = True
                            self._clear_health_episode(previous_episode)
                    config = load_config(self._config_path(state_store, target))
                    # Treat failures during activation as possible partial writes.
                    episode_mutated = True
                    _previous, episode = self._prepare_health_activation(
                        info, root_store, state_store, target, config
                    )
                    episode_mutated = (
                        self.health_store.read_episode() != previous_episode
                        or read_health_environment(self.command_runner, self.grub_env) != previous_health_env
                    )
                    if episode_mutated:
                        self.command_runner(["update-grub"])
                        self.command_runner(["grub-script-check", str(self.grub_cfg)])
                        if not grub_entry_matches(self.grub_cfg, target, stable_id=True):
                            raise SynexError(
                                f"GRUB does not contain the stable entry for {target}"
                            )
                        if episode is not None and f"synex-health-{episode.episode_id}" not in read_text_file(self.grub_cfg):
                            raise SynexError(
                                f"GRUB did not publish the health dispatcher for {target}"
                            )
                return verified_env
            except Exception as exc:
                recovery_errors = []
                if episode_mutated:
                    try:
                        write_health_environment(self.command_runner, self.grub_env, previous_health_env)
                        self.health_store.write_episode(previous_episode)
                    except Exception as rollback_exc:
                        recovery_errors.append(f"could not restore the health episode: {rollback_exc}")
                try:
                    restore_grub_default(self.command_runner, self.grub_env, previous_generation)
                    restored = read_grubenv_default(self.command_runner, self.grub_env)
                    if restored != previous_generation:
                        raise SynexError("restored GRUB default does not match the previous value")
                except Exception as rollback_exc:
                    recovery_errors.append(f"could not restore the previous GRUB default: {rollback_exc}")
                if episode_mutated:
                    try:
                        self.command_runner(["update-grub"])
                        self.command_runner(["grub-script-check", str(self.grub_cfg)])
                    except Exception as rollback_exc:
                        recovery_errors.append(f"could not restore the previous GRUB publication: {rollback_exc}")
                if recovery_errors:
                    raise SynexError(
                        f"gen-default failed: {exc}; rollback failed: {'; '.join(recovery_errors)}"
                    ) from exc
                raise SynexError(f"gen-default failed: {exc}; previous default restored") from exc

    @staticmethod
    def _assert_consistent(record: GenerationRecord):
        if not record.root_exists or not record.state_exists:
            missing = []
            if not record.root_exists:
                missing.append("root")
            if not record.state_exists:
                missing.append("state")
            raise ArchitectureError(f"{record.name} is inconsistent: missing {', '.join(missing)}")

    def create(self, info: ArchitectureInfo):
        try:
            with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
                self._created_root = None
                self._created_state = None
                self._created_syncpoint = None
                self._created_identity = None
                try:
                    return self._create_mounted(info, top)
                except Exception as exc:
                    cleanup_errors = []
                    if self._created_state is not None:
                        try:
                            self.btrfs.delete_subvolume(self._created_state)
                        except Exception as cleanup_exc:
                            cleanup_errors.append(str(cleanup_exc))
                    if self._created_root is not None:
                        try:
                            self.btrfs.delete_subvolume(self._created_root)
                        except Exception as cleanup_exc:
                            cleanup_errors.append(str(cleanup_exc))
                    if self._created_syncpoint is not None and not cleanup_errors:
                        try:
                            self._created_syncpoint.remove()
                        except Exception as cleanup_exc:
                            cleanup_errors.append(str(cleanup_exc))
                    if self._created_identity is not None and not cleanup_errors:
                        try:
                            metadata = self.health_store.generation_path(
                                self._created_identity.generation
                            )
                            if metadata.exists() and not metadata.is_symlink():
                                self.health_store.forget_generation(
                                    self._created_identity.generation,
                                    self._created_identity.root_uuid,
                                    self._created_identity.state_uuid,
                                )
                        except Exception as cleanup_exc:
                            cleanup_errors.append(str(cleanup_exc))
                    if cleanup_errors:
                        raise SynexError(
                            f"create failed: {exc}; cleanup failed: {'; '.join(cleanup_errors)}"
                        ) from exc
                    raise
        except MountCleanupError:
            raise

    def _create_mounted(self, info: ArchitectureInfo, top: Path):
        current = info.current
        root_store, state_store = self._stores(top)
        self._recover_deleting_syncpoints(info, top, root_store, state_store)
        self._cleanup_health_metadata_orphans(root_store, state_store)
        root_names = set(generation_directories(root_store))
        state_names = set(generation_directories(state_store))
        if root_names != state_names:
            missing_root = sorted(state_names - root_names, key=lambda value: int(value[4:]))
            missing_state = sorted(root_names - state_names, key=lambda value: int(value[4:]))
            details = []
            if missing_root:
                details.append(f"without root: {', '.join(missing_root)}")
            if missing_state:
                details.append(f"without state: {', '.join(missing_state)}")
            raise ArchitectureError(
                "generation stores are inconsistent (" + "; ".join(details) + ")"
            )
        all_names = root_names | state_names
        pending = []
        for name in all_names:
            if name != current and not self.btrfs.property_readonly(root_store / name):
                pending.append(name)
        if pending:
            raise ArchitectureError(
                "a pending generation already exists: " + ", ".join(sorted(pending, key=lambda value: int(value[4:])))
            )
        current_root = root_store / current
        current_state = state_store / current
        if current not in root_names:
            raise ArchitectureError(f"current root generation does not exist: {current}")
        if not self.btrfs.property_readonly(current_root):
            raise ArchitectureError(f"current root generation is not sealed: {current}")
        if current not in state_names:
            raise ArchitectureError(f"current state generation does not exist: {current}")
        if self.btrfs.property_readonly(current_state):
            raise ArchitectureError(f"current state generation is not writable: {current}")

        current_fstab = current_state / "etc" / "fstab"
        if current_fstab.is_symlink() or not current_fstab.is_file():
            raise ArchitectureError(f"current fstab is not a regular file: {current_fstab}")
        current_fstab_before = read_text_file(current_fstab)

        next_name = next_generation_name(all_names)
        next_root = root_store / next_name
        next_state = state_store / next_name
        Syncpoint.cleanup_deleted_orphan(top, next_name, self.btrfs, root_store, state_store)
        if next_root.exists() or next_state.exists():
            raise ArchitectureError(f"refusing to overwrite existing generation: {next_name}")

        self.btrfs.snapshot(current_root, next_root)
        self._created_root = next_root
        if self.btrfs.property_readonly(next_root):
            raise ArchitectureError(f"new root generation unexpectedly started read-only: {next_name}")

        self.btrfs.snapshot(current_state, next_state)
        self._created_state = next_state
        if self.btrfs.property_readonly(next_state):
            raise ArchitectureError(f"new state generation unexpectedly read-only: {next_name}")
        self._created_identity = self._pending_identity(
            root_store, state_store, next_name, current
        )
        current_layout = inspect_state_layout(current_state)
        if current_layout.version == "v1":
            with self.package_lock_factory():
                initialize_state_v2(next_state, self.active_var)
        else:
            initialize_state_v2(next_state, self.active_var)

        syncpoint = self.syncpoint_factory(top, next_name, self.btrfs)
        self._created_syncpoint = syncpoint
        syncpoint.create(current_root, current_state, next_root, next_state, current)

        target_fstab = next_state / "etc" / "fstab"
        if target_fstab.is_symlink() or not target_fstab.is_file():
            raise ArchitectureError(f"new state fstab is not a regular file: {target_fstab}")
        original_target_fstab = read_text_file(target_fstab)
        updated_target_fstab = modify_root_subvolume(original_target_fstab, current, next_name)
        target_fstab.write_text(updated_target_fstab, encoding="utf-8")
        if read_text_file(target_fstab) != updated_target_fstab:
            raise SynexError(f"could not verify updated fstab: {target_fstab}")
        root_entry(read_text_file(target_fstab), next_name)

        if read_text_file(current_fstab) != current_fstab_before:
            raise SynexError("current generation fstab changed unexpectedly")
        if not self.btrfs.property_readonly(current_root):
            raise ArchitectureError("current root generation changed readonly state")
        if self.btrfs.property_readonly(next_root):
            raise ArchitectureError("new root generation is not writable")
        if self.btrfs.property_readonly(next_state):
            raise ArchitectureError("new state generation is not writable")

        # Transfer the paths to the caller's cleanup scope only after all
        # operations succeeded.  The caller keeps the mount alive on failure.
        self._created_root = None
        self._created_state = None
        self._created_syncpoint = None
        self._created_identity = None
        return next_name

    def seal(self, info: ArchitectureInfo, target: str):
        """Synchronize /etc before the existing seal validations and publication."""
        from .generations import validate_generation_name

        validate_generation_name(target)
        if target == info.current:
            raise UsageError("refusing to seal the active generation")
        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")

        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            syncpoint = self.syncpoint_factory(top, target, self.btrfs)
            roots, states = self._stores(top)
            root_path, state_path = roots / target, states / target
            origin_root, origin_state = roots / info.current, states / info.current
            if target not in generation_directories(roots) or not root_path.is_dir():
                raise ArchitectureError(f"target root generation does not exist: {target}")
            if target not in generation_directories(states) or not state_path.is_dir():
                raise ArchitectureError(f"target state generation does not exist: {target}")
            has_syncpoint = syncpoint.path.exists() or syncpoint.path.is_symlink()
            phase = syncpoint.phase() if has_syncpoint else None
            if self.btrfs.property_readonly(root_path) and phase != "publishing":
                raise UsageError(f"generation is already sealed: {target}")
            if self.btrfs.property_readonly(state_path):
                raise ArchitectureError(f"target state generation is not writable: {target}")
            if has_syncpoint:
                syncpoint.validate_origin(info.current, origin_root, origin_state)
                syncpoint.validate_pair(root_path, state_path, allow_restoring=True)
                if phase == "deleting":
                    raise ArchitectureError(
                        f"generation {target} has an interrupted deletion; "
                        "run gen-delete or gen-clean recovery first"
                    )
                if phase == "publishing":
                    self._recover_interrupted_publication(syncpoint, root_path, target)
                elif phase == "committed":
                    raise ArchitectureError(
                        f"generation {target} has a committed syncpoint but remains pending; "
                        "inspect the generation and GRUB administratively"
                    )
                if syncpoint.phase() in ("applying", "restoring"):
                    syncpoint.restore(root_path, state_path)
            syncpoint.validate(info.current, origin_root, origin_state, root_path, state_path)
            self._reconcile_pending_health_identity(root_path, state_path, target)
            syncpoint.capture_source(origin_state)
            try:
                plan = MergePlan(syncpoint.path / "base/etc", syncpoint.path / "source/etc",
                                 state_path / "etc", info.current, target)
            except Exception as exc:
                try:
                    syncpoint.clear_source()
                except Exception as cleanup:
                    raise SynexError(
                        f"/etc merge planning failed: {exc}; SOURCE snapshot cleanup failed: {cleanup}"
                    ) from exc
                raise
            syncpoint.begin_apply(root_path, state_path)
            try:
                plan.apply()
                self._validate_health_config(root_path, state_path)
                if plan.regenerate_initramfs:
                    with self.transaction_factory(info.root_device, target, state_path) as transaction:
                        transaction.run(["update-initramfs", "-u", "-k", "all"])
            except Exception as exc:
                try:
                    if syncpoint.phase() in ("applying", "restoring"):
                        syncpoint.restore(root_path, state_path)
                        syncpoint.validate_pair(root_path, state_path)
                        self._reconcile_pending_health_identity(root_path, state_path, target)
                except Exception as recovery:
                    raise SynexError(f"/etc synchronization failed: {exc}; recovery failed: {recovery}") from exc
                raise

        self._seal_committed = False
        try:
            return replace(self._seal_existing(info, target), sync_report=plan.report)
        except Exception as exc:
            if self._seal_committed:
                return SealResult(
                    seal_success=True,
                    retention_warning=f"post-seal cleanup failed: {exc}",
                    sync_report=plan.report,
                )
            try:
                with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
                    syncpoint = self.syncpoint_factory(top, target, self.btrfs)
                    phase = syncpoint.phase()
                    if phase == "publishing":
                        raise ArchitectureError(
                            "GRUB publication recovery is incomplete or uncertain; "
                            "syncpoint snapshots were preserved for administrative review"
                        )
                    if phase in ("applying", "restoring"):
                        root_path = top / "@immutable-generations" / target
                        state_path = top / "@immutable-state" / target
                        syncpoint.restore(root_path, state_path)
                        syncpoint.validate_pair(root_path, state_path)
                        self._reconcile_pending_health_identity(root_path, state_path, target)
            except Exception as recovery:
                raise SynexError(f"seal failed: {exc}; /etc recovery failed: {recovery}") from exc
            raise

    @staticmethod
    def _grub_publishes_generation(contents: str, generation: str) -> bool:
        return (
            f"menuentry 'Synex Immutable - {generation}'" in contents
            or f"rootflags=subvol=@immutable-generations/{generation}" in contents
        )

    def _validate_generation_unpublished(self, generation: str):
        grub_cfg = self.grub_cfg
        if grub_cfg.is_symlink() or not grub_cfg.is_file():
            raise ArchitectureError(f"GRUB configuration is not a regular file: {grub_cfg}")
        self.command_runner(["grub-script-check", str(grub_cfg)])
        contents = read_text_file(grub_cfg)
        if self._grub_publishes_generation(contents, generation):
            raise SynexError(f"GRUB still publishes generation {generation}")

    def _recover_interrupted_publication(self, syncpoint: Syncpoint,
                                         root_path: Path, generation: str):
        try:
            if self.btrfs.property_readonly(root_path):
                self.btrfs.set_readonly(root_path, False)
            episode = self.health_store.read_episode()
            if episode is not None and episode.candidate_generation == generation:
                identity = self.health_store.read_generation(generation)
                if episode.candidate_root_uuid != identity.root_uuid or self.health_store.is_confirmed(identity.root_uuid):
                    raise ArchitectureError("interrupted publication has an ambiguous health identity")
                self._clear_health_episode(episode)
            self.command_runner(["update-grub"])
            self._validate_generation_unpublished(generation)
            syncpoint.mark_unpublished()
        except Exception as exc:
            raise ArchitectureError(
                f"GRUB publication for {generation} remains uncertain; "
                f"syncpoint recovery snapshots are preserved for administrative review: {exc}"
            ) from exc

    def _seal_existing(self, info: ArchitectureInfo, target: str):
        from .generations import validate_generation_name

        validate_generation_name(target)
        if target == info.current:
            raise UsageError("refusing to seal the active generation")
        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")

        previous_episode = None
        armed_episode = None
        health_transition_started = False
        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            root_store, state_store = self._stores(top)
            root_path = root_store / target
            state_path = state_store / target
            if target not in generation_directories(root_store) or root_path.is_symlink():
                raise ArchitectureError(f"target root generation does not exist: {target}")
            if target not in generation_directories(state_store) or state_path.is_symlink():
                raise ArchitectureError(f"target state generation does not exist: {target}")

            root_ro = self.btrfs.property_readonly(root_path)
            state_ro = self.btrfs.property_readonly(state_path)
            if state_ro:
                raise ArchitectureError(f"target state generation is not writable: {target}")
            if root_ro:
                raise UsageError(f"generation is already sealed: {target}")

            layout = inspect_state_layout(state_path)
            if not layout.is_v2:
                missing = ", ".join(str(item) for item in state_v2_missing_paths(state_path))
                raise ArchitectureError(f"target STATE is not complete STATE v2: {missing}")

            config = self._validate_health_config(root_path, state_path)

            target_fstab = state_path / "etc" / "fstab"
            if target_fstab.is_symlink() or not target_fstab.is_file():
                raise ArchitectureError(f"target state fstab is not a regular file: {target_fstab}")
            root_entry(read_text_file(target_fstab), target)

            boot = root_path / "boot"
            if not boot.is_dir():
                raise ArchitectureError(f"target generation has no boot directory: {target}")
            kernel_versions = {
                path.name[len("vmlinuz-") :]
                for path in boot.iterdir()
                if path.is_file() and path.name.startswith("vmlinuz-") and len(path.name) > len("vmlinuz-")
            }
            initrd_versions = {
                path.name[len("initrd.img-") :]
                for path in boot.iterdir()
                if path.is_file()
                and path.name.startswith("initrd.img-")
                and len(path.name) > len("initrd.img-")
            }
            coherent_versions = kernel_versions & initrd_versions
            if not coherent_versions:
                raise ArchitectureError(f"target generation has no coherent kernel/initrd pair: {target}")

            if not (root_path / ".synex-state").is_dir():
                raise ArchitectureError(f"target generation has no /.synex-state mountpoint: {target}")
            if not (state_path / "etc").is_dir():
                raise ArchitectureError(f"target state generation has no etc directory: {target}")

            script = state_path / "etc/initramfs-tools/scripts/init-bottom/synex-immutable"
            if not script.is_file() or not os.access(script, os.X_OK):
                raise ArchitectureError("target STATE lacks an executable Synex Immutable initramfs script")
            self.command_runner(["sh", "-n", str(script)])
            if self.transaction_factory is not None:
                with self.transaction_factory(info.root_device, target, state_path) as transaction:
                    transaction.audit_dpkg()
            for version in coherent_versions:
                if not initramfs_contains_script(
                    boot / f"initrd.img-{version}", runner=self.command_runner
                ):
                    raise ArchitectureError(
                        f"initramfs for {version} lacks scripts/init-bottom/synex-immutable"
                    )

            self.syncpoint_factory(top, target, self.btrfs).mark_publishing()
            self.command_runner(["sync"])

            self.btrfs.set_readonly(root_path, True)
            try:
                if not self.btrfs.property_readonly(root_path):
                    raise SynexError(f"could not verify sealed root generation: {target}")
                if self.btrfs.property_readonly(state_path):
                    raise ArchitectureError(f"target state generation became read-only: {target}")

                previous_episode = self.health_store.read_episode()
                previous_health_env = read_health_environment(self.command_runner, self.grub_env)
                health_transition_started = True
                previous_episode, armed_episode = self._prepare_health_activation(
                    info, root_store, state_store, target, config
                )

                self.command_runner(["update-grub"])

                grub_cfg = self.grub_cfg
                if grub_cfg.is_symlink() or not grub_cfg.is_file():
                    raise ArchitectureError(
                        f"GRUB configuration is not a regular file: {grub_cfg}"
                    )

                self.command_runner(["grub-script-check", str(grub_cfg)])
                grub_contents = read_text_file(grub_cfg)
                expected_entry = f"menuentry 'Synex Immutable - {target}'"
                if expected_entry not in grub_contents:
                    raise SynexError(f"GRUB does not contain an entry for {target}")
                expected_rootflags = (
                    "rootflags=subvol="
                    f"@immutable-generations/{target}"
                )
                if expected_rootflags not in grub_contents:
                    raise SynexError(
                        f"GRUB entry for {target} does not contain the expected rootflags"
                    )
                if armed_episode is not None and f"synex-health-{armed_episode.episode_id}" not in grub_contents:
                    raise SynexError(
                        f"GRUB did not publish the protected health entry for {target}"
                    )
                self.syncpoint_factory(top, target, self.btrfs).mark_committed()
                self._seal_committed = True
            except Exception as exc:
                rollback_errors = []
                try:
                    self.btrfs.set_readonly(root_path, False)
                    if self.btrfs.property_readonly(root_path):
                        rollback_errors.append(
                            f"could not restore read-write root generation: {target}"
                        )
                except Exception as rollback_exc:
                    rollback_errors.append(str(rollback_exc))

                try:
                    if health_transition_started:
                        write_health_environment(self.command_runner, self.grub_env, previous_health_env)
                        self.health_store.write_episode(previous_episode)
                    self.command_runner(["update-grub"])
                    self._validate_generation_unpublished(target)
                    self.syncpoint_factory(top, target, self.btrfs).mark_unpublished()
                except Exception as rollback_exc:
                    rollback_errors.append(
                        f"could not confirm generation was unpublished in GRUB: {rollback_exc}"
                    )

                if rollback_errors:
                    raise SynexError(
                        f"seal failed: {exc}; rollback failed: "
                        + "; ".join(rollback_errors)
                    ) from exc
                raise SynexError(
                    f"seal failed: {exc}; generation restored to read-write"
                ) from exc

            cleanup_warning = None
            try:
                self.syncpoint_factory(top, target, self.btrfs).remove()
            except Exception as exc:
                cleanup_warning = f"syncpoint cleanup failed: {exc}"

            try:
                retention = self._retention_mounted(
                    info, top, config_generation=target, just_sealed=target
                )
            except Exception as exc:
                return SealResult(
                    seal_success=True,
                    retention_warning="; ".join(filter(None, (cleanup_warning, str(exc)))),
                )
            return SealResult(
                seal_success=True,
                retention_warning=cleanup_warning,
                retention_deleted=retention.deleted,
                retention_target_reached=retention.target_reached,
                retention_bootable_retained=retention.bootable_retained,
                retention_policy=retention.policy,
            )

    def discard(self, info: ArchitectureInfo, target: str):
        from .generations import validate_generation_name

        validate_generation_name(target)
        if target == info.current:
            raise UsageError("refusing to discard the active generation")
        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")
        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            root_store, state_store = self._stores(top)
            self._recover_deleting_syncpoints(info, top, root_store, state_store)
            root_names = set(generation_directories(root_store))
            state_names = set(generation_directories(state_store))
            if root_names != state_names:
                raise ArchitectureError("generation stores are inconsistent")
            if target not in root_names:
                raise ArchitectureError(f"generation does not exist: {target}")
            root_path = root_store / target
            state_path = state_store / target
            syncpoint = self.syncpoint_factory(top, target, self.btrfs)
            has_syncpoint = syncpoint.path.exists() or syncpoint.path.is_symlink()
            phase = syncpoint.phase() if has_syncpoint else None
            if has_syncpoint:
                syncpoint.validate_pair(root_path, state_path, allow_restoring=True)
                if phase == "deleting":
                    raise ArchitectureError(
                        f"generation {target} has an interrupted deletion; "
                        "run gen-delete or gen-clean recovery first"
                    )
                if phase == "publishing":
                    self._recover_interrupted_publication(syncpoint, root_path, target)
                    phase = syncpoint.phase()
            if self.btrfs.property_readonly(root_path):
                raise UsageError("refusing to discard a sealed generation")
            if self.btrfs.property_readonly(state_path):
                raise ArchitectureError("pending STATE is not writable")
            if has_syncpoint:
                if phase == "committed":
                    raise ArchitectureError(
                        f"refusing to discard {target}: its syncpoint is committed; "
                        "inspect the generation and GRUB administratively"
                    )
                syncpoint.validate_for_removal(
                    root_path, state_path, {"ready", "applying", "restoring"}
                )
            if target in self._health_protected_generations(root_store, state_store):
                raise ArchitectureError(
                    f"refusing to discard {target}: a health episode still requires this generation"
                )
            self.btrfs.delete_subvolume(state_path)
            self.btrfs.delete_subvolume(root_path)
            syncpoint.remove()
            self._cleanup_health_metadata_orphans(root_store, state_store)

    def _delete_sealed_targets(self, info, root_store, state_store, targets):
        """Atomically unpublish and delete one preflighted sealed batch."""

        targets = list(targets)
        if not targets:
            return []
        self._validate_deletion_syncpoints(root_store, state_store, targets)
        root_paths = [(target, root_store / target) for target in targets]
        deleting = set()
        try:
            for _target, root_path in root_paths:
                self.btrfs.set_readonly(root_path, False)
            for target, _root_path in root_paths:
                syncpoint = Syncpoint(root_store.parent, target, self.btrfs)
                if syncpoint.path.exists() or syncpoint.path.is_symlink():
                    syncpoint.mark_deleting()
                    deleting.add(target)
            self.command_runner(["update-grub"])
            grub_cfg = self.grub_cfg
            if grub_cfg.is_symlink() or not grub_cfg.is_file():
                raise ArchitectureError(
                    f"GRUB configuration is not a regular file: {grub_cfg}"
                )
            self.command_runner(["grub-script-check", str(grub_cfg)])
            grub_contents = read_text_file(grub_cfg)
            for target in targets:
                expected_entry = f"menuentry 'Synex Immutable - {target}'"
                expected_rootflags = (
                    "rootflags=subvol="
                    f"@immutable-generations/{target}"
                )
                if expected_entry in grub_contents or expected_rootflags in grub_contents:
                    raise SynexError(
                        f"GRUB still contains an entry for deleted generation: {target}"
                    )
            active_entry = f"menuentry 'Synex Immutable - {info.current}'"
            active_rootflags = (
                "rootflags=subvol="
                f"@immutable-generations/{info.current}"
            )
            if active_entry not in grub_contents or active_rootflags not in grub_contents:
                raise SynexError(
                    f"GRUB does not contain the active generation: {info.current}"
                )
        except Exception as exc:
            rollback_errors = []
            for target, _root_path in root_paths:
                syncpoint = Syncpoint(root_store.parent, target, self.btrfs)
                try:
                    if syncpoint.path.exists() and syncpoint.phase() == "deleting":
                        deleting.add(target)
                except Exception as phase_exc:
                    rollback_errors.append(f"could not inspect {target} syncpoint: {phase_exc}")
            if deleting:
                for target, root_path in root_paths:
                    if target in deleting:
                        continue
                    try:
                        self.btrfs.set_readonly(root_path, True)
                    except Exception as rollback_exc:
                        rollback_errors.append(f"{target}: {rollback_exc}")
                try:
                    self.command_runner(["update-grub"])
                    for target in deleting:
                        self._validate_generation_unpublished(target)
                except Exception as rollback_exc:
                    rollback_errors.append(
                        f"GRUB status remains uncertain for deletion recovery: {rollback_exc}"
                    )
                details = "; ".join(rollback_errors)
                raise SynexError(
                    f"gen-delete interrupted after GRUB unpublication began; "
                    f"deletion recovery references were preserved for {', '.join(sorted(deleting))}"
                    + (f"; recovery check failed: {details}" if details else "; retry gen-delete or gen-clean")
                ) from exc
            for target, root_path in root_paths:
                try:
                    self.btrfs.set_readonly(root_path, True)
                    if not self.btrfs.property_readonly(root_path):
                        rollback_errors.append(
                            f"could not restore sealed root generation: {target}"
                        )
                except Exception as rollback_exc:
                    rollback_errors.append(f"{target}: {rollback_exc}")
            try:
                self.command_runner(["update-grub"])
            except Exception as rollback_exc:
                rollback_errors.append(
                    f"could not regenerate GRUB after rollback: {rollback_exc}"
                )
            if rollback_errors:
                raise SynexError(
                    f"gen-delete failed before deletion: {exc}; rollback failed: "
                    + "; ".join(rollback_errors)
                ) from exc
            raise SynexError(
                f"gen-delete failed before deletion: {exc}; "
                "selected generations restored to sealed"
            ) from exc

        try:
            self.command_runner(["sync"])
            for target in targets:
                root_path = root_store / target
                state_path = state_store / target
                try:
                    self.btrfs.delete_subvolume(root_path)
                    self.btrfs.delete_subvolume(state_path)
                    residual = self.syncpoint_factory(root_store.parent, target, self.btrfs)
                    if residual.path.exists() or residual.path.is_symlink():
                        residual.remove()
                    self._cleanup_health_metadata_orphans(
                        root_store, state_store
                    )
                except Exception as exc:
                    recovery_error = None
                    try:
                        self.command_runner(["update-grub"])
                    except Exception as recovery_exc:
                        recovery_error = (
                            f"could not regenerate GRUB after partial deletion: "
                            f"{recovery_exc}"
                        )
                    message = f"gen-delete failed while deleting {target}: {exc}"
                    if recovery_error:
                        message += f"; {recovery_error}"
                    raise SynexError(message) from exc
        except SynexError:
            raise
        except Exception as exc:
            rollback_errors = []
            for target, root_path in root_paths:
                if root_path.exists():
                    try:
                        self.btrfs.set_readonly(root_path, True)
                        if not self.btrfs.property_readonly(root_path):
                            rollback_errors.append(
                                f"could not restore sealed root generation: {target}"
                            )
                    except Exception as rollback_exc:
                        rollback_errors.append(f"{target}: {rollback_exc}")
            try:
                self.command_runner(["update-grub"])
            except Exception as rollback_exc:
                rollback_errors.append(
                    f"could not regenerate GRUB after rollback: {rollback_exc}"
                )
            if rollback_errors:
                raise SynexError(
                    f"gen-delete failed before deletion: {exc}; rollback failed: "
                    + "; ".join(rollback_errors)
                ) from exc
            raise SynexError(
                f"gen-delete failed before deletion: {exc}; "
                "selected generations restored to sealed"
            ) from exc

        return targets

    def clean(self, info: ArchitectureInfo) -> RetentionResult:
        """Apply the active generation's retention policy as one batch."""

        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")
        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            return self._retention_mounted(
                info, top, config_generation=info.current
            )

    def delete_sealed(self, info: ArchitectureInfo, selector: str):
        """Delete selected sealed generations after removing them from GRUB."""

        validate_generation_delete_selector(selector)
        if active_transaction_mounts(runner=self.command_runner):
            raise ArchitectureError("transaction mounts are still active")

        with self.btrfs.mounted_top_level(info.root_device, readonly=False) as top:
            root_store, state_store = self._stores(top)
            root_names = set(generation_directories(root_store))
            state_names = set(generation_directories(state_store))
            if root_names != state_names:
                raise ArchitectureError("generation stores are inconsistent")
            self._cleanup_deleted_syncpoint_orphans(top, root_store, state_store, root_names)

            names = sorted(root_names, key=generation_number)
            properties = {
                name: (
                    self.btrfs.property_readonly(root_store / name),
                    self.btrfs.property_readonly(state_store / name),
                )
                for name in names
            }

            if selector == "all":
                candidates = [
                    name
                    for name in names
                    if name != info.current and properties[name] == (True, False)
                ]
                if not candidates:
                    return []
                default_state = self._default_state_mounted(root_names)
                health_protected = self._health_protected_generations(root_store, state_store)
                targets = [
                    name
                    for name in names
                    if name != info.current
                    and name != default_state.generation
                    and name not in health_protected
                    and properties[name] == (True, False)
                ]
                if not targets:
                    return []
            else:
                if "-" in selector:
                    start, end = (int(value) for value in selector.split("-", 1))
                    targets = [
                        name
                        for name in names
                        if start <= generation_number(name) <= end
                    ]
                else:
                    target = format_generation(int(selector))
                    targets = [target] if target in root_names else []
                if not targets:
                    raise ArchitectureError(
                        f"no existing generations match selector: {selector}"
                    )

                for target in targets:
                    if target == info.current:
                        raise UsageError(f"refusing to delete active generation: {target}")
                    root_ro, state_ro = properties[target]
                    if not root_ro:
                        raise UsageError(
                            f"refusing to delete pending generation {target}; use discard instead"
                        )
                    if state_ro:
                        raise ArchitectureError(
                            f"generation is not sealed: {target} STATE is read-only"
                        )

                default_state = self._default_state_mounted(root_names)
                health_protected = self._health_protected_generations(root_store, state_store)
                for target in targets:
                    if target == default_state.generation:
                        raise UsageError(
                            f"refusing to delete default generation: {target}; "
                            "set another default generation before deleting it"
                        )
                    if target in health_protected:
                        raise UsageError(
                            f"refusing to delete health-protected generation: {target}"
                        )

            return self._delete_sealed_targets(info, root_store, state_store, targets)
