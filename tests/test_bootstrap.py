import os
import sys
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.bootstrap import bootstrap_gen1
from synex_immutable.errors import ArchitectureError
from synex_immutable.health import HealthStore
from synex_immutable.state import STATE_VAR_RELATIVE_PATHS


class BootstrapBtrfs:
    def __init__(self, top):
        self.top = top

    @contextmanager
    def mounted_top_level(self, _device, *, readonly):
        self.readonly_top = readonly
        yield self.top

    def property_readonly(self, _path):
        return False

    def subvolume_uuid(self, path):
        if path.name == "gen-0001" and path.parent.name == "@immutable-generations":
            return "a3edb5f0-0294-ec47-8ca8-fdda62df25a2"
        return "b3edb5f0-0294-ec47-8ca8-fdda62df25a3"


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.top = Path(self.temp.name)
        root = self.top / "@immutable-generations/gen-0001"
        state = self.top / "@immutable-state/gen-0001"
        root.mkdir(parents=True)
        state.mkdir(parents=True)
        (state / "etc").mkdir()
        for relative in STATE_VAR_RELATIVE_PATHS:
            (state / relative).mkdir(parents=True, exist_ok=True)
        (self.top / "@grub").mkdir(mode=0o755)
        (self.top / "@grub").chmod(0o755)
        self.btrfs = BootstrapBtrfs(self.top)
        self.store_path = self.top / "@grub/synex-health"

    def tearDown(self):
        self.temp.cleanup()

    def factory(self, path):
        return HealthStore(path, owner_uid=os.geteuid())

    def test_gen1_registers_identity_without_origin_or_confirmation(self):
        identity = bootstrap_gen1(
            "/dev/fake", btrfs=self.btrfs, health_store_factory=self.factory
        )

        self.assertEqual(identity.generation, "gen-0001")
        self.assertIsNone(identity.origin_generation)
        self.assertFalse(self.btrfs.readonly_top)
        store = self.factory(self.store_path)
        self.assertEqual(store.read_generation("gen-0001"), identity)
        self.assertFalse(store.is_confirmed(identity.root_uuid))
        self.assertIsNone(store.read_episode())

    def test_bootstrap_rejects_non_v2_state_without_writing_identity(self):
        for relative in STATE_VAR_RELATIVE_PATHS:
            path = self.top / "@immutable-state/gen-0001" / relative
            path.rmdir()

        with self.assertRaises(ArchitectureError):
            bootstrap_gen1(
                "/dev/fake", btrfs=self.btrfs, health_store_factory=self.factory
            )

        self.assertFalse(self.store_path.exists())

    def test_bootstrap_rejects_a_device_argument_that_could_be_an_option(self):
        with self.assertRaises(ArchitectureError):
            bootstrap_gen1("--help", btrfs=self.btrfs, health_store_factory=self.factory)


if __name__ == "__main__":
    unittest.main()
