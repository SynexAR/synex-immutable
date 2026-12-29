import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import ArchitectureError
from synex_immutable.grub import read_grubenv_value


class GrubEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = Path(self.temp.name) / "grubenv"
        self.env.touch()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def runner(text):
        return lambda _argv: SimpleNamespace(stdout=text, stderr="", returncode=0)

    def test_absent_value_ignores_unrelated_variables(self):
        self.env.write_text("other=x\nenv_block=1048576+64\n", encoding="ascii")
        value = read_grubenv_value(self.runner("other=x\nenv_block=1048576+64\n"), self.env, "synex_default")
        self.assertEqual((value.value, value.source), (None, "absent"))

    def test_unique_conventional_value_is_read(self):
        self.env.write_text("synex_default=synex-gen-0005\n", encoding="ascii")
        value = read_grubenv_value(self.runner("synex_default=synex-gen-0005\n"), self.env, "synex_default")
        self.assertEqual((value.value, value.source), ("synex-gen-0005", "conventional"))

    def test_reserved_only_value_requires_valid_descriptor(self):
        self.env.write_text("env_block=1048576+64\n", encoding="ascii")
        value = read_grubenv_value(self.runner("synex_health_budget=111\n"), self.env, "synex_health_budget")
        self.assertEqual((value.value, value.source), ("111", "reserved"))

    def test_reserved_value_takes_precedence_only_for_correlated_pair(self):
        self.env.write_text(
            "synex_default=synex-gen-0005\nenv_block=1048576+64\n", encoding="ascii"
        )
        value = read_grubenv_value(
            self.runner(
                "synex_default=synex-gen-0005\nenv_block=1048576+64\n"
                "synex_default=synex-gen-0007\n"
            ),
            self.env,
            "synex_default",
        )
        self.assertEqual((value.value, value.source), ("synex-gen-0007", "reserved"))

    def test_duplicate_conventional_values_fail(self):
        self.env.write_text(
            "synex_default=a\nsynex_default=b\nenv_block=1+10\n", encoding="ascii"
        )
        with self.assertRaises(ArchitectureError):
            read_grubenv_value(self.runner("synex_default=a\nsynex_default=b\n"), self.env, "synex_default")

    def test_duplicate_without_backend_and_ambiguous_order_fail(self):
        self.env.write_text("", encoding="ascii")
        with self.assertRaises(ArchitectureError):
            read_grubenv_value(self.runner("x=1\nx=2\n"), self.env, "x")
        self.env.write_text("env_block=bad\n", encoding="ascii")
        with self.assertRaises(ArchitectureError):
            read_grubenv_value(self.runner("x=1\n"), self.env, "x")

    def test_symlink_environment_is_rejected(self):
        target = Path(self.temp.name) / "other"
        target.touch()
        self.env.unlink()
        self.env.symlink_to(target)
        with self.assertRaises(ArchitectureError):
            read_grubenv_value(self.runner(""), self.env, "synex_default")


if __name__ == "__main__":
    unittest.main()
