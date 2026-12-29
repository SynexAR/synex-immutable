"""Bounded, non-invasive runtime Verification for Synex Immutable."""

from __future__ import annotations

import os
import pwd
import re
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .config import SynexConfig
from .errors import ArchitectureError


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
LOCAL_DISPLAY_RE = re.compile(r"^:([0-9]+)(?:\.[0-9]+)?$")
WAYLAND_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
TARGETS = {"graphical.target", "multi-user.target"}
POLL_INTERVAL = 0.25


class ProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str
    infrastructure_error: bool = False


@dataclass(frozen=True)
class VerificationResult:
    health: str
    target: str | None
    boot_id: str
    checks: tuple[CheckResult, ...]
    architecture_valid: bool


class Deadline:
    def __init__(self, seconds: int, monotonic=time.monotonic):
        self.end = monotonic() + seconds
        self.monotonic = monotonic

    def remaining(self) -> float:
        return max(0.0, self.end - self.monotonic())


class RuntimeVerifier:
    """Verify architecture, selected boot target, sessions, and required units."""

    def __init__(
        self,
        *,
        inspector,
        config: SynexConfig,
        command_runner=None,
        cmdline_path: Path = Path("/proc/cmdline"),
        boot_id_path: Path = Path("/proc/sys/kernel/random/boot_id"),
        default_target_path: Path = Path("/etc/systemd/system/default.target"),
        proc_root: Path = Path("/proc"),
        runtime_root: Path = Path("/run/user"),
        monotonic=time.monotonic,
        sleep=time.sleep,
        deadline=None,
    ):
        self.inspector = inspector
        self.config = config
        self.command_runner = command_runner
        self.cmdline_path = Path(cmdline_path)
        self.boot_id_path = Path(boot_id_path)
        self.default_target_path = Path(default_target_path)
        self.proc_root = Path(proc_root)
        self.runtime_root = Path(runtime_root)
        self.monotonic = monotonic
        self.sleep = sleep
        self.deadline = deadline

    def _run(self, argv, deadline: Deadline, *, env=None, uid: int | None = None):
        remaining = deadline.remaining()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        if self.command_runner is not None:
            try:
                return self.command_runner(argv, timeout=remaining, env=env, uid=uid)
            except OSError as exc:
                raise ProbeError(f"verification-infrastructure: cannot execute {argv[0]}: {exc}") from exc
        preexec = None
        if uid is not None:
            if os.geteuid() != 0:
                raise ProbeError("graphical probes require the root-owned health service")
            account = pwd.getpwuid(uid)
            groups = os.getgrouplist(account.pw_name, account.pw_gid)

            def drop_privileges():
                os.setgroups(groups)
                os.setgid(account.pw_gid)
                os.setuid(uid)

            preexec = drop_privileges
        try:
            return subprocess.run(
                list(argv), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False, timeout=min(remaining, 86400), env=env, preexec_fn=preexec,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                raise
            raise ProbeError(f"verification-infrastructure: cannot execute {argv[0]}: {exc}") from exc

    def _boot_id(self) -> str:
        value = self.boot_id_path.read_text(encoding="ascii").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value):
            raise ProbeError("kernel boot ID is malformed")
        return value

    def expected_target(self, deadline: Deadline | None = None) -> str:
        tokens = self.cmdline_path.read_text(encoding="utf-8", errors="strict").split()
        overrides = [token.split("=", 1)[1] for token in tokens if token.startswith("systemd.unit=")]
        if len(overrides) > 1:
            raise ProbeError("multiple systemd.unit overrides are present")
        if overrides:
            target = overrides[0]
            if target not in TARGETS:
                raise ProbeError(f"unsupported explicit boot target: {target}")
            return target
        try:
            resolved = self.default_target_path.resolve(strict=True)
        except OSError:
            result = self._run(["systemctl", "get-default"], deadline or Deadline(self.config.health_check_timeout, self.monotonic))
            if result.returncode != 0:
                raise ProbeError("cannot resolve systemd default target")
            name = result.stdout.strip()
        else:
            name = resolved.name
        if name not in TARGETS:
            raise ProbeError(f"unsupported systemd default target: {name}")
        return name

    def _active(self, unit: str, deadline: Deadline) -> tuple[bool, str]:
        try:
            result = self._run(
                ["systemctl", "show", unit, "--property=LoadState", "--property=ActiveState"],
                deadline,
            )
        except subprocess.TimeoutExpired:
            return False, "verification-infrastructure: systemctl query timed out"
        except ProbeError as exc:
            return False, str(exc)
        if result.returncode != 0:
            return False, "verification-infrastructure: " + (result.stderr or "systemctl query failed").strip()
        properties = {}
        for line in (result.stdout or "").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                properties[key] = value
        if not properties.get("LoadState") or not properties.get("ActiveState"):
            return False, "verification-infrastructure: incomplete systemctl response"
        if properties["LoadState"] in {"not-found", "error"}:
            return False, f"unit does not exist (LoadState={properties['LoadState']})"
        return properties["ActiveState"] == "active", properties["ActiveState"]

    @staticmethod
    def _parse_properties(text: str) -> dict[str, str]:
        values = {}
        for line in text.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value
        return values

    def _sessions(self, deadline: Deadline):
        result = self._run(["loginctl", "list-sessions", "--no-legend", "--no-pager"], deadline)
        if result.returncode != 0:
            raise ProbeError("verification-infrastructure: loginctl could not list local sessions")
        session_ids = []
        for line in (result.stdout or "").splitlines():
            columns = line.split()
            if not columns:
                continue
            if SESSION_ID_RE.fullmatch(columns[0]) is None:
                raise ProbeError("loginctl returned a malformed session identifier")
            session_ids.append(columns[0])
        return session_ids

    def _session_properties(self, session_id: str, deadline: Deadline) -> dict[str, str]:
        props = (
            "Id", "User", "Name", "Seat", "Remote", "Type", "Class", "State", "Active",
            "Leader", "Display", "Scope",
        )
        argv = ["loginctl", "show-session", session_id]
        argv.extend(f"--property={name}" for name in props)
        result = self._run(argv, deadline)
        if result.returncode != 0:
            raise ProbeError(f"verification-infrastructure: loginctl could not inspect session {session_id}")
        values = self._parse_properties(result.stdout or "")
        if values.get("Id") != session_id:
            raise ProbeError(f"loginctl returned an ambiguous session {session_id}")
        return values

    def _process_environments(self, session: dict[str, str], uid: int):
        scope = session.get("Scope")
        leader = session.get("Leader")
        if not scope or SESSION_ID_RE.fullmatch(scope) is None or not leader or not leader.isdigit():
            raise ProbeError("session has no verifiable systemd scope or leader")
        environments = []
        try:
            pids = [name for name in os.listdir(self.proc_root) if name.isdigit()]
        except OSError as exc:
            raise ProbeError(f"cannot inspect session processes: {exc}") from exc
        for pid in pids:
            if getattr(self, "_scan_deadline", None) is not None and self._scan_deadline.remaining() <= 0:
                raise ProbeError("verification-infrastructure: session process discovery exceeded deadline")
            base = self.proc_root / pid
            try:
                status = (base / "status").read_text(encoding="ascii")
                uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
                effective_uid = int(uid_line.split()[2])
                if effective_uid != uid:
                    continue
                cgroups = (base / "cgroup").read_text(encoding="ascii")
                if not any(scope in line.partition(":")[2].split("/") for line in cgroups.splitlines()):
                    continue
                raw = (base / "environ").read_bytes()
            except (OSError, StopIteration, ValueError, PermissionError):
                continue
            env = {}
            for item in raw.split(b"\0"):
                if b"=" not in item:
                    continue
                key, value = item.split(b"=", 1)
                try:
                    env[key.decode("ascii")] = value.decode("utf-8", "strict")
                except UnicodeError:
                    continue
            if env:
                environments.append(env)
        if not environments and session.get("Type") != "wayland":
            raise ProbeError("verification-infrastructure: no process environment could be associated with the logind session")
        # A Wayland user-manager session can have no readable user process
        # left in the login scope. Independent manager/listener validation
        # below is required before this can be accepted.
        return environments

    @staticmethod
    def _safe_runtime_dir(path: Path, uid: int):
        try:
            info = path.lstat()
        except OSError as exc:
            raise ProbeError(f"session runtime directory is unavailable: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
            raise ProbeError("session runtime directory has an invalid owner or type")
        if info.st_mode & 0o022:
            raise ProbeError("session runtime directory is writable by other users")

    @staticmethod
    def _check_wayland_socket(runtime: Path, display: str, uid: int):
        if WAYLAND_NAME_RE.fullmatch(display) is None or display in {".", ".."}:
            raise ProbeError("session has an invalid WAYLAND_DISPLAY")
        socket_path = runtime / display
        if socket_path.parent != runtime:
            raise ProbeError("Wayland socket escapes the session runtime directory")
        try:
            info = socket_path.lstat()
        except OSError as exc:
            raise ProbeError(f"Wayland session socket is unavailable: {exc}") from exc
        if not stat.S_ISSOCK(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
            raise ProbeError("Wayland session socket has an invalid owner or type")
        return socket_path

    def _wayland_manager_session(self, session, uid: int, deadline: Deadline):
        # The user manager is shared by all sessions of a UID. It can only
        # attest a session when there is one graphical logind session for
        # that UID, including inactive/remote graphical sessions in the count.
        graphical = []
        for sid in self._sessions(deadline):
            properties = self._session_properties(sid, deadline)
            if properties.get("User") == str(uid) and properties.get("Type") in {"x11", "wayland"}:
                graphical.append(properties)
        if len(graphical) != 1:
            raise ProbeError("verification-infrastructure: user manager has no unique graphical logind session")
        current = graphical[0]
        if not self._is_local_graphical_session(current) or any(
            current.get(key) != session.get(key)
            for key in ("Id", "User", "Seat", "Type", "Class", "Scope", "Leader")
        ):
            raise ProbeError("verification-infrastructure: user manager graphical session changed")

    def _wayland_manager_listener(self, socket_path: Path, uid: int, deadline: Deadline):
        # Correlate the exact pathname with a kernel listening UNIX stream
        # socket and a descriptor held in this UID's graphical session.slice.
        # A filesystem socket alone or a user-manager environment alone is
        # not sufficient evidence. No recursive walk of /run/user is needed.
        inodes = set()
        try:
            lines = (self.proc_root / "net" / "unix").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
            for line in lines:
                fields = line.split(maxsplit=7)
                if len(fields) != 8 or fields[7] != str(socket_path):
                    continue
                if int(fields[3], 16) & 0x10000 and fields[4] == "0001" and fields[5] == "01":
                    if fields[6].isdigit():
                        inodes.add(fields[6])
            pids = os.listdir(self.proc_root)
        except (OSError, ValueError) as exc:
            raise ProbeError("verification-infrastructure: cannot inspect Wayland listening sockets") from exc
        if len(inodes) != 1:
            raise ProbeError("verification-infrastructure: Wayland socket has no unique listening inode")
        descriptor = f"socket:[{next(iter(inodes))}]"
        prefix = ["user.slice", f"user-{uid}.slice", f"user@{uid}.service", "session.slice"]
        for pid in pids:
            if deadline.remaining() <= 0:
                raise ProbeError("verification-infrastructure: Wayland listener discovery exceeded deadline")
            if not pid.isdigit():
                continue
            base = self.proc_root / pid
            try:
                status = (base / "status").read_text(encoding="ascii")
                uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
                if int(uid_line.split()[2]) != uid:
                    continue
                cgroups = (base / "cgroup").read_text(encoding="ascii")
                if not any(
                    line.split(":", 2)[-1].strip("/").split("/")[:4] == prefix
                    for line in cgroups.splitlines()
                ):
                    continue
                for fd in (base / "fd").iterdir():
                    if deadline.remaining() <= 0:
                        raise ProbeError("verification-infrastructure: Wayland listener discovery exceeded deadline")
                    try:
                        if os.readlink(fd) == descriptor:
                            return
                    except OSError:
                        continue  # Process or descriptor disappeared during discovery.
            except (OSError, StopIteration, ValueError, IndexError):
                continue
        raise ProbeError("verification-infrastructure: Wayland listener is not bound to the user's graphical session.slice")

    def _wayland_manager_display(self, session, uid: int, runtime: Path, account, deadline: Deadline):
        # Plasma and other systemd-managed desktops may launch their
        # compositor/clients outside logind's session-N.scope. This fallback
        # is only for a missing scoped display, never an ambiguous one.
        self._wayland_manager_session(session, uid, deadline)
        if not runtime.is_absolute():
            raise ProbeError("verification-infrastructure: invalid user manager runtime path")
        clean = {
            "PATH": "/usr/bin:/bin", "HOME": account.pw_dir,
            "USER": account.pw_name, "LOGNAME": account.pw_name,
            "XDG_RUNTIME_DIR": str(runtime),
        }
        result = self._run(
            ["systemctl", "--user", "show-environment"], deadline, env=clean, uid=uid,
        )
        if result.returncode != 0:
            raise ProbeError("verification-infrastructure: cannot query graphical user manager environment")
        keys = {"XDG_SESSION_ID", "XDG_SESSION_TYPE", "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY"}
        values = {}
        for line in (result.stdout or "").splitlines():
            key, separator, value = line.partition("=")
            if not separator or key not in keys:
                continue
            if key in values:
                raise ProbeError("verification-infrastructure: ambiguous graphical user manager environment")
            values[key] = value
        display = values.get("WAYLAND_DISPLAY")
        # The per-user manager need not import a per-session ID. A supplied
        # ID must still match; without one, require the same independent
        # logind session and listener validation before probing the socket.
        if (
            not display
            or ("XDG_SESSION_ID" in values and values["XDG_SESSION_ID"] != session.get("Id"))
            or values.get("XDG_SESSION_TYPE") != "wayland"
            or values.get("XDG_RUNTIME_DIR") != str(runtime)
        ):
            raise ProbeError("verification-infrastructure: user manager environment does not match the Wayland session")
        try:
            socket_path = self._check_wayland_socket(runtime, display, uid)
        except ProbeError as exc:
            raise ProbeError(f"verification-infrastructure: {exc}") from exc
        self._wayland_manager_listener(socket_path, uid, deadline)
        self._wayland_manager_session(session, uid, deadline)
        return display

    @staticmethod
    def _check_x11(display: str, authority: Path, uid: int):
        match = LOCAL_DISPLAY_RE.fullmatch(display)
        if match is None:
            raise ProbeError("session DISPLAY is not a local X11 display")
        socket_path = Path("/tmp/.X11-unix") / f"X{match.group(1)}"
        try:
            socket_info = socket_path.lstat()
            auth_info = authority.lstat()
        except OSError as exc:
            raise ProbeError(f"X11 socket or authorization is unavailable: {exc}") from exc
        if not stat.S_ISSOCK(socket_info.st_mode) or stat.S_ISLNK(socket_info.st_mode):
            raise ProbeError("X11 display socket has an invalid type")
        if not stat.S_ISREG(auth_info.st_mode) or stat.S_ISLNK(auth_info.st_mode):
            raise ProbeError("X11 authorization file has an invalid type")
        if auth_info.st_uid != uid or auth_info.st_mode & 0o022:
            raise ProbeError("X11 authorization file has an invalid owner or permissions")

    def _probe_session(self, session: dict[str, str], deadline: Deadline) -> CheckResult:
        try:
            uid = int(session.get("User", ""))
            if session.get("Remote") != "no" or not session.get("Seat"):
                raise ProbeError("session is not local to a seat")
            if session.get("Active") != "yes" or session.get("State") not in {"active", "online"}:
                raise ProbeError("session is not the active local session")
            if session.get("Class") not in {"user", "greeter"}:
                raise ProbeError("session class is not user or greeter")
            protocol = session.get("Type")
            if protocol not in {"x11", "wayland"}:
                raise ProbeError(f"unsupported session protocol: {protocol or 'unknown'}")
            account = pwd.getpwuid(uid)
            runtime_result = self._run(
                ["loginctl", "show-user", str(uid), "--property=RuntimePath", "--value"],
                deadline,
            )
            if runtime_result.returncode != 0:
                raise ProbeError("verification-infrastructure: cannot query logind user RuntimePath")
            runtime_value = runtime_result.stdout.strip()
            if not runtime_value:
                raise ProbeError("logind did not provide a session runtime path")
            runtime = Path(runtime_value)
            self._safe_runtime_dir(runtime, uid)
            self._scan_deadline = deadline
            environments = self._process_environments(session, uid)
            if protocol == "wayland":
                displays = {env.get("WAYLAND_DISPLAY") for env in environments if env.get("WAYLAND_DISPLAY")}
                if not displays:
                    display = self._wayland_manager_display(session, uid, runtime, account, deadline)
                    environments = [{"WAYLAND_DISPLAY": display}]
                elif len(displays) != 1:
                    raise ProbeError("verification-infrastructure: no unambiguous Wayland display associated with session")
            failures = []
            probes = set()
            for env in environments:
                clean = {
                    "PATH": "/usr/bin:/bin",
                    "HOME": account.pw_dir,
                    "USER": account.pw_name,
                    "LOGNAME": account.pw_name,
                }
                if protocol == "wayland":
                    display = env.get("WAYLAND_DISPLAY")
                    if not display:
                        continue
                    self._check_wayland_socket(runtime, display, uid)
                    clean.update({"XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": display})
                    key = (protocol, display)
                    if key in probes:
                        continue
                    probes.add(key)
                    probe = "wayland-info"
                else:
                    display = env.get("DISPLAY")
                    if not display:
                        continue
                    auth_value = env.get("XAUTHORITY")
                    if auth_value is None and session.get("Class") == "user":
                        auth_value = str(Path(account.pw_dir) / ".Xauthority")
                    if not auth_value:
                        continue
                    authority = Path(auth_value)
                    self._check_x11(display, authority, uid)
                    clean.update({"DISPLAY": display, "XAUTHORITY": str(authority)})
                    key = (protocol, display, str(authority))
                    if key in probes:
                        continue
                    probes.add(key)
                    probe = "xdpyinfo"
                if deadline.remaining() < POLL_INTERVAL:
                    raise ProbeError("verification-infrastructure: insufficient time to start graphical protocol probe")
                try:
                    result = self._run([probe], deadline, env=clean, uid=uid)
                except subprocess.TimeoutExpired:
                    # The session and endpoint were validated; a real lack
                    # of protocol response is a functional failure.
                    return CheckResult("desktop-session", False, f"{protocol} protocol probe timed out")
                if result.returncode == 0:
                    return CheckResult("desktop-session", True, f"{protocol} response verified for session {session.get('Id')}")
                failures.append((result.stderr or "protocol probe failed").strip())
            detail = failures[-1] if failures else "no unambiguous protocol socket and authorization were found"
            raise ProbeError(detail)
        except subprocess.TimeoutExpired:
            return CheckResult("desktop-session", False,
                               "verification-infrastructure: graphical session query timed out", True)
        except (OSError, ValueError, KeyError, ProbeError) as exc:
            return CheckResult("desktop-session", False, str(exc), str(exc).startswith("verification-infrastructure:"))

    @staticmethod
    def _is_local_graphical_session(properties: dict[str, str]) -> bool:
        # Do not probe inactive, remote or non-graphical sessions. The
        # protocol probe itself still enforces the same identity checks.
        return (
            properties.get("Type") in {"x11", "wayland"}
            and properties.get("Class") in {"user", "greeter"}
            and properties.get("Remote") == "no"
            and bool(properties.get("Seat"))
            and properties.get("Active") == "yes"
            and properties.get("State") in {"active", "online"}
        )

    def _graphical_observe(self, deadline: Deadline) -> tuple[bool, str]:
        target_active, target_detail = self._active("graphical.target", deadline)
        if target_detail.startswith("verification-infrastructure:"):
            return False, target_detail
        dm_active, dm_detail = self._active("display-manager.service", deadline)
        if dm_detail.startswith("verification-infrastructure:"):
            return False, dm_detail
        if not (target_active and dm_active):
            return False, f"graphical.target={target_detail}, display-manager.service={dm_detail}"

        try:
            session_ids = self._sessions(deadline)
            relevant = []
            session_errors = []
            for session_id in session_ids:
                try:
                    properties = self._session_properties(session_id, deadline)
                except subprocess.TimeoutExpired:
                    return False, "verification-infrastructure: loginctl session query timed out"
                except ProbeError as exc:
                    session_errors.append(str(exc))
                    continue
                if self._is_local_graphical_session(properties):
                    relevant.append(properties)

            outcomes = []
            for session in relevant:
                if deadline.remaining() <= 0:
                    return False, "verification-infrastructure: not all eligible sessions were observed"
                outcome = self._probe_session(session, deadline)
                if outcome.passed:
                    return True, outcome.detail
                outcomes.append(outcome)
            errors = [outcome.detail for outcome in outcomes if outcome.infrastructure_error]
            if errors or session_errors:
                detail = (errors or session_errors)[-1]
                if not detail.startswith("verification-infrastructure:"):
                    detail = "verification-infrastructure: " + detail
                return False, detail
            if outcomes:
                return False, outcomes[-1].detail
            return False, "no active local graphical user or greeter session is available"
        except subprocess.TimeoutExpired:
            return False, "verification-infrastructure: loginctl query timed out"
        except ProbeError as exc:
            detail = str(exc)
            if not detail.startswith("verification-infrastructure:"):
                detail = "verification-infrastructure: " + detail
            return False, detail

    @staticmethod
    def _observation(name: str, passed: bool, detail: str) -> CheckResult:
        return CheckResult(name, passed, detail, detail.startswith("verification-infrastructure:"))

    @staticmethod
    def _unobserved(name: str) -> CheckResult:
        return CheckResult(name, False, "verification-infrastructure: not observed before deadline", True)

    def _services_observe(self, deadline: Deadline) -> list[CheckResult]:
        # Never combine successful service checks from different rounds.
        results = []
        for unit in self.config.required_services:
            name = f"required-service:{unit}"
            if deadline.remaining() <= 0:
                results.append(self._unobserved(name))
            else:
                active, detail = self._active(unit, deadline)
                results.append(self._observation(name, active, detail))
        return results

    def _wait_for_next_round(self, deadline: Deadline, elapsed: float) -> bool:
        # Do not start a new observation at the trailing edge of the deadline:
        # allow at least one poll interval, or the measured duration of the
        # previous round if it was longer. A genuine query timeout still
        # remains an infrastructure error.
        window = max(POLL_INTERVAL, elapsed)
        if deadline.remaining() < POLL_INTERVAL + window:
            return False
        self.sleep(POLL_INTERVAL)
        return deadline.remaining() >= window

    def verify(self) -> VerificationResult:
        deadline = self.deadline or Deadline(self.config.health_check_timeout, self.monotonic)
        boot_id = self._boot_id()
        checks: list[CheckResult] = []
        try:
            info = self.inspector.inspect()
            arch_ok = bool(info.valid)
            checks.append(CheckResult("architecture", arch_ok, "valid" if arch_ok else "; ".join(info.validation_errors + info.state_validation_errors)))
        except Exception as exc:
            checks.append(CheckResult("architecture", False, str(exc)))
            return VerificationResult("UNKNOWN", None, boot_id, tuple(checks), False)
        if not arch_ok:
            return VerificationResult("UNKNOWN", None, boot_id, tuple(checks), False)

        target_check = None
        if self.config.synex_health_checks == "DISABLED":
            target = None
            target_check = CheckResult("synex-health-checks", True, "level 2 disabled by configuration")
        else:
            try:
                target = self.expected_target(deadline)
            except Exception as exc:
                target_check = CheckResult("boot-target", False, str(exc), True)
                target = None
            else:
                name = "graphical-session" if target == "graphical.target" else "boot-target"
                target_check = self._unobserved(name)

        service_checks = [
            self._unobserved(f"required-service:{unit}")
            for unit in self.config.required_services
        ]
        # A single deadline for both levels. Check required services even
        # while waiting for the desktop, rather than starving level 3.
        while deadline.remaining() >= POLL_INTERVAL:
            started = self.monotonic()
            if service_checks:
                service_checks = self._services_observe(deadline)
            if target is not None and not target_check.passed and deadline.remaining() > 0:
                if target == "graphical.target":
                    active, detail = self._graphical_observe(deadline)
                else:
                    active, detail = self._active(target, deadline)
                target_check = self._observation(target_check.name, active, detail)
                if active and service_checks and all(check.passed for check in service_checks):
                    # A slow graphical probe may have crossed a service state
                    # change. Recheck the entire set before declaring HEALTHY.
                    service_checks = self._services_observe(deadline)
            if (target is None or target_check.passed) and all(check.passed for check in service_checks):
                break
            if not self._wait_for_next_round(deadline, self.monotonic() - started):
                break

        checks.append(target_check)
        checks.extend(service_checks)
        passed = all(check.passed for check in checks)
        if any(check.infrastructure_error for check in checks):
            health = "UNKNOWN"
        else:
            health = "HEALTHY" if passed else "DEGRADED"
        return VerificationResult(health, target, boot_id, tuple(checks), True)
