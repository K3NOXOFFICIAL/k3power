import contextlib
import curses
import io
import unittest
from unittest import mock

from fakesys import FakeSys, RecordingIO, SandboxTest
from k3power import cli, profiles, tui
from k3power.backends.pc_nct6798 import PcNct6798

ENTER, DOWN = 10, curses.KEY_DOWN


def forbidden(names):
    """Hard stops from SPEC: never a step_* write, never a pwmN_enable write."""
    return [n for n in names if "step_" in n or n.endswith("_enable")]


class TuiTest(SandboxTest):
    def backend(self, io=None, root=None):
        return PcNct6798(str(root or self.sys.root), io=io or self.io, gpu_reader=list, out=lambda *_: None)

    def ui(self):
        ui = tui.Ui(self.backend())
        ui.refresh()
        return ui

    def test_render_shows_header_fans_and_profiles(self):
        text = "\n".join(s for s, _, _ in tui.render_lines(self.ui(), 100))
        self.assertIn("K3POWER", text)
        self.assertIn("fan2", text)
        for name in profiles.PROFILES:
            self.assertIn(name, text)

    def test_render_shows_every_fan_header_and_every_sensor(self):
        ui = self.ui()
        text = "\n".join(s for s, _, _ in tui.render_lines(ui, 160))
        for n in range(1, 8):
            self.assertIn(f"fan{n} ", text)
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
        self.assertEqual(ui.sel, len(tui.rows()) - 1)  # wraps up to the restore row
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
        ui.sel = len(tui.rows()) - 1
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


if __name__ == "__main__":
    unittest.main()
