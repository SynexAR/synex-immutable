import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from synex_immutable.health import detect_boot_count_capability


class HealthCapabilityTests(unittest.TestCase):
    def probe(self, *, firmware="efi", abstraction="", version="grub-script-check (GRUB) 2.14-3~bpo13+synex1",
              device="/dev/vda2", descriptor="512+1"):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "grubenv"
            contents = f"env_block={descriptor}\n" if descriptor else ""
            env.write_text("# GRUB Environment Block\n" + contents + "#" * 64)
            drive = "(hd0,gpt2)" if firmware == "efi" else "(hd0,msdos2)"
            responses = {
                ("grub-script-check", "--version"): version,
                ("grub-probe", "--target=fs"): "btrfs",
                ("grub-probe", "--target=abstraction"): abstraction,
                ("grub-probe", "--target=device"): device,
                ("grub-probe", "--target=drive"): drive,
                ("blockdev", "--getss"): "512",
                ("grub-editenv", str(env)): contents,
            }

            def run(argv):
                return subprocess.CompletedProcess(argv, 0, responses[tuple(argv[:2])], "")

            is_dir = Path.is_dir
            is_file = Path.is_file

            def mocked_dir(path):
                return firmware == "efi" if str(path) == "/sys/firmware/efi" else is_dir(path)

            def mocked_file(path):
                if str(path) in ("/usr/lib/grub/i386-pc/regexp.mod", "/usr/lib/grub/x86_64-efi/regexp.mod"):
                    return True
                return is_file(path)

            with patch("shutil.which", return_value="/usr/bin/tool"), patch.object(Path, "is_dir", mocked_dir), patch.object(Path, "is_file", mocked_file):
                return detect_boot_count_capability("/dev/vda2", command_runner=run, grub_env=env)

    def test_validated_version_and_direct_btrfs_are_recognized_on_uefi_and_bios(self):
        for firmware in ("efi", "pc"):
            with self.subTest(firmware=firmware):
                capability = self.probe(firmware=firmware)
                self.assertTrue(capability.supported, capability.reason)
                self.assertEqual(capability.backend, firmware)
                self.assertEqual(capability.capacity_bytes, 512)
                self.assertGreater(capability.free_bytes, 3)

    def test_luks2_does_not_enable_boot_count(self):
        self.assertFalse(self.probe(abstraction="cryptodisk\nluks2", descriptor="").supported)

    def test_unvalidated_version_device_and_missing_descriptor_remain_diagnostic(self):
        self.assertFalse(self.probe(version="grub-script-check (GRUB) 2.12").supported)
        self.assertFalse(self.probe(device="/dev/vda1").supported)
        self.assertFalse(self.probe(descriptor="").supported)
