import shutil
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import ArchitectureError
from synex_immutable.syncpoint import MergePlan, Syncpoint


class FakeBtrfs:
    def __init__(self):
        self.uuids = {}
        self.next_uuid = 1

    def snapshot(self, source, destination):
        shutil.copytree(source, destination)
        self.next_uuid += 1
        self.uuids[str(destination)] = f"{self.next_uuid:036d}"

    def subvolume_uuid(self, path):
        return self.uuids.setdefault(str(path), f"{len(self.uuids) + 1:036d}")

    def set_readonly(self, path, readonly):
        pass

    def delete_subvolume(self, path):
        shutil.rmtree(path)


class SyncpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.top = Path(self.temporary.name)
        self.btrfs = FakeBtrfs()
        self.root = self.top / "root"
        self.state = self.top / "state"
        self.target_root = self.top / "target-root"
        self.target_state = self.top / "target-state"
        for path in (self.root, self.state, self.target_root, self.target_state):
            path.mkdir()
        for path in (self.state, self.target_state):
            (path / "etc").mkdir()
            (path / "etc/fstab").write_text(
                "UUID=x / btrfs ro,subvol=/@immutable-generations/gen-0001 0 0\n"
            )

    def _plan(self):
        return MergePlan(self.top / "base", self.top / "source", self.top / "target",
                         "gen-0001", "gen-0002")

    def _trees(self):
        for name in ("base", "source", "target"):
            (self.top / name).mkdir()
        for name in ("base", "source"):
            (self.top / name / "fstab").write_text(
                "UUID=x / btrfs ro,subvol=/@immutable-generations/gen-0001 0 0\n"
            )
        (self.top / "target/fstab").write_text(
            "UUID=x / btrfs ro,subvol=/@immutable-generations/gen-0002 0 0\n"
        )

    def test_base_is_captured_before_target_fstab_change_and_origin_is_verified(self):
        sync = Syncpoint(self.top, "gen-0002", self.btrfs)
        sync.create(self.root, self.state, self.target_root, self.target_state, "gen-0001")
        self.assertIn("gen-0001", (sync.path / "base/etc/fstab").read_text())
        self.assertEqual((sync.path / "metadata.json").stat().st_mode & 0o777, 0o600)
        sync.validate("gen-0001", self.root, self.state, self.target_root, self.target_state)
        self.btrfs.uuids[str(self.root)] = "other"
        with self.assertRaisesRegex(ArchitectureError, "origin_root_uuid mismatch"):
            sync.validate("gen-0001", self.root, self.state, self.target_root, self.target_state)
        sync.remove()
        self.assertFalse(sync.path.exists())

    def test_base_snapshot_comes_from_target_state(self):
        inherited = self.target_state / "etc/inherited.conf"
        inherited.write_text("captured target")
        active_only = self.state / "etc/active-after-target-snapshot.conf"
        active_only.write_text("not inherited")
        sync = Syncpoint(self.top, "gen-0002", self.btrfs)
        sync.create(self.root, self.state, self.target_root, self.target_state, "gen-0001")
        self.assertEqual((sync.path / "base/etc/inherited.conf").read_text(), "captured target")
        self.assertFalse((sync.path / "base/etc/active-after-target-snapshot.conf").exists())

    def test_source_precedence_preserves_target_only_files_and_adapts_fstab(self):
        self._trees()
        (self.top / "base/common").write_text("old")
        (self.top / "source/common").write_text("source")
        (self.top / "target/common").write_text("target")
        (self.top / "target/apt-only").write_text("apt")
        (self.top / "source/admin-only").write_text("admin")
        (self.top / "source/fstab").write_text(
            "UUID=x / btrfs ro,subvol=/@immutable-generations/gen-0001 0 0\n"
            "UUID=y /home ext4 defaults 0 0\n"
        )
        plan = self._plan()
        plan.apply()
        self.assertEqual((self.top / "target/common").read_text(), "source")
        self.assertEqual((self.top / "target/apt-only").read_text(), "apt")
        self.assertEqual((self.top / "target/admin-only").read_text(), "admin")
        self.assertIn("gen-0002", (self.top / "target/fstab").read_text())
        self.assertIn("/home", (self.top / "target/fstab").read_text())

    def _config_trees(self):
        self._trees()
        paths = []
        for tree in ("base", "source", "target"):
            path = self.top / tree / "synex-immutable/config"
            path.parent.mkdir()
            path.write_text("inherited policy")
            path.chmod(0o640)
            paths.append(path)
        return paths

    def test_synex_config_preserves_target_changes_and_source_metadata_is_ignored(self):
        base, source, target = self._config_trees()
        source.write_text("accidental SOURCE policy")
        source.chmod(0o600)
        target.write_text("intended TARGET policy")
        sibling = source.parent / "other.conf"
        sibling.write_text("ordinary SOURCE change")
        plan = self._plan()
        plan.apply()
        self.assertEqual(target.read_text(), "intended TARGET policy")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual((target.parent / sibling.name).read_text(), sibling.read_text())
        self.assertIn(("synex-immutable/config", "TARGET configuration preserved"), plan.report)

    def test_unchanged_target_policy_does_not_inherit_source_change_or_deletion(self):
        base, source, target = self._config_trees()
        source.write_text("new SOURCE policy")
        self._plan().apply()
        self.assertEqual(target.read_text(), base.read_text())
        source.unlink()
        self._plan().apply()
        self.assertEqual(target.read_text(), base.read_text())

    def test_missing_target_is_not_silently_recreated_from_source(self):
        _, source, target = self._config_trees()
        target.unlink()
        source.write_text("new SOURCE policy")
        self._plan().apply()
        self.assertFalse(target.exists())

    def test_source_parent_replacement_or_deletion_fails_before_mutation(self):
        _, source, target = self._config_trees()
        source.unlink()
        source.parent.rmdir()
        with self.assertRaisesRegex(ArchitectureError, "SOURCE directory change"):
            self._plan()
        source.parent.symlink_to(self.top / "base/synex-immutable")
        with self.assertRaisesRegex(ArchitectureError, "SOURCE directory change"):
            self._plan()
        self.assertEqual(target.read_text(), "inherited policy")

    def test_target_policy_hardlink_and_symlink_are_rejected(self):
        _, source, target = self._config_trees()
        alias = target.parent / "alias"
        os.link(target, alias)
        with self.assertRaisesRegex(ArchitectureError, "regular, unlinked"):
            self._plan()
        alias.unlink()
        target.unlink()
        target.symlink_to(source)
        with self.assertRaisesRegex(ArchitectureError, "regular, unlinked"):
            self._plan()

    def test_source_hardlink_group_does_not_reintroduce_config_action(self):
        _, source, target = self._config_trees()
        link = source.parent / "alias"
        os.link(source, link)
        source.write_text("changed SOURCE policy")
        target.write_text("changed SOURCE policy")
        target.chmod(0o640)
        source.chmod(0o600)
        plan = self._plan()
        self.assertNotIn("synex-immutable/config", plan.actions)
        plan.apply()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertTrue((target.parent / "alias").is_file())

    def test_account_uid_collision_is_detected_before_any_merge(self):
        self._trees()
        for name in ("base", "source", "target"):
            (self.top / name / "group").write_text("root:x:0:\n")
            (self.top / name / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
        (self.top / "source/group").write_text("root:x:0:\nadmin:x:1001:\n")
        (self.top / "source/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nadmin:x:1001:1001::/home/admin:/bin/sh\n"
        )
        (self.top / "target/group").write_text("root:x:0:\nservice:x:1001:\n")
        (self.top / "target/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nservice:x:1001:1001::/var/empty:/bin/false\n"
        )
        with self.assertRaisesRegex(ArchitectureError, "Account database synchronization conflict"):
            self._plan()
        self.assertFalse((self.top / "target/admin-only").exists())

    def test_compatible_account_changes_retain_service_user_and_password(self):
        self._trees()
        for name in ("base", "source", "target"):
            (self.top / name / "group").write_text("root:x:0:\n")
            (self.top / name / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            (self.top / name / "shadow").write_text("root:old:1:0:99999:7:::\n")
        (self.top / "source/shadow").write_text("root:new-secret:1:0:99999:7:::\n")
        (self.top / "source/group").write_text("root:x:0:\nadmin:x:1001:\n")
        (self.top / "source/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nadmin:x:1001:1001::/home/admin:/bin/sh\n"
        )
        (self.top / "source/shadow").write_text(
            "root:new-secret:1:0:99999:7:::\nadmin:!:1:0:99999:7:::\n"
        )
        (self.top / "source/shadow").chmod(0o640)
        (self.top / "target/group").write_text("root:x:0:\nservice:x:1002:\n")
        (self.top / "target/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nservice:x:1002:1002::/var/empty:/bin/false\n"
        )
        (self.top / "target/shadow").write_text(
            "root:old:1:0:99999:7:::\nservice:!:1:0:99999:7:::\n"
        )
        self._plan().apply()
        self.assertIn("admin:", (self.top / "target/passwd").read_text())
        self.assertIn("service:", (self.top / "target/passwd").read_text())
        self.assertIn("new-secret", (self.top / "target/shadow").read_text())
        self.assertEqual(stat.S_IMODE((self.top / "target/shadow").stat().st_mode), 0o640)

    def test_directory_deletion_with_target_only_file_is_rejected_during_planning(self):
        self._trees()
        (self.top / "base/admin").mkdir()
        (self.top / "target/admin").mkdir()
        (self.top / "base/admin/old").write_text("original")
        (self.top / "target/admin/old").write_text("original")
        (self.top / "target/admin/apt-only").write_text("keep")
        with self.assertRaisesRegex(ArchitectureError, "ambiguous /etc directory deletion"):
            self._plan()
        self.assertTrue((self.top / "target/admin/apt-only").exists())

    def test_source_symlink_is_copied_without_following_it(self):
        self._trees()
        (self.top / "source/link").symlink_to("/etc/shadow")
        self._plan().apply()
        self.assertTrue((self.top / "target/link").is_symlink())
        self.assertEqual((self.top / "target/link").readlink(), Path("/etc/shadow"))

    def test_source_file_metadata_and_initramfs_change_are_detected(self):
        self._trees()
        (self.top / "source/initramfs-tools").mkdir()
        setting = self.top / "source/initramfs-tools/modules"
        setting.write_text("btrfs\n")
        setting.chmod(0o640)
        plan = self._plan()
        self.assertTrue(plan.regenerate_initramfs)
        plan.apply()
        copied = self.top / "target/initramfs-tools/modules"
        self.assertEqual(copied.read_text(), "btrfs\n")
        self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o640)

    def test_source_touch_does_not_replace_target_content(self):
        self._trees()
        base = self.top / "base/settings"
        source = self.top / "source/settings"
        target = self.top / "target/settings"
        base.write_text("base")
        source.write_text("base")
        target.write_text("apt update")
        source.touch()
        plan = self._plan()
        self.assertNotIn("settings", plan.actions)
        plan.apply()
        self.assertEqual(target.read_text(), "apt update")

    def test_source_metadata_change_preserves_target_content_and_applies_mode(self):
        self._trees()
        base = self.top / "base/settings"
        source = self.top / "source/settings"
        target = self.top / "target/settings"
        base.write_text("base")
        source.write_text("base")
        target.write_text("apt update")
        source.chmod(0o640)
        plan = self._plan()
        self.assertEqual(plan.actions["settings"][0], "metadata")
        plan.apply()
        self.assertEqual(target.read_text(), "apt update")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_hardlinks_are_preserved_for_source_files_copied_as_a_group(self):
        self._trees()
        (self.top / "base/first").write_text("old")
        os.link(self.top / "base/first", self.top / "base/second")
        (self.top / "source/first").write_text("new")
        os.link(self.top / "source/first", self.top / "source/second")
        (self.top / "target/first").write_text("old")
        os.link(self.top / "target/first", self.top / "target/second")
        self._plan().apply()
        self.assertEqual((self.top / "target/first").read_text(), "new")
        self.assertEqual((self.top / "target/second").read_text(), "new")
        self.assertEqual((self.top / "target/first").stat().st_ino,
                         (self.top / "target/second").stat().st_ino)

    def test_xattrs_are_preserved_when_source_file_is_copied(self):
        self._trees()
        source = self.top / "source/xattr.conf"
        source.write_text("source")
        os.setxattr(source, b"user.synex-test", b"metadata")
        plan = self._plan()
        plan.apply()
        target = self.top / "target/xattr.conf"
        self.assertEqual(os.getxattr(target, b"user.synex-test"), b"metadata")

    def test_missing_or_invalid_source_fstab_rejects_seal_plan(self):
        self._trees()
        (self.top / "source/fstab").unlink()
        with self.assertRaisesRegex(ArchitectureError, "fstab must remain a regular file"):
            self._plan()
        (self.top / "source/fstab").write_text("UUID=x / btrfs defaults 0 0\n")
        with self.assertRaisesRegex(Exception, "fstab root entry"):
            self._plan()
        self.assertIn("gen-0002", (self.top / "target/fstab").read_text())

    def test_symlink_parent_cannot_be_used_for_traversal(self):
        self._trees()
        (self.top / "base/dir").mkdir()
        (self.top / "source/dir").mkdir()
        (self.top / "source/dir/setting").write_text("safe")
        (self.top / "target/dir").symlink_to("/tmp")
        with self.assertRaises(ArchitectureError):
            self._plan()

    def test_unsupported_filesystem_object_is_rejected(self):
        self._trees()
        os.mkfifo(self.top / "source/fifo")
        with self.assertRaisesRegex(ArchitectureError, "unsupported filesystem object"):
            self._plan()

    def test_account_conflict_does_not_disclose_password_hash(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "group").write_text("root:x:0:\n")
            (self.top / tree / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            (self.top / tree / "shadow").write_text("root:basehash:1:0:99999:7:::\n")
        (self.top / "source/shadow").write_text("root:sourcehash:1:0:99999:7:::\n")
        (self.top / "target/shadow").write_text("root:targethash:1:0:99999:7:::\n")
        with self.assertRaises(ArchitectureError) as raised:
            self._plan()
        self.assertIn("shadow identity root", str(raised.exception))
        for secret in ("basehash", "sourcehash", "targethash"):
            self.assertNotIn(secret, str(raised.exception))

    def test_new_group_gid_collision_is_rejected(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "group").write_text("root:x:0:\n")
            (self.top / tree / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
        (self.top / "source/group").write_text("root:x:0:\nfirst:x:2000:\n")
        (self.top / "target/group").write_text("root:x:0:\nsecond:x:2000:\n")
        with self.assertRaisesRegex(ArchitectureError, "GID 2000"):
            self._plan()

    def test_overlapping_subordinate_ranges_are_rejected(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "group").write_text("root:x:0:\nfirst:x:1001:\nsecond:x:1002:\n")
            (self.top / tree / "passwd").write_text(
                "root:x:0:0:root:/root:/bin/sh\n"
                "first:x:1001:1001::/home/first:/bin/sh\n"
                "second:x:1002:1002::/home/second:/bin/sh\n"
            )
        (self.top / "source/subuid").write_text("first:100000:65536\n")
        (self.top / "target/subuid").write_text("second:120000:65536\n")
        with self.assertRaisesRegex(ArchitectureError, "overlapping subuid ranges"):
            self._plan()

    def test_subordinate_ranges_accept_name_and_numeric_account_owners(self):
        self._trees()
        passwd = "root:x:0:0:root:/root:/bin/sh\nuser:x:1001:1001::/home/user:/bin/sh\n"
        group = "root:x:0:\nuser:x:1001:\n"
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text(passwd)
            (self.top / tree / "group").write_text(group)
        (self.top / "source/subuid").write_text("user:100000:65536\n")
        (self.top / "target/subgid").write_text("1001:200000:65536\n")
        merged = self._plan().accounts
        self.assertIn(b"user:100000:65536", merged["subuid"])
        self.assertIn(b"1001:200000:65536", merged["subgid"])

    def test_preexisting_primary_group_inconsistency_is_preserved_but_new_one_fails(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text("user:x:1001:1001::/home/user:/bin/sh\n")
            (self.top / tree / "group").write_text("staff:x:2000:\n")
        # The missing GID is historical and unchanged, so unrelated synchronization is allowed.
        self._plan()
        # A GID that existed in BASE becomes missing after a group deletion.
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text("user:x:1001:2000::/home/user:/bin/sh\n")
        (self.top / "base/group").write_text("staff:x:2000:\n")
        (self.top / "source/group").write_text("")
        with self.assertRaisesRegex(ArchitectureError, "primary GID 2000"):
            self._plan()

    def test_preexisting_orphan_shadow_and_gshadow_records_are_preserved(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            (self.top / tree / "group").write_text("root:x:0:\n")
            (self.top / tree / "shadow").write_text("root:!:1:0:99999:7:::\nlegacy:!:1:0:99999:7:::\n")
            (self.top / tree / "gshadow").write_text("root:::\nlegacy:::\n")
        self._plan()

    def test_new_orphan_shadow_record_is_rejected(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            (self.top / tree / "group").write_text("root:x:0:\n")
            (self.top / tree / "shadow").write_text("root:!:1:0:99999:7:::\n")
        (self.top / "source/shadow").write_text(
            "root:!:1:0:99999:7:::\nnew-orphan:!:1:0:99999:7:::\n"
        )
        with self.assertRaisesRegex(ArchitectureError, "shadow identity new-orphan has no passwd"):
            self._plan()

    def test_group_and_gshadow_member_relations_are_validated_after_merge(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            (self.top / tree / "group").write_text("root:x:0:\n")
            (self.top / tree / "gshadow").write_text("root:::\n")
        (self.top / "target/group").write_text("root:x:0:missing-user\n")
        with self.assertRaisesRegex(ArchitectureError, "group root references missing user"):
            self._plan()
        (self.top / "target/group").write_text("root:x:0:\n")
        (self.top / "target/gshadow").write_text("root:::missing-user\n")
        with self.assertRaisesRegex(ArchitectureError, "gshadow root references missing user"):
            self._plan()

    def test_numeric_subordinate_owner_removed_by_uid_change_is_rejected(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text(
                "root:x:0:0:root:/root:/bin/sh\nuser:x:1001:1001::/home/user:/bin/sh\n"
            )
            (self.top / tree / "group").write_text("root:x:0:\nuser:x:1001:\n")
        (self.top / "base/subuid").write_text("1001:100000:65536\n")
        (self.top / "source/subuid").write_text("1001:100000:65536\n")
        (self.top / "target/subuid").write_text("1001:100000:65536\n")
        (self.top / "source/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nuser:x:1002:1001::/home/user:/bin/sh\n"
        )
        with self.assertRaisesRegex(ArchitectureError, "subuid identity 1001 has no passwd"):
            self._plan()

    def test_subgid_owner_is_user_not_group(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text(
                "user:x:1001:100::/home/user:/bin/sh\n"
            )
            (self.top / tree / "group").write_text("users:x:100:\n")
        for owner in ("user", "1001"):
            with self.subTest(owner=owner):
                record = f"{owner}:200000:65536\n"
                (self.top / "source/subgid").write_text(record)
                self.assertEqual(
                    self._plan().accounts["subgid"], record.encode()
                )

    def test_existing_secret_record_cannot_become_orphan(self):
        self._trees()
        for tree in ("base", "source", "target"):
            (self.top / tree / "passwd").write_text(
                "user:x:1001:100::/home/user:/bin/sh\n"
            )
            (self.top / tree / "group").write_text(
                "users:x:100:\nextra:x:200:\n"
            )
            (self.top / tree / "shadow").write_text(
                "user:!:1:0:99999:7:::\n"
            )
            (self.top / tree / "gshadow").write_text(
                "users:::\nextra:::\n"
            )
        passwd = self.top / "source/passwd"
        original = passwd.read_text()
        passwd.write_text("")
        with self.assertRaisesRegex(
            ArchitectureError, "shadow identity user has no passwd"
        ):
            self._plan()
        passwd.write_text(original)
        (self.top / "source/group").write_text("users:x:100:\n")
        with self.assertRaisesRegex(
            ArchitectureError, "gshadow identity extra has no group"
        ):
            self._plan()

    def test_rollback_restores_modified_target_and_allows_retry(self):
        sync = Syncpoint(self.top, "gen-0002", self.btrfs)
        sync.create(self.root, self.state, self.target_root, self.target_state, "gen-0001")
        sync.capture(self.state, self.target_root, self.target_state)
        (self.target_state / "etc/fstab").write_text("corrupted")
        sync.restore(self.target_root, self.target_state)
        self.assertIn("gen-0001", (self.target_state / "etc/fstab").read_text())
        sync.validate("gen-0001", self.root, self.state, self.target_root, self.target_state)
        sync.remove()

    def test_interrupted_restore_keeps_rollback_snapshots_for_retry(self):
        sync = Syncpoint(self.top, "gen-0002", self.btrfs)
        sync.create(self.root, self.state, self.target_root, self.target_state, "gen-0001")
        sync.capture(self.state, self.target_root, self.target_state)
        (self.target_state / "etc/changed").write_text("partial")
        original_delete = self.btrfs.delete_subvolume
        failed = {"once": False}

        def fail_state_delete_once(path):
            if Path(path) == self.target_state and not failed["once"]:
                failed["once"] = True
                raise RuntimeError("simulated restore interruption")
            original_delete(path)

        self.btrfs.delete_subvolume = fail_state_delete_once
        with self.assertRaisesRegex(RuntimeError, "restore interruption"):
            sync.restore(self.target_root, self.target_state)
        self.assertEqual(sync.phase(), "restoring")
        self.assertTrue((sync.path / "rollback-root").is_dir())
        self.assertTrue((sync.path / "rollback-state").is_dir())
        sync.restore(self.target_root, self.target_state)
        self.assertEqual(sync.phase(), "ready")
        self.assertFalse((sync.path / "rollback-root").exists())
        self.assertFalse((sync.path / "rollback-state").exists())
        self.assertFalse((self.target_state / "etc/changed").exists())

    def test_interrupted_publication_requires_review_before_automatic_restore(self):
        sync = Syncpoint(self.top, "gen-0002", self.btrfs)
        sync.create(self.root, self.state, self.target_root, self.target_state, "gen-0001")
        sync.capture(self.state, self.target_root, self.target_state)
        sync.mark_publishing()
        with self.assertRaisesRegex(ArchitectureError, "interrupted during GRUB publication"):
            sync.restore(self.target_root, self.target_state)
        sync.mark_unpublished()
        sync.restore(self.target_root, self.target_state)
        sync.remove()
