import contextlib
import curses
import io
import unittest
from unittest import mock

from fakesys import FakeSys, RecordingIO, SandboxTest
from k3power import cli, core, hwmon, profiles, tui
from k3power.backends.pc_nct6798 import DEFAULT_CONFIG, PcNct6798, config_path

ENTER, DOWN = 10, curses.KEY_DOWN


def forbidden(names):
    """Hard stops from SPEC: never a step_* write, never a pwmN_enable write."""
    return [n for n in names if "step_" in n or n.endswith("_enable")]


class TuiHelpers(SandboxTest):
    def backend(self, io=None, root=None):
        return PcNct6798(str(root or self.sys.root), io=io or self.io, gpu_reader=list, out=lambda *_: None)

    def ui(self):
        ui = tui.Ui(self.backend())
        ui.refresh()
        return ui


class TuiTest(TuiHelpers):
    def test_render_shows_header_fans_and_profiles(self):
        text = "\n".join(s for s, _, _ in tui.render_lines(self.ui(), 100))
        self.assertIn("K3POWER", text)
        self.assertIn("#2 Case fan", text)
        for name in profiles.PROFILES:
            self.assertIn(name, text)

    def test_render_shows_every_fan_header_and_every_sensor(self):
        ui = self.ui()
        ui.advanced = True  # all sensors are part of the "more details" view
        text = "\n".join(s for s, _, _ in tui.render_lines(ui, 160))
        for n in range(1, 8):
            self.assertIn(f"#{n} ", text)
        self.assertTrue(ui.sensors)
        for n, label, _ in ui.sensors:
            self.assertIn(f"temp{n} ", text)

    def test_sensors_are_read_only(self):
        self.ui()
        self.assertEqual(self.io.writes, [])

    def test_render_truncates_to_width(self):
        self.assertTrue(all(len(s) < 40 for s, _, _ in tui.render_lines(self.ui(), 40)))

    def test_keys_move_confirm_cancel_quit(self):
        ui = self.ui()
        ui.key(DOWN)
        self.assertEqual(ui.sel, 1)
        ui.key(ord("k"))
        ui.key(ord("k"))
        self.assertEqual(ui.sel, len(ui.rows()) - 1)  # wraps up to the restore row
        ui.sel = 0
        ui.key(ENTER)
        self.assertEqual(ui.confirm, ("apply", "quiet"))
        ui.key(ord("n"))
        self.assertIsNone(ui.confirm)
        self.assertIsNone(ui.pending)
        self.assertEqual(ui.msg, "cancelled")
        self.assertFalse(ui.key(ord("q")))

    def test_confirm_then_apply_writes_nothing_before_yes(self):
        ui = self.ui()
        ui.key(ENTER)
        ui.run_pending()
        self.assertEqual(self.io.writes, [])
        ui.key(ord("y"))
        self.assertEqual(ui.pending, ("apply", "quiet"))
        ui.run_pending()
        self.assertTrue(self.io.writes)
        self.assertTrue(ui.msg.startswith("OK"), ui.msg)

    def test_tui_apply_writes_exactly_what_cli_apply_writes(self):
        ui = self.ui()
        ui.key(ENTER)
        ui.key(ord("y"))
        ui.run_pending()
        other_root, other_io = self.tmp / "root2", RecordingIO()
        FakeSys(other_root, self.chip_index)
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["--sysfs", str(other_root), "apply", "quiet"], io=other_io, gpu_reader=list)
        self.assertEqual(code, 0)
        norm = lambda io, root: [(p.replace(str(root), ""), v) for p, v in io.writes]  # noqa: E731
        self.assertEqual(norm(self.io, self.sys.root), norm(other_io, other_root))

    def test_no_forbidden_write_in_any_profile_switch(self):
        ui = self.ui()
        for _ in profiles.PROFILES:
            ui.key(ENTER)
            ui.key(ord("y"))
            ui.run_pending()
            ui.key(DOWN)
        self.assertTrue(self.io.writes)
        self.assertEqual(forbidden(self.io.names()), [])

    def test_forbidden_check_flags_a_bad_write(self):
        self.assertEqual(forbidden(["pwm2_step_up_time", "pwm2_enable", "pwm2_auto_point1_pwm"]),
                         ["pwm2_step_up_time", "pwm2_enable"])

    def test_restore_without_snapshot_is_a_message_not_a_crash(self):
        ui = self.ui()
        ui.sel = len(ui.rows()) - 1
        ui.key(ENTER)
        ui.key(ord("y"))
        ui.run_pending()
        self.assertTrue(ui.msg.startswith("FAIL"), ui.msg)
        self.assertIn("snapshot", ui.msg)

    def test_verify_key_runs_backend_verify(self):
        ui = self.ui()
        ui.key(ord("v"))
        self.assertEqual(ui.pending, ("verify", None))
        ui.run_pending()
        self.assertIn("verify", "\n".join(ui.log))

    def test_backend_out_is_restored_after_an_action(self):
        b = self.backend()
        original = b.out
        ui = tui.Ui(b)
        ui.pending = ("verify", None)
        ui.run_pending()
        self.assertIs(b.out, original)

    def test_cli_tui_uses_generic_tui_by_default(self):
        with mock.patch("k3power.tui.run", return_value=0) as run:
            code = cli.main(["--sysfs", str(self.sys.root), "tui"], io=self.io, gpu_reader=list)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_count, 1)

    def test_bare_k3power_opens_the_tui(self):
        with mock.patch("k3power.tui.run", return_value=0) as run:
            code = cli.main(["--sysfs", str(self.sys.root)], io=self.io, gpu_reader=list)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_count, 1)

    def test_cli_tui_prefers_the_backend_hook(self):
        with mock.patch.object(PcNct6798, "tui_main", staticmethod(lambda root: 7)), \
                mock.patch("k3power.tui.run") as run:
            code = cli.main(["--sysfs", str(self.sys.root), "tui"], io=self.io, gpu_reader=list)
        self.assertEqual(code, 7)
        run.assert_not_called()


class FanControlKeys(TuiHelpers):
    def fan_ui(self, n=4):
        ui = self.ui()
        ui.sel = ui.rows().index(("fan", n))
        return ui

    def set_source_temp(self, celsius):
        b = self.backend()
        self.sys.set(f"temp{hwmon.temp_labels(b.io, b.chip)['PECI Agent 0']}_input", int(celsius * 1000))

    def test_every_managed_fan_has_a_row(self):
        rows = self.ui().rows()
        for n in (2, 4, 7):
            self.assertIn(("fan", n), rows)

    def test_no_tach_aux_headers_get_a_row_unless_opted_out(self):
        for n in (1, 3, 5, 6):
            self.assertIn(("fan", n), self.ui().rows())
        core.save_json(config_path(), {**DEFAULT_CONFIG, "aux": []})
        for n in (1, 3, 5, 6):
            self.assertNotIn(("fan", n), self.ui().rows())

    def test_o_switches_a_no_tach_fan_off_and_on(self):
        self.set_source_temp(40)
        ui = self.fan_ui(3)
        ui.key(ord("o"))
        self.assertEqual(ui.confirm, ("off", 3))
        ui.key(ord("y"))
        ui.run_pending()
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm3")), (1, 0))
        self.assertTrue(ui.msg.startswith("OK") and "off" in ui.msg, ui.msg)
        line = next(s for s, _, _ in tui.render_lines(ui) if "#3 " in s)
        self.assertIn("no rpm", line)
        self.assertIn("OFF?", line)  # no rpm: the register is the only evidence, so the state carries a ?
        ui.key(ord("o"))  # already off: on = back to the hardware curve
        self.assertEqual(ui.pending, ("auto", 3))
        ui.run_pending()
        self.assertEqual(self.sys.get("pwm3_enable"), 5)

    def test_o_on_the_radiator_fan_is_refused_and_changes_nothing(self):
        self.set_source_temp(40)
        ui = self.fan_ui(4)
        ui.key(ord("o"))
        ui.key(ord("y"))
        before = self.sys.get("pwm4")
        ui.run_pending()
        self.assertEqual((self.sys.get("pwm4_enable"), self.sys.get("pwm4")), (5, before))
        self.assertTrue(ui.msg.startswith("FAIL") and "never be fully off" in ui.msg, ui.msg)

    def test_aux_fan_has_no_curve_or_mode_keys(self):
        ui = self.fan_ui(3)
        ui.key(ord("d"))
        self.assertIsNone(ui.confirm)
        self.assertIn("no curve or mode", ui.msg)
        ui.key(ord("c"))
        self.assertIsNone(ui.curve)
        self.assertEqual(self.io.writes, [])

    def test_m_asks_then_goes_manual_and_m_again_returns_to_auto(self):
        self.set_source_temp(40)
        ui = self.fan_ui()
        ui.key(ord("m"))
        self.assertEqual(ui.confirm[0], "manual")
        ui.key(ord("y"))
        ui.run_pending()
        self.assertEqual(self.sys.get("pwm4_enable"), 1)
        self.assertTrue(ui.msg.startswith("OK"), ui.msg)
        ui.key(ord("m"))
        ui.run_pending()
        self.assertEqual(self.sys.get("pwm4_enable"), 5)

    def test_plus_needs_manual_first_then_steps_the_duty(self):
        self.set_source_temp(40)
        ui = self.fan_ui()
        ui.key(ord("+"))
        self.assertIn("press m first", ui.msg)
        self.assertIsNone(ui.pending)
        ui.key(ord("m"))
        ui.key(ord("y"))
        ui.run_pending()
        before = self.sys.get("pwm4")
        ui.key(curses.KEY_RIGHT)
        ui.run_pending()
        self.assertEqual(self.sys.get("pwm4"), min(255, before + 5))

    def test_zero_and_mode_ask_first(self):
        ui = self.fan_ui()
        ui.key(ord("0"))
        self.assertEqual(ui.confirm, ("manual", (4, 0)))
        ui.key(ord("n"))
        ui.key(ord("d"))
        self.assertEqual(ui.confirm[0], "mode")
        ui.key(ord("y"))
        ui.run_pending()
        self.assertIn(self.sys.get("pwm4_mode"), (0, 1))
        self.assertTrue(ui.msg.startswith("OK"), ui.msg)

    def test_curve_editor_edits_confirms_and_writes_only_curve_registers(self):
        ui = self.fan_ui(2)
        ui.key(ord("c"))
        self.assertIsNotNone(ui.curve)
        text = "\n".join(s for s, _, _ in tui.render_lines(ui, 120))
        self.assertIn("CURVE fan2", text)
        ui.key(curses.KEY_DOWN)
        ui.key(curses.KEY_RIGHT)
        ui.key(ord("+"))
        ui.key(10)
        self.assertEqual(ui.confirm[0], "curve")
        ui.key(ord("y"))
        self.assertIsNone(ui.curve)
        ui.run_pending()
        self.assertTrue(ui.msg.startswith(("OK", "FAIL")), ui.msg)
        self.assertEqual(forbidden(self.io.names()), [])
        self.assertTrue(all(n.startswith("pwm2_auto_point") for n in self.io.names()), self.io.names())

    def test_curve_editor_escape_cancels_without_writes(self):
        ui = self.fan_ui(2)
        ui.key(ord("c"))
        ui.key(27)
        self.assertIsNone(ui.curve)
        self.assertEqual(self.io.writes, [])

    def test_bad_curve_shows_the_refusal_and_writes_nothing(self):
        ui = self.fan_ui(4)
        ui.key(ord("c"))
        for _ in range(8):
            ui.key(ord("-"))  # pull point 1 duty to 0: below the radiator floor
        ui.curve["pts"][0][1] = 0
        ui.key(10)
        ui.key(ord("y"))
        ui.run_pending()
        self.assertTrue(ui.msg.startswith("FAIL"), ui.msg)
        self.assertEqual(self.io.writes, [])

    def test_refresh_runs_the_thermal_guard(self):
        self.set_source_temp(40)
        ui = self.fan_ui()
        ui.key(ord("m"))
        ui.key(ord("y"))
        ui.run_pending()
        self.set_source_temp(85)
        ui.refresh()
        self.assertTrue(ui.msg.startswith("OVERRIDE"), ui.msg)
        self.assertEqual(self.sys.get("pwm4"), 255)

    def test_run_always_releases_manual_fans(self):
        self.set_source_temp(40)
        b = self.backend()
        b.set_manual(4, 120)
        with mock.patch("k3power.tui.curses.wrapper", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                tui.run(b)
        self.assertEqual(b.manual_headers(), [])


if __name__ == "__main__":
    unittest.main()
