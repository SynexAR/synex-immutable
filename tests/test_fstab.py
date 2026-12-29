import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import UsageError
from synex_immutable.fstab import modify_root_subvolume, root_entry


ROOT_FSTAB = """# root
UUID=abc / btrfs defaults,subvol=/@immutable-generations/gen-0001,ro 0 0
UUID=abc /home btrfs defaults,subvol=/@home 0 0
tmpfs /tmp tmpfs defaults 0 0
"""


class FstabTests(unittest.TestCase):
    def test_controlled_root_change(self):
        result = modify_root_subvolume(ROOT_FSTAB, "gen-0001", "gen-0002")
        self.assertIn("subvol=/@immutable-generations/gen-0002,ro", result)
        self.assertNotIn("subvol=/@immutable-generations/gen-0001,ro", result)
        root_entry(result, "gen-0002")

    def test_zero_compatible_root_entries_rejected(self):
        text = ROOT_FSTAB.replace("subvol=/@immutable-generations/gen-0001", "subvol=/@other")
        with self.assertRaises(UsageError):
            modify_root_subvolume(text, "gen-0001", "gen-0002")

    def test_multiple_root_entries_rejected(self):
        text = ROOT_FSTAB + "UUID=abc / btrfs defaults,subvol=/@immutable-generations/gen-0001,ro 0 0\n"
        with self.assertRaises(UsageError):
            modify_root_subvolume(text, "gen-0001", "gen-0002")

    def test_root_without_ro_rejected(self):
        text = ROOT_FSTAB.replace(",ro 0 0", " 0 0")
        with self.assertRaises(UsageError):
            modify_root_subvolume(text, "gen-0001", "gen-0002")
