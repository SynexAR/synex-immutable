import os
import sys
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.config import SynexConfig
from synex_immutable.health import BootCountCapability, GenerationIdentity, HealthEpisode, HealthStore
from synex_immutable.health_runtime import HealthRuntime
from synex_immutable.healthcheck import CheckResult, VerificationResult
from synex_immutable.manager import GenerationManager
from synex_immutable.system import ArchitectureInfo


def _uuid(number):
    return str(uuid.UUID(int=number))


class RuntimeBtrfs:
    def __init__(self, top):
        self.top = top
        self.uuids = {}
        self.readonly = {}

    @contextmanager
    def mounted_top_level(self, _device, *, readonly):
        yield self.top

    def subvolume_uuid(self, path):
        return self.uuids[str(path)]

    def property_readonly(self, path):
        return self.readonly[str(path)]


class RuntimeInspector:
    def __init__(self, info):
        self.info = info
        self.calls = 0

    def inspect(self):
        self.calls += 1
        return self.info


class HealthRuntimeTests(unittest.TestCase):
    EPISODE_ID = _uuid(90)
    BOOT_ID = _uuid(91)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.top = Path(self.temp.name)
        self.root_store = self.top / "@immutable-generations"
        self.state_store = self.top / "@immutable-state"
        self.root_store.mkdir()
        self.state_store.mkdir()
        grub_mount = self.top / "@grub"
        grub_mount.mkdir()
        grub_mount.chmod(0o700)
        self.grub_cfg = self.top / "@grub/grub.cfg"
        self.grub_env = self.top / "@grub/grubenv"
        self.health_path = self.top / "@grub/synex-health"
        self.grub_env.touch()
        self.store = HealthStore(self.health_path, owner_uid=os.geteuid())
        self.btrfs = RuntimeBtrfs(self.top)
        for number, generation in ((1, "gen-0001"), (2, "gen-0002")):
            root = self.root_store / generation
            state = self.state_store / generation
            root.mkdir()
            (root / "boot").mkdir()
            (root / "boot/vmlinuz-test").write_text("kernel", encoding="ascii")
            (root / "boot/initrd.img-test").write_text("initrd", encoding="ascii")
            state.mkdir()
            root_uuid, state_uuid = _uuid(number), _uuid(number + 10)
            self.btrfs.uuids[str(root)] = root_uuid
            self.btrfs.uuids[str(state)] = state_uuid
            self.btrfs.readonly[str(root)] = True
            self.btrfs.readonly[str(state)] = False
            identity = GenerationIdentity(
                generation,
                root_uuid,
                state_uuid,
                "gen-0001" if number == 2 else None,
                _uuid(1) if number == 2 else None,
                _uuid(11) if number == 2 else None,
            )
            self.store.write_generation(identity)
            self.store.write_root_identity(root, root_uuid, state_uuid)
        self.origin_uuid = _uuid(1)
        self.candidate_uuid = _uuid(2)
        self.store.confirm(self.origin_uuid)
        self.episode = HealthEpisode(
            self.EPISODE_ID, "gen-0002", _uuid(2), _uuid(12),
            "gen-0001", _uuid(1), _uuid(11), 3,
        )
        self.store.write_episode(self.episode)
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' --id synex-gen-0002 {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
            "menuentry 'Synex Immutable - gen-0001' --id synex-gen-0001 {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0001\n}\n",
            encoding="ascii",
        )
        self.env = {"synex_default": "synex-gen-0002", "synex_health_episode": self.EPISODE_ID, "synex_health_budget": "11"}
        self.reserved_env = {}
        self._write_env()
        self.commands = []
        self.fail_commands = set()
        self.fail_recovery_marker = False
        self.btrfs.events = []
        self.info = ArchitectureInfo(
            "gen-0002", "/dev/fake", "@immutable-generations/gen-0002", True,
            "@immutable-state/gen-0002", True, (),
        )
        self.inspector = RuntimeInspector(self.info)
        self.locked = False
        self.lock_events = []
        self.reboots = 0
        self.cmdline_path = self.top / "cmdline"
        self.cmdline_path.write_text(
            f"synex_immutable=1 synex_health_episode={self.EPISODE_ID}\n",
            encoding="ascii",
        )
        self.manager = GenerationManager(
            inspector=self.inspector,
            btrfs=self.btrfs,
            command_runner=self.command_runner,
            grub_cfg=self.grub_cfg,
            grub_env=self.grub_env,
            health_store=self.store,
            capability_probe=lambda *_args, **_kwargs: BootCountCapability(
                True, "efi", "test backend", 8192, 4096
            ),
        )
        self.runtime = HealthRuntime(
            manager=self.manager,
            verifier_factory=lambda *_args: SimpleNamespace(verify=lambda: self.result("HEALTHY")),
            lock_factory=self.lock_context,
            reboot=self.reboot,
            monotonic=lambda: 100.0,
            cmdline_path=self.cmdline_path,
        )

    def tearDown(self):
        self.temp.cleanup()

    def _write_env(self):
        self.grub_env.write_text(
            "".join(f"{key}={value}\n" for key, value in sorted(self.env.items())),
            encoding="ascii",
        )

    def command_runner(self, argv):
        argv = tuple(argv)
        self.commands.append(argv)
        if argv[0] in self.fail_commands:
            raise RuntimeError(f"simulated {argv[0]} failure")
        if argv[0] == "grub-editenv":
            action = argv[2]
            if action == "list":
                output = "".join(f"{key}={value}\n" for key, value in sorted(self.env.items()))
                output += "".join(
                    f"{key}={value}\n" for key, value in sorted(self.reserved_env.items())
                )
                return SimpleNamespace(stdout=output, stderr="", returncode=0)
            if action == "set":
                name, value = argv[3].split("=", 1)
                if name == "synex_health_recovery" and self.fail_recovery_marker:
                    raise RuntimeError("simulated recovery marker write failure")
                self.env[name] = value
                self.reserved_env.pop(name, None)
            elif action == "unset":
                self.env.pop(argv[3], None)
                self.reserved_env.pop(argv[3], None)
            self._write_env()
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    @contextmanager
    def lock_context(self, *, timeout):
        self.locked = True
        self.lock_events.append(("acquire", timeout))
        try:
            yield
        finally:
            self.locked = False
            self.lock_events.append(("release", timeout))

    def reboot(self):
        if self.locked:
            raise AssertionError("reboot was requested while the global lock was held")
        self.reboots += 1

    def result(self, health):
        return VerificationResult(
            health, "multi-user.target", self.BOOT_ID,
            (CheckResult("systemd-target", health == "HEALTHY", health),), True,
        )

    def run_with(self, health):
        self.runtime.verifier_factory = lambda *_args: SimpleNamespace(
            verify=lambda: self.result(health)
        )
        with patch("synex_immutable.health_runtime.load_config", return_value=SynexConfig(5)):
            return self.runtime.run()

    def test_healthy_candidate_is_durably_confirmed_before_episode_disarm(self):
        order = []
        original_confirm = self.store.confirm
        original_write_episode = self.store.write_episode
        self.store.confirm = lambda root_uuid: (order.append("confirm"), original_confirm(root_uuid))[1]
        self.store.write_episode = lambda episode: (order.append("disarm"), original_write_episode(episode))[1]

        self.assertEqual(self.run_with("HEALTHY"), 0)

        self.assertEqual(order, ["confirm", "disarm"])
        self.assertTrue(self.store.is_confirmed(self.candidate_uuid))
        self.assertIsNone(self.store.read_episode())
        self.assertEqual(self.reboots, 0)
        self.assertNotIn("synex_health_budget", self.env)
        self.assertNotIn("synex_health_episode", self.env)
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")

    def test_pass_confirms_even_when_grub_budget_is_zero(self):
        self.env["synex_health_budget"] = "0"
        self._write_env()

        self.assertEqual(self.run_with("HEALTHY"), 0)

        self.assertTrue(self.store.is_confirmed(self.candidate_uuid))
        self.assertIsNone(self.store.read_episode())
        self.assertEqual(self.reboots, 0)

    def test_confirmation_write_failure_does_not_disarm_or_claim_success(self):
        def fail_confirmation(_root_uuid):
            raise RuntimeError("simulated confirmation persistence failure")

        self.store.confirm = fail_confirmation

        self.assertEqual(self.run_with("HEALTHY"), 1)

        self.assertFalse(self.store.is_confirmed(self.candidate_uuid))
        self.assertEqual(self.store.read_episode(), self.episode)
        self.assertEqual(self.reboots, 0)

    def test_interrupted_disarm_keeps_durable_confirmation_and_retries_idempotently(self):
        original_write_episode = self.store.write_episode

        def fail_disarm(episode):
            if episode is None:
                raise RuntimeError("simulated episode cleanup failure")
            return original_write_episode(episode)

        self.store.write_episode = fail_disarm
        self.assertEqual(self.run_with("HEALTHY"), 1)
        self.assertTrue(self.store.is_confirmed(self.candidate_uuid))
        self.assertEqual(self.store.read_episode(), self.episode)

        self.store.write_episode = original_write_episode
        self.assertEqual(self.run_with("HEALTHY"), 0)
        self.assertTrue(self.store.is_confirmed(self.candidate_uuid))
        self.assertIsNone(self.store.read_episode())

    def test_degraded_candidate_retries_with_remaining_grub_budget_after_unlock(self):
        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.reboots, 1)
        self.assertFalse(self.locked)
        self.assertEqual(self.lock_events[0][0], "acquire")
        self.assertEqual(self.lock_events[-1][0], "release")
        self.assertEqual(self.store.read_episode(), self.episode)
        self.assertEqual(self.env["synex_health_budget"], "11")
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")

    def test_confirmed_degraded_generation_is_diagnostic_only(self):
        # Ordinary confirmed boot, not the distinct interrupted confirmation cleanup case.
        self.store.confirm(self.candidate_uuid)
        self.store.write_episode(None)
        self.env.pop("synex_health_episode")
        self.env.pop("synex_health_budget")
        self._write_env()

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.reboots, 0)
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        result = self.store.read_boot_result(self.candidate_uuid)
        self.assertEqual(result["boot_id"], self.BOOT_ID)
        self.assertEqual(result["health"], "DEGRADED")
        self.assertFalse(any(command[0] == "grub-editenv" and command[2] in {"set", "unset"} for command in self.commands))

    def test_exhausted_budget_pins_origin_sets_shared_recovery_marker_and_reboots(self):
        self.env["synex_health_budget"] = "0"
        self._write_env()

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertEqual(self.env["synex_health_recovery"], self.EPISODE_ID)
        self.assertEqual(self.store.read_episode().phase, "recovery-pending")
        self.assertEqual(self.reboots, 1)
        self.assertLess(
            self.commands.index(("grub-editenv", str(self.grub_env), "set", "synex_default=synex-gen-0001")),
            self.commands.index(("grub-editenv", str(self.grub_env), "set", f"synex_health_recovery={self.EPISODE_ID}")),
        )

    def test_linux_fallback_marker_failure_keeps_recovery_record_without_reboot(self):
        self.env["synex_health_budget"] = "0"
        self._write_env()
        self.fail_recovery_marker = True

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertEqual(self.store.read_episode().phase, "recovery-pending")
        self.assertNotIn("synex_health_recovery", self.env)
        self.assertEqual(self.reboots, 0)

    def test_recovery_pending_origin_consolidates_without_marker_after_interrupted_write(self):
        self.store.write_episode(HealthEpisode(
            self.EPISODE_ID, "gen-0002", _uuid(2), _uuid(12),
            "gen-0001", _uuid(1), _uuid(11), 3, phase="recovery-pending",
        ))
        self.info = ArchitectureInfo(
            "gen-0001", "/dev/fake", "@immutable-generations/gen-0001", True,
            "@immutable-state/gen-0001", True, (),
        )
        self.inspector.info = self.info
        self.env["synex_default"] = "synex-gen-0001"
        self.env.pop("synex_health_recovery", None)
        self._write_env()

        self.assertEqual(self.run_with("HEALTHY"), 0)

        self.assertIsNone(self.store.read_episode())
        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertNotIn("synex_health_recovery", self.env)
        self.assertIn(("update-grub",), self.commands)
        self.assertEqual(self.reboots, 0)

    def test_consolidation_normalizes_reserved_pin_before_regenerating_grub(self):
        self.store.write_episode(HealthEpisode(
            self.EPISODE_ID, "gen-0002", _uuid(2), _uuid(12),
            "gen-0001", _uuid(1), _uuid(11), 3, phase="recovery-pending",
        ))
        self.info = ArchitectureInfo(
            "gen-0001", "/dev/fake", "@immutable-generations/gen-0001", True,
            "@immutable-state/gen-0001", True, (),
        )
        self.inspector.info = self.info
        self.env.clear()
        self.env["env_block"] = "512+1"
        self.reserved_env = {
            "synex_default": "synex-gen-0001",
            "synex_health_recovery": self.EPISODE_ID,
        }
        self._write_env()

        self.assertEqual(self.run_with("HEALTHY"), 0)

        set_pin = ("grub-editenv", str(self.grub_env), "set", "synex_default=synex-gen-0001")
        update = ("update-grub",)
        self.assertLess(self.commands.index(set_pin), self.commands.index(update))
        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertEqual(self.env["env_block"], "512+1")
        self.assertEqual(self.reserved_env, {})
        self.assertIsNone(self.store.read_episode())

    def test_consolidation_failure_preserves_pin_marker_and_episode(self):
        self.store.write_episode(HealthEpisode(
            self.EPISODE_ID, "gen-0002", _uuid(2), _uuid(12),
            "gen-0001", _uuid(1), _uuid(11), 3, phase="recovery-pending",
        ))
        self.info = ArchitectureInfo(
            "gen-0001", "/dev/fake", "@immutable-generations/gen-0001", True,
            "@immutable-state/gen-0001", True, (),
        )
        self.inspector.info = self.info
        self.env["synex_default"] = "synex-gen-0001"
        self.env["synex_health_recovery"] = self.EPISODE_ID
        self._write_env()
        self.fail_commands.add("update-grub")

        self.assertEqual(self.run_with("HEALTHY"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertEqual(self.env["synex_health_recovery"], self.EPISODE_ID)
        self.assertEqual(self.store.read_episode().phase, "recovery-pending")
        self.assertEqual(self.reboots, 0)

    def test_unknown_health_never_requests_automatic_reboot(self):
        self.assertEqual(self.run_with("UNKNOWN"), 1)
        self.assertEqual(self.reboots, 0)
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")

    def test_manual_conventional_candidate_failure_does_not_consume_or_reboot(self):
        self.cmdline_path.write_text("synex_immutable=1\n", encoding="ascii")

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.reboots, 0)
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertEqual(self.env["synex_health_budget"], "11")
        self.assertFalse(any(command[0] == "grub-editenv" and command[2] in {"set", "unset"} for command in self.commands))
        record = self.store.read_boot_result(self.candidate_uuid)
        self.assertFalse(record["protected_boot"])

    def test_missing_confirmed_origin_never_pins_or_reboots(self):
        self.env["synex_health_budget"] = "11"
        self._write_env()
        for path in (self.root_store / "gen-0001", self.state_store / "gen-0001"):
            path.rename(path.with_name("removed-gen-0001"))

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertNotIn("synex_health_recovery", self.env)
        self.assertEqual(self.reboots, 0)

    def test_origin_without_coherent_kernel_initrd_never_retries_or_falls_back(self):
        (self.root_store / "gen-0001/boot/initrd.img-test").unlink()

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertEqual(self.env["synex_health_budget"], "11")
        self.assertEqual(self.reboots, 0)

    def test_unsupported_write_backend_suppresses_fallback(self):
        self.env["synex_health_budget"] = "0"
        self._write_env()
        self.manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            False, "luks2", "GRUB write path is unsupported"
        )

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertEqual(self.reboots, 0)

    def test_lock_failure_suppresses_all_recovery_writes(self):
        @contextmanager
        def busy_lock(*, timeout):
            raise RuntimeError("simulated lock contention")
            yield timeout

        self.runtime.lock_factory = busy_lock
        self.env["synex_health_budget"] = "0"
        self._write_env()

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertEqual(self.reboots, 0)

    def test_foreign_or_missing_counter_never_reboots(self):
        for value in ("", "1111", "foreign"):
            with self.subTest(value=value):
                self.env["synex_health_budget"] = value
                self._write_env()
                self.assertEqual(self.run_with("DEGRADED"), 1)
                self.assertEqual(self.reboots, 0)
        self.env["synex_health_episode"] = _uuid(99)
        self.env["synex_health_budget"] = "11"
        self._write_env()
        self.assertEqual(self.run_with("DEGRADED"), 1)
        self.assertEqual(self.reboots, 0)

    def test_missing_arm_marker_disables_recovery(self):
        self.store.armed_path(self.EPISODE_ID).unlink()
        self.assertEqual(self.run_with("DEGRADED"), 1)
        self.assertEqual(self.reboots, 0)

    def test_early_partial_pin_without_marker_consolidates(self):
        self.info = ArchitectureInfo(
            "gen-0001", "/dev/fake", "@immutable-generations/gen-0001", True,
            "@immutable-state/gen-0001", True, (),
        )
        self.inspector.info = self.info
        self.env["synex_default"] = "synex-gen-0001"
        self.env["synex_health_budget"] = "0"
        self._write_env()
        self.assertEqual(self.run_with("HEALTHY"), 0)
        self.assertIsNone(self.store.read_episode())
        self.assertNotIn("synex_health_episode", self.env)
        self.assertEqual(self.env["synex_default"], "synex-gen-0001")
        self.assertEqual(self.reboots, 0)

    def test_architecture_is_revalidated_after_slow_verification(self):
        calls = [0]

        def changing_inspect():
            calls[0] += 1
            if calls[0] == 1:
                return self.info
            return ArchitectureInfo(
                "gen-0002", "/dev/fake", "@immutable-generations/gen-0002", False,
                "@immutable-state/gen-0002", True, ("root became writable",),
            )

        self.inspector.inspect = changing_inspect

        self.assertEqual(self.run_with("DEGRADED"), 1)

        self.assertEqual(calls[0], 2)
        self.assertEqual(self.env["synex_default"], "synex-gen-0002")
        self.assertEqual(self.reboots, 0)


if __name__ == "__main__":
    unittest.main()
