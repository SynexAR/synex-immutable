import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.apt import AptManager, apt_get_command, validate_apt_request
from synex_immutable.errors import ArchitectureError, UsageError
from synex_immutable.state import STATE_REQUIRED_RELATIVE_PATHS, STATE_VAR_RELATIVE_PATHS
from synex_immutable.system import ArchitectureInfo
from synex_immutable.syncpoint import Syncpoint


class Result:
    stdout = ""
    stderr = ""


class FakeBtrfs:
    def __init__(self, top):
        self.top = top
        self.properties = {}
        self.uuids = {}

    @contextmanager
    def mounted_top_level(self, device, *, readonly):
        yield self.top

    def property_readonly(self, path):
        return self.properties[str(path)]

    def snapshot(self, source, destination):
        shutil.copytree(source, destination)
        self.uuids[str(destination)] = f"uuid-{len(self.uuids) + 1}"

    def subvolume_uuid(self, path):
        return self.uuids.setdefault(str(path), f"uuid-{len(self.uuids) + 1}")

    def set_readonly(self, path, readonly):
        pass

    def delete_subvolume(self, path):
        shutil.rmtree(path)


class FakeTransaction:
    instances = []
    fail = None
    audit_fail = None

    def __init__(self, device, generation, state):
        self.generation = generation
        self.state = state
        self.commands = []
        self.staged = []
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def stage_deb(self, package):
        self.staged.append(package)
        return "/tmp/" + package.name

    def run(self, command):
        self.commands.append(command)
        if self.fail:
            raise RuntimeError(self.fail)
        return Result()

    def audit_dpkg(self):
        if self.audit_fail:
            raise RuntimeError(self.audit_fail)


class AptTests(unittest.TestCase):
    def setUp(self):
        FakeTransaction.instances = []
        FakeTransaction.fail = None
        FakeTransaction.audit_fail = None
        self.tempdir = tempfile.TemporaryDirectory()
        self.top = Path(self.tempdir.name)
        (self.top / "@immutable-generations").mkdir()
        (self.top / "@immutable-state").mkdir()
        self.fake = FakeBtrfs(self.top)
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

    def add_generation(self, name, root_ro):
        root = self.top / "@immutable-generations" / name
        state = self.top / "@immutable-state" / name
        root.mkdir()
        state.mkdir()
        for relative in STATE_REQUIRED_RELATIVE_PATHS:
            (state / relative).mkdir(parents=True, exist_ok=True)
        self.fake.properties[str(root)] = root_ro
        self.fake.properties[str(state)] = False

    def manager(self):
        return AptManager(self.fake, FakeTransaction)

    def test_command_construction_is_limited(self):
        self.assertEqual(apt_get_command("update", ()), ["apt-get", "--assume-yes", "update"])
        self.assertEqual(validate_apt_request("install", ("foo",)), ("foo",))
        with self.assertRaises(UsageError):
            validate_apt_request("update", ("--option=bad",))

    def test_selects_only_pending(self):
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        result = self.manager().run(self.info, "update", ())
        self.assertIsInstance(result, Result)
        self.assertEqual(FakeTransaction.instances[0].generation, "gen-0002")

    def test_rejects_without_pending_and_multiple_pending(self):
        self.add_generation("gen-0001", True)
        with self.assertRaises(ArchitectureError):
            self.manager().run(self.info, "update", ())
        self.tempdir.cleanup()
        self.setUp()
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        self.add_generation("gen-0003", False)
        with self.assertRaises(ArchitectureError):
            self.manager().run(self.info, "update", ())

    def _package_status(self):
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        status = self.top / "@immutable-state/gen-0002/var/lib/dpkg/status"
        status.write_text(
            "Package: test-package\n"
            "Status: install ok installed\n"
            "Priority: optional\n"
            "Section: misc\n"
            "Installed-Size: 1\n"
            "Maintainer: Test <test@example.invalid>\n"
            "Architecture: all\n"
            "Version: 1.0-1\n"
            "Description: test package\n\n"
        )
        return status

    def test_package_fingerprint_changes_on_install_upgrade_remove_and_status_change(self):
        status = self._package_status()
        manager = self.manager()
        before = manager.package_state(self.info, "gen-0002")
        original = status.read_text()
        candidates = (
            original.replace("Version: 1.0-1", "Version: 2.0-1"),
            original + original.replace("test-package", "new-package"),
            original.replace("Package: test-package", "Package: other-package"),
            original.replace("install ok installed", "hold ok installed"),
        )
        for value in candidates:
            with self.subTest(value=value):
                status.write_text(value)
                self.assertNotEqual(manager.package_state(self.info, "gen-0002"), before)
        status.write_text(original)
        lists = status.parents[2] / "lib/apt/lists"
        lists.mkdir(parents=True, exist_ok=True)
        (lists / "new-index").write_text("updated package index")
        self.assertEqual(manager.package_state(self.info, "gen-0002"), before)

    def test_package_fingerprint_rejects_uncertain_state(self):
        status = self._package_status()
        manager = self.manager()
        with self.assertRaisesRegex(ArchitectureError, "unexpected pending"):
            manager.package_state(self.info, "gen-0003")
        for invalid in ("", "not a dpkg status record\n"):
            status.write_text(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(Exception):
                manager.package_state(self.info, "gen-0002")
        status.unlink()
        with self.assertRaises(ArchitectureError):
            manager.package_state(self.info, "gen-0002")
        external = self.top / "external"
        external.write_text("untouched")
        status.symlink_to(external)
        with self.assertRaises(ArchitectureError):
            manager.package_state(self.info, "gen-0002")
        self.assertEqual(external.read_text(), "untouched")

    def test_failure_preserves_pending(self):
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        FakeTransaction.fail = "apt failed"
        with self.assertRaises(RuntimeError):
            self.manager().run(self.info, "install", ("foo",))
        self.assertTrue((self.top / "@immutable-generations/gen-0002").is_dir())

    def test_dpkg_audit_failure_preserves_pending(self):
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        FakeTransaction.audit_fail = "audit failed"
        with self.assertRaises(RuntimeError):
            self.manager().run(self.info, "update", ())
        self.assertTrue((self.top / "@immutable-generations/gen-0002").is_dir())

    def test_apt_refuses_pending_with_incomplete_syncpoint_recovery(self):
        self.add_generation("gen-0001", True)
        self.add_generation("gen-0002", False)
        roots = self.top / "@immutable-generations"
        states = self.top / "@immutable-state"
        syncpoint = Syncpoint(self.top, "gen-0002", self.fake)
        syncpoint.create(roots / "gen-0001", states / "gen-0001",
                         roots / "gen-0002", states / "gen-0002", "gen-0001")
        syncpoint.capture_source(states / "gen-0001")
        syncpoint.begin_apply(roots / "gen-0002", states / "gen-0002")
        with self.assertRaisesRegex(ArchitectureError, "interrupted /etc seal recovery"):
            self.manager().run(self.info, "update", ())
        self.assertEqual(FakeTransaction.instances, [])
