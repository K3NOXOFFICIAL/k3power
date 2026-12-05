"""Temperature target as curve shaping, read-only unlock status, and the printed root script (NEEDS KENO)."""
import contextlib
import io as stdio
import os
import subprocess
from pathlib import Path
from unittest import mock

from fakesys import SandboxTest
from k3power import cli, core, profiles
from k3power.backends.pc_nct6798 import UNLOCK_KNOBS, PcNct6798, target_points


class TargetPoints(SandboxTest):
    def test_shape_holds_then_ramps_then_255(self):
        self.assertEqual(target_points(60, 70, 100), [(50, 100), (60, 100), (65, 177), (70, 255), (80, 255)])

    def test_bounds_are_refused(self):
        with self.assertRaises(core.Refused):
            target_points(39, 70, 100)  # quiet_below_c below 40
        with self.assertRaises(core.Refused):
            target_points(76, 90, 100)  # quiet_below_c above 75
        with self.assertRaises(core.Refused):
            target_points(60, 64, 100)  # full_at_c closer than 5 C
        with self.assertRaises(core.Refused):
            target_points(60, 80, 100)  # full_at_c must stay below the 80 C last point
        with self.assertRaises(core.Refused):
            target_points(60, 70, 256)  # pwm out of range

    def test_shape_passes_the_profile_validator_for_cpu(self):
        profiles.validate("cpu", target_points(60, 70, 100))

    def test_quiet_pwm_below_the_role_floor_is_refused_by_the_validator(self):
        with self.assertRaises(profiles.InvariantError):
            profiles.validate("cpu", target_points(60, 70, 10))


class TargetCommand(SandboxTest):
    def backend(self):
        return PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)

    def test_dry_run_writes_nothing(self):
        buf = stdio.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["--sysfs", str(self.sys.root), "target", "60", "70", "--header", "4",
                             "--quiet-pwm", "100", "--dry-run"], io=self.io, gpu_reader=list)
        self.assertEqual(code, 0)
        self.assertEqual(self.io.names(), [])
        self.assertIn("dry run", buf.getvalue())

    def test_apply_writes_only_curve_points_of_the_managed_header(self):
        self.assertEqual(self.backend().target(60, 70, headers=[4], quiet_pwm=100), 0)
        names = self.io.names()
        self.assertTrue(names, "expected curve writes")
        self.assertTrue(all(n.startswith("pwm4_") for n in names), names)
        self.assertTrue(all("auto_point" in n or n.endswith("_temp_sel") for n in names), names)
        self.assertFalse(any("step_" in n for n in names), names)

    def test_pump_is_refused(self):
        with self.assertRaises(core.Refused):
            self.backend().target(60, 70, headers=[7], quiet_pwm=200)

    def test_header_in_manual_mode_is_refused(self):
        self.sys.set("pwm4_enable", 1)
        with self.assertRaises(core.Refused):
            self.backend().target(60, 70, headers=[4], quiet_pwm=100)
        self.assertEqual(self.io.names(), [])

    def test_quiet_pwm_below_cpu_floor_is_refused_and_writes_nothing(self):
        with self.assertRaises(core.Refused):
            self.backend().target(60, 70, headers=[4], quiet_pwm=10)
        self.assertEqual(self.io.names(), [])


class UnlockStatus(SandboxTest):
    def backend(self):
        return PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)

    def test_reports_missing_knobs_and_writes_nothing(self):
        st = self.backend().unlock_status()
        self.assertEqual(set(st), set(UNLOCK_KNOBS))
        for name, rel in UNLOCK_KNOBS.items():
            self.assertEqual(st[name]["present"], (Path(self.sys.root) / rel).exists(), name)
        self.assertEqual(self.io.names(), [])

    def test_reports_value_and_writability_of_a_present_knob(self):
        path = Path(self.sys.root) / UNLOCK_KNOBS["pl1_uw"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("125000000\n")
        st = self.backend().unlock_status()
        self.assertTrue(st["pl1_uw"]["present"])
        self.assertEqual(st["pl1_uw"]["value"], "125000000")
        self.assertEqual(st["pl1_uw"]["writable"], os.access(path, os.W_OK))
        self.assertEqual(self.io.names(), [])

    def test_status_carries_the_unlock_block(self):
        self.assertEqual(set(self.backend().status()["unlock"]), set(UNLOCK_KNOBS))


class RootScript(SandboxTest):
    def script(self):
        buf = stdio.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("ran")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("ran")), \
                mock.patch.object(subprocess, "call", side_effect=AssertionError("ran")):
            code = cli.main(["root-script"])
        self.assertEqual(code, 0)
        return buf.getvalue()

    def test_script_is_marked_needs_keno_and_names_all_four_knobs(self):
        text = self.script()
        self.assertIn("NEEDS KENO", text)
        for needle in ("constraint_0_power_limit_uw", "constraint_1_power_limit_uw",
                       "energy_performance_preference", "intel_pstate/no_turbo"):
            self.assertIn(needle, text)

    def test_script_grants_group_write_only_on_the_knobs(self):
        lines = [ln for ln in self.script().splitlines() if ln.startswith("z ")]
        self.assertEqual(len(lines), 4)
        self.assertTrue(all("0664 root k3power" in ln for ln in lines))
