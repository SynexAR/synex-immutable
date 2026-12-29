import os
import pwd
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.config import SynexConfig
from synex_immutable.healthcheck import CheckResult, Deadline, ProbeError, RuntimeVerifier


BOOT_ID = "a3edb5f0-0294-ec47-8ca8-fdda62df25a2"


class HealthcheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cmdline = self.root / "cmdline"
        self.boot_id = self.root / "boot-id"
        self.default_target = self.root / "default.target"
        self.target_file = self.root / "multi-user.target"
        self.target_file.touch()
        self.default_target.symlink_to(self.target_file)
        self.boot_id.write_text(BOOT_ID, encoding="ascii")
        self.clock = [0.0]
        self.commands = []
        self.responses = {}

        def runner(argv, *, timeout, env=None, uid=None):
            argv = tuple(argv)
            self.commands.append((argv, timeout, env, uid))
            output, code = self.responses.get(argv[0:2], ("", 0))
            if argv[0] == "systemctl" and "--property=LoadState" in argv:
                unit = argv[2]
                output = self.responses.get(("unit", unit), "LoadState=loaded\nActiveState=active\n")
            return SimpleNamespace(stdout=output, stderr="", returncode=code)

        self.runner = runner
        self.info = SimpleNamespace(valid=True, validation_errors=(), state_validation_errors=())
        self.inspector = SimpleNamespace(inspect=lambda: self.info)

    def tearDown(self):
        self.temp.cleanup()

    def verifier(self, *, config=None, cmdline="systemd.unit=multi-user.target", runner=None):
        self.cmdline.write_text(cmdline, encoding="ascii")
        return RuntimeVerifier(
            inspector=self.inspector,
            config=config or SynexConfig(5),
            command_runner=runner or self.runner,
            cmdline_path=self.cmdline,
            boot_id_path=self.boot_id,
            default_target_path=self.default_target,
            monotonic=lambda: self.clock[0],
            sleep=lambda delay: self.clock.__setitem__(0, self.clock[0] + delay),
        )

    def test_architecture_inspection_is_mandatory(self):
        self.info.valid = False
        self.info.validation_errors = ("bad root",)
        result = self.verifier().verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertFalse(result.architecture_valid)
        self.assertEqual([check.name for check in result.checks], ["architecture"])

    def test_multi_user_target_and_required_service_pass(self):
        config = SynexConfig(5, "ENABLED", 5, 3, ("sshd.service",))
        result = self.verifier(config=config).verify()
        self.assertEqual((result.health, result.target), ("HEALTHY", "multi-user.target"))
        self.assertTrue(any(check.name == "required-service:sshd.service" and check.passed for check in result.checks))

    def test_disabled_level_two_still_checks_required_services(self):
        config = SynexConfig(5, "DISABLED", 5, 3, ("sshd.service",))
        result = self.verifier(config=config, cmdline="systemd.unit=graphical.target").verify()
        self.assertEqual(result.health, "HEALTHY")
        self.assertIsNone(result.target)
        self.assertTrue(any(call[0][0] == "systemctl" and call[0][2] == "sshd.service" for call in self.commands))

    def test_inactive_required_service_degrades_health(self):
        self.responses[("unit", "sshd.service")] = "LoadState=loaded\nActiveState=inactive\n"
        config = SynexConfig(5, "ENABLED", 1, 3, ("sshd.service",))
        result = self.verifier(config=config).verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertFalse(result.checks[-1].passed)

    def test_deadline_tail_does_not_replace_observed_failure_with_timeout(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ("sshd.service",))
        self.responses[("unit", "sshd.service")] = "LoadState=loaded\nActiveState=failed\n"

        def runner(argv, *, timeout, env=None, uid=None):
            if timeout < 0.01:
                self.clock[0] += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            self.clock[0] += 0.03
            return self.runner(argv, timeout=timeout, env=env, uid=uid)

        verifier = self.verifier(config=config, runner=runner)
        # A final sleep can return just before the absolute deadline.
        verifier.sleep = lambda delay: self.clock.__setitem__(
            0, self.clock[0] + (delay - 0.000001 if delay < 0.25 else delay)
        )
        result = verifier.verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertEqual(result.checks[-1].detail, "failed")
        self.assertLessEqual(self.clock[0], 1)

    def test_graphical_wait_does_not_starve_required_service_observation(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ("required.service",))
        self.responses[("unit", "required.service")] = "LoadState=loaded\nActiveState=failed\n"
        result = self.verifier(config=config, cmdline="systemd.unit=graphical.target").verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertEqual(result.checks[-1].detail, "failed")
        self.assertTrue(any(call[0][2] == "required.service" for call in self.commands
                            if call[0][:2] == ("systemctl", "show")))
        self.assertLessEqual(self.clock[0], 1)

    def test_actual_required_service_query_timeout_remains_unknown(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ("required.service",))

        def runner(argv, *, timeout, env=None, uid=None):
            if argv[:3] == ["systemctl", "show", "required.service"]:
                self.clock[0] += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return self.runner(argv, timeout=timeout, env=env, uid=uid)

        result = self.verifier(config=config, runner=runner).verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertTrue(result.checks[-1].infrastructure_error)

    def test_required_services_are_rechecked_while_graphical_session_waits(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ("required.service",))
        verifier = self.verifier(config=config, cmdline="systemd.unit=graphical.target")

        def active(unit, deadline):
            if unit == "required.service":
                return (self.clock[0] == 0, "active" if self.clock[0] == 0 else "failed")
            return True, "active"

        verifier._active = active
        verifier._graphical_observe = lambda deadline: (self.clock[0] >= 0.25, "graphical observation")
        result = verifier.verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertEqual(result.checks[-1].detail, "failed")

    def test_service_failure_during_successful_graphical_probe_prevents_confirmation(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ("required.service",))
        verifier = self.verifier(config=config, cmdline="systemd.unit=graphical.target")
        def active(unit, deadline):
            return (self.clock[0] == 0, "active" if self.clock[0] == 0 else "failed")
        def graphical(deadline):
            self.clock[0] += 0.1
            return True, "graphical observation"
        verifier._active = active
        verifier._graphical_observe = graphical
        result = verifier.verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertEqual(result.checks[-1].detail, "failed")

    def test_incomplete_systemctl_response_is_unknown(self):
        config = SynexConfig(5, "DISABLED", 1, 3, ("required.service",))
        self.responses[("unit", "required.service")] = "LoadState=loaded\n"
        result = self.verifier(config=config).verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertTrue(result.checks[-1].infrastructure_error)

    def test_only_active_local_graphical_sessions_are_probed(self):
        verifier = self.verifier(cmdline="systemd.unit=graphical.target")
        session = {"Type": "x11", "Class": "greeter", "Remote": "no",
                   "Seat": "seat0", "Active": "yes", "State": "active"}
        sessions = {
            "remote": dict(session, Id="remote", Remote="yes"),
            "inactive": dict(session, Id="inactive", Active="no"),
            "ssh": dict(session, Id="ssh", Seat="", Type="tty"),
            "greeter": dict(session, Id="greeter"),
        }
        verifier._sessions = lambda deadline: list(sessions)
        verifier._session_properties = lambda session_id, deadline: sessions[session_id]
        probed = []
        def probe(properties, deadline):
            probed.append(properties["Id"])
            return CheckResult("desktop-session", True, "verified")
        verifier._probe_session = probe
        result = verifier.verify()
        self.assertEqual(result.health, "HEALTHY")
        self.assertEqual(probed, ["greeter"])

    def test_validated_wayland_endpoint_timeout_is_functional_failure(self):
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        self.responses[("loginctl", "show-user")] = (str(runtime), 0)
        verifier = self._graphical_verifier()
        verifier._check_wayland_socket = lambda *_: None
        session = {"Id": "4", "User": str(os.geteuid()), "Seat": "seat0",
                   "Remote": "no", "Type": "wayland", "Class": "greeter",
                   "State": "active", "Active": "yes"}

        def runner(argv, *, timeout, env=None, uid=None):
            if argv[0] == "wayland-info":
                self.clock[0] += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return self.runner(argv, timeout=timeout, env=env, uid=uid)

        verifier.command_runner = runner
        result = verifier._probe_session(session, Deadline(1, lambda: self.clock[0]))
        self.assertFalse(result.passed)
        self.assertFalse(result.infrastructure_error)
        self.assertIn("protocol probe timed out", result.detail)

    def test_unobserved_required_service_is_unknown(self):
        config = SynexConfig(5, "DISABLED", 1, 3, ("required.service",))
        verifier = self.verifier(config=config)
        def inspect():
            self.clock[0] = 1
            return self.info
        verifier.inspector.inspect = inspect
        result = verifier.verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertTrue(result.checks[-1].infrastructure_error)

    def test_graphical_loginctl_timeout_is_unknown(self):
        config = SynexConfig(5, "ENABLED", 1, 3, ())

        def runner(argv, *, timeout, env=None, uid=None):
            if argv[0] == "loginctl":
                self.clock[0] += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return self.runner(argv, timeout=timeout, env=env, uid=uid)

        result = self.verifier(config=config, cmdline="systemd.unit=graphical.target", runner=runner).verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertTrue(result.checks[1].infrastructure_error)

    def test_unsupported_explicit_target_is_unknown_and_suppresses_automatic_action(self):
        result = self.verifier(cmdline="systemd.unit=rescue.target").verify()
        self.assertEqual(result.health, "UNKNOWN")
        self.assertEqual(result.checks[1].name, "boot-target")
        self.assertFalse(result.checks[1].passed)
        self.assertTrue(result.checks[1].infrastructure_error)

    def test_graphical_target_requires_display_manager_and_verified_session(self):
        self.responses[("unit", "graphical.target")] = "LoadState=loaded\nActiveState=active\n"
        self.responses[("unit", "display-manager.service")] = "LoadState=loaded\nActiveState=active\n"
        self.responses[("loginctl", "list-sessions", "--no-legend", "--no-pager")] = ("", 0)
        result = self.verifier(cmdline="systemd.unit=graphical.target").verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertEqual(result.checks[1].name, "graphical-session")
        self.assertIn("no active local graphical", result.checks[1].detail)
        self.assertLessEqual(self.clock[0], 120)

    def test_target_readiness_wait_uses_one_monotonic_deadline(self):
        self.responses[("unit", "multi-user.target")] = "LoadState=loaded\nActiveState=activating\n"
        config = SynexConfig(5, "ENABLED", 2, 3, ())
        result = self.verifier(config=config).verify()
        self.assertEqual(result.health, "DEGRADED")
        self.assertLessEqual(self.clock[0], 2)
        self.assertTrue(all(timeout <= 2 for _argv, timeout, _env, _uid in self.commands))

    def test_default_target_symlink_is_used_when_cmdline_has_no_override(self):
        self.cmdline.write_text("quiet splash", encoding="ascii")
        result = self.verifier(cmdline="quiet splash").verify()
        self.assertEqual(result.target, "multi-user.target")

    def _graphical_verifier(self):
        verifier = self.verifier(cmdline="systemd.unit=graphical.target")
        verifier._process_environments = lambda _session, _uid: [
            {"WAYLAND_DISPLAY": "wayland-0"}
        ]
        return verifier

    def test_wayland_session_uses_owned_socket_clean_environment_and_session_uid(self):
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        runtime.chmod(0o700)
        self.responses[("loginctl", "show-user")] = (str(runtime) + "\n", 0)
        verifier = self._graphical_verifier()
        verifier._check_wayland_socket = lambda runtime_path, display, uid: self.assertEqual(
            (runtime_path, display, uid), (runtime, "wayland-0", os.geteuid())
        )
        session = {
            "Id": "4", "User": str(os.geteuid()), "Name": "bruno", "Seat": "seat0",
            "Remote": "no", "Type": "wayland", "Class": "user", "State": "active",
            "Active": "yes", "Leader": "1234",
        }

        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))

        self.assertTrue(result.passed, result.detail)
        call = next(item for item in self.commands if item[0][0] == "wayland-info")
        account = pwd.getpwuid(os.geteuid())
        self.assertEqual(call[2], {
            "PATH": "/usr/bin:/bin", "HOME": account.pw_dir,
            "USER": account.pw_name, "LOGNAME": account.pw_name,
            "XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": "wayland-0",
        })
        self.assertEqual(call[3], os.geteuid())

    def test_wayland_ambiguous_displays_are_not_a_proven_failure(self):
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        self.responses[("loginctl", "show-user")] = (str(runtime), 0)
        verifier = self._graphical_verifier()
        verifier._process_environments = lambda *_: [
            {"WAYLAND_DISPLAY": "wayland-0"}, {"WAYLAND_DISPLAY": "wayland-1"}
        ]
        session = {"Id": "4", "User": str(os.geteuid()), "Seat": "seat0",
                   "Remote": "no", "Type": "wayland", "Class": "user",
                   "State": "active", "Active": "yes"}
        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))
        self.assertFalse(result.passed)
        self.assertTrue(result.infrastructure_error)
        self.assertFalse(any(call[0][0] == "wayland-info" for call in self.commands))
        self.assertFalse(any(call[0][:2] == ("systemctl", "--user") for call in self.commands))

    def _systemd_managed_wayland(self):
        """Reproduce beta1: startplasma in the session scope, KWin in user session.slice."""
        uid = os.geteuid()
        runtime = self.root / "runtime-manager"
        runtime.mkdir(mode=0o700)
        runtime.chmod(0o700)
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        (proc / "net" / "unix").write_text(
            "Num RefCount Protocol Flags Type St Inode Path\n"
            f"00000000: 00000002 00000000 00010000 0001 01 9054 {runtime}/wayland-0\n",
            encoding="ascii",
        )

        def process(pid, cgroup, env, euid=uid):
            base = proc / str(pid)
            (base / "fd").mkdir(parents=True)
            (base / "status").write_text(f"Uid:\t{euid}\t{euid}\t{euid}\t{euid}\n")
            (base / "cgroup").write_text(f"0::{cgroup}\n")
            (base / "environ").write_bytes(
                b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items())
            )
            return base

        prefix = f"/user.slice/user-{uid}.slice"
        process(1226, f"{prefix}/session-3.scope", {"XDG_SESSION_TYPE": "wayland"})
        listener = process(
            1266, f"{prefix}/user@{uid}.service/session.slice/plasma-kwin_wayland.service",
            {},
        )
        (listener / "fd" / "17").symlink_to("socket:[9054]")
        process(
            1388, f"{prefix}/user@{uid}.service/session.slice/plasma-plasmashell.service",
            {"WAYLAND_DISPLAY": "wayland-0"},
        )
        session = {
            "Id": "3", "User": str(uid), "Name": pwd.getpwuid(uid).pw_name,
            "Seat": "seat0", "Remote": "no", "Type": "wayland", "Class": "user",
            "State": "active", "Active": "yes", "Leader": "1194", "Scope": "session-3.scope",
        }
        sessions = {
            "3": session, "4": {**session, "Id": "4", "Class": "manager", "Type": "unspecified"},
        }
        verifier = self.verifier(cmdline="systemd.unit=graphical.target")
        verifier.proc_root = proc
        verifier._sessions = lambda _deadline: list(sessions)
        verifier._session_properties = lambda sid, _deadline: sessions[sid]
        self.responses[("loginctl", "show-user")] = (str(runtime) + "\n", 0)
        manager_env = (
            f"XDG_RUNTIME_DIR={runtime}\nXDG_SESSION_ID=3\n"
            "XDG_SESSION_TYPE=wayland\nWAYLAND_DISPLAY=wayland-0\nDISPLAY=:1\n"
        )
        self.responses[("systemctl", "--user")] = (manager_env, 0)

        def check_socket(runtime_path, display, owner):
            self.assertEqual((runtime_path, display, owner), (runtime, "wayland-0", uid))
            return runtime / display

        verifier._check_wayland_socket = check_socket
        return verifier, session, sessions, listener, runtime, manager_env

    def _assert_managed_wayland_rejected(self, verifier, session):
        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))
        self.assertFalse(result.passed, result.detail)
        self.assertTrue(result.infrastructure_error, result.detail)
        self.assertFalse(any(call[0][0] == "wayland-info" for call in self.commands))

    def test_wayland_systemd_user_session_with_verified_listener(self):
        verifier, session, _, _, runtime, _ = self._systemd_managed_wayland()
        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))
        self.assertTrue(result.passed, result.detail)
        self.assertIn("wayland response verified for session 3", result.detail)
        manager_call = next(call for call in self.commands if call[0][:2] == ("systemctl", "--user"))
        probe = next(call for call in self.commands if call[0][0] == "wayland-info")
        account = pwd.getpwuid(os.geteuid())
        clean = {
            "PATH": "/usr/bin:/bin", "HOME": account.pw_dir,
            "USER": account.pw_name, "LOGNAME": account.pw_name,
            "XDG_RUNTIME_DIR": str(runtime),
        }
        self.assertEqual(manager_call[2], clean)
        self.assertEqual(manager_call[3], os.geteuid())
        self.assertEqual(probe[2], {**clean, "WAYLAND_DISPLAY": "wayland-0"})
        self.assertEqual(probe[3], os.geteuid())

    def test_wayland_systemd_user_session_with_empty_login_scope(self):
        verifier, session, _, _, _, _ = self._systemd_managed_wayland()
        (verifier.proc_root / "1226" / "environ").write_bytes(b"")
        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))
        self.assertTrue(result.passed, result.detail)

    def test_wayland_user_manager_accepts_missing_id_with_unique_gnome_session(self):
        verifier, session, sessions, listener, _, env = self._systemd_managed_wayland()
        uid = os.geteuid()
        (listener / "cgroup").write_text(
            f"0::/user.slice/user-{uid}.slice/user@{uid}.service/session.slice/org.gnome.Shell@wayland.service\n"
        )
        sessions["8"] = {
            **session, "Id": "8", "Type": "tty", "Seat": "",
            "Remote": "yes", "Scope": "session-8.scope", "Leader": "2111",
        }
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3\n", ""), 0)
        result = verifier.verify()
        self.assertEqual(result.health, "HEALTHY")
        self.assertEqual(result.checks[-1].detail, "wayland response verified for session 3")
        self.assertEqual(sum(call[0][0] == "wayland-info" for call in self.commands), 1)

    def test_wayland_user_manager_rejects_empty_session_id(self):
        verifier, session, _, _, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3", "XDG_SESSION_ID="), 0)
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_missing_id_still_rejects_second_graphical_session(self):
        verifier, session, sessions, _, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3\n", ""), 0)
        sessions["8"] = {**session, "Id": "8", "Active": "no", "State": "online", "Seat": "seat1"}
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_missing_id_still_rejects_unrelated_listener(self):
        verifier, session, _, listener, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3\n", ""), 0)
        uid = os.geteuid()
        (listener / "cgroup").write_text(
            f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/unrelated.service\n"
        )
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_missing_id_still_rejects_wrong_runtime_path(self):
        verifier, session, _, _, runtime, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (
            env.replace("XDG_SESSION_ID=3\n", "").replace(str(runtime), "/other/runtime"), 0
        )
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_missing_id_still_rejects_non_wayland_manager(self):
        verifier, session, _, _, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (
            env.replace("XDG_SESSION_ID=3\n", "").replace("XDG_SESSION_TYPE=wayland", "XDG_SESSION_TYPE=x11"), 0
        )
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_missing_id_still_rejects_foreign_listener(self):
        verifier, session, _, listener, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3\n", ""), 0)
        foreign = os.geteuid() + 1
        (listener / "status").write_text(f"Uid:\t{foreign}\t{foreign}\t{foreign}\t{foreign}\n")
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_stale_session_id(self):
        verifier, session, _, _, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace("XDG_SESSION_ID=3", "XDG_SESSION_ID=9"), 0)
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_second_graphical_session(self):
        verifier, session, sessions, _, _, _ = self._systemd_managed_wayland()
        sessions["8"] = {**session, "Id": "8", "Active": "no", "State": "online", "Seat": "seat1"}
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_unrelated_listener(self):
        verifier, session, _, listener, _, _ = self._systemd_managed_wayland()
        uid = os.geteuid()
        (listener / "cgroup").write_text(
            f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/unrelated.service\n"
        )
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_foreign_listener(self):
        verifier, session, _, listener, _, _ = self._systemd_managed_wayland()
        foreign = os.geteuid() + 1
        (listener / "status").write_text(f"Uid:\t{foreign}\t{foreign}\t{foreign}\t{foreign}\n")
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_non_listening_socket(self):
        verifier, session, _, _, _, _ = self._systemd_managed_wayland()
        table = verifier.proc_root / "net" / "unix"
        table.write_text(table.read_text().replace("00010000 0001 01", "00000000 0001 03"))
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_ambiguous_socket_inode(self):
        verifier, session, _, _, runtime, _ = self._systemd_managed_wayland()
        table = verifier.proc_root / "net" / "unix"
        table.write_text(table.read_text() +
                         f"00000001: 00000002 00000000 00010000 0001 01 9055 {runtime}/wayland-0\n")
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_duplicate_environment_key(self):
        verifier, session, _, _, _, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env + "WAYLAND_DISPLAY=wayland-1\n", 0)
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_wrong_runtime_path(self):
        verifier, session, _, _, runtime, env = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = (env.replace(str(runtime), "/other/runtime"), 0)
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_rejects_unverified_socket(self):
        verifier, session, _, _, _, _ = self._systemd_managed_wayland()

        def invalid_socket(*_args):
            raise ProbeError("Wayland session socket has an invalid owner or type")

        verifier._check_wayland_socket = invalid_socket
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_user_manager_failure_is_diagnostic(self):
        verifier, session, _, _, _, _ = self._systemd_managed_wayland()
        self.responses[("systemctl", "--user")] = ("", 1)
        self._assert_managed_wayland_rejected(verifier, session)

    def test_wayland_systemd_user_session_full_verification(self):
        verifier, _, _, _, _, _ = self._systemd_managed_wayland()
        result = verifier.verify()
        self.assertEqual(result.health, "HEALTHY")
        self.assertEqual(result.target, "graphical.target")
        self.assertTrue(any(
            check.passed and check.name == "graphical-session"
            and "wayland response verified for session 3" in check.detail
            for check in result.checks
        ))

    def test_default_target_falls_back_to_systemctl(self):
        self.default_target.unlink()
        self.responses[("systemctl", "get-default")] = ("multi-user.target\n", 0)
        result = self.verifier(cmdline="quiet splash").verify()
        self.assertEqual(result.health, "HEALTHY")
        self.assertEqual(result.target, "multi-user.target")

    def test_required_services_need_same_observation_round(self):
        config = SynexConfig(5, "DISABLED", 1, 3, ("alpha.service", "beta.service"))
        verifier = self.verifier(config=config)
        def active(unit, deadline):
            # Alpha active before Beta; Beta active after Alpha stops.
            return (self.clock[0] == 0 if unit == "alpha.service" else self.clock[0] > 0), "test"
        verifier._active = active
        self.assertEqual(verifier.verify().health, "DEGRADED")

    def test_greeter_without_authenticated_user_is_a_valid_wayland_session(self):
        runtime = self.root / "greeter-runtime"
        runtime.mkdir(mode=0o700)
        runtime.chmod(0o700)
        self.responses[("loginctl", "show-user")] = (str(runtime) + "\n", 0)
        verifier = self._graphical_verifier()
        verifier._check_wayland_socket = lambda runtime_path, display, uid: self.assertEqual(
            (runtime_path, display, uid), (runtime, "wayland-0", os.geteuid())
        )
        session = {
            "Id": "5", "User": str(os.geteuid()), "Name": "greeter", "Seat": "seat0",
            "Remote": "no", "Type": "wayland", "Class": "greeter", "State": "active",
            "Active": "yes", "Leader": "2345",
        }
        result = verifier._probe_session(session, Deadline(5, lambda: 0.0))
        self.assertTrue(result.passed, result.detail)

    def test_x11_probe_uses_discovered_display_and_authority_as_session_user(self):
        self.responses[("loginctl", "show-user")] = (str(self.root) + "\n", 0)
        verifier = self.verifier(cmdline="systemd.unit=graphical.target")
        verifier._process_environments = lambda _session, _uid: [
            {"DISPLAY": ":7", "XAUTHORITY": str(self.root / "session-cookie")}
        ]
        authority = self.root / "session-cookie"
        authority.write_text("cookie", encoding="ascii")
        authority.chmod(0o600)
        verifier._check_x11 = lambda display, path, uid: self.assertEqual(
            (display, path, uid), (":7", authority, os.geteuid())
        )
        session = {
            "Id": "6", "User": str(os.geteuid()), "Name": "bruno", "Seat": "seat0",
            "Remote": "no", "Type": "x11", "Class": "user", "State": "active",
            "Active": "yes", "Leader": "3456",
        }

        result = verifier._probe_session(
            session,
            Deadline(5, lambda: 0.0),
        )

        self.assertTrue(result.passed, result.detail)
        call = next(item for item in self.commands if item[0][0] == "xdpyinfo")
        self.assertEqual(call[2]["DISPLAY"], ":7")
        self.assertEqual(call[2]["XAUTHORITY"], str(authority))
        self.assertEqual(call[3], os.geteuid())


if __name__ == "__main__":
    unittest.main()
