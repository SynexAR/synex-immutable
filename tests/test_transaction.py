import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.state import STATE_VAR_RELATIVE_PATHS
from synex_immutable.transaction import active_transaction_mounts, build_transaction_mount_plan
from synex_immutable.transaction import TransactionMount
from synex_immutable.errors import SynexError


class TransactionPlanTests(unittest.TestCase):
    def test_active_transaction_mounts_excludes_administrative_top_level_mounts(self):
        def runner(_argv):
            return SimpleNamespace(
                returncode=0,
                stdout="/run/synex-top.fake\n/run/synex-immutable.fake\n",
                stderr="",
            )

        self.assertEqual(
            active_transaction_mounts(runner=runner),
            ("/run/synex-immutable.fake",),
        )

    def test_plan_isolated_and_contains_state_bindings(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = build_transaction_mount_plan(Path(directory) / "state")
        targets = {target for _, target in plan.binds}
        self.assertIn("/etc", targets)
        for relative in STATE_VAR_RELATIVE_PATHS:
            self.assertIn(f"/{relative}", targets)
        self.assertNotIn("/home", targets)
        self.assertNotIn("/root", targets)
        self.assertNotIn("/boot/grub", targets)
        self.assertNotIn("/boot/efi", targets)
        sysfs = next(action for action in plan.actions if action.target == "/sys")
        self.assertEqual(sysfs.options, "ro,nosuid,nodev,noexec")
        self.assertEqual(
            {action.target for action in plan.actions if action.target in {"/run", "/tmp"}},
            {"/run", "/tmp"},
        )

    def test_policy_rc_lifecycle_restores_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            policy = root / "usr/sbin/policy-rc.d"
            policy.parent.mkdir(parents=True)
            policy.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            transaction = TransactionMount("/dev/fake", "gen-0002", root)
            transaction.root = root
            transaction._save_policy()
            self.assertIn("exit 101", policy.read_text(encoding="ascii"))
            transaction._restore_policy()
            self.assertEqual(policy.read_text(encoding="ascii"), "#!/bin/sh\nexit 0\n")

    def test_transaction_var_mount_is_simple_bind(self):
        commands = []

        def runner(argv):
            commands.append(tuple(argv))
            if argv[:3] == ["mount", "-t", "btrfs"]:
                root = Path(argv[-1])
                for relative in ("etc", "var", "proc", "dev", "sys", "run", "tmp", "usr/sbin"):
                    (root / relative).mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "mount"
            base.mkdir()
            state = Path(directory) / "state"
            (state / "etc").mkdir(parents=True)
            for relative in STATE_VAR_RELATIVE_PATHS:
                (state / relative).mkdir(parents=True)
            transaction = TransactionMount(
                "/dev/fake",
                "gen-0002",
                state,
                runner=runner,
                namespace_enter=lambda _runner: None,
            )
            with patch("synex_immutable.transaction.tempfile.mkdtemp", return_value=str(base)):
                with transaction:
                    pass

        var_mounts = [command for command in commands if command[:3] == ("mount", "--bind", "/var")]
        self.assertEqual(len(var_mounts), 1)
        self.assertFalse(
            any(command[:3] == ("mount", "--rbind", "/var") for command in commands)
        )
        self.assertFalse(
            any(command[:2] == ("mount", "--make-rslave") and command[-1].endswith("/var")
                for command in commands)
        )

    def test_streaming_apt_result_does_not_affect_captured_dpkg_audit(self):
        streaming_calls = []
        captured_calls = []

        def streaming_runner(argv):
            streaming_calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout=None, stderr=None)

        def captured_runner(argv):
            captured_calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        transaction = TransactionMount(
            "/dev/fake",
            "gen-0002",
            Path("/state"),
            runner=captured_runner,
            streaming_runner=streaming_runner,
            namespace_enter=lambda _runner: None,
        )
        transaction.root = Path("/transaction-root")

        result = transaction.run(["apt-get", "update"])
        audit = transaction.audit_dpkg()

        self.assertIsNone(result.stdout)
        self.assertIsNone(result.stderr)
        self.assertEqual(len(streaming_calls), 1)
        self.assertEqual(captured_calls[0][-2:], ("dpkg", "--audit"))
        self.assertEqual(audit.stdout, "")

    def test_dpkg_audit_rejects_captured_output(self):
        def captured_runner(_argv):
            return SimpleNamespace(returncode=0, stdout="pending configuration\n", stderr="")

        transaction = TransactionMount(
            "/dev/fake",
            "gen-0002",
            Path("/state"),
            runner=captured_runner,
            streaming_runner=lambda _argv: SimpleNamespace(returncode=0, stdout=None, stderr=None),
            namespace_enter=lambda _runner: None,
        )
        transaction.root = Path("/transaction-root")
        with self.assertRaises(SynexError):
            transaction.audit_dpkg()
