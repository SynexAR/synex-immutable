import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import ArchitectureError
from synex_immutable.health import GenerationIdentity, HealthEpisode, HealthStore


ROOT_UUID = "a3edb5f0-0294-ec47-8ca8-fdda62df25a2"
STATE_UUID = "b3edb5f0-0294-ec47-8ca8-fdda62df25a3"
ORIGIN_ROOT_UUID = "c3edb5f0-0294-ec47-8ca8-fdda62df25a4"
ORIGIN_STATE_UUID = "d3edb5f0-0294-ec47-8ca8-fdda62df25a5"


class HealthStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = HealthStore(Path(self.temp.name) / "health", owner_uid=os.geteuid())
        self.identity = GenerationIdentity(
            "gen-0002", ROOT_UUID, STATE_UUID, "gen-0001", ORIGIN_ROOT_UUID, ORIGIN_STATE_UUID
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_identity_is_root_owned_strict_and_paired_by_uuid(self):
        self.store.write_generation(self.identity)
        self.assertEqual(self.store.read_generation("gen-0002"), self.identity)
        path = self.store.generation_path("gen-0002")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_root_identity_marker_is_durable_and_bound_to_both_subvolumes(self):
        root = Path(self.temp.name) / "root"
        root.mkdir()
        self.store.write_root_identity(root, ROOT_UUID, STATE_UUID)
        self.store.validate_root_identity(root, self.identity)
        self.assertEqual(
            (root / ".synex-immutable/identity").read_text(),
            f"root_uuid={ROOT_UUID}\nstate_uuid={STATE_UUID}\n",
        )
        self.assertEqual((root / ".synex-immutable/identity").stat().st_mode & 0o777, 0o444)

    def test_identity_marker_rejects_symlink(self):
        root = Path(self.temp.name) / "root"
        root.mkdir()
        (root / ".synex-immutable").symlink_to(Path(self.temp.name))
        with self.assertRaises(ArchitectureError):
            self.store.write_root_identity(root, ROOT_UUID, STATE_UUID)

    def test_confirmation_marker_is_the_single_uuid_authority(self):
        self.store.ensure()
        self.assertFalse(self.store.is_confirmed(ROOT_UUID))
        self.store.confirm(ROOT_UUID)
        self.assertTrue(self.store.is_confirmed(ROOT_UUID))
        marker = self.store.confirmation_path(ROOT_UUID)
        self.assertEqual(marker.read_text(), f"{ROOT_UUID}\n")
        self.assertEqual(marker.stat().st_mode & 0o777, 0o644)

    def test_confirmation_symlink_or_wrong_identity_fails_closed(self):
        self.store.ensure()
        marker = self.store.confirmation_path(ROOT_UUID)
        marker.symlink_to(self.store.path / "episode.conf")
        with self.assertRaises(ArchitectureError):
            self.store.is_confirmed(ROOT_UUID)

    def test_episode_record_validates_candidate_origin_and_budget(self):
        self.store.write_episode(
            HealthEpisode(
                "e3edb5f0-0294-ec47-8ca8-fdda62df25a6", "gen-0002", ROOT_UUID,
                STATE_UUID, "gen-0001", ORIGIN_ROOT_UUID, ORIGIN_STATE_UUID, 7,
            )
        )
        episode = self.store.read_episode()
        self.assertEqual(episode.candidate_generation, "gen-0002")
        self.assertEqual(episode.origin_generation, "gen-0001")
        self.assertEqual(episode.attempts, 7)
        self.store.write_episode(None)
        self.assertIsNone(self.store.read_episode())

    def test_reused_generation_name_cannot_inherit_identity(self):
        self.store.write_generation(self.identity)
        replacement = GenerationIdentity("gen-0002", ORIGIN_ROOT_UUID, ORIGIN_STATE_UUID)
        with self.assertRaises(ArchitectureError):
            self.store.write_generation(replacement)

    def test_symlink_metadata_and_malformed_fields_are_rejected(self):
        self.store.ensure()
        path = self.store.generation_path("gen-0002")
        path.symlink_to(Path(self.temp.name) / "external")
        with self.assertRaises(ArchitectureError):
            self.store.write_generation(self.identity)
        path.unlink()
        path.write_text("version=1\ngeneration=gen-0002\n", encoding="ascii")
        path.chmod(0o600)
        with self.assertRaises(ArchitectureError):
            self.store.read_generation("gen-0002")

    def test_last_result_is_bound_to_root_identity_and_boot_id(self):
        record = {"boot_id": "e3edb5f0-0294-ec47-8ca8-fdda62df25a7", "health": "HEALTHY"}
        self.store.write_boot_result(ROOT_UUID, record)
        self.assertEqual(self.store.read_boot_result(ROOT_UUID), record)
        self.assertIsNone(self.store.read_boot_result(ORIGIN_ROOT_UUID))

