import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import ArchitectureError
from synex_immutable.grub import grub_entries, read_default_state


class GrubDefaultTests(unittest.TestCase):
    def write_cfg(self, directory, *generations, stable=True):
        entries = []
        for generation in generations:
            entry_id = f" --id synex-{generation}" if stable else ""
            entries.append(
                f"menuentry 'Synex Immutable - {generation}'{entry_id} {{\n"
                f" linux /vmlinuz rootflags=subvol=@immutable-generations/{generation}\n"
                "}\n"
            )
        path = Path(directory) / "grub.cfg"
        path.write_text("".join(entries), encoding="ascii")
        env = Path(directory) / "grubenv"
        env.touch()
        return path, env

    def runner(self, output):
        return lambda argv: SimpleNamespace(stdout=output, stderr="", returncode=0)

    @staticmethod
    def set_conventional(env, assignment):
        Path(env).write_text(assignment, encoding="ascii")

    def test_absent_default_is_auto_and_uses_first_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0007", "gen-0005")
            state = read_default_state(self.runner("env_block=...\nother=x\n"), cfg, env)
            self.assertEqual((state.mode, state.generation), ("auto", "gen-0007"))

    def test_pinned_default_requires_stable_id(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0007", "gen-0005")
            self.set_conventional(env, "synex_default=synex-gen-0005\n")
            state = read_default_state(
                self.runner("synex_default=synex-gen-0005\n"), cfg, env
            )
            self.assertEqual((state.mode, state.generation), ("pinned", "gen-0005"))

    def test_old_cfg_is_accepted_for_auto_but_not_pinned(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0007", "gen-0005", stable=False)
            state = read_default_state(self.runner(""), cfg, env)
            self.assertEqual(state.generation, "gen-0007")
            self.set_conventional(env, "synex_default=synex-gen-0005\n")
            with self.assertRaises(ArchitectureError):
                read_default_state(self.runner("synex_default=synex-gen-0005\n"), cfg, env)

    def test_invalid_default_value_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0005")
            self.set_conventional(env, "synex_default=gen-0005\n")
            with self.assertRaises(ArchitectureError):
                read_default_state(self.runner("synex_default=gen-0005\n"), cfg, env)

    def test_grub_entries_preserve_newest_first_order_and_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0008", "gen-0006")
            entries = grub_entries(cfg)
            self.assertEqual([entry.generation for entry in entries], ["gen-0008", "gen-0006"])
            self.assertEqual([entry.entry_id for entry in entries], ["synex-gen-0008", "synex-gen-0006"])

    def test_newer_generation_changes_auto_but_not_pinned_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, env = self.write_cfg(directory, "gen-0008", "gen-0005")
            auto = read_default_state(self.runner(""), cfg, env)
            self.set_conventional(env, "synex_default=synex-gen-0005\n")
            pinned = read_default_state(self.runner("synex_default=synex-gen-0005\n"), cfg, env)
            self.assertEqual(auto.generation, "gen-0008")
            self.assertEqual((pinned.mode, pinned.generation), ("pinned", "gen-0005"))

