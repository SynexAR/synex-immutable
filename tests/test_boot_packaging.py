import os
import shutil
import subprocess
import sys
import stat
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


PROJECT = Path(__file__).resolve().parents[1]
GRUB_GENERATOR = PROJECT / "src/grub/09_synex-immutable"
INITRAMFS_HOOK = PROJECT / "src/initramfs/synex-immutable"
BASH_COMPLETION = PROJECT / "src/bash-completion/synex-immutable"


class BootPackagingTests(unittest.TestCase):
    def test_grub_generator_is_valid_shell_and_keeps_sealed_newest_first_contract(self):
        subprocess.run(["sh", "-n", str(GRUB_GENERATOR)], check=True)
        text = GRUB_GENERATOR.read_text(encoding="utf-8")
        self.assertIn("sort -Vr", text)
        self.assertIn('ROOT_RO" != "true"', text)
        self.assertIn('STATE_RO" != "false"', text)
        self.assertIn('EMITTED=$((EMITTED + 1))', text)
        self.assertIn("--id synex-$GEN", text)
        self.assertIn('set default="${synex_default}"', text)
        self.assertIn('if [ -n "${synex_default}" ]', text)
        self.assertNotIn("active", text.split("menuentry 'Synex Immutable - $GEN'", 1)[1].split("GRUBEOF", 1)[0].lower())
        self.assertIn("RUNNING_IMMUTABLE=0", text)
        self.assertIn('if [ "$RUNNING_IMMUTABLE" -eq 0 ]; then', text)
        self.assertGreaterEqual(text.count("exit 0"), 3)

    def test_grub_generator_is_noop_before_conversion_but_fail_closed_at_runtime(self):
        text = GRUB_GENERATOR.read_text(encoding="utf-8")
        self.assertLess(text.index("RUNNING_IMMUTABLE=0"), text.index("ROOT_SOURCE="))
        self.assertIn("generation infrastructure missing", text)
        self.assertIn(
            'if [ "$RUNNING_IMMUTABLE" -eq 0 ]; then\n        exit 0\n    fi\n    echo "synex-immutable-grub: generation infrastructure missing"',
            text,
        )
        self.assertIn('echo "synex-immutable-grub: no bootable sealed generations found" >&2', text)

    def test_health_grub_dispatcher_is_valid_grub_syntax_and_counts_before_kernel(self):
        text = GRUB_GENERATOR.read_text(encoding="utf-8")
        self.assertIn("synex_health_budget", text)
        self.assertIn("regexp --set=1:synex_health_budget '^1(1+)$'", text)
        self.assertIn("save_env -f \"${env_block}\" synex_health_episode synex_health_budget", text)
        self.assertIn("synex_health_recovery", text)
        self.assertIn("synex_health_episode=@EPISODE@", text)
        self.assertIn("HEALTH_EPISODE_PRESENT=1", text)
        self.assertIn('set timeout=-1', text)
        self.assertIn('if [ -f "/@grub/synex-health/confirmed/@CANDIDATE_UUID@" ]; then', text)
        self.assertNotIn("$((synex_health", text)
        source = text.split("<<'GRUBEOF'\n")[1:]
        snippets = [part.split("\nGRUBEOF", 1)[0] for part in source]
        values = {
            "@EPISODE@": "a3edb5f0-0294-ec47-8ca8-fdda62df25a2",
            "@CANDIDATE@": "gen-0002",
            "@CANDIDATE_UUID@": "b3edb5f0-0294-ec47-8ca8-fdda62df25a3",
            "@ORIGIN@": "gen-0001",
            "@ORIGIN_UUID@": "c3edb5f0-0294-ec47-8ca8-fdda62df25a4",
            "@FIRST@": "gen-0002",
            "@ROOT_UUID@": "d3edb5f0-0294-ec47-8ca8-fdda62df25a5",
            "@KERNEL@": "6.12.1",
            "@ATTEMPTS@": "4",
            "@CANDIDATE_STATE_UUID@": "00000000-0000-0000-0000-000000000012",
            "@ORIGIN_STATE_UUID@": "00000000-0000-0000-0000-000000000011",
            "@ORIGIN_KERNEL@": "6.12.2",
            "@PHASE@": "armed",
        }
        rendered = "\n".join(snippets)
        for marker, value in values.items():
            rendered = rendered.replace(marker, value)
        # GRUB's scripting grammar is not the POSIX shell grammar. These
        # checks apply even when the native checker is unavailable.
        self.assertNotRegex(rendered, r"&&|\|\||\b(?:if|elif)\s+!\s")
        if shutil.which("grub-script-check") is None:
            self.skipTest("grub-script-check is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "grub.cfg"
            cfg.write_text(rendered, encoding="ascii")
            result = subprocess.run(
                ["grub-script-check", str(cfg)], capture_output=True, text=True
            )
            if result.returncode != 0:
                numbered = "\n".join(
                    f"{number:4d}: {line}"
                    for number, line in enumerate(rendered.splitlines(), 1)
                )
                self.fail(f"GRUB syntax check failed:\n{result.stdout}{result.stderr}\n{numbered}")

    def test_initramfs_hook_is_valid_shell_and_keeps_runtime_protocol(self):
        subprocess.run(["sh", "-n", str(INITRAMFS_HOOK)], check=True)
        text = INITRAMFS_HOOK.read_text(encoding="utf-8")
        for fragment in (
            'synex_immutable=1',
            'root=UUID=',
            'rootflags=*',
            "IFS=','",
            '@immutable-generations/gen-',
            '/@immutable-generations/gen-',
            'ROOTMNT="${rootmnt:-/root}"',
            'STATE="${ROOTMNT}/.synex-state"',
            'GENSTATE="${STATE}/${GENERATION}"',
            '"${ROOTMNT}/etc"',
            'subvol=@immutable-state,rw,relatime,space_cache=v2,compress=zstd:1',
            'mount --bind',
            'mount -o remount,bind,rw',
            'panic ',
        ):
            self.assertIn(fragment, text)
        self.assertNotIn('mount --bind "$STATE_ETC" /etc', text)

    def test_install_manifest_contains_boot_owners(self):
        install = (PROJECT / "debian/install").read_text(encoding="utf-8")
        self.assertIn("src/grub/09_synex-immutable etc/grub.d", install)
        self.assertIn(
            "src/initramfs/synex-immutable etc/initramfs-tools/scripts/init-bottom",
            install,
        )
        self.assertNotIn("10_linux", install)
        self.assertIn("src/config/synex-immutable/config etc/synex-immutable", install)
        self.assertIn("src/bin/synex-immutable-health-check usr/lib/synex-immutable", install)
        self.assertIn("src/bin/synex-immutable-bootstrap-gen1 usr/lib/synex-immutable", install)
        self.assertIn("src/systemd/synex-immutable-health-check.service lib/systemd/system", install)

    def test_health_service_is_nonblocking_boot_oneshot(self):
        unit = (PROJECT / "src/systemd/synex-immutable-health-check.service").read_text(encoding="ascii")
        rules = (PROJECT / "debian/rules").read_text(encoding="ascii")
        self.assertIn("Type=oneshot", unit)
        self.assertIn("ConditionKernelCommandLine=synex_immutable=1", unit)
        self.assertNotIn("ConditionPathExists=", unit)
        self.assertIn("synex-immutable-state-v2.service", unit)
        self.assertIn("After=multi-user.target", unit)
        self.assertNotIn("Before=", unit)
        self.assertNotIn("OnFailure=", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn("dh_installsystemd --no-start", rules)

    def test_install_manifest_contains_bash_completion(self):
        install = (PROJECT / "debian/install").read_text(encoding="utf-8")
        self.assertIn(
            "src/bash-completion/synex-immutable usr/share/bash-completion/completions",
            install,
        )
        self.assertTrue(BASH_COMPLETION.is_file())
        self.assertEqual(stat.S_IMODE(BASH_COMPLETION.stat().st_mode), 0o644)

    def test_control_description_covers_current_scope(self):
        control = (PROJECT / "debian/control").read_text(encoding="utf-8")
        for fragment in (
            "Description: Synex Immutable transactional generation manager",
            "creates and seals generations",
            "runs controlled APT operations",
            "manages boot",
            "generation retention",
        ):
            self.assertIn(fragment, control)

    def test_maintainer_scripts_are_safe_statoverride_scripts(self):
        for name in ("postinst", "postrm"):
            path = PROJECT / "debian" / f"synex-immutable.{name}"
            subprocess.run(["sh", "-n", str(path)], check=True)
            text = path.read_text(encoding="utf-8")
            self.assertIn("/etc/grub.d/10_linux", text)
            self.assertIn("dpkg-statoverride", text)
            self.assertIn("0644", text)
            self.assertIn("/var/lib/dpkg/synex-immutable/owns-10_linux-statoverride", text)
            self.assertIn("synex-immutable", text)
            self.assertIn("#DEBHELPER#", text)
            self.assertNotIn("update-grub", text)
            self.assertNotIn("grub-install", text)
            self.assertNotIn("update-initramfs", text)
            self.assertNotIn("/boot/efi", text)

    def _run_isolated_maintainer_script(self, name, argument, override=None, marker=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "etc/grub.d/10_linux"
            marker_path = root / "var/lib/dpkg/synex-immutable/owns-10_linux-statoverride"
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\n", encoding="ascii")
            target.chmod(0o755)
            if marker:
                marker_path.parent.mkdir(parents=True)
                marker_path.touch()
            database = root / "statoverride.db"
            if override is not None:
                database.write_text(
                    override.replace("/etc/grub.d/10_linux", str(target)) + "\n",
                    encoding="ascii",
                )

            fake_bin = root / "bin"
            fake_bin.mkdir()
            statoverride = fake_bin / "dpkg-statoverride"
            statoverride.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  --list) [ -f \"$STATOVERRIDE_DB\" ] && cat \"$STATOVERRIDE_DB\" ;;\n"
                "  --add) shift; [ \"$1\" = --update ] && shift; printf '%s %s %s %s\\n' \"$1\" \"$2\" \"$3\" \"$4\" > \"$STATOVERRIDE_DB\"; chmod 0644 \"$4\" ;;\n"
                "  --remove) rm -f \"$STATOVERRIDE_DB\" ;;\n"
                "esac\n",
                encoding="ascii",
            )
            statoverride.chmod(0o755)
            fake_chown = fake_bin / "chown"
            fake_chown.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            fake_chown.chmod(0o755)

            source = (PROJECT / "debian" / f"synex-immutable.{name}").read_text(encoding="utf-8")
            source = source.replace("TARGET=/etc/grub.d/10_linux", f"TARGET={target}")
            source = source.replace(
                "MARKER=/var/lib/dpkg/synex-immutable/owns-10_linux-statoverride",
                f"MARKER={marker_path}",
            )
            script = root / f"{name}.sh"
            script.write_text(source, encoding="utf-8")
            script.chmod(0o755)
            environment = dict(os.environ)
            environment["PATH"] = f"{fake_bin}:{environment['PATH']}"
            environment["STATOVERRIDE_DB"] = str(database)
            result = subprocess.run([str(script), argument], env=environment, text=True, capture_output=True)
            return (
                result,
                marker_path.exists(),
                database.exists(),
                database.read_text(encoding="ascii") if database.exists() else "",
                stat.S_IMODE(target.stat().st_mode),
            )

    def test_statoverride_without_previous_override_creates_marker(self):
        result, marker, database_exists, database_text, mode = self._run_isolated_maintainer_script(
            "postinst", "configure"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker)
        self.assertTrue(database_exists)
        self.assertEqual(database_text.split()[0:3], ["root", "root", "0644"])
        self.assertEqual(mode, 0o644)

    def test_compatible_preexisting_statoverride_is_not_owned(self):
        override = "root root 644 /etc/grub.d/10_linux"
        result, marker, _database_exists, _database_text, mode = self._run_isolated_maintainer_script(
            "postinst", "configure", override=override
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker)
        self.assertEqual(mode, 0o644)

    def test_incompatible_statoverride_aborts_without_overwriting(self):
        override = "root root 600 /etc/grub.d/10_linux"
        result, marker, database_exists, database_text, _mode = self._run_isolated_maintainer_script(
            "postinst", "configure", override=override
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker)
        self.assertTrue(database_exists)
        self.assertIn("root root 600", database_text)

    def test_postrm_without_marker_preserves_foreign_override(self):
        override = "root root 644 /etc/grub.d/10_linux"
        result, _marker, database_exists, _database_text, mode = self._run_isolated_maintainer_script(
            "postrm", "remove", override=override
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(database_exists)
        self.assertEqual(mode, 0o755)

    def test_postrm_with_marker_removes_owned_override_and_restores_mode(self):
        override = "root root 644 /etc/grub.d/10_linux"
        result, marker, database_exists, _database_text, mode = self._run_isolated_maintainer_script(
            "postrm", "remove", override=override, marker=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(database_exists)
        self.assertFalse(marker)
        self.assertEqual(mode, 0o755)

    def test_upgrade_and_failed_upgrade_keep_owned_override(self):
        override = "root root 644 /etc/grub.d/10_linux"
        for argument in ("upgrade", "failed-upgrade"):
            result, marker, database_exists, _database_text, _mode = self._run_isolated_maintainer_script(
                "postrm", argument, override=override, marker=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(database_exists)
            self.assertTrue(marker)

    def test_build_forces_all_runtime_helpers_executable(self):
        build = (PROJECT / "build.sh").read_text(encoding="utf-8")
        for path in (
            "src/bin/synex-immutable-mount-state",
            "src/grub/09_synex-immutable",
            "src/initramfs/synex-immutable",
            "debian/synex-immutable.postinst",
            "debian/synex-immutable.postrm",
        ):
            self.assertIn(path, build)

    def test_lock_docstring_matches_creating_behavior(self):
        state = (PROJECT / "src/synex_immutable/state.py").read_text(encoding="utf-8")
        self.assertIn("safely creating missing regular lockfiles", state)
        self.assertNotIn("without creating or removing lockfiles", state)
