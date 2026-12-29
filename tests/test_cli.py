import contextlib
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable import cli
from synex_immutable.errors import SynexError
from synex_immutable.manager import SealResult


class FakeAptManager:
    def __init__(self, btrfs, events, failures=None, states=("before", "after")):
        self.events = events
        self.failures = failures or {}
        self.states = iter(states)

    def package_state(self, info, generation):
        self.events.append(("package_state", generation))
        value = next(self.states)
        if isinstance(value, Exception):
            raise value
        return value

    def run(self, info, action, operands):
        self.events.append(("apt", action, tuple(operands)))
        if action in self.failures:
            raise self.failures[action]
        return SimpleNamespace(stdout=None, stderr=None)


class FakeGenerationManager:
    def __init__(self, events, create_error=None, seal_error=None, discard_error=None):
        self.events = events
        self.create_error = create_error
        self.seal_error = seal_error
        self.discard_error = discard_error
        self.btrfs = object()

    def create(self, info):
        self.events.append("create")
        if self.create_error:
            raise self.create_error
        return "gen-0002"

    def discard(self, info, generation):
        self.events.append(("discard", generation))
        if self.discard_error:
            raise self.discard_error

    def seal(self, info, generation):
        self.events.append(("seal", generation))
        if self.seal_error:
            raise self.seal_error
        return True


class CliGenerationUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.info = SimpleNamespace(current="gen-0001")

    def run_workflow(self, manager, failures=None, states=("before", "after")):
        events = manager.events

        def apt_factory(btrfs):
            return FakeAptManager(btrfs, events, failures, states)

        with patch.object(cli, "AptManager", apt_factory):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                cli._gen_upgrade(manager, self.info)
        return output.getvalue()

    def test_gen_upgrade_success_uses_create_update_full_upgrade_and_seal(self):
        events = []
        manager = FakeGenerationManager(events)

        output = self.run_workflow(manager)

        self.assertEqual(
            events,
            [
                "create",
                ("package_state", "gen-0002"),
                ("apt", "update", ()),
                ("apt", "full-upgrade", ()),
                ("package_state", "gen-0002"),
                ("seal", "gen-0002"),
            ],
        )
        self.assertNotIn(("apt", "upgrade", ()), events)
        self.assertNotIn("discard", events)
        self.assertIn("Current generation: gen-0001", output)
        self.assertIn("Next generation prepared: gen-0002", output)
        self.assertIn("Next generation prepared: gen-0002", output)

    def test_gen_upgrade_create_failure_does_not_run_apt(self):
        events = []
        manager = FakeGenerationManager(events, create_error=RuntimeError("create failed"))

        with self.assertRaises(SynexError) as raised:
            self.run_workflow(manager)

        self.assertIn("create failed", str(raised.exception))
        self.assertEqual(events, ["create"])

    def test_gen_upgrade_pending_create_failure_does_not_run_apt_or_discard(self):
        events = []
        manager = FakeGenerationManager(
            events,
            create_error=SynexError("a pending generation already exists"),
        )

        with self.assertRaises(SynexError) as raised:
            self.run_workflow(manager)

        self.assertIn("a pending generation already exists", str(raised.exception))
        self.assertEqual(events, ["create"])

    def test_gen_upgrade_update_failure_preserves_pending_and_stops(self):
        events = []
        manager = FakeGenerationManager(events)

        with self.assertRaises(SynexError) as raised:
            self.run_workflow(manager, {"update": RuntimeError("index update failed")})

        self.assertIn("gen-0002", str(raised.exception))
        self.assertIn("index update failed", str(raised.exception))
        self.assertIn("remains pending", str(raised.exception))
        self.assertEqual(events, ["create", ("package_state", "gen-0002"), ("apt", "update", ())])

    def test_gen_upgrade_full_upgrade_failure_preserves_pending_and_stops(self):
        events = []
        manager = FakeGenerationManager(events)

        with self.assertRaises(SynexError) as raised:
            self.run_workflow(manager, {"full-upgrade": RuntimeError("full upgrade failed")})

        self.assertIn("gen-0002", str(raised.exception))
        self.assertIn("full upgrade failed", str(raised.exception))
        self.assertIn("remains pending", str(raised.exception))
        self.assertEqual(
            events,
            ["create", ("package_state", "gen-0002"), ("apt", "update", ()), ("apt", "full-upgrade", ())],
        )

    def test_gen_upgrade_seal_failure_preserves_seal_error(self):
        events = []
        manager = FakeGenerationManager(events, seal_error=SynexError("seal failed"))

        with self.assertRaises(SynexError) as raised:
            self.run_workflow(manager)

        self.assertIn("gen-0002", str(raised.exception))
        self.assertIn("seal failed", str(raised.exception))
        self.assertEqual(
            events,
            [
                "create",
                ("package_state", "gen-0002"),
                ("apt", "update", ()),
                ("apt", "full-upgrade", ()),
                ("package_state", "gen-0002"),
                ("seal", "gen-0002"),
            ],
        )

    def test_gen_upgrade_without_package_changes_discards_only_new_pending(self):
        events = []
        output = self.run_workflow(FakeGenerationManager(events), states=("same", "same"))
        self.assertEqual(events, [
            "create", ("package_state", "gen-0002"),
            ("apt", "update", ()), ("apt", "full-upgrade", ()),
            ("package_state", "gen-0002"), ("discard", "gen-0002"),
        ])
        self.assertIn("No package changes detected.", output)
        self.assertIn("Discarded generation: gen-0002", output)
        self.assertNotIn("Next generation prepared", output)

    def test_gen_upgrade_state_inspection_failure_preserves_pending(self):
        for states in ((RuntimeError("unreadable"),), ("before", RuntimeError("unreadable"))):
            events = []
            with self.subTest(states=states), self.assertRaisesRegex(SynexError, "remains pending"):
                self.run_workflow(FakeGenerationManager(events), states=states)
            self.assertNotIn(("discard", "gen-0002"), events)
            self.assertNotIn(("seal", "gen-0002"), events)

    def test_gen_upgrade_discard_failure_reports_error_without_sealing(self):
        events = []
        with self.assertRaisesRegex(SynexError, "failed while discarding"):
            self.run_workflow(
                FakeGenerationManager(events, discard_error=RuntimeError("delete failed")),
                states=("same", "same"),
            )
        self.assertNotIn(("seal", "gen-0002"), events)

    def test_parser_config_edit_accepts_no_generation_argument(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["config-edit"]).command, "config-edit")
        with self.assertRaises(SystemExit):
            parser.parse_args(["config-edit", "gen-0002"])

    def test_parser_exposes_gen_upgrade_without_arguments(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["gen-upgrade"]).command, "gen-upgrade")
        self.assertIn("gen-upgrade", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["gen-upgrade", "foo"])

    def test_parser_accepts_only_gen_default_number_or_auto(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["gen-default", "0005"]).selector, "0005")
        self.assertEqual(parser.parse_args(["gen-default", "auto"]).selector, "auto")
        self.assertIn("gen-default", parser.format_help())
        for argv in (
            ["gen-default", "gen-0005"],
            ["gen-default", "0001-0005"],
            ["gen-default", "foo"],
            ["gen-default"],
            ["gen-default", "0001", "0002"],
        ):
            with self.assertRaises(SystemExit):
                parser.parse_args(argv)

    def test_parser_accepts_optional_explicit_seal_and_discard_generation(self):
        parser = cli.build_parser()
        self.assertIsNone(parser.parse_args(["seal"]).generation)
        self.assertEqual(parser.parse_args(["seal", "gen-0002"]).generation, "gen-0002")
        self.assertIsNone(parser.parse_args(["discard"]).generation)
        self.assertEqual(parser.parse_args(["discard", "gen-0002"]).generation, "gen-0002")
        for argv in (
            ["seal", "0002"],
            ["seal", "gen-0002", "gen-0003"],
            ["discard", "0002"],
            ["discard", "gen-0002", "gen-0003"],
        ):
            with self.assertRaises(SystemExit):
                parser.parse_args(argv)

    def test_parser_exposes_gen_clean_without_arguments(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["gen-clean"]).command, "gen-clean")
        self.assertIn("gen-clean", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["gen-clean", "now"])

    def test_parser_accepts_gen_delete_selectors(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["gen-delete", "0001"]).selector, "0001")
        self.assertEqual(parser.parse_args(["gen-delete", "0001-0003"]).selector, "0001-0003")
        self.assertEqual(parser.parse_args(["gen-delete", "all"]).selector, "all")
        for argv in (
            ["gen-delete", "0005-0002"],
            ["gen-delete", "0001,0003"],
            ["gen-delete", "foo"],
            ["gen-delete", "0001", "0003"],
        ):
            with self.assertRaises(SystemExit):
                parser.parse_args(argv)

    def test_gen_upgrade_is_root_only(self):
        with patch.object(cli.os, "geteuid", return_value=1000):
            with self.assertRaises(SynexError) as raised:
                cli._require_root()
        self.assertEqual(str(raised.exception), "synex-immutable must be run as root")


class CliImplicitSealDiscardTests(unittest.TestCase):
    def setUp(self):
        self.info = SimpleNamespace(current="gen-0001")

    def _run(self, argv, events, *, pending="gen-0002", seal_result=True):
        class Inspector:
            def validate(self_inner, allow_legacy=False):
                return self.info

        class Manager:
            btrfs = object()

            def pending_generation(self_inner, info):
                events.append("pending_generation")
                return pending

            def seal(self_inner, info, target):
                events.append(("seal", target))
                return seal_result

            def discard(self_inner, info, target):
                events.append(("discard", target))

        output = io.StringIO()
        with patch.object(cli.os, "geteuid", return_value=0), \
             patch.object(cli, "ArchitectureInspector", return_value=Inspector()), \
             patch.object(cli, "GenerationManager", return_value=Manager()), \
             patch.object(cli, "global_lock", return_value=contextlib.nullcontext()), \
             contextlib.redirect_stdout(output):
            result = cli.main(argv)
        return result, output.getvalue()

    def test_implicit_seal_resolves_pending_and_prints_target(self):
        events = []

        result, output = self._run(["seal"], events)

        self.assertEqual(result, 0)
        self.assertEqual(events, ["pending_generation", ("seal", "gen-0002")])
        self.assertIn("Sealed generation: gen-0002", output)

    def test_explicit_seal_does_not_resolve_pending(self):
        events = []

        result, output = self._run(["seal", "gen-0002"], events)

        self.assertEqual(result, 0)
        self.assertEqual(events, [("seal", "gen-0002")])
        self.assertIn("Sealed generation: gen-0002", output)

    def test_implicit_discard_resolves_pending_and_prints_target(self):
        events = []

        result, output = self._run(["discard"], events)

        self.assertEqual(result, 0)
        self.assertEqual(events, ["pending_generation", ("discard", "gen-0002")])
        self.assertIn("Discarded generation: gen-0002", output)

    def test_explicit_discard_does_not_resolve_pending(self):
        events = []

        result, output = self._run(["discard", "gen-0002"], events)

        self.assertEqual(result, 0)
        self.assertEqual(events, [("discard", "gen-0002")])
        self.assertIn("Discarded generation: gen-0002", output)


class CliPolishTests(unittest.TestCase):
    def test_config_edit_dispatches_under_root_lock(self):
        manager = SimpleNamespace(config_edit=lambda info: ("gen-0002", True))
        inspector = SimpleNamespace(validate=lambda **kwargs: SimpleNamespace(current="gen-0001"))
        output = io.StringIO()
        with patch.object(cli.os, "geteuid", return_value=0), \
             patch.object(cli, "ArchitectureInspector", return_value=inspector), \
             patch.object(cli, "GenerationManager", return_value=manager), \
             patch.object(cli, "global_lock", return_value=contextlib.nullcontext()), \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["config-edit"]), 0)
        self.assertIn("Pending generation: gen-0002", output.getvalue())
        self.assertIn("Configuration saved.", output.getvalue())

    def test_status_sections_preserve_diagnostic_labels(self):
        inspector = SimpleNamespace(inspect=lambda: SimpleNamespace(
            current="gen-0001", root_device="/dev/fake",
            root_generation="@immutable-generations/gen-0001", root_readonly=True,
            state_generation="@immutable-state/gen-0001", etc_writable=True,
            state_version="v2", valid=True,
        ))
        manager = SimpleNamespace(
            default_state=lambda _info: SimpleNamespace(generation="gen-0001", mode="auto"),
            health_diagnostic=lambda _info: {
                "root_uuid": "root-uuid", "state_uuid": "state-uuid", "result": None,
                "confirmed": True, "capability": SimpleNamespace(supported=True, reason="test"),
                "episode": None,
            },
        )
        output = io.StringIO()
        with patch.object(cli, "ArchitectureInspector", return_value=inspector), \
             patch.object(cli, "GenerationManager", return_value=manager), \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli._status(), 0)
        lines = output.getvalue().splitlines()
        for line in ("Synex Immutable status", "Health Check", "Filesystem layout"):
            index = lines.index(line)
            self.assertEqual(lines[index-1], "=" * 40)
            self.assertEqual(lines[index+1], "=" * 40)
        for label in ("Current generation: gen-0001", "Health confirmation: yes",
                      "/var: persistent", "Architecture validation: OK"):
            self.assertIn(label, lines)

    def test_noop_upgrade_never_invokes_post_seal_or_reboot(self):
        manager = FakeGenerationManager([])
        inspector = SimpleNamespace(validate=lambda **kwargs: SimpleNamespace(current="gen-0001"))
        with patch.object(cli.os, "geteuid", return_value=0), \
             patch.object(cli, "ArchitectureInspector", return_value=inspector), \
             patch.object(cli, "GenerationManager", return_value=manager), \
             patch.object(cli, "global_lock", return_value=contextlib.nullcontext()), \
             patch.object(cli, "AptManager", return_value=FakeAptManager(
                 manager.btrfs, manager.events, states=("same", "same")
             )), patch.object(cli, "_after_seal") as after_seal, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["gen-upgrade"]), 0)
        after_seal.assert_not_called()
        self.assertIn(("discard", "gen-0002"), manager.events)


class CliRebootTests(unittest.TestCase):
    def test_reboot_requires_explicit_yes_and_runs_without_lock(self):
        flag = {"locked": False}

        @contextlib.contextmanager
        def lock():
            flag["locked"] = True
            try:
                yield
            finally:
                flag["locked"] = False

        class Manager:
            def seal(self, info, target):
                self_target = target
                assert flag["locked"] and self_target == "gen-0002"
                return SealResult(seal_success=True, sync_report=())

            def default_state(self, info):
                assert not flag["locked"]
                return SimpleNamespace(mode="auto", generation="gen-0002")

        class Inspector:
            def validate(self, allow_legacy=False):
                return SimpleNamespace(current="gen-0001")

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        terminal = Terminal()
        with patch.object(cli, "ArchitectureInspector", return_value=Inspector()), \
             patch.object(cli, "GenerationManager", return_value=Manager()), \
             patch.object(cli, "global_lock", lock), \
             patch.object(cli.os, "geteuid", return_value=0), \
             patch.object(cli.sys, "stdin", Terminal()), \
             patch.object(cli.sys, "stdout", terminal), \
             patch("builtins.input", return_value="y"), \
             patch.object(cli.subprocess, "run") as reboot:
            self.assertEqual(cli.main(["seal", "gen-0002"]), 0)
        reboot.assert_called_once_with(["systemctl", "reboot"], check=True)
        self.assertIn("/etc synchronization completed successfully.", terminal.getvalue())

    def test_noninteractive_and_pinned_other_generation_do_not_reboot(self):
        info = SimpleNamespace(current="gen-0001")
        result = SealResult(seal_success=True, sync_report=())
        for default in ("gen-0002", "gen-0001"):
            manager = SimpleNamespace(default_state=lambda _info: SimpleNamespace(generation=default))
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(cli.subprocess, "run") as reboot:
                cli._after_seal(manager, info, "gen-0002", result)
            reboot.assert_not_called()
            if default != "gen-0002":
                self.assertIn("normal reboot selects gen-0001", output.getvalue())
            self.assertIn("Further changes to /etc will remain", output.getvalue())

    def test_retention_warning_still_prints_post_seal_etc_warning_without_prompt(self):
        info = SimpleNamespace(current="gen-0001")
        manager = SimpleNamespace(default_state=lambda _info: SimpleNamespace(generation="gen-0002"))
        result = SealResult(seal_success=True, retention_warning="cleanup failed", sync_report=())
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(cli.subprocess, "run") as reboot:
            cli._after_seal(manager, info, "gen-0002", result)
        reboot.assert_not_called()
        self.assertIn("Further changes to /etc will remain", output.getvalue())

    def test_failed_global_lock_release_never_prompts_for_reboot(self):
        @contextlib.contextmanager
        def failing_lock():
            yield
            raise SynexError("simulated lock release failure")

        class Manager:
            def seal(self, info, target):
                return SealResult(seal_success=True, sync_report=())

            def default_state(self, info):
                return SimpleNamespace(generation="gen-0002")

        class Inspector:
            def validate(self, allow_legacy=False):
                return SimpleNamespace(current="gen-0001")

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        terminal = Terminal()
        with patch.object(cli, "ArchitectureInspector", return_value=Inspector()), \
             patch.object(cli, "GenerationManager", return_value=Manager()), \
             patch.object(cli, "global_lock", failing_lock), \
             patch.object(cli.os, "geteuid", return_value=0), \
             patch.object(cli.sys, "stdin", Terminal()), \
             patch.object(cli.sys, "stdout", terminal), \
             patch("builtins.input") as prompt, \
             patch.object(cli.subprocess, "run") as reboot:
            self.assertEqual(cli.main(["seal", "gen-0002"]), 1)
        prompt.assert_not_called()
        reboot.assert_not_called()
        self.assertIn("Further changes to /etc will remain", terminal.getvalue())

    def test_eof_preserves_successful_seal(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        output = Terminal()
        manager = SimpleNamespace(default_state=lambda _info: SimpleNamespace(generation="gen-0002"))
        with patch.object(cli.sys, "stdin", Terminal()), patch.object(cli.sys, "stdout", output), \
             patch("builtins.input", side_effect=EOFError), \
             patch.object(cli.subprocess, "run") as reboot:
            cli._after_seal(manager, SimpleNamespace(current="gen-0001"), "gen-0002",
                            SealResult(seal_success=True, sync_report=()))
        reboot.assert_not_called()
