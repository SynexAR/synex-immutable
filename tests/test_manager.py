import contextlib
import io
import shutil
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable import cli
from synex_immutable.apt import AptManager
from synex_immutable.errors import ArchitectureError, MountCleanupError, SynexError, UsageError
from synex_immutable.config import SynexConfig, load_config
from synex_immutable.manager import GenerationManager
from synex_immutable.state import STATE_VAR_RELATIVE_PATHS
from synex_immutable.system import ArchitectureInfo
from synex_immutable.syncpoint import Syncpoint
from synex_immutable.health import BootCountCapability, GenerationIdentity, HealthEpisode, HealthStore


class FakeBtrfs:
    """Filesystem-backed fake for orchestration tests; no Btrfs commands."""

    def __init__(self, top):
        self.top = top
        self.properties = {}
        self.snapshot_sources = []
        self.delete_calls = []
        self.snapshot_count = 0
        self.fail_on_snapshot = None
        self.fail_on_delete = None
        self.delete_count = 0
        self.mount_calls = []
        self.uuids = {}
        self.uuid_counter = 0

    @contextmanager
    def mounted_top_level(self, device, *, readonly):
        self.mount_calls.append((device, readonly))
        yield self.top

    def property_readonly(self, path):
        return self.properties[str(path)]

    def snapshot(self, source, destination):
        self.snapshot_count += 1
        if self.fail_on_snapshot == self.snapshot_count:
            raise RuntimeError("simulated snapshot failure")
        self.snapshot_sources.append((Path(source), Path(destination)))
        shutil.copytree(source, destination)
        self.properties[str(destination)] = False
        self.uuid_counter += 1
        self.uuids[str(destination)] = str(uuid.UUID(int=self.uuid_counter))

    def subvolume_uuid(self, path):
        key = str(path)
        if key not in self.uuids:
            self.uuid_counter += 1
            self.uuids[key] = str(uuid.UUID(int=self.uuid_counter))
        return self.uuids[key]

    def delete_subvolume(self, path):
        path = Path(path)
        self.delete_calls.append(path)
        self.delete_count += 1
        if self.fail_on_delete == self.delete_count:
            raise RuntimeError("simulated delete failure")
        shutil.rmtree(path)
        self.properties.pop(str(path), None)
        if hasattr(self, "events"):
            self.events.append(f"delete:{path.name}")

    def set_readonly(self, path, readonly):
        self.properties[str(path)] = readonly
        if hasattr(self, "events"):
            self.events.append("set_readonly")


class ExistingFixtureSyncpoint:
    """Old manager fixtures exercise the previously covered seal mechanics."""

    def __init__(self, top, generation, btrfs):
        self.top = top
        self.generation = generation
        self.path = top / "@immutable-syncpoints-fixture" / generation
        self._phase = "ready"

    def create(self, *args):
        pass

    def validate(self, *args):
        pass

    def validate_origin(self, *args):
        pass

    def validate_pair(self, *args, **kwargs):
        return {"phase": self._phase}

    def phase(self):
        return self._phase

    def validate_for_removal(self, *args, **kwargs):
        return {"phase": self._phase}

    def restore(self, *args, **kwargs):
        pass

    def mark_publishing(self):
        self._phase = "publishing"

    def mark_unpublished(self):
        self._phase = "applying"

    def mark_committed(self):
        self._phase = "committed"

    def capture_source(self, source_state):
        self.path.mkdir(parents=True, exist_ok=True)
        for name in ("base", "source"):
            destination = self.path / name
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source_state, destination)

    def begin_apply(self, target_root, target_state):
        self._phase = "applying"
        for name, source in (("rollback-root", target_root), ("rollback-state", target_state)):
            destination = self.path / name
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source, destination)

    def clear_source(self):
        source = self.path / "source"
        if source.exists():
            shutil.rmtree(source)

    def capture(self, source_state, *args):
        self.path.mkdir(parents=True, exist_ok=True)
        for name in ("base", "source"):
            destination = self.path / name
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source_state, destination)
        self._phase = "applying"

    def restore(self, *args, **kwargs):
        self._phase = "ready"
        for name in ("source", "rollback-root", "rollback-state"):
            path = self.path / name
            if path.exists():
                shutil.rmtree(path)

    def remove(self):
        if self.path.exists():
            shutil.rmtree(self.path)


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.top = Path(self.tempdir.name)
        self.grub_cfg = self.top / "grub.cfg"
        self.grub_env = self.top / "grubenv"
        self.grub_env.touch()
        (self.top / "@immutable-generations").mkdir()
        (self.top / "@immutable-state").mkdir()
        self.fake = FakeBtrfs(self.top)
        self.fake.events = []
        self.active_var = self.top / "active-var"
        for relative in STATE_VAR_RELATIVE_PATHS:
            (self.active_var / relative.relative_to("var")).mkdir(parents=True, exist_ok=True)
        self.info = ArchitectureInfo(
            current="gen-0001",
            root_device="/dev/fake",
            root_generation="@immutable-generations/gen-0001",
            root_readonly=True,
            state_generation="@immutable-state/gen-0001",
            etc_writable=True,
            validation_errors=(),
        )

    def tearDown(self):
        self.tempdir.cleanup()

    @staticmethod
    def config_text(keep=5, *, required="", checks="ENABLED", timeout=120, attempts=3):
        return (
            f"KEEP_GENERATIONS={keep}\n"
            f"SYNEX_HEALTH_CHECKS={checks}\n"
            f"HEALTH_CHECK_TIMEOUT={timeout}\n"
            f"BOOT_ATTEMPTS={attempts}\n"
            f'REQUIRED_SERVICES="{required}"\n'
        )

    def add_generation(self, name, *, root_readonly=True, state_readonly=False):
        root = self.top / "@immutable-generations" / name
        state = self.top / "@immutable-state" / name
        root.mkdir()
        (root / "boot").mkdir()
        state.mkdir()
        (state / "etc").mkdir()
        (state / "etc" / "fstab").write_text(
            f"UUID=x / btrfs defaults,subvol=/@immutable-generations/{name},ro 0 0\n",
            encoding="utf-8",
        )
        self.fake.properties[str(root)] = root_readonly
        self.fake.properties[str(state)] = state_readonly

    def manager(self):
        def runner(argv):
            output = ""
            if argv[0] == "grub-editenv":
                values = dict(line.split("=", 1) for line in self.grub_env.read_text().splitlines() if "=" in line)
                if argv[2] == "list":
                    output = self.grub_env.read_text()
                elif argv[2] in ("set", "unset"):
                    for arg in argv[3:]:
                        if argv[2] == "set":
                            name, value = arg.split("=", 1)
                            values[name] = value
                        else:
                            values.pop(arg, None)
                    self.grub_env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
            return type("Result", (), {"stdout": output, "stderr": "", "returncode": 0})()
        return GenerationManager(
            btrfs=self.fake,
            active_var=self.active_var,
            command_runner=runner,
            package_lock_factory=nullcontext,
            grub_cfg=self.grub_cfg,
            grub_env=self.grub_env,
            syncpoint_factory=ExistingFixtureSyncpoint,
            health_store=HealthStore(self.top / "health-store", owner_uid=os.geteuid()),
        )

    def test_create_gen2_from_current_gen1(self):
        self.add_generation("gen-0001")
        current_fstab = (self.top / "@immutable-state/gen-0001/etc/fstab").read_text()

        result = self.manager().create(self.info)

        self.assertEqual(result, "gen-0002")
        self.assertEqual(current_fstab, (self.top / "@immutable-state/gen-0001/etc/fstab").read_text())
        next_fstab = (self.top / "@immutable-state/gen-0002/etc/fstab").read_text()
        self.assertIn("subvol=/@immutable-generations/gen-0002", next_fstab)
        self.assertIn(",ro", next_fstab)
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-state/gen-0002"))
        self.assertEqual(self.fake.snapshot_sources[0][0].name, "gen-0001")

    def test_rollback_current_gen1_uses_gen4(self):
        for name in ("gen-0001", "gen-0002", "gen-0003"):
            self.add_generation(name)

        result = self.manager().create(self.info)

        self.assertEqual(result, "gen-0004")
        self.assertEqual(self.fake.snapshot_sources[0][0].name, "gen-0001")

    def test_root_without_state_aborts_before_snapshot(self):
        self.add_generation("gen-0001")
        root_only = self.top / "@immutable-generations/gen-0002"
        root_only.mkdir()
        self.fake.properties[str(root_only)] = True

        with self.assertRaises(ArchitectureError) as raised:
            self.manager().create(self.info)

        self.assertIn("without state: gen-0002", str(raised.exception))
        self.assertEqual(self.fake.snapshot_sources, [])

    def test_state_without_root_aborts_before_snapshot(self):
        self.add_generation("gen-0001")
        state_only = self.top / "@immutable-state/gen-0002"
        (state_only / "etc").mkdir(parents=True)
        self.fake.properties[str(state_only)] = False

        with self.assertRaises(ArchitectureError) as raised:
            self.manager().create(self.info)

        self.assertIn("without root: gen-0002", str(raised.exception))
        self.assertEqual(self.fake.snapshot_sources, [])

    def test_failed_second_snapshot_deletes_only_new_root(self):
        self.add_generation("gen-0001")
        self.fake.fail_on_snapshot = 2

        with self.assertRaises(RuntimeError):
            self.manager().create(self.info)

        self.assertEqual([path.name for path in self.fake.delete_calls], ["gen-0002"])
        self.assertTrue((self.top / "@immutable-generations/gen-0001").is_dir())
        self.assertTrue((self.top / "@immutable-state/gen-0001").is_dir())
        self.assertFalse((self.top / "@immutable-generations/gen-0002").exists())

    def test_create_rejects_existing_pending(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False)

        with self.assertRaises(ArchitectureError) as raised:
            self.manager().create(self.info)

        self.assertIn("pending generation already exists", str(raised.exception))
        self.assertEqual(self.fake.snapshot_sources, [])

    def _ready_config_edit(self):
        self.add_generation("gen-0001")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        config = current_etc / "synex-immutable/config"
        config.parent.mkdir()
        config.write_text(self.config_text())
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        self.assertEqual(manager.create(self.info), "gen-0002")
        return manager, config, self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"

    def test_config_edit_resolves_ready_pending_and_preserves_active(self):
        manager, source, target = self._ready_config_edit()
        original = source.read_bytes()
        self.grub_cfg.write_text("# existing boot configuration\n")
        grub_before = self.grub_cfg.read_bytes()
        env_before = self.grub_env.read_bytes()
        def editor(argv, **_kwargs):
            Path(argv[-1]).write_text(self.config_text(required="nginx.service"))
        with patch("synex_immutable.config.subprocess.run", side_effect=editor):
            self.assertEqual(manager.config_edit(self.info), ("gen-0002", True))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(load_config(target).required_services, ("nginx.service",))
        self.assertEqual(self.grub_cfg.read_bytes(), grub_before)
        self.assertEqual(self.grub_env.read_bytes(), env_before)
        self.assertEqual(Syncpoint(self.top, "gen-0002", self.fake).phase(), "ready")
        # Service existence is intentionally deferred until seal.
        with self.assertRaisesRegex(ArchitectureError, "required service unit does not exist"):
            manager._validate_health_config(
                self.top / "@immutable-generations/gen-0002", target.parents[2]
            )

    def test_config_edit_rejects_no_pending_multiple_pending_and_interrupted_syncpoint(self):
        manager, source, target = self._ready_config_edit()
        root = self.top / "@immutable-generations/gen-0002"
        state = self.top / "@immutable-state/gen-0002"
        sync = Syncpoint(self.top, "gen-0002", self.fake)
        with patch("synex_immutable.manager.edit_pending_config") as editor:
            self.fake.properties[str(root)] = True
            with self.assertRaisesRegex(ArchitectureError, "no pending"):
                manager.config_edit(self.info)
            self.fake.properties[str(root)] = False
            self.add_generation("gen-0003", root_readonly=False)
            with self.assertRaisesRegex(ArchitectureError, "more than one pending"):
                manager.config_edit(self.info)
            shutil.rmtree(self.top / "@immutable-generations/gen-0003")
            shutil.rmtree(self.top / "@immutable-state/gen-0003")
            sync.capture_source(source.parents[2])
            sync.begin_apply(root, state)
            with self.assertRaisesRegex(ArchitectureError, "not ready"):
                manager.config_edit(self.info)
            editor.assert_not_called()

    def test_config_edit_rejects_identity_mismatch(self):
        manager, source, target = self._ready_config_edit()
        self.fake.uuids[str(self.top / "@immutable-state/gen-0002")] = str(uuid.uuid4())
        with patch("synex_immutable.manager.edit_pending_config") as editor:
            with self.assertRaisesRegex(ArchitectureError, "target_state_uuid mismatch"):
                manager.config_edit(self.info)
            editor.assert_not_called()

    def test_real_syncpoint_create_seal_copies_active_etc_and_cleans_up(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        script = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        source_config = current_etc / "synex-immutable/config"
        source_config.parent.mkdir()
        source_config.write_text(self.config_text())
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        self.assertEqual(manager.create(self.info), "gen-0002")
        syncpoint = self.top / "@immutable-syncpoints/gen-0002"
        self.assertTrue((syncpoint / "base/etc/fstab").is_file())
        self.assertIn("gen-0001", (syncpoint / "base/etc/fstab").read_text())
        current_admin = current_etc / "admin.conf"
        current_admin.write_text("changed after create\n")
        target_etc = self.top / "@immutable-state/gen-0002/etc"
        (target_etc / "apt.conf").write_text("apt created\n")
        config = target_etc / "synex-immutable/config"
        config.write_text(self.config_text(timeout=45))
        source_config.write_text(self.config_text(required="not-installed.service"))
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        seal_manager = self._seal_manager()
        seal_manager.syncpoint_factory = Syncpoint
        result = seal_manager.seal(self.info, "gen-0002")
        self.assertTrue(result)
        self.assertEqual((target_etc / "admin.conf").read_text(), "changed after create\n")
        self.assertEqual((target_etc / "apt.conf").read_text(), "apt created\n")
        self.assertEqual(load_config(config).health_check_timeout, 45)
        self.assertEqual(load_config(config).required_services, ())
        self.assertEqual(load_config(source_config).required_services, ("not-installed.service",))
        self.assertIn(("synex-immutable/config", "TARGET configuration preserved"), result.sync_report)
        self.assertFalse(syncpoint.exists())

    def test_active_change_after_target_clone_is_captured_from_source_during_seal(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        hook = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        original_snapshot = self.fake.snapshot

        def snapshot_then_active_change(source, destination):
            original_snapshot(source, destination)
            if Path(destination) == self.top / "@immutable-state/gen-0002":
                (current_etc / "race.conf").write_text("active changed after clone\n")

        self.fake.snapshot = snapshot_then_active_change
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        self.assertEqual(creator.create(self.info), "gen-0002")
        base = self.top / "@immutable-syncpoints/gen-0002/base/etc"
        self.assertFalse((base / "race.conf").exists())
        target_etc = self.top / "@immutable-state/gen-0002/etc"
        config = target_etc / "synex-immutable/config"
        config.parent.mkdir()
        config.write_text(self.config_text())
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        sealer = self._seal_manager()
        sealer.syncpoint_factory = Syncpoint
        self.assertTrue(sealer.seal(self.info, "gen-0002"))
        self.assertEqual((target_etc / "race.conf").read_text(), "active changed after clone\n")

    def test_plan_conflict_preserves_pending_subvolume_uuids_and_base(self):
        self.add_generation("gen-0001")
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        root = self.top / "@immutable-generations/gen-0002"
        state = self.top / "@immutable-state/gen-0002"
        target_root_uuid = self.fake.subvolume_uuid(root)
        target_state_uuid = self.fake.subvolume_uuid(state)
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        target_etc = state / "etc"
        (current_etc / "group").write_text("root:x:0:\nadmin:x:1001:\n")
        (current_etc / "passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nadmin:x:1001:1001::/home/admin:/bin/sh\n"
        )
        (target_etc / "group").write_text("root:x:0:\nservice:x:1001:\n")
        (target_etc / "passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\nservice:x:1001:1001::/var/empty:/bin/false\n"
        )
        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(ArchitectureError, "Account database synchronization conflict"):
            manager.seal(self.info, "gen-0002")
        self.assertEqual(self.fake.subvolume_uuid(root), target_root_uuid)
        self.assertEqual(self.fake.subvolume_uuid(state), target_state_uuid)
        self.assertTrue((self.top / "@immutable-syncpoints/gen-0002/base/etc").is_dir())
        self.assertFalse(any(path in (root, state) for path in self.fake.delete_calls))
        self.assertEqual(self.update_grub_calls, 0)

    def test_real_syncpoint_missing_rejects_old_pending_without_sealing(self):
        self._prepare_sealable_generation()
        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(ArchitectureError, "missing or invalid syncpoint"):
            manager.seal(self.info, "gen-0002")
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))

    def test_changed_origin_uuid_rejects_before_pending_restore(self):
        self.add_generation("gen-0001")
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        pending = self.top / "@immutable-state/gen-0002/etc"
        (pending / "target-only").write_text("preserve")
        current_root = self.top / "@immutable-generations/gen-0001"
        self.fake.uuids[str(current_root)] = "different-origin"
        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(ArchitectureError, "origin_root_uuid mismatch"):
            manager.seal(self.info, "gen-0002")
        self.assertEqual((pending / "target-only").read_text(), "preserve")
        self.assertFalse(self.fake.delete_calls)

    def test_seal_explicit_target_errors_remain_specific_without_syncpoint(self):
        self.add_generation("gen-0001")
        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(ArchitectureError, "target root generation does not exist: gen-0002"):
            manager.seal(self.info, "gen-0002")
        self.add_generation("gen-0002", root_readonly=True)
        with self.assertRaisesRegex(UsageError, "generation is already sealed: gen-0002"):
            manager.seal(self.info, "gen-0002")

    def test_post_commit_mount_cleanup_error_reports_success_without_rollback(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        hook = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        config = self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"
        config.parent.mkdir(parents=True)
        config.write_text(self.config_text())
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        original_mount = self.fake.mounted_top_level

        @contextmanager
        def mount_with_late_failure(device, *, readonly):
            with original_mount(device, readonly=readonly) as top:
                yield top
            if len(self.fake.mount_calls) == 3:
                raise MountCleanupError("simulated post-commit unmount failure")

        self.fake.mounted_top_level = mount_with_late_failure
        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        result = manager.seal(self.info, "gen-0002")
        self.assertTrue(result.seal_success)
        self.assertIn("post-commit unmount failure", result.retention_warning)
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))

    def test_initramfs_sync_regenerates_target_and_failure_restores_pending(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        hook = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        (current_etc / "initramfs-tools/modules").write_text("btrfs\n")
        target_etc = self.top / "@immutable-state/gen-0002/etc"
        config = target_etc / "synex-immutable/config"
        config.parent.mkdir(parents=True)
        config.write_text(self.config_text())
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        calls = []

        class Transaction:
            fail = True

            def __init__(self, *args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def run(self, argv):
                calls.append(tuple(argv))
                if self.fail:
                    raise RuntimeError("initramfs regeneration failed")

            def audit_dpkg(self):
                pass

        manager = self._seal_manager()
        manager.syncpoint_factory = Syncpoint
        manager.transaction_factory = Transaction
        with self.assertRaisesRegex(RuntimeError, "initramfs regeneration failed"):
            manager.seal(self.info, "gen-0002")
        self.assertEqual(calls, [("update-initramfs", "-u", "-k", "all")])
        self.assertFalse((target_etc / "initramfs-tools/modules").exists())
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(self.update_grub_calls, 0)

        Transaction.fail = False
        self.assertTrue(manager.seal(self.info, "gen-0002"))
        self.assertEqual(calls, [("update-initramfs", "-u", "-k", "all")] * 2)
        self.assertEqual((target_etc / "initramfs-tools/modules").read_text(), "btrfs\n")

    def test_real_syncpoint_restores_target_after_grub_failure_then_retries(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        script = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        before = creator.health_store.read_generation("gen-0002")
        (current_etc / "new.conf").write_text("source after create\n")
        target_etc = self.top / "@immutable-state/gen-0002/etc"
        config = target_etc / "synex-immutable/config"
        config.parent.mkdir(parents=True)
        config.write_text(self.config_text())
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        manager = self._seal_manager(
            command_failures={("update-grub", 1): RuntimeError("simulated GRUB failure")}
        )
        manager.syncpoint_factory = Syncpoint
        manager.health_store = creator.health_store
        with self.assertRaises(SynexError):
            manager.seal(self.info, "gen-0002")
        after = manager.health_store.read_generation("gen-0002")
        self.assertNotEqual(before.root_uuid, after.root_uuid)
        self.assertNotEqual(before.state_uuid, after.state_uuid)
        self.assertEqual(after.root_uuid, self.fake.subvolume_uuid(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(after.state_uuid, self.fake.subvolume_uuid(self.top / "@immutable-state/gen-0002"))
        manager.health_store.validate_root_identity(self.top / "@immutable-generations/gen-0002", after)
        self.assertFalse((target_etc / "new.conf").exists())
        self.assertTrue((self.top / "@immutable-syncpoints/gen-0002/base/etc").exists())
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        retry = self._seal_manager()
        retry.syncpoint_factory = Syncpoint
        retry.health_store = creator.health_store
        self.assertTrue(retry.seal(self.info, "gen-0002"))
        self.assertEqual((target_etc / "new.conf").read_text(), "source after create\n")
        self.assertFalse((self.top / "@immutable-syncpoints/gen-0002").exists())

    def test_failed_grub_publication_and_failed_recovery_preserve_all_syncpoint_refs(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        hook = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        creator.create(self.info)
        target_etc = self.top / "@immutable-state/gen-0002/etc"
        config = target_etc / "synex-immutable/config"
        config.parent.mkdir(parents=True)
        config.write_text(self.config_text())
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        manager = self._seal_manager(command_failures={
            ("update-grub", 1): RuntimeError("publish failed"),
            ("update-grub", 2): RuntimeError("recovery failed"),
        })
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(SynexError, "administrative review"):
            manager.seal(self.info, "gen-0002")
        syncpoint_path = self.top / "@immutable-syncpoints/gen-0002"
        syncpoint = Syncpoint(self.top, "gen-0002", self.fake)
        self.assertEqual(syncpoint.phase(), "publishing")
        for reference in ("base", "source", "rollback-root", "rollback-state"):
            self.assertTrue((syncpoint_path / reference).exists(), reference)
        deletes_before = len(self.fake.delete_calls)
        discard = self._seal_manager(command_failures={
            ("update-grub", 1): RuntimeError("still uncertain")
        })
        discard.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(ArchitectureError, "publication.*uncertain"):
            discard.discard(self.info, "gen-0002")
        self.assertTrue((self.top / "@immutable-generations/gen-0002").exists())
        self.assertEqual(len(self.fake.delete_calls), deletes_before)
        self.assertEqual(syncpoint.phase(), "publishing")

    def test_pending_resolver_allows_seal_to_recover_confirmed_publication_phase(self):
        self.add_generation("gen-0001")
        current_root = self.top / "@immutable-generations/gen-0001"
        (current_root / ".synex-state").mkdir()
        (current_root / "boot/vmlinuz-test").write_text("")
        (current_root / "boot/initrd.img-test").write_text("")
        current_etc = self.top / "@immutable-state/gen-0001/etc"
        hook = current_etc / "initramfs-tools/scripts/init-bottom/synex-immutable"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o755)
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        manager.create(self.info)
        target_root = self.top / "@immutable-generations/gen-0002"
        target_state = self.top / "@immutable-state/gen-0002"
        target_etc = target_state / "etc"
        config = target_etc / "synex-immutable/config"
        config.parent.mkdir(parents=True)
        config.write_text(self.config_text())
        syncpoint = Syncpoint(self.top, "gen-0002", self.fake)
        syncpoint.capture(current_etc.parent, target_root, target_state)
        syncpoint.mark_publishing()
        self.fake.set_readonly(target_root, True)
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n"
        )
        self.assertEqual(manager.pending_generation(self.info), "gen-0002")
        sealer = self._seal_manager()
        sealer.syncpoint_factory = Syncpoint
        self.assertTrue(sealer.seal(self.info, "gen-0002"))
        self.assertTrue(self.fake.property_readonly(target_root))
        self.assertFalse(syncpoint.path.exists())

    def test_discard_removes_only_pending_pair(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False)

        self.manager().discard(self.info, "gen-0002")

        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertTrue((self.top / "@immutable-state/gen-0001").exists())
        self.assertFalse((self.top / "@immutable-generations/gen-0002").exists())
        self.assertFalse((self.top / "@immutable-state/gen-0002").exists())

    def test_discard_removes_the_matching_ready_syncpoint(self):
        self.add_generation("gen-0001")
        creator = self.manager()
        creator.syncpoint_factory = Syncpoint
        self.assertEqual(creator.create(self.info), "gen-0002")
        syncpoint = self.top / "@immutable-syncpoints/gen-0002"
        self.assertTrue(syncpoint.is_dir())
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        manager.discard(self.info, "gen-0002")
        self.assertFalse(syncpoint.exists())

    def test_real_noop_upgrade_discards_pair_syncpoint_and_catalog_without_publication(self):
        self.add_generation("gen-0001")
        self.grub_cfg.write_text("# original boot configuration\n")
        self.grub_env.write_text("synex_default=synex-gen-0001\n")
        status = self.active_var / "lib/dpkg/status"
        status.write_text(
            "Package: test-package\nStatus: install ok installed\n"
            "Priority: optional\nSection: misc\nInstalled-Size: 1\n"
            "Maintainer: Test <test@example.invalid>\nArchitecture: all\n"
            "Version: 1.0-1\nDescription: test package\n\n"
        )
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        state_hash_before = status.read_bytes()
        grub_before = self.grub_cfg.read_bytes()
        env_before = self.grub_env.read_bytes()
        calls = []

        class Transaction:
            def __init__(self_inner, _device, gen, state):
                self_inner.state = state
                self.assertEqual(gen, "gen-0002")

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *_args):
                return False

            def run(self_inner, command):
                calls.append(command)
                if command[-1] == "update":
                    lists = self_inner.state / "var/lib/apt/lists"
                    lists.mkdir(parents=True, exist_ok=True)
                    (lists / "new-index").write_text("index refreshed")

            def audit_dpkg(self_inner):
                calls.append("audit")

        with patch("synex_immutable.cli.AptManager",
                   side_effect=lambda btrfs: AptManager(btrfs, Transaction)), \
             patch.object(manager, "seal", side_effect=AssertionError("unexpected seal")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli._gen_upgrade(manager, self.info), ("gen-0002", None))
        self.assertEqual(calls, [
            ["apt-get", "--assume-yes", "update"], "audit",
            ["apt-get", "--assume-yes", "full-upgrade"], "audit",
        ])
        self.assertEqual(status.read_bytes(), state_hash_before)
        self.assertEqual(self.grub_cfg.read_bytes(), grub_before)
        self.assertEqual(self.grub_env.read_bytes(), env_before)
        for store in ("@immutable-generations", "@immutable-state", "@immutable-syncpoints"):
            self.assertFalse((self.top / store / "gen-0002").exists())
        self.assertFalse(manager.health_store.generation_path("gen-0002").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertTrue((self.top / "@immutable-state/gen-0001").exists())

    def test_discard_rejects_sealed_generation(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=True)
        with self.assertRaises(UsageError):
            self.manager().discard(self.info, "gen-0002")

    def test_pending_generation_resolves_the_single_non_active_writable_pair(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False, state_readonly=False)

        self.assertEqual(self.manager().pending_generation(self.info), "gen-0002")

    def test_pending_generation_rejects_zero_pending_generations(self):
        self.add_generation("gen-0001")

        with self.assertRaisesRegex(ArchitectureError, "no pending generation exists"):
            self.manager().pending_generation(self.info)

    def test_pending_generation_rejects_multiple_pending_generations(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False, state_readonly=False)
        self.add_generation("gen-0003", root_readonly=False, state_readonly=False)

        with self.assertRaisesRegex(ArchitectureError, "more than one pending generation exists"):
            self.manager().pending_generation(self.info)

    def test_pending_generation_rejects_writable_active_generation(self):
        self.add_generation("gen-0001", root_readonly=False, state_readonly=False)

        with self.assertRaisesRegex(ArchitectureError, "active generation is unexpectedly writable"):
            self.manager().pending_generation(self.info)

    def test_pending_generation_rejects_readonly_pending_state(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False, state_readonly=True)

        with self.assertRaisesRegex(ArchitectureError, "pending STATE is read-only: gen-0002"):
            self.manager().pending_generation(self.info)

    def test_pending_generation_rejects_inconsistent_stores(self):
        self.add_generation("gen-0001")
        (self.top / "@immutable-generations/gen-0002").mkdir()

        with self.assertRaisesRegex(ArchitectureError, "generation stores are inconsistent"):
            self.manager().pending_generation(self.info)

    def _seal_manager(self, audit_failure=None, command_failures=None):
        command_failures = command_failures or {}
        command_counts = {}
        self.command_calls = []
        self.update_grub_calls = 0
        self.removed_grub_entries = {}

        class FakeTransaction:
            def __init__(self_inner, *args):
                pass

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, exc_type, exc, tb):
                return False

            def audit_dpkg(self_inner):
                if audit_failure:
                    raise RuntimeError(audit_failure)

        def command_runner(argv):
            argv = tuple(argv)
            self.command_calls.append(argv)
            command_counts[argv[0]] = command_counts.get(argv[0], 0) + 1
            if argv[0] == "update-grub":
                self.update_grub_calls += 1
            failure = command_failures.get((argv[0], command_counts[argv[0]]))
            if failure is not None:
                raise failure
            if argv[0] == "sync":
                self.fake.events.append("sync")
            if argv[0] == "lsinitramfs":
                return type("Result", (), {"stdout": "scripts/init-bottom/synex-immutable\n", "stderr": "", "returncode": 0})()
            if argv[0] == "update-grub":
                self.fake.events.append("update-grub")
                target_root = self.top / "@immutable-generations/gen-0002"
                contents = self.grub_cfg.read_text() if self.grub_cfg.exists() else ""
                if target_root.exists() and self.fake.property_readonly(target_root):
                    if "Synex Immutable - gen-0002" not in contents and "gen-0002" in self.removed_grub_entries:
                        self.grub_cfg.write_text(contents + self.removed_grub_entries["gen-0002"])
                elif target_root.exists():
                    import re
                    match = re.search(
                        r"(?ms)^menuentry 'Synex Immutable - gen-0002'.*?^\}\s*\n?",
                        contents,
                    )
                    if match:
                        self.removed_grub_entries["gen-0002"] = match.group(0)
                    contents = re.sub(
                        r"(?ms)^menuentry 'Synex Immutable - gen-0002'.*?^\}\s*\n?",
                        "", contents,
                    )
                    if self.grub_cfg.exists():
                        self.grub_cfg.write_text(contents)
            if argv[0] == "grub-script-check":
                self.fake.events.append("grub-script-check")
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()

        return GenerationManager(
            btrfs=self.fake,
            transaction_factory=FakeTransaction,
            command_runner=command_runner,
            grub_cfg=self.grub_cfg,
            grub_env=self.grub_env,
            syncpoint_factory=ExistingFixtureSyncpoint,
        )

    def _prepare_sealable_generation(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=False)
        root = self.top / "@immutable-generations/gen-0002"
        (root / ".synex-state").mkdir()
        (root / "boot/vmlinuz-test").write_text("", encoding="ascii")
        (root / "boot/initrd.img-test").write_text("", encoding="ascii")
        state = self.top / "@immutable-state/gen-0002"
        for relative in STATE_VAR_RELATIVE_PATHS:
            (state / relative).mkdir(parents=True, exist_ok=True)
        script = state / "etc/initramfs-tools/scripts/init-bottom/synex-immutable"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        script.chmod(0o755)
        config = state / "etc/synex-immutable/config"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(self.config_text(), encoding="ascii")

    def _health_catalog_for_pair(self, store, source="gen-0001", candidate="gen-0002"):
        source_root = self.top / "@immutable-generations" / source
        source_state = self.top / "@immutable-state" / source
        candidate_root = self.top / "@immutable-generations" / candidate
        candidate_state = self.top / "@immutable-state" / candidate
        (source_root / "boot/vmlinuz-test").write_text("kernel")
        (source_root / "boot/initrd.img-test").write_text("initrd")
        source_identity = GenerationIdentity(
            source, self.fake.subvolume_uuid(source_root), self.fake.subvolume_uuid(source_state)
        )
        candidate_identity = GenerationIdentity(
            candidate, self.fake.subvolume_uuid(candidate_root), self.fake.subvolume_uuid(candidate_state),
            source, source_identity.root_uuid, source_identity.state_uuid,
        )
        store.write_generation(source_identity)
        store.write_root_identity(source_root, source_identity.root_uuid, source_identity.state_uuid)
        store.write_generation(candidate_identity)
        store.write_root_identity(candidate_root, candidate_identity.root_uuid, candidate_identity.state_uuid)
        return source_identity, candidate_identity

    def _arm_health_episode(self, store, source="gen-0001", candidate="gen-0002"):
        source_identity, candidate_identity = self._health_catalog_for_pair(
            store, source, candidate
        )
        episode = HealthEpisode(
            str(uuid.uuid4()), candidate, candidate_identity.root_uuid,
            candidate_identity.state_uuid, source, source_identity.root_uuid,
            source_identity.state_uuid, 3,
        )
        store.write_episode(episode)
        return episode

    def test_health_episode_arms_for_latest_auto_only_with_confirmed_source(self):
        self._prepare_sealable_generation()
        self.fake.set_readonly(self.top / "@immutable-generations/gen-0002", True)
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        source_identity, candidate_identity = self._health_catalog_for_pair(store)
        store.confirm(source_identity.root_uuid)
        manager = self.manager()
        manager.health_store = store
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            True, "efi", "recognized test backend", 8192, 4096
        )
        config_path = self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"
        config = load_config(config_path)
        previous, episode = manager._prepare_health_activation(
            self.info,
            self.top / "@immutable-generations",
            self.top / "@immutable-state",
            "gen-0002",
            config,
        )
        self.assertIsNone(previous)
        self.assertEqual(episode.candidate_root_uuid, candidate_identity.root_uuid)
        self.assertEqual(episode.origin_root_uuid, source_identity.root_uuid)
        self.assertEqual(episode.attempts, 3)
        self.assertEqual(store.read_episode(), episode)

    def test_new_sealed_generation_under_another_pinned_default_is_not_armed(self):
        self._prepare_sealable_generation()
        self.fake.set_readonly(self.top / "@immutable-generations/gen-0002", True)
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        source_identity, _candidate_identity = self._health_catalog_for_pair(store)
        store.confirm(source_identity.root_uuid)
        self.grub_env.write_text("synex_default=synex-gen-0001\n", encoding="ascii")
        manager = self.manager()
        manager.health_store = store
        manager.command_runner = lambda argv: type(
            "Result", (),
            {"stdout": "synex_default=synex-gen-0001\n", "stderr": "", "returncode": 0},
        )()
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            True, "efi", "test backend", 8192, 4096
        )
        config = load_config(
            self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"
        )

        previous, episode = manager._prepare_health_activation(
            self.info,
            self.top / "@immutable-generations",
            self.top / "@immutable-state",
            "gen-0002",
            config,
        )

        self.assertIsNone(previous)
        self.assertIsNone(episode)
        self.assertIsNone(store.read_episode())

    def test_health_episode_preserves_supported_attempt_budgets_not_only_default_three(self):
        self._prepare_sealable_generation()
        self.fake.set_readonly(self.top / "@immutable-generations/gen-0002", True)
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        source_identity, _candidate_identity = self._health_catalog_for_pair(store)
        store.confirm(source_identity.root_uuid)
        manager = self.manager()
        manager.health_store = store
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            True, "efi", "test backend", 8192, 4096
        )

        for attempts in (1, 3, 7):
            config = SynexConfig(5, "ENABLED", 120, attempts, ())
            _previous, episode = manager._prepare_health_activation(
                self.info,
                self.top / "@immutable-generations",
                self.top / "@immutable-state",
                "gen-0002",
                config,
            )
            self.assertIsNotNone(episode)
            self.assertEqual(episode.attempts, attempts)
            store.write_episode(None)

    def test_insufficient_reserved_space_disables_attempts_without_arming(self):
        self._prepare_sealable_generation()
        self.fake.set_readonly(self.top / "@immutable-generations/gen-0002", True)
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        source_identity, _candidate_identity = self._health_catalog_for_pair(store)
        store.confirm(source_identity.root_uuid)
        manager = self.manager()
        manager.health_store = store
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            True, "efi", "recognized but nearly full", 512, 1
        )
        config = SynexConfig(5, "ENABLED", 120, 3, ())

        _previous, episode = manager._prepare_health_activation(
            self.info,
            self.top / "@immutable-generations",
            self.top / "@immutable-state",
            "gen-0002",
            config,
        )

        self.assertIsNone(episode)
        self.assertIsNone(store.read_episode())

    def test_reused_generation_name_cannot_overwrite_health_source_identity(self):
        self.add_generation("gen-0002", root_readonly=False)
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        old = GenerationIdentity(
            "gen-0002",
            "a3edb5f0-0294-ec47-8ca8-fdda62df25a2",
            "b3edb5f0-0294-ec47-8ca8-fdda62df25a3",
            "gen-0001",
            "c3edb5f0-0294-ec47-8ca8-fdda62df25a4",
            "d3edb5f0-0294-ec47-8ca8-fdda62df25a5",
        )
        store.write_generation(old)
        manager = self.manager()
        manager.health_store = store
        with self.assertRaises(ArchitectureError):
            manager._pending_identity(
                self.top / "@immutable-generations",
                self.top / "@immutable-state",
                "gen-0002",
                "gen-0001",
            )
        self.assertEqual(store.read_generation("gen-0002"), old)

    def test_health_diagnostic_reports_identity_boot_freshness_and_remaining_budget(self):
        self._prepare_sealable_generation()
        store = HealthStore(self.top / "health-store", owner_uid=os.geteuid())
        source, candidate = self._health_catalog_for_pair(store)
        store.confirm(source.root_uuid)
        episode = HealthEpisode(
            str(uuid.uuid4()), candidate.generation, candidate.root_uuid,
            candidate.state_uuid, source.generation, source.root_uuid,
            source.state_uuid, 3,
        )
        store.write_episode(episode)
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="ascii"
        ).strip().lower()
        store.write_boot_result(candidate.root_uuid, {
            "boot_id": boot_id,
            "health": "DEGRADED",
            "checks": [],
        })
        self.grub_env.write_text(f"synex_health_budget=11\nsynex_health_episode={episode.episode_id}\n", encoding="ascii")
        manager = self.manager()
        manager.health_store = store
        manager.command_runner = lambda argv: type(
            "Result", (),
            {"stdout": self.grub_env.read_text(), "stderr": "", "returncode": 0},
        )()
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            False, "unknown", "test capability unavailable"
        )

        active_info = ArchitectureInfo(
            "gen-0002", self.info.root_device,
            "@immutable-generations/gen-0002", True,
            "@immutable-state/gen-0002", True, (),
        )
        diagnostic = manager.health_diagnostic(active_info)

        self.assertEqual(diagnostic["root_uuid"], candidate.root_uuid)
        self.assertEqual(diagnostic["state_uuid"], candidate.state_uuid)
        self.assertTrue(diagnostic["confirmed"] is False)
        self.assertTrue(diagnostic["result_is_current_boot"])
        self.assertEqual(diagnostic["attempts_remaining"], 2)
        self.assertIsNone(diagnostic["attempts_error"])
        self.assertEqual(diagnostic["episode"], episode)

    def test_seal_validates_and_preserves_state_rw(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            "    linux /vmlinuz-test rootflags=subvol=@immutable-generations/gen-0002\n"
            "}\n",
            encoding="ascii",
        )
        manager = self._seal_manager()
        self.assertTrue(manager.seal(self.info, "gen-0002"))
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-state/gen-0002"))
        self.assertLess(self.fake.events.index("sync"), self.fake.events.index("set_readonly"))
        self.assertEqual(self.update_grub_calls, 1)
        self.assertEqual(
            sum(command[0] == "grub-script-check" for command in self.command_calls),
            1,
        )
        self.assertIn(("grub-script-check", str(self.grub_cfg)), self.command_calls)
        relevant = [
            event
            for event in self.fake.events
            if event in {"sync", "set_readonly", "update-grub", "grub-script-check"}
        ]
        self.assertEqual(
            relevant,
            ["sync", "set_readonly", "update-grub", "grub-script-check"],
        )

    def test_invalid_health_configuration_rejects_seal_before_publication(self):
        self._prepare_sealable_generation()
        config = self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(self.config_text("invalid"), encoding="ascii")
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            "    linux /vmlinuz-test rootflags=subvol=@immutable-generations/gen-0002\n"
            "}\n",
            encoding="ascii",
        )
        with self.assertRaises(ArchitectureError):
            self._seal_manager().seal(self.info, "gen-0002")

        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(self.update_grub_calls, 0)

    def test_seal_runs_one_postseal_retention_batch_after_commit(self):
        self._prepare_sealable_generation()
        self.add_generation("gen-0003", root_readonly=True, state_readonly=False)
        config = self.top / "@immutable-state/gen-0002/etc/synex-immutable/config"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(self.config_text(2), encoding="ascii")
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0001' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0001\n}\n"
            "menuentry 'Synex Immutable - gen-0002' {\n"
            " linux /vmlinuz rootflags=subvol=@immutable-generations/gen-0002\n}\n",
            encoding="ascii",
        )
        result = self._seal_manager().seal(self.info, "gen-0002")

        self.assertEqual(result.retention_deleted, ("gen-0003",))
        self.assertTrue(result.retention_target_reached)
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))

    def _assert_seal_rollback(self, manager, message_parts=()):
        with self.assertRaises(SynexError) as raised:
            manager.seal(self.info, "gen-0002")
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-state/gen-0002"))
        for part in message_parts:
            self.assertIn(part, str(raised.exception))
        return raised.exception

    def _delete_manager(self, command_failures=None, active_mounts=False, grubenv_output=""):
        command_failures = command_failures or {}
        command_counts = {}
        self.delete_command_calls = []
        self.update_grub_calls = 0
        self.grub_env.write_text(grubenv_output, encoding="ascii")

        def command_runner(argv):
            argv = tuple(argv)
            self.delete_command_calls.append(argv)
            command_counts[argv[0]] = command_counts.get(argv[0], 0) + 1
            if argv[0] == "findmnt":
                stdout = "/run/synex-immutable.fake\n" if active_mounts else ""
                return type("Result", (), {"stdout": stdout, "stderr": "", "returncode": 0})()
            if argv[0] == "update-grub":
                self.update_grub_calls += 1
                self.fake.events.append("update-grub")
            if argv[0] == "grub-script-check":
                self.fake.events.append("grub-script-check")
            failure = command_failures.get((argv[0], command_counts[argv[0]]))
            if failure is not None:
                raise failure
            stdout = grubenv_output if argv[0] == "grub-editenv" and len(argv) >= 3 and argv[2] == "list" else ""
            return type("Result", (), {"stdout": stdout, "stderr": "", "returncode": 0})()

        return GenerationManager(
            btrfs=self.fake,
            command_runner=command_runner,
            grub_cfg=self.grub_cfg,
            grub_env=self.grub_env,
            syncpoint_factory=ExistingFixtureSyncpoint,
            health_store=HealthStore(self.top / "health-store", owner_uid=os.geteuid()),
        )

    def _write_grub(self, *generations):
        entries = []
        for generation in generations:
            entries.append(
                f"menuentry 'Synex Immutable - {generation}' --id synex-{generation} {{\n"
                f"    linux /vmlinuz rootflags=subvol=@immutable-generations/{generation}\n"
                "}\n"
            )
        self.grub_cfg.write_text("".join(entries), encoding="ascii")

    def _add_delete_generations(self, sealed=(), pending=(), active="gen-0001"):
        self.add_generation(active, root_readonly=True, state_readonly=False)
        for generation in sealed:
            self.add_generation(generation, root_readonly=True, state_readonly=False)
        for generation in pending:
            self.add_generation(generation, root_readonly=False, state_readonly=False)
        for generation in (active, *sealed, *pending):
            self._write_retention_config(generation, 5)

    def _write_retention_config(self, generation, value):
        path = self.top / "@immutable-state" / generation / "etc/synex-immutable/config"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.config_text(value), encoding="ascii")

    def _committed_syncpoint(self, generation, source="gen-0001"):
        root_store = self.top / "@immutable-generations"
        state_store = self.top / "@immutable-state"
        syncpoint = Syncpoint(self.top, generation, self.fake)
        syncpoint.create(root_store / source, state_store / source,
                         root_store / generation, state_store / generation, source)
        syncpoint.capture(state_store / source, root_store / generation,
                          state_store / generation)
        syncpoint.mark_publishing()
        syncpoint.mark_committed()
        return syncpoint

    def test_gen_clean_case_a_protects_active_default_and_deletes_oldest(self):
        self._add_delete_generations(sealed=("gen-0001", "gen-0003"), active="gen-0002")
        self._write_retention_config("gen-0002", 2)
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()
        info = self.info.__class__(**{**self.info.__dict__, "current": "gen-0002"})

        result = manager.clean(info)

        self.assertEqual(result.deleted, ("gen-0003",))
        self.assertEqual(result.bootable_retained, 2)
        self.assertTrue(result.target_reached)

    def test_gen_clean_case_c_deletes_multiple_oldest_generations(self):
        info = self.info.__class__(**{**self.info.__dict__, "current": "gen-0003"})
        self._add_delete_generations(
            sealed=("gen-0001", "gen-0002", "gen-0004"), active="gen-0003"
        )
        self._write_retention_config("gen-0004", 2)
        self._write_grub("gen-0003")
        manager = self._delete_manager()

        with self.fake.mounted_top_level(self.info.root_device, readonly=False) as top:
            result = manager._retention_mounted(
                info, top, config_generation="gen-0004", just_sealed="gen-0004"
            )

        self.assertEqual(result.deleted, ("gen-0001", "gen-0002"))
        self.assertEqual(result.bootable_retained, 2)
        self.assertTrue(result.target_reached)

    def test_health_episode_protects_candidate_and_origin_beyond_keep_target(self):
        self._add_delete_generations(
            sealed=("gen-0001", "gen-0002"), active="gen-0003"
        )
        self._write_retention_config("gen-0003", 2)
        self._write_grub("gen-0003", "gen-0002", "gen-0001")
        manager = self._delete_manager()
        self._arm_health_episode(manager.health_store)
        info = ArchitectureInfo(
            "gen-0003", self.info.root_device, self.info.root_generation, True,
            self.info.state_generation, True, (),
        )

        result = manager.clean(info)

        self.assertEqual(result.deleted, ())
        self.assertFalse(result.target_reached)
        self.assertEqual(set(result.protected), {"gen-0001", "gen-0002", "gen-0003"})
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0002").exists())

    def test_gen_delete_rejects_health_protected_origin_before_publication(self):
        self._add_delete_generations(
            sealed=("gen-0001", "gen-0002"), active="gen-0003"
        )
        self._write_grub("gen-0003", "gen-0002", "gen-0001")
        manager = self._delete_manager()
        self._arm_health_episode(manager.health_store)
        info = ArchitectureInfo(
            "gen-0003", self.info.root_device, self.info.root_generation, True,
            self.info.state_generation, True, (),
        )

        with self.assertRaises(UsageError):
            manager.delete_sealed(info, "0001")

        self.assertEqual(self.update_grub_calls, 0)
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())

    def test_gen_clean_does_not_count_pending_or_delete_when_at_target(self):
        self._add_delete_generations(
            sealed=("gen-0002",), pending=("gen-0003",), active="gen-0001"
        )
        self._write_retention_config("gen-0001", 2)
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()

        result = manager.clean(self.info)

        self.assertEqual(result.deleted, ())
        self.assertEqual(result.bootable_retained, 2)
        self.assertTrue((self.top / "@immutable-generations/gen-0003").exists())

    def test_postseal_retention_protects_just_sealed_and_can_exceed_keep(self):
        self._add_delete_generations(
            sealed=("gen-0001", "gen-0003", "gen-0004"), active="gen-0002"
        )
        self._write_retention_config("gen-0004", 2)
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()
        info = self.info.__class__(**{**self.info.__dict__, "current": "gen-0002"})

        with self.fake.mounted_top_level(self.info.root_device, readonly=False) as top:
            result = manager._retention_mounted(
                info, top, config_generation="gen-0004", just_sealed="gen-0004"
            )

        self.assertEqual(result.deleted, ("gen-0003",))
        self.assertEqual(result.bootable_retained, 3)
        self.assertFalse(result.target_reached)

    def test_seal_update_grub_failure_rolls_back(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text("", encoding="ascii")
        manager = self._seal_manager(
            command_failures={("update-grub", 1): RuntimeError("publish failed")}
        )

        self._assert_seal_rollback(
            manager,
            ("publish failed", "generation restored to read-write"),
        )
        self.assertEqual(self.update_grub_calls, 2)

    def test_seal_grub_script_check_failure_rolls_back(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            "    linux /vmlinuz-test rootflags=subvol=@immutable-generations/gen-0002\n"
            "}\n",
            encoding="ascii",
        )
        manager = self._seal_manager(
            command_failures={("grub-script-check", 1): RuntimeError("check failed")}
        )

        self._assert_seal_rollback(manager, ("check failed",))
        self.assertEqual(self.update_grub_calls, 2)

    def test_seal_missing_grub_entry_rolls_back(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0001' {\n"
            "    linux /vmlinuz-test rootflags=subvol=@immutable-generations/gen-0001\n"
            "}\n",
            encoding="ascii",
        )
        manager = self._seal_manager()

        self._assert_seal_rollback(manager, ("GRUB does not contain an entry for gen-0002",))
        self.assertEqual(self.update_grub_calls, 2)

    def test_seal_missing_grub_rootflags_rolls_back(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text(
            "menuentry 'Synex Immutable - gen-0002' {\n"
            "    linux /vmlinuz-test rootflags=subvol=@immutable-generations/gen-0001\n"
            "}\n",
            encoding="ascii",
        )
        manager = self._seal_manager()

        self._assert_seal_rollback(
            manager,
            ("does not contain the expected rootflags",),
        )
        self.assertEqual(self.update_grub_calls, 2)

    def test_seal_rollback_grub_failure_reports_both_failures(self):
        self._prepare_sealable_generation()
        self.grub_cfg.write_text("", encoding="ascii")
        manager = self._seal_manager(
            command_failures={
                ("update-grub", 1): RuntimeError("publish failed"),
                ("update-grub", 2): RuntimeError("rollback grub failed"),
            }
        )

        error = self._assert_seal_rollback(
            manager,
            ("seal failed:", "rollback failed:", "could not confirm generation was unpublished"),
        )
        self.assertIn("publish failed", str(error))
        self.assertIn("rollback grub failed", str(error))
        self.assertEqual(self.update_grub_calls, 2)

    def test_seal_dpkg_failure_does_not_seal_root(self):
        self._prepare_sealable_generation()
        manager = self._seal_manager("dpkg audit failed")
        with self.assertRaises(RuntimeError):
            manager.seal(self.info, "gen-0002")
        self.assertFalse(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(self.update_grub_calls, 0)

    def test_seal_rejects_current(self):
        with self.assertRaises(UsageError):
            self.manager().seal(self.info, "gen-0001")

        self.assertEqual(self.fake.mount_calls, [])

    def _default_manager(self, *, initial=None, failures=None):
        failures = failures or set()
        state = {"value": initial}
        self.grub_env.write_text(
            "" if initial is None else f"synex_default={initial}\n",
            encoding="ascii",
        )
        calls = []

        def runner(argv):
            argv = tuple(argv)
            calls.append(argv)
            if argv[0] in failures:
                raise RuntimeError(f"{argv[0]} failed")
            if argv[0] == "grub-editenv":
                action = argv[2]
                values = dict(line.split("=", 1) for line in self.grub_env.read_text().splitlines() if "=" in line)
                if action == "list":
                    return type("Result", (), {"stdout": self.grub_env.read_text(), "stderr": "", "returncode": 0})()
                if action == "set":
                    for arg in argv[3:]:
                        key, value = arg.split("=", 1)
                        values[key] = value
                elif action == "unset":
                    for key in argv[3:]:
                        values.pop(key, None)
                state["value"] = values.get("synex_default")
                self.grub_env.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()

        manager = GenerationManager(
            btrfs=self.fake,
            command_runner=runner,
            grub_cfg=self.grub_cfg,
            grub_env=self.grub_env,
            health_store=HealthStore(self.top / "health-store", owner_uid=os.geteuid()),
        )
        return manager, state, calls

    def test_gen_default_pinned_allows_active_and_writes_after_grub_validation(self):
        self._add_delete_generations(sealed=("gen-0002", "gen-0003"))
        self._write_grub("gen-0003", "gen-0002", "gen-0001")
        manager, state, calls = self._default_manager()

        result = manager.set_default(self.info, "0001")

        self.assertEqual((result.mode, result.generation), ("pinned", "gen-0001"))
        self.assertEqual(state["value"], "synex-gen-0001")
        names = [call[0] for call in calls]
        self.assertLess(names.index("update-grub"), names.index("grub-editenv", names.index("update-grub")))
        self.assertIn(("grub-editenv", str(self.grub_env), "set", "synex_default=synex-gen-0001"), calls)

    def test_gen_default_pending_is_rejected_before_grub(self):
        self._add_delete_generations(pending=("gen-0002",))
        self._write_grub("gen-0001")
        manager, state, calls = self._default_manager()

        with self.assertRaises(UsageError):
            manager.set_default(self.info, "0002")

        self.assertIsNone(state["value"])
        self.assertNotIn(("update-grub",), calls)

    def test_gen_default_to_another_generation_disarms_stale_trial_episode(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0002", "gen-0001")
        manager, _state, _calls = self._default_manager()
        stale_episode = HealthEpisode(
            str(uuid.uuid4()), "gen-0003", str(uuid.uuid4()), str(uuid.uuid4()),
            "gen-0001", str(uuid.uuid4()), str(uuid.uuid4()), 3,
        )
        manager.health_store.write_episode(stale_episode)

        manager.set_default(self.info, "0002")

        self.assertIsNone(manager.health_store.read_episode())

    def test_repeating_same_pinned_trial_default_does_not_reload_attempt_budget(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0002", "gen-0001")
        manager, _state, _calls = self._default_manager(initial="synex-gen-0002")
        episode = HealthEpisode(
            str(uuid.uuid4()), "gen-0002", str(uuid.uuid4()), str(uuid.uuid4()),
            "gen-0001", str(uuid.uuid4()), str(uuid.uuid4()), 2,
        )
        manager.health_store.write_episode(episode)

        manager.set_default(self.info, "0002")

        self.assertEqual(manager.health_store.read_episode(), episode)

    def test_explicit_candidate_selection_after_fallback_arms_a_fresh_episode(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0002", "gen-0001")
        manager, _state, _calls = self._default_manager(initial="synex-gen-0001")
        source_identity, candidate_identity = self._health_catalog_for_pair(
            manager.health_store
        )
        manager.health_store.confirm(source_identity.root_uuid)
        old_episode = HealthEpisode(
            str(uuid.uuid4()), "gen-0002", candidate_identity.root_uuid,
            candidate_identity.state_uuid, "gen-0001", source_identity.root_uuid,
            source_identity.state_uuid, 3, phase="recovery-pending",
        )
        manager.health_store.write_episode(old_episode)
        manager.capability_probe = lambda *_args, **_kwargs: BootCountCapability(
            True, "efi", "test backend", 8192, 4096
        )
        runner = manager.command_runner

        def publish_episode(argv):
            result = runner(argv)
            if tuple(argv) == ("update-grub",):
                episode = manager.health_store.read_episode()
                if episode is not None and episode.phase == "armed":
                    with self.grub_cfg.open("a", encoding="ascii") as output:
                        output.write(f"# synex-health-{episode.episode_id}\\n")
            return result

        manager.command_runner = publish_episode

        manager.set_default(self.info, "0002")

        current = manager.health_store.read_episode()
        self.assertIsNotNone(current)
        self.assertEqual(current.phase, "armed")
        self.assertEqual(current.attempts, 3)
        self.assertNotEqual(current.episode_id, old_episode.episode_id)

    def test_gen_default_update_failure_does_not_change_grubenv(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0002", "gen-0001")
        manager, state, calls = self._default_manager(failures={"update-grub"})

        with self.assertRaises(RuntimeError):
            manager.set_default(self.info, "0002")

        self.assertIsNone(state["value"])
        self.assertNotIn("set", [call[2] for call in calls if call[0] == "grub-editenv"])

    def test_gen_default_auto_unsets_pinned_value(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0002", "gen-0001")
        manager, state, calls = self._default_manager(initial="synex-gen-0001")

        result = manager.set_default(self.info, "auto")

        self.assertEqual((result.mode, result.generation), ("auto", "gen-0002"))
        self.assertIsNone(state["value"])
        self.assertIn(("grub-editenv", str(self.grub_env), "unset", "synex_default"), calls)

    def test_delete_sealed_generation_removes_root_and_state_after_grub(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001")
        manager = self._delete_manager()

        self.assertEqual(manager.delete_sealed(self.info, "0002"), ["gen-0002"])
        self.assertFalse((self.top / "@immutable-generations/gen-0002").exists())
        self.assertFalse((self.top / "@immutable-state/gen-0002").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertEqual(
            self.fake.events,
            ["set_readonly", "update-grub", "grub-script-check", "delete:gen-0002", "delete:gen-0002"],
        )

    def test_gen_delete_cleans_only_committed_syncpoint_after_grub_unpublish(self):
        self._add_delete_generations(sealed=("gen-0002",))
        syncpoint = self._committed_syncpoint("gen-0002")
        self._write_grub("gen-0001")
        manager = self._delete_manager()
        manager.syncpoint_factory = Syncpoint
        self.assertEqual(manager.delete_sealed(self.info, "0002"), ["gen-0002"])
        self.assertFalse(syncpoint.path.exists())

    def test_incomplete_generation_deletion_recovers_from_syncpoint_before_store_audit(self):
        self._add_delete_generations(sealed=("gen-0002",))
        syncpoint = self._committed_syncpoint("gen-0002")
        self._write_grub("gen-0001")
        self._write_retention_config("gen-0001", 2)
        self.fake.fail_on_delete = self.fake.delete_count + 2
        manager = self._delete_manager()
        manager.syncpoint_factory = Syncpoint
        with self.assertRaisesRegex(SynexError, "failed while deleting gen-0002"):
            manager.delete_sealed(self.info, "0002")
        self.assertFalse((self.top / "@immutable-generations/gen-0002").exists())
        self.assertTrue((self.top / "@immutable-state/gen-0002").exists())
        self.assertEqual(syncpoint.phase(), "deleting")
        self.fake.fail_on_delete = None
        manager.clean(self.info)
        self.assertFalse((self.top / "@immutable-state/gen-0002").exists())
        self.assertFalse(syncpoint.path.exists())

    def test_gen_clean_removes_committed_syncpoint_for_retained_candidate(self):
        self._add_delete_generations(sealed=("gen-0002", "gen-0003"))
        self._write_retention_config("gen-0001", 2)
        syncpoint = self._committed_syncpoint("gen-0002")
        self._write_grub("gen-0003", "gen-0001")
        info = self.info.__class__(**{**self.info.__dict__, "current": "gen-0001"})
        manager = self._delete_manager()
        manager.syncpoint_factory = Syncpoint
        result = manager.clean(info)
        self.assertEqual(result.deleted, ("gen-0002",))
        self.assertFalse(syncpoint.path.exists())

    def test_create_removes_verified_committed_orphan_before_reusing_generation_name(self):
        self.add_generation("gen-0001")
        self.add_generation("gen-0002", root_readonly=True)
        syncpoint = self._committed_syncpoint("gen-0002")
        self.fake.delete_subvolume(self.top / "@immutable-state/gen-0002")
        self.fake.delete_subvolume(self.top / "@immutable-generations/gen-0002")
        self.assertTrue(syncpoint.path.exists())
        manager = self.manager()
        manager.syncpoint_factory = Syncpoint
        self.assertEqual(manager.create(self.info), "gen-0002")
        self.assertTrue((syncpoint.path / "base/etc/fstab").is_file())
        self.assertEqual(syncpoint.phase(), "ready")

    def test_delete_active_generation_fails_before_mutation(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()

        with self.assertRaises(UsageError) as raised:
            manager.delete_sealed(self.info, "0001")

        self.assertIn("active generation: gen-0001", str(raised.exception))
        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])
        self.assertEqual(self.update_grub_calls, 0)

    def test_delete_pending_generation_fails_before_mutation(self):
        self._add_delete_generations(sealed=("gen-0002",), pending=("gen-0003",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()

        with self.assertRaises(UsageError) as raised:
            manager.delete_sealed(self.info, "0003")

        self.assertIn("pending generation gen-0003", str(raised.exception))
        self.assertIn("discard", str(raised.exception))
        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_missing_selector_match_fails_before_mutation(self):
        self._add_delete_generations(sealed=("gen-0002",))
        manager = self._delete_manager()

        with self.assertRaises(ArchitectureError) as raised:
            manager.delete_sealed(self.info, "0090-0099")

        self.assertIn("no existing generations match selector", str(raised.exception))
        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_range_and_holes(self):
        self._add_delete_generations(sealed=("gen-0002", "gen-0004"))
        self._write_grub("gen-0001")
        manager = self._delete_manager()

        self.assertEqual(manager.delete_sealed(self.info, "0002-0005"), ["gen-0002", "gen-0004"])
        self.assertFalse((self.top / "@immutable-generations/gen-0002").exists())
        self.assertFalse((self.top / "@immutable-generations/gen-0004").exists())

    def test_delete_range_with_active_fails_without_partial_delete(self):
        self._add_delete_generations(sealed=("gen-0002", "gen-0004"))
        self._write_grub("gen-0001", "gen-0002", "gen-0004")
        manager = self._delete_manager()

        with self.assertRaises(UsageError):
            manager.delete_sealed(self.info, "0001-0004")

        self.assertTrue((self.top / "@immutable-generations/gen-0002").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0004").exists())
        self.assertEqual(self.fake.events, [])

    def test_delete_range_with_pending_fails_without_partial_delete(self):
        self._add_delete_generations(sealed=("gen-0002",), pending=("gen-0003",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()

        with self.assertRaises(UsageError):
            manager.delete_sealed(self.info, "0001-0003")

        self.assertTrue((self.top / "@immutable-generations/gen-0002").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0003").exists())
        self.assertEqual(self.fake.events, [])

    def test_delete_all_excludes_active_and_pending(self):
        self._add_delete_generations(
            sealed=("gen-0002", "gen-0004"),
            pending=("gen-0005",),
        )
        self._write_grub("gen-0001")
        manager = self._delete_manager()

        self.assertEqual(manager.delete_sealed(self.info, "all"), ["gen-0002", "gen-0004"])
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0005").exists())

    def test_delete_all_without_eligible_generations_does_nothing(self):
        self._add_delete_generations(pending=("gen-0002",))
        manager = self._delete_manager()

        self.assertEqual(manager.delete_sealed(self.info, "all"), [])
        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_rejects_inconsistent_stores_before_mutation(self):
        self._add_delete_generations(sealed=("gen-0002",))
        extra_root = self.top / "@immutable-generations/gen-0003"
        extra_root.mkdir()
        self.fake.properties[str(extra_root)] = True
        manager = self._delete_manager()

        with self.assertRaises(ArchitectureError):
            manager.delete_sealed(self.info, "all")

        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_rejects_active_transaction_mounts_before_btrfs(self):
        self._add_delete_generations(sealed=("gen-0002",))
        manager = self._delete_manager(active_mounts=True)

        with self.assertRaises(ArchitectureError):
            manager.delete_sealed(self.info, "0002")

        self.assertEqual(self.fake.mount_calls, [])
        self.assertEqual(self.fake.events, [])

    def test_delete_grub_update_failure_rolls_back_roots(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager(
            command_failures={("update-grub", 1): RuntimeError("publish failed")}
        )

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("publish failed", str(raised.exception))
        self.assertIn("restored to sealed", str(raised.exception))
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(self.update_grub_calls, 2)
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_grub_script_check_failure_rolls_back_roots(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001")
        manager = self._delete_manager(
            command_failures={("grub-script-check", 1): RuntimeError("check failed")}
        )

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("check failed", str(raised.exception))
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))
        self.assertEqual(self.update_grub_calls, 2)
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_rejects_target_still_present_in_grub(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager()

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("gen-0002", str(raised.exception))
        self.assertEqual(self.fake.delete_calls, [])
        self.assertTrue(self.fake.property_readonly(self.top / "@immutable-generations/gen-0002"))

    def test_delete_rejects_missing_active_grub_entry(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub()
        manager = self._delete_manager()

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("no bootable Synex Immutable generation", str(raised.exception))
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_default_generation_fails_before_mutation(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager(grubenv_output="synex_default=synex-gen-0002\n")

        with self.assertRaises(UsageError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("default generation: gen-0002", str(raised.exception))
        self.assertEqual(self.fake.events, [])
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_all_preserves_active_and_pinned_default(self):
        self._add_delete_generations(sealed=("gen-0002", "gen-0003", "gen-0004"))
        self._write_grub("gen-0003", "gen-0001")
        manager = self._delete_manager(grubenv_output="synex_default=synex-gen-0003\n")

        self.assertEqual(manager.delete_sealed(self.info, "all"), ["gen-0002", "gen-0004"])
        self.assertTrue((self.top / "@immutable-generations/gen-0001").exists())
        self.assertTrue((self.top / "@immutable-generations/gen-0003").exists())

    def test_delete_reports_grub_rollback_failure(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001", "gen-0002")
        manager = self._delete_manager(
            command_failures={
                ("update-grub", 1): RuntimeError("publish failed"),
                ("update-grub", 2): RuntimeError("rollback failed"),
            }
        )

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("publish failed", str(raised.exception))
        self.assertIn("rollback failed", str(raised.exception))
        self.assertEqual(self.fake.delete_calls, [])

    def test_delete_physical_failure_refreshes_grub_without_false_success(self):
        self._add_delete_generations(sealed=("gen-0002",))
        self._write_grub("gen-0001")
        self.fake.fail_on_delete = 2
        manager = self._delete_manager()

        with self.assertRaises(SynexError) as raised:
            manager.delete_sealed(self.info, "0002")

        self.assertIn("gen-0002", str(raised.exception))
        self.assertIn("simulated delete failure", str(raised.exception))
        self.assertEqual(self.update_grub_calls, 2)
