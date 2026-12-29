import fcntl
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.state import (
    STATE_VAR_RELATIVE_PATHS,
    initialize_state_v2,
    inspect_state_layout,
    package_state_locks,
)
from synex_immutable.errors import SynexError


class StateTests(unittest.TestCase):
    def test_legacy_and_v2_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            (state / "etc").mkdir(parents=True)
            self.assertEqual(inspect_state_layout(state).version, "v1")
            for relative in STATE_VAR_RELATIVE_PATHS:
                (state / relative).mkdir(parents=True)
            self.assertEqual(inspect_state_layout(state).version, "v2")

    def test_initialize_next_without_mutating_active_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active_state = root / "active-state"
            next_state = root / "next-state"
            active_var = root / "active-var"
            (active_state / "etc").mkdir(parents=True)
            for relative in STATE_VAR_RELATIVE_PATHS:
                source = active_var / relative.relative_to("var")
                source.mkdir(parents=True)
                (source / "marker").write_text(relative.as_posix(), encoding="utf-8")
            (next_state / "etc").mkdir(parents=True)

            initialize_state_v2(next_state, active_var)

            self.assertEqual(inspect_state_layout(next_state).version, "v2")
            self.assertEqual(inspect_state_layout(active_state).version, "v1")
            self.assertEqual(
                (next_state / "var/lib/dpkg/marker").read_text(encoding="utf-8"),
                "var/lib/dpkg",
            )

    def test_existing_lockfile_is_locked_and_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock"
            lock.touch()
            with package_state_locks((lock,)):
                self.assertTrue(lock.exists())
                descriptor = os.open(lock, os.O_RDONLY)
                try:
                    self.assertTrue(stat.S_ISREG(os.fstat(descriptor).st_mode))
                finally:
                    os.close(descriptor)
            self.assertTrue(lock.exists())

    def test_missing_lockfile_is_created_and_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "new-lock"
            self.assertFalse(lock.exists())
            with package_state_locks((lock,)):
                self.assertTrue(lock.is_file())
            self.assertTrue(lock.exists())

    def test_occupied_lock_fails_without_removing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "busy-lock"
            lock.touch()
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys, time\n"
                        "handle = open(sys.argv[1], 'r+')\n"
                        "fcntl.lockf(handle, fcntl.LOCK_EX)\n"
                        "print('ready', flush=True)\n"
                        "time.sleep(30)\n"
                    ),
                    str(lock),
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with self.assertRaises(SynexError):
                    with package_state_locks((lock,)):
                        pass
                self.assertTrue(lock.exists())
            finally:
                child.terminate()
                child.wait(timeout=5)
                child.stdout.close()
