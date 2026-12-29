"""Exercise rendered GRUB policy with a shell model of its boot primitives.

Not a replacement for grub-script-check or VM boots: bash supplies control
flow, test/regexp and stubbed boot/save_env model the same explicit decisions.
The fixture executes the actual rendered template, not a second policy model.
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "src/grub/09_synex-immutable"
VALUES = {
    "EPISODE": "00000000-0000-0000-0000-000000000090",
    "CANDIDATE": "gen-0012", "ORIGIN": "gen-0005", "FIRST": "gen-0012",
    "CANDIDATE_UUID": "00000000-0000-0000-0000-000000000012",
    "CANDIDATE_STATE_UUID": "00000000-0000-0000-0000-000000000112",
    "ORIGIN_UUID": "00000000-0000-0000-0000-000000000005",
    "ORIGIN_STATE_UUID": "00000000-0000-0000-0000-000000000105",
    "ROOT_UUID": "00000000-0000-0000-0000-000000000001",
    "KERNEL": "6.12.121", "ORIGIN_KERNEL": "6.12.117",
    "ATTEMPTS": "3", "PHASE": "armed",
}


def render(values):
    source = GENERATOR.read_text()
    # Execute precisely the generator's sed expressions, rather than
    # substituting every placeholder indiscriminately in the test.
    block = source.split("if [ \"$CANDIDATE_EMITTED\" -eq 1 ] && [ \"$ORIGIN_EMITTED\" -eq 1 ]; then\n", 1)[1]
    sed_command, remainder = block.split("<<'GRUBEOF'\n", 1)
    template = remainder.split("\nGRUBEOF", 1)[0] + "\n"
    substitutions = dict(re.findall(r's/@([A-Z_]+)@/\$([A-Z_]+)/g', sed_command))
    expected_fields = {
        "HEALTH_EPISODE": "EPISODE", "HEALTH_CANDIDATE": "CANDIDATE",
        "HEALTH_CANDIDATE_ROOT_UUID": "CANDIDATE_UUID",
        "HEALTH_CANDIDATE_STATE_UUID": "CANDIDATE_STATE_UUID",
        "HEALTH_ORIGIN": "ORIGIN", "HEALTH_ORIGIN_ROOT_UUID": "ORIGIN_UUID",
        "HEALTH_ORIGIN_STATE_UUID": "ORIGIN_STATE_UUID", "FIRST_EMITTED": "FIRST",
        "HEALTH_ATTEMPTS": "ATTEMPTS", "ROOT_UUID": "ROOT_UUID",
        "HEALTH_KERNEL": "KERNEL", "ORIGIN_KERNEL": "ORIGIN_KERNEL",
        "HEALTH_PHASE": "PHASE",
    }
    for marker, shell_var in substitutions.items():
        template = template.replace(f"@{marker}@", values[expected_fields[shell_var]])
    if re.search(r"@[A-Z_]+@", template):
        raise AssertionError("unexpanded GRUB template placeholder")
    return template


class GrubHealthPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.top = Path(self.temp.name)
        for which in ("CANDIDATE", "ORIGIN"):
            gen = VALUES[which]
            root = self.top / "@immutable-generations" / gen
            marker = root / ".synex-immutable" / f"pair-{VALUES[which + '_UUID']}-{VALUES[which + '_STATE_UUID']}"
            marker.parent.mkdir(parents=True)
            marker.write_text("identity")
            (root / "boot").mkdir()
            kernel = VALUES["KERNEL" if which == "CANDIDATE" else "ORIGIN_KERNEL"]
            (root / "boot" / f"vmlinuz-{kernel}").write_text("kernel")
            (root / "boot" / f"initrd.img-{kernel}").write_text("initrd")
            (self.top / "@immutable-state" / gen / "etc").mkdir(parents=True)
        self.health = self.top / "@grub/synex-health"
        (self.health / "confirmed").mkdir(parents=True)
        (self.health / "confirmed" / VALUES["ORIGIN_UUID"]).touch()
        (self.health / "episode.conf").touch()
        (self.health / ("armed-" + VALUES["EPISODE"])).touch()

    def run_policy(self, count="111", pin="", *, boot_once="", run_entry=False,
                   episode=None, save_ok=True, attempts=3, phase="armed", backend_ok=True):
        template = render({**VALUES, "ATTEMPTS": str(attempts), "PHASE": phase})
        self.assertNotIn("synex-gen-gen-", template)
        # Translate only GRUB's assignment command and menuentry declaration;
        # preserve all conditionals, regexp patterns and ordering.
        script = re.sub(r"^(\s*)set ([a-z_]+)=([^\n]*)$", r"\1\2=\3", template, flags=re.M)
        script = re.sub(r"^menuentry .* \{$", "function protected_entry {", script, flags=re.M)
        for prefix in ("/@immutable-generations/", "/@immutable-state/", "/@grub/"):
            script = script.replace(prefix, str(self.top) + prefix)
        prelude = r"""
insmod() { [[ "$BACKEND_OK" == 1 ]]; }
search() { return 0; }
sleep() { return 0; }
regexp() {
    local target="" pattern value
    if [[ "$1" == --set=1:* ]]; then target="${1#--set=1:}"; shift; fi
    pattern="$1"; value="$2"
    if [[ "$value" =~ $pattern ]]; then
        if [[ -n "$target" ]]; then printf -v "$target" '%s' "${BASH_REMATCH[1]}"; fi
        return 0
    fi
    return 1
}
save_env() {
    if [[ "$SAVE_OK" != 1 ]]; then echo SAVE_FAILED; return 1; fi
    echo "SAVED:${*:3}:${synex_health_budget}:${synex_default}"
}
linux() { echo "KERNEL:$*"; }
initrd() { echo "INITRD:$*"; }
"""
        env = dict(os.environ, synex_default=pin, synex_health_budget=count,
                   synex_health_episode=VALUES["EPISODE"] if episode is None else episode,
                   boot_once=boot_once, env_block="(hd0,gpt2)512+1",
                   default=pin or "0", timeout="5",
                   SAVE_OK="1" if save_ok else "0", BACKEND_OK="1" if backend_ok else "0")
        suffix = ('\nprotected_entry\n' if run_entry else '') + '\nprintf "RESULT:%s:%s:%s:%s\\n" "$default" "$timeout" "$synex_health_budget" "$synex_default"\n'
        process = subprocess.run(["bash", "-c", prelude + script + suffix],
                                 env=env, text=True, capture_output=True, check=True)
        self.assertEqual(process.stderr, "")
        return process.stdout

    def test_auto_and_pinned_consume_exactly_three_then_persist_origin(self):
        for pin in ("", "synex-gen-0012"):
            for before, after in (("111", "11"), ("11", "1"), ("1", "0")):
                with self.subTest(pin=pin, count=before):
                    out = self.run_policy(before, pin, run_entry=True)
                    self.assertIn("RESULT:synex-health-" + VALUES["EPISODE"], out)
                    self.assertIn(f"SAVED:synex_health_episode synex_health_budget:{after}:", out)
                    self.assertLess(out.index("SAVED:"), out.index("KERNEL:"))
                    self.assertIn("synex_health_episode=" + VALUES["EPISODE"], out)
            out = self.run_policy("0", pin)
            self.assertIn("SAVED:synex_default synex_health_recovery:0:synex-gen-0005", out)
            self.assertIn("RESULT:synex-gen-0005:5:0:synex-gen-0005", out)
            self.assertNotIn("KERNEL:", out)

    def test_confirmed_zero_budget_never_pins_or_decrements(self):
        (self.health / "confirmed" / VALUES["CANDIDATE_UUID"]).touch()
        out = self.run_policy("0", run_entry=True)
        self.assertIn("RESULT:synex-gen-0012:5:0:", out)
        self.assertIn("KERNEL:", out)
        self.assertNotIn("SAVED:", out)
        self.assertNotIn("synex_health_episode=", out)

    def test_invalid_missing_or_foreign_counter_never_rearms_or_loads_kernel(self):
        for count, episode in (("", None), ("1111", None), ("x1", None), ("111", "other")):
            with self.subTest(count=count, episode=episode):
                out = self.run_policy(count, episode=episode, run_entry=True)
                self.assertNotIn("SAVED:", out)
                self.assertNotIn("KERNEL:", out)
                self.assertIn("RESULT:0:-1:", out)

    def test_missing_origin_kernel_prevents_pin_and_keeps_menu(self):
        (self.top / "@immutable-generations/gen-0005/boot/initrd.img-6.12.117").unlink()
        out = self.run_policy("0")
        self.assertNotIn("SAVED:", out)
        self.assertIn("RESULT:0:-1:0:", out)
        self.assertIn("no valid recovery origin", out)

    def test_reused_origin_name_without_bound_marker_prevents_pin(self):
        marker = next((self.top / "@immutable-generations/gen-0005/.synex-immutable").iterdir())
        marker.unlink()
        self.assertNotIn("SAVED:", self.run_policy("0"))

    def test_failed_write_never_loads_protected_kernel(self):
        out = self.run_policy("1", run_entry=True, save_ok=False)
        self.assertIn("SAVE_FAILED", out)
        self.assertNotIn("KERNEL:", out)
        out = self.run_policy("0", save_ok=False)
        self.assertIn("RESULT:0:-1:0:", out)

    def test_foreign_pin_or_one_shot_does_not_dispatch(self):
        for pin, boot_once in (("synex-gen-0005", ""), ("synex-gen-0012", "true")):
            out = self.run_policy("111", pin, boot_once=boot_once, run_entry=True)
            self.assertNotIn("SAVED:", out)
            self.assertNotIn("KERNEL:", out)
            self.assertIn(f"RESULT:{pin}:5:111:{pin}", out)

    def test_stale_generated_entry_without_arm_marker_never_consumes(self):
        (self.health / ("armed-" + VALUES["EPISODE"])).unlink()
        out = self.run_policy("111", run_entry=True)
        self.assertNotIn("SAVED:", out)
        self.assertNotIn("KERNEL:", out)

    def test_non_default_budget_and_recovery_pending(self):
        out = self.run_policy("1111111", attempts=7, run_entry=True)
        self.assertIn("SAVED:synex_health_episode synex_health_budget:111111:", out)
        out = self.run_policy("111", phase="recovery-pending", run_entry=True)
        self.assertNotIn("KERNEL:", out)
        self.assertNotIn("SAVED:", out)
