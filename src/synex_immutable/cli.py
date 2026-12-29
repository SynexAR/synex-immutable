"""Command line interface for synex-immutable."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from contextlib import contextmanager

from . import __version__
from .errors import SynexError
from .generations import validate_generation_delete_selector, validate_generation_name
from .locking import global_lock
from .apt import AptManager, validate_apt_request
from .manager import GenerationManager, RetentionResult
from .system import ArchitectureInspector


def _generation_argument(value: str) -> str:
    try:
        return validate_generation_name(value)
    except SynexError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _generation_delete_selector(value: str) -> str:
    try:
        return validate_generation_delete_selector(value)
    except SynexError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _generation_default_selector(value: str) -> str:
    if value == "auto":
        return value
    if len(value) == 4 and value.isdigit():
        return value
    raise argparse.ArgumentTypeError("default selector must be NNNN or auto")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synex-immutable",
        description="Manage Synex Immutable transactional Btrfs generations.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "status",
        help="validate and show the running architecture",
        description=(
            "Validate the running Synex Immutable architecture and show the current "
            "generation, default boot generation and persistent layout."
        ),
    )
    subparsers.add_parser(
        "list",
        help="list all root/state generations",
        description=(
            "List Synex Immutable generations with root/state modes, ACTIVE, SEALED "
            "or PENDING status, and the DEFAULT marker."
        ),
    )
    subparsers.add_parser(
        "create",
        help="create a writable generation from the active one",
        description=("Create a new writable pending generation from the active generation "
                     "and capture its /etc syncpoint."),
    )
    subparsers.add_parser(
        "gen-upgrade",
        help="fully upgrade in a new generation, sealing only if changed",
        description=(
            "Create, fully upgrade and seal a new generation if packages changed. "
            "Discard the pending generation if no package changes were detected."
        ),
    )
    subparsers.add_parser(
        "config-edit",
        help="edit the configuration of the pending generation",
        description=(
            "Edit the configuration of the only pending generation using "
            "VISUAL, EDITOR or /usr/bin/editor. The active configuration is not changed."
        ),
    )
    gen_delete = subparsers.add_parser(
        "gen-delete",
        help="delete sealed generations safely",
        description=(
            "Safely delete eligible sealed generations while protecting active, "
            "default and pending generations."
        ),
    )
    gen_delete.add_argument(
        "selector",
        type=_generation_delete_selector,
        metavar="selector",
        help="generation number (0001), inclusive range (0001-0003), or all",
    )
    gen_default = subparsers.add_parser(
        "gen-default",
        help="select the default boot generation",
        description=(
            "Select the generation used for the next normal boot, or return to "
            "automatic newest-generation selection."
        ),
    )
    gen_default.add_argument(
        "selector",
        type=_generation_default_selector,
        metavar="selector",
        help="generation number (0001) or auto",
    )
    subparsers.add_parser(
        "gen-clean",
        help="apply the configured generation retention policy",
        description=(
            "Apply KEEP_GENERATIONS from /etc/synex-immutable/config and remove "
            "eligible sealed generations oldest-first. Protected generations are preserved."
        ),
    )
    seal = subparsers.add_parser(
        "seal",
        help="seal a prepared generation read-only",
        description="Synchronize /etc, validate, seal and publish a prepared pending generation.",
    )
    seal.add_argument(
        "generation",
        nargs="?",
        type=_generation_argument,
        metavar="generation",
        help=(
            "optional generation name (gen-NNNN); if omitted, seal the only "
            "pending generation"
        ),
    )
    discard = subparsers.add_parser(
        "discard",
        help="discard a pending generation",
        description="Discard a writable pending generation.",
    )
    discard.add_argument(
        "generation",
        nargs="?",
        type=_generation_argument,
        metavar="generation",
        help=(
            "optional generation name (gen-NNNN); if omitted, discard the only "
            "pending generation"
        ),
    )
    apt = subparsers.add_parser(
        "apt",
        help="run a controlled apt-get operation in pending",
        description="Run controlled apt-get operations inside the only pending generation.",
    )
    apt_subparsers = apt.add_subparsers(dest="apt_action", required=True)
    apt_subparsers.add_parser(
        "update",
        help="refresh package indexes",
        description="Refresh APT package indexes inside the pending generation.",
    )
    apt_subparsers.add_parser(
        "upgrade",
        help="upgrade installed packages",
        description=(
            "Upgrade installed packages inside the pending generation without full "
            "dependency changes."
        ),
    )
    apt_subparsers.add_parser(
        "full-upgrade",
        help="perform a full upgrade",
        description="Perform a full APT upgrade inside the pending generation.",
    )
    package_help = {
        "install": "package name(s) or absolute path(s) to local .deb files",
        "remove": "package name(s) to remove",
        "purge": "package name(s) to purge",
    }
    package_description = {
        "install": "Install packages inside the pending generation.",
        "remove": "Remove packages inside the pending generation.",
        "purge": "Purge packages inside the pending generation.",
    }
    for action in ("install", "remove", "purge"):
        operation = apt_subparsers.add_parser(
            action,
            help=f"apt-get {action} in pending",
            description=package_description[action],
        )
        operation.add_argument(
            "packages",
            nargs="+",
            metavar="PACKAGE",
            help=package_help[action],
        )
    return parser


def _require_root():
    if os.geteuid() != 0:
        raise SynexError("synex-immutable must be run as root")


def allows_legacy_active_state(command: str) -> bool:
    return command in {
        "list", "create", "discard", "apt", "seal", "gen-upgrade", "gen-delete", "gen-default", "gen-clean", "config-edit"
    }


def _print_apt_result(result):
    stdout = getattr(result, "stdout", None)
    stderr = getattr(result, "stderr", None)
    if stdout:
        print(stdout, end="")
    if stderr:
        print(stderr, end="", file=sys.stderr)


def _print_retention(result):
    if not hasattr(result, "retention_policy"):
        return
    if result.retention_warning:
        print(
            "WARNING: generation retention could not be completed: "
            f"{result.retention_warning}"
        )
        return
    print(f"Retention policy: KEEP_GENERATIONS={result.retention_policy}")
    if result.retention_deleted:
        for generation in result.retention_deleted:
            print(f"Generation deleted: {generation}")
    else:
        print("No generation cleanup required.")
    print(f"Bootable generations retained: {result.retention_bootable_retained}")
    if not result.retention_target_reached:
        print(
            "Retention target cannot currently be reached because protected "
            "generations must be preserved."
        )


def _print_clean_result(result: RetentionResult):
    print(f"Retention policy: KEEP_GENERATIONS={result.policy}")
    if result.deleted:
        print("Deleting sealed generations:")
        for generation in result.deleted:
            print(f"  {generation}")
        for generation in result.deleted:
            print(f"Generation deleted: {generation}")
    else:
        print("No cleanup required.")
    print(f"Bootable generations retained: {result.bootable_retained}")
    if not result.target_reached:
        print(
            "Retention target cannot currently be reached because protected "
            "generations must be preserved."
        )
    if result.deleted:
        print("GRUB configuration updated successfully.")


def _pending_warning():
    print("WARNING: Avoid modifying users, groups or passwords while")
    print("a pending generation exists. Concurrent changes to account")
    print("databases may prevent the generation from being sealed.")


def _after_seal(manager, info, target, result, *, allow_prompt=True):
    """Run after the global lock and all temporary mounts have been released."""
    _section("Configuration synchronization")
    print("/etc synchronization completed successfully.")
    for name, policy in result.sync_report:
        print(f"/etc/{name}: {policy}")
    print()
    _section("Generation publication")
    print(f"Sealed generation: {target}")
    print("Root readonly: yes")
    print("State writable: yes")
    print("GRUB configuration updated successfully.")
    print()
    _section("Retention")
    _print_retention(result)
    print()
    _section("Boot selection")
    print(f"Current generation: {info.current}")
    print("WARNING: Further changes to /etc will remain in the")
    print("currently active generation and will not be synchronized")
    print("to the newly sealed generation.")
    print()
    try:
        default = manager.default_state(info)
    except Exception as exc:
        print(f"WARNING: could not determine default boot generation: {exc}")
        return
    print(f"Default generation: {default.generation}")
    print()
    if result.retention_warning:
        print("Reboot was not offered because generation cleanup needs attention.")
        return
    if default.generation != target:
        print(f"A normal reboot selects {default.generation}, not {target}.")
        print("Select the new generation as DEFAULT before rebooting to activate it.")
        return
    print("A reboot is required to activate the new generation.")
    print()
    if not allow_prompt or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    try:
        answer = input("Reboot now? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if answer in ("y", "yes"):
        try:
            subprocess.run(["systemctl", "reboot"], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"WARNING: reboot request failed: {exc}", file=sys.stderr)


def _gen_upgrade(manager: GenerationManager, info):
    print("Starting generation upgrade")
    print(f"Active generation: {info.current}")

    try:
        new_generation = manager.create(info)
    except Exception as exc:
        raise SynexError(f"gen-upgrade failed while creating generation: {exc}") from exc

    print(f"Created generation: {new_generation}")
    _pending_warning()

    apt_manager = AptManager(manager.btrfs)
    def package_state():
        try:
            return apt_manager.package_state(info, new_generation)
        except Exception as exc:
            raise SynexError(
                f"gen-upgrade could not verify package state for {new_generation}; "
                f"generation remains pending for inspection: {exc}"
            ) from exc

    before = package_state()
    print("Updating package indexes...")
    try:
        _print_apt_result(apt_manager.run(info, "update", ()))
    except Exception as exc:
        raise SynexError(
            f"gen-upgrade failed while updating package indexes for {new_generation}; "
            "generation remains pending for inspection or manual recovery: "
            f"{exc}"
        ) from exc

    print("Performing full upgrade...")
    try:
        _print_apt_result(apt_manager.run(info, "full-upgrade", ()))
    except Exception as exc:
        raise SynexError(
            f"gen-upgrade failed during full-upgrade for {new_generation}; "
            "generation remains pending for inspection or manual recovery: "
            f"{exc}"
        ) from exc

    if package_state() == before:
        print("No package changes detected.")
        try:
            manager.discard(info, new_generation)
        except Exception as exc:
            raise SynexError(
                f"gen-upgrade failed while discarding {new_generation}: {exc}"
            ) from exc
        print(f"Discarded generation: {new_generation}")
        print("No new generation published.")
        print("No reboot required for this upgrade.")
        return new_generation, None

    print(f"Sealing generation: {new_generation}")
    try:
        seal_result = manager.seal(info, new_generation)
    except Exception as exc:
        raise SynexError(
            f"gen-upgrade failed while sealing {new_generation}: {exc}"
        ) from exc

    print(f"Generation upgrade complete: {new_generation}")
    print(f"Current generation: {info.current}")
    print(f"Next generation prepared: {new_generation}")
    return new_generation, seal_result


def _section(title):
    print("=" * 40)
    print(title)
    print("=" * 40)


def _status():
    inspector = ArchitectureInspector()
    try:
        info = inspector.inspect()
    except SynexError as exc:
        _section("Synex Immutable status")
        print("Architecture validation: FAILED")
        raise exc
    _section("Synex Immutable status")
    print()
    print(f"Current generation: {info.current}")
    print(f"Root device: {info.root_device}")
    print(f"Root generation: {info.root_generation}")
    print(f"Root readonly: {'yes' if info.root_readonly else 'no'}")
    print()
    print(f"State generation: {info.state_generation}")
    print(f"/etc writable: {'yes' if info.etc_writable else 'no'}")
    print()
    print(f"STATE layout: {info.state_version}")
    if info.valid:
        manager = GenerationManager(inspector=inspector)
        default = manager.default_state(info)
        print(f"Default generation: {default.generation}")
        print(f"Default mode: {default.mode}")
        print()
        _section("Health Check")
        print()
        try:
            health = manager.health_diagnostic(info)
            print(f"Health ROOT UUID: {health['root_uuid']}")
            print(f"Health STATE UUID: {health['state_uuid']}")
            result = health["result"]
            if result is None:
                print("Health status: UNKNOWN (no recorded Verification)")
            else:
                freshness = "current boot" if health["result_is_current_boot"] else "previous boot"
                print(f"Health status: {result.get('health', 'UNKNOWN')} ({freshness})")
                print(f"Health boot ID: {result.get('boot_id', 'unknown')}")
                for check in result.get("checks", []):
                    if isinstance(check, dict) and not check.get("passed", False):
                        print(f"Health check failed: {check.get('name', 'unknown')}: {check.get('detail', 'unknown')}")
            print(f"Health confirmation: {'yes' if health['confirmed'] else 'no'}")
            capability = health["capability"]
            print(f"Boot count capability: {'supported' if capability.supported else 'unsupported'} ({capability.reason})")
            episode = health["episode"]
            if episode is not None:
                print(f"Health episode: {episode.phase}, candidate {episode.candidate_generation}, origin {episode.origin_generation}")
                print(f"Health attempts: {health['attempts_remaining'] if health['attempts_remaining'] is not None else 'unknown'} remaining of {episode.attempts}")
                if health["attempts_error"]:
                    print(f"Health attempt counter unavailable: {health['attempts_error']}")
                if episode.phase == "recovery-pending":
                    print("Health recovery: consolidation pending")
        except Exception as exc:
            print("Health status: UNKNOWN")
            print(f"Health diagnostics unavailable: {exc}")
        print()
        _section("Filesystem layout")
        print()
        print("/var: persistent")
        print("/home: persistent")
        print("/root: persistent")
        print("/boot/grub: persistent")
        print("/tmp: tmpfs")
        print()
        print("Architecture validation: OK")
        return 0
    if info.core_valid and info.state_version == "v1":
        default = GenerationManager(inspector=inspector).default_state(info)
        print(f"Default generation: {default.generation}")
        print(f"Default mode: {default.mode}")
        print("Architecture validation: LEGACY V1")
        return 1
    print()
    print("Architecture validation: FAILED")
    for error in info.validation_errors + info.state_validation_errors:
        print(f" - {error}", file=sys.stderr)
    return 1


@contextmanager
def _tracked_global_lock(state):
    with global_lock():
        yield
    state["released"] = True


def _list(manager: GenerationManager, info):
    default = manager.default_state(info)
    records = manager.list_records(info)
    print("GENERATION   ROOT   STATE   STATUS    DEFAULT")
    inconsistent = False
    pending_count = 0
    for record in records:
        root = "RO" if record.root_readonly else "RW" if record.root_exists else "MISSING"
        state = "RO" if record.state_readonly else "RW" if record.state_exists else "MISSING"
        if not record.root_exists or not record.state_exists:
            status = "inconsistent"
        elif record.current:
            status = "active"
        elif record.pending:
            status = "pending"
            pending_count += 1
        elif record.root_readonly:
            status = "sealed"
        else:
            status = "inconsistent"
        default_mark = "yes" if record.name == default.generation else "no"
        print(f"{record.name:<12}{root:<7}{state:<8}{status:<10}{default_mark}")
        if not record.root_exists or not record.state_exists:
            inconsistent = True
    if inconsistent:
        raise SynexError("generation store is inconsistent: root and state must both exist")
    if pending_count > 1:
        raise SynexError("more than one pending generation exists")


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sealed = None
    lock_state = {"released": False}
    try:
        _require_root()
        with _tracked_global_lock(lock_state):
            inspector = ArchitectureInspector()
            if args.command == "status":
                return _status()
            allow_legacy = allows_legacy_active_state(args.command)
            info = inspector.validate(allow_legacy=allow_legacy)
            manager = GenerationManager(inspector=inspector)
            if args.command == "list":
                _list(manager, info)
                return 0
            if args.command == "create":
                next_name = manager.create(info)
                print(f"Created generation: {next_name}")
                print(f"Source generation: {info.current}")
                print("Root: RW")
                print("State: RW")
                print("Status: ready for modification")
                _pending_warning()
                return 0
            if args.command == "gen-upgrade":
                target, result = _gen_upgrade(manager, info)
                if getattr(result, "sync_report", None) is not None:
                    sealed = (manager, info, target, result)
                return 0
            if args.command == "config-edit":
                target, changed = manager.config_edit(info)
                print(f"Pending generation: {target}")
                print("Configuration saved." if changed else "Configuration unchanged.")
                print("Active configuration unchanged.")
                return 0
            if args.command == "gen-delete":
                deleted = manager.delete_sealed(info, args.selector)
                if not deleted:
                    print("No sealed generations eligible for deletion.")
                    return 0
                if len(deleted) == 1:
                    print(f"Deleting sealed generation: {deleted[0]}")
                else:
                    print("Deleting sealed generations:")
                    for generation in deleted:
                        print(f"  {generation}")
                for generation in deleted:
                    print(f"Generation deleted: {generation}")
                print(f"Deleted {len(deleted)} sealed generations.")
                print("GRUB configuration updated successfully.")
                return 0
            if args.command == "gen-default":
                state = manager.set_default(info, args.selector)
                if args.selector == "auto":
                    print("Default mode set to: auto")
                    print(f"Default generation: {state.generation}")
                    print(f"Current generation: {info.current}")
                    print("The newest bootable generation will be selected automatically.")
                else:
                    print(f"Default generation set to: {state.generation}")
                    print("Default mode: pinned")
                    print(f"Current generation: {info.current}")
                    print("Reboot to activate the default generation.")
                return 0
            if args.command == "gen-clean":
                _print_clean_result(manager.clean(info))
                return 0
            if args.command == "discard":
                target = args.generation
                if target is None:
                    target = manager.pending_generation(info)
                manager.discard(info, target)
                print(f"Discarded generation: {target}")
                return 0
            if args.command == "apt":
                operands = getattr(args, "packages", ())
                validate_apt_request(args.apt_action, operands)
                result = AptManager(manager.btrfs).run(info, args.apt_action, operands)
                _print_apt_result(result)
                print(f"APT operation complete in pending: {args.apt_action}")
                return 0
            if args.command == "seal":
                target = args.generation
                if target is None:
                    target = manager.pending_generation(info)
                result = manager.seal(info, target)
                if result and getattr(result, "sync_report", None) is not None:
                    sealed = (manager, info, target, result)
                elif result:
                    print(f"Sealed generation: {target}")
                    print("Root readonly: yes")
                    print("State writable: yes")
                else:
                    print(f"Generation already sealed: {target}")
                    print("Root readonly: yes")
                    print("State writable: yes")
                if sealed is None:
                    _print_retention(result)
                return 0
            parser.error(f"unsupported command: {args.command}")
    except SynexError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if sealed is not None:
            _after_seal(*sealed, allow_prompt=lock_state["released"])
