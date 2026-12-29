import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.config import MAX_TIMEOUT_SECONDS, edit_pending_config, load_config, validate_required_services_in_target
from synex_immutable.errors import ArchitectureError, SynexError


class ConfigTests(unittest.TestCase):
    CONFIG = (
        "KEEP_GENERATIONS=5\n"
        "SYNEX_HEALTH_CHECKS=ENABLED\n"
        "HEALTH_CHECK_TIMEOUT=120\n"
        "BOOT_ATTEMPTS=3\n"
        'REQUIRED_SERVICES=""\n'
    )

    def load(self, text):
        directory = tempfile.TemporaryDirectory()
        path = Path(directory.name) / "config"
        path.write_text(text, encoding="ascii")
        return directory, path

    def test_valid_values(self):
        for value in ("2", "5", "999"):
            text = self.CONFIG.replace("KEEP_GENERATIONS=5", f"KEEP_GENERATIONS={value}")
            directory, path = self.load(f"# comment\n\n{text}")
            with self.subTest(value=value):
                self.assertEqual(load_config(path).keep_generations, int(value))
            directory.cleanup()

    def test_invalid_values_are_rejected(self):
        for value in ("1", "0", "-1", "foo", ""):
            text = self.CONFIG.replace("KEEP_GENERATIONS=5", f"KEEP_GENERATIONS={value}")
            directory, path = self.load(text)
            with self.subTest(value=value), self.assertRaises(ArchitectureError):
                load_config(path)
            directory.cleanup()

    def test_missing_duplicate_unknown_and_malformed_are_rejected(self):
        cases = (
            "",
            "# only comments\n",
            self.CONFIG + "KEEP_GENERATIONS=2\n",
            "UNKNOWN=value\n",
            "KEEP_GENERATIONS 5\n",
            self.CONFIG.replace("BOOT_ATTEMPTS=3\n", ""),
            self.CONFIG.replace('REQUIRED_SERVICES=""', 'REQUIRED_SERVICES="bad.service; touch /tmp/x"'),
            self.CONFIG.replace("SYNEX_HEALTH_CHECKS=ENABLED", "SYNEX_HEALTH_CHECKS=TRUE"),
            self.CONFIG.replace("HEALTH_CHECK_TIMEOUT=120", "HEALTH_CHECK_TIMEOUT=0"),
            self.CONFIG.replace("BOOT_ATTEMPTS=3", "BOOT_ATTEMPTS=9223372036854775808"),
        )
        for text in cases:
            directory, path = self.load(text)
            with self.subTest(text=text), self.assertRaises(ArchitectureError):
                load_config(path)
            directory.cleanup()

    def test_missing_and_symlink_config_are_rejected(self):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        with self.assertRaises(ArchitectureError):
            load_config(root / "missing")
        target = root / "real"
        target.write_text(self.CONFIG, encoding="ascii")
        link = root / "config"
        link.symlink_to(target)
        with self.assertRaises(ArchitectureError):
            load_config(link)
        directory.cleanup()

    def test_exact_defaults_and_numeric_limits(self):
        directory, path = self.load(self.CONFIG)
        config = load_config(path)
        self.assertEqual(
            (config.keep_generations, config.synex_health_checks,
             config.health_check_timeout, config.boot_attempts, config.required_services),
            (5, "ENABLED", 120, 3, ()),
        )
        directory.cleanup()
        text = self.CONFIG.replace("BOOT_ATTEMPTS=3", "BOOT_ATTEMPTS=9223372036854775807")
        directory, path = self.load(text)
        self.assertEqual(load_config(path).boot_attempts, (1 << 63) - 1)
        directory.cleanup()
        text = self.CONFIG.replace("HEALTH_CHECK_TIMEOUT=120", f"HEALTH_CHECK_TIMEOUT={MAX_TIMEOUT_SECONDS}")
        directory, path = self.load(text)
        self.assertEqual(load_config(path).health_check_timeout, MAX_TIMEOUT_SECONDS)
        directory.cleanup()

    def test_required_service_alias_and_static_unit_are_validated_in_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit_dir = root / "usr/lib/systemd/system"
            etc_dir = root / "etc/systemd/system"
            unit_dir.mkdir(parents=True)
            etc_dir.mkdir(parents=True)
            (unit_dir / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
            (etc_dir / "alias.service").symlink_to("/usr/lib/systemd/system/worker.service")
            validate_required_services_in_target(
                root, ("worker.service", "alias.service")
            )

    def test_required_service_alias_resolves_across_state_etc_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            state_etc = Path(directory) / "state/etc"
            (root / "usr/lib/systemd/system").mkdir(parents=True)
            (root / "usr/lib/systemd/system/worker.service").write_text("[Service]\n", encoding="ascii")
            (state_etc / "systemd/system").mkdir(parents=True)
            (state_etc / "systemd/system/alias.service").symlink_to(
                "/usr/lib/systemd/system/worker.service"
            )
            validate_required_services_in_target(
                root, ("alias.service",), state_etc=state_etc
            )

    def test_required_service_missing_masked_and_escaping_alias_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit_dir = root / "usr/lib/systemd/system"
            etc_dir = root / "etc/systemd/system"
            unit_dir.mkdir(parents=True)
            etc_dir.mkdir(parents=True)
            (unit_dir / "masked.service").write_text("[Service]\nExecStart=/bin/true\n")
            (etc_dir / "masked.service").symlink_to("/dev/null")
            (etc_dir / "outside.service").symlink_to("/etc/passwd")
            for name in ("missing.service", "masked.service", "outside.service"):
                with self.subTest(name=name), self.assertRaises(ArchitectureError):
                    validate_required_services_in_target(root, (name,))


class ConfigEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "pending"
        self.path = self.state / "etc/synex-immutable/config"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(ConfigTests.CONFIG)
        self.path.chmod(0o640)
        self.original = self.path.read_bytes()

    def edit(self, operation, *, environment=None):
        def editor(argv, **kwargs):
            self.assertEqual(argv[:-1], ["test-editor", "--flag"])
            self.assertNotEqual(Path(argv[-1]), self.path)
            operation(Path(argv[-1]))
        with patch.dict(os.environ, environment or {"VISUAL": "test-editor --flag"}, clear=True), \
             patch("synex_immutable.config.subprocess.run", side_effect=editor):
            return edit_pending_config(self.state)

    def assert_unchanged(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_valid_edit_is_atomic_and_preserves_mode_and_cleans_editor_backup(self):
        before = self.path.stat()
        def change(temp):
            temp.write_text(ConfigTests.CONFIG.replace(
                'REQUIRED_SERVICES=""', 'REQUIRED_SERVICES="nginx.service"'
            ))
            (temp.parent / "config~").write_text("backup")
        self.assertTrue(self.edit(change))
        self.assertEqual(load_config(self.path).required_services, ("nginx.service",))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertEqual(self.path.stat().st_uid, before.st_uid)
        self.assertEqual(self.path.stat().st_gid, before.st_gid)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_no_change_preserves_original_inode_and_mtime(self):
        before = self.path.stat()
        self.assertFalse(self.edit(lambda _temp: None, environment={"EDITOR": "test-editor --flag"}))
        self.assert_unchanged()
        self.assertEqual(self.path.stat().st_ino, before.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)

    def test_invalid_config_and_editor_failure_do_not_replace_original(self):
        for content in (b"BOOT_ATTEMPTS=0\n", b"\xff"):
            with self.subTest(content=content), self.assertRaisesRegex(ArchitectureError, "invalid edit"):
                self.edit(lambda temp: temp.write_bytes(content))
            self.assert_unchanged()
        def failed(temp):
            temp.write_text("invalid edit")
            raise subprocess.CalledProcessError(1, ["test-editor"])
        with self.assertRaisesRegex(SynexError, "editor did not complete"):
            self.edit(failed)
        self.assert_unchanged()

    def test_editor_symlink_and_hardlink_are_rejected(self):
        for replace in ("symlink", "hardlink"):
            def link(temp):
                temp.unlink()
                if replace == "symlink":
                    temp.symlink_to(self.path)
                else:
                    os.link(self.path, temp)
            with self.subTest(replace=replace), self.assertRaises(ArchitectureError):
                self.edit(link)
            self.assert_unchanged()

    def test_pending_symlink_parent_file_or_hardlink_is_rejected(self):
        target = self.path.parent / "real"
        self.path.rename(target)
        self.path.symlink_to(target)
        with self.assertRaises(ArchitectureError):
            edit_pending_config(self.state)
        self.path.unlink()
        os.link(target, self.path)
        with self.assertRaises(ArchitectureError):
            edit_pending_config(self.state)
        self.path.unlink()
        target.rename(self.path)
        directory = self.path.parent
        real = directory.with_name("real-directory")
        directory.rename(real)
        directory.symlink_to(real)
        with self.assertRaises(ArchitectureError):
            edit_pending_config(self.state)
        self.assertEqual((real / "config").read_bytes(), self.original)
