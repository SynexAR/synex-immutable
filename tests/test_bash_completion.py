import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
COMPLETION = PROJECT / "src/bash-completion/synex-immutable"


class BashCompletionTests(unittest.TestCase):
    def _complete(self, words, cword):
        assignment = "COMP_WORDS=(" + " ".join(shlex.quote(word) for word in words) + ")"
        script = "\n".join(
            (
                f"source {shlex.quote(str(COMPLETION))}",
                assignment,
                f"COMP_CWORD={cword}",
                "_synex_immutable",
                "if (( ${#COMPREPLY[@]} )); then printf '%s\\n' \"${COMPREPLY[@]}\"; fi",
            )
        )
        result = subprocess.run(
            ["bash", "-c", script],
            check=True,
            text=True,
            capture_output=True,
        )
        return result.stdout.splitlines()

    def test_completion_is_valid_bash_and_static(self):
        subprocess.run(["bash", "-n", str(COMPLETION)], check=True)
        text = COMPLETION.read_text(encoding="utf-8")
        for forbidden in ("sudo", "su ", "findmnt", "apt-cache", "mount", "btrfs", "grub.cfg"):
            self.assertNotIn(forbidden, text)
        self.assertIn("complete -F _synex_immutable synex-immutable", text)

    def test_top_level_generation_commands(self):
        completions = self._complete(["synex-immutable", "gen-"], 1)
        self.assertEqual(
            set(completions),
            {"gen-upgrade", "gen-delete", "gen-default", "gen-clean"},
        )

    def test_config_edit_completion(self):
        self.assertEqual(self._complete(["synex-immutable", "conf"], 1), ["config-edit"])
        self.assertIn("--help", self._complete(["synex-immutable", "config-edit", "--"], 2))

    def test_apt_completion(self):
        self.assertIn("full-upgrade", self._complete(["synex-immutable", "apt", "f"], 2))

    def test_apt_install_completes_absolute_deb_paths_and_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "synex test.deb"
            package.touch()
            (root / "synex-source.tar.gz").touch()
            (root / "synex-link.deb").symlink_to(package)
            subdir = root / "synex packages"
            subdir.mkdir()
            prefix = str(root / "synex")
            words = ["synex-immutable", "apt", "install", prefix]
            self.assertEqual(set(self._complete(words, 3)), {str(package), str(subdir)})
            words = ["synex-immutable", "apt", "install", "tree", prefix]
            self.assertEqual(set(self._complete(words, 4)), {str(package), str(subdir)})
            for action in ("remove", "purge"):
                self.assertEqual(self._complete(["synex-immutable", "apt", action, prefix], 3), [])

    def test_gen_default_completion(self):
        self.assertIn("auto", self._complete(["synex-immutable", "gen-default", "a"], 2))

    def test_gen_delete_completion(self):
        self.assertIn("all", self._complete(["synex-immutable", "gen-delete", "a"], 2))

    def test_no_dynamic_generation_or_package_completion(self):
        self.assertEqual(self._complete(["synex-immutable", "seal", "g"], 2), [])
        self.assertEqual(self._complete(["synex-immutable", "apt", "install", "p"], 3), [])


if __name__ == "__main__":
    unittest.main()
