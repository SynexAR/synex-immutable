import subprocess
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT / "src/bin/synex-immutable"


class CliHelpTests(unittest.TestCase):
    def _help(self, *arguments):
        result = subprocess.run(
            [str(LAUNCHER), *arguments, "--help"],
            check=True,
            text=True,
            capture_output=True,
        )
        self.assertIn("usage:", result.stdout)
        return result.stdout

    def test_main_help_and_version_do_not_require_root(self):
        help_result = subprocess.run(
            [str(LAUNCHER), "--help"], check=True, text=True, capture_output=True
        )
        version_result = subprocess.run(
            [str(LAUNCHER), "--version"], check=True, text=True, capture_output=True
        )
        self.assertIn("Manage Synex Immutable transactional Btrfs generations.", help_result.stdout)
        self.assertRegex(version_result.stdout, r"^synex-immutable [0-9]+\.[0-9]+\.[0-9]+-")

    def test_all_top_level_help_has_a_description(self):
        expected = {
            "status": "Validate the running Synex Immutable architecture",
            "list": "List Synex Immutable generations",
            "config-edit": "Edit the configuration of the only pending generation",
            "create": "Create a new writable pending generation",
            "seal": "Synchronize /etc, validate, seal and publish",
            "discard": "Discard a writable pending generation",
            "gen-upgrade": "Create, fully upgrade and seal",
            "gen-delete": "Safely delete eligible sealed generations",
            "gen-default": "Select the generation used for the next normal boot",
            "gen-clean": "Apply KEEP_GENERATIONS",
            "apt": "Run controlled apt-get operations",
        }
        for command, description in expected.items():
            with self.subTest(command=command):
                self.assertIn(description, self._help(command))

    def test_seal_and_discard_explain_optional_pending_generation(self):
        seal_help = self._help("seal")
        discard_help = self._help("discard")
        self.assertIn("optional generation name (gen-NNNN)", seal_help)
        self.assertIn("seal the only", seal_help)
        self.assertIn("pending generation", seal_help)
        self.assertIn("optional generation name (gen-NNNN)", discard_help)
        self.assertIn("discard the", discard_help)
        self.assertIn("only pending generation", discard_help)
        self.assertIn("pending generation", discard_help)

    def test_generation_argument_help_is_preserved(self):
        self.assertIn("generation number (0001), inclusive range (0001-0003), or all", self._help("gen-delete"))
        self.assertIn("generation number (0001) or auto", self._help("gen-default"))

    def test_apt_action_help_is_specific(self):
        self.assertIn("Refresh APT package indexes", self._help("apt", "update"))
        self.assertIn("Upgrade installed packages", self._help("apt", "upgrade"))
        self.assertIn("Perform a full APT upgrade", self._help("apt", "full-upgrade"))

    def test_apt_package_help_reflects_validators(self):
        install = self._help("apt", "install")
        remove = self._help("apt", "remove")
        purge = self._help("apt", "purge")
        self.assertIn("package name(s) or absolute path(s) to local .deb files", install)
        self.assertIn("package name(s) to remove", remove)
        self.assertIn("package name(s) to purge", purge)
        self.assertNotIn(".deb", remove)
        self.assertNotIn(".deb", purge)
