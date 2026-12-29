"""Per-boot Verification and conservative Health Check policy."""

from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path

from .config import load_config
from .errors import ArchitectureError
from .grub import (
    grub_entry_matches,
    read_default_state,
    read_grubenv_value,
    set_grub_default,
    health_attempts_remaining,
)
from .health import HealthEpisode
from .locking import global_lock
from .manager import GenerationManager
from .system import ArchitectureInspector
from .btrfs import Btrfs
from .errors import ExternalCommandError
from .healthcheck import Deadline


LOG = logging.getLogger("synex-immutable.health")


class HealthRuntime:
    """Evaluate once without a lock, then revalidate and act under the global lock."""

    def __init__(
        self,
        *,
        manager: GenerationManager | None = None,
        inspector: ArchitectureInspector | None = None,
        verifier_factory=None,
        lock_factory=global_lock,
        reboot=None,
        monotonic=time.monotonic,
        cmdline_path: Path = Path("/proc/cmdline"),
    ):
        self.monotonic = monotonic
        self._command_deadline = None
        if manager is None:
            bounded_inspector = inspector or ArchitectureInspector(runner=self._bounded_command)
            manager = GenerationManager(inspector=bounded_inspector,
                                        btrfs=Btrfs(runner=self._bounded_command),
                                        command_runner=self._bounded_command)
        self.manager = manager
        self.inspector = inspector or self.manager.inspector
        self.verifier_factory = verifier_factory
        self.lock_factory = lock_factory
        self.reboot = reboot or self._reboot
        self.monotonic = monotonic
        self.cmdline_path = Path(cmdline_path)

    def _bounded_command(self, argv, *, check=True):
        # Allow a short cleanup grace even after Verification/commit times out.
        timeout = self._command_deadline.remaining() if self._command_deadline else 120
        if argv[0] == "umount":
            timeout = max(timeout, 5)
        if timeout <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        with subprocess.Popen(list(argv), text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(timeout=min(timeout, 86400))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise
        if check and process.returncode:
            raise ExternalCommandError(argv, process.returncode, stderr, stdout)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    @staticmethod
    def _reboot():
        subprocess.run(["systemctl", "reboot"], check=True, timeout=20)

    def _verify(self):
        config = load_config(Path("/etc/synex-immutable/config"))
        self._command_deadline = Deadline(config.health_check_timeout, self.monotonic)
        info = self.inspector.inspect()
        if self.verifier_factory is None:
            from .healthcheck import RuntimeVerifier

            verifier = RuntimeVerifier(inspector=self.inspector, config=config, deadline=self._command_deadline)
        else:
            verifier = self.verifier_factory(info, config)
        return info, config, verifier.verify()

    def _identity(self, info):
        with self.manager.btrfs.mounted_top_level(info.root_device, readonly=True) as top:
            roots, states = self.manager._stores(top)
            root_path, state_path = roots / info.current, states / info.current
            if not root_path.is_dir() or not state_path.is_dir():
                raise ArchitectureError("active root/STATE pair is missing")
            root_uuid = self.manager.btrfs.subvolume_uuid(root_path)
            state_uuid = self.manager.btrfs.subvolume_uuid(state_path)
            identity = self.manager.health_store.read_generation(info.current)
            if (identity.root_uuid, identity.state_uuid) != (root_uuid, state_uuid):
                raise ArchitectureError("active generation UUIDs do not match health catalog")
            self.manager.health_store.validate_root_identity(root_path, identity)
            return root_uuid, state_uuid, identity

    def _revalidate(self, info, root_uuid, state_uuid):
        current = self.inspector.inspect()
        if not current.valid:
            raise ArchitectureError(
                "architecture became invalid while Verification was running: "
                + "; ".join(current.validation_errors + current.state_validation_errors)
            )
        if current.current != info.current or current.root_device != info.root_device:
            raise ArchitectureError("active generation changed while Verification was running")
        actual_root, actual_state, identity = self._identity(current)
        if (actual_root, actual_state) != (root_uuid, state_uuid):
            raise ArchitectureError("active generation identity changed during Verification")
        return current, identity

    def _episode_matches(self, episode, info, root_uuid, state_uuid):
        return (
            episode is not None
            and episode.phase in {"armed", "recovery-pending"}
            and episode.candidate_generation == info.current
            and episode.candidate_root_uuid == root_uuid
            and episode.candidate_state_uuid == state_uuid
        )

    def _protected_boot(self, episode) -> bool:
        if episode is None:
            return False
        try:
            tokens = self.cmdline_path.read_text(encoding="ascii").split()
        except (OSError, UnicodeError):
            return False
        values = [
            token.split("=", 1)[1]
            for token in tokens
            if token.startswith("synex_health_episode=")
        ]
        return len(values) == 1 and values[0] == episode.episode_id

    def _effective_state(self):
        return read_default_state(
            self.manager.command_runner, self.manager.grub_cfg, self.manager.grub_env
        )

    def _set_recovery_marker(self, episode_id: str):
        self.manager.command_runner([
            "grub-editenv", str(self.manager.grub_env), "set",
            f"synex_health_recovery={episode_id}",
        ])
        value = read_grubenv_value(
            self.manager.command_runner, self.manager.grub_env, "synex_health_recovery"
        ).value
        if value != episode_id:
            raise ArchitectureError("could not verify the GRUB recovery marker")

    def _attempts_left(self, episode):
        return health_attempts_remaining(self.manager.command_runner, self.manager.grub_env, episode)

    def _origin_valid(self, episode, root_store, state_store):
        root = root_store / episode.origin_generation
        state = state_store / episode.origin_generation
        if not root.is_dir() or not state.is_dir():
            return False
        boot = root / "boot"
        if not boot.is_dir() or boot.is_symlink():
            return False
        kernels = {
            path.name[len("vmlinuz-") :]
            for path in boot.iterdir()
            if path.name.startswith("vmlinuz-") and path.is_file() and not path.is_symlink() and path.stat().st_size > 0
        }
        initrds = {
            path.name[len("initrd.img-") :]
            for path in boot.iterdir()
            if path.name.startswith("initrd.img-") and path.is_file() and not path.is_symlink() and path.stat().st_size > 0
        }
        if not kernels.intersection(initrds):
            return False
        if self.manager.btrfs.property_readonly(root) is not True:
            return False
        if self.manager.btrfs.property_readonly(state) is not False:
            return False
        if (
            self.manager.btrfs.subvolume_uuid(root) != episode.origin_root_uuid
            or self.manager.btrfs.subvolume_uuid(state) != episode.origin_state_uuid
        ):
            return False
        identity = self.manager.health_store.read_generation(episode.origin_generation)
        if (identity.root_uuid, identity.state_uuid) != (
            episode.origin_root_uuid, episode.origin_state_uuid
        ):
            return False
        self.manager.health_store.validate_root_identity(root, identity)
        return self.manager.health_store.is_confirmed(episode.origin_root_uuid)

    def _consolidate(self, info, episode):
        if episode.phase != "recovery-pending":
            return False
        if info.current != episode.origin_generation:
            return False
        root_uuid, state_uuid, _identity = self._identity(info)
        if (root_uuid, state_uuid) != (episode.origin_root_uuid, episode.origin_state_uuid):
            raise ArchitectureError("fallback origin identity changed; consolidation refused")
        if not self.manager.health_store.is_confirmed(root_uuid):
            raise ArchitectureError("fallback origin is no longer confirmed")
        default = self._effective_state()
        if default.generation != info.current:
            return False
        pin = read_grubenv_value(
            self.manager.command_runner, self.manager.grub_env, "synex_default"
        )
        if default.mode != "pinned" or pin.source == "reserved":
            set_grub_default(self.manager.command_runner, self.manager.grub_env, info.current)
        normalized = self._effective_state()
        if normalized.mode != "pinned" or normalized.generation != info.current:
            raise ArchitectureError("could not normalize the recovered GRUB default")
        self.manager.command_runner(["update-grub"])
        if self.manager.grub_cfg.is_symlink() or not self.manager.grub_cfg.is_file():
            raise ArchitectureError("GRUB configuration is not a regular file")
        self.manager.command_runner(["grub-script-check", str(self.manager.grub_cfg)])
        if not grub_entry_matches(self.manager.grub_cfg, info.current, stable_id=True):
            raise ArchitectureError("fallback origin is not published with its stable GRUB ID")
        if "rootflags=subvol=@immutable-generations/" + info.current not in self.manager.grub_cfg.read_text(encoding="utf-8"):
            raise ArchitectureError("fallback origin has incorrect GRUB rootflags")
        if self._effective_state() != normalized:
            raise ArchitectureError("recovery DEFAULT changed during GRUB regeneration")
        resources = re.findall(r"/@immutable-generations/(gen-[0-9]{4})/usr/share/grub/",
                               self.manager.grub_cfg.read_text(encoding="utf-8"))
        if any(generation != info.current for generation in resources):
            raise ArchitectureError("GRUB graphical resources do not belong to the recovery generation")
        self.manager._clear_health_episode(episode)
        self.manager.command_runner(["sync"])
        return True

    def run(self):
        started = self.monotonic()
        try:
            info, config, result = self._verify()
        except Exception as exc:
            LOG.error("Health Check could not complete Verification: %s", exc)
            return 1
        if not result.architecture_valid:
            LOG.error("Architecture Verification failed: %s", "; ".join(
                check.detail for check in result.checks if not check.passed
            ))
            return 1

        action = "none"
        action_reason = "no protected, eligible failure"
        should_reboot = False
        try:
            with self.lock_factory(timeout=config.health_check_timeout):
                # Recovery writes have their own bounded action window, independent
                # of the functional Verification deadline and lock wait.
                self._command_deadline = Deadline(config.health_check_timeout, self.monotonic)
                observed_root, observed_state, _ = self._identity(info)
                current, identity = self._revalidate(info, observed_root, observed_state)
                root_uuid, state_uuid = identity.root_uuid, identity.state_uuid
                episode = self.manager.health_store.read_episode()
                protected_boot = self._protected_boot(episode)
                confirmed = self.manager.health_store.is_confirmed(root_uuid)
                default = self._effective_state()
                recovery_marker = read_grubenv_value(
                    self.manager.command_runner,
                    self.manager.grub_env,
                    "synex_health_recovery",
                ).value

                record = {
                    "version": 1,
                    "generation": current.current,
                    "root_uuid": root_uuid,
                    "state_uuid": state_uuid,
                    "boot_id": result.boot_id,
                    "health": result.health,
                    "target": result.target,
                    "was_confirmed": confirmed,
                    "default_generation": default.generation,
                    "default_mode": default.mode,
                    "protected_boot": protected_boot,
                    "elapsed_seconds": round(max(0.0, self.monotonic() - started), 3),
                    "checks": [
                        {"name": check.name, "passed": check.passed, "detail": check.detail}
                        for check in result.checks
                    ],
                }
                self.manager.health_store.write_boot_result(root_uuid, record)

                early_partial_pin = False
                if (episode is not None and episode.phase == "armed"
                        and current.current == episode.origin_generation
                        and default.mode == "pinned" and default.generation == current.current
                        and recovery_marker is None):
                    try:
                        early_partial_pin = self._attempts_left(episode) == 0
                    except ArchitectureError:
                        pass

                if (
                    episode is not None
                    and current.current == episode.origin_generation
                    and root_uuid == episode.origin_root_uuid
                    and state_uuid == episode.origin_state_uuid
                    and (
                        recovery_marker == episode.episode_id
                        or early_partial_pin
                        or (
                            episode.phase == "recovery-pending"
                            and default.mode == "pinned"
                            and default.generation == episode.origin_generation
                            and recovery_marker is None
                        )
                    )
                ):
                    if episode.phase != "recovery-pending":
                        episode = replace(episode, phase="recovery-pending")
                        self.manager.health_store.write_episode(episode)
                    if self._consolidate(current, episode):
                        action = "fallback-consolidated"
                        action_reason = "origin publication and identity validated"
                elif result.health == "HEALTHY":
                    self.manager.health_store.confirm(root_uuid)
                    if (
                        episode is not None
                        and episode.phase == "recovery-pending"
                        and current.current == episode.origin_generation
                        and root_uuid == episode.origin_root_uuid
                        and state_uuid == episode.origin_state_uuid
                    ):
                        action_reason = "recovery marker did not match the current episode; no consolidation"
                    elif self._episode_matches(episode, current, root_uuid, state_uuid):
                        self.manager._clear_health_episode(episode)
                        action = "confirmed-and-disarmed"
                        action_reason = "durable UUID confirmation was written first"
                elif confirmed:
                    # A durable confirmation wins even when the cleanup was torn
                    # and a later boot is degraded. Never rearm or reboot.
                    if self._episode_matches(episode, current, root_uuid, state_uuid) and episode.phase == "armed":
                        self.manager._clear_health_episode(episode)
                    action_reason = "previously confirmed generation is diagnostic-only"
                elif result.health == "DEGRADED" and self._episode_matches(
                    episode, current, root_uuid, state_uuid
                ):
                    if not protected_boot:
                        action_reason = "conventional or ambiguous boot path; automatic recovery suppressed"
                    elif not self.manager.health_store.is_armed(episode):
                        action_reason = "health episode is not durably armed; administrative review required"
                    else:
                        cap = self.manager.capability_probe(
                            current.root_device,
                            command_runner=self.manager.command_runner,
                            grub_env=self.manager.grub_env,
                        )
                        if not cap.supported:
                            action_reason = "boot-count backend unsupported: " + cap.reason
                        elif default.generation != current.current:
                            action_reason = "candidate is not the effective DEFAULT"
                        else:
                            with self.manager.btrfs.mounted_top_level(
                                current.root_device, readonly=True
                            ) as top:
                                roots, states = self.manager._stores(top)
                                origin_valid = self._origin_valid(episode, roots, states)
                            if not origin_valid:
                                action_reason = "confirmed fallback origin is invalid; manual recovery required"
                            elif not grub_entry_matches(
                                self.manager.grub_cfg, episode.origin_generation, stable_id=True
                            ):
                                action_reason = "fallback origin is not currently published"
                            else:
                                attempts = self._attempts_left(episode)
                                if attempts > 0:
                                    action = "retry"
                                    action_reason = f"{attempts} boot attempt(s) remain"
                                    should_reboot = True
                                else:
                                    with self.manager.btrfs.mounted_top_level(
                                        current.root_device, readonly=False
                                    ) as top:
                                        roots, states = self.manager._stores(top)
                                        if not self._origin_valid(episode, roots, states):
                                            action_reason = "confirmed fallback origin changed during preflight"
                                        elif not grub_entry_matches(
                                            self.manager.grub_cfg,
                                            episode.origin_generation,
                                            stable_id=True,
                                        ):
                                            action_reason = "fallback origin was unpublished during preflight"
                                        else:
                                            self.manager.health_store.write_episode(
                                                replace(episode, phase="recovery-pending")
                                            )
                                            set_grub_default(
                                                self.manager.command_runner,
                                                self.manager.grub_env,
                                                episode.origin_generation,
                                            )
                                            verified = self._effective_state()
                                            if verified.generation != episode.origin_generation:
                                                action_reason = "fallback pin did not become effective; recovery marker preserved"
                                            else:
                                                self._set_recovery_marker(episode.episode_id)
                                                self.manager.command_runner(["sync"])
                                                action = "fallback"
                                                action_reason = f"attempt budget exhausted; pinned {episode.origin_generation}"
                                                should_reboot = True
                elif result.health == "UNKNOWN":
                    action_reason = "Verification infrastructure or architecture is uncertain; automatic recovery suppressed"
                LOG.info(
                    "Health status=%s generation=%s root_uuid=%s boot_id=%s confirmed=%s "
                    "default=%s mode=%s protected_boot=%s action=%s reason=%s",
                    result.health, current.current, root_uuid, result.boot_id, confirmed,
                    default.generation, default.mode, protected_boot, action, action_reason,
                )
                for check in result.checks:
                    if not check.passed:
                        LOG.warning("Health check failed: %s: %s", check.name, check.detail)
        except Exception as exc:
            LOG.error("Health Check state/action failed; no automatic reboot requested: %s", exc)
            return 1

        if should_reboot:
            try:
                self.manager.command_runner(["sync"])
                self.reboot()
            except Exception as exc:
                LOG.error("Health Check requested %s but reboot failed: %s", action, exc)
                return 1
        return 0 if result.health == "HEALTHY" else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    return HealthRuntime().run()
