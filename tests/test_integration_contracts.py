import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.btrfs import Btrfs
from synex_immutable.errors import ArchitectureError
from synex_immutable.cli import allows_legacy_active_state
from synex_immutable.runtime_state import state_v2_bind_commands
from synex_immutable.state import STATE_VAR_RELATIVE_PATHS, inspect_state_layout, state_mount_bindings


class IntegrationContractTests(unittest.TestCase):
    def test_btrfs_subvolume_uuid_uses_actual_uuid_field(self):
        commands = []

        def runner(argv):
            commands.append(argv)
            return type("Result", (), {"stdout": "Name: gen-0001\n\tUUID: 12345678-1234-1234-1234-123456789abc\n\tParent UUID: -\n"})()

        self.assertEqual(
            Btrfs(runner=runner).subvolume_uuid(Path("/generation")),
            "12345678-1234-1234-1234-123456789abc",
        )
        self.assertEqual(commands, [["btrfs", "subvolume", "show", "/generation"]])

    def test_btrfs_subvolume_uuid_rejects_missing_uuid(self):
        def runner(_argv):
            return type("Result", (), {"stdout": "UUID: -\nParent UUID: -\n"})()

        with self.assertRaises(ArchitectureError):
            Btrfs(runner=runner).subvolume_uuid(Path("/generation"))

    def test_real_state_mount_topology_is_classified_by_current_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            state_mount = Path(directory) / ".synex-state"
            (state_mount / "gen-0001" / "etc").mkdir(parents=True)
            self.assertEqual(inspect_state_layout(state_mount).version, "invalid")
            self.assertEqual(inspect_state_layout(state_mount / "gen-0001").version, "v1")
            for relative in STATE_VAR_RELATIVE_PATHS:
                (state_mount / "gen-0001" / relative).mkdir(parents=True)
            self.assertEqual(inspect_state_layout(state_mount / "gen-0001").version, "v2")

    def test_state_bindings_target_var_not_lib(self):
        bindings = state_mount_bindings(Path("/.synex-state/gen-0001"))
        targets = {str(target) for _, target in bindings}
        self.assertIn("/var/lib/dpkg", targets)
        self.assertNotIn("/lib/dpkg", targets)

    def test_active_state_bindings_remount_readonly(self):
        commands = state_v2_bind_commands(Path("/.synex-state"), "gen-0001", Path("var/lib/dpkg"))
        self.assertEqual(commands[0][0:2], ("mount", "--bind"))
        self.assertIn("remount,bind,ro", commands[1])

    def test_namespace_is_entered_before_top_level_mount(self):
        events = []

        def enter_namespace(_runner):
            events.append("namespace")

        def runner(argv):
            if argv[0] == "mount":
                events.append("mount")
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()

        with tempfile.TemporaryDirectory() as directory:
            mountpoint = Path(directory) / "mount"
            with patch("synex_immutable.btrfs.tempfile.mkdtemp", return_value=str(mountpoint)):
                mountpoint.mkdir()
                with Btrfs(runner=runner, namespace_enter=enter_namespace).mounted_top_level(
                    "/dev/fake", readonly=True
                ):
                    pass
        self.assertEqual(events[:2], ["namespace", "mount"])

    def test_top_level_mount_uses_administrative_prefix(self):
        def runner(_argv):
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()

        with tempfile.TemporaryDirectory() as directory:
            mountpoint = Path(directory) / "synex-top.fake"
            mountpoint.mkdir()
            with patch("synex_immutable.btrfs.tempfile.mkdtemp") as mkdtemp:
                mkdtemp.return_value = str(mountpoint)
                with Btrfs(runner=runner, namespace_enter=lambda _runner: None).mounted_top_level(
                    "/dev/fake", readonly=True
                ):
                    pass
                mkdtemp.assert_called_once_with(prefix="synex-top.", dir="/run")

    def test_systemd_unit_orders_var_and_local_fs(self):
        unit = Path(__file__).resolve().parents[1] / "src/systemd/synex-immutable-state-v2.service"
        text = unit.read_text(encoding="utf-8")
        self.assertIn("ConditionKernelCommandLine=synex_immutable=1", text)
        self.assertIn("DefaultDependencies=no", text)
        self.assertIn("After=var.mount local-fs-pre.target", text)
        self.assertIn("Before=local-fs.target", text)

    def test_cli_allows_legacy_active_state_for_pending_workflow(self):
        self.assertTrue(allows_legacy_active_state("apt"))
        self.assertTrue(allows_legacy_active_state("seal"))
        self.assertTrue(allows_legacy_active_state("gen-upgrade"))
        self.assertTrue(allows_legacy_active_state("gen-delete"))
        self.assertTrue(allows_legacy_active_state("gen-default"))
        self.assertTrue(allows_legacy_active_state("gen-clean"))
