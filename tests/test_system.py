import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import ArchitectureError
from synex_immutable.system import parse_cmdline, parse_mount_source


class SystemParsingTests(unittest.TestCase):
    def test_cmdline_current_generation(self):
        cmdline = "BOOT_IMAGE=/boot/vmlinuz root=UUID=x ro synex_immutable=1 rootflags=subvol=@immutable-generations/gen-0001"
        self.assertEqual(parse_cmdline(cmdline), "gen-0001")

    def test_cmdline_accepts_leading_subvolume_slash(self):
        self.assertEqual(
            parse_cmdline("synex_immutable=1 rootflags=subvol=/@immutable-generations/gen-0002"),
            "gen-0002",
        )

    def test_cmdline_rejects_ambiguous_rootflags(self):
        with self.assertRaises(ArchitectureError):
            parse_cmdline(
                "synex_immutable=1 rootflags=subvol=@immutable-generations/gen-0001 "
                "rootflags=subvol=@immutable-generations/gen-0002"
            )

    def test_cmdline_rejects_missing_marker(self):
        with self.assertRaises(ArchitectureError):
            parse_cmdline("rootflags=subvol=@immutable-generations/gen-0001")

    def test_mount_source_device_is_not_hardcoded(self):
        self.assertEqual(
            parse_mount_source("/dev/mapper/synex-root[/@immutable-generations/gen-0001]"),
            ("/dev/mapper/synex-root", "/@immutable-generations/gen-0001"),
        )
