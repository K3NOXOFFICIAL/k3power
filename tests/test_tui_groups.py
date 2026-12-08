"""TUI keys for header roles (fan / pump), groups and profiles (Keno, 2026-12-08)."""
import curses
import unittest

from fakesys import SandboxTest
from k3power import hwmon, profiles, tui
from k3power.backends.pc_nct6798 import PcNct6798


def chip_points(curve):
    return [[t * 1000, p] for t, p in curve]


class TuiGroups(SandboxTest):
    def backend(self):
        return PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)

    def ui(self, cool=True):
        if cool:
            b = self.backend()
            self.sys.set(f"temp{hwmon.temp_labels(b.io, b.chip)['PECI Agent 0']}_input", 40000)
        ui = tui.Ui(self.backend())
        ui.refresh()
        return ui

    def on_row(self, ui, kind, arg):
        ui.sel = ui.rows().index((kind, arg))

    def do(self, ui, key, confirm=True):
        ui.key(key)
        if ui.confirm and confirm:
            ui.key(ord("y"))
        ui.run_pending()

    def test_g_puts_fans_into_a_shared_group_and_adds_a_group_row(self):
        ui = self.ui()
        for n in (2, 4):
            self.on_row(ui, "fan", n)
            self.do(ui, ord("g"))
        self.assertEqual(self.backend().groups, {"A": [2, 4]})
        self.assertIn(("group", "A"), ui.rows())
        self.on_row(ui, "fan", 2)  # A -> a new group B -> none
        self.do(ui, ord("g"))
        self.assertEqual(self.backend().groups, {"A": [4], "B": [2]})
        self.do(ui, ord("g"))
        self.assertEqual(self.backend().groups, {"A": [4]})

    def test_R_switches_aux_to_fan_and_asks_before_touching_the_pump(self):
        ui = self.ui()
        self.on_row(ui, "fan", 3)
        ui.key(ord("R"))
        self.assertEqual(ui.confirm, ("role", (3, "case", "aux")))
        ui.key(ord("y"))
        ui.run_pending()
        self.assertEqual(self.backend().role_of(3), "case")
        self.on_row(ui, "fan", 7)
        ui.key(ord("R"))
        self.assertEqual(ui.confirm[0], "role")
        self.assertIn("loop pump", tui._confirm_text(*ui.confirm))
        ui.key(ord("n"))  # declined: nothing changes
        self.assertEqual(self.backend().role_of(7), "pump")
        self.assertEqual(self.io.writes, [])

    def test_R_is_refused_while_curves_are_managed(self):
        ui = self.ui()
        self.backend().apply("quiet")
        self.on_row(ui, "fan", 3)
        self.do(ui, ord("R"))
        self.assertIn("managed", ui.msg)
        self.assertEqual(self.backend().role_of(3), "aux")

    def test_p_cycles_a_header_profile_and_writes_its_curve(self):
        ui = self.ui()
        self.on_row(ui, "fan", 2)
        ui.key(ord("p"))
        self.assertEqual(ui.confirm, ("hprofile", (2, "quiet")))
        ui.key(ord("y"))
        ui.run_pending()
        self.assertEqual(self.sys.points(2), chip_points(profiles.curve("quiet", "case")))
        self.do(ui, ord("p"))
        self.assertEqual(self.backend().assign, {"2": "balanced"})
        self.on_row(ui, "fan", 3)
        ui.key(ord("p"))
        self.assertIsNone(ui.confirm)
        self.assertIn("no curve", ui.msg)

    def test_p_on_a_manual_fan_is_refused_and_saves_nothing(self):
        ui = self.ui()
        self.backend().set_manual(2, 120)
        ui.refresh()
        self.on_row(ui, "fan", 2)
        self.do(ui, ord("p"))
        self.assertIn("REFUSED", ui.msg)
        self.assertEqual(self.backend().assign, {})

    def test_group_row_off_and_on_for_fans_without_rpm(self):
        b = self.backend()
        b.set_group(3, "A")
        b.set_group(5, "A")
        ui = self.ui()
        self.on_row(ui, "group", "A")
        ui.key(ord("o"))
        self.assertEqual(ui.confirm, ("goff", "A"))
        ui.key(ord("y"))
        ui.run_pending()
        self.assertEqual([(self.sys.get(f"pwm{n}_enable"), self.sys.get(f"pwm{n}")) for n in (3, 5)], [(1, 0), (1, 0)])
        ui.key(ord("o"))  # all off: on = back to the hardware curves
        self.assertEqual(ui.pending, ("gauto", "A"))
        ui.run_pending()
        self.assertEqual([self.sys.get(f"pwm{n}_enable") for n in (3, 5)], [5, 5])

    def test_group_row_duty_needs_manual_first(self):
        b = self.backend()
        b.set_group(3, "A")
        ui = self.ui()
        self.on_row(ui, "group", "A")
        ui.key(ord("+"))
        self.assertIn("press m first", ui.msg)
        self.do(ui, ord("m"))
        before = self.sys.get("pwm3")
        self.do(ui, curses.KEY_LEFT)
        self.assertEqual(self.sys.get("pwm3"), before - 5)

    def test_group_profile_writes_the_curves_of_its_fans(self):
        b = self.backend()
        b.set_group(2, "A")
        b.set_group(4, "A")
        ui = self.ui()
        self.on_row(ui, "group", "A")
        self.do(ui, ord("p"))
        self.assertEqual(self.sys.points(2), chip_points(profiles.curve("quiet", "case")))
        self.assertEqual(self.sys.points(4), chip_points(profiles.curve("quiet", "cpu")))
        self.assertTrue(ui.msg.startswith("OK"), ui.msg)

    def test_render_shows_group_and_profile_tags_and_group_row(self):
        b = self.backend()
        b.set_group(2, "A")
        b.set_profile(2, "quiet")
        ui = self.ui()
        text = [s for s, _, _ in tui.render_lines(ui, 200)]
        row = next(s for s in text if "#2 Case fan" in s and "MANUAL" not in s and "group" not in s)
        self.assertTrue(row.rstrip().endswith("A     quiet"), row)  # GROUP and PROFILE columns
        self.assertTrue(any("group A: #2 Case fan" in s for s in text))

    def test_selection_survives_a_group_row_disappearing(self):
        b = self.backend()
        b.set_group(2, "A")
        ui = self.ui()
        self.on_row(ui, "group", "A")
        b.set_group(2, None)
        ui.refresh()
        ui.sel = len(ui.rows())  # one past the end, as after the group row vanished
        self.assertTrue(ui.key(ord("j")))


if __name__ == "__main__":
    unittest.main()
